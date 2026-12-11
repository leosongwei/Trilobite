from pathlib import Path
from typing import Any

from src.trilobite.file_access import resolve_file_path
from src.trilobite.sandbox import FileSandbox
from src.trilobite.tools.tool import Tool


class EditTool(Tool):
    name = "edit"
    description = (
        "Exact string replacement in an existing file. old_string must be "
        "unique unless replace_all is set; it must not be empty (use write to "
        "create or overwrite a file)."
    )
    parameters = {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Path to the file relative to working directory.",
            },
            "old_string": {
                "type": "string",
                "description": "The exact text to replace, copied verbatim from the read output.",
            },
            "new_string": {
                "type": "string",
                "description": "The text to replace it with.",
            },
            "replace_all": {
                "type": "boolean",
                "default": False,
                "description": "Replace every occurrence of old_string. Default false.",
            },
        },
        "required": ["filename", "old_string", "new_string"],
    }

    def execute(
        self,
        working_dir: Path,
        session_dir: Path,
        additional_dirs: list[Path] | None = None,
        session_tmp: Path | None = None,
        file_sandbox: FileSandbox | None = None,
        filename: str = "",
        old_string: str = "",
        new_string: str = "",
        replace_all: bool = False,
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
            "edit_file",
            {
                "path": str(filepath),
                "name": filename,
                "old_string": old_string,
                "new_string": new_string,
                "replace_all": replace_all,
            },
        )
        if not out["ok"]:
            return out["error"]
        result: dict[str, Any] = {"result": out["result"]}
        if "diff" in out:
            result["diff"] = out["diff"]
        return result
