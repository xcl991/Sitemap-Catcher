mod crawl;
mod http;
mod parser;
mod robots;

use rusqlite::{Connection, OptionalExtension};
use std::{
    env, fs,
    io::{self, BufRead, BufReader, BufWriter, Write},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc, Mutex,
    },
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tempfile::{Builder, TempDir};
use url::Url;

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
static INTERRUPTED: AtomicBool = AtomicBool::new(false);
static STOP: AtomicBool = AtomicBool::new(false);
pub(crate) fn cancelled() -> bool {
    STOP.load(Ordering::Relaxed)
}
const HELP: &str = "\
sitemap-bot — temukan sitemap dan ekspor URL unik.

Penggunaan:
  sitemap-bot DOMAIN [DOMAIN ...]
  sitemap-bot --file domain.txt [--workers 4] [--output hasil-sitemap]
  sitemap-bot --file -                   Baca satu domain per baris dari stdin

Opsi:
  --file FILE         Daftar domain UTF-8; baris kosong dan komentar (#) diabaikan
  --sitemap URL       Sitemap tambahan untuk satu domain; dapat diulang
  --workers N         Domain simultan (default 4)
  --timeout DETIK     Timeout satu permintaan (default 15)
  --retries N         Percobaan ulang untuk gangguan sementara (default 2)
  --ignore-robots     Abaikan Disallow/Allow robots.txt; sitemap tetap diambil
  --output FOLDER     Folder induk hasil (default hasil-sitemap)
  -h, --help          Bantuan
  -V, --version       Versi
";

struct Options {
    domains: Vec<String>,
    file: Option<String>,
    extra: Vec<String>,
    workers: usize,
    timeout: Duration,
    retries: u32,
    ignore_robots: bool,
    output: PathBuf,
}

fn options() -> Result<Option<Options>> {
    let mut o = Options {
        domains: vec![],
        file: None,
        extra: vec![],
        workers: 4,
        timeout: Duration::from_secs(15),
        retries: 2,
        ignore_robots: false,
        output: "hasil-sitemap".into(),
    };
    let mut args = env::args_os()
        .skip(1)
        .map(|arg| arg.into_string().map_err(|_| "Argumen harus berupa UTF-8"))
        .collect::<std::result::Result<Vec<_>, _>>()?
        .into_iter();
    while let Some(arg) = args.next() {
        let (flag, inline) = arg
            .split_once('=')
            .map_or((arg.as_str(), None), |(a, b)| (a, Some(b)));
        let mut value = || -> Result<String> {
            inline
                .map(str::to_owned)
                .or_else(|| args.next())
                .ok_or_else(|| format!("{flag} memerlukan nilai").into())
        };
        match flag {
            "-h" | "--help" => {
                print!("{HELP}");
                return Ok(None);
            }
            "-V" | "--version" => {
                println!("sitemap-bot {}", env!("CARGO_PKG_VERSION"));
                return Ok(None);
            }
            "--file" => o.file = Some(value()?),
            "--output" => o.output = PathBuf::from(value()?),
            "--workers" => {
                o.workers = value()?.parse()?;
                if o.workers == 0 {
                    return Err("--workers minimal 1".into());
                }
            }
            "--retries" => o.retries = value()?.parse()?,
            "--ignore-robots" => o.ignore_robots = true,
            "--timeout" => {
                o.timeout = Duration::try_from_secs_f64(value()?.parse()?)?;
                if o.timeout < Duration::from_millis(1) || o.timeout.as_millis() > i32::MAX as u128
                {
                    return Err("--timeout harus antara 0,001 dan 2.147.483 detik".into());
                }
            }
            "--sitemap" => o.extra.push(value()?),
            "--" => {
                o.domains.extend(args);
                break;
            }
            _ if arg.starts_with('-') => return Err(format!("Opsi tidak dikenal: {arg}").into()),
            _ => o.domains.push(arg),
        }
    }
    if o.domains.is_empty() && o.file.is_none() {
        return Err("Masukkan domain atau --file FILE".into());
    }
    if !o.extra.is_empty() && (o.domains.len() != 1 || o.file.is_some()) {
        return Err("--sitemap memerlukan satu domain tanpa --file".into());
    }
    if o.domains.len() == 1 && o.file.is_none() {
        let base = origin(&o.domains[0])?;
        for seed in &o.extra {
            http::normalize(seed, Some(&base))?;
        }
    }
    Ok(Some(o))
}

fn origin(raw: &str) -> Result<Url> {
    let raw = raw.trim();
    let full = if raw.contains("://") {
        raw.to_owned()
    } else {
        format!("https://{raw}")
    };
    let u = http::normalize(&full, None)?;
    if u.path() != "/" || u.query().is_some() {
        return Err("Masukkan domain saja. Gunakan --sitemap untuk alamat dokumen.".into());
    }
    Ok(u)
}

fn add_domain(db: &Connection, raw: &str) -> Result<()> {
    let v = raw.trim();
    if v.is_empty() || v.starts_with('#') {
        return Ok(());
    }
    match origin(v) {
        Ok(u) => {
            db.execute(
                "INSERT OR IGNORE INTO origins(url) VALUES (?1)",
                [u.origin().ascii_serialization()],
            )?;
        }
        Err(e) => {
            db.execute("INSERT INTO errors VALUES (?1)", [format!("{v}\t{e}")])?;
        }
    }
    Ok(())
}

fn read_list(db: &Connection, source: &str, mut r: impl BufRead) -> Result<()> {
    let mut buf = Vec::new();
    let mut n = 0;
    while !cancelled() {
        buf.clear();
        match r.read_until(b'\n', &mut buf) {
            Ok(0) => break,
            Ok(_) => {
                n += 1;
                match std::str::from_utf8(&buf) {
                    Ok(s) => add_domain(
                        db,
                        if n == 1 {
                            s.trim_start_matches('\u{feff}')
                        } else {
                            s
                        },
                    )?,
                    Err(_) => {
                        db.execute(
                            "INSERT INTO errors VALUES (?1)",
                            [format!("{source} baris {n}: UTF-8 tidak valid")],
                        )?;
                    }
                }
            }
            Err(e) => {
                db.execute("INSERT INTO errors VALUES (?1)", [format!("{source}: {e}")])?;
                break;
            }
        }
    }
    Ok(())
}

fn merge(db: &mut Connection, path: &Path, id: i64) -> Result<()> {
    db.execute(
        "ATTACH DATABASE ?1 AS scanned",
        [path.to_str().ok_or("Path database tidak valid")?],
    )?;
    let tx = db.transaction()?;
    tx.execute("UPDATE origins SET maps=(SELECT COUNT(*) FROM scanned.sitemaps),
        pages=(SELECT COUNT(*) FROM scanned.pages), errors=(SELECT COUNT(*) FROM scanned.errors) WHERE id=?1",[id])?;
    tx.execute_batch(
        "INSERT OR IGNORE INTO main.pages SELECT url FROM scanned.pages;
        INSERT OR IGNORE INTO main.sitemaps SELECT url FROM scanned.sitemaps;",
    )?;
    tx.execute("INSERT INTO main.errors SELECT o.url || char(9) || e.message FROM scanned.errors e, main.origins o WHERE o.id=?1",[id])?;
    tx.commit()?;
    db.execute_batch("DETACH DATABASE scanned")?;
    fs::remove_file(path)?;
    Ok(())
}

fn batch(
    db: &mut Connection,
    scratch: &Path,
    o: &Options,
    extra: &[Url],
    count: usize,
    client: &http::Client,
) -> Result<()> {
    let workers = o.workers.min(count);
    let gui_progress = env::var_os("SITEMAP_BOT_GUI").as_deref() == Some("1".as_ref());
    if gui_progress {
        let _ = writeln!(io::stderr().lock(), "SITEMAP_PROGRESS\t0\t{count}\t0\t0\t");
    }
    thread::scope(|scope| -> Result<()> {
        let (send, recv) = mpsc::sync_channel::<(i64, String)>(workers);
        let recv = std::sync::Arc::new(Mutex::new(recv));
        let (results, completed) = mpsc::channel();
        for _ in 0..workers {
            let (rx, tx, http) = (recv.clone(), results.clone(), client);
            thread::Builder::new().spawn_scoped(scope, move || {
                while !cancelled() {
                    let Ok(job) = rx.lock().expect("antrean").recv() else {
                        break;
                    };
                    let (id, origin) = job;
                    let path = scratch.join(format!("domain-{id}.db"));
                    let res = Url::parse(&origin)
                        .map_err(|e| e.to_string())
                        .and_then(|u| crawl::scan(&u, extra, http, &path));
                    if tx.send((id, path, res)).is_err() {
                        break;
                    }
                }
            })?;
        }
        drop(results);
        let mut last = 0;
        let mut active = 0;
        let mut finished = 0;
        let outcome = (|| -> Result<()> {
            loop {
                if cancelled() {
                    return Err("Pemeriksaan dihentikan".into());
                }
                while active < workers && last >= 0 {
                    let next = db
                        .query_row(
                            "SELECT id,url FROM origins WHERE id>?1 ORDER BY id LIMIT 1",
                            [last],
                            |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)),
                        )
                        .optional()?;
                    if let Some((id, url)) = next {
                        send.send((id, url))?;
                        last = id;
                        active += 1;
                    } else {
                        last = -1;
                    }
                }
                if active == 0 {
                    break;
                }
                let (id, path, res) = completed.recv()?;
                res.map_err(|e| format!("Gagal memeriksa domain #{id}: {e}"))?;
                merge(db, &path, id)?;
                finished += 1;
                if gui_progress {
                    let (origin, maps, pages): (String, i64, i64) = db.query_row(
                        "SELECT url, maps, pages FROM origins WHERE id = ?1",
                        [id],
                        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
                    )?;
                    let _ = writeln!(
                        io::stderr().lock(),
                        "SITEMAP_PROGRESS\t{finished}\t{count}\t{maps}\t{pages}\t{origin}"
                    );
                }
                active -= 1;
            }
            Ok(())
        })();
        if outcome.is_err() {
            STOP.store(true, Ordering::Relaxed);
        }
        drop(send);
        outcome
    })
}

