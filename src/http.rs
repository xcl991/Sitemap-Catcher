use crate::robots::{self, Policy};
use curl::easy::{Easy, List};
use flate2::read::MultiGzDecoder;
use std::cell::{Cell, RefCell};
use std::collections::{HashMap, HashSet};
use std::fmt;
use std::io::Read;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime};
use url::{Position, Url};

const MAX_BYTES: usize = 50 * 1024 * 1024;
const MAX_REDIRECTS: usize = 10;

pub fn normalize(raw: &str, base: Option<&Url>) -> Result<Url, String> {
    let raw = raw.trim();
    if raw.is_empty() || raw.bytes().any(|b| b.is_ascii_control()) {
        return Err("URL kosong atau mengandung karakter kontrol".into());
    }
    let scheme = raw.split_once(':').filter(|(name, _)| {
        name.starts_with(|c: char| c.is_ascii_alphabetic())
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"+-.".contains(&b))
    });
    let reference = if let Some((name, rest)) = scheme {
        if !(name.eq_ignore_ascii_case("http") || name.eq_ignore_ascii_case("https"))
            || !rest.starts_with("//")
        {
            return Err("URL harus memiliki skema HTTP(S) dan nama host".into());
        }
        rest
    } else {
        raw
    };
    if let Some(after_slashes) = reference.strip_prefix("//") {
        let authority = after_slashes.split(['/', '?', '#']).next().unwrap_or("");
        if authority.is_empty() || authority.contains(['@', '\\']) {
            return Err("Otoritas URL tidak valid atau berisi kredensial".into());
        }
    }
    let encoded;
    let raw = if raw.contains('\\') {
        encoded = raw.replace('\\', "%5C");
        &encoded
    } else {
        raw
    };
    let mut url = Url::options()
        .base_url(base)
        .parse(raw)
        .map_err(|e| format!("URL tidak valid: {e}"))?;
    if !matches!(url.scheme(), "https" | "http")
        || !url.has_host()
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return Err("URL harus memiliki host HTTP(S) tanpa kredensial".into());
    }
    if let Some(url::Host::Domain(host)) = url.host() {
        let name = host.strip_suffix('.').unwrap_or(host);
        if name.len() > 253
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
            || name
                .split('.')
                .any(|label| label.is_empty() || label.len() > 63)
        {
            return Err("Nama host tidak valid".into());
        }
    }
    url.set_fragment(None);
    Ok(url)
}

#[derive(Debug)]
pub enum FetchError {
    Http(u16),
    Robots(String),
    Transfer(curl::Error),
    Other(String),
}

impl FetchError {
    pub fn status(&self) -> Option<u16> {
        match self {
            Self::Http(code) => Some(*code),
            _ => None,
        }
    }

    pub fn blocked(&self) -> bool {
        matches!(self, Self::Robots(_))
    }

    fn transient(&self) -> bool {
        match self {
            Self::Http(status) => matches!(status, 408 | 425 | 429 | 500 | 502 | 503 | 504),
            Self::Transfer(e) => matches!(e.code(), 7 | 16 | 18 | 28 | 52 | 55 | 56 | 92),
            _ => false,
        }
    }
}

impl fmt::Display for FetchError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Http(status) => write!(f, "HTTP {status}"),
            Self::Robots(msg) | Self::Other(msg) => f.write_str(msg),
            Self::Transfer(error) => write!(f, "{error}"),
        }
    }
}

impl std::error::Error for FetchError {}
impl From<curl::Error> for FetchError {
    fn from(err: curl::Error) -> Self {
        Self::Transfer(err)
    }
}

fn check_cancel() -> Result<(), FetchError> {
    if crate::cancelled() {
        Err(FetchError::Other("Dibatalkan".into()))
    } else {
        Ok(())
    }
}

fn wait_for(delay: Duration) -> Result<(), FetchError> {
    let start = Instant::now();
    loop {
        check_cancel()?;
        let remaining = delay.saturating_sub(start.elapsed());
        if remaining.is_zero() {
            return Ok(());
        }
        thread::sleep(remaining.min(Duration::from_millis(100)));
    }
}

