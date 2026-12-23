"""Tests for ``src/trilobite/agent_sleep.py``."""

from __future__ import annotations

import time

from helpers import FakeTimerService, drain, event_types, first_event, wait_for_idle
from src.trilobite.messages import ModelMessage, SystemMessage, ToolCall
from src.trilobite.timer import SLEEP_ABORTED, SLEEP_CANCELLED, SLEEP_INTERRUPTED, SLEEP_WOKE


def _arming_agent(make_agent):
    timer = FakeTimerService()
    return make_agent(timer_service=timer), timer


async def _armed_sleep(agent, timer) -> float:
    """Arm a suspension and return its wake target."""
    await agent.sleep.arm({"until": "+5m"})
    return agent.sleep.until


class TestSleepController:
    async def test_arm_without_a_timer_service_is_an_error(self, make_agent):
        agent = make_agent()
        result = await agent.sleep.arm({"until": "+5m"})
        assert "only available for server sessions" in result["result"]
        assert agent.sleep.until is None

    async def test_arm_rejects_an_unparseable_target(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        result = await agent.sleep.arm({"until": "whenever"})
        assert result["result"].startswith("Error")
        assert agent.sleep.until is None
        assert timer.registered == {}

    async def test_arm_registers_the_target_and_announces_it(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        queue, _ = await agent.attach_subscriber()
        result = await agent.sleep.arm({"until": "+5m"})
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert result == {"sleeping": True}
        wake_at = agent.sleep.until
        assert wake_at is not None
        assert timer.registered[agent.name] == wake_at
        start = first_event(events, "sleep_start")
        assert start == {"type": "sleep_start", "session": agent.name, "until": wake_at}

    async def test_deliver_inserts_the_result_into_the_sleeping_batch(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        await _armed_sleep(agent, timer)
        model = _sleeping_model(agent)

        queue, _ = await agent.attach_subscriber()
        await agent.sleep.deliver(time.time(), SLEEP_WOKE)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        entry = agent.history.tool_results_of(model)
        assert [tr.tool_call_id for tr in entry.results] == ["call_1"]
        assert "Woke on schedule" in entry.results[0].content
        assert first_event(events, "tool_result")["tool"] == "sleep_until"

    async def test_a_second_sleep_call_in_the_batch_is_superseded(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        await _armed_sleep(agent, timer)
        model = _sleeping_model(agent, ids=("call_1", "call_2"))

        await agent.sleep.deliver(time.time(), SLEEP_WOKE)
        results = agent.history.tool_results_of(model).results
        assert "Superseded" in results[0].content
        assert "Woke on schedule" in results[1].content

    async def test_deliver_is_idempotent(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        await _armed_sleep(agent, timer)
        model = _sleeping_model(agent)
        await agent.sleep.deliver(time.time(), SLEEP_WOKE)
        await agent.sleep.deliver(time.time(), SLEEP_WOKE)
        assert len(agent.history.tool_results_of(model).results) == 1

    async def test_deliver_without_a_sleeping_call_does_nothing(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        agent.history.append(SystemMessage("sys"))
        await agent.sleep.deliver(0.0, SLEEP_WOKE)  # must not raise

    async def test_run_start_treats_an_armed_flag_as_a_user_interrupt(
        self, make_agent
    ):
        agent, timer = _arming_agent(make_agent)
        wake_at = await _armed_sleep(agent, timer)
        model = _sleeping_model(agent)

        queue, _ = await agent.attach_subscriber()
        await agent.sleep.on_run_start()
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert agent.sleep.until is None
        assert agent.name in timer.cancelled
        assert "Interrupted by a user message" in agent.history.tool_results_of(model).results[0].content
        assert first_event(events, "sleep_end") is not None

    async def test_run_start_honours_a_suspension_restored_from_disk(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        model = _sleeping_model(agent)
        # Restored instance: no in-memory flag, only the TimerService knows.
        timer.register(agent.name, 1234.0)

        await agent.sleep.on_run_start()
        assert agent.sleep.until is None
        assert agent.name in timer.cancelled
        assert "Interrupted" in agent.history.tool_results_of(model).results[0].content

    async def test_run_start_without_a_suspension_does_nothing(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        queue, _ = await agent.attach_subscriber()
        await agent.sleep.on_run_start()
        agent.detach_subscriber(queue)
        assert timer.cancelled == []
        assert await drain(queue) == []

    async def test_gate_ends_the_run_while_suspended(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        await _armed_sleep(agent, timer)
        assert await agent.sleep.gate(has_unread_user=False) is True
        assert agent.sleep.until is not None  # still armed for the wake-up run

    async def test_gate_cancels_the_suspension_when_a_user_message_arrived(
        self, make_agent
    ):
        agent, timer = _arming_agent(make_agent)
        await _armed_sleep(agent, timer)
        model = _sleeping_model(agent)

        queue, _ = await agent.attach_subscriber()
        assert await agent.sleep.gate(has_unread_user=True) is False
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert agent.sleep.until is None
        assert agent.name in timer.cancelled
        assert "cancelled" in agent.history.tool_results_of(model).results[0].content
        assert "sleep_end" in event_types(events)

    async def test_gate_is_open_when_not_suspended(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        assert await agent.sleep.gate(has_unread_user=False) is False

    async def test_hard_cancel_drops_the_armed_suspension(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        await _armed_sleep(agent, timer)
        queue, _ = await agent.attach_subscriber()
        await agent.sleep.on_hard_cancel()
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert agent.sleep.until is None
        assert agent.name in timer.cancelled
        assert first_event(events, "sleep_end") is not None

    async def test_hard_cancel_without_a_suspension_does_nothing(self, make_agent):
        agent, timer = _arming_agent(make_agent)
        await agent.sleep.on_hard_cancel()
        assert timer.cancelled == []

    async def test_wake_delivers_the_result_and_starts_a_run(self, make_agent, llm):
        agent, timer = _arming_agent(make_agent)
        wake_at = await _armed_sleep(agent, timer)
        model = _sleeping_model(agent)
        llm.text("continued after wake")
        queue, _ = await agent.attach_subscriber()

        await agent.sleep.wake(time.time())
        assert agent.is_running() is True  # flips before the first await completes
        await wait_for_idle(agent)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert agent.sleep.until is None
        assert "Woke on schedule" in agent.history.tool_results_of(model).results[0].content
        assert "sleep_end" in event_types(events)
        assert event_types(events)[-1] == "done"
        assert agent.history.raw[-1].content == "continued after wake"

    async def test_wake_on_cold_restored_agent_delivers_results_to_model(
        self, make_agent, llm
    ):
        agent, timer = _arming_agent(make_agent)
        wake_at = await _armed_sleep(agent, timer)
        _sleeping_model(agent)
        agent.history.save()

        # TimerService._do_wake pops pending before resume_from_sleep; a fresh
        # instance rebuilt from disk has no in-memory sleep or loop flags.
        assert timer.take(agent.name) == wake_at
        cold = make_agent(name=agent.name, timer_service=timer)
        assert cold.sleep.until is None

        llm.text("continued after cold wake")
        queue, _ = await cold.attach_subscriber()
        await cold.resume_from_sleep(wake_at, SLEEP_WOKE)
        await wait_for_idle(cold)
        events = await drain(queue)
        cold.detach_subscriber(queue)

        types = event_types(events)
        assert types[-1] == "done"
        assert "error" not in types
        assert len(llm.requests) == 1
        tool_messages = [
            m for m in llm.requests[0]["messages"] if m.get("role") == "tool"
        ]
        assert len(tool_messages) == 1
        assert tool_messages[0]["tool_call_id"] == "call_1"
        assert "Woken early" in tool_messages[0]["content"]
        assert cold.history.raw[-1].content == "continued after cold wake"

    async def test_abort_delivers_the_aborted_result_without_starting_a_run(
        self, make_agent, llm
    ):
        agent, timer = _arming_agent(make_agent)
        wake_at = await _armed_sleep(agent, timer)
        model = _sleeping_model(agent)

        queue, _ = await agent.attach_subscriber()
        await agent.sleep.abort(wake_at)
        events = await drain(queue)
        agent.detach_subscriber(queue)

        assert agent.sleep.until is None
        assert agent.is_running() is False
        assert "sleep_end" in event_types(events)
        content = agent.history.tool_results_of(model).results[0].content
        assert "interrupted by the user" in content


def _sleeping_model(agent, *, ids=("call_1",)) -> ModelMessage:
    """Append a model message carrying unanswered sleep_until calls."""
    agent.history.append(SystemMessage("sys"))
    model = ModelMessage()
    agent.history.append_model(model)
    model.tool_calls = [
        ToolCall(id=call_id, name="sleep_until", arguments='{"until": "+5m"}')
        for call_id in ids
    ]
    return model
