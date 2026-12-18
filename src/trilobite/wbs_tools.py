"""The ``wbs`` virtual tool: one entry point, many sub-commands.

The tool deliberately exposes only ``{cmd, args}`` to the model; everything else
(command list, argument names, examples) is learned on demand through ``help``,
so the always-resident schema stays two keys wide and each session type only
sees the commands it may actually use:

===============  ==============  ============
command          main session    WBS session
===============  ==============  ============
help             ✓               ✓
get / list       ✓               ✓
complete         —               ✓
review           —               ✓
create / update  ✓               —
cancel           ✓               —
project.list     ✓               —
===============  ==============  ============

``complete``/``review`` return ``{"wi_closed": True}``: the Agent persists the
result and then ends the run without another upstream request.
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from src.trilobite.image_storage import ext_to_mime
from src.trilobite.wbs_store import (
    MAX_DEPTH,
    WbsError,
    WorkItemStore,
    format_wi,
    parse_wi,
)
from src.trilobite.wi_files import MAX_IMAGE_BYTES, store_image

MAIN = "main"
WBS = "wbs"

#: Argument aliases the model may use instead of the canonical name.
ALIASES = {
    "wi": "wi",
    "wi_number": "wi",
    "id": "wi",
    "wid": "wi",
    "parent": "parent",
    "parent_wi": "parent",
    "under": "parent",
    "seq": "seq",
    "sequence": "seq",
    "sequence_num": "seq",
    "sequence_number": "seq",
    "lane": "lane",
    "channel": "lane",
    "review": "review",
    "is_review_wi": "review",
    "review_wi": "review",
    "desc_find": "desc_find",
    "desc_old": "desc_find",
    "old_desc": "desc_find",
    "old_string": "desc_find",
    "find": "desc_find",
    "desc_replace": "desc_replace",
    "desc_new": "desc_replace",
    "new_desc": "desc_replace",
    "new_string": "desc_replace",
    "replace": "desc_replace",
    "replace_all": "replace_all",
    "project": "project",
    "project_id": "project",
    "depends_on": "depends_on",
    "deps": "depends_on",
    "requires": "depends_on",
    "prereq": "depends_on",
    "prereqs": "depends_on",
    "blocked_by": "depends_on",
    "anchor": "anchor",
    "before_wi": "anchor",
    "after_wi": "anchor",
    "place": "place",
    "position": "place",
    "notes": "notes",
    "note": "notes",
    "comment": "notes",
    "passed": "passed",
    "pass": "passed",
    "ok": "passed",
    "approved": "passed",
    "depth": "depth",
    "limit": "limit",
    "status": "status",
    "state": "status",
    "role": "role",
    "name": "name",
    "query": "name",
    "items": "items",
    "tasks": "items",
    "children": "items",
    "cmd": "cmd",
    "command": "cmd",
    "topic": "cmd",
    "dry_run": "dry_run",
    "dryrun": "dry_run",
    "preview": "dry_run",
    "move_to": "move_to",
    "move": "move_to",
    "new_parent": "move_to",
    "images": "append_images",
    "append_images": "append_images",
    "attach_images": "append_images",
    "remove_images": "remove_images",
    "remove_image": "remove_images",
    "detach_images": "remove_images",
}


@dataclass
class Command:
    name: str
    summary: str
    sessions: tuple[str, ...]
    positional: list[str]
    args: list[tuple[str, str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)


COMMANDS: dict[str, Command] = {
    "help": Command(
        name="help",
        summary="this list, or one command's usage",
        sessions=(MAIN, WBS),
        positional=["cmd"],
        args=[("cmd", "str", "show one command's full usage (or \"all\")")],
        examples=['{cmd:"help"}', '{cmd:"help", args:{cmd:"create"}}'],
    ),
    "get": Command(
        name="get",
        summary="show one item with its tasks",
        sessions=(MAIN, WBS),
        positional=["wi"],
        args=[
            ("wi", "int", "work item (WI00123 or 123)"),
            ("notes", "bool", "also show the notes timeline"),
            ("depth", "int", "how many levels of children to expand (default 1)"),
        ],
        notes=[
            "also prints `next free sequence` for a child task list — use it instead of guessing "
            "(top-level WIs have no sequence number at all)"
        ],
        examples=['{cmd:"get", args:{wi:423}}', '{cmd:"get", args:["WI00423"]}'],
    ),
    "list": Command(
        name="list",
        summary="search items",
        sessions=(MAIN, WBS),
        positional=["parent"],
        args=[
            ("parent", "int", "only direct tasks of this WI"),
            ("name", "str", "case-insensitive substring of the name"),
            ("status", "str", "ASN | WRK | CLS | CAN"),
            ("role", "str", "exact role"),
            ("lane", "str", "exact lane"),
            ("project", "str", "project id / prefix / name"),
            ("limit", "int", "max rows (default 100)"),
        ],
        notes=[
            "the session column is the state of the lane session working that item "
            "right now (assigned/running/stalled) — `-` means nothing is dispatching it",
        ],
        examples=['{cmd:"list", args:{name:"project"}}', '{cmd:"list"}'],
    ),
    "create": Command(
        name="create",
        summary="create / append / insert items",
        sessions=(MAIN,),
        positional=["items"],
        args=[
            ("parent", "int", "parent WI (omit → top-level tree)"),
            ("place", "str", '"end" (default) | "before" | "after" (under a parent WI)'),
            ("anchor", "int", "sibling WI used by place=before/after (under a parent WI)"),
            ("project", "str", "project id / unique prefix / name — top-level only"),
            (
                "dry_run",
                "bool",
                "preview the whole tree (every level) with its sequence numbers, nothing is written",
            ),
            (
                "items",
                "list",
                "[{name, description?, role?, seq?, lane?, review?, append_images?, children?}] — "
                'a leaf without "role" becomes a human task (role "user")',
            ),
        ],
        notes=[
            "a node with children is not executable and must not carry role/review",
            'a leaf with no role is a human task (role "user" is implied)', 
            "the scheduler is running: a created role item starts as soon as its turn comes",
            "top-level WIs have no seq: they are independent of each other and every one of "
            "them is runnable right away (seq/place/anchor only apply under a parent WI)",
            "a node's \"append_images\" lists /tmp image paths (e.g. \"/tmp/images/<file>.png\", "
            "the path from the message's <image .../> marker); the tool attaches those files to "
            "the WI description",
            'unless the user said to go ahead, gate the work with a role="user" item '
            '("confirm workitems") that comes first among its siblings — at the top level '
            "that means a root node whose FIRST CHILD is the gate, since top-level items "
            "do not wait for each other",
            "same lane + same parent ⇒ same session, run in sequence order",
            "same seq + different lane ⇒ separate sessions, run at the same time",
            "a lane belongs to exactly one role under a parent (lane is a channel inside a role)",
            "project only applies to top-level items; children inherit the parent's project",
            "a top-level WI joins the calling session's project unless project says otherwise",
        ],
        examples=[
            '{cmd:"create", args:{items:[\n'
            '   {name:"implement feature aaa", role:"builder", children:[\n'
            '       {name:"confirm workitems", description:"this will touch a/b/c", role:"user"},\n'
            '       {name:"implement the feature", role:"builder"},\n'
            '       {name:"run tests and report", role:"reviewer", review:true}]}]}}',
            '{cmd:"create", args:{parent:1000, place:"end", dry_run:true, items:[\n'
            '   {name:"review the first three phases", role:"user", review:true},\n'
            '   {name:"implement feature aaa", role:"builder"}]}}',
            '{cmd:"create", args:{parent:1000, items:[\n'
            '   {name:"implement feature aaa", role:"builder", seq:700, lane:"aaa"},\n'
            '   {name:"implement feature bbb", role:"builder", seq:700, lane:"bbb"},\n'
            '   {name:"implement feature ccc", role:"builder", seq:700, lane:"ccc"}]}}',
            '{cmd:"create", args:{items:[\n'
            '   {name:"match the mockup", role:"builder",\n'
            '    description:"fix the layout as in the screenshot",\n'
            '    append_images:["/tmp/images/abc123456789.png"]}]}}',
        ],
    ),
    "update": Command(
        name="update",
        summary="rename / re-order / move an item",
        sessions=(MAIN,),
        positional=["wi"],
        args=[
            ("wi", "int", "work item to change"),
            ("name", "str", "new name"),
            (
                "desc_find",
                "str",
                "exact text in the current description to replace (edit-tool semantics: "
                "must occur once unless replace_all; not found = description left untouched)",
            ),
            ("desc_replace", "str", "text to put in place of desc_find (empty string deletes it)"),
            ("replace_all", "bool", "replace every occurrence of desc_find (default false)"),
            ("role", "str", "new role (atomic items only)"),
            ("lane", "str", "new lane (empty string clears it back to the role)"),
            (
                "seq",
                "int",
                "new sequence number under its parent (a number a sibling already has is "
                "joined, so the two run in parallel; top-level WIs have no seq)",
            ),
            ("project", "str", "project for a top-level WI (children follow)"),
            ("review", "bool", "true = this atomic WI is closed by pass/reject, false = plain task"),
            (
                "depends_on",
                "list",
                "WI numbers this one waits for (replaces the list; empty list clears)",
            ),
            (
                "append_images",
                "list",
                "/tmp image paths (e.g. \"/tmp/images/<file>.png\") to attach to the WI "
                "description — added to the ones already attached",
            ),
            (
                "remove_images",
                "list",
                'attached images to detach, each "image N" or the stored file name; also '
                "drops the matching ![image N](/tmp/<file>) snippet from the description",
            ),
            ("move_to", "int", "re-parent this subtree under another WI"),
            ("place", "str", '"end" (default) | "before" | "after" (with move_to)'),
            ("anchor", "int", "sibling used by place=before/after"),
            ("dry_run", "bool", "preview, nothing is written"),
        ],
        notes=[
            "role/lane/move_to need an ASN item; name, description, seq, project and "
            "review can change at any status",
            "the description is never overwritten whole: pass desc_find + desc_replace "
            "(the find text is matched literally, so you need not touch the image snippets)",
            "append_images adds attachments from /tmp paths; remove_images detaches by "
            '"image N" or file name',
            "top-level WIs are not ordered: seq only applies to children of a WI",
            "depends_on is a DAG on top of the tree: a WI runs only after every listed WI is closed",
            "a dependency that would close a cycle is rejected",
        ],
        examples=[
            '{cmd:"update", args:{wi:423, name:"coding v2"}}',
            '{cmd:"update", args:{wi:423, desc_find:"TODO: tests", desc_replace:"tests added"}}',
            '{cmd:"update", args:{wi:423, append_images:["/tmp/images/abc123456789.png"]}}',
            '{cmd:"update", args:{wi:423, remove_images:["image 1"]}}',
        ],
    ),
    "cancel": Command(
        name="cancel",
        summary="cancel an item and unfinished kids",
        sessions=(MAIN,),
        positional=["wi", "notes"],
        args=[("wi", "int", "work item"), ("notes", "str", "why (optional)")],
        notes=["cancelled items keep their history; real deletion only happens in the UI"],
        examples=['{cmd:"cancel", args:{wi:423, notes:"created by mistake"}}'],
    ),
    "complete": Command(
        name="complete",
        summary="close your own atomic WI",
        sessions=(WBS,),
        positional=["wi", "notes"],
        args=[
            ("wi", "int", "your current work item"),
            ("notes", "str", "what you did / where you left it (recommended)"),
        ],
        notes=["call this exactly once when the work is done; the run ends right after"],
        examples=['{cmd:"complete", args:{wi:423, notes:"implemented and smoke-tested"}}'],
    ),
    "review": Command(
        name="review",
        summary="close a review WI (pass / reject)",
        sessions=(WBS,),
        positional=["wi", "passed", "notes"],
        args=[
            ("wi", "int", "your current review item"),
            ("passed", "bool", "true = approved, false = rejected"),
            ("notes", "str", "rejection requires actionable notes"),
        ],
        notes=["rejecting copies the segment since the previous review as the next iteration"],
        examples=['{cmd:"review", args:{wi:424, passed:false, notes:"error handling missing"}}'],
    ),
    "project.list": Command(
        name="project.list",
        summary="list projects (id / name / working dir)",
        sessions=(MAIN,),
        positional=[],
        notes=["pass any of: full id, unique id prefix, or exact project name to create"],
        examples=['{cmd:"project.list"}'],
    ),
}


@dataclass
class ToolContext:
    """Everything a sub-command needs from the calling session."""

    store: WorkItemStore
    kind: str = MAIN
    author: str = "scheduler"
    project_id: str | None = None
    lane: str | None = None
    role: str | None = None
    owner_wi: int | None = None
    current_wi: int | None = None
    on_wi_closed: Callable[[int], None] | None = None
    #: Host path of the calling session's ``/tmp`` (``sandbox.session_tmp_dir``).
    tmp_dir: Path | None = None


# ----------------------------------------------------------------------
# help
# ----------------------------------------------------------------------
def available_commands(kind: str) -> list[Command]:
    return [c for name, c in COMMANDS.items() if kind in c.sessions]


def render_overview(kind: str) -> str:
    who = "user session" if kind == MAIN else "WBS session"
    lines = [f"wbs — work-item operations ({who})"]
    for command in available_commands(kind):
        head = f"  {command.name}"
        if command.positional:
            head += " " + " ".join(f"[{p}]" for p in command.positional)
        line = f"{head:<52} {command.summary}"
        if command.args:
            line = f"{head:<22}{command.summary:<32} args: " + ", ".join(a[0] for a in command.args)
        lines.append(line.rstrip())
    lines += [
        "",
        "Item numbers: WI00123 or 123. Always find numbers with get/list — never guess.",
        'For one command\'s full arguments + example: {cmd:"help", args:{cmd:"<cmd>"}}   '
        '(or {cmd:"help all"})',
    ]
    return "\n".join(lines)


def render_command(kind: str, name: str) -> str:
    command = COMMANDS.get(name)
    if command is None:
        available = ", ".join(c.name for c in available_commands(kind))
        raise WbsError(f'Error: unknown command "{name}". Available: {available}.')
    if kind not in command.sessions:
        available = ", ".join(c.name for c in available_commands(kind))
        raise WbsError(
            f"Error: wbs.{name} is not available to a "
            f"{'user' if kind == MAIN else 'WBS'} session. This session has: {available}."
        )
    lines = [f"wbs.{name} — {command.summary}"]
    lines.append("available in: " + ("user session" if kind == MAIN else "WBS session"))
    lines.append("args:")
    if command.args:
        for arg_name, arg_type, desc in command.args:
            lines.append(f"  {arg_name:<14} {arg_type:<5} {desc}")
    else:
        lines.append("  (none)")
    if command.positional:
        lines.append("positional form:")
        lines.append(
            "  {cmd:\"%s\", args:[%s]}" % (name, ", ".join(f"<{p}>" for p in command.positional))
        )
    if command.notes:
        lines.append("notes:")
        lines.extend(f"  · {note}" for note in command.notes)
    if command.examples:
        lines.append("example:" if len(command.examples) == 1 else "examples:")
        lines.extend(f"  {example}" for example in command.examples)
    return "\n".join(lines)


def render_all(kind: str) -> str:
    return "\n\n".join(render_command(kind, c.name) for c in available_commands(kind))


# ----------------------------------------------------------------------
# argument normalisation
# ----------------------------------------------------------------------
def _as_args(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, list):
        return {"__positional__": value}
    raise WbsError('Error: "args" must be an object of named arguments or a list.')


def _normalize(command: Command, args: dict[str, Any], raw_args: Any) -> dict[str, Any]:
    positional = args.pop("__positional__", None)
    out: dict[str, Any] = {}
    for key, value in args.items():
        canonical = ALIASES.get(str(key).lower())
        if canonical is None:
            suggestion = _suggest(str(key))
            hint = f' (did you mean "{suggestion}"?)' if suggestion else ""
            raise WbsError(
                f'Error: unknown argument "{key}" for wbs.{command.name}{hint}. '
                f'Usage: wbs {{cmd:"help", args:{{cmd:"{command.name}"}}}}'
            )
        out[canonical] = value
    if positional:
        if isinstance(raw_args, list) and len(positional) == 1 and command.positional == ["items"]:
            out["items"] = raw_args
        else:
            for index, name in enumerate(command.positional):
                if index < len(positional) and positional[index] is not None:
                    out.setdefault(name, positional[index])
    return out


def _suggest(key: str) -> str | None:
    import difflib

    matches = difflib.get_close_matches(key.lower(), ALIASES.keys(), n=1, cutoff=0.6)
    return ALIASES[matches[0]] if matches else None


def _require(command: Command, args: dict[str, Any], *names: str) -> None:
    for name in names:
        if args.get(name) in (None, ""):
            hint = command.examples[0] if command.examples else ""
            raise WbsError(
                f'Error: wbs.{command.name} needs "{name}". Example: {hint}'
            )


def _flag(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "pass", "passed", "ok", "approve", "approved"):
        return True
    if text in ("0", "false", "no", "n", "reject", "rejected", "fail", "failed"):
        return False
    return default


# ----------------------------------------------------------------------
# dispatch
# ----------------------------------------------------------------------
def dispatch(ctx: ToolContext, cmd: Any, args: Any = None) -> dict[str, Any]:
    """Run one sub-command. Returns ``{"result": text}`` (+ ``wi_closed``).

    Refusals come back as ``{"result": "Error: …"}`` so the model can read and
    correct itself instead of the run dying on an exception.
    """
    try:
        return _dispatch(ctx, cmd, args)
    except WbsError as e:
        return {"result": str(e)}


def _dispatch(ctx: ToolContext, cmd: Any, args: Any = None) -> dict[str, Any]:
    store = ctx.store
    raw = cmd
    name = str(cmd or "").strip()
    help_topic: str | None = None

    # ``help <cmd>`` spellings: "help create" / "help.create" / "create help"
    lowered = name.lower()
    if lowered.startswith("help."):
        help_topic, name = lowered[5:].strip(), "help"
    elif lowered.startswith("help "):
        help_topic, name = lowered[5:].strip(), "help"
    elif lowered.endswith(" help") and lowered != "help":
        help_topic, name = lowered[: -len(" help")].strip(), "help"
    if not name or name == "?":
        name = "help"

    command = COMMANDS.get(name)
    if command is None:
        available = ", ".join(c.name for c in available_commands(ctx.kind))
        raise WbsError(f'Error: unknown command "{raw}". Available here: {available}.')
    if ctx.kind not in command.sessions:
        available = ", ".join(c.name for c in available_commands(ctx.kind))
        who = "a user session" if ctx.kind == MAIN else "a WBS session"
        raise WbsError(
            f"Error: wbs.{name} is not available to {who}. Available: {available}."
        )

    normalized = _normalize(command, _as_args(args), args)

    if name == "help":
        topic = help_topic or normalized.get("cmd") or normalized.get("name")
        if isinstance(args, list) and args and not topic:
            topic = args[0] if isinstance(args[0], str) else None
        if topic and not isinstance(topic, str):
            topic = None
        if not topic:
            return {"result": render_overview(ctx.kind)}
        topic = topic.strip().lower()
        if topic in ("all", "*"):
            return {"result": render_all(ctx.kind)}
        return {"result": render_command(ctx.kind, topic)}

    handler = _HANDLERS[name]
    return handler(ctx, command, normalized)


def _seq(row: dict) -> str:
    """The sequence column of a text listing (top-level items have none)."""
    seq = row.get("sequence_num")
    return f"{seq:>4}" if seq is not None else "   -"


def _text_list(
    rows: list[dict],
    show_parent: bool = False,
    dispatch: dict[int, str] | None = None,
) -> str:
    """One row per WI. ``dispatch`` maps a WI to the state of the lane session
    currently working on it (``running``/``assigned``/``stalled``), so the
    listing shows straight away which item is being dispatched right now."""
    if not rows:
        return ""
    dispatch = dispatch or {}
    lines = []
    for row in rows:
        lane = row.get("lane_effective") or row.get("lane") or row.get("role") or "-"
        role = row.get("role") or "-"
        badge = role if lane in (None, role) else f"{role}[{lane}]"
        state = dispatch.get(row["wi_number"], "-")
        parts = [
            f"{format_wi(row['wi_number']):<8}",
            f"{row['status']:<3}",
            f"{badge:<10}",
            _seq(row),
            f"{state:<9}",
            row["name"],
        ]
        if show_parent:
            parts.append(f"parent={format_wi(row.get('parent_wi'))}")
        if row.get("project_id"):
            parts.append("·")
        lines.append("  ".join(parts))
    return "\n".join(lines)


def _list_header(show_parent: bool) -> str:
    parts = [
        f"{'WI':<8}",
        f"{'st':<3}",
        f"{'role[lane]':<10}",
        f"{'seq':>4}",
        f"{'session':<9}",
        "name",
    ]
    if show_parent:
        parts.append("parent")
    return "  ".join(parts)


def _clip(text: str, limit: int = 1200) -> str:
    """A description is the actual task brief -- show it, but bound the output."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + " …"


