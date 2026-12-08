#!/bin/sh
# Build the native Finder app from the Swift UI and a universal CLI.
set -eu
umask 022
export LC_ALL=C TZ=UTC COPYFILE_DISABLE=1 MACOSX_DEPLOYMENT_TARGET=11.0

die() { printf '%s\n' "$*" >&2; exit 1; }
usage() { printf 'Penggunaan: %s --binary FILE --output FOLDER\n' "$0"; }
binary=
output=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --binary|--output)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { usage >&2; exit 2; }
            if [ "$1" = --binary ]; then binary=$2; else output=$2; fi
            shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
[ -n "$binary" ] && [ -n "$output" ] || { usage >&2; exit 2; }
[ "$(uname -s)" = Darwin ] || die "Build aplikasi ini memerlukan macOS."
case "$binary" in /*) ;; *) binary=$PWD/$binary ;; esac
case "$output" in /*) ;; *) output=$PWD/$output ;; esac
scripts=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
ui=$scripts/../gui/App.swift
notices=$scripts/THIRD-PARTY-NOTICES.txt
[ -s "$ui" ] || die "Sumber GUI belum tersedia: $ui"
[ -s "$notices" ] || die "Pemberitahuan lisensi belum tersedia: $notices"
[ -f "$binary" ] && [ -x "$binary" ] || die "Helper executable tidak ditemukan: $binary"

check_universal() {
    archs=$(/usr/bin/lipo -archs "$1") || return 1
    case "$archs" in "arm64 x86_64"|"x86_64 arm64") ;; *) die "Diperlukan executable arm64 dan x86_64: $1 ($archs)" ;; esac
    headers=$(/usr/bin/otool -arch all -hv "$1")
    printf '%s\n' "$headers" | awk '$1=="MH_MAGIC_64" && $5=="EXECUTE" {n++} END {exit n!=2}' ||
        die "Kedua arsitektur harus berupa executable Mach-O: $1"
}
check_universal "$binary"
version=$(awk '/^\[/ {p=($0=="[package]")} p && /^version[[:space:]]*=/ {split($0,a,"\""); print a[2]; exit}' "$scripts/../Cargo.toml")
case "$version" in ''|*[!A-Za-z0-9.+-]*) die "Versi Cargo tidak valid." ;; esac
release=${version%%[-+]*}
printf '%s\n' "$release" | /usr/bin/grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || die "Versi aplikasi tidak valid: $version"
sdk=$(/usr/bin/xcrun --sdk macosx --show-sdk-path)
work=$(mktemp -d "${TMPDIR:-/tmp}/sitemap-app-build.XXXXXXXX")
stage=
locked=
dest=$output/Sitemap\ Bot.app
lock=$output/.sitemap-app-publish.lock
cleanup() {
    if [ -n "$stage" ]; then
        if [ -d "$stage/previous.app" ] && [ ! -e "$dest" ]; then
            if ! mv "$stage/previous.app" "$dest"; then
                printf 'Salinan aplikasi sebelumnya tersimpan di %s\n' "$stage/previous.app" >&2
                stage=
            fi
        fi
        [ -z "$stage" ] || rm -rf "$stage"
    fi
    [ -z "$locked" ] || rmdir "$lock"
    rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

app="$work/Sitemap Bot.app"
contents=$app/Contents
gui=$contents/MacOS/SitemapBotGUI
helper=$contents/Resources/sitemap-bot
mkdir -p "$contents/MacOS" "$contents/Resources" "$work/cache"
for arch in arm64 x86_64; do
    /usr/bin/xcrun --sdk macosx swiftc -swift-version 5 -O -sdk "$sdk" \
        -target "$arch-apple-macosx11.0" -module-cache-path "$work/cache" \
        -module-name SitemapBotGUI -framework AppKit "$ui" -o "$work/gui-$arch"
done
/usr/bin/lipo -create "$work/gui-arm64" "$work/gui-x86_64" -output "$gui"
/usr/bin/install -m 0755 "$binary" "$helper"
/usr/bin/install -m 0644 "$notices" "$contents/Resources/THIRD-PARTY-NOTICES.txt"
/usr/bin/xcrun --sdk macosx swiftc -O -sdk "$sdk" -module-cache-path "$work/cache" \
    "$scripts/AppIcon.swift" -o "$work/render-icon"
"$work/render-icon" "$contents/Resources/SitemapBot.icns"

cat > "$contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
    <key>CFBundleDevelopmentRegion</key><string>id</string>
    <key>CFBundleDisplayName</key><string>Sitemap Bot</string>
    <key>CFBundleExecutable</key><string>SitemapBotGUI</string>
    <key>CFBundleIconFile</key><string>SitemapBot.icns</string>
    <key>CFBundleIdentifier</key><string>local.sitemap-bot.desktop</string>
    <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
    <key>CFBundleName</key><string>Sitemap Bot</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>$release</string>
    <key>CFBundleVersion</key><string>$release</string>
    <key>CFBundleGetInfoString</key><string>Sitemap Bot $version</string>
    <key>LSApplicationCategoryType</key><string>public.app-category.utilities</string>
    <key>LSMinimumSystemVersion</key><string>11.0</string>
    <key>NSHighResolutionCapable</key><true/>
    <key>NSPrincipalClass</key><string>NSApplication</string>
</dict></plist>
EOF
/usr/bin/plutil -lint "$contents/Info.plist" >/dev/null
if ! /usr/bin/codesign --verify --strict --all-architectures "$helper" 2>/dev/null; then
    /usr/bin/codesign --force --sign - --timestamp=none --identifier local.sitemap-bot.helper "$helper"
fi
/usr/bin/codesign --force --sign - --timestamp=none "$app"

verify_app() {
    check_universal "$1/Contents/MacOS/SitemapBotGUI"
    check_universal "$1/Contents/Resources/sitemap-bot"
    /usr/bin/codesign --verify --strict --all-architectures "$1/Contents/Resources/sitemap-bot"
    /usr/bin/codesign --verify --deep --strict --all-architectures "$1"
    cmp "$notices" "$1/Contents/Resources/THIRD-PARTY-NOTICES.txt"
}
verify_app "$app"
find "$app" -exec touch -t 200001010000 {} +
mkdir -p "$output"
stage=$(mktemp -d "$output/.sitemap-app-stage.XXXXXXXX")
/usr/bin/ditto --norsrc --noqtn --noextattr --noacl "$app" "$stage/Sitemap Bot.app"
verify_app "$stage/Sitemap Bot.app"
# Publish on the destination volume. Keep a restorable prior build until the rename succeeds.
mkdir "$lock" || die "Publikasi aplikasi lain sedang berlangsung: $lock"
locked=1
if [ -e "$dest" ] || [ -L "$dest" ]; then
    [ -d "$dest" ] && [ ! -L "$dest" ] || die "Tujuan aplikasi sudah digunakan: $dest"
    previous_id=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$dest/Contents/Info.plist" 2>/dev/null) || die "Tujuan berisi aplikasi lain: $dest"
    [ "$previous_id" = local.sitemap-bot.desktop ] || die "Tujuan berisi aplikasi lain: $dest"
    mv "$dest" "$stage/previous.app"
fi
mv "$stage/Sitemap Bot.app" "$dest"
printf '%s\n' "$dest"
