"""Behavioral tests for ``src/trilobite/wbs_scheduler.py``."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.trilobite.wbs_db import open_database
from src.trilobite.wbs_scheduler import WorkItemScheduler
from src.trilobite.wbs_store import STATUS_ASN, STATUS_WRK, WorkItemStore, format_wi


class _FakeLaneAgent:
    """Minimal lane session double recording starts and running state."""

    def __init__(self, working_dir: Path, session_dir: Path):
        self.working_dir = working_dir
        self.session_dir = session_dir
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.running = False
        self.current_wi: int | None = None
        self.started: list[str] = []

    def is_running(self) -> bool:
        return self.running

    def set_wbs_current_wi(self, wi: int | None) -> None:
        self.current_wi = wi

    async def start(self, message: str) -> None:
        self.running = True
        self.started.append(message)


@pytest.fixture
def wbs_env(tmp_path, config):
    db, _ = open_database(tmp_path / "wbs.db")
    store = WorkItemStore(db, list_projects=lambda: [])
    agents: dict[str, _FakeLaneAgent] = {}
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    def _unexpected_create(**kwargs):
        raise AssertionError("lane session should already exist")

    scheduler = WorkItemScheduler(
        store=store,
        sessions_dir=sessions_dir,
        config=config,
        get_agent=agents.__getitem__,
        create_session=_unexpected_create,
    )
    yield store, scheduler, agents, tmp_path
    db.close()


def _dispatch_reserved(store: WorkItemStore, work_dir: Path, session_id: str) -> int:
    """Create the exact crash-window state left by ``dispatch_begin``."""
    store.create_tree(
        [{"name": "implement parser", "role": "dev", "lane": "aaa"}],
        work_dir=str(work_dir),
    )
    wi = store.children_of(None)[0]["wi_number"]
    store.dispatch_begin(wi, session_id)
    return wi


class TestWorkItemScheduler:
    async def test_assigned_lane_with_idle_session_requeues_wi(self, wbs_env):
        store, scheduler, agents, work_dir = wbs_env
        wi = _dispatch_reserved(store, work_dir, "sess_lane")
        agents["sess_lane"] = _FakeLaneAgent(work_dir, work_dir / "s1")
        assert store.get(wi)["status"] == STATUS_WRK
        assert store.ready_items() == []

        await scheduler.reconcile()

        lane_row = store.get_lane_session(None, "aaa")
        assert lane_row["state"] == "idle"
        assert lane_row["current_wi"] is None
        assert store.get(wi)["status"] == STATUS_ASN
        assert store.get(wi)["attention"] is None
        assert [r["wi_number"] for r in store.ready_items()] == [wi]
        assert agents["sess_lane"].started == []

        # Reconciling again is a no-op on the now-idle lane.
        await scheduler.reconcile()
        assert store.get_lane_session(None, "aaa")["state"] == "idle"

    async def test_reconciled_crash_window_is_redispatched_by_run_once(self, wbs_env):
        store, scheduler, agents, work_dir = wbs_env
        wi = _dispatch_reserved(store, work_dir, "sess_lane")
        agent = _FakeLaneAgent(work_dir, work_dir / "s1")
        agents["sess_lane"] = agent

        await scheduler.run_once()

        assert len(agent.started) == 1
        assert format_wi(wi) in agent.started[0]
        assert store.get(wi)["status"] == STATUS_WRK
        lane_row = store.get_lane_session(None, "aaa")
        assert lane_row["state"] == "running"
        assert lane_row["current_wi"] == wi
