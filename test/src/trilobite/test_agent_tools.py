"""Tests for ``src/trilobite/agent_tools.py`` (the ``ToolRunner``)."""

from __future__ import annotations

import json

from helpers import drain, event_types, first_event
from src.trilobite.agent import Agent
from src.trilobite.agent_tools import COMPACT_BLOCK_MESSAGE, ToolRunner
from src.trilobite.messages import ModelMessage, SystemMessage, ToolCall
from src.trilobite.permission import AgentPermission
from src.trilobite.virtual_tools import VirtualTool


class _AllowAll(AgentPermission):
    """Test policy: every tool name is allowed (no role restriction)."""

    def intercept(self, tool_name: str) -> str | None:
        return None


class _RecordingTool(VirtualTool):
    """A virtual tool that records its calls and returns a scripted result."""

    def __init__(self, name: str = "echo", result: dict | None = None):
        self.name = name
        self.calls: list[dict] = []
        self._result = result if result is not None else {"result": "echoed"}

    def definition(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "parameters": {}}}

    async def execute(self, agent: Agent, args: dict) -> dict:
        self.calls.append(args)
        return dict(self._result)


class _VirtualAgent(Agent):
    """Stub session offering the virtual tools the test hands it."""

    def __init__(self, *args, virtual: tuple[VirtualTool, ...] = (), **kwargs):
        self._virtual = tuple(virtual)
        super().__init__(*args, **kwargs)

    def build_role_prompt(self) -> str:
        return "stub role prompt"

    def create_permission(self) -> AgentPermission:
        return _AllowAll()

    def virtual_tools(self) -> list[VirtualTool]:
        return list(self._virtual)


def _agent(make_agent, **kwargs):
    return make_agent(agent_class=_VirtualAgent, **kwargs)


def _model_with(agent, *calls: tuple[str, dict]) -> ModelMessage:
    """Append a model message carrying the given tool calls."""
    if not agent.history.raw:
        agent.history.append(SystemMessage("sys"))
    model = ModelMessage()
    agent.history.append_model(model)
    for i, (name, args) in enumerate(calls):
        model.tool_calls.append(
            ToolCall(id=f"call_{i}", name=name, arguments=json.dumps(args))
        )
    return model


