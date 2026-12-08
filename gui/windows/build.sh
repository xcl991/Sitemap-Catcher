#!/bin/sh
set -eu
[ "$#" = 1 ] || { echo "Penggunaan: $0 OUTPUT.exe" >&2; exit 2; }
out=$1
case $out in /*) ;; *) out=$PWD/$out ;; esac
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
"${WINDRES:-x86_64-w64-mingw32-windres}" --codepage=65001 -i App.rc -o "$tmp/ui.o"
"${CXX:-x86_64-w64-mingw32-g++}" -std=c++17 -O2 -Wall -Wextra -Werror -DUNICODE -D_UNICODE \
    -D_WIN32_WINNT=0x0A00 -municode -mwindows -static -s -Wl,--no-insert-timestamp \
    App.cpp "$tmp/ui.o" -o "$tmp/gui.exe" -lcomctl32 -lole32 -lshell32 -luuid
mkdir -p "$(dirname "$out")"
cp "$tmp/gui.exe" "$out"