fn export(db: &Connection, output: &Path, label: &str, bulk: bool) -> Result<PathBuf> {
    let stage = Builder::new().prefix(".ekspor-").tempdir_in(output)?;
    for (name, query) in [
        ("sitemaps", "SELECT url FROM sitemaps ORDER BY url"),
        ("urls", "SELECT url FROM pages ORDER BY url"),
        ("errors", "SELECT message FROM errors ORDER BY message"),
    ] {
        let mut w = BufWriter::new(fs::File::create(stage.path().join(format!("{name}.txt")))?);
        let mut stmt = db.prepare(query)?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            if cancelled() {
                return Err("Pemeriksaan dihentikan".into());
            }
            writeln!(w, "{}", row.get_ref(0)?.as_str()?)?;
        }
        w.flush()?;
    }
    if bulk {
        let mut w = BufWriter::new(fs::File::create(stage.path().join("domains.txt"))?);
        writeln!(w, "domain\tstatus\tsitemap\turl_halaman\tkesalahan")?;
        let mut stmt = db.prepare("SELECT url,maps,pages,errors FROM origins ORDER BY url")?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            if cancelled() {
                return Err("Pemeriksaan dihentikan".into());
            }
            let (url, m, p, e): (String, i64, i64, i64) =
                (row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?);
            let status = if m == 0 {
                "gagal"
            } else if e > 0 {
                "parsial"
            } else {
                "berhasil"
            };
            writeln!(w, "{url}\t{status}\t{m}\t{p}\t{e}")?;
        }
        w.flush()?;
    }
    let stamp = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
    let nonce = stage.path().file_name().unwrap().to_string_lossy();
    let dest = output.join(format!(
        "{label}-{stamp}-{}",
        nonce.trim_start_matches(".ekspor-")
    ));
    if cancelled() {
        return Err("Pemeriksaan dihentikan".into());
    }
    fs::rename(stage.path(), &dest)?;
    Ok(dest)
}

