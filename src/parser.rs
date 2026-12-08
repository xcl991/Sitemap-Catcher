use crate::http::normalize;
use quick_xml::{events::Event, name::ResolveResult, reader::NsReader};
use scraper::{Html, Selector};
use std::{borrow::Cow, collections::HashSet, fmt};
use url::Url;

const MAX_DOCUMENT: usize = 50 * 1024 * 1024;
const MAX_DEPTH: usize = 256;
const MAX_URL: usize = 65_536;

#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub enum Kind {
    Sitemap,
    Page,
}

#[derive(Debug)]
pub struct ParseError {
    pub recognized: bool,
    message: String,
}

impl fmt::Display for ParseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for ParseError {}

fn error(known: bool, message: impl fmt::Display) -> ParseError {
    ParseError {
        recognized: known,
        message: message.to_string(),
    }
}

fn address(raw: &str, base: Option<&Url>) -> Result<Url, String> {
    if raw.chars().count() > MAX_URL {
        return Err("URL dalam sitemap terlalu panjang.".into());
    }
    let value = raw.trim();
    if value.is_empty() {
        return Err("Entri sitemap tidak memiliki URL.".into());
    }
    normalize(value, base)
}

fn has_web_scheme(value: &str) -> bool {
    ["https://", "http://"].iter().any(|scheme| {
        value
            .as_bytes()
            .get(..scheme.len())
            .is_some_and(|s| s.eq_ignore_ascii_case(scheme.as_bytes()))
    })
}

