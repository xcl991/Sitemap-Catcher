"""Smoke-test a Windows ZIP against a local sitemap server, without external DNS."""

import argparse
import gzip
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zipfile import ZipFile


class SitemapServer(BaseHTTPRequestHandler):
    def do_GET(self):
        origin = f"http://127.0.0.1:{self.server.server_port}"
        documents = {
            "/robots.txt": b"Sitemap: /index.xml\n",
            "/index.xml": f"<sitemapindex><sitemap><loc>{origin}/child.gz</loc></sitemap></sitemapindex>".encode(),
            "/child.gz": gzip.compress(f"<urlset><url><loc>{origin}/artikel</loc></url></urlset>".encode()),
        }
        body = documents.get(self.path, b"")
        self.send_response(200 if body else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def smoke(archive, runner):
    with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), SitemapServer) as server:
        folder = Path(work)
        with ZipFile(archive) as package:
            assert set(package.namelist()) == {"sitemap-bot.exe", "Sitemap Bot.exe", "THIRD-PARTY-NOTICES.txt"}
            package.extractall(folder)
        origin = f"http://127.0.0.1:{server.server_port}"
        filename = "daftar domain é.txt"
        (folder / filename).write_text(f"{origin}\n{origin}\n", encoding="utf-8-sig")
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            command = ([runner] if runner else []) + [
                str(folder / "sitemap-bot.exe"), "--file", filename, "--output", "hasil é",
                "--workers", "2", "--timeout", "3", "--retries", "0",
            ]
            env = {k: v for k, v in os.environ.items() if k.upper() not in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SITEMAP_BOT_CANCEL_STDIN"}}
            env.update(NO_PROXY="127.0.0.1", SITEMAP_BOT_GUI="1")
            result = subprocess.run(command, cwd=folder, env=env, capture_output=True, timeout=90)
            assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
            reports, = (folder / "hasil é").iterdir()
            assert (reports / "sitemaps.txt").read_text().splitlines() == [origin + "/child.gz", origin + "/index.xml"]
            assert (reports / "urls.txt").read_text().splitlines() == [origin + "/artikel"]
            assert (reports / "errors.txt").read_bytes() == b""
            assert b"SITEMAP_TOTAL\t1\t2\t1" in result.stderr
            assert b"SITEMAP_RESULT\tfile:" in result.stderr
        finally:
            server.shutdown()
            worker.join()
    print("OK: Windows ZIP, daftar UTF-8, sitemap bertingkat, gzip, deduplikasi dan ekspor TXT.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--runner", help="Wine jika dijalankan di luar Windows")
    args = parser.parse_args()
    smoke(args.archive, args.runner)