fn run(o: Options) -> Result<i32> {
    let mut client = http::Client::new(o.timeout, o.retries);
    client.set_ignore_robots(o.ignore_robots);
    run_with_client(o, &client)
}

#[cfg(windows)]
fn windows_report_label(host: String) -> String {
    // DOS device names stay reserved even when a suffix follows the first dot.
    let stem = host.split('.').next().unwrap_or("").to_ascii_uppercase();
    let numbered_device = stem
        .strip_prefix("COM")
        .or_else(|| stem.strip_prefix("LPT"))
        .is_some_and(|n| matches!(n.as_bytes(), [b'1'..=b'9']));
    if numbered_device || matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL") {
        format!("domain-{host}")
    } else {
        host
    }
}

fn run_with_client(o: Options, client: &http::Client) -> Result<i32> {
    let bulk = o.file.is_some() || o.domains.len() != 1;
    let mut extra = vec![];
    let mut label = "bulk".to_string();
    if !bulk {
        let u = origin(&o.domains[0])?;
        for s in &o.extra {
            extra.push(http::normalize(s, Some(&u))?);
        }
        label = u
            .host_str()
            .unwrap_or("domain")
            .chars()
            .take(100)
            .map(|c| {
                if c.is_ascii_alphanumeric() || c == '.' || c == '-' {
                    c
                } else {
                    '_'
                }
            })
            .collect();
        #[cfg(windows)]
        {
            label = windows_report_label(label);
        }
    }
    fs::create_dir_all(&o.output)?;
    let output = o.output.canonicalize()?;
    let scratch = TempDir::new()?;
    let mut db = Connection::open(scratch.path().join("bulk.db"))?;
    db.execute_batch("CREATE TABLE origins(id INTEGER PRIMARY KEY,url TEXT NOT NULL UNIQUE,maps INTEGER,pages INTEGER,errors INTEGER);
        CREATE TABLE pages(url TEXT PRIMARY KEY) WITHOUT ROWID;
        CREATE TABLE sitemaps(url TEXT PRIMARY KEY) WITHOUT ROWID; CREATE TABLE errors(message TEXT NOT NULL);")?;
    let tx = db.transaction()?;
    for s in &o.domains {
        add_domain(&tx, s)?;
    }
    if let Some(path) = &o.file {
        if path == "-" {
            read_list(&tx, "stdin", io::stdin().lock())?;
        } else {
            match fs::File::open(path) {
                Ok(f) => read_list(&tx, path, BufReader::new(f))?,
                Err(e) => {
                    tx.execute("INSERT INTO errors VALUES (?1)", [format!("{path}: {e}")])?;
                }
            }
        }
    }
    tx.commit()?;
    let count: usize = db.query_row("SELECT COUNT(*) FROM origins", [], |r| r.get(0))?;
    if count == 0 {
        db.execute("INSERT INTO errors SELECT 'Daftar domain kosong.' WHERE NOT EXISTS (SELECT 1 FROM errors)",[])?;
    }
    batch(&mut db, scratch.path(), &o, &extra, count, client)?;
    let (maps, pages, errors): (u64, u64, bool) = db.query_row(
        "SELECT (SELECT COUNT(*) FROM sitemaps),
        (SELECT COUNT(*) FROM pages), EXISTS(SELECT 1 FROM errors)",
        [],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    let dest = export(&db, &output, &label, bulk)?;
    if env::var_os("SITEMAP_BOT_GUI").as_deref() == Some("1".as_ref()) {
        let _ = writeln!(
            io::stderr().lock(),
            "SITEMAP_TOTAL\t{count}\t{maps}\t{pages}"
        );
        if let Ok(url) = Url::from_directory_path(&dest) {
            let _ = writeln!(io::stderr().lock(), "SITEMAP_RESULT\t{url}");
        }
    }
    println!("{count} domain diperiksa, {maps} sitemap, {pages} URL halaman unik.\nDaftar sitemap: {}\nDaftar halaman: {}",
        dest.join("sitemaps.txt").display(),dest.join("urls.txt").display());
    if errors {
        eprintln!("Rincian kegagalan: {}", dest.join("errors.txt").display());
    }
    Ok(if maps == 0 {
        1
    } else if errors {
        2
    } else {
        0
    })
}

fn interrupt_scan() {
    INTERRUPTED.store(true, Ordering::Relaxed);
    STOP.store(true, Ordering::Relaxed);
}

fn install_cancellation(_options: &Options) -> Result<()> {
    #[cfg(windows)]
    if env::var_os("SITEMAP_BOT_GUI").as_deref() == Some("1".as_ref())
        && env::var_os("SITEMAP_BOT_CANCEL_STDIN").as_deref() == Some("1".as_ref())
        && _options.file.as_deref().is_some_and(|path| path != "-")
    {
        // A GUI child has no console. Its parent keeps this pipe open until
        // completion and can request cancellation without killing the process.
        thread::Builder::new().name("gui-cancel".into()).spawn(|| {
            let input = io::stdin();
            for line in input.lock().lines() {
                match line {
                    Ok(command) if command.trim() != "cancel" => continue,
                    _ => break,
                }
            }
            interrupt_scan();
        })?;
        return Ok(());
    }
    ctrlc::set_handler(interrupt_scan)?;
    Ok(())
}

fn main() {
    let o = match options() {
        Ok(Some(v)) => v,
        Ok(None) => return,
        Err(e) => {
            eprintln!("{e}\nGunakan --help untuk bantuan.");
            std::process::exit(2)
        }
    };
    if let Err(e) = install_cancellation(&o) {
        eprintln!("Gagal memasang penangan interupsi: {e}");
        std::process::exit(1);
    }
    let res = run(o);
    let code = if INTERRUPTED.load(Ordering::Relaxed) {
        eprintln!("Pemeriksaan dihentikan.");
        130
    } else {
        match res {
            Ok(c) => c,
            Err(e) => {
                eprintln!("{e}");
                1
            }
        }
    };
    std::process::exit(code)
}

#[cfg(all(test, windows))]
mod windows_tests {
    use super::*;

    #[test]
    fn report_folders_work_with_device_named_hosts_and_canonical_paths() {
        assert_eq!(windows_report_label("aux.test".into()), "domain-aux.test");
        assert_eq!(windows_report_label("COM1.test".into()), "domain-COM1.test");
        assert_eq!(windows_report_label("company.test".into()), "company.test");
        for (path, url) in [
            (r"\\?\C:\Hasil saya\å", "file:///C:/Hasil%20saya/%C3%A5/"),
            (
                r"\\?\UNC\server\share\Hasil saya",
                "file://server/share/Hasil%20saya/",
            ),
        ] {
            assert_eq!(Url::from_directory_path(path).unwrap().as_str(), url);
        }
    }
}
