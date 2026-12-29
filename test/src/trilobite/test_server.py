"""Behavioral tests for ``src/trilobite/server.py`` session/project endpoints."""

from __future__ import annotations

import functools
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fastapi.staticfiles
import httpx
import pytest
from fastapi.staticfiles import StaticFiles as _StaticFiles

from helpers import png_data_url, users_of
from src.trilobite.agent import Agent
from src.trilobite.agent_primary import PrimaryAgent
from src.trilobite.agent_subagent import SubagentAgent
from src.trilobite.agent_wbs import WbsAgent
from src.trilobite.config import AUTH_COOKIE
from src.trilobite.jsonio import write_json_atomic
from src.trilobite.messages import ModelMessage
from src.trilobite.permission import (
    ExploreSubagentPermission,
    PrimaryPermission,
    WbsAgentPermission,
)

# ``server`` mounts the built frontend at import time; let tests import it in a
# checkout where ``npm run build`` has not produced ``static/`` yet.
_orig_static_files = fastapi.staticfiles.StaticFiles
fastapi.staticfiles.StaticFiles = functools.partial(_StaticFiles, check_dir=False)
try:
    from src.trilobite import server
finally:
    fastapi.staticfiles.StaticFiles = _orig_static_files

# ``llm`` replaces ``httpx.AsyncClient`` with FakeLLM's factory; keep the real
# class so the test HTTP client can still talk to FastAPI over ASGI.
_RealAsyncClient = httpx.AsyncClient


# ── module-global seams ───────────────────────────────────────────────────


