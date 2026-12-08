"""Temukan sitemap domain dan ekspor daftar URL halaman."""

import argparse
import http.client
import io
import re
import sqlite3
import sys
import tempfile
from concurrent.futures import CancelledError, FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import uuid4

from sitemap_py.bulk_input import iter_domains
from sitemap_py.sitemap_http import MAX_TIMEOUT, fetch, normalize_url, retry_after_seconds
from sitemap_py.sitemap_parser import InvalidSitemap, parse_sitemap
from sitemap_py.sitemap_robots import RobotsDenied, RobotsGate, parse_robots


COMMON_PATHS = (
    "/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml",
    "/sitemap.xml.gz", "/sitemap_index.xml.gz", "/sitemap-index.xml.gz",
    "/wp-sitemap.xml", "/sitemap.txt", "/sitemap.txt.gz",
    "/sitemap/sitemap.xml", "/sitemap/index.xml", "/sitemap", "/sitemap-pages.xml",
    "/?sitemap=index", "/?sitemap=1",
)
FETCH_ERRORS = (ValueError, OSError, EOFError, http.client.HTTPException)
HOMEPAGE_ERRORS = FETCH_ERRORS + (AssertionError,)


def domain_origin(value):
    if not value or re.search(r"[\ud800-\udfff]", value):
        raise ValueError("Domain kosong atau encoding UTF-8 tidak valid")
    candidate = value if "://" in value else "https://" + value
    url = urlsplit(normalize_url(candidate))
    if url.path not in ("", "/") or url.query:
        raise ValueError("Masukkan domain saja. Gunakan --sitemap untuk URL sitemap tertentu.")
    return f"{url.scheme}://{url.netloc}"


def discover(origin, download, enqueue, record_error):
    robots_url = origin + "/robots.txt"
    try:
        final_url, body = download(robots_url)
    except FETCH_ERRORS as exc:
        if not isinstance(exc, HTTPError) or exc.code not in (404, 410):
            record_error(f"{robots_url}\t{exc}")
        return
    def add_sitemap(value):
        try:
            address = normalize_url(value, final_url)
        except ValueError as exc:
            record_error(f"{robots_url}\t{exc}")
        else:
            enqueue(address, True)

    with io.TextIOWrapper(io.BytesIO(body), encoding="utf-8-sig", errors="replace") as lines:
        return parse_robots(lines, add_sitemap)


class HomepageSitemaps(HTMLParser):
    """Baca deklarasi sitemap dan tautan berkas sitemap yang terlihat di beranda."""

    def __init__(self, url):
        super().__init__()
        self.base = url
        self.base_seen = False
        self.links = set()

    def handle_starttag(self, tag, attributes):
        if tag not in ("a", "link", "base"):
            return
        attrs = dict(attributes)
        href = attrs.get("href")
        if not href:
            return
        if tag == "base" and not self.base_seen:
            try:
                self.base = normalize_url(href, self.base)
                self.base_seen = True
            except ValueError:
                pass
            return
        declared = "sitemap" in (attrs.get("rel") or "").lower().split()
        if declared or (tag == "a" and re.search(r"sitemap[^/?#]*\.(xml|txt)(\.gz)?([?#]|$)", href, re.I)):
            self.links.add((href, declared))


def discover_homepage(origin, download, enqueue, record_error):
    url = origin + "/"
    try:
        final_url, body = download(url)
        parser = HomepageSitemaps(final_url)
        parser.feed(body.decode("utf-8", errors="replace"))
        parser.close()
    except RobotsDenied:
        raise
    except HOMEPAGE_ERRORS as exc:
        # HTMLParser di Python 3.9 juga dapat menolak markup rusak dengan AssertionError.
        record_error(f"{url}\t{exc}")
        return
    for link, declared in parser.links:
        try:
            candidate = normalize_url(link, parser.base)
        except ValueError as exc:
            record_error(f"{url}\t{exc}")
        else:
            if declared or urlsplit(candidate).netloc == urlsplit(final_url).netloc:
                enqueue(candidate, True)


