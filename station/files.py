"""Small file helpers shared by the core.

What it does:
    write_file_atomically() writes a whole file so that a reader (or a power cut) only ever
    sees the old content or the complete new content, never half a file:
        1. the text goes to a temporary file with a unique name in the same folder,
        2. the temporary file is flushed to the SD card (fsync),
        3. it is renamed over the real file (os.replace is atomic on the same filesystem),
        4. the folder itself is flushed, so the rename survives a power cut.
    Two writers of the same file never share a temporary file, so they cannot mix their text.

Inputs:
    The path and the text (or bytes) to write.

Example:
    write_file_atomically(Path("tmp/station/jobs/meteor-lrpt-20261203-114302.json"), '{"state": "running"}')
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


def write_file_atomically(path: Path, content: str | bytes, encoding: str = "utf-8") -> None:
    """Replace `path` with `content` in one step (see the module description)."""
    data = content.encode(encoding) if isinstance(content, str) else content
    folder = path.parent
    folder.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(dir=str(folder), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as temporary_file:
            temporary_file.write(data)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        # leave no half-written temporary file behind
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise
    flush_folder(folder)


def flush_folder(folder: Path) -> None:
    """fsync a folder so a rename inside it is on the card (not possible everywhere; then skip)."""
    try:
        folder_handle = os.open(str(folder), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(folder_handle)
    except OSError:
        pass
    finally:
        os.close(folder_handle)
