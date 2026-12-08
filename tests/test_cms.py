"""Test CLI melalui respons HTTP sintetis dengan pola sitemap beberapa CMS."""

import gzip
import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPSHandler
from urllib.response import addinfourl
from xml.sax.saxutils import escape

import sitemap_bot


NS = "http://www.sitemaps.org/schemas/sitemap/0.9"


class CMSSitemapTests(unittest.TestCase):
    def check_site(self, host, leaves, *, index=None, robots=False, stylesheet=None, media=False):
        origin = "https://" + host
        documents = {}
        expected_pages = set()
        for path, pages in leaves.items():
            entries = []
            for page in pages:
                expected_pages.add(origin + page)
                entry = "<loc>" + escape(origin + page) + "</loc>"
                if media:
                    entry += (
                        "<image:image><image:loc>https://assets.test/photo.jpg</image:loc></image:image>"
                        "<video:video><video:thumbnail_loc>https://assets.test/thumb.jpg</video:thumbnail_loc>"
                        "<video:title>Demo</video:title><video:description>Video</video:description>"
                        "<video:content_loc>https://assets.test/clip.mp4</video:content_loc></video:video>"
                    )
                entries.append("<url>" + entry + "</url>")
            xml = (f'<urlset xmlns="{NS}" xmlns:image="http://www.google.com/schemas/sitemap-image/1.1" '
                   'xmlns:video="http://www.google.com/schemas/sitemap-video/1.1">'
                   + "".join(entries) + "</urlset>")
            data = xml.encode()
            documents[origin + path] = gzip.compress(data) if path.endswith(".gz") else data

        if index is not None:
            instruction = f'<?xml-stylesheet type="text/xsl" href="{stylesheet}"?>' if stylesheet else ""
            children = "".join("<sitemap><loc>" + escape(origin + path) + "</loc></sitemap>" for path in leaves)
            documents[origin + index] = (instruction + f'<sitemapindex xmlns="{NS}">'
                                         + children + "</sitemapindex>").encode()
        expected_maps = sorted(documents)
        if robots:
            root = index or next(iter(leaves))
            documents[origin + "/robots.txt"] = f"User-agent: *\nSitemap: {origin}{root}\n".encode()

        requests = []

        def serve(handler, request):
            url = request.full_url
            requests.append(url)
            if url not in documents:
                raise HTTPError(url, 404, "Not Found", {}, io.BytesIO())
            data = documents[url]
            response = addinfourl(io.BytesIO(data), {"Content-Length": str(len(data))}, url, 200)
            response.msg = "OK"
            return response

        with TemporaryDirectory() as temp, patch.object(HTTPSHandler, "https_open", serve):
            console = io.StringIO()
            with redirect_stdout(console), redirect_stderr(console):
                code = sitemap_bot.main([host, "--output", temp, "--retries", "0"])
            self.assertEqual(code, 0, console.getvalue())
            result, = Path(temp).iterdir()
            self.assertEqual((result / "sitemaps.txt").read_text(encoding="utf-8").splitlines(), expected_maps)
            self.assertEqual((result / "urls.txt").read_text(encoding="utf-8").splitlines(), sorted(expected_pages))
            self.assertEqual((result / "errors.txt").read_bytes(), b"")
        if stylesheet:
            self.assertNotIn(origin + stylesheet, requests)
        self.assertFalse(any(url.startswith("https://assets.test/") for url in requests))

    def test_wordpress_core(self):
        self.check_site("wordpress.test", {
            "/wp-sitemap-posts-post-1.xml": ["/berita/"],
            "/wp-sitemap-taxonomies-category-1.xml": ["/category/lokal/"],
        }, index="/wp-sitemap.xml", stylesheet="/wp-sitemap-index.xsl")

    def test_wordpress_yoast(self):
        self.check_site("yoast.test", {
            "/post-sitemap.xml": ["/ulasan/"], "/page-sitemap.xml": ["/tentang/"],
        }, index="/sitemap_index.xml", stylesheet="/main-sitemap.xsl", robots=True)

    def test_woocommerce_product_and_taxonomy_with_yoast(self):
        self.check_site("woo.test", {
            "/product-sitemap.xml": ["/product/sepatu/"],
            "/product_cat-sitemap.xml": ["/product-category/olahraga/"],
        }, index="/sitemap_index.xml", media=True)

    def test_shopify_query_ranges_for_products_and_collections(self):
        self.check_site("shopify.test", {
            "/sitemap_products_1.xml?from=20&to=30": ["/products/biru"],
            "/sitemap_products_2.xml?from=31&to=40": ["/products/hijau"],
            "/sitemap_collections_1.xml?from=10&to=18": ["/collections/warna"],
        }, index="/sitemap.xml", media=True)

    def test_wix_page_and_blog_indexes(self):
        self.check_site("wix.test", {
            "/pages-sitemap.xml": ["/tentang"], "/blog-posts-sitemap.xml": ["/post/tulisan"],
        }, index="/sitemap.xml")

    def test_squarespace_root(self):
        self.check_site("squarespace.test", {"/sitemap.xml": ["/", "/galeri"]}, media=True)

    def test_static_root(self):
        self.check_site("static.test", {"/sitemap.xml": ["/", "/panduan.html"]})

    def test_blogger_paginated_index(self):
        self.check_site("blogger.test", {
            "/sitemap.xml?page=1": ["/2025/04/satu.html"],
            "/sitemap.xml?page=2": ["/2024/10/dua.html"],
        }, index="/sitemap.xml")

    def test_drupal_configured_index_from_robots(self):
        self.check_site("drupal.test", {
            "/id/arsip/peta-1.xml.gz": ["/id/artikel"],
        }, index="/id/arsip/peta.xml", robots=True)

    def test_magento_store_view_sitemap_from_robots(self):
        self.check_site("magento.test", {
            "/media/sitemap/id/catalog.xml.gz": ["/id/tas.html"],
        }, robots=True)


if __name__ == "__main__":
    unittest.main()
