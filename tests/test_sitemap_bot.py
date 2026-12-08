"""Pengujian integrasi dengan server lokal atau respons HTTP dalam memori."""

import gzip
import io
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch
from xml.sax.saxutils import escape


CLI = Path(__file__).resolve().parents[1] / "sitemap_bot.py"
NS = "http://www.sitemaps.org/schemas/sitemap/0.9"


def index(urls):
    items = "".join(f"<sitemap><loc>{escape(url)}</loc></sitemap>" for url in urls)
    return f'<sitemapindex xmlns="{NS}">{items}</sitemapindex>'


def urlset(urls):
    items = "".join(f"<url><loc>{escape(url)}</loc></url>" for url in urls)
    return f'<urlset xmlns="{NS}">{items}</urlset>'


def routes(scenario, origin):
    def publish(contents, mime="application/xml"):
        body = contents.encode() if isinstance(contents, str) else contents
        return 200, {"Content-Type": mime}, body

    if scenario == "nested":
        first = f"{origin}/catalog?a=1&b=2"
        second = f"{origin}/item"
        page_xml = urlset([first, first, second]).replace(
            "</url>",
            '<image:image xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">'
            f"<image:loc>{origin}/cover.jpg</image:loc></image:image></url>",
            1,
        )
        return {
            "/robots.txt": publish(
                f"# public lists\nsItEmAp: {origin}/inventory\nSitemap: {origin}/inventory\n",
                "text/plain",
            ),
            "/inventory": publish(index([origin + "/nested", origin + "/nested"])),
            "/nested": publish(index([origin + "/inventory", origin + "/archive"])),
            "/archive": (302, {"Location": "/content.gz"}, b""),
            "/content.gz": publish(gzip.compress(page_xml.encode()), "application/gzip"),
        }
    if scenario == "broken":
        children = [origin + path for path in ("/bad", "/missing", "/good")]
        return {
            "/robots.txt": publish(f"Sitemap: {origin}/index\n", "text/plain"),
            "/index": publish(index(children)),
            "/bad": publish(urlset([origin + "/should-be-rolled-back"])[:-2]),
            "/good": publish(urlset([origin + "/kept"])),
        }
    if scenario == "seeds":
        return {
            "/manual-one": publish(urlset([origin + "/one"])),
            "/manual-two": publish(f"{origin}/two\n{origin}/one\n", "text/plain"),
        }
    if scenario == "common":
        return {"/sitemap.xml": publish(urlset([origin + "/found"]))}
    if scenario == "none":
        return {"/sitemap.xml": publish("<html><body>Welcome</body></html>", "text/html")}
    raise AssertionError(scenario)


NOT_FOUND = (404, {}, b"")


@contextmanager
def fixture(scenario):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, headers, body = responses.get(self.path, NOT_FOUND)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    try:
        server = HTTPServer(("127.0.0.1", 0), Handler)
    except PermissionError:
        # Some sandboxes prohibit listening even on loopback. Keep the CLI,
        # urllib, HTTP redirects, and response decoding active in the subprocess.
        yield "http://127.0.0.1:8765", ["-m", "tests.test_sitemap_bot", "--fixture-cli", scenario]
        return
    with server:
        origin = f"http://127.0.0.1:{server.server_port}"
        responses = routes(scenario, origin)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield origin, [str(CLI)]
        finally:
            server.shutdown()
            thread.join()


def run_without_listener(scenario, arguments):
    responses = routes(scenario, arguments[0])

    class FixtureSocket:
        def __init__(self, address, *args, **kwargs):
            if address != ("127.0.0.1", 8765):
                raise AssertionError(f"Unexpected network address {address}")
            self.request = bytearray()

        def sendall(self, data):
            self.request.extend(data)

        def setsockopt(self, *args):
            pass

        def makefile(self, mode):
            path = self.request.split(b" ", 2)[1].decode("ascii")
            status, headers, body = responses.get(path, NOT_FOUND)
            header_block = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
            response = f"HTTP/1.1 {status} Fixture\r\n{header_block}Content-Length: {len(body)}\r\n\r\n"
            return io.BytesIO(response.encode("ascii") + body)

        def close(self):
            pass

    with patch("socket.create_connection", FixtureSocket), patch.object(
        sys, "argv", [str(CLI), *arguments]
    ):
        runpy.run_path(str(CLI), run_name="__main__")


class SitemapCLITest(unittest.TestCase):
    def crawl(self, scenario, expected_status, seeds=()):
        with tempfile.TemporaryDirectory() as directory, fixture(scenario) as (origin, entry):
            args = [sys.executable, *entry, origin, "--output", directory, "--retries", "0"]
            for seed in seeds:
                args.extend(["--sitemap", origin + seed])
            env = dict(os.environ, NO_PROXY="*", no_proxy="*", PYTHONDONTWRITEBYTECODE="1")
            result = subprocess.run(args, capture_output=True, text=True, timeout=20, env=env, cwd=CLI.parent)
            self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
            runs = list(Path(directory).iterdir())
            self.assertEqual(len(runs), 1)
            files = {}
            for name in ("sitemaps", "urls", "errors"):
                files[name] = (runs[0] / (name + ".txt")).read_text(encoding="utf-8").splitlines()
            for name in ("sitemaps", "urls"):
                self.assertEqual(len(files[name]), len(set(files[name])), files[name])
            return origin, files

    def test_nested_redirect_gzip_cycle_and_duplicates(self):
        origin, files = self.crawl("nested", 0)
        self.assertEqual(set(files["urls"]), {origin + "/catalog?a=1&b=2", origin + "/item"})
        self.assertIn(origin + "/inventory", files["sitemaps"])
        self.assertIn(origin + "/nested", files["sitemaps"])
        self.assertTrue({origin + "/archive", origin + "/content.gz"}.intersection(files["sitemaps"]))
        self.assertEqual(files["errors"], [])

    def test_broken_children_preserve_other_results(self):
        origin, files = self.crawl("broken", 2)
        self.assertEqual(files["urls"], [origin + "/kept"])
        errors = "\n".join(files["errors"])
        self.assertIn(origin + "/missing", errors)
        self.assertIn(origin + "/bad", errors)

    def test_repeatable_explicit_seeds(self):
        origin, files = self.crawl("seeds", 0, ["/manual-one", "/manual-two"])
        self.assertEqual(set(files["urls"]), {origin + "/one", origin + "/two"})
        self.assertEqual(files["errors"], [])

    def test_common_path_without_robots(self):
        origin, files = self.crawl("common", 0)
        self.assertEqual(files["urls"], [origin + "/found"])

    def test_no_sitemap_or_html_soft_404(self):
        _, files = self.crawl("none", 1)
        self.assertEqual(files["sitemaps"], [])
        self.assertEqual(files["urls"], [])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fixture-cli"]:
        run_without_listener(sys.argv[2], sys.argv[3:])
    else:
        unittest.main()
