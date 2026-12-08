"""Uji kebijakan per-origin, penyaringan tautan, retry, redirect dan jeda."""

import io
import os
import sqlite3
import unittest
from concurrent.futures import CancelledError
from contextlib import closing
from email.message import Message
from threading import Event
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import HTTPHandler
from urllib.response import addinfourl

from sitemap_bot import crawl
from sitemap_py.sitemap_http import fetch
from sitemap_py.sitemap_robots import RobotsDenied, RobotsGate, parse_robots


ORIGIN = "http://site.test"


def policy(text):
    return parse_robots(text.splitlines(), lambda value: None)


class RobotsTests(unittest.TestCase):
    def test_group_selection_merge_and_sitemap_record(self):
        lines = """
            user-agent: *
            disallow: /
            crawl-delay: 9
            user-agent: OtherBot
            disallow: /other
            user-agent: SITEMAPBOT
            sitemap: /maps.xml
            user-agent: OtherBot
            disallow: /satu
            crawl-delay: 1.5
            user-agent: SitemapBot
            disallow: /dua
            crawl-delay: 3
        """.splitlines()
        maps = []
        rules = parse_robots(lines, maps.append)
        self.assertEqual(maps, ["/maps.xml"])
        self.assertEqual(rules.delay, 3)
        self.assertEqual(rules.disallowed(ORIGIN + "/satu"), "/satu")
        self.assertEqual(rules.disallowed(ORIGIN + "/dua"), "/dua")
        self.assertIsNone(rules.disallowed(ORIGIN + "/other"))

    def test_globs_exact_paths_query_precedence_and_octets(self):
        rules = policy("""
            User-agent: *
            Disallow: /index*
            Allow: /index.xml$
            Disallow: /index.xml$
            Disallow: /*.tmp$
            Allow: /public/*.tmp$
            Disallow: /café
            Disallow: /file%2A.txt
            Disallow: /p%2Fq
            Disallow: /x/*/z$ # path wildcard
            Disallow: /robots.txt
        """)
        for path in ("/index.xml", "/public/a.tmp", "/a.tmp?q=1", "/p/q", "/x/z", "/robots.txt"):
            self.assertIsNone(rules.disallowed(ORIGIN + path), path)
        for path in ("/index.xml?v=1", "/a.tmp", "/caf%c3%a9", "/file*.txt", "/p%2fq", "/x/y/z"):
            self.assertIsNotNone(rules.disallowed(ORIGIN + path), path)

    def test_delay_and_cancellation(self):
        cancelled = Event()
        gate = RobotsGate(cancelled)
        now = [12.0]
        def advance(delay):
            now[0] += delay
            return False
        with patch("sitemap_py.sitemap_robots.monotonic", side_effect=lambda: now[0]):
            gate.install(ORIGIN, policy("User-agent: *\nCrawl-delay: 3"))
            with patch.object(cancelled, "wait", side_effect=advance) as sleep:
                gate.before_request("http://external.test/file")
                sleep.assert_not_called()
                gate.before_request(ORIGIN + "/a")
                now[0] += 1
                gate.before_request(ORIGIN + "/b")
                self.assertEqual([c.args for c in sleep.call_args_list], [(3,), (2,)])
            with patch.object(cancelled, "wait", side_effect=lambda delay: cancelled.set()):
                with self.assertRaises(CancelledError):
                    gate.before_request(ORIGIN + "/c")

    def run_site(self, data, docs=None, robots_location=None, robots=None):
        docs = docs or {}
        requests = []
        def download(url):
            requests.append(url)
            if url == ORIGIN + "/robots.txt":
                return robots_location or ORIGIN + "/robots.txt", data.encode()
            if url in docs:
                return url, docs[url]
            raise HTTPError(url, 404, "missing", {}, io.BytesIO())

        with closing(sqlite3.connect(":memory:")) as db:
            crawl(ORIGIN, [], download, db, robots)
            maps = [r[0] for r in db.execute("SELECT url FROM sitemaps ORDER BY url")]
            errors = [r[0] for r in db.execute("SELECT message FROM errors")]
        return requests, maps, errors

    def test_blanket_deny_including_declared_and_homepage(self):
        requests, maps, errors = self.run_site("Sitemap: /declared.xml\nUser-agent: *\nDisallow: /")
        self.assertEqual(requests, [ORIGIN + "/robots.txt"])
        self.assertEqual(maps, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("/declared.xml", errors[0])
        self.assertIn("Disallow: /", errors[0])

    def test_ignore_robots_still_fetches_declared_sitemap(self):
        root = ORIGIN + "/declared.xml"
        docs = {root: b"<urlset><url><loc>http://site.test/page</loc></url></urlset>"}
        gate = RobotsGate(Event(), ignore=True)
        requests, maps, errors = self.run_site(
            "Sitemap: /declared.xml\nUser-agent: *\nDisallow: /", docs, robots=gate)
        self.assertEqual(maps, [root])
        self.assertEqual(errors, [])
        self.assertIn(root, requests)

    def test_ignore_robots_still_checks_homepage(self):
        docs = {
            ORIGIN + "/": b'<html><a href="/sitemap-khusus.xml">map</a></html>',
            ORIGIN + "/sitemap-khusus.xml": b"<urlset/>",
        }
        gate = RobotsGate(Event(), ignore=True)
        requests, maps, errors = self.run_site(
            "User-agent: *\nDisallow: /", docs, robots=gate)
        self.assertEqual(maps, [ORIGIN + "/sitemap-khusus.xml"])
        self.assertEqual(errors, [])
        self.assertIn(ORIGIN + "/", requests)

    def test_more_specific_allow_and_offsite_child(self):
        root = ORIGIN + "/sitemap.xml"
        external = "http://cdn.test/child"
        rules = "User-agent: *\nDisallow: /\nAllow: /sitemap.xml$"
        doc = f"<sitemapindex><sitemap><loc>{external}</loc></sitemap></sitemapindex>"
        requests, maps, errors = self.run_site(rules, {root: doc.encode(), external: b"<urlset/>"})
        self.assertEqual(requests, [ORIGIN + "/robots.txt", root, external])
        self.assertCountEqual(maps, [root, external])
        self.assertEqual(errors, [])

    def test_redirected_robots_rules_apply_to_original_authority(self):
        cdn = "http://cdn.test/config/"
        text = "User-agent: *\nDisallow: /\nSitemap: map.xml"
        requests, maps, errors = self.run_site(text, {cdn + "map.xml": b"<urlset/>"}, cdn + "robots.txt")
        self.assertEqual(requests, [ORIGIN + "/robots.txt", cdn + "map.xml"])
        self.assertEqual(maps, [cdn + "map.xml"])
        self.assertEqual(errors, [])

    def test_retries_and_redirect_targets_checked_before_network(self):
        requests = []
        gate = RobotsGate(Event())
        gate.install(ORIGIN, policy("User-agent: *\nDisallow: /private"))
        def serve(handler, request):
            url = request.full_url
            requests.append(url)
            if len(requests) == 1:
                raise HTTPError(url, 503, "retry", {}, io.BytesIO())
            headers = Message()
            headers["Location"] = ORIGIN + "/private"
            response = addinfourl(io.BytesIO(), headers, url, 302)
            response.msg = "Redirect"
            return response

        hook = Mock(wraps=gate.before_request)
        with patch.object(HTTPHandler, "http_open", serve), patch("sitemap_py.sitemap_http.time.sleep"), \
             patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}):
            with self.assertRaises(RobotsDenied):
                fetch(ORIGIN + "/old", retries=1, before_followup=hook)
        self.assertEqual(requests, [ORIGIN + "/old", ORIGIN + "/old"])
        self.assertEqual([c.args[0] for c in hook.call_args_list], [ORIGIN + "/old", ORIGIN + "/private"])


if __name__ == "__main__":
    unittest.main()