def _one_line(text: Any, limit: int = 120) -> str:
    text = " ".join(str(text or "").split())
    if not text:
        return ""
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


def _cmd_get(ctx: ToolContext, command: Command, args: dict[str, Any]) -> dict[str, Any]:
    store = ctx.store
    if args.get("wi") is None and ctx.current_wi:
        args["wi"] = ctx.current_wi
    _require(command, args, "wi")
    wi = parse_wi(args["wi"])
    row = store.inspect(wi, with_notes=_flag(args.get("notes")), depth=int(args.get("depth") or 1))
    head = (
        f"{row['display']} {row['name']}  [{row['status']}]  role: {row['role'] or '-'}"
        f"  lane: {row['lane_effective'] or '-'}  atomic: {'yes' if row['is_atomic'] else 'no'}"
    )
    if row["is_atomic"] and row["parent_wi"] is not None:
        head += f"   next free sequence: {store.last_sequence(row['parent_wi']) + 100}"
    if row.get("attention"):
        head += f"   attention: {row['attention']}"
    if row.get("review_result"):
        head += f"   review: {row['review_result']}"
    if row.get("iteration"):
        head += f"   iteration: {row['iteration']}"
    lines = [head]
    project = store.project_of(wi)
    if project:
        lines.append(f"project: {project.get('name')}")
    if row.get("depends_on"):
        waiting = ", ".join(format_wi(d) for d in row["depends_on"])
        ready = all(
            (ctx.store.get(d) or {}).get("status") == "CLS" for d in row["depends_on"]
        )
        lines.append(f"depends on: {waiting}   ({'done' if ready else 'not finished yet'})")
    blocked = store.dependents_of(wi)
    if blocked:
        lines.append("blocks: " + ", ".join(format_wi(w) for w in blocked))
    if row.get("description"):
        lines.append("description:")
        lines.extend(f"  {line}" for line in _clip(row["description"]).split("\n"))
    images = store.files_of(wi)
    if images:
        lines.append("images (staged at /tmp/<filename> when dispatched):")
        for entry in images:
            label = entry["name"] or entry["filename"]
            lines.append(f"  {label}  /tmp/{entry['filename']}")
    if row["children"]:
        lines.append("children:")
        for child in row["children"]:
            lane = child.get("lane_effective") or "-"
            role = child["role"] or "-"
            badge = role if lane in (None, role, "-") else f"{role}[{lane}]"
            marker = " (review)" if child["is_review_wi"] else ""
            lines.append(
                f"  {child['sequence_num']:>4} {format_wi(child['wi_number'])} "
                f"{child['status']} {badge}{marker}  {child['name']}"
            )
            if child.get("depends_on"):
                deps = ", ".join(format_wi(d) for d in child["depends_on"])
                lines.append(f"       waits for: {deps}")
            summary = _one_line(child.get("description"))
            if summary:
                lines.append(f"       {summary}")
        groups: dict[int, list[str]] = {}
        for child in row["children"]:
            if (child.get("lane_effective") or child["role"]) != child["role"]:
                groups.setdefault(child["sequence_num"], []).append(child["lane_effective"])
        if groups:
            parallel = "; ".join(
                f"seq {seq} → {', '.join(lanes)}" for seq, lanes in sorted(groups.items())
            )
            lines.append(f"parallel: {parallel}")
    if row["lane_sessions"]:
        lines.append("sessions:")
        for session in row["lane_sessions"]:
            lines.append(
                f"  lane {session['lane']} ({session['role']})  {session['state']}"
                f"  current: {format_wi(session['current_wi'])}"
            )
    if row.get("notes"):
        lines.append("notes:")
        for note in row["notes"]:
            lines.append(f"  [{note['kind']}] {note['author']}: {note['text']}")
    return {"result": "\n".join(lines)}


