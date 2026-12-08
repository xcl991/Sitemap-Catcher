"""Baca domain dari argumen CLI, file teks, atau stdin."""

import sys
from contextlib import nullcontext


def iter_domains(domains, source):
    """Hasilkan domain sesuai urutan masukan dan abaikan baris komentar atau kosong."""
    for domain in domains:
        value = domain.strip()
        if value and not value.startswith("#"):
            yield value

    if source is None:
        return
    stream = nullcontext(sys.stdin) if source == "-" else open(source, encoding="utf-8-sig", errors="surrogateescape")
    with stream as lines:
        for number, line in enumerate(lines):
            if number == 0:
                line = line.removeprefix("\ufeff")
            value = line.strip()
            if value and not value.startswith("#"):
                yield value
