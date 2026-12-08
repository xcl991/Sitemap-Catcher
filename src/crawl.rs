use std::path::Path;

use rusqlite::{params, Connection, OptionalExtension, Result as SqlResult, Transaction};
use url::Url;

use crate::http::{normalize, Client};
use crate::parser::{homepage, parse, Kind, ParseError};

const COMMON_PATHS: &[&str] = &[
    "/sitemap.xml",
    "/sitemap_index.xml",
    "/sitemap-index.xml",
    "/sitemap.xml.gz",
    "/sitemap_index.xml.gz",
    "/sitemap-index.xml.gz",
    "/wp-sitemap.xml",
    "/sitemap.txt",
    "/sitemap.txt.gz",
    "/sitemap/sitemap.xml",
    "/sitemap/index.xml",
    "/sitemap",
    "/sitemap-pages.xml",
    "/?sitemap=index",
    "/?sitemap=1",
];

const SCHEMA: &str = "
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
    CREATE INDEX pending_jobs ON jobs (id) WHERE done = 0;";

const ENQUEUE: &str = "
    INSERT INTO jobs (url, required) VALUES (?1, ?2)
    ON CONFLICT(url) DO UPDATE SET required = 1
    WHERE excluded.required = 1 AND jobs.required = 0";

fn parsed(db: &Connection, url: &str) -> SqlResult<bool> {
    db.prepare_cached("SELECT EXISTS (SELECT 1 FROM sitemaps WHERE url = ?1)")?
        .query_row([url], |row| row.get(0))
}

fn record_error(db: &Connection, url: &Url, error: impl std::fmt::Display) -> SqlResult<()> {
    db.execute(
        "INSERT INTO errors VALUES (?1)",
        [format!("{url}\t{error}")],
    )?;
    Ok(())
}

fn enqueue(db: &Connection, url: &Url, required: bool) -> SqlResult<()> {
    db.prepare_cached(ENQUEUE)?
        .execute(params![url.as_str(), required])?;
    Ok(())
}

fn seed(db: &Connection, origin: &Url, extra: &[Url], client: &Client) -> SqlResult<()> {
    for url in extra {
        enqueue(db, url, true)?;
    }
    let robots = origin.join("/robots.txt").expect("HTTP(S) origin");
    match client.get(&robots) {
        Ok((final_url, body)) => {
            for raw in client.install_robots(origin, &body) {
                match normalize(&raw, Some(&final_url)) {
                    Ok(url) => enqueue(db, &url, true)?,
                    Err(error) => record_error(db, &robots, error)?,
                }
            }
        }
        Err(error) if matches!(error.status(), Some(404 | 410)) => {}
        Err(error) => record_error(db, &robots, error)?,
    }
    for path in COMMON_PATHS {
        enqueue(db, &origin.join(path).expect("static URL path"), false)?;
    }
    Ok(())
}

fn discover_homepage(db: &Connection, origin: &Url, client: &Client) -> SqlResult<()> {
    let root = origin.join("/").expect("HTTP(S) origin");
    match client.get(&root) {
        Ok((final_url, body)) => {
            for url in homepage(&body, &final_url) {
                enqueue(db, &url, true)?;
            }
        }
        Err(error) => {
            let reason = error.to_string();
            let reported = error.blocked()
                && db.query_row(
                    "SELECT EXISTS (SELECT 1 FROM jobs WHERE blocked AND failure = ?1)",
                    [&reason],
                    |row| row.get::<_, bool>(0),
                )?;
            if !reported {
                record_error(db, &root, reason)?;
            }
        }
    }
    Ok(())
}