def crawl(origin, extra, download, database, robots=None):
    if robots is None:
        robots = RobotsGate(Event())

    def permitted_download(url):
        robots.before_request(url)
        return download(url)

    database.executescript("""
        CREATE TABLE pages (url TEXT PRIMARY KEY) WITHOUT ROWID;
        CREATE TABLE sitemaps (url TEXT PRIMARY KEY) WITHOUT ROWID;
        CREATE TABLE errors (message TEXT NOT NULL);
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY,
            url TEXT UNIQUE NOT NULL,
            required INTEGER NOT NULL,
            done INTEGER NOT NULL DEFAULT 0,
            failure TEXT,
            blocked INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX pending_jobs ON jobs (id) WHERE done = 0;
    """)

    def enqueue(url, required):
        database.execute("""
            INSERT INTO jobs (url, required) VALUES (?, ?)
            ON CONFLICT(url) DO UPDATE SET required = 1
            WHERE excluded.required = 1 AND jobs.required = 0
        """, (url, required))

    def emit(kind, address):
        if kind == "sitemap":
            enqueue(address, True)
        else:
            database.execute("INSERT OR IGNORE INTO pages VALUES (?)", (address,))

    def record_error(message):
        database.execute("INSERT INTO errors VALUES (?)", (message,))

    def already_parsed(url):
        return database.execute("SELECT 1 FROM sitemaps WHERE url = ?", (url,)).fetchone()

    def read_document(url):
        final_url, body = permitted_download(url)
        if not already_parsed(final_url):
            parse_sitemap(body, final_url, emit)
            database.execute("INSERT INTO sitemaps VALUES (?)", (final_url,))

    for url in extra:
        enqueue(url, True)
    policy = discover(origin, permitted_download, enqueue, record_error)
    if policy is not None:
        robots.install(origin, policy)
    for path in COMMON_PATHS:
        enqueue(origin + path, False)

    tried_homepage = False
    while True:
        job = database.execute("SELECT id, url FROM jobs WHERE done = 0 ORDER BY id LIMIT 1").fetchone()
        if job is None:
            if not tried_homepage and not database.execute("SELECT 1 FROM sitemaps LIMIT 1").fetchone():
                tried_homepage = True
                try:
                    discover_homepage(origin, permitted_download, enqueue, record_error)
                except RobotsDenied as exc:
                    if not database.execute("SELECT 1 FROM jobs WHERE blocked AND failure = ? LIMIT 1",
                                            (str(exc),)).fetchone():
                        record_error(f"{origin}/\t{exc}")
                continue
            break
        job_id, url = job
        database.execute("UPDATE jobs SET done = 1 WHERE id = ?", (job_id,))
        if already_parsed(url):
            continue
        database.execute("SAVEPOINT document")
        try:
            read_document(url)
        except FETCH_ERRORS as exc:
            database.execute("ROLLBACK TO document")
            report = isinstance(exc, InvalidSitemap) or (
                isinstance(exc, HTTPError) and exc.code in (429, 503)
            )
            database.execute("UPDATE jobs SET failure = ?, required = MAX(required, ?), blocked = ? WHERE id = ?",
                             (str(exc), report, isinstance(exc, RobotsDenied), job_id))
        database.execute("RELEASE document")

    database.execute("""
        INSERT INTO errors
        SELECT url || char(9) || failure FROM jobs
        WHERE failure IS NOT NULL AND NOT blocked AND url NOT IN (SELECT url FROM sitemaps)
          AND (required = 1 OR NOT EXISTS (SELECT 1 FROM sitemaps))
    """)
    database.execute("""
        INSERT INTO errors
        SELECT COALESCE(MIN(CASE WHEN required THEN url END), MIN(url)) || char(9) ||
               failure || ' (' || COUNT(*) || ' alamat)'
        FROM jobs WHERE blocked AND (required OR NOT EXISTS (SELECT 1 FROM sitemaps))
        GROUP BY failure
    """)
    database.commit()


def write_lines(path, lines):
    with path.open("w", encoding="utf-8", newline="\n") as output:
        for line in lines:
            output.write(line + "\n")


class DomainScanError(Exception):
    """Satu worker gagal sehingga hasil batch tidak dapat diselesaikan."""


def scan_domain(origin, extra, download, path, cancelled, robots):
    if cancelled.is_set():
        raise CancelledError()
    try:
        with closing(sqlite3.connect(path)) as database:
            crawl(origin, extra, download, database, robots)
    except BaseException:
        cancelled.set()
        raise
    return path


