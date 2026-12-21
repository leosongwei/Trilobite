"""Behavioral tests for ``src/trilobite/agent_primary.py``."""

from __future__ import annotations

import json

from helpers import (
    FakeTimerService,
    event_types,
    first_event,
    models_of,
    run_and_collect,
    tool_names,
    wait_for_idle,
)
from src.trilobite.agent_primary import PrimaryAgent
from src.trilobite.agent_spawn import SubagentSpawner
from src.trilobite.permission import PrimaryPermission
from src.trilobite.prompts import SYSTEM_PROMPT, WBS_TOOLS_PROMPT


class TestPrimaryAgent:
    def test_identity_and_declared_kind_facts(self, make_agent):
        agent = make_agent()
        assert isinstance(agent, PrimaryAgent)
        assert agent.kind == "main"
        assert agent.is_auto_session is False  # the main session burns no quota
        assert agent.wbs_tool_kind == "main"
        assert agent.is_sealed() is False
        assert agent.subagent_type is None

    def test_role_prompt_and_permission(self, make_agent):
        agent = make_agent()
        assert SYSTEM_PROMPT in agent.system_prompt
        assert WBS_TOOLS_PROMPT in agent.system_prompt  # the WBS discipline block
        assert isinstance(agent.permission, PrimaryPermission)

    def test_advertises_the_full_tool_set(self, make_agent):
        agent = make_agent()
        assert {
            "read", "write", "edit", "bash", "glob", "grep", "TodoList", "skill",
            "task", "sleep_until", "wbs",
        } <= tool_names(agent)

    def test_offers_task_sleep_and_wbs_virtual_tools(self, make_agent):
        agent = make_agent()
        assert {t.name for t in agent.virtual_tools()} == {"task", "sleep_until", "wbs"}

    def test_owns_the_subagent_spawner(self, make_agent):
        agent = make_agent()
        assert isinstance(agent.spawner, SubagentSpawner)

    def test_first_user_message_auto_titles_the_session(self, make_agent):
        agent = make_agent()
        (agent.session_dir / "session.json").write_text(
            json.dumps({"name": "ses_1"}), encoding="utf-8"
        )
        agent.on_first_user_message("  What   is\nthis? ")
        info = json.loads((agent.session_dir / "session.json").read_text())
        assert info["name"] == "What is this?"
        assert info["titled"] is True

    # ── sleep_until end to end (the primary session owns the timer) ───────

    async def test_sleep_until_arms_the_timer_and_ends_the_run(self, make_agent, llm):
        timer = FakeTimerService()
        agent = make_agent(timer_service=timer)
        llm.tool_calls([("sleep_until", {"until": "+5m"})])
        events = await run_and_collect(agent, "wait 5 minutes")

        types = event_types(events)
        assert "sleep_start" in types
        assert "tool_result" not in types  # the sleep result is deferred
        assert types[-1] == "done"
        assert agent.name in timer.registered
        model = models_of(agent)[-1]
        assert agent.history.tool_results_of(model) is None

    async def test_resume_from_sleep_delivers_the_deferred_result(self, make_agent, llm):
        timer = FakeTimerService()
        agent = make_agent(timer_service=timer)
        llm.tool_calls([("sleep_until", {"until": "+5m"})])
        llm.text("woke up and continued")
        await run_and_collect(agent, "wait 5 minutes")
        wake_at = timer.take(agent.name)

        queue, _ = await agent.attach_subscriber()
        await agent.resume_from_sleep(wake_at)
        await wait_for_idle(agent)
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        agent.detach_subscriber(queue)

        types = event_types(events)
        assert "sleep_end" in types and "tool_result" in types
        assert first_event(events, "tool_result")["tool"] == "sleep_until"
        assert types[-1] == "done"
        assert agent.history.raw[-1].content == "woke up and continued"
        assert "sleep_until" in json.dumps(llm.requests[1]["messages"], ensure_ascii=False)

    async def test_interrupt_sleep_delivers_aborted_result_without_a_run(
        self, make_agent, llm
    ):
        timer = FakeTimerService()
        agent = make_agent(timer_service=timer)
        llm.tool_calls([("sleep_until", {"until": "+5m"})])
        await run_and_collect(agent, "wait 5 minutes")
        wake_at = timer.take(agent.name)

        queue, _ = await agent.attach_subscriber()
        await agent.interrupt_sleep(wake_at)
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        agent.detach_subscriber(queue)

        assert "sleep_end" in event_types(events)
        assert "tool_result" in event_types(events)
        assert not agent.is_running()
        assert len(llm.requests) == 1  # no run was started

    async def test_user_message_while_sleeping_interrupts_the_suspension(
        self, make_agent, llm
    ):
        timer = FakeTimerService()
        agent = make_agent(timer_service=timer)
        llm.tool_calls([("sleep_until", {"until": "+5m"})])
        llm.text("answering now")
        await run_and_collect(agent, "wait 5 minutes")

        events = await run_and_collect(agent, "actually do something else")
        types = event_types(events)
        assert "sleep_end" in types
        assert types[-1] == "done"
        assert agent.name in timer.cancelled
        assert agent.history.raw[-1].content == "answering now"
        # the deferred sleep result was delivered ahead of the new user turn
        assert "sleep_until" in json.dumps(llm.requests[1]["messages"], ensure_ascii=False)

    # ── task end to end (the primary session spawns subagents) ────────────

    async def test_task_tool_spawns_a_child_and_aggregates_the_result(
        self, make_agent, llm
    ):
        registry: dict = {}
        agent = make_agent(registry=registry)
        llm.tool_calls([("task", {"tasks": [
            {"description": "scan files", "subagent_type": "explore", "prompt": "list files"},
        ]})])
        llm.text("child found 3 files")
        llm.text("parent finished")
        events = await run_and_collect(agent, "delegate")

        types = event_types(events)
        assert "subagents" in types
        assert "subagent_state" in types
        assert types[-1] == "done"

        child_names = [n for n in registry if n != agent.name]
        assert len(child_names) == 1
        child = registry[child_names[0]]
        assert child.kind == "subagent" and child.is_sealed()
        assert child.session_dir != agent.session_dir
        assert child.working_dir == agent.working_dir

        child_request = llm.requests[1]
        assert {
            d["function"]["name"] for d in child_request["tools"]
        } == {"read", "glob", "grep", "bash", "skill"}
        assert "list files" in json.dumps(child_request["messages"], ensure_ascii=False)

        result = first_event(events, "tool_result")
        assert "<task_result>" in result["result"]
        assert "child found 3 files" in result["result"]
        assert "child found 3 files" in json.dumps(
            llm.requests[2]["messages"], ensure_ascii=False
        )

    async def test_task_tool_refuses_nesting_at_depth_one(self, make_agent, llm):
        registry: dict = {}
        agent = make_agent(registry=registry, depth=1)
        llm.tool_calls([("task", {"tasks": [
            {"description": "too deep", "subagent_type": "explore", "prompt": "x"},
        ]})])
        llm.text("cannot delegate")
        events = await run_and_collect(agent, "delegate")

        result = first_event(events, "tool_result")
        assert "nesting limit" in result["result"]
        assert [n for n in registry if n != agent.name] == []
        assert len(llm.requests) == 2