def _dispatch_states(store: WorkItemStore) -> dict[int, str]:
    """WI → state of the lane session currently holding it (one query, no N+1)."""
    states: dict[int, list[str]] = {}
    for session in store.lane_sessions():
        wi = session.get("current_wi")
        if wi:
            states.setdefault(int(wi), []).append(session["state"])
    return {wi: ", ".join(names) for wi, names in states.items()}


def _cmd_list(ctx: ToolContext, command: Command, args: dict[str, Any]) -> dict[str, Any]:
    store = ctx.store
    parent: Any = args.get("parent", "any")
    if parent in ("any", None):
        parent = "any"
    elif isinstance(parent, str) and parent.strip().lower() in ("", "root", "top"):
        parent = None
    else:
        parent = parse_wi(parent)
    status = args.get("status")
    statuses = [s.strip().upper() for s in str(status).split(",")] if status else None
    rows = store.list_items(
        parent=parent,
        name=args.get("name"),
        status=statuses,
        role=args.get("role"),
        lane=args.get("lane"),
        project=args.get("project"),
        limit=int(args.get("limit") or 100),
    )
    if not rows:
        scope = f"parent={format_wi(parent)}" if parent not in ("any", None) else "any parent"
        name = args.get("name")
        extra = f', name~"{name}"' if name else ""
        return {
            "result": f"No work items match ({scope}{extra}). Try a broader query."
        }
    header = f"{len(rows)} item(s):"
    show_parent = parent == "any"
    header += "\n" + _list_header(show_parent)
    return {
        "result": header
        + "\n"
        + _text_list(rows, show_parent=show_parent, dispatch=_dispatch_states(store))
    }


