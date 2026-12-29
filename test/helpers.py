"""Test doubles and async helpers shared by the backend test suite.

``FakeLLM`` replaces the chat-completions endpoint with a scripted queue of
SSE streams / errors over ``httpx.MockTransport``, so the suite never touches
the network and every request body is recorded for assertions.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
from typing import Any, Callable

import httpx

from src.trilobite.agent import Agent
from src.trilobite.messages import ModelMessage, UserMessage

#: Captured before any fixture patches ``httpx.AsyncClient`` (the fake client
#: must build a real one without recursing through the patch).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

#: A real (2x2) PNG. Image tests need decodable bytes: uploads are normalized.
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGP8z8DAwMDAxMDAwMDAAAANHQEDasKb6QAAAABJRU5ErkJggg=="
)


def png_data_url() -> str:
    """The test PNG wrapped as the base64 data URL the upload endpoints take."""
    return "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()


# ── fake OpenAI-compatible endpoint ────────────────────────────────────────


def _chunk(
    *,
    content: str | None = None,
    reasoning: str | None = None,
    finish: str | None = None,
    tool_call: tuple[int, str, str, str] | None = None,
) -> dict:
    """One SSE chunk's JSON payload (OpenAI delta shape)."""
    delta: dict[str, Any] = {}
    if content is not None:
        delta["content"] = content
    if reasoning is not None:
        delta["reasoning_content"] = reasoning
    if tool_call is not None:
        index, call_id, name, arguments = tool_call
        delta["tool_calls"] = [{
            "index": index,
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        }]
    return {"choices": [{"delta": delta, "finish_reason": finish}]}


def sse_body(chunks: list[dict], *, done: bool = True) -> bytes:
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    if done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def delta_chunk(
    content: str | None = None,
    reasoning: str | None = None,
    finish: str | None = None,
    tool_call: tuple[int, str, str, str] | None = None,
) -> dict:
    """Public alias of the chunk builder (for raw-stream tests)."""
    return _chunk(content=content, reasoning=reasoning, finish=finish, tool_call=tool_call)


class FakeLLM:
    """Scripted chat/completions endpoint.

    Scripting methods append one reply each: ``text``/``tool_calls`` build a
    successful stream, ``chunks`` gives raw control, ``http_error`` /
    ``transport_error`` stage a failure. ``requests`` records every request
    body in arrival order.
    """

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self._script: list[Callable[[httpx.Request], httpx.Response]] = []
        self._call_ids = itertools.count(1)

    # ── scripting ──

    def chunks(self, chunks: list[dict], *, done: bool = True) -> None:
        body = sse_body(chunks, done=done)
        self._script.append(
            lambda request: httpx.Response(
                200, content=body, headers={"content-type": "text/event-stream"}
            )
        )

    def text(
        self,
        content: str = "",
        *,
        think: str | None = None,
        finish: str | None = "stop",
        usage: int | None = None,
    ) -> None:
        """A successful text-only reply."""
        chunks: list[dict] = []
        if think:
            chunks.append(_chunk(reasoning=think))
        if content:
            chunks.append(_chunk(content=content))
        chunks.append(_chunk(finish=finish))
        if usage is not None:
            chunks.append({"choices": [], "usage": {"total_tokens": usage}})
        self.chunks(chunks)

    def tool_calls(
        self,
        calls: list[tuple[str, dict]],
        *,
        content: str = "",
        finish: str | None = "tool_calls",
        usage: int | None = None,
    ) -> None:
        """A reply that calls tools (``(name, arguments_dict)`` pairs)."""
        chunks: list[dict] = []
        if content:
            chunks.append(_chunk(content=content))
        for index, (name, args) in enumerate(calls):
            call_id = f"call_{next(self._call_ids)}"
            chunks.append(_chunk(tool_call=(index, call_id, name, json.dumps(args))))
        chunks.append(_chunk(finish=finish))
        if usage is not None:
            chunks.append({"choices": [], "usage": {"total_tokens": usage}})
        self.chunks(chunks)

    def http_error(self, status: int = 500, body: dict | None = None) -> None:
        payload = body or {"error": {"message": f"provider error {status}", "type": "server_error"}}
        self._script.append(lambda request: httpx.Response(status, json=payload))

    def json_reply(self, payload: dict, status: int = 200) -> None:
        """A non-streaming completion response."""
        self._script.append(lambda request: httpx.Response(status, json=payload))

    def transport_error(self, exc: Exception) -> None:
        def _raise(request: httpx.Request) -> httpx.Response:
            raise exc

        self._script.append(_raise)

    # ── transport ──

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content or b"{}"))
        if not self._script:
            raise AssertionError(
                f"FakeLLM has no scripted reply left for request #{len(self.requests)}"
            )
        return self._script.pop(0)(request)

    def client(self, **kwargs: Any) -> httpx.AsyncClient:
        """An ``httpx.AsyncClient`` serving :meth:`_handle`."""
        return _REAL_ASYNC_CLIENT(
            transport=httpx.MockTransport(self._handle),
            base_url=kwargs.get("base_url", "https://llm.test/v1"),
        )


