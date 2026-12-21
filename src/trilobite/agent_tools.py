"""Execution of one model message's batch of tool calls.

:class:`ToolRunner` is the executor behind the run loop. It owns no session
state of its own: it reads the agent (permission policy, history, workspace
grants, the virtual-tool table) and performs the sequence a batch requires --
intercept, dispatch, permission handshake, result event, workspace-change
announcement, result insertion -- so the run loop only sees a
:class:`BatchOutcome`.

Dispatch is a name lookup in the agent's virtual-tool table with a fallback to
the real tools run in a worker thread (see :mod:`src.trilobite.virtual_tools`).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.trilobite.tool_call import NON_WRITING_TOOLS, execute_tool
from src.trilobite.virtual_tools import VirtualTool

if TYPE_CHECKING:
    from src.trilobite.agent import Agent
    from src.trilobite.messages import ModelMessage, ToolCall

#: Tool result returned for any call made during a compaction turn.
COMPACT_BLOCK_MESSAGE = (
    "Compaction in progress: tool calls are not executed during the compaction "
    "turn. Respond with the handoff summary as text only, do not call any tools."
)


@dataclass
class BatchOutcome:
    """What the run loop needs to know once a batch finished."""

    #: a ``wbs`` closure closed the session's work item: end the run after
    #: this batch instead of asking the model again.
    closed_work_item: bool = False


def _parse_args(tc: ToolCall) -> dict:
    """The tool call's arguments as a dict (``{}`` on malformed JSON)."""
    try:
        args = json.loads(tc.arguments)
    except (json.JSONDecodeError, TypeError):
        return {}
    return args if isinstance(args, dict) else {}


class ToolRunner:
    """Runs the tool calls of one model message against the agent."""

    def __init__(self, agent: Agent):
        self._agent = agent
        # name -> tool; a snapshot of what this session kind offers.
        self._virtual: dict[str, VirtualTool] = {
            t.name: t for t in agent.virtual_tools()
        }

    async def run_batch(self, model: ModelMessage) -> BatchOutcome:
        """Execute every tool call of ``model`` in order.

        ``sleep_until`` is always executed last (stable sort), so "the other
        calls of the batch run to completion before the suspension starts"
        holds by construction.
        """
        agent = self._agent
        outcome = BatchOutcome()
        ordered = sorted(model.tool_calls, key=lambda c: c.name == "sleep_until")
        for tc in ordered:
            tool_name = tc.name
            args = _parse_args(tc)
            await agent.send_stream_event({
                "type": "tool_start",
                "tool": tool_name,
                "args": args,
                "tool_call_id": tc.id,
            })

            tool_result = await self._dispatch(tc, args)
            if "permission" in tool_result:
                tool_result = await self._handle_permission(tc, args, tool_result)

            if tool_result.get("sleeping"):
                # Suspension armed: no result yet. The deferred result is
                # inserted into this batch's ToolResults entry when the
                # session wakes, so the model sees the whole batch's results
                # together. No tool_result event either -- the entry stays
                # pending, which is the frontend's "suspended" visual.
                continue

            result_event: dict[str, Any] = {
                "type": "tool_result",
                "tool": tool_name,
                "result": tool_result["result"],
                "tool_call_id": tc.id,
            }
            if "diff" in tool_result:
                result_event["diff"] = tool_result["diff"]
            await agent.send_stream_event(result_event)

            # A tool that can write may have changed the workspace (bash most
            # of all: the model loves editing files from a script). Tell the
            # UI to reload the file tree.
            if tool_name not in NON_WRITING_TOOLS:
                await agent.emit_fs_changed(tool_name)

            # The result goes into the ToolResults entry right after the
            # model (created on first result, before any steering user
            # appended meanwhile), so a steering message can never land
            # between the tool_calls and their results.
            agent.history.insert_result(
                _tool_result(tc, tool_result),
            )
            if tool_result.get("wi_closed"):
                # The work item is closed: the rest of the batch still
                # finishes (its results are persisted with this one), but no
                # further upstream request is made -- the scheduler owns what
                # happens next.
                outcome.closed_work_item = True
        return outcome

    async def _dispatch(self, tc: ToolCall, args: dict) -> dict:
        """Run one call: permission gate, compaction gate, virtual or real."""
        agent = self._agent
        blocked = agent.permission.intercept(tc.name)
        if blocked is not None:
            return {"result": blocked}
        if agent.need_compact:
            # Compaction turn: tools stay advertised (for prefix-cache
            # stability) but must not execute. If the model calls one despite
            # the compaction prompt, intercept it so no side effects happen;
            # the turn is retried until the model emits a text-only handoff
            # summary.
            return {"result": COMPACT_BLOCK_MESSAGE}
        virtual = self._virtual.get(tc.name)
        if virtual is not None:
            return await virtual.execute(agent, args)
        return await self._run_real(tc, args)

    async def _run_real(self, tc: ToolCall, args: dict) -> dict:
        """Execute a concrete tool in a worker thread.

        Tools are synchronous (notably bash's subprocess.run blocks). Run
        them in a worker thread so a long bash call doesn't freeze the event
        loop -- otherwise the shared loop stalls SSE heartbeats and every
        other agent/subagent on it (issue #5).
        """
        agent = self._agent
        on_output = agent.make_output_callback(tc.id)
        tool_result = await asyncio.to_thread(
            execute_tool, tc.name, args, agent.working_dir,
            agent.session_dir, agent.all_additional_dirs,
            config=agent.config, use_bwrap=agent.use_bwrap,
            on_proc=agent.register_proc, on_output=on_output)
        if "image" in tool_result and agent.enable_vl:
            await agent.append_image_user_message(tool_result["image"])
        return tool_result

    async def _handle_permission(self, tc: ToolCall, args: dict, tool_result: dict) -> dict:
        """Ask the user for a directory grant and retry the tool when allowed."""
        agent = self._agent
        perm_path = tool_result["permission"]
        if await agent.ask_permission(perm_path, tc.name, tool_result["result"]):
            # The frontend also calls addDir (persisting to session.json);
            # set_additional_dirs dedupes so the approved path is never listed
            # twice.
            agent.add_additional_dir(perm_path)
            # Retry the tool with the updated additional_dirs.
            return await self._run_real(tc, args)
        # Denied: keep the original error result.
        return tool_result


def _tool_result(tc: ToolCall, tool_result: dict):
    from src.trilobite.messages import ToolResult

    return ToolResult(
        tool_call_id=tc.id,
        content=tool_result["result"],
        diff=tool_result.get("diff"),
    )
