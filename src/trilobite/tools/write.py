from pathlib import Path
from typing import Any, Literal

from src.trilobite.file_access import resolve_file_path
from src.trilobite.sandbox import FileSandbox
from src.trilobite.tools.tool import Tool

WriteMode = Literal["overwrite", "append"]


class WriteTool(Tool):
    name = "write"
    description = (
        "Create, append to, or entirely replace a file. mode overwrite "
        "(default) replaces the whole file; append adds content at EOF. "
        "Missing parent directories are created automatically."
    )
    parameters = {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Path to the file relative to working directory.",
            },
            "content": {
                "type": "string",
                "description": "The full content to write to the file.",
            },
            "mode": {
                "type": "string",
                "enum": ["overwrite", "append"],
                "default": "overwrite",
                "description": "overwrite replaces the whole file (default); append adds content at the end without adding a newline.",
            },
        },
        "required": ["filename", "content"],
    }

    def execute(
        self,
        working_dir: Path,
        session_dir: Path,
        additional_dirs: list[Path] | None = None,
        session_tmp: Path | None = None,
        file_sandbox: FileSandbox | None = None,
        filename: str = "",
        content: str = "",
        mode: str = "overwrite",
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
        out = sandbox.run(
            "write_file",
            {
                "path": str(filepath),
                "name": filename,
                "content": content,
                "mode": mode,
            },
        )
        if not out["ok"]:
            return out["error"]
        return out["result"]
