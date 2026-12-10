"""The recorder's ten-second footage files. Nothing else lists the buffer folder.

Retention deletes files at any moment, so one can vanish between being listed and being read.
"""
from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

SEGMENT_SECONDS = 10


class Recording(NamedTuple):
    end: float  # when it finished recording (its modification time)
    size: int
    path: Path


def recordings(buffer: Path) -> list[Recording]:
    """Every footage file, oldest first. The last one may still be recording."""
    found = []
    for path in Path(buffer).glob('*.ts'):
        try:
            if not path.is_symlink() and path.is_file():
                info = path.stat()
                found.append(Recording(info.st_mtime, info.st_size, path))
        except FileNotFoundError:
            continue
    return sorted(found)


def finished(buffer: Path) -> list[Recording]:
    """Footage files that are closed and safe to copy or decode."""
    return recordings(buffer)[:-1]


def retained_segments(buffer: Path) -> list[tuple[float, float, Path]]:
    """Conservative (start, end, path) of finished files, with write gaps left open."""
    files = finished(buffer)
    return [(max(file.end - SEGMENT_SECONDS, files[i - 1].end) if i else file.end - SEGMENT_SECONDS, file.end, file.path)
            for i, file in enumerate(files)]
