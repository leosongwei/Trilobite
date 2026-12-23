"""A subagent: a bounded agent spawned by the ``task`` tool.

A subagent is a *role*, fixed at spawn time and never switched (see
:mod:`src.trilobite.permission`). It runs the same run loop as any other
session but is deliberately narrower:

* its prompt is the subagent role prompt, its permission policy a role policy
  (``explore`` is read-only, neither exposes ``task``/``sleep_until``/``wbs``);
* its permission asks are broadcast through the parent (a subagent has no
  stream of its own in the sidebar, and the user may be looking at any
  session), and workspace-change announcements are routed the same way;
* once its run ends -- for any reason -- it is *sealed*: view-only, no new
  input, its result already handed back to the parent.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.trilobite.agent import Agent
from src.trilobite.permission import (
    AgentPermission,
    ExploreSubagentPermission,
    GeneralSubagentPermission,
)
from src.trilobite.prompts import subagent_system_prompt

#: role name -> the permission policy that role runs under.
SUBAGENT_PERMISSIONS: dict[str, type[AgentPermission]] = {
    "explore": ExploreSubagentPermission,
    "general": GeneralSubagentPermission,
}


#: Legacy subagent types still present in old session directories (removed
#: group members). ``task`` never spawns them and the sidebar never lists them,
#: but opening one by id restores a sealed view; they run no tools and use the
#: read-only explore policy as their permission backstop.
LEGACY_SUBAGENT_TYPES = frozenset({"group"})


class SubagentAgent(Agent):
    """One spawned subtask; explore or general, decided at spawn time."""

    KIND = "subagent"
    USES_QUOTA = True

    def __init__(
        self,
        name: str,
        working_dir: str,
        session_dir: Path,
        config: dict[str, str],
        session_id: str | None = None,
        *,
        subagent_type: str,
        description: str | None = None,
        initial_prompt: str = "",
        **kwargs: Any,
    ):
        if (
            subagent_type not in SUBAGENT_PERMISSIONS
            and subagent_type not in LEGACY_SUBAGENT_TYPES
        ):
            raise ValueError(f"unknown subagent type: {subagent_type}")
        # Set before super().__init__: the base constructor builds the system
        # prompt and the permission from these.
        self.subagent_type = subagent_type
        self.description = description or ""
        # The task prompt, emitted as the child's own ``user`` event when it
        # starts running (the message itself is already in its history).
        self.initial_prompt = initial_prompt
        super().__init__(name, working_dir, session_dir, config, session_id, **kwargs)

    # ── role ─────────────────────────────────────────────────────────────

    def build_role_prompt(self) -> str:
        return subagent_system_prompt(self.subagent_type)

    def create_permission(self) -> AgentPermission:
        policy = SUBAGENT_PERMISSIONS.get(self.subagent_type, ExploreSubagentPermission)
        return policy()

    # ── visibility: the parent owns the workspace stream ─────────────────

    async def ask_permission(self, perm_path: str, tool_name: str, message: str) -> bool:
        """Broadcast a subagent's permission ask through the parent.

        The prompt fans out to the parent and all running siblings, so it
        reaches the user regardless of which session they are viewing.
        """
        parent = self._parent
        if parent is not None:
            await parent._broadcast_subagent_permission(
                self, perm_path, tool_name, message
            )
        else:
            await self.broadcast_to_children({
                "type": "permission_request",
                "session": self.name,
                "path": perm_path,
                "tool": tool_name,
                "message": message,
            })
        self._permission_event.clear()
        await self._permission_event.wait()
        return self._permission_approved

    async def emit_fs_changed(self, tool_name: str) -> None:
        """A subagent shares the parent's workspace (and has no tree of its own)."""
        event = {"type": "fs_changed", "session": self.name, "tool": tool_name}
        parent = self._parent
        if parent is not None:
            await parent.broadcast_to_children(event)
        else:
            await self.send_stream_event(event)

    # ── lifecycle ────────────────────────────────────────────────────────

    def on_run_finished(self) -> None:
        """A subagent's run is over: the session becomes view-only."""
        self._sealed = True

    async def run_as_subagent(self) -> None:
        """Mark running, emit the initial prompt as a user event, then run.

        Each subagent runs as its own asyncio task so it can be steered or
        interrupted/cancelled independently.
        """
        self._broker.set_running(True)
        await self.send_stream_event({
            "type": "user",
            "text": self.initial_prompt,
            "user_seq": 0,
        })
        await self.run()
