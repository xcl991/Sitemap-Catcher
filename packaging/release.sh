#!/bin/sh
# Build the universal CLI and desktop app, then create their installers.
set -eu
root=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
if [ "$#" -gt 1 ]; then printf '%s\n' "Penggunaan: $0 [FOLDER_OUTPUT]" >&2; exit 2; fi
out=${1:-"$root/dist"}
case "$out" in /*) ;; *) out=$PWD/$out ;; esac
cd "$root"
scratch=$(mktemp -d "${TMPDIR:-/tmp}/sitemap-release.XXXXXXXX")
trap 'rm -rf "$scratch"' EXIT
trap 'exit 1' INT HUP TERM
# Both Rust targets must be installed for the selected toolchain.
export MACOSX_DEPLOYMENT_TARGET=11.0
CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-"$root/target"}
export CARGO_TARGET_DIR
cargo build --locked --release --target aarch64-apple-darwin --target x86_64-apple-darwin
/usr/bin/lipo -create "$CARGO_TARGET_DIR/aarch64-apple-darwin/release/sitemap-bot" \
    "$CARGO_TARGET_DIR/x86_64-apple-darwin/release/sitemap-bot" -output "$scratch/sitemap-bot"
/usr/bin/codesign --force --sign - --identifier local.sitemap-bot.cli "$scratch/sitemap-bot"
/bin/sh packaging/build-app.sh --binary "$scratch/sitemap-bot" --output "$out"
/bin/sh packaging/macos.sh --binary "$scratch/sitemap-bot" --app "$out/Sitemap Bot.app" --output "$out"
