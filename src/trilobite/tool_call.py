from pathlib import Path
from typing import Annotated, Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from src.trilobite.tools.read import ReadTool
from src.trilobite.tools.edit import EditTool
from src.trilobite.tools.write import WriteTool
from src.trilobite.sandbox import FileSandbox
from src.trilobite.tools.bash import BashTool
from src.trilobite.tools.glob import GlobTool
from src.trilobite.tools.grep import GrepTool
from src.trilobite.tools.todo import TodoListTool
from src.trilobite.tools.skill import SkillTool

ALL_TOOLS = [
    ReadTool(),
    GlobTool(),
    GrepTool(),
    EditTool(),
    WriteTool(),
    BashTool(),
    TodoListTool(),
    SkillTool(),
]

_TOOL_MAP: dict[str, Any] = {t.name: t for t in ALL_TOOLS}

#: Tools whose disk access goes through the sandbox boundary.
FILE_TOOLS = frozenset({"read", "write", "edit", "glob", "grep"})

# Tools that never touch the workspace: the read-only ones plus TodoList (its
# JSON lives in the session dir) and the virtual tools that only talk to other
# agents. Every other tool -- edit/write, bash (a script it runs can rewrite
# anything), task, and any tool added later -- may change files, so its
# completion makes the frontend reload its file tree and the open file.
NON_WRITING_TOOLS = frozenset({
    "read", "glob", "grep", "TodoList", "skill", "sleep_until", "wbs",
})

# Virtual tool: spawn one or more subagents to run in parallel. Only exposed by
# the primary agent's permission (see permission.py). Its execution
# -- creating child Agents, gathering their runs -- is handled in Agent, not
# here; this is just the definition the LLM sees.
TASK_TOOL_DEF: dict = {
    "type": "function",
    "function": {
        "name": "task",
        "description": (
            "Spawn subagents to run tasks in parallel, each with isolated "
            "context. A subagent shields your context - its intermediate work "
            "stays out of your history, so only its final summary costs you "
            "tokens. Use this as the preferred way to explore the codebase or "
            "gather context for any question that is not a needle query for one "
            "specific file/class, and to run independent sub-tasks concurrently "
            "in a single call. Give each a fully self-contained prompt (goal, "
            "relevant file paths, what to return). Skip the subagent for needle "
            "queries: a known file path -> read; one specific definition -> "
            "grep; code within 2-3 known files -> read. The subagents' output "
            "is not shown to the user -- you must relay/summarize their results "
            "yourself. Each subagent has its own scratch /tmp: it is not "
            "shared with you or between subagents, so never pass files via "
            "/tmp -- have the subagent return paths in the working directory "
            "or inline content instead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "description": "One or more subtasks to run in parallel.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "description": {
                                "type": "string",
                                "description": "A 3-5 word label for the subtask, used as the subagent session title.",
                            },
                            "subagent_type": {
                                "type": "string",
                                "enum": ["explore", "general"],
                                "description": "explore = read-only (read/bash); general = can edit code (read/edit/write/bash).",
                            },
                            "prompt": {
                                "type": "string",
                                "description": "Fully self-contained task instruction: the goal, relevant paths, and exactly what to return.",
                            },
                        },
                        "required": ["description", "subagent_type", "prompt"],
                    },
                }
            },
            "required": ["tasks"],
        },
    },
}


# Strict runtime schema for the task tool's arguments, mirroring
# TASK_TOOL_DEF. Validated with pydantic so every violation (missing/empty
# fields, wrong enum, unknown keys, non-array/empty 'tasks') produces a
# precise error message to echo back to the model.
class TaskSpec(BaseModel):
    """One entry of the task tool's 'tasks' array."""

    model_config = ConfigDict(extra="forbid")  # unknown keys are errors

    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    subagent_type: Literal["explore", "general"]
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def format_validation_error(exc: ValidationError) -> str:
    """Render a pydantic ValidationError as model-readable text."""
    parts: list[str] = []
    for err in exc.errors(include_url=False):
        path = ""
        for i, part in enumerate(err["loc"]):
            if isinstance(part, int):
                path += f"[{part}]"
            elif i == 0:
                path = str(part)
            else:
                path += f".{part}"
        msg = err["msg"]
        if err["type"] == "extra_forbidden":
            msg += " (expected fields: description, subagent_type, prompt)"
        parts.append(f"{path}: {msg}")
    return "; ".join(parts)


def validate_task_specs(specs: Any) -> tuple[list[TaskSpec], list[str]]:
    """Validate the task tool's 'tasks' array entry by entry.

    Returns (valid specs, error messages). Invalid entries produce a precise
    error message for the model while valid entries still run.
    """
    if not isinstance(specs, list) or not specs:
        return [], ["'tasks' must be a non-empty array of task objects"]
    valid: list[TaskSpec] = []
    errors: list[str] = []
    for i, spec in enumerate(specs):
        if not isinstance(spec, dict):
            errors.append(
                f"tasks[{i}] must be an object with string fields "
                "'description', 'subagent_type', 'prompt'"
            )
            continue
        try:
            valid.append(TaskSpec(**spec))
        except ValidationError as e:
            errors.append(f"tasks[{i}]: " + format_validation_error(e))
    return valid, errors


