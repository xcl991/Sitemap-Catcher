#!/bin/sh
# Build a scriptless Installer package and a portable ZIP from the universal app and CLI.
set -eu
umask 022
export LC_ALL=C TZ=UTC COPYFILE_DISABLE=1

die() { printf '%s\n' "$*" >&2; exit 1; }
usage() { printf 'Penggunaan: %s --binary FILE --app "Sitemap Bot.app" --output FOLDER\n' "$0"; }
binary=
app=
output=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --binary|--app|--output)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { usage >&2; exit 2; }
            case "$1" in --binary) binary=$2 ;; --app) app=$2 ;; --output) output=$2 ;; esac
            shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
[ -n "$binary" ] && [ -n "$app" ] && [ -n "$output" ] || { usage >&2; exit 2; }
[ "$(uname -s)" = Darwin ] || die "Pengemasan memerlukan macOS."
case "$binary" in /*) ;; *) binary=$PWD/$binary ;; esac
case "$app" in /*) ;; *) app=$PWD/$app ;; esac
case "$output" in /*) ;; *) output=$PWD/$output ;; esac
[ -f "$binary" ] && [ -x "$binary" ] || die "Binary executable tidak ditemukan: $binary"
scripts=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
notices=$scripts/THIRD-PARTY-NOTICES.txt
[ -s "$notices" ] || die "File pemberitahuan lisensi kosong atau belum tersedia: $notices"
version=$(awk '
    /^\[/ { package = ($0 == "[package]") }
    package && /^[[:space:]]*version[[:space:]]*=/ { split($0, v, "\""); print v[2]; exit }
' "$scripts/../Cargo.toml")
case "$version" in ''|*[!A-Za-z0-9.+-]*) die "Versi paket di Cargo.toml tidak valid." ;; esac

check_binary() {
    architectures=$(/usr/bin/lipo -archs "$1")
    case "$architectures" in
        "x86_64 arm64"|"arm64 x86_64") ;;
        *) die "Diperlukan binary universal x86_64 + arm64. Ditemukan: $architectures" ;;
    esac
    headers=$(/usr/bin/otool -arch all -hv "$1")
    printf '%s\n' "$headers" | awk '$1 == "MH_MAGIC_64" && $5 == "EXECUTE" { n++ } END { exit n != 2 }' ||
        die "Kedua arsitektur harus berupa executable Mach-O."
    libraries=$(/usr/bin/otool -arch all -L "$1")
    printf '%s\n' "$libraries" | awk '
        /^\t/ && $1 !~ /^\/usr\/lib\// && $1 !~ /^\/System\/Library\// {
            print "Dependensi di luar pustaka sistem macOS: " $0 > "/dev/stderr"; bad = 1
        }
        END { exit bad }
    ' || exit 1
}
check_binary "$binary"
app_name="Sitemap Bot.app"
plist=$app/Contents/Info.plist
/usr/bin/plutil -lint "$plist" >/dev/null
[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundlePackageType' "$plist")" = APPL ] || die "Tipe aplikasi tidak valid."
[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$plist")" = local.sitemap-bot.desktop ] || die "Identitas aplikasi tidak sesuai."
gui=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' "$plist")
case "$gui" in ''|.|..|*/*) die "Nama executable GUI tidak valid." ;; esac
check_app_copy() {
    [ -x "$1/Contents/MacOS/$gui" ] && [ -x "$1/Contents/Resources/sitemap-bot" ] || die "Executable aplikasi tidak lengkap."
    cmp "$app/Contents/MacOS/$gui" "$1/Contents/MacOS/$gui"
    cmp "$binary" "$1/Contents/Resources/sitemap-bot"
    if [ -e "$app/Contents/Resources/THIRD-PARTY-NOTICES.txt" ]; then
        cmp "$notices" "$1/Contents/Resources/THIRD-PARTY-NOTICES.txt"
    fi
    if [ -d "$app/Contents/_CodeSignature" ]; then
        /usr/bin/codesign --verify --deep --strict "$1"
    fi
}
check_binary "$app/Contents/MacOS/$gui"
check_app_copy "$app"

