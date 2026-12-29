from __future__ import annotations

import hashlib
import io
import mimetypes
import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from PIL import Image as PILImage

from src.trilobite.file_access import resolve_file_path
from src.trilobite.messages import Image
from src.trilobite.sandbox import session_tmp_dir

# Raster formats the completions API accepts as image_url content parts.
_API_IMAGE_MIMES = {"image/png", "image/jpeg", "image/gif", "image/webp"}

#: Largest picture accepted anywhere: uploads, reply-image archiving and the
#: image endpoints (bytes).
MAX_IMAGE_SIZE = 20 * 1024 * 1024

#: Raster suffixes: the formats a browser renders as a picture and archiving
#: accepts (an SVG would run script when opened directly).
RASTER_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})

#: Markdown image syntax: captures the target of ``![alt](target "title")``.
_MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)")

#: A URL scheme (``http:``, ``data:``, ...): the browser loads such a target
#: itself, so the session never resolves it.
_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")

# Explicit overrides for common image types so the extension is predictable
# regardless of platform quirks in ``mimetypes.guess_extension``.
_IMAGE_MIMES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
}

_REVERSE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}


def image_ext(mime_type: str) -> str:
    mime = mime_type.lower()
    ext = _IMAGE_MIMES.get(mime)
    if ext:
        return ext
    guessed = mimetypes.guess_extension(mime)
    return guessed or ".bin"


def ext_to_mime(ext: str) -> str:
    ext = ext.lower()
    mime = _REVERSE_MIMES.get(ext)
    if mime:
        return mime
    guessed, _ = mimetypes.guess_type(f"file{ext}")
    return guessed or "application/octet-stream"


def format_mtime(mtime: float) -> str:
    return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")


def _rasterize_svg(data: bytes) -> bytes | None:
    """Render an SVG to PNG bytes (resvg, bundled in the wheel)."""
    try:
        import resvg_py

        png = bytes(resvg_py.svg_to_bytes(svg_string=data.decode("utf-8", errors="replace")))
        return png or None
    except Exception:
        return None


def _has_alpha(img: PILImage.Image) -> bool:
    if img.mode in ("RGBA", "LA", "PA"):
        return True
    return img.mode == "P" and "transparency" in img.info


def _encode_compressed(img: PILImage.Image) -> tuple[bytes, str]:
    """Encode as the smaller of quality-85 JPEG and PNG.

    Images with transparency keep their alpha channel as PNG; opaque images
    pick whichever of JPEG and PNG compresses better (JPEG for photos, PNG
    for flat-color screenshots).
    """
    if _has_alpha(img):
        buf = io.BytesIO()
        img.convert("RGBA").save(buf, format="PNG")
        return buf.getvalue(), "image/png"
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    png = buf.getvalue()
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=85, optimize=True)
    jpeg = buf.getvalue()
    if len(jpeg) < len(png):
        return jpeg, "image/jpeg"
    return png, "image/png"


def normalize_image(data: bytes, mime_type: str) -> tuple[bytes, str] | None:
    """Convert image bytes into a format the completions API accepts.

    ``image_url`` content parts only take PNG / JPEG / GIF / WebP. Anything
    else (SVG, BMP, TIFF, ...) is re-encoded here: SVG via the bundled resvg
    renderer, other formats via Pillow. Returns ``(bytes, mime)`` or
    ``None`` when the image cannot be converted (broken data, unsupported
    and undecodable) -- callers must not store such images as image parts.
    """
    mime = mime_type.lower().split(";")[0].strip()
    if mime == "image/jpg":
        mime = "image/jpeg"
    if mime in _API_IMAGE_MIMES:
        return data, mime
    if mime == "image/svg+xml":
        png = _rasterize_svg(data)
        if png is None:
            return None
        data = png
    try:
        img = PILImage.open(io.BytesIO(data))
        img.load()
    except Exception:
        return None
    return _encode_compressed(img)


def transcode_image(data: bytes, mime_type: str) -> tuple[bytes, str] | None:
    """Re-encode an image as quality-92 JPEG (low-quality mode).

    Returns ``(jpeg_bytes, "image/jpeg")`` when the re-encode succeeded and
    is strictly smaller than the original; ``None`` otherwise so the caller
    keeps the original bytes. SVG (not raster-decodable) and animated images
    (a JPEG re-encode would drop all but the first frame) are left untouched.
    """
    if mime_type.lower() in ("image/svg+xml",):
        return None
    try:
        img = PILImage.open(io.BytesIO(data))
        img.load()
        if getattr(img, "is_animated", False):
            return None
        if img.mode in ("RGBA", "LA", "P", "PA"):
            # Flatten alpha onto white so transparent regions stay visible.
            rgba = img.convert("RGBA")
            flattened = PILImage.new("RGB", rgba.size, (255, 255, 255))
            flattened.paste(rgba, mask=rgba.split()[-1])
            img = flattened
        else:
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
        out = buf.getvalue()
    except Exception:
        return None
    if len(out) >= len(data):
        return None
    return out, "image/jpeg"


