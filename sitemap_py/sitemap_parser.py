"""Baca dokumen sitemap dan kirim tiap URL ke callback."""

import codecs
import io
import re
import xml.etree.ElementTree as ET
from typing import Callable
from urllib.parse import urljoin, urlsplit

from .sitemap_http import MAX_BYTES, normalize_url


SITEMAP_NAMESPACES = (
    "",
    "{http://www.sitemaps.org/schemas/sitemap/0.9}",
    "{https://www.sitemaps.org/schemas/sitemap/0.9}",
)
ATOM_NAMESPACES = ("{http://www.w3.org/2005/Atom}", "{http://purl.org/atom/ns#}")
ATOM_ALTERNATE = {"alternate", "http://www.iana.org/assignments/relation/alternate"}
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
MAX_XML_DEPTH = 256
# Accept long real-world URLs while bounding the memory needed for a single field.
MAX_URL_CHARS = 65536
Emitter = Callable[[str, str], None]


class InvalidSitemap(ValueError):
    """Dokumen dikenali sebagai sitemap atau feed, tetapi isinya rusak."""


def _url(value, base=None):
    if value is None or not value.strip():
        raise ValueError("Entri sitemap tidak memiliki URL.")
    if len(value) > MAX_URL_CHARS:
        raise ValueError("URL dalam sitemap terlalu panjang.")
    return normalize_url(value.strip(), base)


def _xml_format(tag):
    for namespace in SITEMAP_NAMESPACES:
        if tag == namespace + "urlset":
            return "page", namespace, namespace + "url"
        if tag == namespace + "sitemapindex":
            return "sitemap", namespace, namespace + "sitemap"
    if tag == "rss":
        return "rss", "", "item"
    for namespace in ATOM_NAMESPACES:
        if tag == namespace + "feed":
            return "atom", namespace, namespace + "entry"
    raise ValueError("Elemen akar XML bukan sitemap atau feed RSS/Atom.")


class _SitemapTarget:
    """XMLParser target that retains only the current record and its URL fields."""

    def __init__(self, base, emit):
        self.base = base
        self.emit = emit
        self.kind = None
        self.stack = []
        self.depth = 0
        self.text = None
        self.address = None
        self.guid = None
        self.has_channel = False

    def doctype(self, name, public_id, system_id):
        raise ValueError("Deklarasi DTD tidak didukung dalam sitemap.")

    def start(self, tag, attrs):
        self.depth += 1
        if self.depth > MAX_XML_DEPTH:
            raise ValueError("Struktur XML melebihi batas kedalaman.")
        if self.text is not None:
            raise ValueError("Kolom URL XML harus berisi teks saja.")
        # Unrecognized subtrees such as image metadata and feed content are discarded.
        if self.depth > len(self.stack) + 1:
            return
        parent, base = self.stack[-1] if self.stack else (None, self.base)
        if parent is None:
            self.kind, self.namespace, self.entry_tag = _xml_format(tag)
            role = "root"
        elif parent == "root" and self.kind == "rss" and tag == "channel":
            if self.has_channel:
                raise ValueError("Dokumen RSS berisi beberapa channel.")
            self.has_channel = True
            role = "channel"
        elif parent == ("channel" if self.kind == "rss" else "root") and tag == self.entry_tag:
            role = "entry"
            self.address = self.guid = None
        elif parent == "entry" and self.kind in ("page", "sitemap") and tag == self.namespace + "loc":
            if self.address is not None:
                raise ValueError("Entri sitemap XML berisi beberapa elemen loc.")
            role = "loc"
        elif parent == "entry" and self.kind == "rss" and tag == "link":
            role = "link"
        elif (parent == "entry" and self.kind == "rss" and tag == "guid"
              and attrs.get("isPermaLink", "true").lower() == "true"):
            role = "guid"
        elif (parent == "entry" and self.kind == "atom" and tag == self.namespace + "link"
              and attrs.get("rel", "alternate") in ATOM_ALTERNATE):
            role = "alternate"
        else:
            return

        if XML_BASE in attrs:
            reference = attrs[XML_BASE]
            if len(reference) > MAX_URL_CHARS:
                raise ValueError("Alamat dasar XML terlalu panjang.")
            base = urljoin(base, reference)
        self.stack.append((role, base))
        if role in ("loc", "link", "guid"):
            self.text = io.StringIO()
        elif role == "alternate":
            self.emit("page", _url(attrs.get("href"), base))

    def data(self, value):
        if self.text is not None:
            if self.text.tell() + len(value) > MAX_URL_CHARS:
                raise ValueError("URL dalam sitemap terlalu panjang.")
            self.text.write(value)

    def end(self, tag):
        retained = self.depth == len(self.stack)
        self.depth -= 1
        if not retained:
            return
        role, base = self.stack.pop()
        if self.text is not None:
            value = self.text.getvalue().strip()
            self.text = None
            if role == "guid":
                self.guid = value
            elif role == "loc" or value:
                self.address = _url(value, base)
        elif role == "entry":
            if self.kind in ("page", "sitemap"):
                if self.address is None:
                    raise ValueError("Entri sitemap XML tidak memiliki elemen loc.")
                self.emit(self.kind, self.address)
            elif self.kind == "rss":
                if self.address:
                    self.emit("page", self.address)
                elif self.guid and urlsplit(self.guid).scheme.lower() in ("http", "https"):
                    self.emit("page", _url(self.guid))
        elif role == "root" and self.kind == "rss" and not self.has_channel:
            raise ValueError("Dokumen RSS tidak memiliki channel.")