#[derive(Default)]
struct OriginState {
    policy: Policy,
    last_start: Option<Instant>,
    cooldown: Option<(Instant, Duration)>,
}

pub struct Client {
    timeout: Duration,
    retries: u32,
    ignore_robots: bool,
    origins: Mutex<HashMap<String, Arc<Mutex<OriginState>>>>,
    #[cfg(test)]
    fixture: Option<Fixture>,
}

#[cfg(test)]
type Fixture = Box<dyn Fn(&Url) -> Response + Send + Sync>;

impl Client {
    pub fn new(timeout: Duration, retries: u32) -> Self {
        Self {
            timeout,
            retries,
            ignore_robots: false,
            origins: Mutex::new(HashMap::new()),
            #[cfg(test)]
            fixture: None,
        }
    }

    pub fn set_ignore_robots(&mut self, ignore: bool) {
        self.ignore_robots = ignore;
    }

    fn state_for(&self, url: &Url) -> Arc<Mutex<OriginState>> {
        self.origins
            .lock()
            .unwrap()
            .entry(url[..Position::BeforePath].to_owned())
            .or_default()
            .clone()
    }

    pub fn install_robots(&self, origin: &Url, body: &[u8]) -> Vec<String> {
        let (policy, maps) = robots::parse(body);
        let state = if policy.has_effect() {
            self.state_for(origin)
        } else {
            // An origin that publishes only sitemap declarations or Allow rules
            // needs no shared state. Preserve any cooldown from an earlier request.
            let known = self
                .origins
                .lock()
                .unwrap()
                .get(&origin[..Position::BeforePath])
                .cloned();
            let Some(state) = known else { return maps };
            state
        };
        let mut state = state.lock().unwrap();
        state.last_start = (!policy.delay.is_zero()).then(Instant::now);
        state.policy = policy;
        maps
    }

    fn before(&self, url: &Url) -> Result<(), FetchError> {
        let origin = &url[..Position::BeforePath];
        let state = self.origins.lock().unwrap().get(origin).cloned();
        check_cancel()?;
        let Some(state) = state else { return Ok(()) };
        loop {
            let mut current = state.lock().unwrap();
            if let Some(rule) = current.policy.denied(url).filter(|_| !self.ignore_robots) {
                return Err(FetchError::Robots(format!(
                    "Ditolak oleh {origin}/robots.txt (Disallow: {rule})"
                )));
            }
            if let Some((since, delay)) = current.cooldown {
                if since.elapsed() < delay {
                    return Err(FetchError::Other(
                        "Ditunda oleh server (Retry-After).".into(),
                    ));
                }
                current.cooldown = None;
            }
            if let Some(last) = current.last_start {
                let wait = current.policy.delay.saturating_sub(last.elapsed());
                if !wait.is_zero() {
                    drop(current);
                    wait_for(wait)?;
                    continue;
                }
                current.last_start = Some(Instant::now());
            }
            return Ok(());
        }
    }

    fn cooldown(&self, url: &Url, delay: Duration) {
        let state = self.state_for(url);
        let mut state = state.lock().unwrap();
        let remaining = state.cooldown.map_or(Duration::ZERO, |(start, value)| {
            value.saturating_sub(start.elapsed())
        });
        state.cooldown = Some((Instant::now(), delay.max(remaining)));
    }

    pub fn get(&self, url: &Url) -> Result<(Url, Vec<u8>), FetchError> {
        #[cfg(test)]
        if let Some(fixture) = self.fixture.as_ref() {
            return self.get_with(url, |target| Ok(fixture(target)));
        }
        self.get_with(url, |target| transfer(target, self.timeout))
    }

