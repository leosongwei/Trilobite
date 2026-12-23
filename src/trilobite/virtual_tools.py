"""The virtual tools: definitions the model sees, execution inside the agent.

A virtual tool is advertised to the model exactly like a concrete
:class:`~src.trilobite.tools.tool.Tool` (its JSON definition lives in
:mod:`src.trilobite.tool_call`), but it has no disk-bound implementation: the
agent itself performs the effect (spawn subagents, suspend until a time, touch
the work-item database). Each one is a small :class:`VirtualTool` subclass and
an Agent subclass declares the ones it offers in
:meth:`~src.trilobite.agent.Agent.virtual_tools`, which the tool runner turns
into a name -> tool table -- so adding a virtual tool never means editing an
if/elif chain in the run loop.

Which virtual tool is *reachable* is still governed by the permission policy
(``AgentPermission.exposes_task`` / ``exposes_sleep`` / ``extra_tool_defs``):
that decides what is advertised and what :meth:`AgentPermission.intercept`
lets through.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, ClassVar

from src.trilobite.sandbox import session_tmp_dir
from src.trilobite.tool_call import SLEEP_UNTIL_DEF, TASK_TOOL_DEF, WBS_TOOL_DEF

if TYPE_CHECKING:
    from src.trilobite.agent import Agent


class VirtualTool(ABC):
    """A tool the agent executes itself (no disk access, no worker thread)."""

    #: the name the model calls it by; matches the advertised definition.
    name: ClassVar[str]

    @abstractmethod
    def definition(self) -> dict:
        """The OpenAI tool definition advertised to the model."""

    @abstractmethod
    async def execute(self, agent: Agent, args: dict) -> dict:
        """Run the tool for ``agent``; returns the tool-result dict.

        The dict carries ``result`` (the text fed back to the model) plus the
        optional sentinels the runner understands: ``sleeping`` (the batch
        result is deferred), ``wi_closed`` (end this run after the batch) and
        ``permission`` (the call needs a directory grant first).
        """


class TaskTool(VirtualTool):
    """``task`` -- spawn parallel subagents and aggregate their results.

    Only advertised to policies with ``exposes_task`` (primary and WBS
    sessions); subagent roles never see it, which enforces one level of
    nesting together with the depth check inside the spawner.
    """

    name = "task"

    def definition(self) -> dict:
        return TASK_TOOL_DEF

    async def execute(self, agent: Agent, args: dict) -> dict:
        if agent.spawner is None:
            return {"result": "Error: task tool is not available in this session."}
        return await agent.spawner.run_task_batch(args)


class SleepUntilTool(VirtualTool):
    """``sleep_until`` -- suspend this session until a target time.

    Only advertised to policies with ``exposes_sleep`` (primary sessions).
    The call produces no immediate result: it arms the suspension through the
    agent's :class:`~src.trilobite.agent_sleep.SleepController` and returns the
    ``sleeping`` sentinel, so the run loop ends the turn without a tool result
    and the result is delivered when the session wakes.
    """

    name = "sleep_until"

    def definition(self) -> dict:
        return SLEEP_UNTIL_DEF

    async def execute(self, agent: Agent, args: dict) -> dict:
        return await agent.sleep.arm(args)


class WbsTool(VirtualTool):
    """``wbs`` -- the work-item database commands.

    Available to primary and WBS sessions (``extra_tool_defs``). The
    sub-command visibility differs by session kind: the context's ``kind``
    comes from the agent class (``WBS_TOOL_KIND``), so a WBS lane session only
    sees ``help``/``get``/``list``/``complete``/``review`` while a primary
    session may also create and restructure work items.
    """

    name = "wbs"

    def definition(self) -> dict:
        return WBS_TOOL_DEF

    async def execute(self, agent: Agent, args: dict) -> dict:
        from src.trilobite.wbs_tools import ToolContext, dispatch_json

        if agent.wbs_service is None:
            return {"result": "Error: wbs is only available in server sessions."}
        context = ToolContext(
            store=agent.wbs_service.store,
            kind=agent.wbs_tool_kind,
            author=agent.name,
            project_id=agent.session_project_id(),
            lane=agent.wbs_lane,
            role=agent.wbs_role,
            owner_wi=agent.wbs_owner_wi,
            current_wi=agent.wbs_current_wi,
            on_wi_closed=getattr(agent.wbs_service, "on_wi_closed", None),
            tmp_dir=session_tmp_dir(agent.session_dir),
        )
        return dispatch_json(context, args)
