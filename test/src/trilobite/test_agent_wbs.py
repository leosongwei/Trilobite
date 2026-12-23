"""Behavioral tests for ``src/trilobite/agent_wbs.py``."""

from __future__ import annotations

from helpers import tool_names
from src.trilobite.agent_primary import PrimaryAgent
from src.trilobite.agent_wbs import WbsAgent
from src.trilobite.permission import WbsAgentPermission
from src.trilobite.prompts import SYSTEM_PROMPT, wbs_system_prompt


def wbs_agent(make_agent, **kwargs):
    kwargs.setdefault("wbs_role", "coder")
    return make_agent(**kwargs)


class TestWbsAgent:
    def test_is_a_primary_session_with_its_own_kind_facts(self, make_agent):
        agent = wbs_agent(make_agent)
        assert isinstance(agent, WbsAgent)
        assert isinstance(agent, PrimaryAgent)  # same file tools + spawning
        assert agent.kind == "wbs"
        assert agent.is_auto_session is True  # a lane session burns a quota slot
        assert agent.wbs_tool_kind == "wbs"
        assert agent.wbs_role == "coder"
        assert agent.wbs_lane == "coder"  # defaults to the role

    def test_lane_and_owner_are_recorded(self, make_agent):
        agent = wbs_agent(make_agent, wbs_role="coder", wbs_lane="aaa", wbs_owner_wi=7)
        assert agent.wbs_lane == "aaa"
        assert agent.wbs_owner_wi == 7
        agent.set_wbs_current_wi(42)
        assert agent.wbs_current_wi == 42

    def test_role_prompt_comes_from_the_wbs_procedures(self, make_agent):
        agent = wbs_agent(make_agent)
        assert SYSTEM_PROMPT in agent.system_prompt
        assert wbs_system_prompt("coder") in agent.system_prompt

    def test_permission_policy_is_the_wbs_one(self, make_agent):
        agent = wbs_agent(make_agent)
        assert isinstance(agent.permission, WbsAgentPermission)
        names = tool_names(agent)
        assert {"wbs", "task", "read", "write", "bash"} <= names
        assert "sleep_until" not in names  # the scheduler owns the clock

    def test_offers_no_sleep_virtual_tool(self, make_agent):
        agent = wbs_agent(make_agent)
        assert {t.name for t in agent.virtual_tools()} == {"task", "wbs"}

    def test_never_gets_a_timer_service(self, make_agent):
        from helpers import FakeTimerService

        timer = FakeTimerService()
        agent = wbs_agent(make_agent, timer_service=timer)
        assert agent.timer_service is None
        assert agent.sleep.timer is None

    def test_concrete_tool_definitions_are_the_full_set(self, make_agent):
        agent = wbs_agent(make_agent)
        assert {"read", "write", "edit", "bash", "glob", "grep", "TodoList", "skill"} <= tool_names(agent)