// Roll back both the URLs and the queued children of a malformed document.
// A storage error is fatal to the scan even if the parser returns a document error.
fn store_document(
    db: &mut Transaction<'_>,
    url: &Url,
    body: &[u8],
) -> SqlResult<Result<(), ParseError>> {
    let point = db.savepoint()?;
    let mut storage_error = None;
    let parsed = {
        let mut page = point.prepare_cached("INSERT OR IGNORE INTO pages VALUES (?1)")?;
        let mut job = point.prepare_cached(ENQUEUE)?;
        parse(body, url, |kind, address| {
            if crate::cancelled() {
                return Err("Pemeriksaan dihentikan.".to_string());
            }
            let result = match kind {
                Kind::Sitemap => job.execute(params![address, true]),
                Kind::Page => page.execute([address]),
            };
            result.map(|_| ()).map_err(|error| {
                let message = error.to_string();
                storage_error = Some(error);
                message
            })
        })
    };
    if let Some(error) = storage_error {
        return Err(error);
    }
    if parsed.is_ok() {
        point.execute("INSERT INTO sitemaps VALUES (?1)", [url.as_str()])?;
        point.commit()?;
    } else {
        point.finish()?;
    }
    Ok(parsed)
}

fn process_job(db: &mut Transaction<'_>, id: i64, url: &Url, client: &Client) -> SqlResult<()> {
    db.prepare_cached("UPDATE jobs SET done = 1 WHERE id = ?1")?
        .execute([id])?;
    if parsed(db, url.as_str())? {
        return Ok(());
    }
    let (message, report, blocked) = match client.get(url) {
        Ok((final_url, body)) => {
            if parsed(db, final_url.as_str())? {
                return Ok(());
            }
            match store_document(db, &final_url, &body)? {
                Ok(()) => return Ok(()),
                Err(error) => (error.to_string(), error.recognized, false),
            }
        }
        Err(error) => (
            error.to_string(),
            matches!(error.status(), Some(429 | 503)),
            error.blocked(),
        ),
    };
    db.prepare_cached(
        "UPDATE jobs SET failure = ?1, required = MAX(required, ?2), blocked = ?3 WHERE id = ?4",
    )?
    .execute(params![message, report, blocked, id])?;
    Ok(())
}

fn summarize(db: &Connection) -> SqlResult<()> {
    db.execute_batch(
        "
        INSERT INTO errors
        SELECT url || char(9) || failure FROM jobs
        WHERE failure IS NOT NULL AND NOT blocked AND url NOT IN (SELECT url FROM sitemaps)
          AND (required OR NOT EXISTS (SELECT 1 FROM sitemaps));
        INSERT INTO errors
        SELECT COALESCE(MIN(CASE WHEN required THEN url END), MIN(url)) || char(9) ||
               failure || ' (' || COUNT(*) || ' alamat)'
        FROM jobs WHERE blocked AND (required OR NOT EXISTS (SELECT 1 FROM sitemaps))
        GROUP BY failure;",
    )
}

fn scan_to_db(
    origin: &Url,
    extra: &[Url],
    client: &Client,
    path: &Path,
) -> Result<(), Box<dyn std::error::Error>> {
    if !matches!(origin.scheme(), "http" | "https") || origin.host().is_none() {
        return Err("Domain harus berupa URL HTTP(S) dengan nama host.".into());
    }
    if crate::cancelled() {
        return Err("Pemeriksaan dihentikan.".into());
    }
    let mut connection = Connection::open(path)?;
    connection.execute_batch(SCHEMA)?;
    let mut db = connection.transaction()?;
    seed(&db, origin, extra, client)?;
    let mut tried_homepage = false;
    loop {
        if crate::cancelled() {
            return Err("Pemeriksaan dihentikan.".into());
        }
        let job: Option<(i64, String)> = db
            .prepare_cached("SELECT id, url FROM jobs WHERE done = 0 ORDER BY id LIMIT 1")?
            .query_row([], |row| Ok((row.get(0)?, row.get(1)?)))
            .optional()?;
        if let Some((id, address)) = job {
            process_job(&mut db, id, &Url::parse(&address)?, client)?;
        } else {
            let empty: bool =
                db.query_row("SELECT NOT EXISTS (SELECT 1 FROM sitemaps)", [], |r| {
                    r.get(0)
                })?;
            if tried_homepage || !empty {
                break;
            }
            tried_homepage = true;
            discover_homepage(&db, origin, client)?;
        }
    }
    summarize(&db)?;
    db.commit()?;
    Ok(())
}

