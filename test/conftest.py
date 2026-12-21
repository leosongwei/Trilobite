"""Shared pytest fixtures for the backend test suite.

``llm`` patches ``httpx.AsyncClient`` on the httpx module itself (not on an
import site inside the project) so every client constructed during the test --
including subagents' in ``_create_child`` -- is served by the scripted fake
and the suite never touches the network.
"""

from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any

import httpx
import pytest

from helpers import FakeLLM, minimal_config
from src.trilobite import file_access
from src.trilobite.agent import Agent
from src.trilobite.agent_primary import PrimaryAgent
from src.trilobite.agent_subagent import SubagentAgent
from src.trilobite.agent_wbs import WbsAgent


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> FakeLLM:
    """Scripted LLM wired into every ``httpx.AsyncClient`` built in the test."""
    fake = FakeLLM()
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: fake.client(**kwargs))
    return fake


@pytest.fixture
def config() -> dict:
    """Minimal config matching ``config_example/config.yaml``'s shape."""
    return minimal_config()


@pytest.fixture
def no_implicit_tmp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the implicit ``/tmp`` allow (permission-prompt tests).

    ``resolve_file_path`` treats anything under the host's ``/tmp`` as
    pre-approved, and the pytest temp dir lives there -- so a test that wants
    a genuine out-of-workspace path must turn that shortcut off.
    """
    monkeypatch.setattr(file_access, "_HOST_TMP", Path("/nonexistent-trili-tmp"))


@pytest.fixture
def make_agent(tmp_path, config, llm):
    """Factory building an Agent inside ``tmp_path`` (no shared state).

    ``use_bwrap`` defaults to False so real tool calls run directly against
    the temp working directory.
    """
    counter = itertools.count(1)

    def _make(**kwargs: Any) -> Agent:
        name = kwargs.pop("name", f"ses_{next(counter)}")
        work = tmp_path / "work"
        work.mkdir(parents=True, exist_ok=True)
        session_dir = tmp_path / "sessions" / name
        session_dir.mkdir(parents=True, exist_ok=True)
        kwargs.setdefault("use_bwrap", False)
        cls = kwargs.pop("agent_class", None)
        if cls is None:
            if kwargs.get("subagent_type"):
                cls = SubagentAgent
            elif kwargs.get("wbs_role"):
                cls = WbsAgent
            else:
                cls = PrimaryAgent
        return cls(
            name=name,
            working_dir=str(work),
            session_dir=session_dir,
            config=config,
            **kwargs,
        )

    return _make
