"""Images attached to WorkItem descriptions.

All images share one flat directory, ``<config_dir>/wi_files``, where the file
name is the content hash: the sha256 hex digest truncated to 10 characters, a
longer prefix only when a *different* image already owns that prefix. Identical
bytes therefore always land on the same existing file.

A description references the images with the markdown snippet the editor
inserts: ``![image 1](/tmp/<hash>.png)``. ``/tmp`` is where the scheduler stages
the files for the lane session (its scratch directory), so the model can open
them with the ordinary ``read`` tool.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path

from src.trilobite.config import get_config_dir
from src.trilobite.image_storage import image_ext

#: The subdirectory of the config directory holding WI images.
DIRNAME = "wi_files"
#: Shortest hash prefix a file name uses.
MIN_HASH_CHARS = 10
#: Largest image the upload endpoint accepts.
MAX_IMAGE_BYTES = 20 * 1024 * 1024

#: Markdown image snippets pointing at the session scratch directory. The
#: caption is user-editable, so only the path identifies the image.
_REF_RE = re.compile(r"!\[[^\]]*\]\(/tmp/([A-Za-z0-9][A-Za-z0-9._-]*)\)")
#: A stored file name: hash prefix + image extension, nothing else (the regex
#: is also the path-traversal guard for the download endpoint).
_NAME_RE = re.compile(r"[a-f0-9]{10,64}\.[a-z0-9]+")


def wi_files_dir() -> Path:
    return get_config_dir() / DIRNAME


def parse_refs(description: str | None) -> list[str]:
    """Image file names referenced by *description*, in order, no duplicates."""
    names: list[str] = []
    for name in _REF_RE.findall(description or ""):
        if name not in names:
            names.append(name)
    return names


def file_path(filename: str) -> Path | None:
    """Path of a stored image, or ``None`` for a name that cannot be one."""
    if not _NAME_RE.fullmatch(filename):
        return None
    return wi_files_dir() / filename


def _ext_for(mime_type: str, original_name: str) -> str:
    ext = image_ext(mime_type or "")
    if ext != ".bin":
        return ext
    suffix = Path(original_name or "").suffix.lower()
    if re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        return suffix
    return ".png"


def store_image(data: bytes, mime_type: str, original_name: str = "") -> str:
    """Store image bytes in ``wi_files``; returns the file name.

    The name is the hash truncated to ``MIN_HASH_CHARS``; a prefix already
    owned by a *different* image is lengthened until it is unique, while a
    prefix owned by the *same* bytes reuses that file (nothing is written).
    """
    directory = wi_files_dir()
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    by_stem = {path.stem: path for path in directory.iterdir() if path.is_file()}
    for length in range(MIN_HASH_CHARS, len(digest) + 1):
        existing = by_stem.get(digest[:length])
        if existing is None:
            name = digest[:length] + _ext_for(mime_type, original_name)
            tmp = directory / f".{name}.tmp"
            tmp.write_bytes(data)
            tmp.replace(directory / name)
            return name
        if hashlib.sha256(existing.read_bytes()).hexdigest() == digest:
            return existing.name
    raise RuntimeError("sha256 prefix collision beyond the full digest")


def stage_for_session(description: str | None, tmp_dir: Path) -> list[str]:
    """Copy the images *description* references into a session's scratch dir.

    Returns the file names that are now present there; references whose file
    is gone are skipped (a stale snippet must not break dispatch).
    """
    staged: list[str] = []
    for name in parse_refs(description):
        source = file_path(name)
        if source is None or not source.is_file():
            continue
        try:
            tmp_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, tmp_dir / name)
        except OSError:
            continue
        staged.append(name)
    return staged
