"""Uji normalisasi URL, transfer HTTP, dan pembacaan gzip tanpa jaringan."""

import gzip
import io
import os
import socket
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.client import HTTPConnection
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from sitemap_py import sitemap_http as http


class SocketFixture:
    def __init__(self, response):
        self.response = response

    def sendall(self, data):
        pass

    def makefile(self, mode):
        return io.BytesIO(self.response)

    def close(self):
        pass


class UrlTests(unittest.TestCase):
    def test_relative_idn_and_ipv6(self):
        self.assertEqual(http.normalize_url("../café?q=x y#f", "https://BÜCHER.test:443/a/b"),
                         "https://xn--bcher-kva.test/caf%C3%A9?q=x%20y")
        self.assertEqual(http.normalize_url("http://[2001:0db8::0001]:8008/map.gz"),
                         "http://[2001:db8::1]:8008/map.gz")
        self.assertEqual(http.normalize_url("http://b%C3%BCcher.test"), "http://xn--bcher-kva.test/")

    def test_invalid_references_do_not_resolve_to_another_host(self):
        for reference in ("https:///orphan", "//", "http://[v3.example]", "http://bad%2fhost",
                          "http://[::1]suffix", "http://[::1]extra:8080", "http://foo[v3.example]",
                          "http://user:pass@host", "http://host:65536", "file:///tmp/x"):
            with self.subTest(reference=reference), self.assertRaises(ValueError):
                http.normalize_url(reference, "https://example.test/map.xml")

    def test_idna_deviation_requires_unambiguous_ascii_domain(self):
        with self.assertRaisesRegex(ValueError, "Punycode"):
            http.normalize_url("https://faß.test")
        self.assertEqual(http.normalize_url("https://xn--fa-hia.test"), "https://xn--fa-hia.test/")


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.responses = []
        self.hosts = []
        self.timeouts = []

        def connect(conn):
            self.hosts.append(conn.host)
            self.timeouts.append(conn.timeout)
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            conn.sock = SocketFixture(response)

        network = patch.object(HTTPConnection, "connect", connect)
        environment = patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"})
        sleep = patch("sitemap_py.sitemap_http.time.sleep")
        network.start()
        environment.start()
        self.sleep = sleep.start()
        self.addCleanup(network.stop)
        self.addCleanup(environment.stop)
        self.addCleanup(sleep.stop)

    def reply(self, body=b"", status=200, **headers):
        head = f"HTTP/1.1 {status} Fixture\r\n"
        for key, value in headers.items():
            head += f"{key}: {value}\r\n"
        self.responses.append((head + "\r\n").encode("utf-8") + body)

    def fetch(self, **options):
        return http.fetch("http://start.test/map", **options)

    def test_redirect_to_idn_and_double_gzip(self):
        self.reply(status=302, Location="http://bücher.test/map.gz")
        self.reply(gzip.compress(gzip.compress(b"<urlset/>")))
        self.assertEqual(self.fetch(timeout=3), ("http://xn--bcher-kva.test/map.gz", b"<urlset/>"))
        self.assertEqual(self.hosts, ["start.test", "xn--bcher-kva.test"])
        self.assertEqual(self.timeouts, [3, 3])

    def test_transient_failure_and_retry_after(self):
        self.reply(status=503, **{"Retry-After": "3"})
        self.reply(b"done")
        self.assertEqual(self.fetch()[1], b"done")
        self.sleep.assert_called_once_with(3)

    def test_long_retry_after_preserves_status(self):
        self.reply(status=429, **{"Retry-After": "7200"})
        with self.assertRaises(HTTPError) as result:
            self.fetch()
        self.assertEqual(result.exception.code, 429)
        self.assertEqual(result.exception.headers["Retry-After"], "7200")
        self.sleep.assert_not_called()

    def test_truncated_download_retries_and_recovers(self):
        self.reply(b"a", **{"Content-Length": "5"})
        self.reply(b"again")
        self.assertEqual(self.fetch()[1], b"again")
        self.sleep.assert_called_once()

    def test_partial_documents_cannot_be_accepted_as_complete(self):
        self.reply(b"abc", status=206, **{"Content-Range": "bytes 0-2/9"})
        with self.assertRaisesRegex(ValueError, "206"):
            self.fetch()
        self.reply(b"abc", status=206, **{"Content-Range": "Bytes 0-2/3"})
        self.assertEqual(self.fetch()[1], b"abc")

    def test_size_limits_and_corrupt_gzip(self):
        with patch.object(http, "MAX_BYTES", 64):
            self.reply(b"x" * 65)
            self.reply(gzip.compress(b"x" * 65))
            self.reply(b"\x1f\x8b")
            for reason in ("melebihi", "melebihi", "gzip"):
                with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                    self.fetch()
            self.reply(gzip.compress(b"x" * 64))
            self.assertEqual(self.fetch()[1], b"x" * 64)

    def test_network_timeout_and_permanent_dns_error(self):
        self.responses.extend([TimeoutError("timeout"), socket.gaierror(socket.EAI_NONAME, "DNS")])
        with self.assertRaises(URLError):
            self.fetch()
        self.assertEqual(len(self.hosts), 2)
        self.sleep.assert_called_once()

    def test_invalid_timeout_fails_before_network_io(self):
        with self.assertRaises(ValueError):
            self.fetch(timeout=1e100)
        self.assertEqual(self.hosts, [])

    def test_retry_after_header_dates_and_invalid_values(self):
        future = format_datetime(datetime.now(timezone.utc) + timedelta(hours=1), usegmt=True)
        self.assertGreater(http.retry_after_seconds(future), 3590)
        self.assertLessEqual(http.retry_after_seconds(future), 3600)
        self.assertEqual(http.retry_after_seconds("bogus", 2), 2)
        self.assertEqual(http.retry_after_seconds("9" * 5000), http.MAX_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
