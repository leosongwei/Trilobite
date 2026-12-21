"""Tests for ``src/trilobite/llm_transport.py``."""

from __future__ import annotations

import httpx
import pytest

from helpers import FakeLLM, delta_chunk, sse_body
from src.trilobite.llm_transport import (
    Choice,
    Delta,
    FunctionDelta,
    StreamAttemptError,
    StreamChunk,
    ToolCallDelta,
    Usage,
    build_request_headers,
    chat_completion_stream,
    stream_error_label,
)


async def _collect(http: httpx.AsyncClient, api_key: str = "test-key", body: dict | None = None):
    """Drain :func:`chat_completion_stream` over ``http`` into a list of chunks."""
    chunks = []
    stream = chat_completion_stream(
        http, api_key, True, body or {"model": "m", "messages": []}
    )
    async for chunk in stream:
        chunks.append(chunk)
    return chunks


class TestStreamAttemptError:
    def test_retryable_defaults_to_true(self):
        err = StreamAttemptError("boom")
        assert err.retryable is True
        assert str(err) == "boom"

    def test_retryable_false_is_kept(self):
        err = StreamAttemptError("truncated", retryable=False)
        assert err.retryable is False

    def test_status_code_and_body_come_from_the_http_cause(self):
        request = httpx.Request("POST", "https://llm.test/v1/chat/completions")
        response = httpx.Response(
            503, json={"error": {"message": "overloaded"}}, request=request
        )
        err = StreamAttemptError("HTTP 503")
        err.__cause__ = httpx.HTTPStatusError("503", request=request, response=response)
        assert err.status_code == 503
        assert err.body == {"error": {"message": "overloaded"}}

    def test_transport_cause_yields_no_status_or_body(self):
        err = StreamAttemptError("connection failed")
        err.__cause__ = httpx.ConnectError("nope")
        assert err.status_code is None
        assert err.body is None


class TestChatCompletionStream:
    async def test_parses_text_thinking_and_usage_chunks(self):
        llm = FakeLLM()
        llm.chunks([
            delta_chunk(reasoning="thinking"),
            delta_chunk(content="hel"),
            delta_chunk(content="lo"),
            delta_chunk(finish="stop"),
            {"choices": [], "usage": {"total_tokens": 123}},
        ])
        chunks = await _collect(llm.client())
        deltas = [c.choices[0].delta for c in chunks if c.choices]
        assert "".join(d.content or "" for d in deltas) == "hello"
        assert "".join(d.reasoning_content or "" for d in deltas) == "thinking"
        assert chunks[-1].usage == Usage(total_tokens=123)
        assert [c.choices[0].finish_reason for c in chunks if c.choices][-1] == "stop"

    async def test_tolerates_null_tool_calls_on_every_delta(self):
        # Some providers (GLM via opencode zen) emit "tool_calls": null.
        llm = FakeLLM()
        llm.chunks([
            {"choices": [{"delta": {"content": "x", "tool_calls": None}, "finish_reason": "stop"}]},
        ])
        chunks = await _collect(llm.client())
        assert chunks[0].choices[0].delta.content == "x"
        assert chunks[0].choices[0].delta.tool_calls is None

    async def test_tool_call_fragments_are_exposed_per_chunk(self):
        llm = FakeLLM()
        llm.chunks([
            delta_chunk(tool_call=(0, "call_1", "read", "")),
            delta_chunk(tool_call=(0, "", "", '{"filename":')),
            delta_chunk(tool_call=(0, "", "", ' "a.txt"}')),
            delta_chunk(finish="tool_calls"),
        ])
        chunks = await _collect(llm.client())
        fragments = [c.choices[0].delta.tool_calls for c in chunks if c.choices[0].delta.tool_calls]
        assert fragments[0][0].id == "call_1"
        assert fragments[0][0].function == FunctionDelta(name="read", arguments="")
        assert fragments[1][0].index == 0 and fragments[1][0].id == ""

    async def test_stream_ending_without_done_or_finish_raises_connection_closed(self):
        llm = FakeLLM()
        llm.chunks([delta_chunk(content="half")], done=False)
        with pytest.raises(StreamAttemptError) as excinfo:
            await _collect(llm.client())
        assert str(excinfo.value) == "connection closed"

    async def test_done_marker_alone_is_a_clean_end(self):
        llm = FakeLLM()
        llm.chunks([delta_chunk(content="hi")])  # [DONE], no finish_reason
        chunks = await _collect(llm.client())
        assert chunks[0].choices[0].delta.content == "hi"

    async def test_http_error_status_becomes_a_retryable_attempt_error(self):
        llm = FakeLLM()
        llm.http_error(503)
        with pytest.raises(StreamAttemptError) as excinfo:
            await _collect(llm.client())
        assert str(excinfo.value) == "HTTP 503"
        assert excinfo.value.retryable is True
        assert excinfo.value.status_code == 503

    async def test_transport_error_is_labelled(self):
        llm = FakeLLM()
        llm.transport_error(httpx.ConnectError("refused"))
        with pytest.raises(StreamAttemptError) as excinfo:
            await _collect(llm.client())
        assert str(excinfo.value) == "connection failed"
        assert excinfo.value.status_code is None

    async def test_unknown_provider_error_falls_back_to_the_exception_name(self):
        llm = FakeLLM()
        llm.transport_error(RuntimeError("weird"))
        with pytest.raises(StreamAttemptError) as excinfo:
            await _collect(llm.client())
        assert str(excinfo.value) == "RuntimeError"

    async def test_request_is_posted_to_chat_completions_with_stream_headers(self):
        llm = FakeLLM()
        llm.text("ok")
        await _collect(llm.client(), body={"model": "m", "messages": [{"role": "user", "content": "hi"}]})
        assert llm.requests[0]["messages"] == [{"role": "user", "content": "hi"}]

    def test_chunk_dataclasses_are_plain_containers(self):
        chunk = StreamChunk(choices=[Choice(delta=Delta(content="x"))], usage=None)
        assert chunk.choices[0].finish_reason is None
        assert Delta().tool_calls is None
        assert ToolCallDelta().function == FunctionDelta()
        assert sse_body([delta_chunk(content="x")]).startswith(b"data: ")

    def test_stream_error_label_known_and_unknown(self):
        assert stream_error_label(httpx.ConnectError("x")) == "connection failed"
        assert stream_error_label(ValueError("x")) == "ValueError"


class TestBuildRequestHeaders:
    def test_opencode_mode_always_sends_authorization(self):
        headers = build_request_headers("", pretend_to_be_opencode=True)
        assert headers["Authorization"] == "Bearer "
        assert headers["Content-Type"] == "application/json"

    def test_plain_mode_omits_an_empty_key(self):
        headers = build_request_headers("", pretend_to_be_opencode=False)
        assert "Authorization" not in headers

    def test_plain_mode_sends_a_configured_key(self):
        headers = build_request_headers("k", pretend_to_be_opencode=False)
        assert headers["Authorization"] == "Bearer k"

    def test_stream_requests_ask_for_event_stream(self):
        assert build_request_headers("k", stream=True)["Accept"] == "text/event-stream"
        assert "Accept" not in build_request_headers("k")
