"""The ``sleep_until`` suspension of one session.

A suspended session is *not* a special mode: to the model, ``sleep_until`` is
an ordinary tool whose result just arrives very late. Its target time is
persisted by the :class:`~src.trilobite.timer.TimerService` (``sleep_until``
field in ``session.json``); this controller owns the in-memory half -- the
armed target the run loop breaks on, and the delivery of the deferred results
when the suspension ends (timer tick, ``/wake``, a user interrupt or the stop
button).

The deferred result is found by scanning history for the last model message
carrying unanswered ``sleep_until`` calls, so nothing here needs in-memory
tool-call ids: an agent restored from disk delivers just like a live one.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from src.trilobite.messages import ModelMessage, ToolResult
from src.trilobite.timer import (
    SLEEP_ABORTED,
    SLEEP_CANCELLED,
    SLEEP_INTERRUPTED,
    SLEEP_SUPERSEDED,
    SLEEP_WOKE,
    parse_sleep_until,
    sleep_result_text,
)

if TYPE_CHECKING:
    from src.trilobite.agent import Agent


class SleepController:
    """Owns one session's suspension state and its deferred tool results."""

    def __init__(self, agent: Agent):
        self._agent = agent
        #: Target (epoch seconds) of the armed suspension, or ``None``.
        self.until: float | None = None

    @property
    def timer(self):
        """The injected TimerService (``None`` for CLI / subagent sessions)."""
        return self._agent.timer_service

    # ── the sleep_until virtual tool ─────────────────────────────────────

    async def arm(self, args: dict) -> dict[str, Any]:
        """Suspend this session until a target time (virtual sleep_until tool).

        Registers the suspension with the TimerService (persisted to the
        session's session.json) and arms ``until`` -- the run loop breaks on it
        once this turn's tool calls are done. No tool result is produced here:
        it is deferred until the session wakes (timer, /wake, or a user
        interrupt) and inserted into the batch's ToolResults then, so from the
        model's view sleep_until is just an ordinary tool whose result takes
        until the wake-up to arrive.
        """
        if self.timer is None:
            return {"result": "Error: sleep_until is only available for server sessions."}
        wake_at, err = parse_sleep_until(str(args.get("until") or ""))
        if err is not None:
            return {"result": err}
        self.timer.register(self._agent.name, wake_at)
        self.until = wake_at
        await self._agent.send_stream_event({
            "type": "sleep_start",
            "session": self._agent.name,
            "until": wake_at,
        })
        # Sentinel for the tool loop: skip the result event and the
        # ToolResults insert for this call.
        return {"sleeping": True}

    async def deliver(self, wake_at: float | None, reason: str) -> bool:
        """Deliver the deferred sleep_until results (insert + stream events).

        Returns True when at least one result was delivered. The sleeping
        batch's sibling results are already in history; only the sleep_until
        call(s) lack theirs. Find them on the last model message carrying
        unanswered sleep calls -- scanning history instead of keeping
        in-memory ids also covers an agent restored from disk -- and extend
        the existing ToolResults entry, so the "ModelMessage + ToolResults"
        shape and the results-before-users invariant stay intact. A second
        sleep_until in the same batch never took effect (the last one
        re-registered the target) and is marked superseded.
        """
        agent = self._agent
        model = None
        for m in agent.history.raw:
            if (
                isinstance(m, ModelMessage)
                and m.tool_calls
                and any(tc.name == "sleep_until" for tc in m.tool_calls)
            ):
                model = m
        if model is None:
            return False
        entry = agent.history.tool_results_of(model)
        answered = {tr.tool_call_id for tr in entry.results} if entry else set()
        pending = [
            tc for tc in model.tool_calls
            if tc.name == "sleep_until" and tc.id and tc.id not in answered
        ]
        if not pending:
            return False
        texts = [SLEEP_SUPERSEDED] * (len(pending) - 1) + [reason]
        for tc, text_reason in zip(pending, texts):
            content = sleep_result_text(wake_at, text_reason)
            agent.history.insert_result(
                ToolResult(tool_call_id=tc.id, content=content), after=model
            )
            await agent.send_stream_event({
                "type": "tool_result",
                "tool": "sleep_until",
                "result": content,
                "tool_call_id": tc.id,
            })
        return True

    # ── run-loop gates ───────────────────────────────────────────────────

    async def on_run_start(self) -> None:
        """A run starting on a suspended session is a user interrupt.

        The user message (already appended by start()) wakes the session early,
        so deliver the deferred sleep results -- marked as interrupted, ahead of
        the user's message -- cancel the timer and clear the blue dot; whether
        to sleep again is the model's next decision. The in-memory flag alone
        is not enough after a restart: an instance restored from disk starts
        with no flag while the TimerService still holds the armed suspension,
        so consult the service too -- otherwise an early user message would
        leave the stale timer armed and the session would be woken twice.
        """
        agent = self._agent
        if self.until is None and not (
            self.timer is not None and self.timer.is_sleeping(agent.name)
        ):
            return
        wake_at = self.until
        if wake_at is None and self.timer is not None:
            wake_at = self.timer.sleep_until(agent.name)
        await self.deliver(wake_at, SLEEP_INTERRUPTED)
        await self._end(cancel_timer=True)

    async def gate(self, has_unread_user: bool) -> bool:
        """Run-loop gate: ``True`` means end this run because we are suspended.

        The suspension ends the run here and the continuation flags stay set
        on purpose, so the wake-up run resumes the loop exactly where this one
        stopped. A steering message that landed meanwhile (sleep runs last, so
        this window is the tail of the batch) means the suspension never took
        effect: deliver the results as cancelled and keep answering in this
        run -- the user gets their response now instead of at the target time.
        """
        if self.until is None:
            return False
        if has_unread_user:
            await self.deliver(self.until, SLEEP_CANCELLED)
            await self._end(cancel_timer=True)
            return False
        return True

    async def on_hard_cancel(self) -> None:
        """Drop an armed suspension when the run is cancelled outright.

        A cancel during the sleeping turn (its batch still executing) must
        drop the armed suspension too: the dangling-call patcher fills
        "[interrupted]" for the unanswered sleep call, and a stale timer would
        otherwise wake a session whose history says the sleep was interrupted.
        """
        if self.until is None:
            return
        await self._end(cancel_timer=True)

    # ── the end of a suspension ──────────────────────────────────────────

    async def wake(self, wake_at: float, reason: str = SLEEP_WOKE) -> None:
        """Timer tick or ``POST /wake``: deliver the results and start a run.

        No user message is involved: the delivered results are the new input,
        and the model sees the whole sleeping batch's results together.
        """
        agent = self._agent
        # set_running must flip before the first await: between the
        # TimerService's is_running check and here, an incoming /message must
        # see the session as running (and ride as a steer) instead of starting
        # a second run -- the same race-free shape start() relies on. A steer
        # landing before the run task starts is picked up by the run loop's
        # continuation check.
        agent._broker.set_running(True)
        self.until = None
        if await self.deliver(wake_at, reason):
            # An instance restored from disk has no in-memory continuation
            # flag from the sleeping turn; the delivered results are new input.
            agent._pending_tool_results = True
        await agent.send_stream_event({"type": "sleep_end", "session": agent.name})
        agent._task = asyncio.create_task(agent.run())

    async def abort(self, wake_at: float) -> None:
        """Stop-button interrupt of a suspension (no run starts).

        Deliver the deferred results -- marked aborted -- and end the
        suspension. Like any stopped tool call, the interrupted result just
        sits in history: the model sees it on the next run, and the session
        goes idle waiting for user input.
        """
        self.until = None
        await self.deliver(wake_at, SLEEP_ABORTED)
        await self._agent.send_stream_event({
            "type": "sleep_end",
            "session": self._agent.name,
        })

    async def _end(self, *, cancel_timer: bool) -> None:
        """Clear the armed flag, cancel the timer entry and announce the end."""
        agent = self._agent
        self.until = None
        if cancel_timer and self.timer is not None:
            self.timer.cancel(agent.name)
        await agent.send_stream_event({"type": "sleep_end", "session": agent.name})