def collect_batch(database, args, extra, download, scratch, cancelled, robots):
    database.executescript("""
        CREATE TABLE origins (
            url TEXT PRIMARY KEY, maps INTEGER, pages INTEGER, errors INTEGER
        ) WITHOUT ROWID;
        CREATE TABLE pages (url TEXT PRIMARY KEY) WITHOUT ROWID;
        CREATE TABLE sitemaps (url TEXT PRIMARY KEY) WITHOUT ROWID;
        CREATE TABLE errors (message TEXT NOT NULL);
    """)
    checked = 0
    pending = {}

    def record_error(message):
        database.execute("INSERT INTO errors VALUES (?)", (message,))

    def collect_finished():
        finished, _ = wait(pending, return_when=FIRST_COMPLETED)
        for task in finished:
            origin = pending.pop(task)
            try:
                path = task.result()
            except CancelledError:
                # Pekerja lain sudah melaporkan kegagalan pertama.
                continue
            except Exception as exc:
                raise DomainScanError(f"Pemeriksaan {origin} gagal: {exc}") from exc
            database.commit()
            database.execute("ATTACH DATABASE ? AS scanned", (str(path),))
            with database:
                database.execute("""
                    UPDATE origins SET maps = (SELECT COUNT(*) FROM scanned.sitemaps),
                                       pages = (SELECT COUNT(*) FROM scanned.pages),
                                       errors = (SELECT COUNT(*) FROM scanned.errors)
                    WHERE url = ?
                """, (origin,))
                database.execute("INSERT OR IGNORE INTO pages SELECT url FROM scanned.pages")
                database.execute("INSERT OR IGNORE INTO sitemaps SELECT url FROM scanned.sitemaps")
                database.execute("INSERT INTO errors SELECT ? || char(9) || message FROM scanned.errors",
                                 (origin,))
            database.execute("DETACH DATABASE scanned")
            path.unlink()

    workers = ThreadPoolExecutor(max_workers=args.workers)
    try:
        entries = iter_domains(args.domains, args.file)
        while not cancelled.is_set():
            try:
                raw = next(entries)
            except StopIteration:
                break
            except (OSError, UnicodeError) as exc:
                record_error(f"Daftar domain {args.file}: {exc}")
                break
            if cancelled.is_set():
                break
            try:
                origin = domain_origin(raw)
            except ValueError as exc:
                display = raw.encode("utf-8", errors="backslashreplace").decode("utf-8")
                record_error(f"{display}\t{exc}")
                continue
            inserted = database.execute("INSERT OR IGNORE INTO origins (url) VALUES (?)", (origin,))
            if not inserted.rowcount:
                continue
            checked += 1
            path = scratch / f"domain-{checked}.db"
            task = workers.submit(scan_domain, origin, extra, download, path, cancelled, robots)
            pending[task] = origin
            if len(pending) >= args.workers:
                collect_finished()
        while pending:
            collect_finished()
    finally:
        cancelled.set()
        workers.shutdown(wait=True, cancel_futures=True)

    if not checked and not database.execute("SELECT 1 FROM errors LIMIT 1").fetchone():
        record_error("Daftar domain kosong.")
    database.commit()
    return checked


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domains", nargs="*", metavar="DOMAIN",
                        help="Satu atau beberapa domain, misalnya example.com example.org")
    parser.add_argument("--file", metavar="FILE",
                        help="Baca satu domain per baris dari file teks. Gunakan - untuk stdin.")
    parser.add_argument("--workers", type=int, default=4, metavar="N",
                        help="Jumlah maksimum domain yang diperiksa bersamaan (default 4)")
    parser.add_argument("--sitemap", action="append", default=[], metavar="URL",
                        help="Tambahkan alamat sitemap awal untuk mode satu domain. Dapat diulang.")
    parser.add_argument("--output", type=Path, default=Path("hasil-sitemap"), metavar="FOLDER",
                        help="Folder induk hasil (default hasil-sitemap)")
    parser.add_argument("--timeout", type=float, default=15, metavar="DETIK",
                        help="Batas waktu operasi jaringan (default 15 detik)")
    parser.add_argument("--retries", type=int, default=2, metavar="N",
                        help="Jumlah percobaan ulang untuk kegagalan sementara (default 2)")
    parser.add_argument("--ignore-robots", action="store_true",
                        help="Abaikan Disallow/Allow robots.txt; sitemap tetap diambil")
    args = parser.parse_intermixed_args(argv)
    if not args.domains and args.file is None:
        parser.error("Masukkan domain atau gunakan --file FILE")
    if args.workers < 1:
        parser.error("--workers minimal 1")
    if not 0 < args.timeout <= MAX_TIMEOUT or args.retries < 0:
        parser.error(f"--timeout harus lebih dari 0 dan maksimal {MAX_TIMEOUT} detik, --retries minimal 0")
    single = len(args.domains) == 1 and args.file is None
    if args.sitemap and not single:
        parser.error("--sitemap memerlukan satu domain tanpa --file")
    label = "bulk"
    extra = []
    if single:
        try:
            origin = domain_origin(args.domains[0])
            extra = [normalize_url(url, origin + "/") for url in args.sitemap]
            label = re.sub(r"[^\w.-]", "_", urlsplit(origin).netloc)[:100]
        except ValueError as exc:
            parser.error(str(exc))

    # Satu host dapat dirujuk oleh beberapa domain dalam batch yang sama.
    cooldowns = {}
    lock = Lock()
    cancelled = Event()
    robots = RobotsGate(cancelled, ignore=args.ignore_robots)

    def download(url):
        if cancelled.is_set():
            raise CancelledError()
        host = urlsplit(url)[:2]
        with lock:
            until = cooldowns.get(host, 0)
            if until > monotonic():
                raise ValueError("Ditunda oleh server (Retry-After).")
            cooldowns.pop(host, None)
        try:
            result = fetch(url, timeout=args.timeout, retries=args.retries, cancel_event=cancelled,
                           before_followup=robots.before_request)
            if cancelled.is_set():
                raise CancelledError()
            return result
        except HTTPError as exc:
            header = exc.headers.get("Retry-After") if exc.headers else None
            if exc.code in (429, 503) and header:
                delay = retry_after_seconds(header)
                if delay > 0:
                    target = urlsplit(exc.geturl())[:2]
                    with lock:
                        cooldowns[target] = max(cooldowns.get(target, 0), monotonic() + delay)
            raise

    try:
        args.output.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as scratch:
            with closing(sqlite3.connect(Path(scratch) / "results.db")) as database:
                checked = collect_batch(database, args, extra, download, Path(scratch), cancelled, robots)
                prefix = f"{label}-{datetime.now():%Y%m%d-%H%M%S}-"
                result = (args.output / (prefix + uuid4().hex)).resolve()
                with tempfile.TemporaryDirectory(prefix=".ekspor-", dir=args.output) as temp:
                    staging = Path(temp) / "hasil"
                    staging.mkdir()
                    for name, query in (
                        ("sitemaps", "SELECT url FROM sitemaps ORDER BY url"),
                        ("urls", "SELECT url FROM pages ORDER BY url"),
                        ("errors", "SELECT message FROM errors ORDER BY message"),
                    ):
                        rows = database.execute(query)
                        write_lines(staging / (name + ".txt"), (row[0] for row in rows))
                    if not single:
                        with (staging / "domains.txt").open("w", encoding="utf-8", newline="\n") as report:
                            report.write("domain\tstatus\tsitemap\turl_halaman\tkesalahan\n")
                            for url, maps, pages, errors in database.execute("SELECT * FROM origins ORDER BY url"):
                                status = "gagal" if not maps else ("parsial" if errors else "berhasil")
                                report.write(f"{url}\t{status}\t{maps}\t{pages}\t{errors}\n")
                    staging.rename(result)
                found = database.execute("SELECT COUNT(*) FROM sitemaps").fetchone()[0]
                count = database.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
                has_errors = database.execute("SELECT 1 FROM errors LIMIT 1").fetchone()
    except KeyboardInterrupt:
        print("Pemeriksaan dihentikan.", file=sys.stderr)
        return 130
    except DomainScanError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error) as exc:
        print(f"Gagal menyimpan hasil: {exc}", file=sys.stderr)
        return 1

    print(f"{checked} domain diperiksa, {found} sitemap, {count} URL halaman unik.")
    print(f"Daftar sitemap: {result / 'sitemaps.txt'}")
    print(f"Daftar halaman: {result / 'urls.txt'}")
    if has_errors:
        print(f"Rincian kegagalan: {result / 'errors.txt'}", file=sys.stderr)
    if not found:
        return 1
    return 2 if has_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
