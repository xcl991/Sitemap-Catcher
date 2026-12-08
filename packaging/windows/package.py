"""Build a per-user Windows installer and portable archive from the release executables."""

import argparse
import hashlib
import os
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile
from pathlib import Path


HERE = Path(__file__).resolve().parent
APP = "Sitemap Bot.exe"
CLI = "sitemap-bot.exe"
NOTICES = "THIRD-PARTY-NOTICES.txt"


def verify_pe(path, subsystem, machine):
    """Reject stale host binaries and console builds accidentally used as the GUI."""
    with path.open("rb") as binary:
        if binary.read(2) != b"MZ":
            raise ValueError(f"{path} bukan executable Windows")
        binary.seek(60)
        position = struct.unpack("<I", binary.read(4))[0]
        binary.seek(position)
        if binary.read(4) != b"PE\0\0":
            raise ValueError(f"Header PE tidak valid: {path}")
        if struct.unpack("<H", binary.read(2))[0] != machine:
            raise ValueError(f"Arsitektur tidak sesuai: {path}")
        binary.seek(position + 24 + 68)
        if struct.unpack("<H", binary.read(2))[0] != subsystem:
            raise ValueError(f"Subsystem PE tidak sesuai: {path}")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def package(inputs, output, makensis):
    manifest = (HERE.parent.parent / "Cargo.toml").read_text(encoding="utf-8")
    package_section = re.search(r"(?ms)^\[package\]\s*(.*?)(?=^\[|\Z)", manifest)
    version = re.search(r'(?m)^version\s*=\s*"(\d+\.\d+\.\d+)"', package_section[1])[1]
    stem = f"sitemap-bot-{version}-windows-x64"
    source_files = {APP: inputs / APP, CLI: inputs / CLI, NOTICES: HERE / NOTICES}
    verify_pe(source_files[APP], subsystem=2, machine=0x8664)
    verify_pe(source_files[CLI], subsystem=3, machine=0x8664)
    if not source_files[NOTICES].stat().st_size:
        raise ValueError("Pemberitahuan lisensi kosong")

    output.mkdir(parents=True, exist_ok=True)
    # Stage on the destination volume so publishing each complete artifact is atomic.
    with tempfile.TemporaryDirectory(dir=output, prefix=".sitemap-win-") as work:
        staging = Path(work).resolve()
        payload = staging / "payload"
        payload.mkdir()
        for name, source in source_files.items():
            shutil.copyfile(source, payload / name)
        setup = staging / f"{stem}-setup.exe"
        portable = staging / f"{stem}.zip"
        checksum = staging / f"{stem}.sha256"

        switch = "/" if os.name == "nt" else "-"
        subprocess.run([
            makensis, f"{switch}V2", f"{switch}WX", f"{switch}DAPP_VERSION={version}",
            f"{switch}DPAYLOAD_DIR={payload}", f"{switch}DSETUP_FILE={setup}",
            f"{switch}DAPP_ICON={HERE.parent.parent / 'gui' / 'windows' / 'SitemapBot.ico'}",
            str(HERE / "setup.nsi"),
        ], check=True)
        verify_pe(setup, subsystem=2, machine=0x014C)  # NSIS loader for the x64 payload
        with zipfile.ZipFile(portable, "w") as archive:
            for name in source_files:
                entry = zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0))
                entry.create_system = 0  # DOS archive metadata, independent of build host
                entry.external_attr = 0x20
                entry.compress_type = zipfile.ZIP_DEFLATED
                with archive.open(entry, "w") as dest, (payload / name).open("rb") as source:
                    shutil.copyfileobj(source, dest)
        with zipfile.ZipFile(portable) as archive:
            if archive.testzip() is not None or archive.namelist() != list(source_files):
                raise ValueError("Validasi ZIP portabel gagal")
        checksum.write_bytes("".join(f"{sha256(p)}  {p.name}\n" for p in [setup, portable]).encode("ascii"))
        for artifact in [setup, portable, checksum]:
            destination = output / artifact.name
            os.replace(artifact, destination)
            print(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="Folder executable GUI dan CLI Windows")
    parser.add_argument("--output", type=Path, default=Path("dist"), help="Folder tujuan installer dan ZIP")
    parser.add_argument("--makensis", default="makensis", help="Compiler NSIS 3")
    args = parser.parse_args()
    package(args.input, args.output, args.makensis)


if __name__ == "__main__":
    main()
