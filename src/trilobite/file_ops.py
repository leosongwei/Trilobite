"""Filesystem operations behind the read/write/edit/glob/grep tools.

The functions run in two places: inside the server process when the session
runs without the sandbox, and as a standalone script under bubblewrap
otherwise (``python3 file_ops.py`` reads one JSON request
``{"op": <name>, "args": {...}}`` from stdin and writes the JSON result to
stdout). That is why the module only uses the standard library -- the system
interpreter that runs it under bwrap imports nothing from trilobite.

Every function returns a JSON-ready dict: ``{"ok": True, "result": str}``
plus optional payload (``kind``/``data`` for images, ``diff`` for edits), or
``{"ok": False, "error": str}``. Paths arrive already resolved and authorized
by the caller (``file_access.resolve_file_path``); ``name`` is the model-facing
path used in messages.
"""

from __future__ import annotations

import base64
import difflib
import fnmatch
import json
import mimetypes
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Literal

#: Line-ending style of a text file, used when editing/saving content.
LineEndingStyle = Literal["lf", "crlf", "mixed"]

#: Directories never worth walking outside a git worktree (inside one
#: .gitignore is the source of truth).
NOISE_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "env",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".eggs",
        ".next",
        ".nuxt",
        ".cache",
        ".sass-cache",
        "target",
        ".gradle",
    }
)

#: Lines of unchanged context kept around an edit when building its diff.
_CONTEXT_LINES = 6


def failure(message: str) -> dict:
    """The only error shape the worker protocol carries."""
    return {"ok": False, "error": message}


def _ok(result: str, **extra) -> dict:
    return {"ok": True, "result": result, **extra}


# ── line endings ──────────────────────────────────────────────────────────


def detect_line_ending(text: str) -> LineEndingStyle:
    """Classify line endings: pure CRLF, pure LF, or mixed (lone CR / both)."""
    has_crlf = False
    has_lf = False
    has_lone_cr = False
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\r":
            if i + 1 < n and text[i + 1] == "\n":
                has_crlf = True
                i += 2
                continue
            has_lone_cr = True
        elif c == "\n":
            has_lf = True
        i += 1
    if has_lone_cr or (has_crlf and has_lf):
        return "mixed"
    if has_crlf:
        return "crlf"
    return "lf"


def to_model_view(text: str, style: LineEndingStyle) -> str:
    """Normalize a pure-CRLF text to LF for matching; leave others as-is."""
    if style == "crlf":
        return text.replace("\r\n", "\n")
    return text


def materialize(text: str, style: LineEndingStyle) -> str:
    """Restore the original line-ending style after editing the LF view."""
    if style == "crlf":
        return text.replace("\r\n", "\n").replace("\n", "\r\n")
    return text


# ── file discovery (glob / grep) ──────────────────────────────────────────


def discover_files(root: Path) -> list[Path]:
    """List files under *root*, honouring .gitignore when root is a worktree."""
    files = _git_files(root)
    if files is not None:
        return files
    return _walk_files(root)


def _git_files(root: Path) -> list[Path] | None:
    """``git ls-files`` view of *root*, or None when the git call is unusable."""
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        return None
    if result.returncode != 0:
        return None
    files: list[Path] = []
    for name in result.stdout.split("\0"):
        if not name:
            continue
        path = root / name
        if path.is_file():
            files.append(path)
    return files


def _walk_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in NOISE_DIRS]
        for filename in filenames:
            files.append(Path(dirpath) / filename)
    return files


def relpath(path: Path, working_dir: Path) -> str:
    """Render *path* relative to *working_dir*, or absolute when outside it."""
    try:
        return str(path.relative_to(working_dir))
    except ValueError:
        return str(path)


# ── read ──────────────────────────────────────────────────────────────────


