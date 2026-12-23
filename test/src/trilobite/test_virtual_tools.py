"""Tests for ``src/trilobite/virtual_tools.py``."""

from __future__ import annotations

import pytest

from helpers import FakeTimerService
from src.trilobite.sandbox import session_tmp_dir
from src.trilobite.tool_call import SLEEP_UNTIL_DEF, TASK_TOOL_DEF, WBS_TOOL_DEF
from src.trilobite.virtual_tools import SleepUntilTool, TaskTool, VirtualTool, WbsTool


class TestVirtualTool:
    def test_is_abstract(self):
        with pytest.raises(TypeError):
            VirtualTool()

    def test_subclass_must_implement_both_hooks(self):
        class _OnlyDefinition(VirtualTool):
            name = "half"

            def definition(self) -> dict:
                return {}

        with pytest.raises(TypeError):
            _OnlyDefinition()


class TestTaskTool:
    def test_name_and_definition(self):
        tool = TaskTool()
        assert tool.name == "task"
        assert tool.definition() == TASK_TOOL_DEF

    async def test_reports_an_error_without_a_spawner(self, make_agent):
        agent = make_agent(subagent_type="explore", description="scan")
        result = await TaskTool().execute(agent, {"tasks": []})
        assert "not available in this session" in result["result"]

    async def test_delegates_to_the_spawner(self, make_agent):
        agent = make_agent()
        seen: list[dict] = []

        async def _run_task_batch(args):
            seen.append(args)
            return {"result": "<task_result>ok</task_result>"}

        agent.spawner.run_task_batch = _run_task_batch  # type: ignore[method-assign]
        args = {"tasks": [{"description": "d", "subagent_type": "explore", "prompt": "p"}]}
        result = await TaskTool().execute(agent, args)
        assert seen == [args]
        assert result["result"].startswith("<task_result>")


class TestSleepUntilTool:
    def test_name_and_definition(self):
        tool = SleepUntilTool()
        assert tool.name == "sleep_until"
        assert tool.definition() == SLEEP_UNTIL_DEF

    async def test_suspends_through_the_sleep_controller(self, make_agent):
        timer = FakeTimerService()
        agent = make_agent(timer_service=timer)
        result = await SleepUntilTool().execute(agent, {"until": "+30m"})
        assert result == {"sleeping": True}
        assert agent.sleep.until == timer.registered[agent.name]

    async def test_reports_the_controller_error(self, make_agent):
        agent = make_agent()  # no timer service at all
        result = await SleepUntilTool().execute(agent, {"until": "+30m"})
        assert "only available for server sessions" in result["result"]


class TestWbsTool:
    def test_name_and_definition(self):
        tool = WbsTool()
        assert tool.name == "wbs"
        assert tool.definition() == WBS_TOOL_DEF

    async def test_reports_an_error_without_a_wbs_service(self, make_agent):
        agent = make_agent()
        result = await WbsTool().execute(agent, {"cmd": "help"})
        assert "only available in server sessions" in result["result"]

    async def test_builds_the_tool_context_from_the_agent(self, make_agent, monkeypatch):
        from src.trilobite import wbs_tools

        captured: dict = {}

        def _dispatch_json(ctx, raw_arguments):
            captured["ctx"] = ctx
            captured["args"] = raw_arguments
            return {"result": "ok"}

        monkeypatch.setattr(wbs_tools, "dispatch_json", _dispatch_json)

        class _Service:
            store = "THE-STORE"

            def on_wi_closed(self, wi):
                pass

        agent = make_agent(wbs_role="coder", wbs_lane="aaa", wbs_owner_wi=7)
        agent.wbs_service = _Service()
        agent.set_wbs_current_wi(42)

        result = await WbsTool().execute(agent, {"cmd": "help"})
        ctx = captured["ctx"]
        assert result == {"result": "ok"}
        assert captured["args"] == {"cmd": "help"}
        assert ctx.store == "THE-STORE"
        assert ctx.kind == "wbs"  # the lane session's view of the wbs tool
        assert ctx.author == agent.name
        assert ctx.lane == "aaa"
        assert ctx.role == "coder"
        assert ctx.owner_wi == 7
        assert ctx.current_wi == 42
        assert ctx.tmp_dir == session_tmp_dir(agent.session_dir)
        assert ctx.on_wi_closed is not None

    async def test_a_primary_session_is_seen_as_main(self, make_agent, monkeypatch):
        from src.trilobite import wbs_tools

        captured: dict = {}

        def _dispatch_json(ctx, raw_arguments):
            captured["ctx"] = ctx
            return {"result": "ok"}

        monkeypatch.setattr(wbs_tools, "dispatch_json", _dispatch_json)

        class _Service:
            store = "THE-STORE"

            def on_wi_closed(self, wi):
                pass

        agent = make_agent(wbs_service=_Service())
        await WbsTool().execute(agent, {"cmd": "help"})
        assert captured["ctx"].kind == "main"
        assert captured["ctx"].role is None
        assert captured["ctx"].lane is None
