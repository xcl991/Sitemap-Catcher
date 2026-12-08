"""Pengambilan dokumen sitemap melalui HTTP(S), menggunakan pustaka standar."""

import gzip
import http.client
import io
import ipaddress
import math
import re
import socket
import ssl
import time
import zlib
from concurrent.futures import CancelledError
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import TIMEOUT_MAX
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


MAX_BYTES = 50 * 1024 * 1024
MAX_TIMEOUT = int(TIMEOUT_MAX) - 1
TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}


def normalize_url(value, base=None):
    """Kembalikan URL HTTP(S) absolut yang siap dikirim, tanpa fragmen."""
    value = value.strip()
    if not value or re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError("URL kosong atau mengandung karakter kontrol")
    parts = urlsplit(value)
    if base and not parts.scheme:
        if value.startswith("//") and not parts.netloc:
            raise ValueError("URL dengan awalan // harus memiliki nama host")
        parts = urlsplit(urljoin(base, value))
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("URL harus memiliki skema HTTP(S) dan nama host")
    if parts.username is not None or "\\" in parts.netloc:
        raise ValueError("Otoritas URL tidak valid atau berisi kredensial")

    host = parts.hostname
    if parts.netloc.startswith("["):
        if not re.fullmatch(r"\[[^\[\]]+\](?::[0-9]*)?", parts.netloc):
            raise ValueError("Otoritas URL IPv6 tidak valid")
        address, marker, zone = host.partition("%")
        if marker and not re.fullmatch(r"[a-zA-Z0-9_.~-]+", zone):
            raise ValueError("Zona IPv6 tidak valid")
        host = "[" + str(ipaddress.IPv6Address(address)) + marker + zone + "]"
    else:
        if "[" in parts.netloc or "]" in parts.netloc:
            raise ValueError("Tanda kurung siku host tidak valid")
        # urllib mengubah oktet non-ASCII di header Location menjadi %XX.
        host = unquote(host, errors="strict")
        # Codec IDNA pustaka standar dapat memetakan karakter ini ke domain lain.
        if not host.isascii() and any(char in host.lower() for char in "ßς\u200c\u200d"):
            raise ValueError("Gunakan nama domain ASCII (Punycode xn--) untuk karakter IDN ini")
        host = host.encode("idna").decode("ascii").lower()
        if not re.fullmatch(r"[a-z0-9_.-]+", host) or len(host.rstrip(".")) > 253:
            raise ValueError("Nama host tidak valid")
    port = parts.port
    if port is not None and port != (443 if scheme == "https" else 80):
        host += ":" + str(port)
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    return urlunsplit((scheme, host, path, query, ""))


class _HttpRedirect(HTTPRedirectHandler):
    def __init__(self, cancel_event=None, before_followup=None):
        super().__init__()
        self.cancel_event = cancel_event
        self.before_followup = before_followup

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib akan membaca seluruh badan respons pengalihan bila masih terbuka.
        fp.close()
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise CancelledError()
        target = normalize_url(newurl, req.full_url)
        if self.before_followup is not None:
            self.before_followup(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _read_limited(stream):
    data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Ukuran dokumen melebihi 50 MiB")
    return data


def _read_response(response):
    header = response.headers.get("Content-Length", "").strip()
    length = None
    if header.isascii() and header.isdecimal() and not response.headers.get("Transfer-Encoding"):
        length = int(header)
    if length is not None and length > MAX_BYTES:
        raise ValueError("Ukuran unduhan melebihi 50 MiB")
    data = _read_limited(response)
    if length is not None and len(data) < length:
        raise http.client.IncompleteRead(data, length - len(data))
    if response.status == 206:
        # Permintaan GET ini tidak menyertakan Range; respons harus mencakup
        # seluruh dokumen agar berkas teks yang terpotong tidak dianggap lengkap.
        interval = re.fullmatch(
            r"bytes[ \t]+0+-([0-9]+)/([0-9]+)",
            response.headers.get("Content-Range", "").strip(), re.IGNORECASE,
        )
        if not interval or int(interval[1]) + 1 != len(data) or int(interval[2]) != len(data):
            raise ValueError("Server hanya mengirim sebagian dokumen (HTTP 206)")
    # Satu lapisan untuk transfer HTTP, satu lagi untuk berkas .gz.
    for _ in range(2):
        if not data.startswith(b"\x1f\x8b"):
            break
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as archive:
                data = _read_limited(archive)
        except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
            raise ValueError("Dokumen gzip rusak") from exc
    return data


def retry_after_seconds(header, fallback=0):
    """Baca durasi atau tanggal HTTP dari Retry-After dalam satuan detik."""
    if header:
        try:
            value = header.strip()
            if value.isascii() and value.isdecimal():
                digits = value.lstrip("0") or "0"
                if len(digits) > len(str(MAX_TIMEOUT)):
                    return MAX_TIMEOUT
                return min(MAX_TIMEOUT, int(digits))
            until = parsedate_to_datetime(header)
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            return max(0, (until - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, OverflowError, TypeError):
            pass
    return fallback


def fetch(url, timeout=15, retries=2, *, cancel_event=None, before_followup=None):
    """Unduh dokumen dan kembalikan pasangan (URL akhir, isi setelah dekompresi)."""
    if not math.isfinite(timeout) or not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"Timeout harus lebih dari 0 dan maksimal {MAX_TIMEOUT} detik")
    if not isinstance(retries, int) or retries < 0:
        raise ValueError("Retries harus berupa bilangan bulat minimal nol")
    url = normalize_url(url)
    headers = {"User-Agent": "SitemapBot/1.0", "Accept-Encoding": "gzip"}
    opener = build_opener(_HttpRedirect(cancel_event, before_followup))
    for attempt in range(retries + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        if attempt and before_followup is not None:
            before_followup(url)
        delay = 0.5 * 2 ** min(attempt, 4)
        try:
            with opener.open(Request(url, headers=headers), timeout=timeout) as response:
                return normalize_url(response.geturl()), _read_response(response)
        except HTTPError as exc:
            exc.close()
            if exc.code not in TRANSIENT_STATUS or attempt == retries:
                raise
            delay = retry_after_seconds(exc.headers.get("Retry-After"), delay)
            if delay > 10:
                # Biarkan pemanggil melaporkan penundaan panjang dari server.
                raise
        except (OSError, http.client.IncompleteRead, http.client.BadStatusLine) as exc:
            reason = getattr(exc, "reason", exc)
            if attempt == retries or isinstance(reason, (ssl.SSLError, PermissionError)):
                raise
            if isinstance(reason, socket.gaierror) and reason.errno != socket.EAI_AGAIN:
                raise
        if cancel_event is None:
            time.sleep(delay)
        elif cancel_event.wait(delay):
            raise CancelledError()
