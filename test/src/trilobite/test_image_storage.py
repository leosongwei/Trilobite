"""Behavioral tests for ``src/trilobite/image_storage.py``.

Focus: archiving the scratch-dir pictures a reply points at
(``archive_scratch_images``) into the session's content-addressed image store.
"""

from __future__ import annotations

import hashlib
import io

from PIL import Image as PILImage

from src.trilobite.image_storage import archive_scratch_images


def png_bytes(color: tuple[int, int, int]) -> bytes:
    """A minimal PNG of one flat colour (distinct colours -> distinct bytes)."""
    buf = io.BytesIO()
    PILImage.new("RGB", (4, 4), color).save(buf, format="PNG")
    return buf.getvalue()


def hash_name(data: bytes, ext: str = ".png") -> str:
    return f"{hashlib.sha256(data).hexdigest()[:12]}{ext}"


class TestArchiveScratchImages:
    def test_archives_a_referenced_scratch_picture(self, tmp_path):
        session_dir = tmp_path / "sess"
        tmp_dir = session_dir / "tmp"
        tmp_dir.mkdir(parents=True)
        data = png_bytes((255, 0, 0))
        (tmp_dir / "chart.png").write_bytes(data)

        refs = archive_scratch_images(session_dir, "see ![chart](/tmp/chart.png) above")

        name = hash_name(data)
        assert refs == {"/tmp/chart.png": name}
        assert (session_dir / "images" / name).read_bytes() == data
        # The archived copy is staged where the model sees /tmp/images/.
        assert (tmp_dir / "images" / name).read_bytes() == data

    def test_same_reference_twice_yields_one_entry(self, tmp_path):
        session_dir = tmp_path / "sess"
        tmp_dir = session_dir / "tmp"
        tmp_dir.mkdir(parents=True)
        data = png_bytes((0, 255, 0))
        (tmp_dir / "chart.png").write_bytes(data)

        text = "![a](/tmp/chart.png) and again ![b](/tmp/chart.png)"
        assert list(archive_scratch_images(session_dir, text)) == ["/tmp/chart.png"]

    def test_reference_to_an_archived_copy_resolves_to_the_same_file(self, tmp_path):
        session_dir = tmp_path / "sess"
        tmp_dir = session_dir / "tmp"
        tmp_dir.mkdir(parents=True)
        data = png_bytes((0, 0, 255))
        name = hash_name(data)
        (tmp_dir / "images").mkdir()
        (tmp_dir / "images" / name).write_bytes(data)

        refs = archive_scratch_images(session_dir, f"![chart](/tmp/images/{name})")

        assert refs == {f"/tmp/images/{name}": name}
        assert sorted(p.name for p in (session_dir / "images").iterdir()) == [name]

    def test_overwritten_scratch_file_keeps_its_archived_bytes(self, tmp_path):
        session_dir = tmp_path / "sess"
        tmp_dir = session_dir / "tmp"
        tmp_dir.mkdir(parents=True)
        first, second = png_bytes((255, 0, 0)), png_bytes((10, 20, 30))
        (tmp_dir / "chart.png").write_bytes(first)

        first_refs = archive_scratch_images(session_dir, "![chart](/tmp/chart.png)")
        # A later turn rewrites the same scratch path.
        (tmp_dir / "chart.png").write_bytes(second)
        second_refs = archive_scratch_images(session_dir, "![chart](/tmp/chart.png)")

        assert first_refs != second_refs
        assert (session_dir / "images" / hash_name(first)).read_bytes() == first
        assert (session_dir / "images" / hash_name(second)).read_bytes() == second

    def test_skips_targets_outside_the_scratch_dir(self, tmp_path):
        session_dir = tmp_path / "sess"
        tmp_dir = session_dir / "tmp"
        tmp_dir.mkdir(parents=True)
        data = png_bytes((1, 2, 3))
        (session_dir / "outside.png").write_bytes(data)
        (tmp_dir / "chart.png").write_bytes(data)

        refs = archive_scratch_images(
            session_dir,
            "![a](/tmp/../outside.png) ![b](https://example.com/x.png) "
            "![c](chart.png) ![d](/etc/passwd)",
        )

        assert refs == {}

    def test_skips_missing_and_non_image_files(self, tmp_path):
        session_dir = tmp_path / "sess"
        tmp_dir = session_dir / "tmp"
        tmp_dir.mkdir(parents=True)
        (tmp_dir / "notes.txt").write_text("hello")

        refs = archive_scratch_images(
            session_dir, "![a](/tmp/gone.png) ![b](/tmp/notes.txt)"
        )

        assert refs == {}
        assert not (session_dir / "images").exists()