def _project_default(ctx: ToolContext, args: dict[str, Any], parent: int | None) -> Any:
    """Explicit ``project`` wins; a top-level create otherwise joins the caller's.

    Children always follow their parent, so the fallback only applies to
    top-level items -- passing the caller's project to a child would just
    trip the "a child WI cannot join another project" check.
    """
    if args.get("project"):
        return args.get("project")
    return ctx.project_id if parent is None else None


# ----------------------------------------------------------------------
# images attached from the session scratch
# ----------------------------------------------------------------------
#: Where the model's ``/tmp`` starts (see ``sandbox.session_tmp_dir``).
SCRATCH_ROOT = "/tmp"


def _next_image_number(files: list[dict]) -> int:
    """Next caption number, matching what the editor would write (``image N``)."""
    highest = 0
    for entry in files:
        match = re.match(r"image\s+(\d+)$", (entry.get("name") or "").strip(), re.I)
        if match:
            highest = max(highest, int(match.group(1)))
    return max(highest, len(files)) + 1


def _read_scratch_image(ctx: ToolContext, ref: Any) -> tuple[bytes, str, str]:
    """Read one image from ``/tmp/...`` (the session's scratch).

    Only ``/tmp`` is readable here: this tool has no permission prompt of its
    own, so another path must not slip through.
    """
    if ctx.tmp_dir is None:
        raise WbsError("Error: images can only be attached from a server session.")
    text = str(ref or "").strip()
    if not text.startswith(SCRATCH_ROOT + "/"):
        raise WbsError(
            f'Error: image "{text}" must be a /tmp path, e.g. "/tmp/images/<file>.png".'
        )
    root = ctx.tmp_dir.resolve()
    path = (root / text[len(SCRATCH_ROOT):].lstrip("/")).resolve()
    if root not in path.parents or not path.is_file():
        raise WbsError(f'Error: "{text}" is not a file in /tmp.')
    data = path.read_bytes()
    if len(data) > MAX_IMAGE_BYTES:
        raise WbsError(f'Error: "{text}" is larger than {MAX_IMAGE_BYTES // (1024 * 1024)}MB.')
    mime = ext_to_mime(path.suffix)
    if not mime.startswith("image/"):
        raise WbsError(f'Error: "{text}" is not an image file.')
    return data, mime, path.name


