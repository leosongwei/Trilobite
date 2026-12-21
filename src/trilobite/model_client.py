"""The LLM endpoint client of one session.

Owns everything that describes *how to talk to the provider for this session*:
the httpx client, the api key/url, the model name and its limits
(``max_context_tokens``/``max_tokens``/``compaction_trigger_ratio``), the VLM
flag and the per-model ``extra_body``. Higher layers ask it for a completion
and no longer see HTTP details.

The streaming turn loop lives here too: :meth:`ModelClient.stream_turn` is the
single retry gate for every kind of bad stream (HTTP error, premature
disconnect, empty/truncated output contradicting ``finish_reason``) and is
given the message list plus an ``emit`` callback so it can discard a failed
attempt and replay the identical request without owning any session state.
See ``doc/product/llm_transport.md``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

import httpx

from src.trilobite.config import get_model, resolve_model_name
from src.trilobite.history import MessageList
from src.trilobite.llm_transport import (
    StreamAttemptError,
    build_request_headers,
    chat_completion_stream,
)
from src.trilobite.messages import ModelMessage, ToolCall

#: ``emit(event)`` publishes one stream event (the Agent's broker).
Emit = Callable[[dict], Awaitable[None]]


class ModelClient:
    """Talks to the OpenAI-compatible endpoint configured for one session."""

    def __init__(
        self,
        config: dict,
        session_id: str,
        model_name: str | None,
        log: logging.Logger,
    ):
        self.config = config
        self.log = log
        # The session's chosen model (display name from the ``models`` config
        # list). New sessions default to ``default_model``; a session restored
        # from disk carries its persisted choice, falling back to the default
        # when that name is no longer in the config. Subagents inherit the
        # parent's model at spawn time.
        self.model_name, self.model, self.enable_vl = "", "", False
        self.api_key, self.api_url, self.pretend_to_be_opencode = "", "", True
        self.max_context_tokens, self.max_tokens = 0, 0
        self.compaction_trigger_ratio = 0.0
        self.extra_body: dict[str, Any] = {}
        self._session_id = session_id
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10))
        self.apply_model(model_name)

    # ── model selection ──────────────────────────────────────────────────

    def apply_model(self, name: str | None) -> None:
        """Switch the effective model definition.

        Updates endpoint, key, limits, the VLM flag and the opencode-style
        base headers. Persisting the choice to ``session.json`` (and rebuilding
        the agent's system prompt) is the caller's job.
        """
        model_def = get_model(self.config, resolve_model_name(self.config, name))
        self.model_name = model_def.name
        self.model = model_def.model
        self.api_key = model_def.api_key
        self.enable_vl = model_def.enable_vl
        self.max_context_tokens = model_def.max_context
        self.max_tokens = model_def.max_tokens
        self.compaction_trigger_ratio = model_def.compaction_trigger_ratio
        self.extra_body = model_def.extra_body or {}
        self.pretend_to_be_opencode = model_def.pretend_to_be_opencode
        url = model_def.api_url.rstrip("/")
        if url != self.api_url:
            self.api_url = url
            self._http.base_url = url
        # Update opencode-style base headers when switching models.
        base_headers: dict[str, str] = {}
        if self.pretend_to_be_opencode:
            base_headers = {
                "User-Agent": "opencode/1.18.4",
                "x-session-affinity": self._session_id,
                "X-Session-Id": self._session_id,
            }
        self._http.headers.update(base_headers)
        for key in ["User-Agent", "x-session-affinity", "X-Session-Id"]:
            if not self.pretend_to_be_opencode and key in self._http.headers:
                del self._http.headers[key]

    async def aclose(self) -> None:
        """Release the underlying httpx client."""
        await self._http.aclose()

    # ── requests ─────────────────────────────────────────────────────────

    async def chat_completion(
        self,
        messages: list[dict],
        stream: bool = False,
        tools: list[dict] | None = None,
    ):
        """Make a chat completion request. Returns parsed JSON for non-stream,
        or an async generator of StreamChunk for stream."""
        body: dict = {"model": self.model, "messages": messages}
        if tools is not None:
            body["tools"] = tools
        body["stream"] = stream
        body["max_tokens"] = self.max_tokens
        # Model-specific extra fields (e.g. ``reasoning_effort``/``thinking``
        # for thinking models) are user-defined per model in ``extra_body``
        # and merged verbatim into the request body.
        body.update(self.extra_body)
        if stream:
            body["stream_options"] = {"include_usage": True}
            return chat_completion_stream(
                self._http,
                self.api_key,
                self.pretend_to_be_opencode,
                body,
                log=self.log,
            )
        else:
            headers = build_request_headers(
                self.api_key,
                pretend_to_be_opencode=self.pretend_to_be_opencode,
            )
            resp = await self._http.post("/chat/completions", json=body, headers=headers)
            resp.raise_for_status()
            return resp.json()

    async def stream_turn(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        model: ModelMessage,
        *,
        history: MessageList,
        emit: Emit,
        on_usage: Callable[[int], None],
        require_content: bool = True,
        skip_content_checks: bool = False,
    ) -> None:
        """Run one chat-completion stream into ``model``, retrying bad attempts.

        Unified retry mechanism for every kind of bad stream: any HTTP error,
        a premature disconnect (stream ended without a completion signal --
        neither a ``[DONE]`` marker nor a ``finish_reason``), or an empty
        completion (no content and no tool calls). A failed attempt's partial
        output -- possibly a broken thinking chain, a truncated reply, or
        tool-call fragments -- is discarded (``model`` was appended
        unpersisted by the caller) and the *identical* request is re-issued, so
        the retry is a clean replay of the same turn. Each retry broadcasts a
        ``status`` banner carrying the failure reason and a ``turn_restart``
        event, then backs off linearly starting at 5s, +5s each retry. After
        ``max_stream_retries`` attempts (config, default 10, total attempts
        including the first) the partial output is dropped and the last
        :class:`StreamAttemptError` is re-raised for the run's error path.

        The ``finish_reason`` is the provider's single authoritative
        declaration of what the turn contains, and the output must match it
        (mirroring the OpenAI SDK, which fires done events on the finish and
        treats ``length``/``content_filter`` finishes as invalid completions):
        ``tool_calls`` requires tool calls, ``stop`` requires non-thinking
        content, and tool calls require the ``tool_calls`` seal. Tool-call
        turns routinely ship with ``content: null`` (verified against qwen3.8
        via llama.cpp: reasoning deltas + ``finish_reason="tool_calls"`` +
        ``[DONE]``, no text), so calls alone satisfy that turn. Every mismatch
        -- half-baked calls, a seal without calls, stop without content,
        truncated or empty output -- discards the whole turn. Mismatches are
        retried except ``length`` truncations, which are deterministic (the
        identical request would hit the same token budget again) and fail
        immediately. ``require_content=False`` (interrupt summaries) skips
        these checks; ``skip_content_checks`` (compaction turns, whose tool
        calls are intercepted instead) does the same.

        ``model`` is reset in place on retry, so the caller's reference stays
        valid and history holds one clean open model message.
        """
        max_tries = max(1, int(self.config.get("max_stream_retries", 10)))
        tries = 0
        while True:
            tries += 1
            try:
                stream = await self.chat_completion(messages=messages, stream=True, tools=tools)
                last_finish = await self._drain_stream(
                    stream, model, emit=emit, on_usage=on_usage
                )
                if require_content and not skip_content_checks:
                    self._check_turn_against_finish(model, last_finish)
                # A successful request retires any retry banner shown so far:
                # the failure is over, and the next failure starts counting
                # from 1 again (the attempt counter is per-turn anyway).
                await emit({"type": "status", "text": ""})
                return
            except StreamAttemptError as e:
                self.log.warning(
                    "TURN stream try %d/%d failed: %s (think=%d content=%d calls=%d)",
                    tries, max_tries, e, len(model.think), len(model.content), len(model.tool_calls),
                )
                if not e.retryable or tries >= max_tries:
                    # Give up: either the failure is deterministic (length
                    # truncation -- a retry replays identically) or the retry
                    # budget is spent. Drop the failed attempt's partial
                    # output (never persisted) so the error state is clean and
                    # the next user message starts a fresh turn; surface the
                    # last error to the run handler.
                    history.remove(model)
                    history.close_model()
                    raise
                # Discard the partial attempt -- broken thinking, truncated
                # text, tool-call fragments -- and replay the same request.
                model.think = ""
                model.content = ""
                model.tool_calls = []
                history.remove(model)
                history.append_model(model)
                await emit({
                    "type": "status",
                    "text": f"⚠️ LLM request failed ({e}), retrying ({tries + 1}/{max_tries})...",
                })
                await emit({"type": "turn_restart"})
                # Linear backoff between attempts: 5s, then +5s each retry (5, 10, 15, ...).
                await asyncio.sleep(5 * tries)

    def _check_turn_against_finish(self, model: ModelMessage, last_finish: str | None) -> None:
        """Raise :class:`StreamAttemptError` unless the output matches the seal."""
        if model.tool_calls:
            # Tool calls need the ``tool_calls`` seal -- without it the calls
            # are half-baked (truncated arguments / protocol contradiction)
            # and never executed.
            if last_finish != "tool_calls":
                if last_finish == "length":
                    # Truncated arguments are deterministic: the identical
                    # request would truncate again, so no retry -- fail fast.
                    raise StreamAttemptError("tool calls truncated (length)", retryable=False)
                raise StreamAttemptError("incomplete tool calls")
        elif last_finish == "stop":
            # A "stop" finish declares a completed text reply: it must carry
            # non-thinking content.
            if not model.content:
                raise StreamAttemptError("stop without content")
        elif last_finish == "tool_calls":
            # A tool_calls seal with no calls at all: contradiction.
            raise StreamAttemptError("tool_calls finish without tool calls")
        elif not model.content:
            # length / content_filter / missing finish with nothing produced:
            # truncated (verified against qwen3.8: thinking hit the token
            # budget, content never started) or a plain empty completion.
            if last_finish == "length":
                # Truncated thinking is deterministic: the same request would
                # hit the same token budget again. No retry -- fail fast.
                raise StreamAttemptError("output truncated (length)", retryable=False)
            raise StreamAttemptError("empty response")

    async def _drain_stream(
        self,
        stream,
        model: ModelMessage,
        *,
        emit: Emit,
        on_usage: Callable[[int], None],
    ) -> str | None:
        """Consume one chat-completion stream into ``model``.

        Reasoning/text deltas are appended to the model message and forwarded
        to subscribers (``thinking``/``text`` events); tool-call fragments are
        accumulated into ``model.tool_calls``. Token usage carried by the
        stream is reported through ``on_usage``. Nothing touches disk here --
        the turn is persisted only after it is validated by the caller.

        Returns the last ``finish_reason`` seen on the stream (``None`` if the
        stream ended without one), which the caller uses to diagnose
        truncated/empty completions.

        Tool-call fragments are accumulated **per ``index``** (the chunk's
        ``tool_calls[0].index`` field): providers stream each parallel call's
        id/name once at its start and then only argument fragments, and while
        llama.cpp emits calls sequentially (each next call re-sends its id),
        others may interleave argument fragments of several calls. Keying the
        accumulator on the id alone would merge interleaved fragments into one
        call; keying on the index keeps each call's arguments separate, and
        the final list is emitted in index order. ``tool_stream`` events keep
        the old id-driven shape (a ``complete: True`` closes the previous
        bubble when a new id-bearing call starts streaming).
        """
        # index -> {id, name, args} accumulators.
        indexed: dict[int, dict[str, str]] = {}
        active_index: int | None = None
        last_finish: str | None = None

        async for chunk in stream:
            delta = chunk.choices[0].delta if chunk.choices else None

            # Capture real token usage from stream
            if chunk.usage:
                on_usage(chunk.usage.total_tokens)

            if chunk.choices:
                fr = chunk.choices[0].finish_reason
                if fr:
                    last_finish = fr

            if delta is None:
                continue

            if hasattr(delta, "reasoning_content") and delta.reasoning_content:
                model.think += delta.reasoning_content
                await emit({"type": "thinking", "text": delta.reasoning_content})

            if delta.content:
                model.content += delta.content
                await emit({"type": "text", "text": delta.content})

            if delta.tool_calls:
                for tc in delta.tool_calls:
                    entry = indexed.setdefault(tc.index, {"id": "", "name": "", "args": ""})
                    if tc.id:
                        entry["id"] = tc.id
                    if tc.function:
                        if tc.function.name:
                            entry["name"] = tc.function.name
                        if tc.function.arguments:
                            entry["args"] += tc.function.arguments
                    if tc.id and entry["name"] and active_index != tc.index:
                        # A new id-bearing call starts streaming: close the
                        # previous bubble (if any) and open this one.
                        if active_index is not None:
                            prev = indexed[active_index]
                            await emit({
                                "type": "tool_stream",
                                "tool_name": prev["name"],
                                "args": prev["args"],
                                "complete": True,
                            })
                        active_index = tc.index
                        await emit({
                            "type": "tool_stream",
                            "tool_name": entry["name"],
                            "args": "",
                            "complete": False,
                        })
                    elif (
                        tc.index == active_index
                        and entry["name"]
                        and tc.function
                        and tc.function.arguments
                    ):
                        await emit({
                            "type": "tool_stream",
                            "tool_name": entry["name"],
                            "args": entry["args"],
                            "complete": False,
                        })

        if active_index is not None:
            entry = indexed[active_index]
            await emit({
                "type": "tool_stream",
                "tool_name": entry["name"],
                "args": entry["args"],
                "complete": True,
            })
        for idx in sorted(indexed):
            entry = indexed[idx]
            if entry["id"]:
                model.tool_calls.append(ToolCall(
                    id=entry["id"],
                    name=entry["name"],
                    arguments=entry["args"],
                ))
        return last_finish
