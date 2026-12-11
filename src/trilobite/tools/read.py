import base64
from pathlib import Path
from typing import Any

from src.trilobite.file_access import resolve_file_path
from src.trilobite.image_storage import format_mtime, save_image
from src.trilobite.messages import Image
from src.trilobite.sandbox import FileSandbox
from src.trilobite.tools.tool import Tool


class ReadTool(Tool):
    name = "read"
    description = (
        "Read content from a file in the working directory. Only the first "
        "50 lines / 10000 chars are returned by default; if the file is "
        "longer a trailing marker says so and how to continue -- increase "
        "limit_lines or limit_chars, or pass start_line to page forward."
    )
    image_description = (
        "Read content from a file in the working directory. Only the first "
        "50 lines / 10000 chars are returned by default; if the file is "
        "longer a trailing marker says so and how to continue -- increase "
        "limit_lines or limit_chars, or pass start_line to page forward. "
        "If the file is a supported image (PNG, JPEG, GIF, WebP), the tool "
        "stores the image in the session and returns a self-closing "
        "`<image .../>` marker. The actual image is then sent as a follow-up "
        "user message so the model can see it."
    )

    def to_openai_tool(self, enable_vl: bool = False) -> dict:
        d = super().to_openai_tool(enable_vl)
        if enable_vl:
            d["function"]["description"] = self.image_description
        return d

    parameters = {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Path to the file relative to working directory.",
            },
            "limit_lines": {
                "type": "integer",
                "default": 50,
                "description": (
                    "Max lines to return (default 50). Increase to read more "
                    "of a long file."
                ),
            },
            "start_line": {
                "type": "integer",
                "default": 0,
                "description": (
                    "Line number to start from, 0-indexed (default 0). Use to "
                    "page through a file longer than limit_lines."
                ),
            },
            "limit_chars": {
                "type": "integer",
                "default": 10000,
                "description": (
                    "Max characters to return (default 10000). Increase if "
                    "content is cut off."
                ),
            },
        },
        "required": ["filename"],
    }

    def execute(
        self,
        working_dir: Path,
        session_dir: Path,
        additional_dirs: list[Path] | None = None,
        session_tmp: Path | None = None,
        file_sandbox: FileSandbox | None = None,
        config: dict | None = None,
        filename: str = "",
        limit_lines: int = 50,
        start_line: int = 0,
        limit_chars: int = 10000,
        **kwargs: Any,
    ) -> str | dict[str, Any]:
        filepath, error, perm_path = resolve_file_path(
            filename, working_dir, additional_dirs, session_tmp
        )
        if perm_path:
            return {"result": error, "permission": perm_path}
        if error:
            return error

        sandbox = file_sandbox or FileSandbox(False)
        args = {
            "path": str(filepath),
            "name": filename,
            "start_line": start_line,
            "limit_lines": limit_lines,
            "limit_chars": limit_chars,
        }
        out = sandbox.run("read_file", args)
        if not out["ok"]:
            return out["error"]

        if out.get("kind") == "image":
            image = self._store_image(session_dir, out, config)
            if image is not None:
                marker = (
                    f'<image filename="{image.filename}" '
                    f'original_name="{image.original_name}" '
                    f'mime="{image.mime_type}" '
                    f'modified="{image.date}" />'
                )
                return {"result": marker, "image": image}
            # Not convertible to an API-supported raster format: fall
            # through and read it as text instead.
            out = sandbox.run("read_file", {**args, "text_only": True})
            if not out["ok"]:
                return out["error"]

        return out["result"]

    @staticmethod
    def _store_image(session_dir: Path, out: dict, config: dict | None) -> Image | None:
        """Persist the image bytes the worker returned into the session dir."""
        try:
            data = base64.b64decode(out["data"])
        except Exception:
            return None
        return save_image(
            session_dir,
            data,
            out["mime"],
            original_name=out["original_name"],
            date=format_mtime(out["mtime"]),
            low_quality=bool((config or {}).get("low_quality_images", True)),
        )
