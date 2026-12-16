"""Domain layer for the WBS work-item tree.

Everything that mutates the tree goes through this module: the ``wbs`` tool, the
REST API and the scheduler all call the same methods, so "what a WI is allowed
to become" is defined exactly once.

Vocabulary (see ``doc/plan_wbs.md``):

* an **atomic** WI has no children, carries ``role`` (and optionally ``lane``)
  and can be executed; a WI with children is a grouping node whose status is
  derived from its children.
* ``lane`` is the parallelism channel inside a role: one lane = one session =
  one run at a time. Same ``sequence_num`` + different ``lane`` runs in
  parallel, same lane runs in sequence order.
* only the children of a WI are ordered: they carry a ``sequence_num`` spaced by
  100, so a new item usually slots in without touching its siblings; when there
  is no room the whole task list is renumbered (groups keep sharing a number, so
  parallelism survives). **Top-level WIs have none** -- they are independent of
  each other and every one of them is runnable right away.
"""

import logging
import re
import time
from typing import Any, Callable, Iterable

from src.trilobite.wbs_db import WbsDatabase
from src.trilobite.wi_files import file_path as wi_file_path

_log = logging.getLogger(__name__)

SEQ_STEP = 100
MAX_DEPTH = 6
MAX_NODES = 200
NAME_MAX = 200
DESC_MAX = 2000
LANE_MAX = 32
EVENTS_KEEP = 5000
MAX_NUDGES = 2
FILTER_TYPES = ("name", "status", "role", "project", "activity")
FILTER_VALUE_MAX = 200
MAX_FILTER_GROUP = 50
MAX_FILTER_PRESETS = 30
SEARCH_LIMIT = 10
SEARCH_LIMIT_MAX = 50

STATUS_ASN = "ASN"
STATUS_WRK = "WRK"
STATUS_CLS = "CLS"
STATUS_CAN = "CAN"
TERMINAL = (STATUS_CLS, STATUS_CAN)

USER_ROLE = "user"
# One hierarchy separator for every WI title: the session name, the banner
# above a running session, the todo panel -- `上级标题 . 本级标题`.
TITLE_SEP = " . "
SESSION_STATES = ("idle", "assigned", "running", "stalled", "stopped")

_ITER_SUFFIX = re.compile(r"-iter\s+\d+$")


class WbsError(Exception):
    """A user-facing refusal; the message is shown to the model/user as-is."""


def format_wi(wi: int | None) -> str:
    return f"WI{int(wi):05d}" if wi else "—"


def parse_wi(value: Any) -> int:
    """Accept ``423``, ``"423"``, ``"WI00423"`` and ``"wi423"``."""
    if isinstance(value, bool):
        raise WbsError('Error: "wi" must be a work-item number, e.g. 423 or "WI00423".')
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip().upper()
        if text.startswith("WI"):
            text = text[2:]
        text = text.lstrip("0") or "0"
        if text.isdigit():
            return int(text)
    raise WbsError(f'Error: {value!r} is not a work-item number. Use 423 or "WI00423".')


def now() -> float:
    return time.time()


def _lane_of(row: dict) -> str | None:
    return row.get("lane") or row.get("role")


def _clean_lane(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) > LANE_MAX or any(ch.isspace() for ch in text):
        raise WbsError(
            f'Error: lane "{text}" is invalid: use up to {LANE_MAX} characters, no whitespace.'
        )
    return text


def _clean_text(value: Any, field: str, limit: int) -> str:
    text = "" if value is None else str(value)
    if len(text) > limit:
        raise WbsError(f"Error: {field} is {len(text)} characters, limit is {limit}.")
    return text


def _as_bool(value: Any) -> bool:
    """Accept the shapes a flag arrives in: JSON true/false or "yes"/"no"."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _like_escape(text: str) -> str:
    """Escape ``%``/``_``/``\\`` so user text matches literally in LIKE."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_WI_QUERY = re.compile(r"^(?:wi)?0*(\d+)$")


def _wi_query_number(text: str) -> int | None:
    """The WI number a picker query names (``111``/``WI00111``), if any."""
    match = _WI_QUERY.match(text.strip().lower())
    return int(match.group(1)) if match else None


