"""Tests for ``src/trilobite/model_client.py``."""

from __future__ import annotations

import asyncio
import logging

import pytest

from helpers import FakeLLM, minimal_config
from src.trilobite.history import MessageList
from src.trilobite.llm_transport import StreamAttemptError
from src.trilobite.messages import ModelMessage
from src.trilobite.model_client import ModelClient


def _client(llm: FakeLLM, config: dict | None = None, model_name: str | None = None) -> ModelClient:
    return ModelClient(
        config or minimal_config(),
        "ses_test",
        model_name,
        logging.getLogger("test.model_client"),
    )


class _Emit:
    """Collects the stream events a ``stream_turn`` emits."""

    def __init__(self) -> None:
        self.events: list[dict] = []

    async def __call__(self, event: dict) -> None:
        self.events.append(event)

    @property
    def types(self) -> list[str]:
        return [e.get("type", "") for e in self.events]


class TestModelClient:
    def test_reads_the_default_model_definition(self, llm):
        client = _client(llm)
        assert client.model_name == "test-model"
        assert client.model == "test-model"
        assert client.api_key == "test-key"
        assert client.api_url == "https://llm.test/v1"
        assert client.max_context_tokens == 100_000
        assert client.max_tokens == 4096
        assert client.compaction_trigger_ratio == 0.7
        assert client.enable_vl is False
        assert client.extra_body == {}

    def test_unknown_model_name_falls_back_to_the_default(self, llm):
        client = _client(llm, model_name="gone-model")
        assert client.model_name == "test-model"

    async def test_stream_request_carries_extra_body_and_usage_option(self, llm):
        config = minimal_config()
        config["models"][0]["extra_body"] = {"reasoning_effort": "max"}
        client = _client(llm, config)
        llm.text("hi", usage=7)
        stream = await client.chat_completion([{"role": "user", "content": "hi"}], stream=True)
        chunks = [c async for c in stream]
        request = llm.requests[0]
        assert request["reasoning_effort"] == "max"
        assert request["stream"] is True
        assert request["stream_options"] == {"include_usage": True}
        assert request["max_tokens"] == 4096
        assert chunks[-1].usage.total_tokens == 7

    async def test_non_stream_request_returns_parsed_json(self, llm):
        client = _client(llm)
        llm.json_reply({"choices": [{"message": {"content": "hey"}}]})
        result = await client.chat_completion([{"role": "user", "content": "hi"}])
        assert result["choices"][0]["message"]["content"] == "hey"
        assert llm.requests[0]["stream"] is False

    def test_apply_model_switches_endpoint_limits_and_headers(self, llm):
        config = minimal_config()
        config["models"].append({
            "name": "plain",
            "model": "plain-wire",
            "api_key": "other-key",
            "api_url": "https://plain.test/v1",
            "enable_vl": True,
            "max_context": 2000,
            "max_tokens": 100,
            "compaction_trigger_ratio": 0.5,
            "pretend_to_be_opencode": False,
        })
        client = _client(llm, config)
        assert client._http.headers.get("x-session-affinity") == "ses_test"

        client.apply_model("plain")
        assert client.model_name == "plain"
        assert client.model == "plain-wire"
        assert client.api_key == "other-key"
        assert client.enable_vl is True
        assert client.max_context_tokens == 2000
        assert client.max_tokens == 100
        assert client.compaction_trigger_ratio == 0.5
        assert str(client._http.base_url).rstrip("/") == "https://plain.test/v1"
        # plain mode drops the opencode-style headers
        assert "x-session-affinity" not in client._http.headers
        assert "X-Session-Id" not in client._http.headers

    async def test_stream_turn_collects_content_tool_calls_and_usage(self, llm):
        client = _client(llm)
        llm.tool_calls([("read", {"filename": "a.txt"})], usage=55)
        history = MessageList(_tmp_history())
        model = ModelMessage()
        history.append_model(model)
        emit, used = _Emit(), []
        await client.stream_turn(
            [{"role": "user", "content": "hi"}],
            [{"type": "function", "function": {"name": "read"}}],
            model,
            history=history,
            emit=emit,
            on_usage=used.append,
        )
        assert used == [55]
        assert model.tool_calls[0].name == "read"
        assert model.tool_calls[0].arguments == '{"filename": "a.txt"}'
        assert "tool_stream" in emit.types
        assert emit.events[-1] == {"type": "status", "text": ""}

    async def test_stream_turn_retries_and_discards_the_partial_attempt(
        self, llm, monkeypatch
    ):
        client = _client(llm)
        llm.http_error(500)
        llm.text("recovered")
        _fast_sleep(monkeypatch)
        history = MessageList(_tmp_history())
        model = ModelMessage()
        history.append_model(model)
        emit = _Emit()
        await client.stream_turn(
            [{"role": "user", "content": "hi"}], None, model,
            history=history, emit=emit, on_usage=lambda n: None,
        )
        assert len(llm.requests) == 2
        assert llm.requests[0] == llm.requests[1]
        assert model.content == "recovered"
        assert len([m for m in history.raw if isinstance(m, ModelMessage)]) == 1
        assert "turn_restart" in emit.types
        assert any("retrying" in e.get("text", "") for e in emit.events)

    async def test_stream_turn_gives_up_after_max_retries(self, llm, monkeypatch):
        config = minimal_config(max_stream_retries=2)
        client = _client(llm, config)
        llm.http_error(503)
        llm.http_error(503)
        _fast_sleep(monkeypatch)
        history = MessageList(_tmp_history())
        model = ModelMessage()
        history.append_model(model)
        with pytest.raises(StreamAttemptError):
            await client.stream_turn(
                [{"role": "user", "content": "hi"}], None, model,
                history=history, emit=_Emit(), on_usage=lambda n: None,
            )
        assert len(llm.requests) == 2
        assert [m for m in history.raw if isinstance(m, ModelMessage)] == []

    async def test_length_truncation_fails_fast(self, llm):
        client = _client(llm)
        llm.chunks([{"choices": [{"delta": {"reasoning_content": "x"}, "finish_reason": "length"}]}])
        history = MessageList(_tmp_history())
        model = ModelMessage()
        history.append_model(model)
        with pytest.raises(StreamAttemptError) as excinfo:
            await client.stream_turn(
                [{"role": "user", "content": "hi"}], None, model,
                history=history, emit=_Emit(), on_usage=lambda n: None,
            )
        assert str(excinfo.value) == "output truncated (length)"
        assert excinfo.value.retryable is False
        assert len(llm.requests) == 1

    async def test_tool_calls_without_the_seal_are_rejected(self, llm):
        client = _client(llm, minimal_config(max_stream_retries=1))
        llm.chunks([
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "c1", "function": {"name": "read", "arguments": "{}"}}
            ]}, "finish_reason": "stop"}]},
        ])
        history = MessageList(_tmp_history())
        model = ModelMessage()
        history.append_model(model)
        with pytest.raises(StreamAttemptError) as excinfo:
            await client.stream_turn(
                [{"role": "user", "content": "hi"}], None, model,
                history=history, emit=_Emit(), on_usage=lambda n: None,
            )
        assert str(excinfo.value) == "incomplete tool calls"
        assert len(llm.requests) == 1

    async def test_skip_content_checks_accepts_an_unsealed_turn(self, llm):
        client = _client(llm)
        llm.chunks([{"choices": [{"delta": {}, "finish_reason": None}]}])
        history = MessageList(_tmp_history())
        model = ModelMessage()
        history.append_model(model)
        await client.stream_turn(
            [{"role": "user", "content": "hi"}], None, model,
            history=history, emit=_Emit(), on_usage=lambda n: None,
            skip_content_checks=True,
        )
        assert model.content == ""

    async def test_require_content_false_keeps_an_empty_summary(self, llm):
        client = _client(llm)
        llm.chunks([{"choices": [{"delta": {"thinking": "x"}, "finish_reason": "length"}]}])
        history = MessageList(_tmp_history())
        model = ModelMessage()
        history.append_model(model)
        await client.stream_turn(
            [{"role": "user", "content": "hi"}], None, model,
            history=history, emit=_Emit(), on_usage=lambda n: None,
            require_content=False,
        )
        assert model.content == ""

    async def test_aclose_closes_the_http_client(self, llm):
        client = _client(llm)
        await client.aclose()
        assert client._http.is_closed


def _tmp_history():
    import tempfile
    from pathlib import Path

    return Path(tempfile.mkdtemp()) / "history.json"


def _fast_sleep(monkeypatch):
    real_sleep = asyncio.sleep

    async def _no_backoff(delay, *args, **kwargs):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _no_backoff)
