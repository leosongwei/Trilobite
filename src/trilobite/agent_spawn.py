"""Subagent spawning: the ``task`` tool's implementation.

:class:`SubagentSpawner` turns a ``task`` call into child agents, runs them in
parallel as their own asyncio tasks, and aggregates their summaries into the
``<task_result>`` block the model reads back. Children are full agents in their
own session directory (see :mod:`src.trilobite.agent_subagent`), sharing the
parent's workspace, model, sandbox switch and directory grants.

Two properties live here rather than in the run loop:

* **one level of nesting** -- a session at ``depth >= 1`` refuses to spawn
  (``task`` is not advertised to subagent roles either);
* **quota hand-back** -- a parent waits for its children with its own
  auto-session slot returned first, otherwise parents waiting on children
  would deadlock the global gate once every slot belonged to a waiting parent.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import TYPE_CHECKING, Any

from src.trilobite.jsonio import write_json_atomic
from src.trilobite.tool_call import validate_task_specs

if TYPE_CHECKING:
    from src.trilobite.agent import Agent


def task_param_error(msg: str) -> str:
    """Format a task tool parameter error echoed back to the model."""
    return f"Error: invalid task parameters -- {msg}"


class SubagentSpawner:
    """Creates and runs a primary session's subagents."""

    def __init__(self, agent: Agent):
        self._agent = agent

    def create_child(self, subagent_type: str, description: str, prompt: str) -> Agent:
        """Build a child agent for one subtask (does not start it)."""
        from src.trilobite.agent_subagent import SubagentAgent

        agent = self._agent
        child_name = uuid.uuid4().hex
        child_dir = agent.session_dir.parent / child_name
        child_dir.mkdir(parents=True, exist_ok=True)
        info = {
            "name": child_name,
            "working_dir": str(agent.working_dir),
            "parent_session": agent.name,
            "subagent_type": subagent_type,
            "description": description,
            "depth": agent._depth + 1,
            "additional_dirs": [str(d) for d in agent.state.additional_dirs],
            "model": agent.model_name,
            "use_bwrap": agent.use_bwrap,
            "created_at": time.time(),
        }
        project_id = agent.session_project_id()
        if project_id:
            info["project_id"] = project_id
        write_json_atomic(child_dir / "session.json", info)
        child = SubagentAgent(
            name=child_name,
            working_dir=str(agent.working_dir),
            session_dir=child_dir,
            config=agent.config,
            subagent_type=subagent_type,
            description=description,
            initial_prompt=prompt,
            registry=agent._registry,
            parent=agent,
            depth=agent._depth + 1,
            model_name=agent.model_name,
            use_bwrap=agent.use_bwrap,
            limiter=agent._limiter,
        )
        child.set_additional_dirs([str(d) for d in agent.state.additional_dirs])
        child.add_user_message(prompt)
        if agent._registry is not None:
            agent._registry[child_name] = child
        return child

    async def run_task_batch(self, args: dict) -> dict[str, Any]:
        """Spawn one or more subagents in parallel, gather their results."""
        agent = self._agent
        # Strict schema validation (pydantic TaskSpec, see tool_call.py):
        # invalid entries are rejected with a precise error message echoed
        # back to the model, valid entries still run.
        if not isinstance(args, dict):
            args = {}
        specs, spec_errors = validate_task_specs(args.get("tasks"))
        errors = [task_param_error(m) for m in spec_errors]
        if not specs:
            # Nothing valid to spawn: fail the whole call so the model gets a
            # single clear error instead of an empty subagent run.
            return {"result": task_param_error(
                "no valid subagent in 'tasks' -- nothing was spawned:\n"
                + "\n".join(spec_errors)
            )}

        children: list[Agent] = []
        for i, spec in enumerate(specs):
            desc, stype, prompt = spec.description, spec.subagent_type, spec.prompt
            if agent._depth >= 1:
                errors.append(task_param_error(
                    f"tasks[{i}] ({desc}): subagent nesting limit reached"
                ))
                continue
            children.append(self.create_child(stype, desc, prompt))

        if not children:
            # Nothing valid to spawn: fail the whole call so the model gets a
            # single clear error instead of an empty subagent run.
            return {"result": task_param_error(
                "no valid subagent in 'tasks' -- nothing was spawned:\n"
                + "\n".join(errors)
            )}

        await agent.send_stream_event({
            "type": "subagents",
            "parent": agent.name,
            "children": [
                {"session": c.name, "type": c.subagent_type, "description": c.description, "state": "running"}
                for c in children
            ],
        })

        async def _run_and_announce(c: Agent) -> None:
            """Run a child subagent, then emit its terminal state immediately.

            Emitting per-child (rather than after ``gather`` returns) lets the
            task bubble update each subagent row as it finishes, instead of all
            at once when the last one completes.
            """
            await c.run_as_subagent()
            await agent.send_stream_event(
                {"type": "subagent_state", "session": c.name, "state": c._final_state}
            )

        agent._children = children
        # Hand our own quota slot back while waiting for the children: they are
        # auto sessions too, and a parent that kept its slot while waiting would
        # deadlock once every slot belongs to a waiting parent.
        yielded = False
        if agent._limiter is not None and agent._auto_slot_held:
            agent._limiter.yield_slot()
            agent._auto_slot_held = False
            yielded = True
        try:
            tasks = [asyncio.create_task(_run_and_announce(c)) for c in children]
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if yielded and agent._limiter is not None:
                await agent._limiter.acquire()
                agent._auto_slot_held = True
        agent._children = []

        parts: list[str] = []
        for c in children:
            state = c._final_state
            text = c._final_result
            parts.append(
                f'<subagent session="{c.name}" type="{c.subagent_type}" '
                f'description="{c.description}" state="{state}">\n'
                f"<result>{text}</result>\n</subagent>"
            )

        body = "\n".join(parts)
        if errors:
            body = "\n".join(errors) + "\n" + body
        return {"result": f"<task_result>\n{body}\n</task_result>"}