    fn get_with(
        &self,
        url: &Url,
        mut send: impl FnMut(&Url) -> Result<Response, FetchError>,
    ) -> Result<(Url, Vec<u8>), FetchError> {
        let mut target = normalize(url.as_str(), None).map_err(FetchError::Other)?;
        let mut visited = HashSet::from([target.clone()]);
        let mut attempts = 0;
        loop {
            self.before(&target)?;
            let mut retry = None;
            let error = match send(&target) {
                Ok(response) if (200..300).contains(&response.status) => {
                    let data = response.document(MAX_BYTES)?;
                    return Ok((target, data));
                }
                Ok(response)
                    if matches!(response.status, 301 | 302 | 303 | 307 | 308)
                        && response.location.is_some() =>
                {
                    target = normalize(response.location.as_deref().unwrap(), Some(&target))
                        .map_err(FetchError::Other)?;
                    if visited.len() > MAX_REDIRECTS || !visited.insert(target.clone()) {
                        return Err(FetchError::Other(
                            "Batas atau siklus pengalihan HTTP".into(),
                        ));
                    }
                    continue;
                }
                Ok(response) => {
                    retry = response.retry_after.as_deref().and_then(retry_after);
                    if matches!(response.status, 429 | 503) {
                        if let Some(delay) = retry.filter(|d| !d.is_zero()) {
                            self.cooldown(&target, delay);
                        }
                    }
                    FetchError::Http(response.status)
                }
                Err(error) => error,
            };
            let delay = retry.unwrap_or_else(|| Duration::from_millis(500 << attempts.min(4)));
            if attempts >= self.retries || !error.transient() || delay > Duration::from_secs(10) {
                return Err(error);
            }
            attempts += 1;
            wait_for(delay)?;
        }
    }
}

fn retry_after(text: &str) -> Option<Duration> {
    let text = text.trim();
    if !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit()) {
        return Some(Duration::from_secs(text.parse().unwrap_or(u64::MAX)));
    }
    let until = httpdate::parse_http_date(text).ok()?;
    Some(until.duration_since(SystemTime::now()).unwrap_or_default())
}

#[derive(Default)]
struct Response {
    status: u16,
    location: Option<String>,
    retry_after: Option<String>,
    content_range: Option<String>,
    body: Vec<u8>,
}

impl Response {
    fn document(mut self, limit: usize) -> Result<Vec<u8>, FetchError> {
        if self.status == 206
            && !self
                .content_range
                .as_deref()
                .is_some_and(|range| full_range(range, self.body.len()))
        {
            return Err(FetchError::Other(
                "Server hanya mengirim sebagian dokumen (HTTP 206)".into(),
            ));
        }
        for _ in 0..2 {
            if !self.body.starts_with(&[0x1f, 0x8b]) {
                break;
            }
            let mut data = Vec::new();
            MultiGzDecoder::new(&self.body[..])
                .take(limit as u64 + 1)
                .read_to_end(&mut data)
                .map_err(|e| FetchError::Other(format!("Dokumen gzip rusak: {e}")))?;
            if data.len() > limit {
                return Err(too_large());
            }
            self.body = data;
        }
        Ok(self.body)
    }
}

fn full_range(value: &str, size: usize) -> bool {
    let mut tokens = value.split_ascii_whitespace();
    if !tokens
        .next()
        .is_some_and(|v| v.eq_ignore_ascii_case("bytes"))
    {
        return false;
    }
    let Some((range, total)) = tokens.next().and_then(|v| v.split_once('/')) else {
        return false;
    };
    let Some((start, end)) = range.split_once('-') else {
        return false;
    };
    size > 0
        && tokens.next().is_none()
        && start.parse::<usize>() == Ok(0)
        && end.parse::<usize>() == Ok(size - 1)
        && total.parse::<usize>() == Ok(size)
}

fn too_large() -> FetchError {
    FetchError::Other("Ukuran dokumen melebihi 50 MiB".into())
}

thread_local! {
    // Reset options per request and keep libcurl's DNS and connection cache per worker.
    static EASY: RefCell<Easy> = RefCell::new(Easy::new());
}