# Virtual tool: suspend this session until a target time. Exposed by the
# primary agent's permission; its execution -- registering the suspension
# with the TimerService -- is handled in Agent, not here. Waking re-enters
# this same conversation with a synthetic wake-up message.
SLEEP_UNTIL_DEF: dict = {
    "type": "function",
    "function": {
        "name": "sleep_until",
        "description": (
            "Suspend this session until a target time, then resume this "
            "conversation automatically. No tokens are spent while suspended. "
            "The result of this call is delivered when the session wakes -- "
            "on schedule, early (a user message or an explicit wake-up), or "
            "late (downtime) -- together with the other tool results of the "
            "same turn. sleep_until always executes after the other calls in "
            "its turn; the suspension starts once they finish. A user message "
            "sent during the suspension interrupts it: the result (marked as "
            "interrupted) arrives right before the user's message, and you "
            "respond at once -- then decide whether to sleep again. Use it "
            "when future work depends on time passing: waiting for a "
            "build/CI to finish, resuming a task later or tomorrow, reminding "
            "the user at a specific moment, or polling on an interval (wake, "
            "check, sleep again)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "until": {
                    "type": "string",
                    "description": (
                        "Target time, local timezone. Either a relative "
                        "duration '+30m' / '+2h' / '+4h50m' / '+1d2h30m' / "
                        "'+90s' (one or more segments, largest unit first, "
                        "each unit at most once) -- "
                        "preferred, since you may not know the current "
                        "time -- or an absolute local time "
                        "'YYYY-MM-DD HH:MM'. Must be 5s to 365d from now; "
                        "parse errors include the current local time."
                    ),
                },
            },
            "required": ["until"],
        },
    },
}


# Virtual tool: the single entry point for work-item (WBS) operations. Like
# ``task``/``sleep_until`` it only exists in the tool list the LLM sees; the
# execution lives in Agent -> wbs_tools.dispatch(). The top-level schema stays
# deliberately tiny (two keys): the sub-commands and their arguments are
# learned on demand via ``{"cmd": "help"}``, so this definition never grows.
WBS_TOOL_DEF: dict = {
    "type": "function",
    "function": {
        "name": "wbs",
        "description": (
            "Work-item (WBS) operations: inspect and search items, create or "
            "modify them, close your own task, apply YAML templates. Available "
            "commands differ per session type -- call {\"cmd\":\"help\"} first, "
            "and {\"cmd\":\"help\",\"args\":{\"cmd\":\"<command>\"}} for one "
            "command's arguments and an example."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "cmd": {
                    "type": "string",
                    "description": (
                        'command name, e.g. "get", "create", "complete"; '
                        'use "help" when unsure'
                    ),
                },
                "args": {
                    "type": ["object", "array"],
                    "description": (
                        "free-form arguments for the command: an object of "
                        "named args, or a positional list"
                    ),
                },
            },
            "required": ["cmd"],
        },
    },
}


def execute_tool(
    tool_name: str,
    arguments: dict[str, Any],
    working_dir: Path,
    session_dir: Path,
    additional_dirs: list[Path] | None = None,
    config: dict | None = None,
    use_bwrap: bool = True,
    on_proc: Callable[[Any], None] | None = None,
    on_output: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Execute a tool and return a result dict.

    Returns dict with at least "result" (str). May include "diff" (a list of
    {type, old, new, text} rows with real line numbers) for edit operations.

    ``on_proc`` is forwarded to tools that spawn a subprocess (bash) so the
    caller (Agent) can kill the process on interrupt; other tools ignore it.
    ``on_output`` is forwarded to bash so each stdout/stderr line can be
    streamed to the frontend in real time; other tools ignore it.
    ``config`` is forwarded to read so it can honor ``low_quality_images``
    when storing images it reads from disk; other tools ignore it.

    ``use_bwrap`` is the session's sandbox switch: bash runs under bubblewrap
    and the file tools do their disk access in a sandboxed worker process.
    """
    tool = _TOOL_MAP.get(tool_name)
    if tool is None:
        return {"result": f"Unknown tool: {tool_name}"}
    kwargs: dict[str, Any] = {}
    if tool_name == "bash":
        kwargs["use_bwrap"] = use_bwrap
    # read forwards config so it can honor ``low_quality_images`` when
    # storing images it reads from disk.
    if tool_name == "read":
        kwargs["config"] = config
    # Both sandboxed tools bind the session scratch onto /tmp, so "/tmp/..."
    # names the session's own area there and the host's /tmp without the
    # sandbox; nothing rewrites the path on the way in.
    if tool_name in FILE_TOOLS:
        kwargs["file_sandbox"] = FileSandbox(
            enabled=use_bwrap,
            writable_dirs=[working_dir] + list(additional_dirs or []),
            tmp_bind=session_dir / "tmp",
        )
    result = tool.execute(
        working_dir=working_dir,
        session_dir=session_dir,
        additional_dirs=additional_dirs or [],
        on_proc=on_proc,
        on_output=on_output,
        **kwargs,
        **arguments,
    )
    if isinstance(result, dict):
        return result
    return {"result": result}
