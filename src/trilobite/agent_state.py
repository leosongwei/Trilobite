"""The session's persisted configuration and workspace access grants.

Everything in ``session.json`` that says *where this session may work and how*
lives here: the project it belongs to (and that project's secondary
directories), the per-session directory grants the user approved, the global
``allowed_dirs`` from the config, and the ``use_bwrap`` sandbox switch. The
same file carries the mutable session metadata -- auto-title and the token
count -- so those helpers live here too.

The agent owns propagation to its subagents (a grant is pushed down the tree
by :class:`~src.trilobite.agent.Agent`); this object only canonicalizes,
stores and persists. See ``doc/product/file_access.md`` and
``doc/product/projects.md``.
"""

from __future__ import annotations

import json
from pathlib import Path

from src.trilobite.file_access import normalize_dir, normalize_dirs
from src.trilobite.jsonio import write_json_atomic
from src.trilobite.projects import get_project, project_additional_dirs


class SessionState:
    """``session.json`` plus the effective directory grants of one session."""

    def __init__(
        self,
        session_dir: Path,
        working_dir: Path,
        config: dict,
        *,
        use_bwrap: bool = True,
    ):
        self.session_dir = session_dir
        self.working_dir = working_dir
        self.config = config
        #: Session grants the user approved (persisted in session.json).
        self.additional_dirs: list[Path] = []
        #: Config ``allowed_dirs``: granted to every session, never persisted
        #: per session, never revocable from the UI. Relative entries resolve
        #: against this session's working dir.
        self.global_dirs: list[Path] = normalize_dirs(
            config.get("allowed_dirs", []) or [], working_dir
        )
        #: Project the session belongs to (name) and its secondary dirs.
        self.project_name: str | None = None
        self.project_dirs: list[Path] = []
        #: Session sandbox switch (persisted): bash and the file tools run in
        #: a sandboxed worker. Sessions written before the switch existed
        #: default to on.
        self.use_bwrap = bool(use_bwrap)
        self.load_project()

    # ── directory grants ────────────────────────────────────────────────

    @property
    def all_dirs(self) -> list[Path]:
        """Effective grants: global config dirs, project secondary dirs, session dirs."""
        out = list(self.global_dirs)
        for d in self.project_dirs:
            if d not in out:
                out.append(d)
        for d in self.additional_dirs:
            if d not in out:
                out.append(d)
        return out

    def set_additional_dirs(self, dirs: list[str]) -> None:
        """Replace the session grants, canonicalized and deduped.

        Grants are normalized (``~`` expanded, symlinks resolved, relative
        paths against the working dir) so the same directory can never be
        listed twice under different spellings.
        """
        new: list[Path] = []
        for d in dirs:
            resolved = normalize_dir(d, self.working_dir)
            if resolved not in new:
                new.append(resolved)
        self.additional_dirs = new

    def add_dir(self, path: str) -> None:
        """Grant one more directory and persist it."""
        self.set_additional_dirs([str(d) for d in self.additional_dirs] + [path])
        self.persist_additional_dirs()

    def set_project_dirs(self, dirs: list[str]) -> None:
        """Replace the project's secondary-directory grants, canonicalized."""
        self.project_dirs = normalize_dirs(dirs, self.working_dir)

    # ── project ─────────────────────────────────────────────────────────

    def project_id(self) -> str | None:
        """The project this session belongs to, read fresh from ``session.json``.

        Read on demand rather than cached: the user can move a session into a
        project while a run is in flight, and the next ``wbs create`` should
        follow.
        """
        session_json = self.session_dir / "session.json"
        try:
            return json.loads(session_json.read_text()).get("project_id")
        except Exception:
            return None

    def load_project(self) -> None:
        """Load the session's project name and secondary dirs from projects.json."""
        self.project_name = None
        self.project_dirs = []
        project = get_project(self.session_dir.parent, self.project_id())
        if project is None:
            return
        self.project_name = project.get("name")
        self.project_dirs = project_additional_dirs(project)

    # ── session.json fields ─────────────────────────────────────────────

    def update(self, updates: dict) -> None:
        """Update fields in session.json (no-op when the file does not exist)."""
        session_json = self.session_dir / "session.json"
        if session_json.exists():
            try:
                info = json.loads(session_json.read_text())
                info.update(updates)
                write_json_atomic(session_json, info)
            except Exception:
                pass

    def persist_additional_dirs(self) -> None:
        """Write the session grants back to session.json."""
        self.update({"additional_dirs": [str(d) for d in self.additional_dirs]})

    def persist_use_bwrap(self) -> None:
        """Write the sandbox switch back to session.json."""
        self.update({"use_bwrap": self.use_bwrap})

    def persist_token_count(self, token_count: int) -> None:
        """Write the token count back to session.json."""
        self.update({"token_count": token_count})

    @staticmethod
    def restore_token_count(info: dict) -> int:
        """The token count persisted in session.json (``info`` is its dict).

        Called on cold load so the token bar reflects the real context length
        instead of 0 until the next API response reports fresh usage. The
        persisted value is the real usage of the last request, which is exactly
        what compaction compares against its threshold.
        """
        return int(info.get("token_count") or 0)

    def auto_title(self, message: str) -> None:
        """Auto-name the session from the first user message.

        Takes the first 50 characters of the message (whitespace collapsed to
        single spaces) as the session ``name``. Skipped once a title has been
        set -- whether by this auto-naming or by a manual rename -- so re-runs
        (e.g. reverting back to the first message) and user-chosen names are
        preserved. The ``titled`` flag in session.json records this.
        """
        session_json = self.session_dir / "session.json"
        if not session_json.exists():
            return
        try:
            info = json.loads(session_json.read_text())
        except Exception:
            return
        if info.get("titled"):
            return
        title = " ".join(message.split())[:50]
        if not title:
            return
        info["name"] = title
        info["titled"] = True
        write_json_atomic(session_json, info)