def _attach_images(
    ctx: ToolContext, description: str, refs: Any, existing: list[dict]
) -> tuple[str, list[dict]]:
    """Copy session images into the WI image store and name them in the text.

    Same shape the editor writes: the files are appended to the WI's attachment
    list as ``image N`` and a ``![image N](/tmp/<hash>.<ext>)`` snippet is
    appended to the description, so a human reading it sees where the image
    sits and the dispatched session finds the staged file at that path.
    """
    if isinstance(refs, str):
        refs = [refs]
    if not isinstance(refs, list):
        raise WbsError(
            'Error: "append_images" must be a list of session image paths like '
            '["/tmp/images/<file>.png"].'
        )
    files = [dict(entry) for entry in existing]
    body = description or ""
    index = _next_image_number(files)
    for ref in refs:
        data, mime, original = _read_scratch_image(ctx, ref)
        try:
            filename = store_image(data, mime, original)
        except OSError as exc:
            raise WbsError(f'Error: could not store image "{ref}": {exc}')
        if any(entry["filename"] == filename for entry in files):
            continue  # the very same bytes are already attached
        name = f"image {index}"
        index += 1
        files.append({"filename": filename, "name": name})
        if f"](/tmp/{filename})" in body:
            continue  # the description already points at this file
        snippet = f"![{name}](/tmp/{filename})"
        body = f"{body.rstrip()}\n{snippet}" if body.strip() else snippet
    return body, files


def _describe_attachments(files: list[dict]) -> str:
    if not files:
        return "(none)"
    return ", ".join(f'{entry.get("name") or "?"} ({entry["filename"]})' for entry in files)


def _match_attachment(files: list[dict], ref: Any) -> dict:
    """Resolve an ``image N`` or file name reference against *files*."""
    text = str(ref or "").strip()
    if text.startswith(SCRATCH_ROOT + "/"):
        text = text[len(SCRATCH_ROOT) + 1 :]
    lowered = text.lower()
    for entry in files:
        name = (entry.get("name") or "").strip().lower()
        if lowered == entry["filename"].lower() or (name and lowered == name):
            return entry
    # A bare number is the image's number ("2" -> "image 2").
    if re.fullmatch(r"\d+", lowered):
        wanted = f"image {int(lowered)}"
        for entry in files:
            if (entry.get("name") or "").strip().lower() == wanted:
                return entry
    raise WbsError(
        f'Error: no attached image matches "{text}". Attached: '
        f"{_describe_attachments(files)}."
    )


