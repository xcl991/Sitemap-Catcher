#!/bin/sh
# Build the Windows x64 desktop app, CLI, installer and portable archive.
set -eu
[ "$#" -le 1 ] || { echo "Penggunaan: $0 [FOLDER_OUTPUT]" >&2; exit 2; }
root=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
out=${1:-"$root/dist"}
case "$out" in /*) ;; *) out=$PWD/$out ;; esac
cd "$root"

target=x86_64-pc-windows-gnu
CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-"$root/target"}
export CARGO_TARGET_DIR
export CARGO_TARGET_X86_64_PC_WINDOWS_GNU_LINKER=${CARGO_TARGET_X86_64_PC_WINDOWS_GNU_LINKER:-x86_64-w64-mingw32-gcc}
export CARGO_TARGET_X86_64_PC_WINDOWS_GNU_RUSTFLAGS="${CARGO_TARGET_X86_64_PC_WINDOWS_GNU_RUSTFLAGS:-} -C link-arg=-static"
cargo build --locked --release --target "$target"

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
trap 'exit 1' HUP INT TERM
cp "$CARGO_TARGET_DIR/$target/release/sitemap-bot.exe" "$stage/sitemap-bot.exe"
./gui/windows/build.sh "$stage/Sitemap Bot.exe"
python3 packaging/windows/package.py --input "$stage" --output "$out" --makensis "${MAKENSIS:-makensis}"
