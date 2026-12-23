"""OpenAI-compatible streaming chat-completions transport.

The wire layer only: build request headers, open the SSE stream, parse chunk
payloads into typed deltas and turn every kind of failure into a single
:class:`StreamAttemptError`. No session state lives here -- the caller
(:class:`~src.trilobite.model_client.ModelClient`) owns retries, token
accounting and the message being assembled. See ``doc/product/llm_transport.md``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field

import httpx


# ── thin SSE-chunk wrappers (mirror OpenAI SDK shapes) ──────────────────────


@dataclass
class FunctionDelta:
    """Function name / argument fragment inside a streamed tool call."""

    name: str = ""
    arguments: str = ""


@dataclass
class ToolCallDelta:
    """One streamed tool call; fragments arrive across several chunks."""

    index: int = 0
    id: str = ""
    function: FunctionDelta = field(default_factory=FunctionDelta)


@dataclass
class Delta:
    """The per-chunk content delta (text, thinking, tool-call fragments)."""

    content: str | None = None
    reasoning_content: str | None = None
    tool_calls: list[ToolCallDelta] | None = None


@dataclass
class Choice:
    delta: Delta = field(default_factory=Delta)
    finish_reason: str | None = None


@dataclass
class Usage:
    total_tokens: int = 0


@dataclass
class StreamChunk:
    """One parsed SSE chunk: its choices plus optional token usage."""

    choices: list[Choice] = field(default_factory=list)
    usage: Usage | None = None


class StreamAttemptError(Exception):
    """A chat-completion stream attempt failed.

    Unified failure signal for every kind of bad stream: any HTTP error
    (status or transport), a premature disconnect (stream ended without a
    ``[DONE]`` marker and without a finish reason), and completions whose
    output contradicts the ``finish_reason`` declaration (half-baked tool
    calls, stop without content, truncated or empty output). The turn's
    partial output is discarded and the identical request is retried; the
    exception only surfaces after all attempts are exhausted.

    ``retryable=False`` marks failures that are deterministic and therefore
    not worth re-issuing: a ``length`` truncation replays identically (same
    request, same ``max_tokens`` budget, same thinking length), so the turn
    fails immediately instead of burning the retry budget.
    """

    def __init__(self, reason: str, *, retryable: bool = True):
        super().__init__(reason)
        self.retryable = retryable

    @property
    def status_code(self) -> int | None:
        cause = self.__cause__
        if isinstance(cause, httpx.HTTPStatusError):
            return cause.response.status_code
        return None

    @property
    def body(self) -> dict | None:
        cause = self.__cause__
        if isinstance(cause, httpx.HTTPStatusError):
            try:
                return cause.response.json()
            except Exception:
                return None
        return None


# Provider error → short banner label (shown in the retry status event).
STREAM_ERROR_LABELS: dict[type[Exception], str] = {
    httpx.ConnectError: "connection failed",
    httpx.ConnectTimeout: "connect timed out",
    httpx.ReadTimeout: "read timed out",
    httpx.WriteTimeout: "write timed out",
    httpx.ReadError: "connection interrupted",
    httpx.RemoteProtocolError: "connection interrupted",
    httpx.LocalProtocolError: "protocol error",
    httpx.DecodingError: "decode failed",
    httpx.PoolTimeout: "pool timeout",
}


def stream_error_label(err: Exception) -> str:
    """Short human-readable label for a stream transport error."""
    return STREAM_ERROR_LABELS.get(type(err), type(err).__name__)


def build_request_headers(
    api_key: str,
    *,
    pretend_to_be_opencode: bool = True,
    stream: bool = False,
) -> dict:
    """Build request headers for an OpenAI-compatible chat completion.

    When ``pretend_to_be_opencode`` is false we use a minimal standard header
    set.  An empty ``api_key`` omits the ``Authorization`` header entirely,
    which is needed for local servers (e.g. llama.cpp) that do not expect a
    ``Bearer`` token.
    """
    headers: dict[str, str] = {
        "Content-Type": "application/json",
    }
    if stream:
        headers["Accept"] = "text/event-stream"
    # In opencode mode we always send Authorization (even with an empty key)
    # for backwards compatibility.  In plain mode we only send it when a key
    # is configured, which lets local servers like llama.cpp omit the header.
    if pretend_to_be_opencode or api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


async def chat_completion_stream(
    http: httpx.AsyncClient,
    api_key: str,
    pretend_to_be_opencode: bool,
    body: dict,
    log: logging.Logger | None = None,
):
    """Stream SSE chunks from an OpenAI-compatible chat/completions endpoint."""
    headers = build_request_headers(api_key, pretend_to_be_opencode=pretend_to_be_opencode, stream=True)
    if log:
        log.info("STREAM request model=%s messages=%d tools=%d reasoning=%s max_tokens=%s",
                 body.get("model"), len(body.get("messages", [])),
                 len(body.get("tools", []) or []), body.get("reasoning_effort"), body.get("max_tokens"))
    chunk_count = 0
    finish_reasons: list[str | None] = []
    try:
        async with http.stream(
            "POST",
            "/chat/completions",
            json=body,
            headers=headers,
        ) as response:
            if log:
                log.info("STREAM response status=%s content-type=%s",
                         response.status_code, response.headers.get("content-type"))
            response.raise_for_status()
            done_seen = False
            async for line in response.aiter_lines():
                if log:
                    log.debug("STREAM raw> %s", line[:800])
                if not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str == "[DONE]":
                    done_seen = True
                    if log:
                        log.info("STREAM [DONE] after %d chunks, finish_reasons=%s",
                                 chunk_count, finish_reasons)
                    break
                try:
                    data = json.loads(data_str)
                    choices = []
                    for c in data.get("choices", []):
                        d = c.get("delta", {})
                        tc_list = []
                        # Some providers (e.g. GLM via opencode zen) emit
                        # ``"tool_calls": null`` on every delta chunk. Unlike a
                        # missing key, ``dict.get(..., [])`` returns ``None``
                        # here (key present, value null) and iterating it
                        # raises TypeError. ``... or []`` covers both cases.
                        for t in (d.get("tool_calls") or []):
                            tc_list.append(ToolCallDelta(
                                index=t.get("index", 0),
                                id=t.get("id", ""),
                                function=FunctionDelta(
                                    name=t.get("function", {}).get("name", ""),
                                    arguments=t.get("function", {}).get("arguments", ""),
                                ),
                            ))
                        fr = c.get("finish_reason")
                        choices.append(Choice(
                            delta=Delta(
                                content=d.get("content"),
                                reasoning_content=d.get("reasoning_content"),
                                tool_calls=tc_list if tc_list else None,
                            ),
                            finish_reason=fr,
                        ))
                    usage_raw = data.get("usage")
                    usage = Usage(total_tokens=usage_raw.get("total_tokens", 0)) if usage_raw else None
                    chunk_count += 1
                    if log:
                        for idx, ch in enumerate(choices):
                            dlt = ch.delta
                            log.debug("STREAM chunk#%d c[%d] finish=%s content=%d reasoning=%d tc=%d",
                                      chunk_count, idx, ch.finish_reason,
                                      len(dlt.content) if dlt.content else 0,
                                      len(dlt.reasoning_content) if dlt.reasoning_content else 0,
                                      len(dlt.tool_calls) if dlt.tool_calls else 0)
                            if ch.finish_reason:
                                finish_reasons.append(ch.finish_reason)
                    yield StreamChunk(choices=choices, usage=usage)
                except json.JSONDecodeError:
                    if log:
                        log.warning("STREAM json decode error: %s", data_str[:200])
                    continue
            if not done_seen and not finish_reasons:
                # The connection closed without a [DONE] marker and without a
                # finish reason -- the provider died mid-stream (broken
                # thinking chain, truncated output). Retryable.
                if log:
                    log.warning("STREAM ended WITHOUT [DONE] after %d chunks, finish_reasons=%s",
                                chunk_count, finish_reasons)
                raise StreamAttemptError("connection closed")
    except StreamAttemptError:
        raise
    except asyncio.CancelledError:
        raise
    except httpx.HTTPStatusError as e:
        # Any HTTP error (503, 429, 400, ...) is worth a retry: flaky
        # providers degrade with transient errors, and the retry cap bounds
        # the damage of a genuinely broken request.
        if log:
            log.warning("STREAM HTTP error: %r", e)
        raise StreamAttemptError(f"HTTP {e.response.status_code}") from e
    except httpx.HTTPError as e:
        if log:
            log.warning("STREAM transport error: %r", e)
        raise StreamAttemptError(stream_error_label(e)) from e
    except Exception as e:
        if log:
            log.exception("STREAM error: %r", e)
        raise StreamAttemptError(type(e).__name__) from e
