"""Behavioral tests for ``src/trilobite/agent.py`` (the ``Agent`` base class).

Session-kind behavior lives with the subclasses: see ``test_agent_primary.py``,
``test_agent_wbs.py`` and ``test_agent_subagent.py``. Here the base class runs
through a minimal concrete subclass (``_StubAgent``) that only supplies a role
prompt and a permission policy -- so these tests would still pass if every
subclass changed.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

from PIL import Image as PILImage

from helpers import (
    drain,
    event_types,
    first_event,
    models_of,
    PNG_BYTES,
    run_and_collect,
    tool_names,
    users_of,
    wait_for_event,
    wait_for_idle,
)
from src.trilobite.agent import Agent
from src.trilobite.image_storage import save_image
from src.trilobite.messages import (
    CompactMarker,
    ModelMessage,
    SystemMessage,
    UserMessage,
    message_from_storage,
)
from src.trilobite.permission import AgentPermission, PrimaryPermission
from src.trilobite.prompts import IMAGE_READ_PROMPT
from src.trilobite.sandbox import session_tmp_dir


class _StubAgent(Agent):
    """Minimal concrete session: no virtual tools, no auto-title, no quota."""

    def build_role_prompt(self) -> str:
        return "stub role prompt"

    def create_permission(self) -> AgentPermission:
        return PrimaryPermission()


def stub_agent(make_agent, **kwargs):
    """Build a ``_StubAgent`` in the fixture's temp workspace."""
    return make_agent(agent_class=_StubAgent, **kwargs)