def read_file(
    path: str,
    name: str,
    start_line: int = 0,
    limit_lines: int = 50,
    limit_chars: int = 10000,
    text_only: bool = False,
) -> dict:
    filepath = Path(path)
    if not filepath.exists():
        return failure(f"Error: File not found: {name}")
    if filepath.is_dir():
        return failure(f"Error: {name} is a directory")

    mime, _ = mimetypes.guess_type(str(filepath))
    if not text_only and mime and mime.startswith("image/"):
        try:
            data = filepath.read_bytes()
        except Exception as e:
            return failure(f"Error reading image: {e}")
        return {
            "ok": True,
            "kind": "image",
            "data": base64.b64encode(data).decode("ascii"),
            "mime": mime,
            "original_name": filepath.name,
            "mtime": filepath.stat().st_mtime,
        }

    try:
        content = filepath.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return failure(f"Error reading file: {e}")

    lines = content.splitlines()
    sliced = lines[start_line : start_line + limit_lines]
    text = "\n".join(sliced)
    if len(text) > limit_chars:
        text = text[:limit_chars] + (
            f"\n... [truncated at {limit_chars} characters; increase "
            f"limit_chars to see more]"
        )
    end_line = start_line + len(sliced)
    if end_line < len(lines):
        text += (
            f"\n... [showing lines {start_line}-{end_line - 1} of "
            f"{len(lines)} (0-indexed); call read again with "
            f"start_line={end_line} or a larger limit_lines to continue]"
        )
    return _ok(text)


# ── write ─────────────────────────────────────────────────────────────────


def write_file(
    path: str, name: str, content: str = "", mode: str = "overwrite"
) -> dict:
    filepath = Path(path)
    if filepath.exists() and filepath.is_dir():
        return failure(f"Error: {name} is a directory")
    if mode not in ("overwrite", "append"):
        return failure(f"Error: invalid mode '{mode}' - use 'overwrite' or 'append'.")

    filepath.parent.mkdir(parents=True, exist_ok=True)

    if mode == "append":
        # Write bytes so supplied line endings are preserved verbatim
        # (write_text would translate newlines).
        with filepath.open("ab") as f:
            f.write(content.encode("utf-8"))
        return _ok(f"Appended to: {name}")

    existed = filepath.exists()
    filepath.write_bytes(content.encode("utf-8"))
    action = "Created" if not existed else "Written"
    return _ok(f"{action}: {name}")


# ── edit ──────────────────────────────────────────────────────────────────


def edit_file(
    path: str,
    name: str,
    old_string: str = "",
    new_string: str = "",
    replace_all: bool = False,
) -> dict:
    filepath = Path(path)
    if not filepath.exists():
        return failure(f"Error: File not found: {name} (use the write tool to create it)")
    if filepath.is_dir():
        return failure(f"Error: {name} is a directory")
    if old_string == "":
        return failure(
            "Error: old_string must not be empty. Use the write tool to create or overwrite a file."
        )
    if old_string == new_string:
        return failure("Error: old_string and new_string are identical - nothing to change.")

    try:
        raw = filepath.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return failure(f"Error reading file: {e}")

    # Match on the LF view of a CRLF file so old_string copied from read
    # output (always LF) still lines up; the result is converted back.
    style = detect_line_ending(raw)
    content = to_model_view(raw, style)
    old_view = to_model_view(old_string, style)
    new_view = to_model_view(new_string, style)

    count = content.count(old_view)
    if count == 0:
        return failure(
            f"Error: old_string not found in {name}. "
            "Make sure it matches the file content exactly, including "
            "whitespace and indentation."
        )
    if count > 1 and not replace_all:
        return failure(
            f"Error: old_string found {count} times in {name} - it must "
            "be unique. Add more surrounding context to old_string, or set "
            "replace_all=true to replace every occurrence."
        )

    if replace_all:
        new_content = content.replace(old_view, new_view)
    else:
        new_content = content.replace(old_view, new_view, 1)

    # Write bytes to preserve the original line endings verbatim
    # (read_text/write_text default to universal-newline translation).
    filepath.write_bytes(materialize(new_content, style).encode("utf-8"))

    return _ok(
        f"File updated: {name}",
        diff=_build_diff_rows(content, new_content, old_view),
    )


