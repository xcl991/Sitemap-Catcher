# Handoff Sitemap Bot

**Snapshot:** 6 Desember 2026  
**Workspace:** `/Volumes/xcl991/sitemap-bot` (bukan repositori Git)  
**Versi terbaru:** `1.1.0`

Dokumen ini adalah snapshot, bukan sumber kebenaran. Periksa ulang kondisi sebelum mengubah rilis.

---

## 1. Status saat ini

Fitur `--ignore-robots` sudah selesai di mesin Rust, CLI Python, dan GUI macOS/Windows. Versi dinaikkan ke `1.1.0`, seluruh tes lulus, dan paket dibangun ulang.

Artefak terbaru di `dist/`:

```text
Sitemap Bot.app
sitemap-bot-1.1.0-macos-universal.pkg
sitemap-bot-1.1.0-macos-universal.zip
sitemap-bot-1.1.0-macos-universal.sha256
sitemap-bot-1.1.0-windows-x64-setup.exe
sitemap-bot-1.1.0-windows-x64.zip
sitemap-bot-1.1.0-windows-x64.sha256
```

Artefak `1.0.0` sudah dihapus agar tidak tertukar. Checksum semua artefak valid.

---

## 2. Perubahan sesi ini

### 2.1 Opsi melewati robots.txt

Sebelumnya aturan `Disallow` diterapkan ke semua permintaan, termasuk dokumen sitemap. Titik kontrol ada di:

- Rust: `Client::before` di [src/http.rs](src/http.rs)
- Python: `RobotsGate.before_request` di [sitemap_py/sitemap_robots.py](sitemap_py/sitemap_robots.py)

Sekarang tersedia:

- CLI Rust dan Python: `--ignore-robots`
- GUI macOS dan Windows: centang **Abaikan robots.txt**

Opsi hanya melewati `Allow`/`Disallow`. Deklarasi `Sitemap:` dan `Crawl-delay` tetap dibaca dan dipatuhi. Perilaku default tidak berubah.

### 2.2 Bukti manfaat

Domain `https://web17829.web11.mynet.at` memakai `Disallow: /`, tetapi sitemap publiknya merespons HTTP 200.

| Mode | Sitemap | URL halaman |
| --- | ---: | ---: |
| Patuh robots (default) | 0 | 0 |
| `--ignore-robots` | 428 | 529.371 |

### 2.3 Tes baru

- Rust: `ignore_robots_fetches_disallowed_urls_but_keeps_crawl_delay`
- Python: `test_ignore_robots_still_fetches_declared_sitemap` dan `test_ignore_robots_still_checks_homepage`

### 2.4 Rilis

`Cargo.toml`, `Cargo.lock`, resource versi Windows, manifest GUI, `Info.plist` hasil build, dan tautan README diperbarui ke `1.1.0`. README serta handoff menjelaskan opsi baru.

---

## 3. Perilaku robots.txt

Saat pengguna memilih **Mulai pemindaian** di Windows atau macOS, mesin Rust mengambil `/robots.txt` dari setiap domain masukan sebelum meminta sitemap. CLI memakai alur yang sama.

Sebagai contoh, jika `example.com` mendeklarasikan `Sitemap: https://example.com/sitemap.xml` dan `Disallow: /api/` untuk `User-agent: *`, bot mengambil sitemap tersebut dan menerapkan larangan untuk `/api/`.

