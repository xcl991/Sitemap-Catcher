use std::cmp::Reverse;
use std::time::Duration;
use url::{Position, Url};

fn unreserved(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || b"-._~".contains(&byte)
}

const HEX: &[u8] = b"0123456789ABCDEF";

// Match octets. An escaped reserved delimiter such as %2F differs from '/'.
fn comparison(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    while i < bytes.len() {
        let byte = bytes[i];
        if byte == b'%'
            && i + 2 < bytes.len()
            && bytes[i + 1..i + 3].iter().all(u8::is_ascii_hexdigit)
        {
            let value = u8::from_str_radix(&text[i + 1..i + 3], 16).unwrap();
            if unreserved(value) {
                out.push(value as char);
            } else {
                out.push('%');
                out.push(bytes[i + 1].to_ascii_uppercase() as char);
                out.push(bytes[i + 2].to_ascii_uppercase() as char);
            }
            i += 3;
        } else {
            if unreserved(byte) || b"/:?@!&'()+,;=%".contains(&byte) {
                out.push(byte as char);
            } else {
                out.push('%');
                out.push(HEX[(byte >> 4) as usize] as char);
                out.push(HEX[(byte & 15) as usize] as char);
            }
            i += 1;
        }
    }
    out
}

#[derive(Debug)]
struct Rule {
    original: String,
    pieces: Vec<String>,
    exact: bool,
    allow: bool,
    priority: usize,
}

impl Rule {
    fn new(pattern: &str, allow: bool) -> Self {
        let exact = pattern.ends_with('$');
        let pieces: Vec<_> = pattern
            .strip_suffix('$')
            .unwrap_or(pattern)
            .split('*')
            .map(comparison)
            .collect();
        let mut priority = pieces.len() - 1 + usize::from(exact);
        for part in &pieces {
            let bytes = part.as_bytes();
            let mut i = 0;
            while i < bytes.len() {
                priority += 1;
                if bytes[i] == b'%'
                    && i + 2 < bytes.len()
                    && bytes[i + 1..i + 3].iter().all(u8::is_ascii_hexdigit)
                {
                    i += 3;
                } else {
                    i += 1;
                }
            }
        }
        Self {
            original: pattern.to_owned(),
            pieces,
            exact,
            allow,
            priority,
        }
    }

    fn matches(&self, path: &str) -> bool {
        let Some(mut remaining) = path.strip_prefix(&self.pieces[0]) else {
            return false;
        };
        let mut rest = &self.pieces[1..];
        if rest.is_empty() {
            return !self.exact || remaining.is_empty();
        }
        if self.exact {
            let (suffix, middle) = rest.split_last().unwrap();
            let Some(before_suffix) = remaining.strip_suffix(suffix) else {
                return false;
            };
            remaining = before_suffix;
            rest = middle;
        }
        for piece in rest {
            let Some((_, tail)) = remaining.split_once(piece.as_str()) else {
                return false;
            };
            remaining = tail;
        }
        true
    }
}

#[derive(Debug, Default)]
pub(crate) struct Policy {
    rules: Vec<Rule>,
    pub delay: Duration,
}

impl Policy {
    pub fn has_effect(&self) -> bool {
        !self.delay.is_zero() || self.rules.iter().any(|rule| !rule.allow)
    }

    pub fn denied(&self, url: &Url) -> Option<&str> {
        if (url.path() == "/robots.txt" && url.query().unwrap_or("").is_empty())
            || self.rules.is_empty()
        {
            return None;
        }
        let path = comparison(&url[Position::BeforePath..Position::AfterQuery]);
        let best = self.rules.iter().find(|rule| rule.matches(&path))?;
        (!best.allow).then_some(best.original.as_str())
    }
}

pub(crate) fn parse(body: &[u8]) -> (Policy, Vec<String>) {
    let mut wildcard = Policy::default();
    let mut specific = Policy::default();
    let mut sitemaps = Vec::new();
    let mut has_specific = false;
    let mut selected = None;
    let mut started_rules = false;
    for line in String::from_utf8_lossy(body)
        .trim_start_matches('\u{feff}')
        .split(['\r', '\n'])
    {
        let Some((key, value)) = line.split('#').next().unwrap().split_once(':') else {
            continue;
        };
        let value = value.trim();
        match key.trim().to_ascii_lowercase().as_str() {
            "sitemap" => sitemaps.push(value.to_owned()),
            "user-agent" => {
                if started_rules {
                    selected = None;
                    started_rules = false;
                }
                if value.eq_ignore_ascii_case("SitemapBot") {
                    selected = Some(true);
                    has_specific = true;
                } else if value == "*" && selected.is_none() {
                    selected = Some(false);
                }
            }
            key @ ("allow" | "disallow" | "crawl-delay") => {
                started_rules = true;
                let group = match selected {
                    Some(true) => &mut specific,
                    Some(false) => &mut wildcard,
                    None => continue,
                };
                if key == "crawl-delay" {
                    if value.bytes().all(|b| b.is_ascii_digit() || b == b'.') {
                        if let Ok(seconds) = value.parse::<f64>() {
                            group.delay = group
                                .delay
                                .max(Duration::from_secs_f64(seconds.min(9_223_372_035.0)));
                        }
                    }
                } else if value.starts_with('/') || value.starts_with('*') {
                    group.rules.push(Rule::new(value, key == "allow"));
                }
            }
            _ => {}
        }
    }
    let mut result = if has_specific { specific } else { wildcard };
    result
        .rules
        .sort_by_key(|rule| Reverse((rule.priority, rule.allow)));
    (result, sitemaps)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matching_groups_are_merged_and_sitemaps_are_global() {
        let (policy, maps) = parse(b"User-Agent: *\nDisallow: /\nSitemap: a.xml\nUser-Agent: SitemapBot\nUser-agent: Other\nDisallow: /a*\nCrawl-delay: 1.5\nUser-agent: SITEMAPBOT\nAllow: /abc$\nDisallow: /abc$\nCrawl-delay: 0.5");
        let target = |path: &str| Url::parse(&format!("https://test{path}")).unwrap();
        assert_eq!(maps, ["a.xml"]);
        assert_eq!(policy.delay, Duration::from_millis(1500));
        assert_eq!(policy.denied(&target("/abc")), None);
        assert_eq!(policy.denied(&target("/abc?q")), Some("/a*"));
        assert_eq!(policy.denied(&target("/other")), None);
    }

    #[test]
    fn path_octets_wildcards_and_robots_exception() {
        let (policy, _) = parse("User-agent:*\nDisallow: /café\nDisallow: /a%2Ab\nDisallow: /x%2Fy\nDisallow: /robots.txt\nDisallow: /foo*/bar$".as_bytes());
        let denied = |p: &str| {
            policy
                .denied(&Url::parse(&format!("http://test{p}")).unwrap())
                .is_some()
        };
        for p in [
            "/caf%c3%a9",
            "/a*b",
            "/x%2fy",
            "/foo/a/bar",
            "/robots.txt?q",
        ] {
            assert!(denied(p));
        }
        for p in ["/x/y", "/robots.txt", "/foo/bar?q"] {
            assert!(!denied(p));
        }
    }
}