def _strip_image_snippets(description: str, filenames: list[str]) -> str:
    """Drop the description lines embedding any of *filenames*.

    The caption is free text (the editor writes ``image N``, the user may have
    renamed it), so only the ``/tmp/<file>`` path is matched. A snippet that
    shares its line with other text only takes the snippet out.
    """
    names = "|".join(re.escape(name) for name in filenames)
    if not names:
        return description or ""
    snippet = re.compile(rf"!\[[^\]]*\]\(/tmp/(?:{names})\)")
    kept: list[str] = []
    for line in (description or "").split("\n"):
        if snippet.fullmatch(line.strip()):
            continue
        kept.append(snippet.sub("", line))
    return "\n".join(kept).rstrip()


def _replace_in_description(
    description: str, find: str, replace: str, replace_all: bool
) -> tuple[str, int]:
    """Edit-tool replacement semantics on a description; returns (text, hits)."""
    hits = description.count(find)
    if hits == 0:
        return description, 0
    if hits > 1 and not replace_all:
        raise WbsError(
            f'Error: desc_find occurs {hits} times in the description; give more '
            "surrounding text or pass replace_all:true."
        )
    if replace_all:
        return description.replace(find, replace), hits
    return description.replace(find, replace, 1), 1


def _prepare_node(ctx: ToolContext, node: dict) -> dict:
    """Turn one create-item node's ``append_images`` paths into attachments."""
    if "images" in node and "append_images" not in node:
        raise WbsError(
            'Error: "images" in a create item was renamed to "append_images" '
            '(/tmp paths to attach). Example: {name:"…", append_images:["/tmp/images/<file>.png"]}.'
        )
    refs = node.pop("append_images", None)
    if refs:
        description = node.get("description", node.get("desc")) or ""
        description, files = _attach_images(ctx, str(description), refs, [])
        node.pop("desc", None)
        node["description"] = description
        node["images"] = files
    children = node.get("children")
    if isinstance(children, list):
        node["children"] = _prepare_items(ctx, children)
    return node


def _prepare_items(ctx: ToolContext, items: Any) -> Any:
    """Walk a create payload, turning session image paths into attachments."""
    if isinstance(items, dict):
        return _prepare_node(ctx, dict(items))
    if not isinstance(items, list):
        return items  # let the store report the shape error
    return [_prepare_node(ctx, dict(node)) if isinstance(node, dict) else node for node in items]


def _cmd_create(ctx: ToolContext, command: Command, args: dict[str, Any]) -> dict[str, Any]:
    store = ctx.store
    _require(command, args, "items")
    items = args["items"]
    if isinstance(items, dict):
        items = [items]
    items = _prepare_items(ctx, items)
    parent = parse_wi(args["parent"]) if args.get("parent") not in (None, "") else None
    result = store.create_tree(
        items,
        parent=parent,
        place=str(args.get("place") or "end"),
        anchor=parse_wi(args["anchor"]) if args.get("anchor") not in (None, "") else None,
        project=_project_default(ctx, args, parent),
        dry_run=_flag(args.get("dry_run")),
        author=ctx.author,
    )
    if result.get("dry_run"):
        return {"result": _describe_plan(store, result)}
    created = result["created"]
    lines = [
        f"Created {format_wi(created[0])}…{format_wi(created[-1])} ({len(created)} items)."
    ]
    plan = _group_summary(store, created)
    if plan:
        lines.append(plan)
    attached = [
        f"{format_wi(wi)} ({len(files)} image(s))"
        for wi in created
        if (files := store.files_of(wi))
    ]
    if attached:
        lines.append("Attached images: " + ", ".join(attached))
    if result.get("renumbered"):
        lines.append("Siblings of this task list were renumbered to make room.")
    lines.append("Creating never starts a run; the scheduler picks items up when their turn comes.")
    return {"result": "\n".join(lines)}


def _seq_key(seq: int | None) -> tuple[bool, int]:
    """Sort key for a sequence number that may be missing (top level)."""
    return (seq is not None, seq or 0)


def _member_label(row: dict) -> str:
    extra = f", lane {row['lane']}" if row["lane"] else ""
    review = ", review" if row["is_review_wi"] else ""
    return f"{format_wi(row['wi_number'])} {row['name']} ({row['role'] or '-'}{extra}{review})"


def _level_lines(members: list[dict]) -> list[str]:
    """One line per sequence grade of a single task list, parallel members together."""
    groups: dict[int | None, list[dict]] = {}
    for row in members:
        groups.setdefault(row["sequence_num"], []).append(row)
    out: list[str] = []
    for seq, group in sorted(groups.items(), key=lambda item: _seq_key(item[0])):
        described = ", ".join(_member_label(m) for m in group)
        if seq is None:
            out.append(f"  {described}")
        elif len(group) > 1:
            out.append(
                f"  seq {seq} in parallel ({len(group)} sessions start together): {described}"
            )
        else:
            out.append(f"  seq {seq}: {described}")
    return out


def _group_summary(store: WorkItemStore, created: list[int]) -> str:
    """Describe what was created, one block per parent.

    Sequence numbers only order children of the same parent, so grouping by
    parent keeps the two levels apart: items that merely share a number under
    different parents are no longer printed as one parallel grade.
    """
    rows = [store.get(wi) for wi in created]
    rows = [r for r in rows if r]
    by_parent: dict[int | None, list[dict]] = {}
    for row in rows:
        by_parent.setdefault(row["parent_wi"], []).append(row)
    lines: list[str] = []
    for parent, members in by_parent.items():
        if parent is None:
            lines.append("top level (unordered: each one runs as soon as a lane is free):")
        else:
            lines.append(f"under {format_wi(parent)}:")
        lines.extend(_level_lines(members))
    return "\n".join(lines)


def _plan_node_lines(node: dict, depth: int, lines: list[str]) -> None:
    indent = "  " * depth
    seq = node["sequence_num"]
    prefix = f"{seq:>4}  " if seq is not None else "   -  "
    extra = f", lane {node['lane']}" if node["lane"] else ""
    review = ", review" if node["is_review_wi"] else ""
    waits = ""
    if node.get("depends_on"):
        waits = "  waits for " + ", ".join(format_wi(d) for d in node["depends_on"])
    lines.append(f"{indent}{prefix}{node['name']} ({node['role'] or '-'}{extra}{review}){waits}")
    for child in node["children"]:
        _plan_node_lines(child, depth + 1, lines)


