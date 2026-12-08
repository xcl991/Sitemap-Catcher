#!/bin/sh
# Offline smoke test using a small universal binary and a temporary installation prefix.
set -eu
scripts=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
work=$(mktemp -d "${TMPDIR:-/tmp}/sitemap-package-test.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
trap 'exit 1' HUP INT TERM

cat > "$work/fixture.c" <<'C'
#include <stdio.h>
int main(void) { return puts("fixture") < 0; }
C
/usr/bin/clang -arch arm64 -arch x86_64 -mmacosx-version-min=11.0 -Wl,-headerpad_max_install_names \
    "$work/fixture.c" -o "$work/universal"
/usr/bin/codesign --force --sign - --identifier local.sitemap-bot.cli "$work/universal"
app="$work/Sitemap Bot.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp "$work/universal" "$app/Contents/MacOS/TestGUI"
cp "$work/universal" "$app/Contents/Resources/sitemap-bot"
cp "$scripts/THIRD-PARTY-NOTICES.txt" "$app/Contents/Resources/"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleIdentifier</key><string>local.sitemap-bot.desktop</string>
<key>CFBundleExecutable</key><string>TestGUI</string>
<key>CFBundleVersion</key><string>1.1</string>
<key>CFBundleShortVersionString</key><string>1.1</string>
</dict></plist>
PLIST
/usr/bin/codesign --force --sign - "$app"
"$scripts/macos.sh" --binary "$work/universal" --app "$app" --output "$work/output"
(
    cd "$work/output"
    /usr/bin/shasum -a 256 -c ./*.sha256
)
mkdir "$work/portable"
/usr/bin/unzip -q "$work/output/"*.zip -d "$work/portable"
prefix="$work/prefix with spaces"
"$work/portable/install.command" --prefix "$prefix"
"$work/portable/install.command" --prefix "$prefix"
[ "$("$prefix/bin/sitemap-bot")" = fixture ]
cmp "$work/universal" "$prefix/bin/sitemap-bot"
cmp "$scripts/THIRD-PARTY-NOTICES.txt" "$prefix/share/doc/sitemap-bot/THIRD-PARTY-NOTICES.txt"
installed_app="$prefix/Applications/Sitemap Bot.app"
/usr/bin/codesign --verify --deep --strict "$installed_app"
[ "$("$installed_app/Contents/MacOS/TestGUI")" = fixture ]
cmp "$work/universal" "$installed_app/Contents/Resources/sitemap-bot"

/usr/bin/lipo -thin arm64 "$work/universal" -output "$work/thin"
if "$scripts/macos.sh" --binary "$work/thin" --app "$app" --output "$work/unexpected"; then
    printf '%s\n' "Binary satu arsitektur seharusnya ditolak." >&2; exit 1
fi
cp "$work/universal" "$work/external-dylib"
/usr/bin/install_name_tool -change /usr/lib/libSystem.B.dylib /opt/homebrew/lib/mock.dylib "$work/external-dylib"
if "$scripts/macos.sh" --binary "$work/external-dylib" --app "$app" --output "$work/unexpected"; then
    printf '%s\n' "Binary dengan dependensi eksternal seharusnya ditolak." >&2; exit 1
fi
cp "$work/thin" "$app/Contents/Resources/sitemap-bot"
if "$scripts/macos.sh" --binary "$work/universal" --app "$app" --output "$work/unexpected"; then
    printf '%s\n' "Helper GUI yang berbeda dari CLI seharusnya ditolak." >&2; exit 1
fi
printf '%s\n' "Pengujian paket macOS lulus."
