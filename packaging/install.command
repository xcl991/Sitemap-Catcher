#!/bin/sh
set -eu

usage() { printf '%s\n' "Penggunaan: $0 [--prefix FOLDER]"; }
prefix=${HOME:?}/.local
apps=$HOME/Applications
while [ "$#" -gt 0 ]; do
    case "$1" in
        --prefix)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { usage >&2; exit 2; }
            prefix=$2
            apps=$prefix/Applications
            shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

case "$prefix" in /*) ;; *) prefix=$PWD/$prefix ;; esac
case "$apps" in /*) ;; *) apps=$PWD/$apps ;; esac
source_dir=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
app_name="Sitemap Bot.app"
source_app=$source_dir/$app_name
binary=$source_dir/sitemap-bot
notices=$source_dir/THIRD-PARTY-NOTICES.txt
[ -f "$binary" ] && [ -s "$notices" ] && [ -f "$source_app/Contents/Info.plist" ] || {
    printf '%s\n' "Ekstrak semua file ZIP ke satu folder sebelum memasang." >&2
    exit 1
}

bin_dir=$prefix/bin
doc_dir=$prefix/share/doc/sitemap-bot
mkdir -p "$bin_dir" "$doc_dir" "$apps"
dest_app=$apps/$app_name
if [ -e "$dest_app" ] || [ -L "$dest_app" ]; then
    if [ -L "$dest_app" ] || [ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$dest_app/Contents/Info.plist" 2>/dev/null)" != local.sitemap-bot.desktop ]; then
        printf 'Tujuan sudah dipakai oleh file atau aplikasi lain: %s\n' "$dest_app" >&2
        exit 1
    fi
fi
for target in "$bin_dir/sitemap-bot" "$doc_dir/THIRD-PARTY-NOTICES.txt"; do
    [ ! -d "$target" ] || { printf 'Tujuan adalah direktori: %s\n' "$target" >&2; exit 1; }
done
bin_temp=
doc_temp=
app_temp=
cleanup() {
    [ -z "$bin_temp" ] || rm -f "$bin_temp"
    [ -z "$doc_temp" ] || rm -f "$doc_temp"
    if [ -n "$app_temp" ]; then
        if [ -d "$app_temp/previous" ] && [ ! -e "$dest_app" ]; then
            mv "$app_temp/previous" "$dest_app" || return 1
        fi
        rm -rf "$app_temp"
    fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
bin_temp=$(mktemp "$bin_dir/.sitemap-bot.XXXXXXXX")
doc_temp=$(mktemp "$doc_dir/.notices.XXXXXXXX")
app_temp=$(mktemp -d "$apps/.sitemap-bot.XXXXXXXX")
/usr/bin/ditto "$source_app" "$app_temp/$app_name"
if [ -d "$source_app/Contents/_CodeSignature" ]; then
    /usr/bin/codesign --verify --deep --strict "$app_temp/$app_name"
fi
/usr/bin/install -m 0755 "$binary" "$bin_temp"
/usr/bin/install -m 0644 "$notices" "$doc_temp"
mv -f "$doc_temp" "$doc_dir/THIRD-PARTY-NOTICES.txt"
mv -f "$bin_temp" "$bin_dir/sitemap-bot"
if [ -d "$dest_app" ]; then mv "$dest_app" "$app_temp/previous"; fi
mv "$app_temp/$app_name" "$dest_app"
printf 'Buka aplikasi: %s\nCLI: %s\n' "$dest_app" "$bin_dir/sitemap-bot"
