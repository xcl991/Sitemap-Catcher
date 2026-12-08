# Sitemap Bot

Sitemap Bot finds sitemaps for one domain or a list of domains and exports the results as plain text. Each scan produces two lists: `sitemaps.txt` contains the sitemap addresses, and `urls.txt` contains the unique page URLs listed in those sitemaps. The Windows app, macOS app, and command-line interface use the same Rust engine.

## Download and install

The desktop packages include the scanner and CLI. You can run them without installing Rust or Python.

| Platform | Installer | Portable download | Verify |
| --- | --- | --- | --- |
| Windows 10 or 11, x64 (Intel/AMD) | [Windows installer (.exe)](https://github.com/xcl991/Sitemap-Url-Scraper/raw/refs/tags/v1.1.0/dist/sitemap-bot-1.1.0-windows-x64-setup.exe) | [Windows ZIP](https://github.com/xcl991/Sitemap-Url-Scraper/raw/refs/tags/v1.1.0/dist/sitemap-bot-1.1.0-windows-x64.zip) | [SHA-256 checksums](https://github.com/xcl991/Sitemap-Url-Scraper/raw/refs/tags/v1.1.0/dist/sitemap-bot-1.1.0-windows-x64.sha256) |
| macOS 11 or later, Apple Silicon or Intel | [Universal installer (.pkg)](https://github.com/xcl991/Sitemap-Url-Scraper/raw/refs/tags/v1.1.0/dist/sitemap-bot-1.1.0-macos-universal.pkg) | [macOS ZIP](https://github.com/xcl991/Sitemap-Url-Scraper/raw/refs/tags/v1.1.0/dist/sitemap-bot-1.1.0-macos-universal.zip) | [SHA-256 checksums](https://github.com/xcl991/Sitemap-Url-Scraper/raw/refs/tags/v1.1.0/dist/sitemap-bot-1.1.0-macos-universal.sha256) |

**Windows.** Run the installer, then open **Sitemap Bot** from the Start menu. It installs for your user account without administrator privileges. For the portable version, extract the entire ZIP and open `Sitemap Bot.exe`. Keep `sitemap-bot.exe` in the same folder. The installer is unsigned.

**macOS.** Run the package installer, then open **Applications → Sitemap Bot**. The installer also places the CLI at `/usr/local/bin/sitemap-bot`. To use the app without administrator privileges, extract the ZIP and open `Sitemap Bot.app`. You can also run the included `install.command` to copy the app to `~/Applications` and the CLI to `~/.local/bin`. The app uses an ad hoc signature. This release has no Apple Developer ID signature or notarization.

## Run a desktop scan

The desktop controls are labeled in Indonesian.

1. Type one domain per line, or select **Berkas teks** (text file) and choose a UTF-8 file containing your domains.
2. Choose an output folder and click **Mulai pemindaian** (start scan).
3. When the scan finishes, click **Buka sitemap** (open sitemap list) or **Buka daftar URL** (open page URL list).

## Use the CLI

Scan one domain, or supply several on the same command line. Domains without a scheme use HTTPS. Include `http://` for an HTTP-only site.

```sh
sitemap-bot --version
sitemap-bot example.com
sitemap-bot example.com example.org
```

If you know a sitemap's address, pass it with `--sitemap`. You can repeat this option when scanning a single domain.

```sh
sitemap-bot example.com --sitemap https://example.com/archive/index.xml --output results
```

### Scan a domain list

Create a UTF-8 file named `domains.txt` with one domain per line:

```text
example.com
example.org
http://example.net
```

```sh
sitemap-bot --file domains.txt
sitemap-bot --file domains.txt --workers 8 --output results
sitemap-bot --file - < domains.txt
```

The last command reads from standard input in a shell that supports input redirection. In Windows PowerShell, you can run the installed CLI directly:

```powershell
& "$env:LOCALAPPDATA\Programs\Sitemap Bot\sitemap-bot.exe" --file "$env:USERPROFILE\Downloads\domains.txt" --workers 4
```

The CLI skips blank lines and lines starting with `#`. There is no fixed limit on the number of domains in a file. Entries with the same scheme, host, and port are scanned once. By default, four domains are scanned concurrently. A failed domain is recorded and the batch continues.

## How sitemap discovery works

For each input domain, the bot reads `/robots.txt` and queues the addresses declared by `Sitemap:`. It also tries common sitemap locations and follows nested sitemap indexes, including indexes that point to other hosts. If the initial search finds no sitemaps, it checks the homepage for `rel="sitemap"` links and same-host links to XML or text sitemaps, including gzip files. Discovery uses public HTTP responses and the homepage HTML. It does not sign in or execute JavaScript. [Sitemaps protocol](https://www.sitemaps.org/protocol.html) · [Scrapy SitemapSpider implementation](https://github.com/scrapy/scrapy/blob/master/scrapy/spiders/sitemap.py)

Common locations include `/wp-sitemap.xml` and `/?sitemap=index` for WordPress, `/sitemap.xml` for Shopify, and `/sitemap-index.xml` for Astro. The bot also tries paths such as `/sitemap_index.xml`, `/sitemap-pages.xml`, and `/?sitemap=1`. [WordPress](https://developer.wordpress.org/reference/classes/wp_sitemaps_index/get_index_url/) · [Shopify](https://help.shopify.com/en/manual/promoting-marketing/seo/find-site-map) · [Astro](https://docs.astro.build/en/guides/integrations-guide/sitemap/)

### Robots.txt rules

By default, the bot applies the `Allow` and `Disallow` rules for `SitemapBot`, falling back to the `*` group. A `Crawl-delay` sets the interval between requests to that origin. Redirects and retries follow the rules already known for their target origin. A reference to an external host in an index does not itself trigger a request for that host's `robots.txt`. If an input domain returns HTTP 404 or 410 for `/robots.txt`, the bot continues checking common sitemap locations. [Robots matching rules](https://www.rfc-editor.org/rfc/rfc9309.html#section-2.2.2) · [Implementation notes](HANDOFF.md#3-perilaku-robotstxt)

Both CLIs offer `--ignore-robots`, also available as **Abaikan robots.txt** (ignore robots.txt) in the desktop apps. This skips `Allow` and `Disallow` checks while continuing to read `Sitemap:` declarations and honor `Crawl-delay`.

```sh
sitemap-bot example.com --ignore-robots
```

## Output files

The CLI writes each scan to its own subfolder under `hasil-sitemap/` or the directory selected with `--output`. Files are written to a temporary directory and moved together when the scan completes. The CLI prints the report paths.

| File | Contents |
| --- | --- |
| `sitemaps.txt` | Final addresses of successfully read sitemaps, including indexes and child sitemaps. Each address appears once. |
| `urls.txt` | Unique page URLs extracted from the sitemaps, sorted and written one per line. |
| `errors.txt` | Failed sources and reasons, including invalid domain entries. |
| `domains.txt` | Tab-separated batch report with one row per valid domain, sitemap and page URL counts, error count, and status: `berhasil` (success), `parsial` (partial), or `gagal` (failed). |

| Exit code | Meaning |
| --- | --- |
| `0` | The scan found at least one sitemap and reported no errors. |
| `1` | The scan found no sitemaps, or a fatal processing or storage error occurred. |
| `2` | The scan produced results with some failures, or the CLI received invalid arguments. |
| `130` | The scan was interrupted with Ctrl+C. Queued work and retries stop, and active network operations finish before the process exits. |

## Formats and limits

The parser supports XML sitemaps, UTF-8 text URL lists, RSS, Atom, and gzip. Each document is limited to 50 MiB both before and after decompression. XML nesting is limited to 256 levels and URL fields to 65,536 characters. The parser rejects DTD declarations. If a document is malformed, the bot discards entries from that document and continues with the rest of the queue.

Use `--timeout SECONDS` to set the timeout per network operation (default 15 seconds) and `--retries N` to set the number of retries for temporary failures (default 2). One domain may require several network operations.

## Build and test

To install the Rust CLI from source, use a stable Rust toolchain and a C compiler for your platform. On macOS, install the Xcode Command Line Tools. SQLite is bundled with the application.

```sh
cargo install --path . --locked
cargo test --locked
```

The Python CLI requires Python 3.9 or later and uses the standard library. To run a CLI example with Python, replace `sitemap-bot` with `python3 sitemap_bot.py`. Run its tests with `python3 -m unittest -v`.

To build the universal macOS CLI, native AppKit app, installer, and portable ZIP on macOS:

```sh
rustup target add aarch64-apple-darwin x86_64-apple-darwin
./packaging/release.sh
```

To build the Windows x64 packages from macOS or Linux, install MinGW-w64 for `x86_64-w64-mingw32` (GCC, G++, and windres), NSIS 3 with `makensis`, and Python 3.11 or later for packaging:

```sh
rustup target add x86_64-pc-windows-gnu
./packaging/release-windows.sh
```

Both scripts write packages and SHA-256 checksums to `dist/`. On Windows, the following test uses a local HTTP server to verify nested sitemap discovery, gzip, and text export from a UTF-8 domain list:

```powershell
py -3 packaging/windows/test-portable.py dist/sitemap-bot-1.1.0-windows-x64.zip
```

## Project layout

| Location | Contents |
| --- | --- |
| [dist/](dist/) | Windows and macOS installers, portable archives, and checksums |
| [src/](src/) | Rust scan engine and CLI |
| [gui/](gui/) | Native desktop interfaces |
| [packaging/](packaging/) | Installer build scripts, package tests, and third-party notices |
| [sitemap_bot.py](sitemap_bot.py) and [sitemap_py/](sitemap_py/) | Python CLI and supporting modules |
| [tests/](tests/) | Python test suite |
| `hasil-sitemap/` | Local CLI scan reports |