pub fn scan(origin: &Url, extra: &[Url], client: &Client, db_path: &Path) -> Result<(), String> {
    scan_to_db(origin, extra, client, db_path).map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn database() -> Connection {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch(SCHEMA).unwrap();
        db
    }

    #[test]
    fn malformed_documents_rollback_pages_and_queued_children() {
        let mut conn = database();
        let mut db = conn.transaction().unwrap();
        let good = Url::parse("https://site.test/good").unwrap();
        let bad = Url::parse("https://site.test/bad").unwrap();
        let body = b"<urlset><url><loc>https://site.test/keep</loc></url></urlset>";
        assert!(store_document(&mut db, &good, body).unwrap().is_ok());
        for body in [
            &b"<urlset><url><loc>https://site.test/discard</loc></url>"[..],
            &b"<sitemapindex><sitemap><loc>https://site.test/orphan</loc></sitemap>"[..],
        ] {
            assert!(store_document(&mut db, &bad, body).unwrap().is_err());
        }
        assert!(parsed(&db, good.as_str()).unwrap());
        assert!(!parsed(&db, bad.as_str()).unwrap());
        let (pages, jobs): (u32, u32) = db
            .query_row(
                "SELECT (SELECT COUNT(*) FROM pages), (SELECT COUNT(*) FROM jobs)",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!((pages, jobs), (1, 0));
    }

    #[test]
    fn duplicate_children_and_cycle_do_not_reopen_finished_jobs() {
        let mut conn = database();
        let mut db = conn.transaction().unwrap();
        let root = Url::parse("https://site.test/map").unwrap();
        enqueue(&db, &root, false).unwrap();
        db.execute("UPDATE jobs SET done = 1", []).unwrap();
        let body = b"<sitemapindex>
            <sitemap><loc>https://site.test/map</loc></sitemap>
            <sitemap><loc>https://site.test/child</loc></sitemap>
            <sitemap><loc>https://site.test/child</loc></sitemap>
        </sitemapindex>";
        assert!(store_document(&mut db, &root, body).unwrap().is_ok());
        let (count, done, required): (i64, i64, i64) = db
            .query_row(
                "SELECT COUNT(*), SUM(done), SUM(required) FROM jobs",
                [],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .unwrap();
        assert_eq!((count, done, required), (2, 1, 2));
    }

    #[test]
    fn required_failures_remain_visible_and_blocked_jobs_are_grouped() {
        let conn = database();
        conn.execute_batch(
            "
            INSERT INTO sitemaps VALUES ('https://site.test/good');
            INSERT INTO jobs (url, required, done, blocked, failure) VALUES
              ('https://site.test/probe', 0, 1, 0, 'missing'),
              ('https://site.test/required', 1, 1, 0, 'missing'),
              ('https://site.test/a', 1, 1, 1, 'Disallow'),
              ('https://site.test/b', 1, 1, 1, 'Disallow');
        ",
        )
        .unwrap();
        summarize(&conn).unwrap();
        let mut messages = conn
            .prepare("SELECT message FROM errors ORDER BY message")
            .unwrap();
        let rows: Vec<String> = messages
            .query_map([], |row| row.get(0))
            .unwrap()
            .collect::<SqlResult<_>>()
            .unwrap();
        assert_eq!(
            rows,
            [
                "https://site.test/a\tDisallow (2 alamat)",
                "https://site.test/required\tmissing",
            ]
        );
    }

    #[test]
    fn parse_callback_storage_failure_is_fatal_to_scan() {
        let mut conn = database();
        conn.execute_batch(
            "CREATE TRIGGER no_write BEFORE INSERT ON pages
            BEGIN SELECT RAISE(ABORT, 'write failed'); END;",
        )
        .unwrap();
        let mut db = conn.transaction().unwrap();
        let url = Url::parse("https://site.test/map").unwrap();
        let result = store_document(&mut db, &url, b"https://site.test/page\n");
        assert!(result.is_err());
        assert!(!parsed(&db, url.as_str()).unwrap());
    }
}