# ── fake TimerService ──────────────────────────────────────────────────────


class FakeTimerService:
    """In-memory stand-in for ``TimerService`` (the sleep_until service).

    Records registered suspensions and cancellations; ``tick`` is the test's
    own job (it calls ``agent.resume_from_sleep`` / ``interrupt_sleep``
    directly, which is exactly what the real service's tick does).
    """

    def __init__(self) -> None:
        self.registered: dict[str, float] = {}
        self.cancelled: list[str] = []

    def register(self, name: str, wake_at: float) -> None:
        self.registered[name] = wake_at

    def cancel(self, name: str) -> None:
        self.cancelled.append(name)
        self.registered.pop(name, None)

    def is_sleeping(self, name: str) -> bool:
        return name in self.registered

    def sleep_until(self, name: str) -> float | None:
        return self.registered.get(name)

    def take(self, name: str) -> float | None:
        """Drop the pending suspension and return its target (what ``wake`` does)."""
        return self.registered.pop(name, None)


# ── stream helpers ─────────────────────────────────────────────────────────


async def drain(queue: asyncio.Queue) -> list[dict]:
    """Pop everything currently queued (no waiting)."""
    out: list[dict] = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


async def wait_for_idle(agent: Agent, timeout: float = 5.0) -> None:
    """Wait until the agent's current run has finished."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        task = getattr(agent, "_task", None)
        if task is not None and not task.done():
            remaining = max(0.0, deadline - loop.time())
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception:
                pass
            continue
        if not agent.is_running():
            return
        if loop.time() > deadline:
            raise AssertionError(f"agent {agent.name} did not become idle in time")
        await asyncio.sleep(0)


async def wait_for_event(
    queue: asyncio.Queue, event_type: str, *, timeout: float = 5.0
) -> tuple[dict, list[dict]]:
    """Read from ``queue`` until an event of ``event_type`` shows up.

    Returns the matching event plus every event skipped on the way (in order).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    seen: list[dict] = []
    while True:
        remaining = max(0.0, deadline - loop.time())
        try:
            event = await asyncio.wait_for(queue.get(), timeout=remaining)
        except asyncio.TimeoutError:
            raise AssertionError(
                f"no {event_type!r} event within {timeout}s; saw {event_types(seen)}"
            ) from None
        if event.get("type") == event_type:
            return event, seen
        seen.append(event)


async def run_and_collect(agent: Agent, message: str) -> list[dict]:
    """Start a run on ``agent``, wait for it to finish, return all its events."""
    queue, _snapshot = await agent.attach_subscriber()
    await agent.start(message)
    await wait_for_idle(agent)
    events = await drain(queue)
    agent.detach_subscriber(queue)
    return events


def tool_names(agent: Agent) -> set[str]:
    """Names of the tool definitions the agent's policy advertises."""
    return {
        d["function"]["name"]
        for d in agent.permission.filter_definitions(enable_vl=agent.enable_vl)
    }


def models_of(agent: Agent) -> list[ModelMessage]:
    """The model messages in the agent's history (in order)."""
    return [m for m in agent.history.raw if isinstance(m, ModelMessage)]


def users_of(agent: Agent) -> list[UserMessage]:
    """The user messages in the agent's history (in order)."""
    return [m for m in agent.history.raw if isinstance(m, UserMessage)]


def event_types(events: list[dict]) -> list[str]:
    return [e.get("type", "") for e in events]


def first_event(events: list[dict], event_type: str) -> dict | None:
    for e in events:
        if e.get("type") == event_type:
            return e
    return None


def tool_results(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "tool_result"]


def minimal_config(**overrides: Any) -> dict:
    """The config dict the fixtures build on (``config_example`` shapes)."""
    cfg: dict[str, Any] = {
        "models": [
            {
                "name": "test-model",
                "model": "test-model",
                "api_key": "test-key",
                "api_url": "https://llm.test/v1",
                "max_context": 100_000,
                "max_tokens": 4096,
                "compaction_trigger_ratio": 0.7,
            }
        ],
        "default_model": "test-model",
        "log_level": "ERROR",
        "max_stream_retries": 3,
        "max_auto_sessions": 4,
        "skill_dirs": [],
        "allowed_dirs": [],
    }
    cfg.update(overrides)
    return cfg