mkdir -p "$output"
work=$(mktemp -d "${TMPDIR:-/tmp}/sitemap-bot-build.XXXXXXXX")
staged=
cleanup() {
    rm -rf "$work"
    [ -z "$staged" ] || rm -rf "$staged"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
name=sitemap-bot-$version-macos-universal
portable=$work/portable
root=$work/root
docs=usr/local/share/doc/sitemap-bot
mkdir -p "$portable" "$root/usr/local/bin" "$root/$docs" "$root/Applications"
/usr/bin/ditto "$app" "$portable/$app_name"
/usr/bin/ditto "$app" "$root/Applications/$app_name"
/usr/bin/install -m 0755 "$binary" "$portable/sitemap-bot"
/usr/bin/install -m 0755 "$scripts/install.command" "$portable/install.command"
/usr/bin/install -m 0644 "$notices" "$portable/THIRD-PARTY-NOTICES.txt"
/usr/bin/install -m 0755 "$binary" "$root/usr/local/bin/sitemap-bot"
/usr/bin/install -m 0644 "$notices" "$root/$docs/THIRD-PARTY-NOTICES.txt"
# Set a fixed ZIP/payload timestamp while preserving all Mach-O bytes and signatures.
find "$portable" "$root" -exec touch -t 200001010000 {} +
(
    cd "$portable"
    /usr/bin/zip -qr -X -y "$work/$name.zip" "$app_name" sitemap-bot install.command THIRD-PARTY-NOTICES.txt
)
/usr/bin/unzip -q "$work/$name.zip" -d "$work/unzipped"
check_app_copy "$work/unzipped/$app_name"
cat > "$work/components.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><array><dict>
    <key>RootRelativeBundlePath</key><string>Applications/Sitemap Bot.app</string>
    <key>BundleIsRelocatable</key><false/>
    <key>BundleHasStrictIdentifier</key><true/>
    <key>BundleIsVersionChecked</key><false/>
    <key>BundleOverwriteAction</key><string>upgrade</string>
</dict></array></plist>
PLIST
/usr/bin/pkgbuild --root "$root" --component-plist "$work/components.plist" --install-location / --ownership recommended \
    --identifier local.sitemap-bot.cli --version "$version" "$work/$name.pkg"

expanded=$work/expanded
/usr/sbin/pkgutil --expand-full "$work/$name.pkg" "$expanded"
[ ! -e "$expanded/Scripts" ] || die "PKG berisi skrip instalasi yang tidak diharapkan."
location=$(/usr/bin/xmllint --xpath 'string(/pkg-info/@install-location)' "$expanded/PackageInfo")
[ "$location" = / ] || die "Lokasi instalasi PKG tidak sesuai."
check_app_copy "$expanded/Payload/Applications/$app_name"
cmp "$binary" "$expanded/Payload/usr/local/bin/sitemap-bot"
cmp "$notices" "$expanded/Payload/$docs/THIRD-PARTY-NOTICES.txt"
(
    cd "$work"
    /usr/bin/shasum -a 256 "$name.zip" "$name.pkg" > "$name.sha256"
)
for ext in zip pkg sha256; do
    [ ! -d "$output/$name.$ext" ] || die "Lokasi artefak ternyata direktori: $output/$name.$ext"
done
# pkgbuild writes on the system temporary volume. Stage complete files on the
# destination volume before replacing published names, including on external drives.
staged=$(mktemp -d "$output/.sitemap-bot-release.XXXXXXXX")
for ext in zip pkg sha256; do
    /usr/bin/install -m 0644 "$work/$name.$ext" "$staged/$name.$ext"
done
(
    cd "$staged"
    /usr/bin/shasum -a 256 -c "$name.sha256" >/dev/null
)
for ext in zip pkg sha256; do
    mv -f "$staged/$name.$ext" "$output/$name.$ext"
    printf '%s\n' "$output/$name.$ext"
done