def _chunks(values: list[int], size: int = 500) -> Iterable[list[int]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _placeholders(values: list[Any]) -> str:
    return ",".join("?" * len(values))


class WorkItemStore:
    """All reads/writes of the work-item tree."""

    def __init__(
        self,
        db: WbsDatabase,
        list_projects: Callable[[], list[dict]] | None = None,
    ):
        self.db = db
        self._list_projects = list_projects or (lambda: [])

    # ------------------------------------------------------------------
    # meta / version
    # ------------------------------------------------------------------
    def _meta(self, key: str) -> str | None:
        row = self.db.conn.execute("SELECT value FROM wbs_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self.db.conn.execute(
            "INSERT INTO wbs_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def version(self) -> int:
        try:
            return int(self._meta("version_counter") or 0)
        except ValueError:
            return 0

    def _bump(self) -> None:
        self._set_meta("version_counter", str(self.version() + 1))

    def bump_version(self) -> None:
        with self.db.transaction():
            self._bump()

    def scheduler_enabled(self) -> bool:
        # Enabled unless someone explicitly paused it.
        return (self._meta("scheduler_enabled") or "1") == "1"

    def set_scheduler_enabled(self, enabled: bool) -> None:
        with self.db.transaction():
            self._set_meta("scheduler_enabled", "1" if enabled else "0")
            self._bump()
            self.add_event(None, None, "meta", {"scheduler_enabled": enabled})

    # ------------------------------------------------------------------
    # list filters: the active filter group plus saved presets. They live in
    # the db (not in browser storage) so every tab and every restart sees the
    # same groups.
    # ------------------------------------------------------------------
    def _clean_filter_group(self, raw: Any) -> list[dict]:
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise WbsError("Error: a filter group must be a list of conditions.")
        if len(raw) > MAX_FILTER_GROUP:
            raise WbsError(f"Error: a filter group holds at most {MAX_FILTER_GROUP} conditions.")
        group: list[dict] = []
        for cond in raw:
            if not isinstance(cond, dict):
                raise WbsError("Error: each filter condition needs type, value and negate.")
            kind = str(cond.get("type") or "").strip()
            if kind not in FILTER_TYPES:
                raise WbsError(
                    f'Error: unknown filter type "{kind}"; use one of {", ".join(FILTER_TYPES)}.'
                )
            value = str(cond.get("value") or "").strip()
            if not value:
                raise WbsError("Error: a filter condition needs a non-empty value.")
            if len(value) > FILTER_VALUE_MAX:
                raise WbsError(
                    f"Error: filter value is {len(value)} characters, limit is {FILTER_VALUE_MAX}."
                )
            group.append({"type": kind, "value": value, "negate": _as_bool(cond.get("negate"))})
        return group

    def wbs_filters(self) -> dict:
        import json

        empty: dict = {"active": [], "presets": []}
        raw = self._meta("ui_filters")
        if not raw:
            return empty
        try:
            data = json.loads(raw)
        except ValueError:
            return empty
        if not isinstance(data, dict):
            return empty
        try:
            active = self._clean_filter_group(data.get("active"))
            presets = [self._clean_filter_group(group) for group in (data.get("presets") or [])]
        except (WbsError, TypeError):
            return empty
        return {"active": active, "presets": presets}

    def set_wbs_filters(self, active: Any, presets: Any) -> dict:
        import json

        group = self._clean_filter_group(active)
        if presets is None:
            presets = []
        if not isinstance(presets, list):
            raise WbsError("Error: presets must be a list of filter groups.")
        if len(presets) > MAX_FILTER_PRESETS:
            raise WbsError(f"Error: keep at most {MAX_FILTER_PRESETS} presets.")
        saved = [self._clean_filter_group(p) for p in presets]
        payload = {"active": group, "presets": saved}
        with self.db.transaction():
            self._set_meta("ui_filters", json.dumps(payload, ensure_ascii=False))
        return payload

    # ------------------------------------------------------------------
    # events / notes
    # ------------------------------------------------------------------
    def add_event(
        self, wi: int | None, session_id: str | None, kind: str, payload: dict | None = None
    ) -> None:
        import json

        self.db.conn.execute(
            "INSERT INTO wbs_events(wi_number, session_id, type, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (wi, session_id, kind, json.dumps(payload, ensure_ascii=False) if payload else None, now()),
        )

    def prune_events(self) -> None:
        self.db.conn.execute(
            "DELETE FROM wbs_events WHERE id <= "
            "(SELECT MAX(id) - ? FROM wbs_events)",
            (EVENTS_KEEP,),
        )

    def recent_events(self, limit: int = 200, wi: int | None = None) -> list[dict]:
        if wi is None:
            rows = self.db.conn.execute(
                "SELECT * FROM wbs_events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = self.db.conn.execute(
                "SELECT * FROM wbs_events WHERE wi_number = ? ORDER BY id DESC LIMIT ?",
                (wi, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_note(self, wi: int, author: str, kind: str, text: str) -> None:
        ts = now()
        self.db.conn.execute(
            "INSERT INTO wi_notes(wi_number, author, kind, text, created_at) VALUES (?,?,?,?,?)",
            (wi, author, kind, text, ts),
        )
        # A note is activity on the item: `updated_at` is the WI's last activity
        # time (shown as "Updated" and used by the last-activity filter).
        self.db.conn.execute("UPDATE work_items SET updated_at = ? WHERE wi_number = ?", (ts, wi))

    def notes_of(self, wi: int) -> list[dict]:
        rows = self.db.conn.execute(
            "SELECT * FROM wi_notes WHERE wi_number = ? ORDER BY id", (wi,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # basic reads
    # ------------------------------------------------------------------
    def _rows(self) -> list[dict]:
        rows = [dict(r) for r in self.db.conn.execute("SELECT * FROM work_items").fetchall()]
        return self._with_deps(rows)

    def _with_deps(self, rows: list[dict]) -> list[dict]:
        """Attach ``depends_on`` to every row in one query instead of one per row."""
        if not rows:
            return rows
        deps: dict[int, list[int]] = {}
        ids = [int(row["wi_number"]) for row in rows]
        for chunk in _chunks(ids):
            for row in self.db.conn.execute(
                f"SELECT wi_number, requires_wi FROM wi_deps "
                f"WHERE wi_number IN ({_placeholders(chunk)}) ORDER BY requires_wi",
                chunk,
            ).fetchall():
                deps.setdefault(int(row["wi_number"]), []).append(int(row["requires_wi"]))
        for row in rows:
            row["depends_on"] = deps.get(int(row["wi_number"]), [])
        return rows

    def _decorate(self, rows: list[dict]) -> list[dict]:
        """Add the derived fields the frontend reads, without a query per row."""
        if not rows:
            return rows
        self._with_deps(rows)
        ids = [int(row["wi_number"]) for row in rows]
        parents: set[int] = set()
        for chunk in _chunks(ids):
            for row in self.db.conn.execute(
                f"SELECT DISTINCT parent_wi FROM work_items "
                f"WHERE parent_wi IN ({_placeholders(chunk)})",
                chunk,
            ).fetchall():
                parents.add(int(row["parent_wi"]))
        for row in rows:
            row["display"] = format_wi(row["wi_number"])
            row["is_atomic"] = int(row["wi_number"]) not in parents
            row["lane_effective"] = _lane_of(row)
        return rows

    def deps_of(self, wi: int) -> list[int]:
        """WIs this one waits for (``depends_on``)."""
        rows = self.db.conn.execute(
            "SELECT requires_wi FROM wi_deps WHERE wi_number = ? ORDER BY requires_wi", (wi,)
        ).fetchall()
        return [int(r["requires_wi"]) for r in rows]

    def files_of(self, wi: int) -> list[dict]:
        """Images attached to a WI description, in insertion order."""
        rows = self.db.conn.execute(
            "SELECT filename, name FROM wi_files WHERE wi_number = ? ORDER BY position, filename",
            (wi,),
        ).fetchall()
        return [{"filename": row["filename"], "name": row["name"]} for row in rows]

    def _clean_files(self, images: Any) -> list[dict]:
        """Normalise an ``images`` payload: ``[{filename, name}]`` (bare names allowed)."""
        if not isinstance(images, list):
            raise WbsError('Error: "images" must be a list of {filename, name} entries.')
        cleaned: list[dict] = []
        for raw in images:
            if isinstance(raw, str):
                filename, name = raw, ""
            elif isinstance(raw, dict):
                filename = str(raw.get("filename") or "").strip()
                name = str(raw.get("name") or "").strip()[:NAME_MAX]
            else:
                raise WbsError('Error: "images" must be a list of {filename, name} entries.')
            if wi_file_path(filename) is None:
                raise WbsError(f"Error: {filename!r} is not a stored image file name.")
            if any(entry["filename"] == filename for entry in cleaned):
                continue
            cleaned.append({"filename": filename, "name": name})
        return cleaned

    def _write_files(self, wi: int, files: list[dict]) -> None:
        """Replace the image rows of *wi* (caller holds the transaction)."""
        self.db.conn.execute("DELETE FROM wi_files WHERE wi_number = ?", (wi,))
        for position, entry in enumerate(files):
            self.db.conn.execute(
                "INSERT INTO wi_files(wi_number, filename, name, position) VALUES (?,?,?,?)",
                (wi, entry["filename"], entry["name"], position),
            )

    def get(self, wi: int) -> dict | None:
        row = self.db.conn.execute(
            "SELECT * FROM work_items WHERE wi_number = ?", (wi,)
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["depends_on"] = self.deps_of(int(data["wi_number"]))
        return data

    def must_get(self, wi: int) -> dict:
        row = self.get(wi)
        if row is None:
            raise WbsError(f"Error: {format_wi(wi)} not found.")
        return row

    def children_of(self, wi: int | None) -> list[dict]:
        if wi is None:
            rows = self.db.conn.execute(
                "SELECT * FROM work_items WHERE parent_wi IS NULL "
                "ORDER BY sequence_num, wi_number"
            ).fetchall()
        else:
            rows = self.db.conn.execute(
                "SELECT * FROM work_items WHERE parent_wi = ? "
                "ORDER BY sequence_num, wi_number",
                (wi,),
            ).fetchall()
        return self._with_deps([dict(r) for r in rows])

    def subtree(self, wi: int, depth: int = MAX_DEPTH) -> dict:
        row = self.must_get(wi)
        row["display"] = format_wi(wi)
        if depth > 0:
            row["children"] = [self.subtree(c["wi_number"], depth - 1) for c in self.children_of(wi)]
        else:
            row["children"] = []
        return row

    def lineage(self, wi: int) -> list[dict]:
        out = []
        row = self.get(wi)
        while row is not None and row.get("parent_wi"):
            parent = self.get(row["parent_wi"])
            if parent is None:
                break
            out.append(parent)
            row = parent
        return out

    def title_path(self, wi: int) -> str:
        """Ancestor names joined with `TITLE_SEP` ending in the item's own name.

        A root WI yields just its own name, so a single-item tree reads the
        same either way.
        """
        names: list[str] = []
        row = self.get(wi)
        while row is not None:
            names.append(row["name"])
            parent_wi = row.get("parent_wi")
            row = self.get(parent_wi) if parent_wi else None
        return TITLE_SEP.join(reversed(names))

    def is_atomic(self, wi: int) -> bool:
        return not self.children_of(wi)

    # ------------------------------------------------------------------
    # listing / searching
    # ------------------------------------------------------------------
    def list_items(
        self,
        parent: int | None | str = "any",
        name: str | None = None,
        status: Iterable[str] | None = None,
        role: str | None = None,
        lane: str | None = None,
        project: str | None = None,
        atomic_only: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        """One page of items: every filter and the page window run in SQL, so
        the cost does not grow with the size of the tree."""
        where: list[str] = []
        params: list[Any] = []
        if parent != "any":
            if parent is None:
                where.append("w.parent_wi IS NULL")
            else:
                where.append("w.parent_wi = ?")
                params.append(int(parent))
        if name:
            where.append("w.name LIKE ? ESCAPE '\\'")
            params.append(f"%{_like_escape(name)}%")
        if status:
            statuses = sorted({str(s) for s in status})
            where.append(f"w.status IN ({_placeholders(statuses)})")
            params.extend(statuses)
        if role:
            where.append("COALESCE(w.role, '') = ?")
            params.append(role)
        if lane:
            where.append("COALESCE(NULLIF(w.lane, ''), w.role) = ?")
            params.append(lane)
        if project:
            where.append("w.project_id = ?")
            params.append(self.resolve_project(project)["id"])
        if atomic_only:
            where.append("NOT EXISTS (SELECT 1 FROM work_items c WHERE c.parent_wi = w.wi_number)")
        sql = "SELECT w.* FROM work_items w"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY w.wi_number DESC LIMIT ? OFFSET ?"
        params.extend([max(0, int(limit)), max(0, int(offset))])
        rows = [dict(r) for r in self.db.conn.execute(sql, params).fetchall()]
        return self._decorate(rows)

    def search_items(
        self,
        query: Any,
        limit: int = SEARCH_LIMIT,
        exclude_subtree: int | None = None,
    ) -> list[dict]:
        """Free-text WI lookup for pickers: a WI number or a name substring,
        matched in SQL and capped at ``limit`` rows. ``exclude_subtree`` drops
        one WI together with its descendants (a move cannot land under itself)."""
        text = "" if query is None else str(query).strip()
        if not text:
            return []
        number = _wi_query_number(text)
        params: list[Any] = []
        prefix = ""
        where: list[str] = []
        if exclude_subtree is not None:
            prefix = (
                "WITH RECURSIVE blocked(wi_number) AS ("
                " SELECT wi_number FROM work_items WHERE wi_number = ?"
                " UNION ALL"
                " SELECT c.wi_number FROM work_items c JOIN blocked b ON c.parent_wi = b.wi_number"
                ") "
            )
            params.append(int(exclude_subtree))
        pattern = f"%{_like_escape(text)}%"
        if number is not None:
            where.append("(w.wi_number = ? OR w.name LIKE ? ESCAPE '\\')")
            params.extend([number, pattern])
        else:
            where.append("w.name LIKE ? ESCAPE '\\'")
            params.append(pattern)
        if exclude_subtree is not None:
            where.append("w.wi_number NOT IN (SELECT wi_number FROM blocked)")

        sql = f"{prefix}SELECT w.* FROM work_items w WHERE " + " AND ".join(where)
        if number is not None:
            sql += " ORDER BY (w.wi_number = ?) DESC, w.wi_number DESC"
            params.append(number)
        else:
            sql += " ORDER BY w.wi_number DESC"
        sql += " LIMIT ?"
        params.append(max(1, min(int(limit), SEARCH_LIMIT_MAX)))
        rows = [dict(r) for r in self.db.conn.execute(sql, params).fetchall()]
        return self._decorate(rows)

    def inspect(self, wi: int, with_notes: bool = False, depth: int = 1) -> dict:
        row = self.must_get(wi)
        row["display"] = format_wi(wi)
        children = self.children_of(wi)
        row["is_atomic"] = not children
        row["lane_effective"] = _lane_of(row)
        row["children"] = []
        for child in children:
            child["display"] = format_wi(child["wi_number"])
            child["lane_effective"] = _lane_of(child)
            child["is_atomic"] = not self.children_of(child["wi_number"])
            if depth > 1:
                child["children"] = self.inspect(child["wi_number"], False, depth - 1)["children"]
            row["children"].append(child)
        row["lane_sessions"] = self.lane_sessions_of(wi)
        if with_notes:
            row["notes"] = self.notes_of(wi)
        return row

    def last_sequence(self, parent: int | None) -> int:
        """Highest sequence number under ``parent`` (0 for an unordered level)."""
        children = self.children_of(parent)
        return max((c["sequence_num"] or 0 for c in children), default=0)

    # ------------------------------------------------------------------
    # projects
    # ------------------------------------------------------------------
    def projects(self) -> list[dict]:
        return list(self._list_projects())

    def resolve_project(self, ref: Any) -> dict:
        """Resolve a project by id, unique id prefix or exact name."""
        if isinstance(ref, dict):
            return ref
        text = str(ref).strip()
        if not text:
            raise WbsError('Error: project must be an id, an id prefix or a name.')
        projects = self.projects()
        lowered = text.lower()
        exact = [p for p in projects if (p.get("id") or "") == text]
        if exact:
            return exact[0]
        by_name = [p for p in projects if (p.get("name") or "").lower() == lowered]
        if len(by_name) == 1:
            return by_name[0]
        if len(by_name) > 1:
            names = ", ".join(p.get("name", "") for p in by_name)
            raise WbsError(f'Error: project name "{text}" is ambiguous: {names}. Use the id.')
        by_prefix = [p for p in projects if (p.get("id") or "").startswith(text) and len(text) >= 4]
        if len(by_prefix) == 1:
            return by_prefix[0]
        if len(by_prefix) > 1:
            names = ", ".join(p.get("name", "") for p in by_prefix)
            raise WbsError(
                f'Error: project "{text}" matches {len(by_prefix)} projects: {names}. '
                "Use a longer prefix or the full name."
            )
        available = ", ".join(sorted(p.get("name", "") for p in projects)) or "(none)"
        raise WbsError(f'Error: project "{text}" not found. Available: {available}.')

    def project_name(self, project_id: str | None) -> str | None:
        if not project_id:
            return None
        for project in self.projects():
            if project.get("id") == project_id:
                return project.get("name")
        return None

    def project_of(self, wi: int | None) -> dict | None:
        """Project of a WI, resolved through its ancestors (subtree-consistent)."""
        row = self.get(wi) if wi else None
        while row is not None:
            pid = row.get("project_id")
            if pid:
                for project in self.projects():
                    if project.get("id") == pid:
                        return project
                return {"id": pid, "name": pid, "working_dir": None}
            row = self.get(row["parent_wi"]) if row.get("parent_wi") else None
        return None

    def root_of(self, wi: int | None) -> dict | None:
        row = self.get(wi) if wi else None
        while row is not None and row.get("parent_wi"):
            row = self.get(row["parent_wi"])
        return row

    def working_dir_of(self, wi: int | None) -> str | None:
        """Project working dir, else the root WI's recorded work_dir."""
        project = self.project_of(wi)
        if project and project.get("working_dir"):
            return project["working_dir"]
        root = self.root_of(wi)
        if root and root.get("work_dir"):
            return root["work_dir"]
        return None

    # ------------------------------------------------------------------
    # lane sessions
    # ------------------------------------------------------------------
    def lane_sessions_of(self, owner: int) -> list[dict]:
        owner = owner or 0
        rows = self.db.conn.execute(
            "SELECT * FROM wi_lane_sessions WHERE owner_wi = ? ORDER BY lane", (owner,)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_lane_session(self, owner: int, lane: str) -> dict | None:
        owner = owner or 0
        row = self.db.conn.execute(
            "SELECT * FROM wi_lane_sessions WHERE owner_wi = ? AND lane = ?", (owner, lane)
        ).fetchone()
        return dict(row) if row else None

    def lane_session_by_session(self, session_id: str) -> dict | None:
        row = self.db.conn.execute(
            "SELECT * FROM wi_lane_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return dict(row) if row else None

    def session_of(self, wi: int) -> str | None:
        """The session that ran a WI (from its dispatch audit log)."""
        row = self.db.conn.execute(
            "SELECT session_id FROM wbs_events WHERE wi_number = ? AND session_id IS NOT NULL"
            " ORDER BY id DESC LIMIT 1",
            (wi,),
        ).fetchone()
        return row["session_id"] if row else None

    def wi_of_session(self, session_id: str) -> int | None:
        """The WI a lane session works on now, else the last one it handled."""
        lane = self.lane_session_by_session(session_id)
        if lane and lane.get("current_wi"):
            return lane["current_wi"]
        row = self.db.conn.execute(
            "SELECT wi_number FROM wbs_events WHERE session_id = ? AND wi_number IS NOT NULL"
            " ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if row is None or self.get(row["wi_number"]) is None:
            return None
        return row["wi_number"]

    def lane_sessions(self, states: Iterable[str] | None = None) -> list[dict]:
        rows = self.db.conn.execute("SELECT * FROM wi_lane_sessions").fetchall()
        out = [dict(r) for r in rows]
        if states:
            wanted = set(states)
            out = [r for r in out if r["state"] in wanted]
        return out

    def lane_role(self, owner: int, lane: str) -> str | None:
        """Role currently bound to a lane under an owner (None when free)."""
        for row in self.children_of(owner):
            if _lane_of(row) == lane and row["role"]:
                return row["role"]
        return None

    def ensure_lane_session(
        self,
        owner: int,
        lane: str,
        role: str,
        session_id: str,
        state: str = "assigned",
        current_wi: int | None = None,
    ) -> dict:
        owner = owner or 0
        existing = self.get_lane_session(owner, lane)
        ts = now()
        if existing is None:
            self.db.conn.execute(
                "INSERT INTO wi_lane_sessions"
                "(owner_wi, lane, role, session_id, state, current_wi, nudges, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,0,?,?)",
                (owner, lane, role, session_id, state, current_wi, ts, ts),
            )
            return self.get_lane_session(owner, lane) or {}
        self.db.conn.execute(
            "UPDATE wi_lane_sessions SET role = ?, session_id = ?, state = ?, current_wi = ?, "
            "updated_at = ? WHERE owner_wi = ? AND lane = ?",
            (role, session_id, state, current_wi, ts, owner, lane),
        )
        return self.get_lane_session(owner, lane) or {}

    def set_lane_session_state(
        self,
        owner: int,
        lane: str,
        state: str,
        current_wi: int | None | str = "keep",
        nudges: int | str = "keep",
        session_id: str | None = None,
    ) -> None:
        owner = owner or 0
        sets = ["state = ?", "updated_at = ?"]
        args: list[Any] = [state, now()]
        if current_wi != "keep":
            sets.append("current_wi = ?")
            args.append(current_wi)
        if nudges != "keep":
            sets.append("nudges = ?")
            args.append(nudges)
        if session_id is not None:
            sets.append("session_id = ?")
            args.append(session_id)
        args.extend([owner, lane])
        self.db.conn.execute(
            f"UPDATE wi_lane_sessions SET {', '.join(sets)} WHERE owner_wi = ? AND lane = ?",
            args,
        )

    def drop_lane_session(self, owner: int, lane: str) -> None:
        owner = owner or 0
        self.db.conn.execute(
            "DELETE FROM wi_lane_sessions WHERE owner_wi = ? AND lane = ?", (owner, lane)
        )

    # ------------------------------------------------------------------
    # readiness
    # ------------------------------------------------------------------
    def _readiness(self) -> tuple[list[dict], dict[int, dict]]:
        rows = self._rows()
        by_id = {r["wi_number"]: r for r in rows}
        children: dict[int | None, list[dict]] = {}
        for row in rows:
            children.setdefault(row["parent_wi"], []).append(row)
        for group in children.values():
            group.sort(key=lambda r: (r["sequence_num"] or 0, r["wi_number"]))

        def channel(row: dict) -> tuple:
            """Which serialization channel a node belongs to.

            Siblings only queue up when they land in the same channel, i.e. the
            same lane (the role, unless a lane is set). A grouping node has no
            role and no lane, so it counts as a role of its own and shares a
            channel with nobody.
            """
            if row["wi_number"] in children:
                return ("group", row["wi_number"])
            return ("lane", _lane_of(row))

        def prereq_ok(node: dict) -> bool:
            if node["parent_wi"] is None:
                # Top-level items carry no sequence number: they are independent.
                return True
            for sib in children.get(node["parent_wi"], []):
                if sib["wi_number"] == node["wi_number"]:
                    continue
                if sib["sequence_num"] < node["sequence_num"]:
                    if sib["status"] not in TERMINAL:
                        return False
                    continue
                if sib["sequence_num"] > node["sequence_num"]:
                    continue
                # same grade: only the same channel is ordered
                if channel(sib) == channel(node) and sib["wi_number"] < node["wi_number"]:
                    if sib["status"] not in TERMINAL:
                        return False
            return True

        def deps_ok(node: dict) -> bool:
            """Every prerequisite (a WI anywhere in the tree) must be finished."""
            for dep in node.get("depends_on") or []:
                other = by_id.get(dep)
                if other is None or other["status"] != STATUS_CLS:
                    return False
            return True

        def can_run(node: dict) -> bool:
            if not prereq_ok(node) or not deps_ok(node):
                return False
            parent = node["parent_wi"]
            seen = set()
            while parent:
                if parent in seen:  # defensive: never loop on a corrupt tree
                    return False
                seen.add(parent)
                ancestor = by_id.get(parent)
                if ancestor is None or ancestor["status"] in TERMINAL:
                    return False
                if not prereq_ok(ancestor):
                    return False
                parent = ancestor["parent_wi"]
            return True

        lane_busy: set[tuple[int | None, str]] = set()
        for row in rows:
            if row["status"] == STATUS_WRK and row["role"]:
                lane_busy.add((row["parent_wi"], _lane_of(row)))

        ready: list[dict] = []
        for row in rows:
            row["lane_effective"] = _lane_of(row)
            row["display"] = format_wi(row["wi_number"])
            row["is_atomic"] = row["wi_number"] not in children
            row["is_gate"] = (row["role"] or "") == USER_ROLE
            row["deps_ok"] = deps_ok(row)
            row["pending_deps"] = self._missing_deps(row["wi_number"], by_id)
            row["can_run"] = can_run(row)
            if (
                row["status"] == STATUS_ASN
                and row["is_atomic"]
                and row["role"]
                and not row["is_gate"]
                and row["attention"] is None
                and row["can_run"]
                and (row["parent_wi"], row["lane_effective"]) not in lane_busy
            ):
                ready.append(row)
        ready.sort(key=lambda r: (r["sequence_num"] or 0, r["wi_number"]))
        return ready, by_id

    def ready_items(self, limit: int = 8) -> list[dict]:
        ready, _ = self._readiness()
        # one item per (parent, lane) per call: the lane session runs one at a time
        picked: list[dict] = []
        used: set[tuple[int | None, str]] = set()
        for row in ready:
            key = (row["parent_wi"], row["lane_effective"])
            if key in used:
                continue
            used.add(key)
            picked.append(row)
            if len(picked) >= limit:
                break
        return picked

    def todo(self) -> dict[str, list[dict]]:
        ready, by_id = self._readiness()
        ready_ids = {r["wi_number"] for r in ready}
        running: list[dict] = []
        need_you: list[dict] = []
        queued: list[dict] = []
        issues: list[dict] = []

        sessions: dict[int, dict] = {}
        for session in self.lane_sessions():
            if session.get("current_wi"):
                sessions[session["current_wi"]] = session

        for row in by_id.values():
            if row["status"] == STATUS_WRK and row["is_atomic"]:
                row["session"] = sessions.get(row["wi_number"])
                running.append(row)
            if row["attention"]:
                need_you.append(row)
            if row["is_gate"] and row["status"] == STATUS_ASN and row["can_run"]:
                need_you.append(row)
            if row["wi_number"] in ready_ids:
                row["session"] = sessions.get(row["wi_number"])
                queued.append(row)
            if row["status"] in (STATUS_ASN, STATUS_WRK) and row["is_atomic"] and row["role"]:
                if self.working_dir_of(row["wi_number"]) is None:
                    issues.append({**row, "issue": "unknown working dir (no project and no recorded work_dir)"})
                cancelled = [
                    format_wi(dep)
                    for dep in row.get("depends_on") or []
                    if (by_id.get(dep) or {}).get("status") == STATUS_CAN
                ]
                if cancelled:
                    issues.append(
                        {**row, "issue": f"prerequisite cancelled: {', '.join(cancelled)} -- this WI will never run"}
                    )
        running.sort(key=lambda r: r["wi_number"])
        need_you.sort(key=lambda r: (r["sequence_num"] or 0, r["wi_number"]))
        queued.sort(key=lambda r: (r["sequence_num"] or 0, r["wi_number"]))
        buckets = {
            "need_you": need_you,
            "running": running,
            "queued": queued,
            "issues": issues,
        }
        for rows in buckets.values():
            for row in rows:
                row["title_path"] = self.title_path(row["wi_number"])
        return buckets

    # ------------------------------------------------------------------
    # creation
    # ------------------------------------------------------------------
    def _group_list(self, parent: int | None) -> list[dict]:
        """Siblings grouped by sequence number, in order.

        Only a WI's children are ordered; the top level has no sequence numbers
        and therefore no groups.
        """
        groups: list[dict] = []
        for row in self.children_of(parent):
            if groups and groups[-1]["seq"] == row["sequence_num"]:
                groups[-1]["members"].append(row)
            else:
                groups.append({"seq": row["sequence_num"], "members": [row]})
        return groups

    def _node_specs(self, items: Any, depth: int = 1) -> list[dict]:
        if not isinstance(items, list):
            raise WbsError('Error: "items" must be a list of work items.')
        if depth > MAX_DEPTH:
            raise WbsError(f"Error: depth limit {MAX_DEPTH} exceeded.")
        specs: list[dict] = []
        for raw in items:
            if not isinstance(raw, dict):
                raise WbsError("Error: each item must be an object like {name, role, ...}.")
            name = _clean_text(raw.get("name"), "name", NAME_MAX).strip()
            if not name:
                raise WbsError('Error: every item needs a "name".')
            description = raw.get("description", raw.get("desc"))
            lane = _clean_lane(raw.get("lane", raw.get("channel")))
            seq = raw.get("seq", raw.get("sequence_num", raw.get("sequence")))
            review = raw.get("review", raw.get("is_review_wi"))
            children = raw.get("children") or raw.get("tasks") or []
            depends_on = raw.get("depends_on", raw.get("deps"))
            images = raw.get("images")
            role = (str(raw["role"]).strip() if raw.get("role") else None)
            if not children and not role:
                # A leaf always runs as some role; an omitted role means "a
                # human does it", never an unowned task.
                role = USER_ROLE
            spec = {
                "name": name,
                "description": _clean_text(description, "description", DESC_MAX),
                "role": role,
                "lane": lane,
                "seq": seq,
                "is_review_wi": bool(review),
                "children": children,
                "depends_on": [parse_wi(d) for d in depends_on] if depends_on else [],
                "images": self._clean_files(images) if images else [],
            }
            if spec["seq"] is not None:
                try:
                    spec["seq"] = int(spec["seq"])
                except (TypeError, ValueError):
                    raise WbsError(f'Error: seq for "{name}" is not a number.')
                if spec["seq"] <= 0:
                    raise WbsError(f'Error: seq for "{name}" must be positive.')
            if spec["children"]:
                if spec["role"] or spec["is_review_wi"]:
                    raise WbsError(
                        f'Error: node "{name}" has children, so it cannot have a role or review flag.'
                    )
                spec["children"] = self._node_specs(spec["children"], depth + 1)
            specs.append(spec)
        return specs

    def _count_nodes(self, specs: list[dict]) -> int:
        return sum(1 + self._count_nodes(s["children"]) for s in specs)

    def _assign_sequences(
        self,
        parent: int | None,
        specs: list[dict],
        place: str,
        anchor: int | None,
    ) -> tuple[list[int | None], list[dict] | None]:
        """Return the sequence number for each spec plus an optional renumber map."""
        if place not in ("end", "before", "after"):
            raise WbsError('Error: place must be "end", "before" or "after".')
        if parent is None:
            explicit = next((s["name"] for s in specs if s["seq"] is not None), None)
            if explicit is not None:
                raise WbsError(
                    f'Error: top-level WIs are not ordered, so "{explicit}" cannot have a seq. '
                    "Pass seq/place only under a parent WI."
                )
            if place != "end" or anchor is not None:
                raise WbsError(
                    "Error: top-level WIs are not ordered; place/anchor only apply under a parent WI."
                )
            return [None] * len(specs), None
        groups = self._group_list(parent)

        explicit = [s for s in specs if s["seq"] is not None]

        if place == "end" and not explicit:
            start = max((g["seq"] for g in groups), default=0) + SEQ_STEP
            return [start + i * SEQ_STEP for i in range(len(specs))], None

        if place in ("before", "after"):
            if anchor is None:
                raise WbsError(f'Error: place="{place}" needs an "anchor" sibling WI.')
            target = self.must_get(anchor)
            if target["parent_wi"] != parent:
                raise WbsError(
                    f"Error: {format_wi(anchor)} is not a direct task of "
                    f"{format_wi(parent) if parent else 'the top level'}."
                )
            index = next(
                i for i, g in enumerate(groups) if g["seq"] == target["sequence_num"]
            )
            insert_at = index if place == "before" else index + 1
        else:  # place == "end" with explicit seqs
            insert_at = len(groups)

        assigned: list[int | None] = []
        if explicit:
            assigned = [s["seq"] if s["seq"] is not None else 0 for s in specs]
            # auto-number the unnumbered ones after the previous group
            cursor = max((g["seq"] for g in groups), default=0) + SEQ_STEP
            for i, spec in enumerate(specs):
                if spec["seq"] is None:
                    assigned[i] = cursor + i * SEQ_STEP
            return assigned, None

        # No explicit seqs but an exact position: open a gap, renumber if needed.
        prev_seq = groups[insert_at - 1]["seq"] if insert_at > 0 else 0
        next_seq = groups[insert_at]["seq"] if insert_at < len(groups) else None
        need = len(specs)
        room = (next_seq - prev_seq) if next_seq is not None else (need + 1) * SEQ_STEP
        if next_seq is not None and room > need:
            step = room // (need + 1)
            assigned = [prev_seq + step * (i + 1) for i in range(need)]
            return assigned, None

        # Renumber the whole task list with the new groups in place.
        ordered: list[dict] = []
        for i, group in enumerate(groups):
            if i == insert_at:
                ordered.extend({"seq": None, "new": True} for _ in range(need))
            ordered.append(group)
        if insert_at >= len(groups):
            ordered.extend({"seq": None, "new": True} for _ in range(need))
        renumber: list[dict] = []
        new_number = SEQ_STEP
        for entry in ordered:
            entry["new_seq"] = new_number
            new_number += SEQ_STEP
        for entry in ordered:
            if entry.get("new"):
                continue
            for member in entry["members"]:
                if member["sequence_num"] != entry["new_seq"]:
                    renumber.append(
                        {"wi_number": member["wi_number"], "sequence_num": entry["new_seq"]}
                    )
        assigned = [e["new_seq"] for e in ordered if e.get("new")]
        return assigned[:need], renumber

    def _plan_node(self, spec: dict, seq: int | None) -> dict[str, Any]:
        """The shape a spec would have once created, children included.

        A dry run has no rows to read back, so the sequence numbers of nested
        children (assigned the same way ``_insert_spec`` would) are computed
        here to make the preview a full tree.
        """
        has_children = bool(spec["children"])
        node: dict[str, Any] = {
            "name": spec["name"],
            "role": None if has_children else spec["role"],
            "lane": None if has_children else spec["lane"],
            "sequence_num": seq,
            "is_review_wi": bool(spec["is_review_wi"] and not has_children),
            "depends_on": list(spec.get("depends_on") or []),
            "children": [],
        }
        if has_children:
            child_seq = SEQ_STEP
            for child in spec["children"]:
                if child["seq"] is not None:
                    child_seq = int(child["seq"])
                node["children"].append(self._plan_node(child, child_seq))
                child_seq += SEQ_STEP
        return node

    def create_tree(
        self,
        items: Any,
        parent: int | None = None,
        place: str = "end",
        anchor: int | None = None,
        project: Any = None,
        work_dir: str | None = None,
        dry_run: bool = False,
        author: str = "scheduler",
    ) -> dict[str, Any]:
        specs = self._node_specs(items)
        if not specs:
            raise WbsError("Error: nothing to create (items is empty).")
        nodes = self._count_nodes(specs)
        if nodes > MAX_NODES:
            raise WbsError(f"Error: node limit {MAX_NODES} exceeded ({nodes} nodes).")

        if anchor is not None:
            anchor = parse_wi(anchor)

        parent_row = None
        if parent is not None:
            parent_row = self.must_get(parent)
            self._check_appendable(parent_row, specs)

        project_id: str | None
        if parent_row is not None:
            inherited = self.project_of(parent_row["wi_number"])
            project_id = parent_row.get("project_id") or (inherited or {}).get("id")
            if project:
                wanted = self.resolve_project(project)
                if project_id and wanted["id"] != project_id:
                    raise WbsError(
                        f"Error: {format_wi(parent_row['wi_number'])} belongs to project "
                        f'"{self.project_name(project_id) or project_id}"; a child WI cannot join '
                        f'"{wanted.get("name")}".'
                    )
                project_id = wanted["id"]
        else:
            project_id = self.resolve_project(project)["id"] if project else None

        assigned, renumber = self._assign_sequences(parent_row and parent_row["wi_number"], specs, place, anchor)
        for lane_check in self._lane_conflicts(parent_row and parent_row["wi_number"], specs, assigned):
            raise WbsError(lane_check)

        if dry_run:
            return {
                "dry_run": True,
                "parent_wi": parent_row["wi_number"] if parent_row else None,
                "project_id": project_id,
                "renumber": renumber or [],
                "planned": [
                    self._plan_node(spec, assigned[i]) for i, spec in enumerate(specs)
                ],
            }

        with self.db.transaction():
            parent_wi = parent_row["wi_number"] if parent_row else None
            for change in renumber or []:
                self.db.conn.execute(
                    "UPDATE work_items SET sequence_num = ?, updated_at = ? WHERE wi_number = ?",
                    (change["sequence_num"], now(), change["wi_number"]),
                )
            created: list[int] = []
            for i, spec in enumerate(specs):
                created.extend(
                    self._insert_spec(
                        spec,
                        parent_wi,
                        assigned[i],
                        project_id,
                        work_dir if parent_wi is None else None,
                        author,
                    )
                )
            if parent_row is not None:
                self._reopen_parent(parent_row)
                self.add_note(
                    parent_row["wi_number"],
                    author,
                    "system",
                    f"{nodes} tasks appended, grouped item reopened",
                )
            self._bump()
            self.add_event(
                parent_row["wi_number"] if parent_row else None,
                None,
                "create",
                {"created": created, "sequence": assigned},
            )
        return {
            "created": created,
            "root_wi": created[0] if created else None,
            "renumbered": bool(renumber),
            "sequence": assigned,
        }

    def _lane_conflicts(
        self, parent: int | None, specs: list[dict], assigned: list[int | None]
    ) -> list[str]:
        """Reject a lane that would mix roles (a lane runs as one role only)."""
        errors: list[str] = []
        existing = self.children_of(parent)
        known: dict[str, str] = {}
        for row in existing:
            if row["role"]:
                known[_lane_of(row)] = row["role"]
        for i, spec in enumerate(specs):
            if spec["children"]:
                continue
            lane = spec["lane"] or spec["role"]
            if not lane or not spec["role"]:
                continue
            for other_lane, other_role in known.items():
                if other_lane == lane and other_role != spec["role"]:
                    errors.append(
                        f'Error: lane "{lane}" is already used by role "{other_role}" under '
                        f"{format_wi(parent) if parent else 'the top level'}; "
                        f'"{spec["name"]}" has role "{spec["role"]}" and cannot join it.'
                    )
            known[lane] = spec["role"]
        return errors

    def _insert_spec(
        self,
        spec: dict,
        parent: int | None,
        seq: int | None,
        project_id: str | None,
        work_dir: str | None,
        author: str,
    ) -> list[int]:
        ts = now()
        has_children = bool(spec["children"])
        role = None if has_children else spec["role"]
        lane = None if has_children else spec["lane"]
        cur = self.db.conn.execute(
            "INSERT INTO work_items"
            "(parent_wi, sequence_num, name, description, role, lane, status, is_review_wi,"
            " project_id, work_dir, iteration, attention, attempts, create_time, updated_at)"
            " VALUES (?,?,?,?,?,?,'ASN',?,?,?,0,NULL,0,?,?)",
            (
                parent,
                seq,
                spec["name"],
                spec["description"],
                role,
                lane,
                1 if (spec["is_review_wi"] and not has_children) else 0,
                project_id,
                work_dir,
                ts,
                ts,
            ),
        )
        wi = int(cur.lastrowid)
        if spec.get("images"):
            self._write_files(wi, spec["images"])
        depends_on = spec.get("depends_on") or []
        if depends_on:
            graph = self._dep_graph()
            graph.setdefault(wi, [])
            for dep in self._clean_depends(wi, depends_on, graph):
                cur2 = self.db.conn.execute(
                    "INSERT INTO wi_deps(wi_number, requires_wi, created_at) VALUES (?,?,?)",
                    (wi, dep, ts),
                )
                graph[wi].append(dep)
        created = [wi]
        if has_children:
            child_seq = SEQ_STEP
            for child in spec["children"]:
                if child["seq"] is not None:
                    child_seq = int(child["seq"])
                created.extend(
                    self._insert_spec(child, wi, child_seq, project_id, None, author)
                )
                child_seq += SEQ_STEP
        return created

    def _check_appendable(self, parent: dict, specs: list[dict]) -> None:
        if parent["status"] == STATUS_CAN:
            raise WbsError(
                f"Error: {format_wi(parent['wi_number'])} is cancelled; append to a live parent instead."
            )
        children = self.children_of(parent["wi_number"])
        if children:
            return
        if parent["status"] == STATUS_WRK:
            raise WbsError(
                f"Error: {format_wi(parent['wi_number'])} is being executed as an atomic task; "
                "adding tasks would turn it into a decomposed item mid-flight."
            )
        if parent["status"] == STATUS_CLS:
            raise WbsError(
                f"Error: {format_wi(parent['wi_number'])} is closed as an atomic task; "
                "its history cannot be reopened."
            )

    def _reopen_parent(self, parent: dict) -> None:
        """A decomposed node that gains children leaves the terminal state."""
        if parent["status"] in TERMINAL:
            self.db.conn.execute(
                "UPDATE work_items SET status = 'ASN', complete_time = NULL, "
                "review_result = NULL, attention = NULL, updated_at = ? WHERE wi_number = ?",
                (now(), parent["wi_number"]),
            )

    # ------------------------------------------------------------------
    # dependencies (DAG on top of the tree)
    # ------------------------------------------------------------------
    def _dep_graph(self) -> dict[int, list[int]]:
        graph: dict[int, list[int]] = {}
        for row in self.db.conn.execute("SELECT wi_number, requires_wi FROM wi_deps").fetchall():
            graph.setdefault(int(row["wi_number"]), []).append(int(row["requires_wi"]))
        return graph

    def _reachable(self, start: int, graph: dict[int, list[int]]) -> set[int]:
        """Everything ``start`` waits for, directly or transitively."""
        seen: set[int] = set()
        stack = [start]
        while stack:
            node = stack.pop()
            for dep in graph.get(node, []):
                if dep not in seen:
                    seen.add(dep)
                    stack.append(dep)
        return seen

    def _clean_depends(self, wi: int, depends_on: Any, graph: dict[int, list[int]]) -> list[int]:
        """Validate a ``depends_on`` list against the DAG and return it normalised."""
        if depends_on is None:
            return []
        if not isinstance(depends_on, (list, tuple)):
            raise WbsError("Error: depends_on must be a list of WI numbers.")
        cleaned: list[int] = []
        for raw in depends_on:
            dep = parse_wi(raw)
            if dep == wi:
                raise WbsError(f"Error: {format_wi(wi)} cannot depend on itself.")
            if self.get(dep) is None:
                raise WbsError(f"Error: prerequisite {format_wi(dep)} does not exist.")
            if wi in self._reachable(dep, graph):
                raise WbsError(
                    f"Error: {format_wi(dep)} already depends on {format_wi(wi)}; "
                    "adding it would make a cycle."
                )
            if dep not in cleaned:
                cleaned.append(dep)
        return sorted(cleaned)

    def dependents_of(self, wi: int) -> list[int]:
        """WIs waiting on this one."""
        rows = self.db.conn.execute(
            "SELECT wi_number FROM wi_deps WHERE requires_wi = ? ORDER BY wi_number", (wi,)
        ).fetchall()
        return [int(r["wi_number"]) for r in rows]

    def set_deps(self, wi: int, depends_on: Any = None, add: Any = None, remove: Any = None,
                 author: str = "user") -> list[int]:
        """Replace or edit the prerequisite list of one WI (single transaction)."""
        row = self.must_get(wi)
        graph = self._dep_graph()
        if depends_on is not None:
            wanted = self._clean_depends(wi, depends_on, graph)
        else:
            wanted = sorted(graph.get(wi, []))
            for raw in add or []:
                wanted = self._clean_depends(wi, [*wanted, raw], graph)
            if remove:
                dropped = {parse_wi(r) for r in remove}
                wanted = [dep for dep in wanted if dep not in dropped]
        current = sorted(graph.get(wi, []))
        if wanted == current:
            return current
        with self.db.transaction():
            ts = now()
            self.db.conn.execute("DELETE FROM wi_deps WHERE wi_number = ?", (wi,))
            for dep in wanted:
                self.db.conn.execute(
                    "INSERT INTO wi_deps(wi_number, requires_wi, created_at) VALUES (?,?,?)",
                    (wi, dep, ts),
                )
            self.db.conn.execute("UPDATE work_items SET updated_at = ? WHERE wi_number = ?", (ts, wi))
            self._bump()
            self.add_event(wi, None, "deps", {"depends_on": wanted, "was": current})
        # A changed dependency can change what is runnable right now.
        self._settle_ready()
        return wanted

    def _settle_ready(self) -> None:
        """Nothing to persist: readiness is derived. Kept for symmetry with _settle."""
        return None

    def _missing_deps(self, wi: int, rows: dict[int, dict]) -> list[int]:
        """Prerequisites of ``wi`` that are not finished yet."""
        pending: list[int] = []
        for dep in self.deps_of(wi):
            row = rows.get(dep)
            if row is not None and row["status"] != STATUS_CLS:
                pending.append(dep)
        return pending

    # ------------------------------------------------------------------
    # batch child save
    # ------------------------------------------------------------------
    def save_children(self, parent: Any, items: Any, author: str = "user") -> dict[str, Any]:
        """Apply a whole child list -- edits, order and new items -- in one transaction.

        ``items`` is the complete child list in the order the user wants it:
        rows carrying ``wi`` are the existing children (every one of them must be
        present, in the desired order), rows without ``wi`` are appended as new
        children after them. Field edits follow ``update_item``'s rules (name and
        description always, role only on an atomic ASN item). A row may also
        carry ``seq`` to move it to that grade at any status
        (``update_item(seq=...)``: the number is taken as-is, a grade another
        sibling already holds is joined); otherwise reordering is a permutation
        of the existing sequence numbers, so untouched siblings keep their
        numbers and parallel groups stay grouped.

        Doing it in one transaction is the point: the scheduler only ever sees
        the finished state, never a half-applied reorder.
        """
        parent_wi = parse_wi(parent)
        self.must_get(parent_wi)
        if not isinstance(items, list) or not items:
            raise WbsError("Error: the child list is empty.")

        current = {row["wi_number"]: row for row in self.children_of(parent_wi)}
        order: list[int] = []
        edits: dict[int, dict[str, str]] = {}
        created_specs: list[dict] = []
        for raw in items:
            if not isinstance(raw, dict):
                raise WbsError("Error: each child must be an object.")
            raw_wi = raw.get("wi", raw.get("wi_number"))
            if raw_wi in (None, ""):
                created_specs.append(raw)
                continue
            wi = parse_wi(raw_wi)
            row = current.get(wi)
            if row is None:
                raise WbsError(
                    f"Error: {format_wi(wi)} is not a direct task of {format_wi(parent_wi)}."
                )
            order.append(wi)
            edits[wi] = raw
        if created_specs and len(order) != len(items):
            pass  # mixed lists are fine: existing rows first, new ones appended
        missing = set(current) - set(order)
        if missing:
            names = ", ".join(format_wi(wi) for wi in sorted(missing))
            raise WbsError(
                f"Error: the list must contain every current child of "
                f"{format_wi(parent_wi)}; missing {names}."
            )
        if len(order) != len(set(order)):
            raise WbsError("Error: the same WI appears twice in the child list.")

        # A row may carry an explicit "seq": grades decide the order then, so
        # the positional permutation below does not run. The grade may be fixed
        # at any status (only the running order of pending items depends on it).
        requested: list[tuple[int, int]] = []
        for wi, raw in edits.items():
            if raw.get("seq") in (None, ""):
                continue
            try:
                value = int(raw["seq"])
            except (TypeError, ValueError):
                raise WbsError(f"Error: seq for {format_wi(wi)} is not a number.")
            if value <= 0:
                raise WbsError(f"Error: seq for {format_wi(wi)} must be positive.")
            if value == current[wi]["sequence_num"]:
                continue
            requested.append((wi, value))

        seq_updates: dict[int, int] = {}
        if requested:
            plan = {wi: row["sequence_num"] for wi, row in current.items()}
            for wi, value in requested:
                siblings = [
                    {"wi_number": other, "sequence_num": seq}
                    for other, seq in plan.items()
                    if other != wi
                ]
                siblings.sort(key=lambda row: (row["sequence_num"], row["wi_number"]))
                groups = self._group_rows(siblings)
                index = sum(1 for group in groups if group["seq"] < value)
                new_seq, renumber = self._plan_position(groups, index, wi, requested=value)
                for change in renumber:
                    plan[change["wi_number"]] = change["sequence_num"]
                plan[wi] = new_seq
            seq_updates = {
                wi: seq for wi, seq in plan.items() if seq != current[wi]["sequence_num"]
            }
        else:
            # Reordering is a permutation of the numbers already in use, so no
            # unrelated sibling gets renumbered.
            targets = sorted(current[wi]["sequence_num"] for wi in order)
            for wi, target in zip(order, targets):
                if current[wi]["sequence_num"] != target:
                    if current[wi]["status"] != STATUS_ASN:
                        raise WbsError(
                            f"Error: {format_wi(wi)} is {current[wi]['status']}; only ASN tasks "
                            "can be reordered."
                        )
                    seq_updates[wi] = target

        field_updates: dict[int, dict[str, Any]] = {}
        for wi, raw in edits.items():
            row = current[wi]
            updates: dict[str, Any] = {}
            if "name" in raw and raw["name"] is not None:
                name = _clean_text(raw["name"], "name", NAME_MAX).strip()
                if name and name != row["name"]:
                    updates["name"] = name
            if "description" in raw or "desc" in raw:
                description = _clean_text(raw.get("description"), "description", DESC_MAX)
                if description != (row["description"] or ""):
                    updates["description"] = description
            if raw.get("role") is not None:
                role = str(raw["role"]).strip() or USER_ROLE
                if role != (row["role"] or ""):
                    if not self.is_atomic(wi) or row["status"] != STATUS_ASN:
                        raise WbsError(
                            f"Error: {format_wi(wi)} is not an ASN atomic task; its role "
                            "cannot change now."
                        )
                    conflict = self.lane_role(row["parent_wi"], role)
                    if conflict and conflict not in (role, row["role"]):
                        raise WbsError(
                            f'Error: lane "{role}" is already used by role "{conflict}" '
                            f"under {format_wi(row['parent_wi'])}."
                        )
                    updates["role"] = role
            if updates:
                field_updates[wi] = updates

        if not seq_updates and not field_updates and not created_specs:
            return {"updated": [], "created": [], "reordered": False}

        with self.db.transaction():
            ts = now()
            for wi, updates in field_updates.items():
                sets = ", ".join(f"{key} = ?" for key in updates)
                self.db.conn.execute(
                    f"UPDATE work_items SET {sets}, updated_at = ? WHERE wi_number = ?",
                    [*updates.values(), ts, wi],
                )
            for wi, sequence in seq_updates.items():
                self.db.conn.execute(
                    "UPDATE work_items SET sequence_num = ?, updated_at = ? WHERE wi_number = ?",
                    (sequence, ts, wi),
                )
            created: list[int] = []
            if created_specs:
                created = self.create_tree(
                    created_specs, parent=parent_wi, place="end", author=author
                )["created"]
            self._bump()
            self.add_event(
                parent_wi,
                None,
                "save",
                {
                    "updated": sorted(field_updates),
                    "reordered": sorted(seq_updates),
                    "created": created,
                },
            )
        return {
            "updated": sorted(field_updates),
            "created": created,
            "reordered": bool(seq_updates),
        }

    # ------------------------------------------------------------------
    # update / move
    # ------------------------------------------------------------------
    def update_item(
        self,
        wi: int,
        name: Any = None,
        description: Any = None,
        role: Any = None,
        lane: Any = "keep",
        seq: Any = None,
        project: Any = "keep",
        review: bool | None = None,
        move_to: Any = None,
        place: str = "end",
        anchor: int | None = None,
        images: Any = None,
        author: str = "scheduler",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        row = self.must_get(wi)
        atomic = self.is_atomic(wi)
        # Images ride along with the description: the UI sends the complete
        # list, so an empty list detaches them all.
        files = self._clean_files(images) if images is not None else None
        # Who runs the item and where it hangs (role, lane, parent) is frozen
        # once it starts; the grade and the project are bookkeeping the user can
        # fix at any time, including after the item is done.
        structural = (
            role not in (None, "keep") or lane != "keep" or move_to is not None
        )
        if structural and row["status"] != STATUS_ASN:
            raise WbsError(
                f"Error: {format_wi(wi)} is {row['status']}; role, lane and parent can "
                "only change while it is ASN."
            )

        updates: dict[str, Any] = {}
        if name is not None:
            updates["name"] = _clean_text(name, "name", NAME_MAX).strip() or row["name"]
        if description is not None:
            updates["description"] = _clean_text(description, "description", DESC_MAX)
        if role not in (None, "keep"):
            if not atomic:
                raise WbsError(
                    f"Error: {format_wi(wi)} has children, so it cannot have a role."
                )
            new_role = str(role).strip() or None
            if new_role is None:
                raise WbsError(
                    'Error: an atomic WI needs a role; use "user" for a human task '
                    "or cancel it instead."
                )
            updates["role"] = new_role
        if lane != "keep":
            if not atomic:
                raise WbsError(f"Error: {format_wi(wi)} has children, so it cannot have a lane.")
            updates["lane"] = _clean_lane(lane)
        if review is not None:
            if not atomic:
                raise WbsError(
                    f"Error: {format_wi(wi)} has children, so it cannot be a review WI."
                )
            updates["is_review_wi"] = 1 if _as_bool(review) else 0

        target_role = updates.get("role", row["role"])
        if atomic and target_role:
            new_lane = updates.get("lane", row["lane"]) or target_role
            conflict = self.lane_role(row["parent_wi"], new_lane)
            if conflict and conflict != target_role and conflict != row["role"]:
                raise WbsError(
                    f'Error: lane "{new_lane}" is already used by role "{conflict}" under '
                    f"{format_wi(row['parent_wi']) if row['parent_wi'] else 'the top level'}."
                )

        renumber: list[dict] = []
        new_parent = row["parent_wi"]
        if move_to is not None:
            dest = parse_wi(move_to)
            dest_row = self.must_get(dest)
            if dest == wi:
                raise WbsError("Error: a WI cannot be moved under itself.")
            for ancestor in self.lineage(wi):
                if ancestor["wi_number"] == dest:
                    raise WbsError("Error: a WI cannot be moved under its own descendant.")
            self._check_appendable(dest_row, [{"children": []}])
            new_parent = dest
            updates["parent_wi"] = dest
        siblings = [s for s in self.children_of(new_parent) if s["wi_number"] != wi]
        if new_parent is None:
            if seq is not None:
                raise WbsError(
                    f"Error: {format_wi(wi)} is a top-level WI; top-level WIs are not ordered "
                    "and have no seq."
                )
            if place in ("before", "after"):
                raise WbsError(
                    f"Error: {format_wi(wi)} is a top-level WI; place/anchor only apply under a parent WI."
                )
        elif seq is not None:
            try:
                seq = int(seq)
            except (TypeError, ValueError):
                raise WbsError("Error: seq must be a number.")
            groups = self._group_rows(siblings)
            index = sum(1 for g in groups if g["seq"] < seq)
            new_seq, renumber = self._plan_position(groups, index, wi, requested=seq)
            updates["sequence_num"] = new_seq
        elif place in ("before", "after"):
            anchor_wi = parse_wi(anchor) if anchor is not None else None
            if anchor_wi is not None:
                target = self.must_get(anchor_wi)
                if target["parent_wi"] != new_parent:
                    raise WbsError(
                        f"Error: {format_wi(anchor_wi)} is not a direct task of "
                        f"{format_wi(new_parent)}."
                    )
                groups = self._group_rows(siblings)
                index = next(
                    i for i, g in enumerate(groups) if g["seq"] == target["sequence_num"]
                )
                insert_at = index if place == "before" else index + 1
                new_seq, renumber = self._plan_position(groups, insert_at, wi)
                updates["sequence_num"] = new_seq

        if project != "keep":
            if row["parent_wi"] is not None:
                raise WbsError(
                    "Error: only a top-level WI can change its project; "
                    "children inherit it from their parent."
                )
            updates["project_id"] = self.resolve_project(project)["id"] if project else None

        if dry_run:
            return {
                "dry_run": True,
                "wi_number": wi,
                "updates": updates,
                "images": files,
                "renumber": renumber,
            }

        with self.db.transaction():
            for change in renumber:
                if change["wi_number"] == wi:
                    continue
                self.db.conn.execute(
                    "UPDATE work_items SET sequence_num = ?, updated_at = ? WHERE wi_number = ?",
                    (change["sequence_num"], now(), change["wi_number"]),
                )
            for change in renumber:
                if change["wi_number"] == wi:
                    updates["sequence_num"] = change["sequence_num"]
            if updates:
                sets = ", ".join(f"{key} = ?" for key in updates)
                self.db.conn.execute(
                    f"UPDATE work_items SET {sets}, updated_at = ? WHERE wi_number = ?",
                    [*updates.values(), now(), wi],
                )
            if files is not None:
                self._write_files(wi, files)
                self.db.conn.execute(
                    "UPDATE work_items SET updated_at = ? WHERE wi_number = ?", (now(), wi)
                )
            if "project_id" in updates:
                self._cascade_project(wi, updates["project_id"])
            if new_parent != row["parent_wi"]:
                self.add_note(wi, author, "system", f"moved under {format_wi(new_parent)}")
                self._settle(row["parent_wi"])
                self._settle(new_parent)
            self._bump()
            self.add_event(wi, None, "update", updates)
        return {"wi_number": wi, "updates": updates, "images": files, "renumbered": renumber}

    @staticmethod
    def _group_rows(rows: list[dict]) -> list[dict]:
        """Group an ordered sibling list by sequence number (parallel groups)."""
        groups: list[dict] = []
        for row in rows:
            if groups and groups[-1]["seq"] == row["sequence_num"]:
                groups[-1]["members"].append(row)
            else:
                groups.append({"seq": row["sequence_num"], "members": [row]})
        return groups

    def _plan_position(
        self,
        groups: list[dict],
        index: int,
        wi: int,
        requested: int | None = None,
    ) -> tuple[int, list[dict]]:
        """Pick a sequence number for ``wi`` inserted at group ``index``.

        ``requested`` is honoured verbatim: a free number becomes a new grade,
        an existing one joins that grade (same seq = parallel group). Only a
        positional insert (``requested is None``) may have to renumber the list.

        Returns ``(sequence_num, renumber_changes)``; the caller applies the
        changes (the WI's own number included) inside its transaction.
        """
        if requested is not None:
            return requested, []
        previous = groups[index - 1]["seq"] if index > 0 else 0
        following = groups[index]["seq"] if index < len(groups) else None
        if following is None:
            return previous + SEQ_STEP, []
        if following - previous > 1:
            return (previous + following) // 2, []
        changes: list[dict] = []
        entries: list[dict] = []
        for i, group in enumerate(groups):
            if i == index:
                entries.append({"wi": wi})
            entries.append(group)
        if index >= len(groups):
            entries.append({"wi": wi})
        number = SEQ_STEP
        new_seq = 0
        for entry in entries:
            if "wi" in entry:
                new_seq = number
                changes.append({"wi_number": entry["wi"], "sequence_num": number})
            else:
                for member in entry["members"]:
                    changes.append({"wi_number": member["wi_number"], "sequence_num": number})
            number += SEQ_STEP
        return new_seq, changes

    def _renumber_list(self, rows: list[dict]) -> list[dict]:
        """Renumber one task list to 100,200,… keeping equal seqs as one group."""
        changes: list[dict] = []
        number = SEQ_STEP
        for group in self._group_rows(rows):
            for member in group["members"]:
                changes.append({"wi_number": member["wi_number"], "sequence_num": number})
            number += SEQ_STEP
        return changes

    def _cascade_project(self, wi: int, project_id: str | None) -> None:
        for child in self.children_of(wi):
            self.db.conn.execute(
                "UPDATE work_items SET project_id = ?, updated_at = ? WHERE wi_number = ?",
                (project_id, now(), child["wi_number"]),
            )
            self._cascade_project(child["wi_number"], project_id)

    # ------------------------------------------------------------------
    # status transitions
    # ------------------------------------------------------------------
    def _settle(self, wi: int | None) -> None:
        """Close decomposed ancestors whose children have all finished."""
        while wi is not None:
            rows = self.children_of(wi)
            if not rows:
                return
            if any(r["status"] not in TERMINAL for r in rows):
                return
            row = self.get(wi)
            if row is None or row["status"] in TERMINAL:
                return
            self.db.conn.execute(
                "UPDATE work_items SET status = 'CLS', complete_time = ?, updated_at = ? "
                "WHERE wi_number = ?",
                (now(), now(), wi),
            )
            self.add_note(wi, "scheduler", "complete", "all subtasks finished, grouped item closed")
            wi = row["parent_wi"]

    def _activate_ancestors(self, wi: int | None) -> None:
        while wi is not None:
            row = self.get(wi)
            if row is None:
                return
            if row["status"] == STATUS_ASN:
                self.db.conn.execute(
                    "UPDATE work_items SET status = 'WRK', start_time = COALESCE(start_time, ?), "
                    "updated_at = ? WHERE wi_number = ?",
                    (now(), now(), wi),
                )
            wi = row["parent_wi"]

    def dispatch_begin(self, wi: int, session_id: str) -> dict:
        """Mark a WI as working and reserve its lane session (transaction 1)."""
        row = self.must_get(wi)
        lane = _lane_of(row)
        if not lane or not row["role"]:
            raise WbsError(f"Error: {format_wi(wi)} is not an executable work item.")
        with self.db.transaction():
            self.db.conn.execute(
                "UPDATE work_items SET status = 'WRK', start_time = ?, attempts = attempts + 1,"
                " attention = NULL, last_error = NULL, updated_at = ? WHERE wi_number = ?",
                (now(), now(), wi),
            )
            self._activate_ancestors(row["parent_wi"])
            session = self.ensure_lane_session(
                row["parent_wi"], lane, row["role"], session_id, "assigned", wi
            )
            self.add_note(wi, "scheduler", "start", f"dispatched to the lane {lane} session")
            self._bump()
            self.add_event(wi, session_id, "dispatch", {"lane": lane})
        return session

    def dispatch_confirm(self, wi: int) -> None:
        """Transaction 2: the run really started."""
        row = self.must_get(wi)
        lane = _lane_of(row)
        if not lane:
            return
        with self.db.transaction():
            self.set_lane_session_state(row["parent_wi"], lane, "running", current_wi=wi)
            self._bump()

    def close_item(self, wi: int, notes: str | None = None, author: str = "scheduler") -> dict:
        row = self.must_get(wi)
        if row["status"] in TERMINAL:
            raise WbsError(
                f"{format_wi(wi)} is already closed as {'completed' if row['status'] == STATUS_CLS else 'cancelled'}."
            )
        if self.children_of(wi):
            raise WbsError(f"Error: {format_wi(wi)} has children; close its tasks instead.")
        if row["is_review_wi"]:
            raise WbsError(f"Error: {format_wi(wi)} is a review item, use wbs review.")
        with self.db.transaction():
            self.db.conn.execute(
                "UPDATE work_items SET status = 'CLS', complete_time = ?, attention = NULL, "
                "updated_at = ? WHERE wi_number = ?",
                (now(), now(), wi),
            )
            if notes:
                self.add_note(wi, author, "complete", notes)
            self._release_lane(row)
            self._settle(row["parent_wi"])
            self._bump()
            self.add_event(wi, None, "close", None)
        return {"wi_number": wi, "status": STATUS_CLS}

    def cancel_item(self, wi: int, notes: str | None = None, author: str = "scheduler") -> dict:
        row = self.must_get(wi)
        if row["status"] in TERMINAL:
            raise WbsError(f"{format_wi(wi)} is already {row['status']}.")
        visited: list[int] = []

        def cancel_tree(node: dict) -> None:
            self.db.conn.execute(
                "UPDATE work_items SET status = 'CAN', complete_time = ?, updated_at = ? "
                "WHERE wi_number = ?",
                (now(), now(), node["wi_number"]),
            )
            if node["status"] != TERMINAL:
                visited.append(node["wi_number"])
            for child in self.children_of(node["wi_number"]):
                if child["status"] not in TERMINAL:
                    cancel_tree(child)

        with self.db.transaction():
            cancel_tree(row)
            if notes:
                self.add_note(wi, author, "cancel", notes)
            self._release_lane(row)
            self._settle(row["parent_wi"])
            self._bump()
            self.add_event(wi, None, "cancel", {"cancelled": visited})
        return {"wi_number": wi, "cancelled": visited}

    def _release_lane(self, row: dict) -> None:
        lane = _lane_of(row)
        if not lane:
            return
        session = self.get_lane_session(row["parent_wi"], lane)
        if session and session.get("current_wi") == row["wi_number"]:
            self.set_lane_session_state(
                row["parent_wi"], lane, "idle", current_wi=None, nudges=0
            )

    def review_item(
        self,
        wi: int,
        passed: bool,
        notes: str | None = None,
        author: str = "scheduler",
    ) -> dict:
        row = self.must_get(wi)
        if not row["is_review_wi"]:
            raise WbsError(f"Error: {format_wi(wi)} is not a review item, use wbs complete.")
        if row["status"] in TERMINAL:
            raise WbsError(f"{format_wi(wi)} is already closed.")
        if not passed and not (notes or "").strip():
            raise WbsError("Error: rejection needs notes explaining what must change.")
        result = "passed" if passed else "rejected"
        with self.db.transaction():
            self.db.conn.execute(
                "UPDATE work_items SET status = 'CLS', complete_time = ?, review_result = ?, "
                "attention = NULL, updated_at = ? WHERE wi_number = ?",
                (now(), result, now(), wi),
            )
            self.add_note(wi, author, "review", notes or result)
            copies: list[int] = []
            if not passed:
                copies = self._create_iteration(row)
            self._release_lane(row)
            self._settle(row["parent_wi"])
            self._bump()
            self.add_event(wi, None, "review", {"result": result, "iteration_copies": copies})
        return {"wi_number": wi, "review_result": result, "iteration_copies": copies}

    def _create_iteration(self, review_row: dict) -> list[int]:
        """Copy the segment ending at this review, then shift the rest right."""
        parent = review_row["parent_wi"]
        siblings = self.children_of(parent)
        position = next(
            i for i, s in enumerate(siblings) if s["wi_number"] == review_row["wi_number"]
        )
        start = 0
        for i in range(position, -1, -1):
            if i == position:
                continue
            if siblings[i]["is_review_wi"]:
                start = i + 1
                break
        segment = siblings[start : position + 1]
        # Top-level items have no sequence numbers, so nothing shifts: the copies
        # are simply appended as further top-level items.
        shift = 0
        if parent is not None:
            span = review_row["sequence_num"] - segment[0]["sequence_num"]
            shift = span + SEQ_STEP

        copies: list[int] = []
        feedback = None
        if segment:
            feedback = self._review_feedback(review_row, (segment[0]["iteration"] or 0) + 1)
        for index, item in enumerate(segment):
            iteration = item["iteration"] + 1
            base_name = _ITER_SUFFIX.sub("", item["name"])
            copies.extend(
                self._clone_subtree(
                    item,
                    parent,
                    None if parent is None else item["sequence_num"] + shift,
                    name=f"{base_name}-iter {iteration}",
                    iteration=iteration,
                    iteration_of=item["wi_number"],
                    feedback=feedback if index == 0 else None,
                )
            )
        if parent is not None:
            prev_new = review_row["sequence_num"] + shift
            for sibling in siblings[position + 1 :]:
                new_seq = max(sibling["sequence_num"] + shift, prev_new + 1)
                prev_new = new_seq
                self.db.conn.execute(
                    "UPDATE work_items SET sequence_num = ?, updated_at = ? WHERE wi_number = ?",
                    (new_seq, now(), sibling["wi_number"]),
                )
        return copies

    def _review_feedback(self, review_row: dict, iteration: int) -> str:
        """The reviewer's notes, prefixed to the next iteration's description."""
        notes = [
            n["text"]
            for n in self.notes_of(review_row["wi_number"])
            if n["kind"] == "review"
        ]
        body = "\n".join(notes) or "(no notes)"
        return (
            f'\n<review_feedback from="{format_wi(review_row["wi_number"])}" '
            f'iteration="{iteration}">\n{body}\n</review_feedback>'
        )

    def _clone_subtree(
        self,
        row: dict,
        parent: int | None,
        seq: int | None,
        name: str,
        iteration: int,
        iteration_of: int,
        feedback: str | None = None,
    ) -> list[int]:
        ts = now()
        description = row["description"] or ""
        if feedback:
            description = f"{description}{feedback}" if description else feedback.lstrip()
        cur = self.db.conn.execute(
            "INSERT INTO work_items"
            "(parent_wi, sequence_num, name, description, role, lane, status, is_review_wi,"
            " project_id, iteration, iteration_of, attention, attempts, create_time, updated_at)"
            " VALUES (?,?,?,?,?,?,'ASN',?,?,?,?,NULL,0,?,?)",
            (
                parent,
                seq,
                name,
                description,
                row["role"],
                row["lane"],
                row["is_review_wi"],
                row["project_id"],
                iteration,
                iteration_of,
                ts,
                ts,
            ),
        )
        wi = int(cur.lastrowid)
        created = [wi]
        # The next iteration reviews the same work: its images come along.
        inherited_files = self.files_of(iteration_of)
        if inherited_files:
            self._write_files(wi, inherited_files)
        self.add_note(wi, "scheduler", "system", f"iteration {iteration} of {format_wi(iteration_of)}")
        for child in self.children_of(row["wi_number"]):
            created.extend(
                self._clone_subtree(
                    child,
                    wi,
                    child["sequence_num"],
                    child["name"],
                    child["iteration"] + 1,
                    child["wi_number"],
                )
            )
        return created

    def retry_item(self, wi: int, author: str = "user") -> dict:
        row = self.must_get(wi)
        if row["status"] not in (STATUS_ASN, STATUS_WRK):
            raise WbsError(f"Error: {format_wi(wi)} is {row['status']}; nothing to retry.")
        with self.db.transaction():
            self.db.conn.execute(
                "UPDATE work_items SET status = 'ASN', attention = NULL, last_error = NULL, "
                "updated_at = ? WHERE wi_number = ?",
                (now(), wi),
            )
            lane = _lane_of(row)
            if lane:
                session = self.get_lane_session(row["parent_wi"], lane)
                if session and session["state"] in ("stalled", "stopped"):
                    self.set_lane_session_state(
                        row["parent_wi"], lane, "idle", current_wi=None, nudges=0
                    )
            self.add_note(wi, author, "system", "retried: back to pending")
            self._bump()
            self.add_event(wi, None, "retry", None)
        return {"wi_number": wi, "status": STATUS_ASN}

    def set_attention(self, wi: int, attention: str | None, error: str | None = None) -> None:
        with self.db.transaction():
            self.db.conn.execute(
                "UPDATE work_items SET attention = ?, last_error = ?, updated_at = ? "
                "WHERE wi_number = ?",
                (attention, error, now(), wi),
            )
            self._bump()

    def delete_subtree(self, wi: int, author: str = "user") -> int:
        rows = self.subtree(wi, MAX_DEPTH)
        flat: list[dict] = []

        def walk(node: dict) -> None:
            flat.append(node)
            for child in node.get("children", []):
                walk(child)

        walk(rows)
        # Anything not currently executing may be deleted -- including
        # completed (CLS) items, which is what a finished tree needs for
        # clean-up. Only an atomic item with a run in flight is refused; a
        # grouping node is "WRK" merely because one of its descendants is.
        running = [r for r in flat if r["status"] == STATUS_WRK and not r.get("children")]
        if running:
            raise WbsError(
                f"Error: {format_wi(running[0]['wi_number'])} is still running; "
                "cancel it (or wait for it to finish) first."
            )
        parent = self.must_get(wi)["parent_wi"]
        deleted = [r["wi_number"] for r in flat]
        with self.db.transaction():
            # ``iteration_of`` has no ON DELETE action, so drop the copies'
            # back-references before the originals disappear.
            self.db.conn.executemany(
                "UPDATE work_items SET iteration_of = NULL, updated_at = ? WHERE iteration_of = ?",
                [(now(), n) for n in deleted],
            )
            self.db.conn.execute("DELETE FROM work_items WHERE wi_number = ?", (wi,))
            self.db.conn.executemany(
                "DELETE FROM wi_lane_sessions WHERE owner_wi = ?",
                [(n,) for n in deleted],
            )
            self._settle(parent)
            self._bump()
            self.add_event(wi, None, "delete", {"deleted": deleted})
        return len(flat)

    def clear_attention(self, wi: int) -> None:
        with self.db.transaction():
            self.db.conn.execute(
                "UPDATE work_items SET attention = NULL, last_error = NULL, updated_at = ? "
                "WHERE wi_number = ?",
                (now(), wi),
            )
            self._bump()

    # ------------------------------------------------------------------
    # maintenance used by reconcile
    # ------------------------------------------------------------------
    def fix_dangling_projects(self) -> list[int]:
        """Clear project ids whose project is gone; return the affected WIs."""
        known = {p.get("id") for p in self.projects()}
        rows = self._rows()
        fixed: list[int] = []
        with self.db.transaction():
            for row in rows:
                pid = row.get("project_id")
                if pid and pid not in known:
                    self.db.conn.execute(
                        "UPDATE work_items SET project_id = NULL, updated_at = ? WHERE wi_number = ?",
                        (now(), row["wi_number"]),
                    )
                    self.add_note(
                        row["wi_number"], "scheduler", "system", "project deleted, moved to no project"
                    )
                    fixed.append(row["wi_number"])
            if fixed:
                self._bump()
        return fixed