@pytest.fixture
def server_state(monkeypatch: pytest.MonkeyPatch, tmp_path, config, llm):
    """Isolate server globals (sessions dir, agent registry, config, auth)."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    live_agents: dict[str, Agent] = {}
    created: list[Agent] = []
    monkeypatch.setattr(server, "agents", live_agents)
    monkeypatch.setattr(server, "config", config)
    monkeypatch.setattr(server, "auth_token", "test-token")
    monkeypatch.setattr(server, "timer_service", None)
    return SimpleNamespace(
        sessions_dir=server.get_sessions_dir(),
        agents=live_agents,
        created=created,
        config=config,
    )


@pytest.fixture
async def client(server_state):
    async with _RealAsyncClient(
        transport=httpx.ASGITransport(app=server.app),
        base_url="http://test",
        cookies={AUTH_COOKIE: "test-token"},
    ) as http_client:
        yield http_client
    for agent in dict.fromkeys(
        [*server_state.created, *server_state.agents.values()]
    ):
        await agent.aclose()


def _track(server_state, agent: Agent) -> Agent:
    server_state.created.append(agent)
    return agent


def _mark_running(agent: Agent) -> None:
    """Seam: put a session in the "run in flight" state (steering path)."""
    agent._broker.set_running(True)


async def _create_session(
    server_state, name: str, work: Path, **kwargs: Any
) -> tuple[str, Agent]:
    session_id, agent = server.create_session_internal(
        name, work, session_id=name, **kwargs
    )
    return session_id, _track(server_state, agent)


def _build_agent(server_state, work: Path, session_id: str, **kwargs: Any) -> Agent:
    session_dir = server_state.sessions_dir / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    agent = server.create_agent(
        name=session_id,
        working_dir=str(work),
        session_dir=session_dir,
        config=server_state.config,
        session_id=session_id,
        use_bwrap=False,
        **kwargs,
    )
    server_state.agents[session_id] = agent
    return _track(server_state, agent)


# ── module functions ──────────────────────────────────────────────────────


class TestCreateAgent:
    def test_builds_subclass_by_session_kind(self, server_state, tmp_path):
        work = tmp_path / "work"
        work.mkdir()
        timer = object()

        primary = _build_agent(
            server_state, work, "s_main", timer_service=timer
        )
        wbs = _build_agent(
            server_state,
            work,
            "s_wbs",
            wbs_role="dev",
            timer_service=timer,
        )
        sub = _build_agent(
            server_state, work, "s_sub", subagent_type="explore", timer_service=timer
        )

        assert isinstance(primary, PrimaryAgent)
        assert primary.kind == "main"
        assert primary.timer_service is timer
        assert isinstance(primary.permission, PrimaryPermission)

        assert isinstance(wbs, WbsAgent)
        assert wbs.kind == "wbs"
        assert wbs.timer_service is None
        assert isinstance(wbs.permission, WbsAgentPermission)

        assert isinstance(sub, SubagentAgent)
        assert sub.kind == "subagent"
        assert sub.timer_service is None
        assert isinstance(sub.permission, ExploreSubagentPermission)


class TestGetOrCreateAgent:
    async def test_cold_restores_each_session_kind_over_http(
        self, client, server_state, tmp_path
    ):
        work = tmp_path / "work"
        work.mkdir()
        main_id, main_agent = await _create_session(server_state, "main", work)
        _, wbs_agent = await _create_session(
            server_state, "wbs", work, wbs_role="dev"
        )
        child = main_agent.spawner.create_child("explore", "scan", "look around")
        _track(server_state, child)
        ids = [main_id, wbs_agent.name, child.name]

        server_state.agents.clear()

        for session_id in ids:
            resp = await client.get(
                f"/api/sessions/{session_id}/fs/list", params={"path": "."}
            )
            assert resp.status_code == 200

        assert isinstance(server_state.agents[main_id], PrimaryAgent)
        assert isinstance(server_state.agents[wbs_agent.name], WbsAgent)
        restored_sub = server_state.agents[child.name]
        assert isinstance(restored_sub, SubagentAgent)
        assert restored_sub.is_sealed() is True

        for session_id in ids:
            resp = await client.get(f"/api/sessions/{session_id}/info")
            assert resp.status_code == 200
            assert resp.json()["model"] == "test-model"


    async def test_cold_restores_legacy_group_member_as_sealed(
        self, client, server_state, tmp_path
    ):
        work = tmp_path / "work"
        work.mkdir()
        session_id = "legacy_group_member"
        session_dir = server_state.sessions_dir / session_id
        session_dir.mkdir(parents=True)
        write_json_atomic(session_dir / "session.json", {
            "name": session_id,
            "working_dir": str(work),
            "subagent_type": "group",
            "description": "old group member",
            "depth": 1,
            "model": "test-model",
            "use_bwrap": False,
            "created_at": 1.0,
        })

        resp = await client.get(
            f"/api/sessions/{session_id}/fs/list", params={"path": "."}
        )
        assert resp.status_code == 200

        agent = server_state.agents[session_id]
        assert isinstance(agent, SubagentAgent)
        assert agent.is_sealed() is True
        assert agent.subagent_type == "group"
        assert isinstance(agent.permission, ExploreSubagentPermission)

        info = await client.get(f"/api/sessions/{session_id}/info")
        assert info.status_code == 200

        msg = await client.post(
            f"/api/sessions/{session_id}/message", json={"message": "hi"}
        )
        assert msg.status_code == 409
        sessions = await client.get("/api/sessions")
        assert session_id not in [s["id"] for s in sessions.json()]


class TestUpdateProject:
    async def test_additional_dirs_sync_live_members_only(
        self, client, server_state, tmp_path
    ):
        work = tmp_path / "work"
        work.mkdir()
        d1 = tmp_path / "extra_one"
        d2 = tmp_path / "extra_two"
        d1.mkdir()
        d2.mkdir()

        created_project = await client.post(
            "/api/projects",
            json={"name": "demo", "working_dir": str(work)},
        )
        assert created_project.status_code == 200
        project_id = created_project.json()["id"]

        other_id, other = await _create_session(server_state, "other", work)
        member_id, member = await _create_session(
            server_state, "member", work, project_id=project_id
        )
        _, wbs_member = await _create_session(
            server_state,
            "wbs_member",
            work,
            project_id=project_id,
            wbs_role="dev",
        )
        sub_member = member.spawner.create_child("explore", "scan", "look around")
        _track(server_state, sub_member)

        # Unrelated session sits first in the registry: every entry in
        # ``agents`` is inspected, so all of them must support the lookup.
        reordered = {other_id: other, member_id: member}
        reordered.update(server_state.agents)
        server_state.agents.clear()
        server_state.agents.update(reordered)

        resp = await client.put(
            f"/api/projects/{project_id}",
            json={"additional_dirs": [str(d1)]},
        )
        assert resp.status_code == 200
        expected_d1 = d1.resolve()

        for agent in (member, wbs_member, sub_member):
            assert expected_d1 in agent.state.project_dirs
            assert expected_d1 in agent.all_additional_dirs
        assert other.state.project_dirs == []

        resp = await client.put(
            f"/api/projects/{project_id}",
            json={"additional_dirs": [str(d2)]},
        )
        assert resp.status_code == 200
        expected_d2 = d2.resolve()
        for agent in (member, wbs_member, sub_member):
            assert expected_d2 in agent.state.project_dirs
            assert expected_d1 not in agent.state.project_dirs

        info = await client.get(f"/api/sessions/{member_id}/info")
        assert info.status_code == 200
        assert info.json()["project_dirs"] == [str(expected_d2)]

        renamed = await client.put(
            f"/api/projects/{project_id}", json={"name": "renamed"}
        )
        assert renamed.status_code == 200
        assert renamed.json()["project"]["name"] == "renamed"
        assert member.state.project_dirs == [expected_d2]

    async def test_missing_project_returns_404(self, client):
        resp = await client.put(
            "/api/projects/does-not-exist",
            json={"additional_dirs": ["/tmp"]},
        )
        assert resp.status_code == 404


class TestFsImage:
    async def test_serves_project_picture(
        self, client, server_state, make_agent, tmp_path
    ):
        agent = make_agent(name="img_project")
        server_state.agents[agent.name] = agent
        picture = tmp_path / "work" / "docs" / "chart.png"
        picture.parent.mkdir(parents=True, exist_ok=True)
        picture.write_bytes(b"\x89PNG\r\n\x1a\nproject")

        for path in ("docs/chart.png", str(picture)):
            resp = await client.get(
                f"/api/sessions/{agent.name}/fs/image", params={"path": path}
            )
            assert resp.status_code == 200
            assert resp.content == picture.read_bytes()
            assert resp.headers["content-type"] == "image/png"

    async def test_serves_scratch_dir_picture_under_sandbox(
        self, client, server_state, make_agent, monkeypatch
    ):
        monkeypatch.setattr(server, "bwrap_available", lambda: True)
        agent = make_agent(name="img_sandbox", use_bwrap=True)
        server_state.agents[agent.name] = agent
        scratch = agent.session_dir / "tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\nscratch")

        resp = await client.get(
            f"/api/sessions/{agent.name}/fs/image", params={"path": "/tmp/chart.png"}
        )

        assert resp.status_code == 200
        assert resp.content == b"\x89PNG\r\n\x1a\nscratch"

    async def test_path_outside_workspace_returns_400(
        self, client, server_state, make_agent
    ):
        agent = make_agent(name="img_outside")
        server_state.agents[agent.name] = agent

        resp = await client.get(
            f"/api/sessions/{agent.name}/fs/image", params={"path": "/etc/hosts"}
        )

        assert resp.status_code == 400
        assert "outside workspace" in resp.json()["detail"]


class TestRevertMessage:
    async def test_sealed_subagent_revert_returns_409(
        self, client, server_state, tmp_path, llm
    ):
        work = tmp_path / "work"
        work.mkdir()
        agent = _build_agent(
            server_state,
            work,
            "sealed_sub",
            subagent_type="general",
            sealed=True,
        )
        user = agent.add_user_message("original prompt")

        resp = await client.post(
            f"/api/sessions/{agent.name}/revert",
            json={"message_id": user._id, "message": "edited"},
        )

        assert resp.status_code == 409
        assert agent.history.raw[-1].content == "original prompt"
        assert len(agent.history.raw) == 1
        assert llm.requests == []
        assert agent.is_running() is False


class TestForkSession:
    async def test_unknown_message_id_returns_400(
        self, client, server_state, tmp_path
    ):
        work = tmp_path / "work"
        work.mkdir()
        session_id, _ = await _create_session(server_state, "src", work)

        resp = await client.post(
            f"/api/sessions/{session_id}/fork",
            json={"message_id": "does-not-exist", "message": "branched"},
        )

        assert resp.status_code == 400
        assert [s for s in server_state.sessions_dir.iterdir() if s.is_dir()] == [
            server_state.sessions_dir / session_id
        ]

    async def test_non_user_message_id_returns_400(
        self, client, server_state, tmp_path
    ):
        work = tmp_path / "work"
        work.mkdir()
        session_id, agent = await _create_session(server_state, "src", work)
        model = ModelMessage(content="reply")
        agent.history.append_model(model)
        agent.history.close_model()

        resp = await client.post(
            f"/api/sessions/{session_id}/fork",
            json={"message_id": model._id, "message": "branched"},
        )
        assert resp.status_code == 400


class TestSendMessage:
    async def test_steer_saves_image_attachments(
        self, client, server_state, tmp_path
    ):
        server_state.config["models"][0]["enable_vl"] = True
        work = tmp_path / "work"
        work.mkdir()
        agent = _build_agent(server_state, work, "s_steer")
        _mark_running(agent)

        resp = await client.post(
            f"/api/sessions/{agent.name}/message",
            json={
                "message": "look here",
                "images": [
                    {
                        "mime_type": "image/png",
                        "data_url": png_data_url(),
                        "original_name": "shot.png",
                    }
                ],
            },
        )

        assert resp.status_code == 200
        assert resp.json() == {"status": "steered"}
        steer = users_of(agent)[-1]
        assert steer.content == "look here"
        assert [img.original_name for img in steer.images] == ["shot.png"]
        assert (agent.session_dir / "images" / steer.images[0].filename).exists()

    async def test_steer_drops_attachments_when_vl_is_off(
        self, client, server_state, tmp_path
    ):
        work = tmp_path / "work"
        work.mkdir()
        agent = _build_agent(server_state, work, "s_steer_novl")
        assert agent.enable_vl is False
        _mark_running(agent)

        resp = await client.post(
            f"/api/sessions/{agent.name}/message",
            json={
                "message": "look here",
                "images": [
                    {
                        "mime_type": "image/png",
                        "data_url": png_data_url(),
                        "original_name": "shot.png",
                    }
                ],
            },
        )

        assert resp.status_code == 200
        assert resp.json() == {"status": "steered"}
        assert users_of(agent)[-1].images == []
        assert not (agent.session_dir / "images").exists()