fn transfer(url: &Url, timeout: Duration) -> Result<Response, FetchError> {
    EASY.with(|handle| {
        let mut easy = handle.borrow_mut();
        easy.reset();
        easy.url(url.as_str())?;
        easy.useragent("SitemapBot/1.0")?;
        easy.timeout(timeout.max(Duration::from_millis(1)))?;
        easy.max_filesize(MAX_BYTES as u64)?;
        easy.progress(true)?;
        // libcurl handles scheme-specific proxies, ALL_PROXY and NO_PROXY.
        // Match Python for uppercase HTTP_PROXY outside a CGI environment.
        if url.scheme() == "http"
            && std::env::var_os("http_proxy").is_none()
            && std::env::var_os("REQUEST_METHOD").is_none()
        {
            if let Ok(proxy) = std::env::var("HTTP_PROXY") {
                easy.proxy(&proxy)?;
            }
        }
        let mut request_headers = List::new();
        request_headers.append("Accept-Encoding: gzip")?;
        easy.http_headers(request_headers)?;
        let mut response = Response::default();
        let status = Cell::new(0);
        let too_big = Cell::new(false);
        let performed = {
            let mut request = easy.transfer();
            request.progress_function(|_, _, _, _| !crate::cancelled())?;
            request.header_function(|line| {
                let line = String::from_utf8_lossy(line);
                let line = line.trim_end_matches(['\r', '\n']);
                if line.starts_with("HTTP/") {
                    status.set(
                        line.split_ascii_whitespace()
                            .nth(1)
                            .and_then(|s| s.parse::<u16>().ok())
                            .unwrap_or(0),
                    );
                    response.location = None;
                    response.retry_after = None;
                    response.content_range = None;
                } else if let Some((name, value)) = line.split_once(':') {
                    let value = value.trim();
                    if name.eq_ignore_ascii_case("Location") {
                        response.location = Some(value.to_owned());
                    } else if name.eq_ignore_ascii_case("Retry-After") {
                        response.retry_after = Some(value.to_owned());
                    } else if name.eq_ignore_ascii_case("Content-Range") {
                        response.content_range = Some(value.to_owned());
                    }
                }
                true
            })?;
            request.write_function(|data| {
                if status.get() >= 300 {
                    return Ok(0);
                }
                if data.len() > MAX_BYTES - response.body.len() {
                    too_big.set(true);
                    return Ok(0);
                }
                response.body.extend_from_slice(data);
                Ok(data.len())
            })?;
            request.perform()
        };
        check_cancel()?;
        if too_big.get() {
            return Err(too_large());
        }
        response.status = easy.response_code()? as u16;
        if let Err(error) = performed {
            // Error/redirect bodies are unnecessary; preserve the actual HTTP status and headers.
            if error.is_filesize_exceeded() && response.status < 300 {
                return Err(too_large());
            }
            if !((error.is_write_error() || error.is_filesize_exceeded()) && response.status >= 300)
            {
                return Err(error.into());
            }
        }
        Ok(response)
    })
}