def _build_diff_rows(
    old_content: str, new_content: str, old_str: str
) -> list[dict]:
    """Build a line-level unified diff of the changed region with real line numbers.

    A context window of ``_CONTEXT_LINES`` complete lines is taken around the
    replacement. Because ``new_content`` is ``old_content`` with the change
    applied in place, the text before the change is identical, so the window
    starts at the same absolute line number in both files. ``difflib`` then
    classifies each window line as equal/added/removed and we stamp it with its
    real (1-based) file line number -- ``old`` for lines in the original file,
    ``new`` for lines in the result.
    """
    old_len = len(old_content)
    pos = old_content.index(old_str)
    old_end = pos + len(old_str)
    size_delta = len(new_content) - old_len

    # Find ctx_start: go back _CONTEXT_LINES newlines from pos
    ctx_start = pos
    for _ in range(_CONTEXT_LINES):
        nl = old_content.rfind("\n", 0, ctx_start)
        if nl == -1:
            ctx_start = 0
            break
        ctx_start = nl
    if ctx_start > 0:
        ctx_start += 1

    # Find ctx_end: go forward _CONTEXT_LINES newlines from old_end
    ctx_end = old_end
    for _ in range(_CONTEXT_LINES):
        nl = old_content.find("\n", ctx_end)
        if nl == -1:
            ctx_end = old_len
            break
        ctx_end = nl + 1
    # Include trailing newline of last context line
    if ctx_end < old_len:
        nl = old_content.find("\n", ctx_end)
        ctx_end = nl + 1 if nl != -1 else old_len

    # Absolute (1-based) line number of the window's first line. The lines
    # before the change are identical in old and new, so this offsets both.
    line_start = old_content.count("\n", 0, ctx_start) + 1

    old_lines = old_content[ctx_start:ctx_end].splitlines()
    # The new window shares ctx_start; its end shifts by the size delta.
    new_ctx_end = min(ctx_end + size_delta, len(new_content))
    new_lines = new_content[ctx_start:new_ctx_end].splitlines()

    rows: list[dict] = []
    old_no = line_start
    new_no = line_start
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(i1, i2):
                rows.append({"type": "equal", "old": old_no, "new": new_no, "text": old_lines[k]})
                old_no += 1
                new_no += 1
        elif tag == "replace":
            for k in range(i1, i2):
                rows.append({"type": "removed", "old": old_no, "new": None, "text": old_lines[k]})
                old_no += 1
            for k in range(j1, j2):
                rows.append({"type": "added", "old": None, "new": new_no, "text": new_lines[k]})
                new_no += 1
        elif tag == "delete":
            for k in range(i1, i2):
                rows.append({"type": "removed", "old": old_no, "new": None, "text": old_lines[k]})
                old_no += 1
        elif tag == "insert":
            for k in range(j1, j2):
                rows.append({"type": "added", "old": None, "new": new_no, "text": new_lines[k]})
                new_no += 1
    return rows


# ── glob ──────────────────────────────────────────────────────────────────


