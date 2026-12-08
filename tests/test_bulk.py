"""Uji alur CLI bulk dan berkas hasil tanpa akses jaringan."""

from contextlib import redirect_stderr, redirect_stdout
from concurrent.futures import CancelledError
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

import sitemap_bot
from sitemap_py import sitemap_http


SHARED_SITEMAP = "https://cdn.test/shared.txt"
SHARED_PAGE = "https://cdn.test/halaman"


def fixture_fetch(url, **options):
    parts = urlsplit(url)
    if url == SHARED_SITEMAP:
        return url, SHARED_PAGE.encode()
    if parts.hostname == "parsial.test" and parts.path == "/robots.txt":
        return url, f"Sitemap: {SHARED_SITEMAP}\nSitemap: https://parsial.test/hilang.xml".encode()
    if parts.hostname in {"satu.test", "dua.test"}:
        if parts.path == "/robots.txt":
            return url, f"Sitemap: {SHARED_SITEMAP}\n".encode()
        if parts.path == "/sitemap.xml":
            return url, f"{SHARED_PAGE}\nhttps://{parts.hostname}/berita\n".encode()
    raise HTTPError(url, 404, "Not Found", {}, BytesIO())


class BulkCLITest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.output = self.directory / "hasil"
        mocked = patch.object(sitemap_bot, "fetch", side_effect=fixture_fetch)
        self.fetch = mocked.start()
        self.addCleanup(mocked.stop)

    def invoke(self, args, expected_code, stdin=""):
        args = [*args, "--output", str(self.output), "--workers", "2", "--retries", "0"]
        console = StringIO()
        with patch("sys.stdin", StringIO(stdin)), redirect_stdout(console), redirect_stderr(console):
            code = sitemap_bot.main(args)
        self.assertEqual(code, expected_code, console.getvalue())

    def results(self):
        runs = list(self.output.iterdir())
        self.assertEqual(len(runs), 1)
        return {
            name: (runs[0] / (name + ".txt")).read_text(encoding="utf-8").splitlines()
            for name in ("sitemaps", "urls", "errors")
        }

    def test_file_and_positional_inputs_share_one_deduplicated_export(self):
        source = self.directory / "domains.txt"
        source.write_text("\nHTTPS://SATU.TEST/\n  dua.test  \ndua.test\n", encoding="utf-8")
        self.invoke(["satu.test", "--file", str(source)], 0)
        result = self.results()
        self.assertCountEqual(result["sitemaps"], [
            "https://satu.test/sitemap.xml", "https://dua.test/sitemap.xml", SHARED_SITEMAP,
        ])
        self.assertCountEqual(result["urls"], [
            "https://satu.test/berita", "https://dua.test/berita", SHARED_PAGE,
        ])
        self.assertEqual(result["errors"], [])
        requests = [call.args[0] for call in self.fetch.call_args_list]
        for host in ("satu.test", "dua.test"):
            self.assertEqual(requests.count(f"https://{host}/robots.txt"), 1)

    def test_stdin_skips_invalid_and_failed_domains(self):
        self.invoke(["--file", "-"], 2, "salah.test/path\nkosong.test\nsatu.test\n")
        result = self.results()
        self.assertCountEqual(result["sitemaps"], ["https://satu.test/sitemap.xml", SHARED_SITEMAP])
        self.assertCountEqual(result["urls"], ["https://satu.test/berita", SHARED_PAGE])
        errors = "\n".join(result["errors"])
        self.assertIn("kosong.test", errors)
        self.assertIn("salah.test", errors)

    def test_all_positional_domains_fail(self):
        self.invoke(["kosong.test", "juga-kosong.test"], 1)
        result = self.results()
        self.assertEqual(result["sitemaps"], [])
        self.assertEqual(result["urls"], [])
        self.assertTrue(result["errors"])

    def test_partial_domain_preserves_accessible_sitemap(self):
        self.invoke(["satu.test", "parsial.test"], 2)
        result = self.results()
        self.assertIn(SHARED_SITEMAP, result["sitemaps"])
        self.assertIn(SHARED_PAGE, result["urls"])
        self.assertIn("https://parsial.test/hilang.xml", "\n".join(result["errors"]))

    def test_empty_file(self):
        source = self.directory / "kosong.txt"
        source.write_text("\n \n", encoding="utf-8")
        self.invoke(["--file", str(source)], 1)
        self.fetch.assert_not_called()

    def assert_bad_encoding_with_valid_neighbors(self):
        result = self.results()
        self.assertCountEqual(result["urls"], [
            SHARED_PAGE, "https://satu.test/berita", "https://dua.test/berita",
        ])
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("UTF-8", result["errors"][0])

    def test_invalid_utf8_line_inside_file(self):
        source = self.directory / "campuran.txt"
        source.write_bytes(b"satu.test\nrusak-\xff.test\ndua.test\n")
        self.invoke(["--file", str(source)], 2)
        self.assert_bad_encoding_with_valid_neighbors()

    def test_invalid_utf8_line_from_stdin(self):
        stdin = b"satu.test\nrusak-\xff.test\ndua.test\n".decode("utf-8", errors="surrogateescape")
        self.invoke(["--file", "-"], 2, stdin)
        self.assert_bad_encoding_with_valid_neighbors()

    def test_domain_report_counts_shared_sitemaps_per_origin(self):
        self.invoke(["satu.test", "parsial.test", "kosong.test", "satu.test"], 2)
        run, = self.output.iterdir()
        header, *lines = (run / "domains.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(header.split("\t"), ["domain", "status", "sitemap", "url_halaman", "kesalahan"])
        rows = [line.split("\t") for line in lines]
        self.assertEqual([row[0] for row in rows], [
            "https://kosong.test", "https://parsial.test", "https://satu.test",
        ])
        self.assertEqual(rows[0][1:4], ["gagal", "0", "0"])
        self.assertGreater(int(rows[0][4]), 0)
        self.assertEqual(rows[1][1:], ["parsial", "1", "1", "1"])
        self.assertEqual(rows[2][1:], ["berhasil", "2", "2", "0"])

    def test_failed_export_does_not_publish_or_damage_previous_run(self):
        args = ["satu.test", "dua.test"]
        self.invoke(args, 0)
        previous, = self.output.iterdir()
        files = {path.name: path.read_bytes() for path in previous.iterdir()}
        writer = sitemap_bot.write_lines

        def fail_during_urls(path, lines):
            if path.name == "urls.txt":
                path.write_bytes(b"incomplete")
                raise OSError("simulated disk failure")
            writer(path, lines)

        with patch.object(sitemap_bot, "write_lines", fail_during_urls):
            self.invoke(args, 1)
        self.assertEqual(list(self.output.iterdir()), [previous])
        self.assertEqual({path.name: path.read_bytes() for path in previous.iterdir()}, files)

    def test_interrupt_stops_active_workers_and_skips_remaining_domains(self):
        fetching = Barrier(3, timeout=5)

        def fetch(url, *, cancel_event, **options):
            fetching.wait()
            if not cancel_event.wait(5):
                raise AssertionError("Sinyal pembatalan tidak diterima")
            return url, b"User-agent: *"

        def interrupt(*args, **kwargs):
            fetching.wait()
            raise KeyboardInterrupt()

        self.fetch.side_effect = fetch
        with patch.object(sitemap_bot, "wait", side_effect=interrupt):
            self.invoke(["satu.test", "dua.test", "tiga.test"], 130)
        self.assertCountEqual([call.args[0] for call in self.fetch.call_args_list], [
            "https://satu.test/robots.txt", "https://dua.test/robots.txt",
        ])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_fatal_worker_stops_peer_and_does_not_export(self):
        both_active = Barrier(2, timeout=5)

        def fetch(url, *, cancel_event, **options):
            both_active.wait()
            if urlsplit(url).hostname == "satu.test":
                raise RuntimeError("simulated fatal failure")
            if not cancel_event.wait(5):
                raise AssertionError("Pekerja tetap berjalan setelah kegagalan")
            return url, b"User-agent: *"

        self.fetch.side_effect = fetch
        self.invoke(["satu.test", "dua.test", "tiga.test"], 1)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_cancelled_http_attempt_does_not_retry(self):
        cancelled = Event()

        def fail_request(request, **kwargs):
            cancelled.set()
            raise HTTPError(request.full_url, 503, "Unavailable", {}, BytesIO())

        with patch.object(sitemap_http, "build_opener") as build:
            opener = build.return_value
            opener.open.side_effect = fail_request
            with self.assertRaises(CancelledError):
                sitemap_http.fetch("https://satu.test/map", retries=10, cancel_event=cancelled)
        self.assertEqual(opener.open.call_count, 1)

    def test_retry_after_stops_requests_only_for_affected_origin(self):
        limited = "https://sibuk.test/robots.txt"

        def fetch(url, **options):
            if url == limited:
                raise HTTPError(url, 429, "Too Many Requests", {"Retry-After": "600"}, BytesIO())
            return fixture_fetch(url, **options)

        self.fetch.side_effect = fetch
        self.invoke(["sibuk.test", "dua.test"], 2)
        result = self.results()
        calls = [call.args[0] for call in self.fetch.call_args_list]
        self.assertEqual([url for url in calls if urlsplit(url).hostname == "sibuk.test"], [limited])
        self.assertIn("https://dua.test/berita", result["urls"])
        self.assertTrue(any(limited in message and "429" in message for message in result["errors"]))

    def test_malformed_sitemap_at_common_path_is_reported(self):
        malformed = "https://satu.test/sitemap_index.xml"

        def fetch(url, **options):
            if url == malformed:
                return url, b"<urlset><url><loc>https://satu.test/uncommitted</loc></url>"
            return fixture_fetch(url, **options)

        self.fetch.side_effect = fetch
        self.invoke(["satu.test", "dua.test"], 2)
        result = self.results()
        self.assertNotIn(malformed, result["sitemaps"])
        self.assertNotIn("https://satu.test/uncommitted", result["urls"])
        self.assertIn("https://satu.test/berita", result["urls"])
        self.assertTrue(any(malformed in message for message in result["errors"]))

    def test_homepage_finds_sitemap_using_relative_base(self):
        origin = "https://beranda.test"
        sitemap = origin + "/khusus/indeks.xml"

        def fetch(url, **options):
            if url == origin + "/":
                return url, b'<base href="/khusus/"><link rel="sitemap" href="indeks.xml">'
            if url == sitemap:
                return url, (origin + "/ditemukan").encode()
            return fixture_fetch(url, **options)

        self.fetch.side_effect = fetch
        self.invoke(["beranda.test"], 0)
        result = self.results()
        self.assertEqual(result["sitemaps"], [sitemap])
        self.assertEqual(result["urls"], [origin + "/ditemukan"])

    def test_wordpress_query_index_without_pretty_permalinks(self):
        origin = "https://queried.test"
        index = origin + "/?sitemap=index"
        child = origin + "/?sitemap=posts&sitemap-subtype=post&paged=1"
        page = origin + "/?p=42"

        def fetch(url, **options):
            if url == index:
                loc = child.replace("&", "&amp;")
                return url, f"<sitemapindex><sitemap><loc>{loc}</loc></sitemap></sitemapindex>".encode()
            if url == child:
                return url, f"<urlset><url><loc>{page}</loc></url></urlset>".encode()
            return fixture_fetch(url, **options)

        self.fetch.side_effect = fetch
        self.invoke(["queried.test"], 0)
        result = self.results()
        self.assertCountEqual(result["sitemaps"], [index, child])
        self.assertEqual(result["urls"], [page])


if __name__ == "__main__":
    unittest.main()