| Kondisi | Perilaku bot |
| --- | --- |
| Ada satu atau beberapa deklarasi `Sitemap:` | Bot memasukkan semuanya ke antrean, terlepas dari grup user-agent. Alamat relatif diselesaikan terhadap URL akhir `robots.txt` setelah pengalihan. |
| Ada grup `SitemapBot` | Bot memakai aturan grup tersebut. Jika tidak tersedia, bot memakai grup `*`. Aturan paling spesifik menang. Jika sama spesifik, `Allow` menang. |
| Ada `Crawl-delay` | Bot memberi jeda antarpermintaan pada origin yang sama, termasuk ketika beberapa pekerja aktif. Tetap berlaku meski `--ignore-robots` dipakai. |
| `robots.txt` mengembalikan HTTP 404 atau 410 | Bot melanjutkan pencarian di lokasi sitemap umum. Status tersebut tidak dicatat sebagai kesalahan. Kegagalan lain dicatat di `errors.txt`. |
| `Disallow` menolak sitemap atau beranda | Dengan `--ignore-robots` atau centang GUI, bot tetap mengambilnya. |
| Pencarian awal belum menemukan sitemap | Bot memeriksa tautan sitemap di beranda. Sitemap di host lain dapat diikuti, tetapi host tersebut tidak otomatis diperiksa `robots.txt`-nya. |

---

## 4. Lokasi implementasi

- Rust: `seed` di [src/crawl.rs](src/crawl.rs) mengambil `robots.txt`; `robots::parse` di [src/robots.rs](src/robots.rs) membaca deklarasi dan aturan; `Client` di [src/http.rs](src/http.rs) memeriksa aturan sebelum permintaan, pengalihan, dan percobaan ulang.
- Python: `discover` di [sitemap_bot.py](sitemap_bot.py) mengambil `robots.txt`; `parse_robots` dan `RobotsGate` di [sitemap_py/sitemap_robots.py](sitemap_py/sitemap_robots.py) menangani aturan dan jeda.
- GUI macOS: [gui/App.swift](gui/App.swift).
- GUI Windows: [gui/windows/App.cpp](gui/windows/App.cpp), [App.rc](gui/windows/App.rc), [resource.h](gui/windows/resource.h).

---

## 5. Verifikasi

```bash
cargo fmt --check
cargo test --locked
python3 -m unittest
xcrun swiftc -parse gui/App.swift
./gui/windows/build.sh /tmp/gui.exe
./packaging/test-macos.sh
cd dist && shasum -a 256 -c ./*.sha256
```

Hasil terakhir:

- Rust: 22 tes lulus
- Python: 59 tes lulus
- Swift parse: lulus
- GUI Windows: berhasil dikompilasi
- Tes paket macOS: lulus
- Checksum: semua OK
- CLI `--version`: `sitemap-bot 1.1.0`
- `Info.plist` aplikasi: `1.1.0`
- Resource versi installer/GUI Windows: `1.1.0`
- Binary macOS universal `x86_64 arm64`; aplikasi lolos `codesign --verify --deep --strict`

Belum dijalankan: smoke test ZIP Windows memakai `wine` karena `wine` tidak tersedia di mesin ini. Jalankan di Windows atau mesin ber-`wine`:

```bash
py -3 packaging/windows/test-portable.py dist/sitemap-bot-1.1.0-windows-x64.zip
```

---

## 6. Membangun ulang rilis

```bash
rustup target add aarch64-apple-darwin x86_64-apple-darwin x86_64-pc-windows-gnu
brew install nsis   # macOS/Linux; makensis wajib
./packaging/release.sh
./packaging/release-windows.sh
```

`release.sh` membangun CLI universal dan aplikasi macOS. `release-windows.sh` membangun payload Windows lalu memanggil `makensis`. Keduanya membaca versi dari `Cargo.toml`.

---

## 7. Catatan penting

- Jangan mengubah perilaku default robots tanpa alasan; `--ignore-robots` bersifat opt-in.
- `Crawl-delay` tetap dipatuhi saat opsi aktif. Situs dengan delay besar bisa memakan waktu lama.
- Installer Windows belum ditandatangani Authenticode; aplikasi macOS hanya ditandatangani ad-hoc dan belum dinotarisasi.
- Pertahankan urutan verifikasi sebelum mengumumkan rilis: tes, build, checksum, lalu tes paket.
- Jangan menghapus artefak `dist/` yang sedang dirujuk README.