def glob_files(
    path: str,
    name: str,
    working_dir: str,
    pattern: str = "",
    limit: int = 100,
) -> dict:
    root = Path(path)
    if not root.exists():
        return failure(f"Error: Directory not found: {name}")
    if not root.is_dir():
        return failure(f"Error: {name} is not a directory")

    try:
        candidates = sorted(
            Path(root).glob(pattern),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except Exception as e:
        return failure(f"Error: Invalid pattern: {e}")

    # ``Path.glob`` walks the whole tree, including gitignored files; keep
    # only those ``discover_files`` (which honours .gitignore) also sees.
    base = Path(working_dir)
    visible = {p.resolve() for p in discover_files(root)}
    matches: list[str] = []
    for candidate in candidates:
        if not candidate.is_file():
            continue
        if candidate.resolve() not in visible:
            continue
        matches.append(relpath(candidate, base))
        if len(matches) >= limit:
            break

    if not matches:
        return _ok("No files found.")
    return _ok("\n".join(matches))


# ── grep ──────────────────────────────────────────────────────────────────


def _glob_matches(filepath: Path, working_dir: Path, pattern: str) -> bool:
    """Whether ``filepath`` should be kept by a ``glob`` filter.

    Accepts both basename patterns (``*.py``) and path patterns
    (``src/trilobite/tools/*.py``). A path pattern also matches as a suffix at
    any depth, so ``tools/*.py`` hits ``src/trilobite/tools/grep.py`` without
    forcing the caller to write ``**/tools/*.py``.
    """
    if fnmatch.fnmatch(filepath.name, pattern):
        return True
    rel = relpath(filepath, working_dir)
    if fnmatch.fnmatch(rel, pattern):
        return True
    if "/" in pattern and fnmatch.fnmatch(rel, "**/" + pattern):
        return True
    return False


def grep_files(
    path: str,
    name: str,
    working_dir: str,
    pattern: str = "",
    glob: str = "",
    output_mode: str = "content",
    case_insensitive: bool = False,
    context: int = 0,
    max_results: int = 100,
) -> dict:
    root = Path(path)
    if not root.exists():
        return failure(f"Error: Path not found: {name}")

    flags = re.IGNORECASE if case_insensitive else 0
    try:
        regex = re.compile(pattern, flags)
    except re.error as e:
        return failure(f"Error: Invalid regex: {e}")

    base = Path(working_dir)
    if root.is_file():
        files = [root]
    else:
        files = [f for f in discover_files(root) if f.is_file()]
        if glob:
            files = [f for f in files if _glob_matches(f, base, glob)]

    results: list[str] = []
    total_matches = 0
    for filepath in files:
        try:
            raw = filepath.read_bytes()
        except OSError:
            continue
        # Skip likely-binary files: a NUL byte in the first chunk means
        # this is not text worth grepping.
        if b"\x00" in raw[:8192]:
            continue
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        matched_lines = {i for i, line in enumerate(lines) if regex.search(line)}
        if not matched_lines:
            continue

        rel = relpath(filepath, base)
        total_matches += len(matched_lines)

        if output_mode == "files_with_matches":
            results.append(rel)
        elif output_mode == "count":
            results.append(f"{rel}:{len(matched_lines)}")
        else:
            if context > 0:
                want: set[int] = set()
                for i in matched_lines:
                    want.update(
                        range(
                            max(0, i - context),
                            min(len(lines), i + context + 1),
                        )
                    )
                for j in sorted(want):
                    marker = ":" if j in matched_lines else "-"
                    results.append(f"{rel}:{j + 1}{marker} {lines[j]}")
            else:
                for i in sorted(matched_lines):
                    results.append(f"{rel}:{i + 1}: {lines[i]}")

        if len(results) >= max_results:
            break

    if not results:
        return _ok("No matches found.")
    output = "\n".join(results[:max_results])
    if total_matches > max_results and output_mode == "content":
        output += (
            f"\n... [{total_matches} matches total, "
            f"showing first {max_results} result lines]"
        )
    return _ok(output)


#: Every operation the tools can ask for; the single source of truth for the
#: worker protocol and the in-process dispatch alike.
OPS = {
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "glob_files": glob_files,
    "grep_files": grep_files,
}


def request(op: str, args: dict) -> dict:
    """The one JSON request shape the worker script understands."""
    return {"op": op, "args": args}


def run_op(op: str, args: dict) -> dict:
    """Execute operation *op* -- the entry point both call sites share.

    An exception never escapes as a traceback: it becomes the protocol's
    failure result so the caller always gets a ``dict``.
    """
    try:
        return OPS[op](**args)
    except Exception as e:
        return failure(f"Error: {type(e).__name__}: {e}")


def main() -> None:
    """Entry point when executed as a script inside the sandbox."""
    try:
        req = json.load(sys.stdin)
        result = run_op(req["op"], req.get("args", {}))
    except Exception as e:  # never let a traceback replace the JSON contract
        result = failure(f"Error: {type(e).__name__}: {e}")
    json.dump(result, sys.stdout)


if __name__ == "__main__":
    main()