class TestAgent:
    # ── construction ─────────────────────────────────────────────────────

    def test_role_prompt_and_permission_come_from_the_subclass(self, make_agent):
        agent = stub_agent(make_agent)
        assert "stub role prompt" in agent.system_prompt
        assert isinstance(agent.permission, PrimaryPermission)
        assert "read" in tool_names(agent)

    def test_default_kind_facts(self, make_agent):
        agent = stub_agent(make_agent)
        assert agent.kind == "main"
        assert agent.is_auto_session is False
        assert agent.is_sealed() is False
        assert agent.wbs_tool_kind == "main"
        assert agent.virtual_tools() == []

    def test_env_block_names_the_working_directory(self, make_agent):
        agent = stub_agent(make_agent)
        assert "<env>" in agent.system_prompt
        assert f"Working directory: {agent.working_dir}" in agent.system_prompt

    def test_agents_md_is_loaded_as_working_context(self, make_agent):
        first = stub_agent(make_agent)
        assert first.working_context == ""
        (first.working_dir / "AGENTS.md").write_text("use tabs\n", encoding="utf-8")
        second = stub_agent(make_agent)
        assert "<AGENTS.md>" in second.working_context
        assert "use tabs" in second.working_context

    def test_image_read_block_follows_model_vl_setting(self, config, make_agent):
        agent = stub_agent(make_agent)
        assert IMAGE_READ_PROMPT not in agent.system_prompt
        config["models"][0]["enable_vl"] = True
        vl_agent = stub_agent(make_agent)
        assert IMAGE_READ_PROMPT in vl_agent.system_prompt

    def test_apply_model_switches_settings_and_rebuilds_system_message(
        self, config, make_agent
    ):
        config["models"].append({
            "name": "vl-model",
            "model": "vl-model-wire",
            "api_key": "k2",
            "api_url": "https://llm.test/v2",
            "enable_vl": True,
            "max_context": 200_000,
            "max_tokens": 1000,
        })
        agent = stub_agent(make_agent)
        agent._ensure_system_message()
        agent.apply_model("vl-model")
        assert agent.model == "vl-model-wire"
        assert agent.enable_vl is True
        assert agent.max_context_tokens == 200_000
        assert agent.max_tokens == 1000
        assert IMAGE_READ_PROMPT in agent.system_prompt
        assert isinstance(agent.history[0], SystemMessage)
        assert IMAGE_READ_PROMPT in agent.history[0].content

    # ── run loop ─────────────────────────────────────────────────────────

    async def test_plain_text_turn_completes_the_run(self, make_agent, llm):
        agent = stub_agent(make_agent)
        llm.text("hello there", think="pondering", usage=42)
        events = await run_and_collect(agent, "hi")

        types = event_types(events)
        assert types[0] == "user"
        assert "thinking" in types and "text" in types
        assert types[-1] == "done"
        assert "error" not in types and "cancelled" not in types

        raw = agent.history.raw
        assert isinstance(raw[0], SystemMessage)
        assert isinstance(raw[1], UserMessage) and raw[1].content == "hi"
        assert isinstance(raw[2], ModelMessage)
        assert raw[2].content == "hello there"
        assert raw[2].think == "pondering"

        usage = first_event(events, "usage")
        assert usage["token_count"] == 42
        assert usage["max_context_tokens"] == 100_000

        request = llm.requests[0]
        assert request["stream"] is True
        assert request["model"] == "test-model"
        assert request["messages"][0]["role"] == "system"
        assert request["messages"][-1] == {"role": "user", "content": "hi"}

    async def test_reply_pictures_are_archived_from_the_scratch_dir(
        self, make_agent, llm
    ):
        agent = stub_agent(make_agent)
        scratch = session_tmp_dir(agent.session_dir)
        scratch.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        PILImage.new("RGB", (4, 4), (200, 30, 40)).save(buf, format="PNG")
        picture = buf.getvalue()
        (scratch / "chart.png").write_bytes(picture)

        llm.text("here it is ![chart](/tmp/chart.png)", usage=5)
        events = await run_and_collect(agent, "draw a chart")

        refs = first_event(events, "turn_images")["image_refs"]
        filename = refs["/tmp/chart.png"]
        assert (agent.session_dir / "images" / filename).read_bytes() == picture

        model = agent.history.raw[-1]
        assert isinstance(model, ModelMessage)
        assert model.image_refs == refs
        # The mapping survives a save/load round trip and reaches the frontend,
        # while the API projection keeps the text the model wrote.
        assert message_from_storage(model.to_storage_dict()).image_refs == refs
        assert model.to_frontend_dicts()[0]["image_refs"] == refs
        api = model.to_api_dicts()[0]
        assert "image_refs" not in api
        assert "![chart](/tmp/chart.png)" in api["content"]

    async def test_reply_pictures_are_archived_from_the_workspace(
        self, make_agent, llm
    ):
        agent = stub_agent(make_agent)
        (Path(agent.working_dir) / "pics").mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        PILImage.new("RGB", (4, 4), (30, 40, 200)).save(buf, format="PNG")
        picture = buf.getvalue()
        (Path(agent.working_dir) / "pics" / "chart.png").write_bytes(picture)

        llm.text("here it is ![chart](pics/chart.png)", usage=5)
        events = await run_and_collect(agent, "draw a chart")

        refs = first_event(events, "turn_images")["image_refs"]
        filename = refs["pics/chart.png"]
        assert (agent.session_dir / "images" / filename).read_bytes() == picture

    async def test_tool_call_runs_and_its_result_is_fed_back(self, make_agent, llm):
        agent = stub_agent(make_agent)
        llm.tool_calls([("write", {"filename": "note.txt", "content": "hello\n"})], usage=10)
        llm.text("wrote it", usage=20)
        events = await run_and_collect(agent, "create note.txt")

        types = event_types(events)
        assert types[-1] == "done"
        assert "tool_start" in types and "tool_result" in types
        assert "fs_changed" in types  # a writing tool announces the workspace changed
        assert first_event(events, "tool_result")["tool"] == "write"
        assert (agent.working_dir / "note.txt").read_text() == "hello\n"

        raw = agent.history.raw
        assert [type(m).__name__ for m in raw] == [
            "SystemMessage", "UserMessage", "ModelMessage", "ToolResults", "ModelMessage",
        ]
        assert raw[-1].content == "wrote it"
        assert raw[3].results  # the tool result sits between the two model turns

        second = llm.requests[1]["messages"]
        assert second[-1]["role"] == "tool"
        assert second[-2]["role"] == "assistant"
        assert second[-2]["tool_calls"][0]["function"]["name"] == "write"

    async def test_tool_permission_request_grants_and_retries(
        self, make_agent, llm, tmp_path, no_implicit_tmp
    ):
        agent = stub_agent(make_agent)
        (tmp_path / "outside.txt").write_text("top secret content\n", encoding="utf-8")
        llm.tool_calls([("read", {"filename": "../outside.txt"})])
        llm.text("read it")

        queue, _ = await agent.attach_subscriber()
        await agent.start("read ../outside.txt")
        request, seen = await wait_for_event(queue, "permission_request")
        assert request["tool"] == "read"
        assert Path(request["path"]) == tmp_path  # the dir to grant (file parent)

        agent.resolve_permission(True)
        await wait_for_idle(agent)
        events = seen + await drain(queue)
        agent.detach_subscriber(queue)

        result = first_event(events, "tool_result")
        assert "top secret content" in result["result"]
        assert event_types(events)[-1] == "done"
        assert len(llm.requests) == 2

    async def test_tool_permission_denial_keeps_the_error_result(
        self, make_agent, llm, tmp_path, no_implicit_tmp
    ):
        agent = stub_agent(make_agent)
        (tmp_path / "outside.txt").write_text("top secret content\n", encoding="utf-8")
        llm.tool_calls([("read", {"filename": "../outside.txt"})])
        llm.text("ok, cannot read it")

        queue, _ = await agent.attach_subscriber()
        await agent.start("read ../outside.txt")
        await wait_for_event(queue, "permission_request")
        agent.resolve_permission(False)
        await wait_for_idle(agent)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        result = first_event(events, "tool_result")
        assert "top secret content" not in result["result"]
        assert event_types(events)[-1] == "done"
        assert len(llm.requests) == 2

    async def test_transport_failure_is_retried_with_the_identical_request(
        self, make_agent, llm, monkeypatch
    ):
        agent = stub_agent(make_agent)
        llm.http_error(503)
        llm.text("recovered")
        real_sleep = asyncio.sleep

        async def _no_backoff(delay, *args, **kwargs):
            await real_sleep(0)

        monkeypatch.setattr(asyncio, "sleep", _no_backoff)

        events = await run_and_collect(agent, "hi")
        types = event_types(events)
        assert "status" in types and "turn_restart" in types
        assert types[-1] == "done"
        assert len(llm.requests) == 2
        assert llm.requests[0] == llm.requests[1]
        models = models_of(agent)
        assert len(models) == 1 and models[0].content == "recovered"

    async def test_truncated_output_fails_fast_without_retry(self, make_agent, llm):
        from helpers import delta_chunk

        agent = stub_agent(make_agent)
        llm.chunks([delta_chunk(reasoning="thinking...", finish="length")])
        events = await run_and_collect(agent, "hi")

        types = event_types(events)
        assert "error" in types and "done" not in types
        assert first_event(events, "error")["text"] == "output truncated (length)"
        assert len(llm.requests) == 1  # deterministic failure: no retry
        assert models_of(agent) == []

    async def test_steer_during_tool_execution_reaches_the_next_turn(self, make_agent, llm):
        agent = stub_agent(make_agent)
        llm.tool_calls([("bash", {"command": "sleep 0.2"})])
        llm.text("steered answer")

        queue, _ = await agent.attach_subscriber()
        await agent.start("run a command")
        await wait_for_event(queue, "tool_start")
        await agent.steer("answer me too")
        await wait_for_idle(agent)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert event_types(events).count("user") == 1  # the steer event
        assert agent.history.raw[-1].content == "steered answer"
        second = json.dumps(llm.requests[1]["messages"], ensure_ascii=False)
        assert "answer me too" in second

    async def test_steer_carries_image_attachments_into_the_next_turn(
        self, make_agent, llm, config
    ):
        config["models"][0]["enable_vl"] = True
        agent = stub_agent(make_agent)
        image = save_image(agent.session_dir, PNG_BYTES, "image/png", "shot.png")
        assert image is not None
        llm.tool_calls([("bash", {"command": "sleep 0.2"})])
        llm.text("saw the picture")

        queue, _ = await agent.attach_subscriber()
        await agent.start("run a command")
        await wait_for_event(queue, "tool_start")
        await agent.steer("look at this", images=[image])
        await wait_for_idle(agent)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        steer_event = first_event(events, "user")
        assert steer_event["images"] == [image.to_frontend_dict()]
        assert users_of(agent)[-1].images == [image]
        parts = [
            part
            for msg in llm.requests[1]["messages"]
            if isinstance(msg.get("content"), list)
            for part in msg["content"]
            if part.get("type") == "image_url"
        ]
        assert len(parts) == 1

    async def test_cancel_hard_stops_the_run(self, make_agent, llm):
        agent = stub_agent(make_agent)
        llm.tool_calls([("bash", {"command": "sleep 5"})])

        queue, _ = await agent.attach_subscriber()
        await agent.start("run a long command")
        await wait_for_event(queue, "tool_start")
        await asyncio.sleep(0.1)  # let the subprocess start and register
        agent.cancel()
        await wait_for_idle(agent)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        types = event_types(events)
        assert "cancelled" in types and "done" not in types
        assert not agent.is_running()
        # the unanswered bash call got a placeholder result so the next turn is valid
        last_model = models_of(agent)[-1]
        entry = agent.history.tool_results_of(last_model)
        assert entry is not None and entry.results

    async def test_interrupt_summarizes_and_ends_with_interrupted(self, make_agent, llm):
        agent = stub_agent(make_agent)
        llm.tool_calls([("bash", {"command": "sleep 5"})])
        llm.text("partial progress summary")

        queue, _ = await agent.attach_subscriber()
        await agent.start("run a long command")
        await wait_for_event(queue, "tool_start")
        await asyncio.sleep(0.1)
        agent.interrupt()
        await wait_for_idle(agent)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        types = event_types(events)
        assert types[-1] == "interrupted"
        assert "done" not in types and "cancelled" not in types
        assert agent.history.raw[-1].content == "partial progress summary"
        assert len(llm.requests) == 2
        assert "tools" not in llm.requests[1]  # the summary turn is tool-less
        assert agent.is_sealed() is False  # the base run-finished hook seals nothing

    # ── revert ───────────────────────────────────────────────────────────

    async def test_revert_of_a_read_message_truncates_and_reruns(self, make_agent, llm):
        agent = stub_agent(make_agent)
        llm.text("first answer")
        llm.text("edited answer")
        await run_and_collect(agent, "first question")

        user = users_of(agent)[0]
        result = await agent.revert(user._id, "edited question")
        assert result == "rerun"
        await wait_for_idle(agent)

        assert llm.requests[1]["messages"][-1] == {
            "role": "user", "content": "edited question",
        }
        assert agent.history.raw[-1].content == "edited answer"
        assert [u.content for u in users_of(agent)] == ["edited question"]

    async def test_revert_of_an_unread_message_edits_in_place(self, make_agent, llm):
        agent = stub_agent(make_agent)
        llm.tool_calls([("bash", {"command": "sleep 0.3"})])
        llm.text("final")

        queue, _ = await agent.attach_subscriber()
        await agent.start("go")
        await wait_for_event(queue, "tool_start")
        await agent.steer("typo")
        await asyncio.sleep(0.05)
        steer = users_of(agent)[-1]
        result = await agent.revert(steer._id, "fixed")
        assert result == "queued"
        assert steer.content == "fixed"
        edit_event, _seen = await wait_for_event(queue, "user_edit")
        assert edit_event["text"] == "fixed"

        await wait_for_idle(agent)
        agent.detach_subscriber(queue)
        assert "fixed" in json.dumps(llm.requests[1]["messages"], ensure_ascii=False)

    # ── compaction ───────────────────────────────────────────────────────

    async def test_slash_compact_command_rebuilds_the_context(self, make_agent, llm):
        agent = stub_agent(make_agent)
        llm.text("first answer")
        llm.text("handoff summary")
        llm.text("acknowledged")
        await run_and_collect(agent, "hello")
        events = await run_and_collect(agent, "/compact")

        types = event_types(events)
        assert "compact" in types
        assert types[-1] == "done"

        raw = agent.history.raw
        marker_at = next(i for i, m in enumerate(raw) if isinstance(m, CompactMarker))
        assert isinstance(raw[marker_at + 1], SystemMessage)
        summary = raw[marker_at + 2]
        assert isinstance(summary, UserMessage) and summary.compact_summary
        assert "handoff summary" in summary.content
        # the old turn left the API context but stays in persisted history
        post_compact = json.dumps(llm.requests[2]["messages"], ensure_ascii=False)
        assert "first answer" not in post_compact
        assert "handoff summary" in post_compact
        assert any(m.content == "first answer" for m in models_of(agent))
        assert agent.history.raw[-1].content == "acknowledged"

    async def test_tools_are_intercepted_during_the_compaction_turn(self, make_agent, llm):
        agent = stub_agent(make_agent)
        llm.text("first answer")
        llm.tool_calls([("write", {"filename": "nope.txt", "content": "x"})])
        llm.text("handoff summary")
        llm.text("acknowledged")
        await run_and_collect(agent, "hello")
        events = await run_and_collect(agent, "/compact")

        assert not (agent.working_dir / "nope.txt").exists()
        result = first_event(events, "tool_result")
        assert "Compaction in progress" in result["result"]
        assert "compact" in event_types(events)

    async def test_token_threshold_requests_a_compaction_turn(self, make_agent, llm):
        agent = stub_agent(make_agent)
        # max_context 100_000 * ratio 0.7 == the threshold the usage hits exactly
        llm.text("big answer", usage=70_000)
        llm.text("handoff summary")
        llm.text("acknowledged")
        events = await run_and_collect(agent, "hello")

        types = event_types(events)
        assert "compact" in types
        assert types[-1] == "done"
        assert any(isinstance(m, CompactMarker) for m in agent.history.raw)
        assert agent.history.raw[-1].content == "acknowledged"
        assert len(llm.requests) == 3

    async def test_usage_below_the_threshold_does_not_compact(self, make_agent, llm):
        agent = stub_agent(make_agent)
        llm.text("answer", usage=1000)
        await run_and_collect(agent, "hello")
        assert not isinstance(agent.history.raw[-1], CompactMarker)
        assert not [u for u in users_of(agent) if u.is_compact_prompt]
        assert len(llm.requests) == 1

    # ── broadcasting ─────────────────────────────────────────────────────

    async def test_broadcast_to_children_reaches_every_running_child(
        self, make_agent
    ):
        agent = stub_agent(make_agent)
        child = stub_agent(make_agent, parent=agent)
        agent._children = [child]

        parent_q, _ = await agent.attach_subscriber()
        child_q, _ = await child.attach_subscriber()
        await agent.broadcast_to_children({"type": "fs_changed", "session": agent.name})
        parent_events = await drain(parent_q)
        child_events = await drain(child_q)
        agent.detach_subscriber(parent_q)
        child.detach_subscriber(child_q)

        assert event_types(parent_events) == ["fs_changed"]
        assert event_types(child_events) == ["fs_changed"]

    async def test_broadcast_subagent_permission_reaches_the_parent_and_siblings(
        self, make_agent
    ):
        parent = stub_agent(make_agent)
        child = stub_agent(make_agent, parent=parent)
        sibling = stub_agent(make_agent, parent=parent)
        parent._children = [child, sibling]

        queues = []
        for agent in (parent, child, sibling):
            q, _ = await agent.attach_subscriber()
            queues.append((agent, q))
        await parent._broadcast_subagent_permission(child, "/data", "read", "need access")

        for agent, q in queues:
            events = await drain(q)
            agent.detach_subscriber(q)
            assert event_types(events) == ["subagent_permission_request"]
            event = events[0]
            assert event["child_session"] == child.name
            assert event["path"] == "/data"
            assert event["tool"] == "read"
            assert event["message"] == "need access"

    # ── subscriber snapshot ──────────────────────────────────────────────

    async def test_attach_subscriber_snapshot_describes_the_session(self, make_agent):
        agent = stub_agent(make_agent)
        queue, snapshot = await agent.attach_subscriber()
        agent.detach_subscriber(queue)

        assert snapshot["kind"] == "main"
        assert snapshot["is_subagent"] is False
        assert snapshot["sealed"] is False
        assert snapshot["enable_vl"] is False
        assert snapshot["is_running"] is False
        assert snapshot["history"] == []
        assert snapshot["token_count"] == 0
