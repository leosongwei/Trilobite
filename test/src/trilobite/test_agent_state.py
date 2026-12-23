"""Tests for ``src/trilobite/agent_state.py``."""

from __future__ import annotations

import json
from pathlib import Path

from src.trilobite.agent_state import SessionState
from src.trilobite.projects import create_project


def _state(tmp_path, config=None, *, use_bwrap=True) -> SessionState:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    session_dir = tmp_path / "sessions" / "ses_x"
    session_dir.mkdir(parents=True, exist_ok=True)
    return SessionState(session_dir, work, config or {"allowed_dirs": []}, use_bwrap=use_bwrap)


def _session_json(state: SessionState, info: dict) -> None:
    (state.session_dir / "session.json").write_text(json.dumps(info), encoding="utf-8")


class TestSessionState:
    def test_global_dirs_come_from_the_config(self, tmp_path):
        state = _state(tmp_path, {"allowed_dirs": ["../shared", "/abs/dir"]})
        assert len(state.global_dirs) == 2
        # a relative entry resolves against the session's working directory
        assert state.global_dirs[0] == (tmp_path / "shared").resolve()
        assert state.global_dirs[1] == Path("/abs/dir").resolve()

    def test_all_dirs_merges_global_project_and_session_grants(self, tmp_path):
        state = _state(tmp_path, {"allowed_dirs": ["g"]})
        state.set_project_dirs(["p"])
        state.set_additional_dirs(["s"])
        assert state.all_dirs == [
            (tmp_path / "work" / "g").resolve(),
            (tmp_path / "work" / "p").resolve(),
            (tmp_path / "work" / "s").resolve(),
        ]

    def test_added_dirs_are_deduped(self, tmp_path):
        state = _state(tmp_path)
        state.set_additional_dirs(["a", "./a", "b"])
        assert len(state.additional_dirs) == 2

    def test_add_dir_persists_to_session_json(self, tmp_path):
        state = _state(tmp_path)
        _session_json(state, {"name": "ses_x", "additional_dirs": []})
        state.add_dir("../granted")
        info = json.loads((state.session_dir / "session.json").read_text())
        assert info["additional_dirs"] == [str((tmp_path / "granted").resolve())]

    def test_use_bwrap_persists(self, tmp_path):
        state = _state(tmp_path, use_bwrap=True)
        _session_json(state, {"name": "ses_x"})
        state.use_bwrap = False
        state.persist_use_bwrap()
        info = json.loads((state.session_dir / "session.json").read_text())
        assert info["use_bwrap"] is False

    def test_update_is_a_no_op_without_session_json(self, tmp_path):
        state = _state(tmp_path)
        state.update({"name": "never written"})  # must not raise nor create the file
        assert not (state.session_dir / "session.json").exists()

    def test_token_count_round_trip(self, tmp_path):
        state = _state(tmp_path)
        _session_json(state, {"name": "ses_x"})
        state.persist_token_count(1234)
        info = json.loads((state.session_dir / "session.json").read_text())
        assert info["token_count"] == 1234
        assert SessionState.restore_token_count(info) == 1234
        assert SessionState.restore_token_count({}) == 0

    def test_project_is_loaded_from_projects_json(self, tmp_path):
        sessions = tmp_path / "sessions"
        sessions.mkdir(exist_ok=True)
        project = create_project(sessions, "proj", str(tmp_path / "work"))
        project["additional_dirs"] = ["../shared"]
        (sessions / "projects.json").write_text(
            json.dumps({"version": 1, "projects": [project]}), encoding="utf-8"
        )
        work = tmp_path / "work"
        work.mkdir(exist_ok=True)
        session_dir = sessions / "ses_x"
        session_dir.mkdir(exist_ok=True)
        (session_dir / "session.json").write_text(
            json.dumps({"project_id": project["id"]}), encoding="utf-8"
        )

        state = SessionState(session_dir, work, {"allowed_dirs": []})
        assert state.project_id() == project["id"]
        assert state.project_name == "proj"
        assert state.project_dirs == [(tmp_path / "shared").resolve()]

    def test_project_id_is_read_fresh_each_time(self, tmp_path):
        state = _state(tmp_path)
        assert state.project_id() is None
        _session_json(state, {"project_id": "p1"})
        assert state.project_id() == "p1"

    def test_auto_title_names_the_session_once(self, tmp_path):
        state = _state(tmp_path)
        _session_json(state, {"name": "ses_x"})
        state.auto_title("  First   question\nabout things ")
        info = json.loads((state.session_dir / "session.json").read_text())
        assert info["name"] == "First question about things"
        assert info["titled"] is True

        # an already-titled session keeps its name
        state.auto_title("a later message")
        info = json.loads((state.session_dir / "session.json").read_text())
        assert info["name"] == "First question about things"

    def test_auto_title_truncates_to_fifty_characters(self, tmp_path):
        state = _state(tmp_path)
        _session_json(state, {"name": "ses_x"})
        state.auto_title("x" * 80)
        info = json.loads((state.session_dir / "session.json").read_text())
        assert len(info["name"]) == 50

    def test_auto_title_skips_missing_session_json(self, tmp_path):
        state = _state(tmp_path)
        state.auto_title("hello")  # must not raise nor create the file
        assert not (state.session_dir / "session.json").exists()
