"""Behavioral tests for ``src/trilobite/agent_subagent.py``."""

from __future__ import annotations

import asyncio

import pytest

from helpers import (
    drain,
    event_types,
    first_event,
    run_and_collect,
    tool_names,
    wait_for_idle,
)
from src.trilobite.agent_subagent import SUBAGENT_PERMISSIONS, SubagentAgent
from src.trilobite.permission import (
    ExploreSubagentPermission,
    GeneralSubagentPermission,
)
from src.trilobite.prompts import subagent_system_prompt


def child(make_agent, **kwargs):
    kwargs.setdefault("subagent_type", "explore")
    kwargs.setdefault("description", "scan the repo")
    return make_agent(**kwargs)


class TestSubagentAgent:
    def test_identity_and_kind_facts(self, make_agent):
        agent = child(make_agent)
        assert isinstance(agent, SubagentAgent)
        assert agent.kind == "subagent"
        assert agent.is_auto_session is True  # subagents burn a quota slot
        assert agent.subagent_type == "explore"
        assert agent.description == "scan the repo"
        assert agent.is_sealed() is False  # sealed only once the run is over

    def test_explore_role_is_read_only(self, make_agent):
        agent = child(make_agent, subagent_type="explore")
        assert isinstance(agent.permission, ExploreSubagentPermission)
        assert tool_names(agent) == {"read", "glob", "grep", "bash", "skill"}
        assert subagent_system_prompt("explore") in agent.system_prompt

    def test_general_role_may_edit(self, make_agent):
        agent = child(make_agent, subagent_type="general")
        assert isinstance(agent.permission, GeneralSubagentPermission)
        assert tool_names(agent) == {
            "read", "glob", "grep", "edit", "write", "bash", "skill",
        }
        assert subagent_system_prompt("general") in agent.system_prompt

    def test_offers_no_virtual_tools(self, make_agent):
        agent = child(make_agent)
        assert agent.virtual_tools() == []
        assert agent.spawner is None

    def test_unknown_role_is_rejected(self, make_agent):
        with pytest.raises(ValueError):
            make_agent(subagent_type="planner")
        assert set(SUBAGENT_PERMISSIONS) == {"explore", "general"}

    def test_legacy_group_role_loads_with_read_only_policy(self, make_agent):
        agent = child(make_agent, subagent_type="group", sealed=True)
        assert isinstance(agent.permission, ExploreSubagentPermission)
        assert agent.subagent_type == "group"
        assert agent.is_sealed() is True

    async def test_run_end_seals_the_session(self, make_agent, llm):
        agent = child(make_agent)
        assert agent.is_sealed() is False
        llm.text("found it")
        events = await run_and_collect(agent, "look around")
        assert event_types(events)[-1] == "done"
        assert agent.is_sealed() is True

    async def test_run_as_subagent_announces_the_initial_prompt(self, make_agent, llm):
        agent = child(make_agent, initial_prompt="list every file")
        agent.add_user_message("list every file")
        llm.text("there are three files")

        queue, _ = await agent.attach_subscriber()
        await agent.run_as_subagent()
        await wait_for_idle(agent)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        first = first_event(events, "user")
        assert first["text"] == "list every file"
        assert first["user_seq"] == 0
        assert agent.is_sealed() is True

    async def test_permission_request_is_broadcast_through_the_parent(
        self, make_agent, llm
    ):
        parent = make_agent()
        seen: list[tuple] = []

        async def _record(child_agent, path, tool, message):
            seen.append((child_agent.name, path, tool, message))

        parent._broadcast_subagent_permission = _record  # type: ignore[method-assign]
        agent = child(make_agent, parent=parent)

        task = asyncio.create_task(agent.ask_permission("/data", "read", "need access"))
        await asyncio.sleep(0)
        agent.resolve_permission(True)
        assert await task is True
        assert seen == [(agent.name, "/data", "read", "need access")]

    async def test_workspace_change_goes_to_the_parents_children(
        self, make_agent, llm
    ):
        parent = make_agent()
        relayed: list[dict] = []

        async def _record(event):
            relayed.append(event)

        parent.broadcast_to_children = _record  # type: ignore[method-assign]
        agent = child(make_agent, parent=parent)

        await agent.emit_fs_changed("write")
        assert relayed == [
            {"type": "fs_changed", "session": agent.name, "tool": "write"}
        ]

    async def test_snapshot_marks_the_session_as_a_subagent(self, make_agent):
        agent = child(make_agent, subagent_type="general", description="refactor")
        queue, snapshot = await agent.attach_subscriber()
        agent.detach_subscriber(queue)
        assert snapshot["kind"] == "subagent"
        assert snapshot["is_subagent"] is True
        assert snapshot["subagent_type"] == "general"
        assert snapshot["description"] == "refactor"