def stage_scratch_copy(session_dir: Path, filename: str, data: bytes) -> None:
    """Mirror a stored image where the session sees ``/tmp/images/<filename>``.

    Idempotent: an already staged file of the same size is left alone.
    """
    target = session_tmp_dir(session_dir) / "images" / filename
    if target.is_file() and target.stat().st_size == len(data):
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def save_image(
    session_dir: Path,
    data: bytes,
    mime_type: str,
    original_name: str = "",
    date: str = "",
    low_quality: bool = False,
) -> Image | None:
    """Store image bytes under ``session_dir/images/<hash>.ext`` and return Image metadata.

    The image is first normalized to an API-supported format (``normalize_image``);
    ``None`` is returned when that fails -- such an image must never reach an
    ``image_url`` content part.

    With ``low_quality`` the image is re-encoded as quality-92 JPEG first
    (when that shrinks it); the untouched original is kept alongside as
    ``<hash>.orig<ext>`` purely as a disk backup -- it is never referenced by
    history and never served.

    A copy of the stored bytes is also staged where the session sees
    ``/tmp/images/<hash>.ext``, so the model can reopen the image in later
    turns by reading that path. Copies, not hard links: ``/tmp`` is writable
    from bash and must not be able to damage the archived original.
    """
    normalized = normalize_image(data, mime_type)
    if normalized is None:
        return None
    data, mime_type = normalized
    images_dir = session_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    stored, stored_mime = data, mime_type
    if low_quality:
        transcoded = transcode_image(data, mime_type)
        if transcoded is not None:
            stored, stored_mime = transcoded
            orig_hash = hashlib.sha256(data).hexdigest()[:12]
            backup = images_dir / f"{orig_hash}.orig{image_ext(mime_type)}"
            if not backup.exists():
                backup.write_bytes(data)
    ext = image_ext(stored_mime)
    filename = f"{hashlib.sha256(stored).hexdigest()[:12]}{ext}"
    (images_dir / filename).write_bytes(stored)
    stage_scratch_copy(session_dir, filename, stored)
    return Image(
        filename=filename,
        mime_type=stored_mime,
        original_name=original_name or filename,
        date=date,
    )


def archive_reply_images(
    session_dir: Path,
    text: str,
    working_dir: Path | None = None,
    additional_dirs: Sequence[Path] | None = None,
) -> dict[str, str]:
    """Archive the session pictures a message text points at.

    A reply embeds a picture by a path the model knows: the session scratch dir
    (``![chart](/tmp/chart.png)``) or a workspace file
    (``![chart](docs/chart.png)``). Neither is stable -- the scratch path may be
    overwritten by a later turn and the workspace file edited -- so the bytes
    are copied into the session's content-addressed ``images/`` store *now*, and
    the message keeps the mapping ``{"<target>": "<hash>.<ext>"}``. Re-rendering
    the message later then resolves to the picture as it was when it was
    written, from an immutable hash-named URL.

    Targets that resolve outside the session (missing files, non-images,
    pictures that cannot be normalized, paths outside the workspace and its
    additional dirs) are skipped -- such a reference stays a path reference.
    Storing is content-addressed, so a picture that is already archived is
    reused rather than written twice.
    """
    tmp_dir = session_tmp_dir(session_dir).resolve()
    refs: dict[str, str] = {}
    for match in _MARKDOWN_IMAGE_RE.finditer(text):
        target = match.group(1).strip()
        if target in refs:
            continue
        path = _resolve_reply_target(target, tmp_dir, working_dir, additional_dirs)
        if path is None:
            continue
        filename = _archive_image_file(session_dir, path)
        if filename:
            refs[target] = filename
    return refs


def _resolve_reply_target(
    target: str,
    tmp_dir: Path,
    working_dir: Path | None,
    additional_dirs: Sequence[Path] | None,
) -> Path | None:
    """The host path a reply's markdown image target names, or ``None``.

    ``/tmp/...`` is the session's own scratch dir, except when the workspace
    itself lives under ``/tmp``: then the real workspace path wins (the tools
    see it that way too). Anything else is a workspace path resolved like the
    file tools do, so it must stay inside the working dir or one of the
    additional dirs (a path needing a permission prompt is not archived -- the
    reference keeps pointing at the file).
    """
    if target.startswith("//") or _SCHEME_RE.match(target):
        return None
    if target.startswith("/tmp/"):
        rel = target[len("/tmp/"):]
        if not rel or ".." in Path(rel).parts:
            return None
        workspace = _workspace_picture(target, working_dir, additional_dirs)
        if workspace is not None:
            return workspace
        return (tmp_dir / rel).resolve()
    return _workspace_picture(target, working_dir, additional_dirs)


def _workspace_picture(
    target: str,
    working_dir: Path | None,
    additional_dirs: Sequence[Path] | None,
) -> Path | None:
    """A target inside the workspace / additional dirs, or ``None``."""
    if working_dir is None:
        return None
    dirs = list(additional_dirs or ())
    path, error, permission = resolve_file_path(target, Path(working_dir), dirs)
    if error or permission or path is None:
        return None
    roots = [Path(working_dir), *dirs]
    if not any(path.is_relative_to(root.resolve()) for root in roots):
        return None
    return path


def _archive_image_file(session_dir: Path, path: Path) -> str | None:
    """Copy one picture into ``images/``; returns its content-hash name."""
    if not path.is_file() or path.suffix.lower() not in RASTER_IMAGE_EXTS:
        return None
    try:
        if path.stat().st_size > MAX_IMAGE_SIZE:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    normalized = normalize_image(data, ext_to_mime(path.suffix))
    if normalized is None:
        return None
    data, mime_type = normalized
    images_dir = session_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{hashlib.sha256(data).hexdigest()[:12]}{image_ext(mime_type)}"
    stored = images_dir / filename
    if not stored.is_file():
        stored.write_bytes(data)
    stage_scratch_copy(session_dir, filename, data)
    return filename
