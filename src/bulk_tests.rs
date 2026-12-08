use super::{Client, Response};
use crate::{run_with_client, Options};
use flate2::{write::GzEncoder, Compression};
use std::collections::HashMap;
use std::fs;
use std::io::Write;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use url::Url;

fn ok(body: impl AsRef<[u8]>) -> Response {
    Response {
        status: 200,
        body: body.as_ref().to_vec(),
        ..Default::default()
    }
}

fn routes(url: &Url, partial: bool) -> Response {
    match (url.host_str().unwrap(), url.path()) {
        ("one.test", "/robots.txt") => ok("Sitemap: /root.xml\nSitemap: /root.xml"),
        ("one.test", "/root.xml") => ok(b"<sitemapindex>
            <sitemap><loc>https://one.test/root.xml</loc></sitemap>
            <sitemap><loc>https://one.test/branch.xml</loc></sitemap>
            <sitemap><loc>https://one.test/branch.xml</loc></sitemap>
            <sitemap><loc>https://one.test/redirect</loc></sitemap>
        </sitemapindex>"),
        ("one.test", "/branch.xml") => ok(b"<sitemapindex>
            <sitemap><loc>https://one.test/root.xml</loc></sitemap>
            <sitemap><loc>https://one.test/pages.gz</loc></sitemap>
        </sitemapindex>"),
        ("one.test", "/redirect") => Response { status: 302, location: Some("/pages.gz".into()), ..Default::default() },
        ("one.test", "/pages.gz") => {
            let mut data = GzEncoder::new(Vec::new(), Compression::default());
            data.write_all(b"<urlset>
                <url><loc>https://one.test/item</loc></url>
                <url><loc>https://one.test/item</loc></url>
                <url><loc>https://shared.test/item</loc></url>
            </urlset>").unwrap();
            ok(data.finish().unwrap())
        }
        ("two.test", "/robots.txt") if partial => ok("User-agent: SitemapBot\nDisallow: /secret\nSitemap: /bad-pages\nSitemap: /bad-index\nSitemap: /secret\nSitemap: https://limits.test/first\nSitemap: https://limits.test/second"),
        ("two.test", "/sitemap.xml") => ok("https://shared.test/item\nhttps://two.test/item\n"),
        ("two.test", "/bad-pages") => ok("<urlset><url><loc>https://two.test/discard</loc></url>"),
        ("two.test", "/bad-index") => ok("<sitemapindex><sitemap><loc>https://two.test/orphan</loc></sitemap>"),
        ("limits.test", "/first") => Response { status: 429, retry_after: Some("120".into()), ..Default::default() },
        _ => Response { status: 404, ..Default::default() },
    }
}

fn verify_bulk(partial: bool) {
    let temp = tempfile::tempdir().unwrap();
    let input = temp.path().join("domains.txt");
    fs::write(
        &input,
        "\u{feff}# source\r\none.test\r\nTWO.test\nhttps://ONE.test:443\n",
    )
    .unwrap();
    let output = temp.path().join("result");
    let options = Options {
        domains: vec!["two.test".into()],
        file: Some(input.to_str().unwrap().into()),
        extra: vec![],
        workers: 2,
        timeout: Duration::from_secs(1),
        retries: 1,
        ignore_robots: false,
        output: output.clone(),
    };
    let requests = Arc::new(Mutex::new(HashMap::<String, usize>::new()));
    let recorded = requests.clone();
    let mut client = Client::new(options.timeout, options.retries);
    client.fixture = Some(Box::new(move |url| {
        *recorded.lock().unwrap().entry(url.to_string()).or_default() += 1;
        routes(url, partial)
    }));

    assert_eq!(
        run_with_client(options, &client).unwrap(),
        if partial { 2 } else { 0 }
    );
    let runs: Vec<_> = fs::read_dir(&output)
        .unwrap()
        .map(|e| e.unwrap().path())
        .collect();
    assert_eq!(runs.len(), 1);
    let read = |name: &str| fs::read_to_string(runs[0].join(name)).unwrap();
    assert_eq!(read("sitemaps.txt"), "https://one.test/branch.xml\nhttps://one.test/pages.gz\nhttps://one.test/root.xml\nhttps://two.test/sitemap.xml\n");
    assert_eq!(
        read("urls.txt"),
        "https://one.test/item\nhttps://shared.test/item\nhttps://two.test/item\n"
    );

    let status = if partial {
        "parsial\t1\t2\t5"
    } else {
        "berhasil\t1\t2\t0"
    };
    assert_eq!(read("domains.txt"), format!("domain\tstatus\tsitemap\turl_halaman\tkesalahan\nhttps://one.test\tberhasil\t3\t2\t0\nhttps://two.test\t{status}\n"));
    let errors = read("errors.txt");
    let counts = requests.lock().unwrap();
    for path in [
        "https://one.test/robots.txt",
        "https://two.test/robots.txt",
        "https://one.test/root.xml",
        "https://one.test/branch.xml",
        "https://one.test/pages.gz",
        "https://one.test/redirect",
    ] {
        assert_eq!(counts.get(path), Some(&1), "{path}");
    }
    if partial {
        assert_eq!(errors.lines().count(), 5, "{errors}");
        for path in [
            "https://two.test/bad-pages",
            "https://two.test/bad-index",
            "https://two.test/secret",
            "https://limits.test/first",
            "https://limits.test/second",
        ] {
            assert!(
                errors.contains(&format!("https://two.test\t{path}\t")),
                "{errors}"
            );
        }
        assert!(errors.contains("Disallow: /secret"));
        assert!(errors.contains("HTTP 429"));
        assert!(errors.contains("Retry-After"));
        for url in [
            "https://two.test/orphan",
            "https://two.test/secret",
            "https://limits.test/second",
        ] {
            assert!(!counts.contains_key(url), "{url}");
        }
    } else {
        assert!(errors.is_empty(), "{errors}");
    }
}

#[test]
fn successful_bulk_crawl_exports_deduplicated_pages_and_final_sitemap_locations() {
    verify_bulk(false);
}

#[test]
fn partial_bulk_crawl_rolls_back_invalid_documents_and_preserves_other_sources() {
    verify_bulk(true);
}
