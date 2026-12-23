"""The primary session: the one a user talks to.

A :class:`PrimaryAgent` is the general-purpose session of a workspace. Its
whole specialization over :class:`~src.trilobite.agent.Agent` is a handful of
declarations -- the role prompt, the full permission policy, the virtual tools
it offers (``task``/``sleep_until``/``wbs``), auto-titling from the first user
message -- plus owning the subagent spawner. Everything else (the run loop,
history, compaction, cancellation) is inherited.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.trilobite.agent import Agent
from src.trilobite.agent_spawn import SubagentSpawner
from src.trilobite.permission import AgentPermission, PrimaryPermission
from src.trilobite.prompts import SYSTEM_PROMPT, WBS_TOOLS_PROMPT
from src.trilobite.virtual_tools import SleepUntilTool, TaskTool, VirtualTool, WbsTool


class PrimaryAgent(Agent):
    """Full-access session: spawns subagents, suspends itself, edits the tree."""

    KIND = "main"
    USES_QUOTA = False
    WBS_TOOL_KIND = "main"

    def __init__(
        self,
        name: str,
        working_dir: str,
        session_dir: Path,
        config: dict[str, str],
        session_id: str | None = None,
        **kwargs: Any,
    ):
        super().__init__(name, working_dir, session_dir, config, session_id, **kwargs)
        self.spawner = SubagentSpawner(self)

    def build_role_prompt(self) -> str:
        # Primary session: it is the only one that can create WIs, so it is
        # the only one that gets the WBS discipline block.
        return SYSTEM_PROMPT + "\n\n" + WBS_TOOLS_PROMPT

    def create_permission(self) -> AgentPermission:
        return PrimaryPermission()

    def virtual_tools(self) -> list[VirtualTool]:
        return [TaskTool(), SleepUntilTool(), WbsTool()]

    def on_first_user_message(self, message: str) -> None:
        """Auto-name the session from its first user message."""
        self._maybe_auto_title(message)