class TestToolRunner:
    def test_virtual_table_is_built_from_the_agent(self, make_agent):
        tool = _RecordingTool()
        runner = _agent(make_agent, virtual=(tool,)).tool_runner
        assert isinstance(runner, ToolRunner)
        assert set(runner._virtual) == {"echo"}

    async def test_real_tool_result_is_recorded_and_announced(self, make_agent, llm):
        agent = _agent(make_agent)
        model = _model_with(agent, ("write", {"filename": "note.txt", "content": "hi\n"}))
        queue, _ = await agent.attach_subscriber()
        outcome = await agent.tool_runner.run_batch(model)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert outcome.closed_work_item is False
        assert event_types(events) == ["tool_start", "tool_result", "fs_changed"]
        assert (agent.working_dir / "note.txt").read_text() == "hi\n"
        results = agent.history.tool_results_of(model).results
        assert [r.tool_call_id for r in results] == ["call_0"]

    async def test_non_writing_tool_does_not_announce_a_workspace_change(
        self, make_agent, llm
    ):
        agent = _agent(make_agent)
        (agent.working_dir / "a.txt").write_text("hello\n", encoding="utf-8")
        model = _model_with(agent, ("read", {"filename": "a.txt"}))
        queue, _ = await agent.attach_subscriber()
        await agent.tool_runner.run_batch(model)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert "fs_changed" not in event_types(events)
        assert "hello" in first_event(events, "tool_result")["result"]

    async def test_permission_policy_blocks_a_tool_the_role_lacks(self, make_agent, llm):
        agent = make_agent(subagent_type="explore", description="scan")
        model = _model_with(agent, ("write", {"filename": "nope.txt", "content": "x"}))
        await agent.tool_runner.run_batch(model)

        results = agent.history.tool_results_of(model).results
        assert "not available to the explore subagent" in results[0].content
        assert not (agent.working_dir / "nope.txt").exists()

    async def test_compaction_turn_intercepts_every_tool(self, make_agent, llm):
        agent = _agent(make_agent)
        agent.need_compact = True
        model = _model_with(agent, ("write", {"filename": "nope.txt", "content": "x"}))
        await agent.tool_runner.run_batch(model)

        results = agent.history.tool_results_of(model).results
        assert results[0].content == COMPACT_BLOCK_MESSAGE
        assert not (agent.working_dir / "nope.txt").exists()

    async def test_virtual_tool_is_dispatched_by_name(self, make_agent, llm):
        tool = _RecordingTool("echo", {"result": "echoed"})
        agent = _agent(make_agent, virtual=(tool,))
        model = _model_with(agent, ("echo", {"text": "hi"}))
        queue, _ = await agent.attach_subscriber()
        await agent.tool_runner.run_batch(model)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert tool.calls == [{"text": "hi"}]
        assert first_event(events, "tool_result")["result"] == "echoed"

    async def test_sleeping_sentinel_defers_the_result(self, make_agent, llm):
        tool = _RecordingTool("sleep_until", {"sleeping": True})
        agent = _agent(make_agent, virtual=(tool,))
        model = _model_with(agent, ("sleep_until", {"until": "+5m"}))
        queue, _ = await agent.attach_subscriber()
        await agent.tool_runner.run_batch(model)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert event_types(events) == ["tool_start"]  # no result event
        assert agent.history.tool_results_of(model) is None  # no result entry

    async def test_sleep_until_runs_last_in_the_batch(self, make_agent, llm):
        order: list[str] = []

        class _Ordered(_RecordingTool):
            async def execute(self, agent, args):
                order.append(self.name)
                return await super().execute(agent, args)

        sleep = _Ordered("sleep_until", {"sleeping": True})
        other = _Ordered("other", {"result": "done"})
        agent = _agent(make_agent, virtual=(sleep, other))
        # the model asked for sleep before the other call; the runner reorders
        model = _model_with(agent, ("sleep_until", {}), ("other", {}))
        await agent.tool_runner.run_batch(model)
        assert order == ["other", "sleep_until"]

    async def test_closed_work_item_is_reported_in_the_outcome(self, make_agent, llm):
        tool = _RecordingTool("wbs", {"result": "closed", "wi_closed": True})
        agent = _agent(make_agent, virtual=(tool,))
        model = _model_with(agent, ("wbs", {"cmd": "complete"}))
        outcome = await agent.tool_runner.run_batch(model)

        assert outcome.closed_work_item is True
        results = agent.history.tool_results_of(model).results
        assert results[0].content == "closed"

    async def test_permission_handshake_grants_the_dir_and_retries(
        self, make_agent, llm, tmp_path, no_implicit_tmp
    ):
        agent = _agent(make_agent)
        (tmp_path / "outside.txt").write_text("top secret\n", encoding="utf-8")
        asked: list[tuple] = []

        async def _grant(perm_path, tool_name, message):
            asked.append((tool_name, perm_path))
            agent.add_additional_dir(perm_path)
            return True

        agent.ask_permission = _grant  # type: ignore[method-assign]
        model = _model_with(agent, ("read", {"filename": "../outside.txt"}))
        queue, _ = await agent.attach_subscriber()
        await agent.tool_runner.run_batch(model)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert [a[0] for a in asked] == ["read"]
        assert "top secret" in first_event(events, "tool_result")["result"]
        assert str(tmp_path) in [str(d) for d in agent.state.additional_dirs]

    async def test_permission_denial_keeps_the_error_result(
        self, make_agent, llm, tmp_path, no_implicit_tmp
    ):
        agent = _agent(make_agent)
        (tmp_path / "outside.txt").write_text("top secret\n", encoding="utf-8")

        async def _deny(perm_path, tool_name, message):
            return False

        agent.ask_permission = _deny  # type: ignore[method-assign]
        model = _model_with(agent, ("read", {"filename": "../outside.txt"}))
        await agent.tool_runner.run_batch(model)

        results = agent.history.tool_results_of(model).results
        assert "top secret" not in results[0].content
        assert agent.state.additional_dirs == []