#[cfg(test)]
#[path = "bulk_tests.rs"]
mod bulk_tests;

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::{write::GzEncoder, Compression};
    use std::io::Write;

    fn at(raw: &str) -> Url {
        normalize(raw, None).unwrap()
    }
    fn client() -> Client {
        Client::new(Duration::from_secs(5), 1)
    }

    #[test]
    fn normalize_validates_identity_and_resolves_children() {
        let base = at("https://BÜCHER.test:443/a/b.xml#one");
        assert_eq!(base.as_str(), "https://xn--bcher-kva.test/a/b.xml");
        assert_eq!(
            normalize("../café?q=a b#c", Some(&base)).unwrap().as_str(),
            "https://xn--bcher-kva.test/caf%C3%A9?q=a%20b"
        );
        for raw in [
            "ftp://site/a",
            "http:////other.test",
            "//",
            "http://a@b/",
            "http://@host",
            "http://hi\\other/",
            "http://[::1]foo",
            "https://a..test",
        ] {
            assert!(normalize(raw, Some(&base)).is_err(), "{raw}");
        }
    }

    fn gzip(bytes: &[u8]) -> Vec<u8> {
        let mut gz = GzEncoder::new(Vec::new(), Compression::default());
        gz.write_all(bytes).unwrap();
        gz.finish().unwrap()
    }

    #[test]
    fn compressed_members_double_gzip_and_limits() {
        let body = gzip(&[gzip(b"one"), gzip(b"two")].concat());
        let response = Response {
            status: 200,
            body,
            ..Default::default()
        };
        assert_eq!(response.document(64).unwrap(), b"onetwo");
        for body in [gzip(&[0; 100]), vec![0x1f, 0x8b]] {
            assert!(Response {
                status: 200,
                body,
                ..Default::default()
            }
            .document(32)
            .is_err());
        }
    }

    #[test]
    fn full_content_range_is_required() {
        for value in ["bytes 1-3/4", "bytes 0-1/3", "bytes 0-2/22", "bytes 0-2/*"] {
            assert!(!full_range(value, 3));
        }
        assert!(full_range("BYTES 0-2/3", 3));
    }

    #[test]
    fn sitemap_declarations_and_allow_only_sites_do_not_accumulate() {
        let client = client();
        for n in 0..100 {
            let origin = at(&format!("https://site{n}.test/"));
            let maps = client.install_robots(&origin, b"Sitemap: /a\nUser-agent: *\nAllow: /");
            assert_eq!(maps, ["/a"]);
            assert!(client.before(&origin).is_ok());
        }
        assert!(client.origins.lock().unwrap().is_empty());
    }

    #[test]
    fn cooldown_on_final_origin_is_shared_between_calls() {
        let client = client();
        let first = at("https://one.test/map");
        let final_url = at("https://two.test/map");
        let mut count = 0;
        let result = client.get_with(&first, |url| {
            count += 1;
            Ok(if *url == first {
                Response {
                    status: 302,
                    location: Some(final_url.to_string()),
                    ..Default::default()
                }
            } else {
                Response {
                    status: 429,
                    retry_after: Some("120".into()),
                    ..Default::default()
                }
            })
        });
        assert_eq!(count, 2);
        assert_eq!(result.unwrap_err().status(), Some(429));
        assert!(client
            .get_with(&final_url, |_| panic!("origin masih ditunda"))
            .is_err());
        assert!(client.before(&first).is_ok());
    }

    #[test]
    fn redirect_and_retries_check_rules_before_the_request() {
        let client = client();
        let origin = at("https://example.test");
        client.install_robots(&origin, b"User-agent: SitemapBot\nDisallow: /private");
        let mut count = 0;
        let result = client.get_with(&origin, |_| {
            count += 1;
            Ok(match count {
                1 => Response {
                    status: 503,
                    retry_after: Some("0".into()),
                    ..Default::default()
                },
                2 => Response {
                    status: 302,
                    location: Some("/private".into()),
                    ..Default::default()
                },
                _ => panic!("permintaan terlarang"),
            })
        });
        assert_eq!(count, 2);
        assert!(result.unwrap_err().blocked());
    }

    #[test]
    fn ignore_robots_fetches_disallowed_urls_but_keeps_crawl_delay() {
        let mut client = client();
        client.set_ignore_robots(true);
        let site = at("https://site.test/");
        client.install_robots(&site, b"User-agent: *\nCrawl-delay: .02\nDisallow: /");
        let start = Instant::now();
        assert!(client.before(&at("https://site.test/hidden")).is_ok());
        assert!(start.elapsed() >= Duration::from_millis(20));
        assert!(client.before(&at("https://site.test/other")).is_ok());
    }

    #[test]
    fn concurrent_workers_reserve_separate_starts_for_the_same_origin() {
        let client = client();
        let site = at("https://site.test/");
        let start = Instant::now();
        client.install_robots(&site, b"User-agent: *\rCrawl-delay: .02\rDisallow: /hidden");
        thread::scope(|scope| {
            let first = scope.spawn(|| client.before(&site));
            let second = scope.spawn(|| client.before(&site));
            first.join().unwrap().unwrap();
            second.join().unwrap().unwrap();
        });
        assert!(start.elapsed() >= Duration::from_millis(40));
        assert!(client
            .before(&at("https://site.test/hidden"))
            .unwrap_err()
            .blocked());
        assert!(client.before(&at("https://site.test:8443/hidden")).is_ok());
    }

    #[test]
    fn expired_http_date_is_immediate_and_huge_value_saturates() {
        assert_eq!(
            retry_after("Sun, 06 Nov 1994 08:49:37 GMT"),
            Some(Duration::ZERO)
        );
        assert_eq!(retry_after("bad"), None);
        assert_eq!(
            retry_after(&"9".repeat(1000)),
            Some(Duration::from_secs(u64::MAX))
        );
    }
}
