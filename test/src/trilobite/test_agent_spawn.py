"""Tests for ``src/trilobite/agent_spawn.py``."""

from __future__ import annotations

import json

from helpers import drain, event_types, first_event
from src.trilobite.agent_spawn import SubagentSpawner, task_param_error
from src.trilobite.agent_subagent import SubagentAgent


class _Limiter:
    """Records the quota hand-back a spawning parent performs."""

    def __init__(self) -> None:
        self.yielded = 0
        self.acquired = 0

    def yield_slot(self) -> None:
        self.yielded += 1

    async def acquire(self) -> None:
        self.acquired += 1

    def release(self) -> None:
        pass


class TestSubagentSpawner:
    def test_task_param_error_format(self):
        assert task_param_error("boom") == "Error: invalid task parameters -- boom"

    def test_create_child_writes_the_session_and_registers_it(self, make_agent):
        registry: dict = {}
        parent = make_agent(registry=registry)
        spawner = SubagentSpawner(parent)

        child = spawner.create_child("explore", "scan files", "list everything")

        assert isinstance(child, SubagentAgent)
        assert child.kind == "subagent"
        assert child.description == "scan files"
        assert child.initial_prompt == "list everything"
        assert registry[child.name] is child
        assert child.session_dir.parent == parent.session_dir.parent
        assert child._parent is parent
        assert child._depth == parent._depth + 1
        assert [u.content for u in _users(child)] == ["list everything"]

        info = json.loads((child.session_dir / "session.json").read_text())
        assert info["subagent_type"] == "explore"
        assert info["parent_session"] == parent.name
        assert info["description"] == "scan files"
        assert info["depth"] == 1
        assert info["model"] == parent.model_name
        assert info["use_bwrap"] == parent.use_bwrap
        assert info["additional_dirs"] == []

    def test_create_child_inherits_grants_and_project(self, make_agent, tmp_path):
        registry: dict = {}
        parent = make_agent(registry=registry)
        parent.add_additional_dir(str(tmp_path / "shared"))
        (parent.session_dir / "session.json").write_text(
            json.dumps({"project_id": "proj_1"}), encoding="utf-8"
        )

        child = SubagentSpawner(parent).create_child("general", "refactor", "do it")

        assert [str(d) for d in child.state.additional_dirs] == [
            str(d) for d in parent.state.additional_dirs
        ]
        info = json.loads((child.session_dir / "session.json").read_text())
        assert info["project_id"] == "proj_1"

    async def test_run_task_batch_rejects_an_empty_task_list(self, make_agent, llm):
        parent = make_agent()
        result = await parent.spawner.run_task_batch({"tasks": []})
        assert "no valid subagent" in result["result"]

    async def test_run_task_batch_reports_invalid_specs(self, make_agent, llm):
        parent = make_agent()
        llm.text("child ok")
        result = await parent.spawner.run_task_batch(
            {"tasks": [{"description": "x", "subagent_type": "explore", "prompt": "p"},
                       {"description": "no type"}]}
        )
        # the valid spec still ran; the invalid one is reported alongside it
        assert "<task_result>" in result["result"]
        assert "child ok" in result["result"]
        assert "invalid task parameters" in result["result"]

    async def test_run_task_batch_refuses_nesting(self, make_agent, llm):
        parent = make_agent(depth=1)
        result = await parent.spawner.run_task_batch({"tasks": [
            {"description": "too deep", "subagent_type": "explore", "prompt": "p"},
        ]})
        assert "nesting limit reached" in result["result"]
        assert "no valid subagent" in result["result"]

    async def test_run_task_batch_runs_the_child_and_aggregates(self, make_agent, llm):
        registry: dict = {}
        parent = make_agent(registry=registry)
        llm.text("child found 3 files")
        queue, _ = await parent.attach_subscriber()

        result = await parent.spawner.run_task_batch({"tasks": [
            {"description": "scan files", "subagent_type": "explore", "prompt": "list files"},
        ]})
        events = await drain(queue)
        parent.detach_subscriber(queue)

        body = result["result"]
        assert body.startswith("<task_result>")
        assert "child found 3 files" in body
        assert 'type="explore"' in body
        assert 'description="scan files"' in body
        assert 'state="completed"' in body

        # the parent's stream announced the batch and the child's terminal state
        subagents = first_event(events, "subagents")
        assert subagents["parent"] == parent.name
        assert subagents["children"][0]["type"] == "explore"
        assert subagents["children"][0]["state"] == "running"
        assert first_event(events, "subagent_state")["state"] == "completed"
        assert parent._children == []  # cleared once the batch is done

    async def test_run_task_batch_hands_the_quota_slot_back_while_waiting(
        self, make_agent, llm
    ):
        limiter = _Limiter()
        registry: dict = {}
        parent = make_agent(registry=registry, limiter=limiter)
        parent._auto_slot_held = True
        llm.text("done")

        await parent.spawner.run_task_batch({"tasks": [
            {"description": "scan", "subagent_type": "explore", "prompt": "p"},
        ]})

        # the parent handed its slot back before waiting and re-took it after;
        # the child acquired its own slot when its run started
        assert limiter.yielded == 1
        assert limiter.acquired == 2
        assert parent._auto_slot_held is True

    async def test_children_events_do_not_leak_into_the_parents_stream(
        self, make_agent, llm
    ):
        registry: dict = {}
        parent = make_agent(registry=registry)
        llm.text("done")
        queue, _ = await parent.attach_subscriber()
        await parent.spawner.run_task_batch({"tasks": [
            {"description": "scan", "subagent_type": "explore", "prompt": "p"},
        ]})
        events = await drain(queue)
        parent.detach_subscriber(queue)

        types = event_types(events)
        assert "subagents" in types and "subagent_state" in types
        assert "text" not in types  # the child's own stream stayed its own


def _users(agent) -> list:
    from src.trilobite.messages import UserMessage

    return [m for m in agent.history.raw if isinstance(m, UserMessage)]
