"""Pengujian format dokumen, pengenalan kegagalan dan batas parser."""

import codecs
import unittest
from unittest.mock import patch

from sitemap_py.sitemap_parser import InvalidSitemap, parse_sitemap


BASE = "https://example.test/maps/index.xml"


def parse(document):
    if isinstance(document, str):
        document = document.encode()
    results = []
    parse_sitemap(document, BASE, lambda kind, address: results.append((kind, address)))
    return results


class SitemapParserTest(unittest.TestCase):
    def test_namespaces_relative_base_and_escapes(self):
        document = """
        <s:sitemapindex xmlns:s="http://www.sitemaps.org/schemas/sitemap/0.9"
                        xmlns:i="urn:image" xml:base="../">
          <i:sitemap><s:loc>/outside</s:loc></i:sitemap>
          <s:sitemap xml:base="news/">
            <i:loc>/image</i:loc>
            <s:loc xml:base="2026/">a.xml?a=1&amp;b=2</s:loc>
          </s:sitemap>
        </s:sitemapindex>"""
        self.assertEqual(parse(document), [("sitemap", "https://example.test/news/2026/a.xml?a=1&b=2")])

    def test_atom_alternates_only_and_rss_link_precedes_guid(self):
        atom = """
        <feed xmlns="http://www.w3.org/2005/Atom" xml:base="/">
          <entry xml:base="posts/">
            <link rel="self" href="ignore"/>
            <content><link href="ignore"/></content>
            <link href="a"/>
            <link rel="http://www.iana.org/assignments/relation/alternate" href="b"/>
          </entry>
        </feed>"""
        rss = """
        <rss><channel><link>https://ignored.test/</link>
          <item><guid>https://ignored.test/</guid><link>/posts/a</link></item>
          <item><guid>https://example.test/posts/b</guid></item>
          <item><guid isPermaLink="false">https://ignored.test/x</guid></item>
        </channel></rss>"""
        expected = [("page", "https://example.test/posts/a"), ("page", "https://example.test/posts/b")]
        self.assertEqual(parse(atom), expected)
        self.assertEqual(parse(rss), expected)

    def test_atom_03_feed(self):
        document = """
        <feed version="0.3" xmlns="http://purl.org/atom/ns#">
          <link rel="alternate" href="/home"/>
          <entry>
            <link rel="alternate" type="text/html" href="/article"/>
            <link rel="related" href="/related"/>
          </entry>
        </feed>"""
        self.assertEqual(parse(document), [("page", "https://example.test/article")])

    def test_chunk_boundaries_and_bom(self):
        # Enough ignored extension text to split the document across parser.feed calls.
        text = "<urlset><url><extra>" + "x" * 65500 + "</extra><loc><![CDATA[/article]]></loc></url></urlset>"
        self.assertEqual(parse(text), [("page", "https://example.test/article")])
        self.assertEqual(parse("<urlset/>".encode("utf-16")), [])
        self.assertEqual(parse(codecs.BOM_UTF8 + b"\rhttps://example.test/a\r\n"),
                         [("page", "https://example.test/a")])

    def test_invalid_recognized_documents(self):
        for doc in ("<urlset>", "<rss/>", "<urlset><url/></urlset>",
                    "<urlset><url><loc>/a<x/>b</loc></url></urlset>",
                    "<urlset><url><loc>/a</loc><loc>/b</loc></url></urlset>",
                    "https://example.test/a\nbroken",
                    b"https://example.test/a\nhttps://example.test/\xff"):
            with self.subTest(doc=doc), self.assertRaises(InvalidSitemap):
                parse(doc)

    def test_other_documents_do_not_claim_to_be_sitemaps(self):
        for doc in ("<html/>", "<urlset xmlns='urn:other'/>", "", "No file here",
                    "<!DOCTYPE html><html/>"):
            with self.subTest(doc=doc), self.assertRaises(ValueError) as caught:
                parse(doc)
            self.assertNotIsInstance(caught.exception, InvalidSitemap)

    def test_resource_limits_and_doctype(self):
        with self.assertRaisesRegex(ValueError, "DTD"):
            parse("<!DOCTYPE urlset><urlset/>")
        with patch("sitemap_py.sitemap_parser.MAX_URL_CHARS", 32):
            with self.assertRaises(InvalidSitemap):
                parse("<urlset><url><loc>" + "a" * 33 + "</loc></url></urlset>")
            with self.assertRaises(ValueError):
                parse("https://example.test/" + "a" * 33)
        with patch("sitemap_py.sitemap_parser.MAX_XML_DEPTH", 3), self.assertRaises(InvalidSitemap):
            parse("<urlset><url><extra><child/></extra></url></urlset>")
        with patch("sitemap_py.sitemap_parser.MAX_BYTES", 3), self.assertRaises(ValueError):
            parse("<urlset/>")


if __name__ == "__main__":
    unittest.main()
