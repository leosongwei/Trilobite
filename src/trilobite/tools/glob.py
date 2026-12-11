from pathlib import Path
from typing import Any

from src.trilobite.file_access import resolve_file_path
from src.trilobite.sandbox import FileSandbox
from src.trilobite.tools.tool import Tool


class GlobTool(Tool):
    name = "glob"
    description = (
        "Find files by name pattern under a directory. Returns matching paths "
        "(relative to the working directory) sorted by modification time, "
        "newest first. Respects .gitignore in git repos. Prefer this over "
        "bash `find` when looking for files by name."
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": (
                    "Glob pattern, e.g. '**/*.py', 'src/**/*.ts', '*.md'. "
                    "Supports ** for recursive matching."
                ),
            },
            "path": {
                "type": "string",
                "description": (
                    "Directory to search in, relative to the working "
                    "directory. Defaults to the working directory root."
                ),
            },
            "limit": {
                "type": "integer",
                "default": 100,
                "description": "Max number of matches to return.",
            },
        },
        "required": ["pattern"],
    }

    def execute(
        self,
        working_dir: Path,
        session_dir: Path,
        additional_dirs: list[Path] | None = None,
        session_tmp: Path | None = None,
        file_sandbox: FileSandbox | None = None,
        pattern: str = "",
        path: str = "",
        limit: int = 100,
        **kwargs: Any,
    ) -> str:
        root, error, perm_path = resolve_file_path(
            path or ".", working_dir, additional_dirs, session_tmp
        )
        if perm_path:
            return f"Error: {error}"
        if error:
            return error

        sandbox = file_sandbox or FileSandbox(False)
        out = sandbox.run(
            "glob_files",
            {
                "path": str(root),
                "name": path or ".",
                "working_dir": str(working_dir),
                "pattern": pattern,
                "limit": limit,
            },
        )
        if not out["ok"]:
            return out["error"]
        return out["result"]