def _plan_parallel_notes(planned: list[dict], where: str) -> list[str]:
    """Call out every level that holds more than one item in the same grade."""
    notes: list[str] = []

    def walk(level: list[dict], label: str) -> None:
        counts: dict[int, int] = {}
        for node in level:
            seq = node["sequence_num"]
            if seq is not None:
                counts[seq] = counts.get(seq, 0) + 1
        shared = [f"seq {seq} ×{count}" for seq, count in sorted(counts.items()) if count > 1]
        if shared:
            notes.append(
                f"{label}: {', '.join(shared)} run in parallel (separate sessions start together)"
            )
        for node in level:
            if node["children"]:
                walk(node["children"], f'"{node["name"]}"')

    walk(planned, where)
    return notes


def _describe_plan(store: WorkItemStore, result: dict) -> str:
    parent = result.get("parent_wi")
    where = f"under {format_wi(parent)}" if parent else "at the top level"
    planned = result["planned"]
    head = f"Dry run (nothing written): {where}"
    if not parent:
        head += " (unordered: each one runs as soon as a lane is free)"
    lines = [head]
    for node in planned:
        _plan_node_lines(node, 1, lines)
    lines.extend(_plan_parallel_notes(planned, where))
    if result.get("renumber"):
        lines.append(f"Would renumber {len(result['renumber'])} sibling item(s).")
    lines.append("Nothing exists yet: WI numbers appear once you create the tree.")
    return "\n".join(lines)


def _cmd_update(ctx: ToolContext, command: Command, args: dict[str, Any]) -> dict[str, Any]:
    if args.get("depends_on") is not None and set(args) <= {"wi", "depends_on"}:
        wi = parse_wi(args["wi"])
        deps = ctx.store.set_deps(wi, args["depends_on"], author=ctx.author)
        shown = ", ".join(format_wi(d) for d in deps) or "(none)"
        return {"result": f"{format_wi(wi)} now waits for: {shown}"}
    return _update_fields(ctx, command, args)


def _update_fields(ctx: ToolContext, command: Command, args: dict[str, Any]) -> dict[str, Any]:
    store = ctx.store
    if args.get("wi") is None and ctx.current_wi:
        args["wi"] = ctx.current_wi
    _require(command, args, "wi")
    wi = parse_wi(args["wi"])
    if args.get("depends_on") is not None:
        store.set_deps(wi, args["depends_on"], author=ctx.author)

    notes: list[str] = []
    current_desc: str | None = None

    def description_now() -> str:
        nonlocal current_desc
        if current_desc is None:
            current_desc = store.must_get(wi).get("description") or ""
        return current_desc

    # The description is never overwritten whole: the caller names the exact
    # text to swap (edit-tool semantics), so the image snippets already in it
    # are none of its business.
    desc: str | None = None
    desc_find = args.get("desc_find")
    desc_replace = args.get("desc_replace")
    if desc_find is not None or desc_replace is not None:
        if desc_find is None or desc_replace is None:
            raise WbsError(
                'Error: changing the description needs both "desc_find" and '
                '"desc_replace" (desc_replace may be "" to delete). Example: '
                '{cmd:"update", args:{wi:423, desc_find:"TODO: tests", '
                'desc_replace:"tests added"}}'
            )
        if not isinstance(desc_find, str) or not isinstance(desc_replace, str):
            raise WbsError('Error: "desc_find" and "desc_replace" must be strings.')
        if not desc_find:
            raise WbsError('Error: "desc_find" must not be empty.')
        body, hits = _replace_in_description(
            description_now(), desc_find, desc_replace, _flag(args.get("replace_all"))
        )
        if hits:
            desc = body
            notes.append("description updated")
        else:
            notes.append("desc_find not found, so no text was replaced")

    images: list[dict] | None = None
    if args.get("remove_images") is not None:
        refs = args["remove_images"]
        if isinstance(refs, (str, int)):
            refs = [refs]
        if not isinstance(refs, list):
            raise WbsError(
                'Error: "remove_images" must be a list of "image N" or file names, e.g. '
                '["image 1"] or ["abc123456789.png"].'
            )
        existing = store.files_of(wi)
        dropped: list[dict] = []
        for ref in refs:
            entry = _match_attachment(existing, ref)
            if all(e["filename"] != entry["filename"] for e in dropped):
                dropped.append(entry)
        if dropped:
            drop_names = [e["filename"] for e in dropped]
            images = [e for e in existing if e["filename"] not in set(drop_names)]
            body = _strip_image_snippets(
                desc if desc is not None else description_now(), drop_names
            )
            if desc is not None or body != description_now():
                desc = body
            notes.append(
                "removed " + ", ".join(e.get("name") or e["filename"] for e in dropped)
            )

    if args.get("append_images") is not None:
        refs = args["append_images"]
        if isinstance(refs, str):
            refs = [refs]
        if not isinstance(refs, list):
            raise WbsError(
                'Error: "append_images" must be a list of session image paths like '
                '["/tmp/images/<file>.png"].'
            )
        if refs:
            existing = images if images is not None else store.files_of(wi)
            body = desc if desc is not None else description_now()
            body, updated = _attach_images(ctx, body, refs, existing)
            added = len(updated) - len(existing)
            if added:
                images = updated
                desc = body
                notes.append(f"attached {added} image(s)")
            else:
                notes.append("images already attached")

    lane = args.get("lane", "keep")
    if isinstance(lane, str) and lane.strip() == "" and "lane" in args:
        lane = None
    result = store.update_item(
        wi,
        name=args.get("name"),
        description=desc,
        role=args.get("role", "keep") if "role" in args else "keep",
        lane=lane,
        seq=args.get("seq"),
        project=args.get("project", "keep") if "project" in args else "keep",
        review=_flag(args.get("review")) if "review" in args else None,
        move_to=args.get("move_to"),
        place=str(args.get("place") or "end"),
        anchor=args.get("anchor"),
        images=images,
        dry_run=_flag(args.get("dry_run")),
        author=ctx.author,
    )
    if result.get("dry_run"):
        return {"result": f"Dry run (nothing written): {format_wi(wi)} → {result['updates']}"}
    updates = dict(result["updates"])
    # Description edits (and the snippets riding along with image changes) are
    # reported in `notes` -- echoing the whole text back would drown them.
    updates.pop("description", None)
    changes = ", ".join(f"{key}={value!r}" for key, value in updates.items())
    parts = [part for part in [changes, *notes] if part]
    text = f"Updated {format_wi(wi)}: {', '.join(parts) or 'no change'}."
    if result.get("renumbered"):
        text += " Siblings renumbered."
    return {"result": text}