fn text_sitemap(
    body: &[u8],
    mut emit: impl FnMut(Kind, &str) -> Result<(), String>,
) -> Result<(), ParseError> {
    let mut found = false;
    for line in body.split(|&c| c == b'\n' || c == b'\r') {
        let raw = std::str::from_utf8(line)
            .map_err(|_| error(found, "Pengodean UTF-8 sitemap teks tidak valid."))?;
        if raw.chars().count() > MAX_URL {
            return Err(error(found, "Baris sitemap teks terlalu panjang."));
        }
        let value = raw.trim();
        if value.is_empty() {
            continue;
        }
        if !has_web_scheme(value) || value.chars().any(char::is_whitespace) {
            return Err(error(found, "Baris sitemap teks bukan URL HTTP(S)."));
        }
        let url = address(value, None).map_err(|e| error(found, e))?;
        found = true;
        emit(Kind::Page, url.as_str()).map_err(|e| error(true, e))?;
    }
    if found {
        Ok(())
    } else {
        Err(error(false, "Dokumen sitemap kosong."))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Format {
    Urls,
    Index,
    Rss,
    Atom,
}

impl Format {
    fn root(ns: &[u8], tag: &[u8]) -> Option<Self> {
        match (ns, tag) {
            (
                b""
                | b"http://www.sitemaps.org/schemas/sitemap/0.9"
                | b"https://www.sitemaps.org/schemas/sitemap/0.9",
                tag,
            ) => match tag {
                b"urlset" => Some(Self::Urls),
                b"sitemapindex" => Some(Self::Index),
                b"rss" if ns.is_empty() => Some(Self::Rss),
                _ => None,
            },
            (b"http://www.w3.org/2005/Atom" | b"http://purl.org/atom/ns#", b"feed") => {
                Some(Self::Atom)
            }
            _ => None,
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Role {
    Root,
    Channel,
    Entry,
    Loc,
    Link,
    Guid,
    Alternate,
    Ignore,
}

impl Role {
    fn text(self) -> bool {
        matches!(self, Self::Loc | Self::Link | Self::Guid)
    }
}

struct Frame {
    role: Role,
    base: Option<Url>,
}

#[derive(Default)]
struct Attributes<'a> {
    base: Option<Cow<'a, str>>,
    href: Option<Cow<'a, str>>,
    rel: Option<Cow<'a, str>>,
    permalink: Option<Cow<'a, str>>,
}

struct Xml<'a> {
    base: &'a Url,
    format: Option<Format>,
    ns: Vec<u8>,
    frames: Vec<Frame>,
    text: String,
    text_chars: usize,
    entry_address: Option<Url>,
    guid: Option<String>,
    has_channel: bool,
}

impl<'a> Xml<'a> {
    fn new(base: &'a Url) -> Self {
        Self {
            base,
            format: None,
            ns: Vec::new(),
            frames: Vec::new(),
            text: String::new(),
            text_chars: 0,
            entry_address: None,
            guid: None,
            has_channel: false,
        }
    }

    fn current_base(&self) -> &Url {
        self.frames
            .iter()
            .rev()
            .find_map(|frame| frame.base.as_ref())
            .unwrap_or(self.base)
    }

    fn role(
        &mut self,
        parent: Role,
        ns: &[u8],
        tag: &[u8],
        attrs: &Attributes<'_>,
    ) -> Result<Role, String> {
        if parent.text() {
            return Err("Kolom URL XML harus berisi teks saja.".into());
        }
        if ns != self.ns {
            return Ok(Role::Ignore);
        }
        let role = match (self.format, parent, tag) {
            (Some(Format::Rss), Role::Root, b"channel") => {
                if self.has_channel {
                    return Err("Dokumen RSS berisi beberapa channel.".into());
                }
                self.has_channel = true;
                Role::Channel
            }
            (Some(Format::Rss), Role::Channel, b"item")
            | (Some(Format::Atom), Role::Root, b"entry")
            | (Some(Format::Index), Role::Root, b"sitemap")
            | (Some(Format::Urls), Role::Root, b"url") => Role::Entry,
            (Some(Format::Index | Format::Urls), Role::Entry, b"loc") => {
                if self.entry_address.is_some() {
                    return Err("Entri sitemap berisi beberapa loc.".into());
                }
                Role::Loc
            }
            (Some(Format::Rss), Role::Entry, b"link") => Role::Link,
            (Some(Format::Rss), Role::Entry, b"guid")
                if attrs
                    .permalink
                    .as_deref()
                    .unwrap_or("true")
                    .eq_ignore_ascii_case("true") =>
            {
                Role::Guid
            }
            (Some(Format::Atom), Role::Entry, b"link")
                if matches!(
                    attrs.rel.as_deref(),
                    None | Some("alternate" | "http://www.iana.org/assignments/relation/alternate")
                ) =>
            {
                Role::Alternate
            }
            _ => Role::Ignore,
        };
        Ok(role)
    }

    fn start(
        &mut self,
        ns: &[u8],
        tag: &[u8],
        attrs: Attributes<'_>,
        emit: &mut impl FnMut(Kind, &str) -> Result<(), String>,
    ) -> Result<(), String> {
        if self.frames.len() >= MAX_DEPTH {
            return Err("Struktur XML melebihi batas kedalaman.".into());
        }
        let role = if let Some(frame) = self.frames.last() {
            self.role(frame.role, ns, tag, &attrs)?
        } else {
            if self.format.is_some() {
                return Err("Dokumen XML memiliki beberapa akar.".into());
            }
            self.format = Format::root(ns, tag);
            if self.format.is_none() {
                return Err("Elemen akar XML bukan sitemap atau feed RSS/Atom.".into());
            }
            self.ns = ns.to_vec();
            Role::Root
        };
        let mut new_base = None;
        if role != Role::Ignore {
            if let Some(value) = attrs.base.filter(|value| !value.is_empty()) {
                new_base = Some(address(&value, Some(self.current_base()))?);
            }
        }
        self.frames.push(Frame {
            role,
            base: new_base,
        });
        if role == Role::Entry {
            self.entry_address = None;
            self.guid = None;
        } else if role.text() {
            self.text.clear();
            self.text_chars = 0;
        } else if role == Role::Alternate {
            let url = address(
                attrs.href.as_deref().unwrap_or(""),
                Some(self.current_base()),
            )?;
            emit(Kind::Page, url.as_str())?;
        }
        Ok(())
    }

    fn characters(&mut self, value: &str) -> Result<(), String> {
        if self.frames.last().is_some_and(|frame| frame.role.text()) {
            self.text_chars += value.chars().count();
            if self.text_chars > MAX_URL {
                return Err("URL dalam sitemap terlalu panjang.".into());
            }
            self.text.push_str(value);
        } else if self.frames.is_empty() && !value.trim().is_empty() {
            return Err("Konten XML di luar elemen akar.".into());
        }
        Ok(())
    }

    fn end(
        &mut self,
        emit: &mut impl FnMut(Kind, &str) -> Result<(), String>,
    ) -> Result<(), String> {
        let role = self
            .frames
            .last()
            .ok_or("Tag penutup XML tanpa elemen pembuka.")?
            .role;
        match role {
            Role::Loc | Role::Link if role == Role::Loc || !self.text.trim().is_empty() => {
                self.entry_address = Some(address(&self.text, Some(self.current_base()))?);
            }
            Role::Guid => self.guid = Some(self.text.trim().to_string()),
            Role::Root if self.format == Some(Format::Rss) && !self.has_channel => {
                return Err("Dokumen RSS tidak memiliki channel.".into());
            }
            Role::Entry => match self.format {
                Some(Format::Urls | Format::Index) => {
                    let url = self
                        .entry_address
                        .as_ref()
                        .ok_or("Entri sitemap XML tidak memiliki loc.")?;
                    let kind = if self.format == Some(Format::Index) {
                        Kind::Sitemap
                    } else {
                        Kind::Page
                    };
                    emit(kind, url.as_str())?;
                }
                Some(Format::Rss) => {
                    if let Some(url) = &self.entry_address {
                        emit(Kind::Page, url.as_str())?;
                    } else if let Some(guid) =
                        self.guid.as_deref().filter(|value| has_web_scheme(value))
                    {
                        let url = address(guid, None)?;
                        emit(Kind::Page, url.as_str())?;
                    }
                }
                _ => {}
            },
            _ => {}
        }
        self.frames.pop();
        Ok(())
    }

    fn read(
        &mut self,
        mut reader: NsReader<&[u8]>,
        mut emit: impl FnMut(Kind, &str) -> Result<(), String>,
    ) -> Result<(), String> {
        reader.config_mut().expand_empty_elements = true;
        reader.config_mut().check_comments = true;
        let mut first = true;
        loop {
            let event = reader.read_event().map_err(|e| e.to_string())?;
            match event {
                Event::Start(element) => {
                    let (ns, tag) = reader.resolve_element(element.name());
                    let namespace = match ns {
                        ResolveResult::Unbound => &[][..],
                        ResolveResult::Bound(ns) => ns.into_inner(),
                        ResolveResult::Unknown(_) => {
                            return Err("Prefiks namespace XML tidak dikenal.".into())
                        }
                    };
                    let mut attrs = Attributes::default();
                    for item in element.attributes() {
                        let item = item.map_err(|e| e.to_string())?;
                        let raw = item.key.as_ref();
                        if let (ResolveResult::Unknown(_), _) = reader.resolve_attribute(item.key) {
                            return Err("Prefiks atribut XML tidak dikenal.".into());
                        }
                        let value = item
                            .decode_and_unescape_value(reader.decoder())
                            .map_err(|e| e.to_string())?;
                        match raw {
                            b"xml:base" => attrs.base = Some(value),
                            b"href" => attrs.href = Some(value),
                            b"rel" => attrs.rel = Some(value),
                            b"isPermaLink" => attrs.permalink = Some(value),
                            _ => {}
                        }
                    }
                    self.start(namespace, tag.as_ref(), attrs, &mut emit)?;
                }
                Event::End(_) => self.end(&mut emit)?,
                Event::Text(text) => {
                    self.characters(&text.unescape().map_err(|e| e.to_string())?)?
                }
                Event::CData(text) => {
                    if self.frames.is_empty() {
                        return Err("CDATA di luar elemen akar.".into());
                    }
                    self.characters(&text.decode().map_err(|e| e.to_string())?)?;
                }
                Event::DocType(_) => {
                    return Err("Deklarasi DTD tidak didukung dalam sitemap.".into())
                }
                Event::Decl(decl) => {
                    if !first {
                        return Err("Posisi deklarasi XML tidak valid.".into());
                    }
                    decl.version().map_err(|e| e.to_string())?;
                    if decl.encoding().is_some() && decl.encoder().is_none() {
                        return Err("Pengodean XML tidak dikenal.".into());
                    }
                }
                Event::Eof => {
                    if !self.frames.is_empty() || self.format.is_none() {
                        return Err("Dokumen XML tidak lengkap.".into());
                    }
                    return Ok(());
                }
                _ => {}
            }
            first = false;
        }
    }
}

pub fn parse(
    body: &[u8],
    base: &Url,
    emit: impl FnMut(Kind, &str) -> Result<(), String>,
) -> Result<(), ParseError> {
    if body.len() > MAX_DOCUMENT {
        return Err(error(false, "Ukuran sitemap melebihi 50 MiB."));
    }
    let body = body.strip_prefix(b"\xef\xbb\xbf").unwrap_or(body);
    let mut xml = Xml::new(base);
    let parsed = if body.starts_with(&[0xff, 0xfe]) || body.starts_with(&[0xfe, 0xff]) {
        let little_endian = body[0] == 0xff;
        let chunks = body[2..].chunks_exact(2);
        if !chunks.remainder().is_empty() {
            return Err(error(false, "Dokumen UTF-16 terpotong."));
        }
        let units = chunks.map(|c| {
            if little_endian {
                u16::from_le_bytes([c[0], c[1]])
            } else {
                u16::from_be_bytes([c[0], c[1]])
            }
        });
        let decoded = char::decode_utf16(units)
            .collect::<Result<String, _>>()
            .map_err(|e| error(false, e))?;
        xml.read(NsReader::from_str(&decoded), emit)
    } else if body.iter().find(|b| !b.is_ascii_whitespace()) == Some(&b'<') {
        xml.read(NsReader::from_reader(body), emit)
    } else {
        return text_sitemap(body, emit);
    };
    parsed.map_err(|e| error(xml.format.is_some(), e))
}

fn looks_like_map(href: &str) -> bool {
    let path = href.split(['?', '#']).next().unwrap_or("");
    let name = path.rsplit('/').next().unwrap_or("").to_ascii_lowercase();
    let name = name.strip_suffix(".gz").unwrap_or(&name);
    name.contains("sitemap") && (name.ends_with(".xml") || name.ends_with(".txt"))
}

pub fn homepage(body: &[u8], base: &Url) -> Vec<Url> {
    if body.len() > MAX_DOCUMENT {
        return Vec::new();
    }
    let document = Html::parse_document(&String::from_utf8_lossy(body));
    let selector =
        Selector::parse("a[href], link[href], base[href]").expect("valid static CSS selector");
    let mut links = Vec::new();
    let mut document_base = None;
    for element in document.select(&selector) {
        let element = element.value();
        let href = element.attr("href").unwrap_or("").trim();
        if href.is_empty() {
            continue;
        }
        if element.name() == "base" {
            if document_base.is_none() {
                document_base = normalize(href, Some(base)).ok();
            }
            continue;
        }
        let declared = element
            .attr("rel")
            .unwrap_or("")
            .split_ascii_whitespace()
            .any(|s| s.eq_ignore_ascii_case("sitemap"));
        if declared || (element.name() == "a" && looks_like_map(href)) {
            links.push((href, declared));
        }
    }
    let mut seen = HashSet::new();
    let mut result = Vec::new();
    for (href, declared) in links {
        let Ok(link) = address(href, Some(document_base.as_ref().unwrap_or(base))) else {
            continue;
        };
        if (declared || (link.host() == base.host() && link.port() == base.port()))
            && seen.insert(link.clone())
        {
            result.push(link);
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    fn base() -> Url {
        Url::parse("https://example.test/maps/root.xml").unwrap()
    }

    fn items(body: &[u8]) -> Result<Vec<(Kind, String)>, ParseError> {
        let mut result = Vec::new();
        parse(body, &base(), |kind, address| {
            result.push((kind, address.to_owned()));
            Ok(())
        })?;
        Ok(result)
    }

    #[test]
    fn xml_namespaces_extensions_xmlbase_and_entities() {
        let document = br#"<s:sitemapindex xmlns:s="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:x="urn:ext" xml:base="../">
             <x:sitemap><s:loc>ignore</s:loc></x:sitemap>
             <s:sitemap xml:base="news/"><x:loc>wrong</x:loc><s:loc>all.xml?a=1&amp;b=2</s:loc></s:sitemap>
           </s:sitemapindex>"#;
        assert_eq!(
            items(document).unwrap(),
            vec![(
                Kind::Sitemap,
                "https://example.test/news/all.xml?a=1&b=2".into()
            )]
        );
        let document = br#"<urlset xmlns="https://www.sitemaps.org/schemas/sitemap/0.9" xmlns:i="urn:image"><url><i:image><i:loc>/ignore</i:loc></i:image><loc><![CDATA[/shop]]></loc></url></urlset>"#;
        assert_eq!(
            items(document).unwrap(),
            vec![(Kind::Page, "https://example.test/shop".into())]
        );
    }

    #[test]
    fn feed_choice_and_both_atom_versions() {
        for ns in ["http://www.w3.org/2005/Atom", "http://purl.org/atom/ns#"] {
            let doc = format!(
                r#"<feed xmlns="{ns}"><link href="/root"/><entry xml:base="/posts/"><link rel="self" href="ignore"/><link href="one"/><link rel="http://www.iana.org/assignments/relation/alternate" href="two"/></entry></feed>"#
            );
            assert_eq!(
                items(doc.as_bytes()).unwrap(),
                vec![
                    (Kind::Page, "https://example.test/posts/one".into()),
                    (Kind::Page, "https://example.test/posts/two".into())
                ]
            );
        }
        let doc = br#"<rss><channel><item><guid>https://ignored.test/</guid><link>/one</link></item><item><guid>https://example.test/two</guid></item><item><guid isPermaLink="false">https://ignored.test/</guid></item></channel></rss>"#;
        assert_eq!(
            items(doc).unwrap(),
            vec![
                (Kind::Page, "https://example.test/one".into()),
                (Kind::Page, "https://example.test/two".into())
            ]
        );
    }

    #[test]
    fn unicode_and_plain_text() {
        let text = "<?xml version=\"1.0\" encoding=\"UTF-16\"?><urlset><url><loc>/café</loc></url></urlset>";
        for little in [true, false] {
            let mut bytes: Vec<u8> = if little {
                vec![0xff, 0xfe]
            } else {
                vec![0xfe, 0xff]
            };
            bytes.extend(text.encode_utf16().flat_map(|c| {
                if little {
                    c.to_le_bytes()
                } else {
                    c.to_be_bytes()
                }
            }));
            assert_eq!(
                items(&bytes).unwrap(),
                vec![(Kind::Page, "https://example.test/caf%C3%A9".into())]
            );
        }
        assert_eq!(
            items(b"\xef\xbb\xbf\r\nhttps://one.test\rhttps://two.test")
                .unwrap()
                .len(),
            2
        );
        assert!(items(b"https://one.test\nbad").unwrap_err().recognized);
        assert!(
            items(b"https://one.test\nhttps://example.test/\xff")
                .unwrap_err()
                .recognized
        );
        assert!(!items(b"not a sitemap").unwrap_err().recognized);
    }

    #[test]
    fn malformed_and_incomplete_inputs() {
        for doc in [
            "<urlset>",
            "<urlset></wrong>",
            "<urlset/><urlset/>",
            "<urlset/>text",
            "<rss/>",
            "<urlset><url/></urlset>",
            "<urlset><url><loc>/a<x/>b</loc></url></urlset>",
            "<urlset><url><loc>/a</loc><loc>/b</loc></url></urlset>",
            "<urlset><url><loc>/&unknown;</loc></url></urlset>",
            "<urlset><bad:x/></urlset>",
        ] {
            assert!(items(doc.as_bytes()).unwrap_err().recognized, "{doc}");
        }
        for doc in [
            "",
            "<html/>",
            "<urlset xmlns='urn:other'/>",
            "<!DOCTYPE html><html/>",
        ] {
            assert!(!items(doc.as_bytes()).unwrap_err().recognized, "{doc}");
        }
        let long = format!(
            "<urlset><url><loc>{}</loc></url></urlset>",
            "a".repeat(MAX_URL + 1)
        );
        assert!(items(long.as_bytes()).unwrap_err().recognized);
        assert!(
            items(format!("<urlset>{}", "<n>".repeat(MAX_DEPTH)).as_bytes())
                .unwrap_err()
                .recognized
        );
    }

    #[test]
    fn discovers_declared_and_same_host_html_links() {
        let html = br#"<base href="/news/"><a href="sitemap-01.xml?date=1&amp;b=2">map</a>
        <link href="//cdn.test/catalog" rel="other Sitemap"><a href="//bad.test/sitemap.xml">external</a>
        <script>let a='<a href="sitemap-fake.xml">'</script><a href="sitemap-01.xml?date=1&amp;b=2">again</a>"#;
        let links = homepage(html, &base());
        assert_eq!(
            links.iter().map(Url::as_str).collect::<Vec<_>>(),
            [
                "https://example.test/news/sitemap-01.xml?date=1&b=2",
                "https://cdn.test/catalog"
            ]
        );
    }
}
