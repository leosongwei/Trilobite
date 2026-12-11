from pathlib import Path
from typing import Any

from src.trilobite.file_access import resolve_file_path
from src.trilobite.sandbox import FileSandbox
from src.trilobite.tools.tool import Tool


class GrepTool(Tool):
    name = "grep"
    description = (
        "Search file contents with a regular expression. Returns matching "
        "lines as 'path:line: content'. Respects .gitignore in git repos. "
        "Prefer this over bash grep for searching the codebase."
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Regular expression (Python re syntax) to search for.",
            },
            "path": {
                "type": "string",
                "description": (
                    "File or directory to search in, relative to the working "
                    "directory. Defaults to the working directory root."
                ),
            },
            "glob": {
                "type": "string",
                "description": (
                    "File glob filter, e.g. '*.py' or 'tools/*.py'. Matches by "
                    "basename or path; a path pattern matches at any depth."
                ),
            },
            "output_mode": {
                "type": "string",
                "enum": ["content", "files_with_matches", "count"],
                "default": "content",
                "description": (
                    "content = matching lines (default); files_with_matches = "
                    "only file paths with a match; count = match count per file."
                ),
            },
            "case_insensitive": {
                "type": "boolean",
                "default": False,
                "description": "Case-insensitive match.",
            },
            "context": {
                "type": "integer",
                "default": 0,
                "description": "Lines of context to show before and after each match (like grep -C).",
            },
            "max_results": {
                "type": "integer",
                "default": 100,
                "description": "Max number of result lines to return.",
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
        glob: str = "",
        output_mode: str = "content",
        case_insensitive: bool = False,
        context: int = 0,
        max_results: int = 100,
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
            "grep_files",
            {
                "path": str(root),
                "name": path or ".",
                "working_dir": str(working_dir),
                "pattern": pattern,
                "glob": glob,
                "output_mode": output_mode,
                "case_insensitive": case_insensitive,
                "context": context,
                "max_results": max_results,
            },
        )
        if not out["ok"]:
            return out["error"]
        return out["result"]