def _cmd_cancel(ctx: ToolContext, command: Command, args: dict[str, Any]) -> dict[str, Any]:
    store = ctx.store
    _require(command, args, "wi")
    result = store.cancel_item(
        parse_wi(args["wi"]), notes=args.get("notes"), author=ctx.author
    )
    cancelled = result["cancelled"]
    if len(cancelled) <= 1:
        return {"result": f"{format_wi(result['wi_number'])} is cancelled."}
    others = [wi for wi in cancelled if wi != result["wi_number"]]
    return {
        "result": f"{format_wi(result['wi_number'])} and {len(others)} unfinished "
        f"descendant(s) are cancelled ({', '.join(format_wi(wi) for wi in others[:6])}…)."
    }


def _check_current(ctx: ToolContext, wi: int) -> None:
    if ctx.current_wi and wi != ctx.current_wi:
        raise WbsError(
            f"Error: {format_wi(wi)} is not assigned to this session "
            f"(current: {format_wi(ctx.current_wi)})."
        )


def _cmd_complete(ctx: ToolContext, command: Command, args: dict[str, Any]) -> dict[str, Any]:
    store = ctx.store
    if args.get("wi") is None:
        args["wi"] = ctx.current_wi
    _require(command, args, "wi")
    wi = parse_wi(args["wi"])
    _check_current(ctx, wi)
    row = store.get(wi)
    if row and row["status"] in ("CLS", "CAN"):
        return {"result": f"{format_wi(wi)} is already closed as {row['status'].lower()}."}
    store.close_item(wi, notes=args.get("notes"), author=ctx.author)
    _notify_closed(ctx, wi)
    return {
        "result": f"{format_wi(wi)} closed as completed. Your run ends here; "
        "the scheduler will assign the next item on this lane.",
        "wi_closed": True,
    }


def _cmd_review(ctx: ToolContext, command: Command, args: dict[str, Any]) -> dict[str, Any]:
    store = ctx.store
    if args.get("wi") is None:
        args["wi"] = ctx.current_wi
    _require(command, args, "wi")
    wi = parse_wi(args["wi"])
    _check_current(ctx, wi)
    passed = _flag(args.get("passed"), default=None)  # type: ignore[arg-type]
    if passed is None:
        raise WbsError(
            'Error: wbs.review needs "passed" (true or false). Example: '
            '{cmd:"review", args:{wi:424, passed:false, notes:"error handling missing"}}'
        )
    result = store.review_item(
        wi, passed=bool(passed), notes=args.get("notes"), author=ctx.author
    )
    _notify_closed(ctx, wi)
    verdict = "passed" if result["review_result"] == "passed" else "rejected"
    text = f"{format_wi(wi)} review {verdict}."
    if result["iteration_copies"]:
        copies = ", ".join(format_wi(c) for c in result["iteration_copies"][:6])
        text += f" Copied the segment for iteration: {copies}."
    text += " Your run ends here."
    return {"result": text, "wi_closed": True}


def _notify_closed(ctx: ToolContext, wi: int) -> None:
    if ctx.on_wi_closed is not None:
        try:
            ctx.on_wi_closed(wi)
        except Exception:  # pragma: no cover - scheduler bookkeeping
            pass


def _cmd_project_list(ctx: ToolContext, command: Command, args: dict[str, Any]) -> dict[str, Any]:
    projects = ctx.store.projects()
    if not projects:
        return {
            "result": 'No projects yet. Create one in the sidebar, or omit "project" to '
            "build an unassigned tree."
        }
    counts: dict[str, int] = {}
    for row in ctx.store._rows():  # noqa: SLF001 - same package, small table
        if row.get("project_id"):
            counts[row["project_id"]] = counts.get(row["project_id"], 0) + 1
    import os

    lines = [f"projects ({len(projects)}):"]
    for project in projects:
        work_dir = project.get("working_dir") or "(none)"
        missing = "" if os.path.isdir(work_dir) else "   [missing dir]"
        lines.append(
            f"  {project.get('id', '')[:12]:<12}  {project.get('name', ''):<18} "
            f"{work_dir:<24} WIs: {counts.get(project.get('id'), 0)}{missing}"
        )
    lines.append("Pass any of: full id, unique id prefix, or exact project name.")
    return {"result": "\n".join(lines)}


_HANDLERS: dict[str, Callable[[ToolContext, Command, dict], dict]] = {
    "get": _cmd_get,
    "list": _cmd_list,
    "create": _cmd_create,
    "update": _cmd_update,
    "cancel": _cmd_cancel,
    "complete": _cmd_complete,
    "review": _cmd_review,
    "project.list": _cmd_project_list,
}


def dispatch_json(ctx: ToolContext, raw_arguments: str | dict | None) -> dict[str, Any]:
    """Entry point used by Agent: parse the raw JSON arguments then dispatch."""
    if isinstance(raw_arguments, str):
        try:
            payload = json.loads(raw_arguments or "{}")
        except json.JSONDecodeError:
            return {"result": 'Error: arguments must be a JSON object, e.g. {"cmd":"help"}.'}
    elif isinstance(raw_arguments, dict):
        payload = raw_arguments
    else:
        payload = {}
    if not isinstance(payload, dict):
        return {"result": 'Error: arguments must be a JSON object, e.g. {"cmd":"help"}.'}
    try:
        return dispatch(ctx, payload.get("cmd"), payload.get("args"))
    except WbsError as e:
        return {"result": str(e)}
    except Exception as e:  # pragma: no cover - defensive
        return {"result": f"Error: wbs {payload.get('cmd')!r} failed: {e}"}


__all__ = [
    "COMMANDS",
    "MAIN",
    "MAX_DEPTH",
    "ToolContext",
    "WBS",
    "available_commands",
    "dispatch",
    "dispatch_json",
    "render_all",
    "render_command",
    "render_overview",
]