def _parse_xml(data, base_url, emit):
    target = _SitemapTarget(base_url, emit)
    parser = ET.XMLParser(target=target)
    try:
        for offset in range(0, len(data), 64 * 1024):
            parser.feed(data[offset:offset + 64 * 1024])
        parser.close()
    except (ET.ParseError, LookupError) as exc:
        error = InvalidSitemap if target.kind else ValueError
        raise error(f"XML sitemap tidak valid ({exc}).") from exc
    except ValueError as exc:
        if target.kind:
            raise InvalidSitemap(str(exc)) from exc
        raise


def _parse_text(data, emit):
    found = False
    try:
        # Delay rejection of invalid UTF-8 until its line to preserve format recognition.
        with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8-sig", errors="surrogateescape") as lines:
            for number, line in enumerate(iter(lambda: lines.readline(MAX_URL_CHARS + 2), ""), 1):
                if len(line.rstrip("\n")) > MAX_URL_CHARS:
                    raise ValueError(f"Baris {number} terlalu panjang untuk URL.")
                value = line.strip()
                if not value:
                    continue
                if re.search(r"[\udc80-\udcff]", value):
                    raise ValueError(f"Pengodean UTF-8 tidak valid pada baris {number}.")
                if not re.match(r"https?://", value, re.IGNORECASE) or any(char.isspace() for char in value):
                    raise ValueError(f"Baris {number} bukan URL HTTP(S) pada sitemap teks.")
                emit("page", _url(value))
                found = True
    except ValueError as exc:
        if found:
            raise InvalidSitemap(str(exc)) from exc
        raise
    if not found:
        raise ValueError("Dokumen sitemap kosong.")


def parse_sitemap(data: bytes, base_url: str, emit: Emitter) -> None:
    """Emit ('page'|'sitemap', URL). A later parse error can invalidate earlier entries."""
    if len(data) > MAX_BYTES:
        raise ValueError("Ukuran sitemap melebihi 50 MiB.")
    xml_bom = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    if xml_bom or re.match(rb"(?:\xef\xbb\xbf)?\s*<", data):
        _parse_xml(data, base_url, emit)
    else:
        _parse_text(data, emit)
