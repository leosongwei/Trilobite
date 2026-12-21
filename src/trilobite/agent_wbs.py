"""A WBS lane session: a primary session that owns one work item.

It is a :class:`~src.trilobite.agent_primary.PrimaryAgent` (same file tools,
can spawn subagents) specialized for the scheduler's use: it burns an
auto-session quota slot, runs under the WBS procedures prompt instead of the
main prompt, and the ``wbs`` tool sees it as ``wbs`` -- it may only close its
own work item, not restructure the tree. It never suspends itself: the
scheduler owns the clock, so it has no timer service at all.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.trilobite.agent_primary import PrimaryAgent
from src.trilobite.permission import AgentPermission, WbsAgentPermission
from src.trilobite.prompts import wbs_system_prompt
from src.trilobite.virtual_tools import TaskTool, VirtualTool, WbsTool


class WbsAgent(PrimaryAgent):
    """Auto-session working one lane of the work-item tree."""

    KIND = "wbs"
    USES_QUOTA = True
    WBS_TOOL_KIND = "wbs"

    def __init__(
        self,
        name: str,
        working_dir: str,
        session_dir: Path,
        config: dict[str, str],
        session_id: str | None = None,
        *,
        wbs_role: str,
        wbs_lane: str | None = None,
        wbs_owner_wi: int | None = None,
        **kwargs: Any,
    ):
        # Set before super().__init__: the base constructor builds the system
        # prompt, which needs the role.
        self.wbs_role = wbs_role
        self.wbs_lane = wbs_lane or wbs_role
        self.wbs_owner_wi = wbs_owner_wi
        # A WBS session never suspends itself -- the scheduler owns the clock.
        kwargs.pop("timer_service", None)
        super().__init__(name, working_dir, session_dir, config, session_id, **kwargs)

    def build_role_prompt(self) -> str:
        return wbs_system_prompt(self.wbs_role)

    def create_permission(self) -> AgentPermission:
        return WbsAgentPermission()

    def virtual_tools(self) -> list[VirtualTool]:
        # No sleep_until: a lane session has no autonomous time.
        return [TaskTool(), WbsTool()]
