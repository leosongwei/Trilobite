"""The WBS scheduler: turns the work-item tree into running sessions.

One asyncio task ticking once per second, structurally identical to
``TimerService``: it never talks HTTP, it calls ``agent.start()`` directly, and
the SSE stream only mirrors what happens.

Each tick:

1. reconcile -- look at lane sessions that claim to be running and compare with
   reality (crash windows, runs that ended without closing their WI);
2. dispatch -- hand ready items to their lane session, honouring the global
   auto-session quota (never blocking the tick).

The scheduler owns exactly two pieces of state the database does not: the timer
task itself and the small ``_dirty`` flag that makes a just-closed WI resume
promptly.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable

from src.trilobite.prompts import (
    WBS_NUDGE_PROMPT,
    WBS_REVIEW_FEEDBACK_TEMPLATE,
    WBS_TASK_TEMPLATE,
)
from src.trilobite.sandbox import session_tmp_dir
from src.trilobite.wbs_store import (
    MAX_NUDGES,
    STATUS_ASN,
    STATUS_CLS,
    STATUS_WRK,
    TITLE_SEP,
    USER_ROLE,
    WbsError,
    WorkItemStore,
    format_wi,
)
from src.trilobite.wi_files import stage_for_session

_log = logging.getLogger(__name__)

#: How many items one tick may dispatch (the quota usually stops it earlier).
DISPATCH_PER_TICK = 8


class WorkItemScheduler:
    def __init__(
        self,
        store: WorkItemStore,
        sessions_dir: Path,
        config: dict,
        get_agent: Callable[[str], Any],
        create_session: Callable[..., tuple[str, Any]],
        limiter: Any = None,
        db_health: dict | None = None,
    ):
        self.store = store
        self.sessions_dir = Path(sessions_dir)
        self.config = config
        self._get_agent = get_agent
        self._create_session = create_session
        self.limiter = limiter
        self.db_health = db_health or {"status": "ok", "detail": "", "at": 0.0}
        self._tick_task: asyncio.Task | None = None
        self._dirty = False

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._tick_task is None:
            self._tick_task = asyncio.create_task(self._tick())

    async def shutdown(self) -> None:
        if self._tick_task is not None:
            self._tick_task.cancel()
            try:
                await self._tick_task
            except asyncio.CancelledError:
                pass
            self._tick_task = None

    async def _tick(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                _log.exception("wbs tick failed")
            await asyncio.sleep(1.0)

    def on_wi_closed(self, wi: int) -> None:
        """Called by the ``wbs`` tool after a WI closed: dispatch next tick."""
        self._dirty = True

    # ------------------------------------------------------------------
    # observability
    # ------------------------------------------------------------------
    def state(self) -> dict:
        todo = self.store.todo()
        limit = self.limiter.snapshot() if self.limiter is not None else {
            "running": 0,
            "limit": 0,
            "queued": 0,
        }
        return {
            "version": self.store.version(),
            "scheduler_enabled": self.store.scheduler_enabled(),
            "db_health": self.db_health,
            "todo_count": len(todo["need_you"]),
            "running_count": len(todo["running"]),
            "attention_count": len([r for r in todo["need_you"] if r.get("attention")]),
            "auto_sessions": limit,
        }

    # ------------------------------------------------------------------
    # the tick body
    # ------------------------------------------------------------------
    async def run_once(self) -> None:
        if not self.store.scheduler_enabled():
            self.store.prune_events()
            return
        await self.reconcile()
        if self.limiter is not None and getattr(self.limiter, "waiting", 0):
            # Someone is waiting for a quota slot (a parent session waiting on
            # its subagents): do not start new work that would steal it.
            return
        for item in self.store.ready_items(limit=DISPATCH_PER_TICK):
            if self.limiter is not None and not self.limiter.try_acquire():
                break
            try:
                await self.dispatch(item)
            except Exception:
                if self.limiter is not None:
                    self.limiter.release()
                _log.exception("wbs dispatch failed for %s", item.get("wi_number"))

    async def dispatch(self, item: dict) -> None:
        wi = item["wi_number"]
        owner = item.get("parent_wi")
        role = item["role"]
        lane = item.get("lane") or role
        project = self.store.project_of(wi)
        work_dir = self.store.working_dir_of(wi)
        if work_dir is None:
            if self.limiter is not None:
                self.limiter.release()
            self.store.set_attention(wi, "error", "unknown working dir (no project and no recorded work_dir)")
            return

        session_id, agent = await self.ensure_lane_agent(
            owner, lane, role, project.get("id") if project else None, work_dir
        )
        if agent.is_running():
            # The previous WI on this lane has not wound down yet; try later.
            if self.limiter is not None:
                self.limiter.release()
            return

        self.store.dispatch_begin(wi, session_id)
        agent.set_wbs_current_wi(wi)
        if self.limiter is not None:
            # The scheduler reserved the slot; ownership moves to the run.
            agent._auto_slot_held = True
        # Images attached to the WI live under the config directory; stage them
        # where the session sees /tmp so the paths in the description open.
        attached = [entry["filename"] for entry in self.store.files_of(wi)]
        images = stage_for_session(attached, session_tmp_dir(agent.session_dir))
        prompt = self.compose_task_prompt(item, agent, images)
        try:
            await agent.start(prompt)
        except Exception:
            if self.limiter is not None:
                agent._auto_slot_held = False
                self.limiter.release()
            self.store.retry_item(wi, author="scheduler")
            raise
        self.store.dispatch_confirm(wi)

    # ------------------------------------------------------------------
    # sessions
    # ------------------------------------------------------------------
    async def ensure_lane_agent(
        self,
        owner: int | None,
        lane: str,
        role: str,
        project_id: str | None,
        work_dir: str,
    ) -> tuple[str, Any]:
        row = self.store.get_lane_session(owner, lane)
        if row is not None:
            try:
                return row["session_id"], self._get_agent(row["session_id"])
            except Exception:
                _log.warning(
                    "wbs session %s for lane %s is gone; recreating", row["session_id"], lane
                )
                self.store.drop_lane_session(owner, lane)
        parent = self.store.get(owner) if owner else None
        # The name is the owner's title path plus the role, both joined by
        # TITLE_SEP, so a nested WI reads `WI00045 上级标题 . 本级标题 . dev`.
        # The lane stays out of it: it is a scheduling detail, the role plus
        # the current WI badge is what a user needs to tell sessions apart.
        base = f"{format_wi(owner)} {self.store.title_path(owner)}" if parent else "WBS"
        name = f"{base}{TITLE_SEP}{role}"
        session_id, agent = self._create_session(
            name=name,
            working_dir=work_dir,
            project_id=project_id,
            wbs_role=role,
            wbs_lane=lane,
            wbs_owner_wi=owner,
        )
        return session_id, agent

    def compose_task_prompt(self, row: dict, agent: Any, images: list[str] | None = None) -> str:
        wi = row["wi_number"]
        owner = row.get("parent_wi")
        parent = self.store.get(owner) if owner else None
        siblings = self.store.children_of(owner)
        lines = []
        for sibling in siblings:
            lane = sibling.get("lane") or sibling.get("role") or "-"
            marker = "  <- yours" if sibling["wi_number"] == wi else ""
            review = " (review)" if sibling["is_review_wi"] else ""
            if sibling.get("review_result"):
                review += f" ({sibling['review_result']})"
            seq = sibling["sequence_num"]
            # Top-level siblings carry no sequence number (they are unordered).
            prefix = f"{seq:>4}" if seq is not None else "   -"
            lines.append(
                f"    {prefix} {lane:<6} {format_wi(sibling['wi_number'])} "
                f"{sibling['status']} {sibling['role'] or '-'}{review}{marker}"
            )
        notes = self.store.notes_of(wi)
        note_text = (
            "\n".join(f"    [{n['kind']}] {n['author']}: {n['text']}" for n in notes)
            or "    (none)"
        )
        project = self.store.project_of(wi)
        image_text = (
            "\n".join(f"    /tmp/{name}" for name in images)
            if images
            else "    (none)"
        )
        prompt = WBS_TASK_TEMPLATE.format(
            role=row["role"] or "-",
            lane=row.get("lane") or row["role"] or "-",
            iteration=row.get("iteration") or 0,
            project=project.get("name") if project else "(none)",
            working_dir=str(agent.working_dir),
            parent_wi=format_wi(owner),
            parent_name=parent["name"] if parent else "(top level)",
            parent_description=(parent["description"] if parent else "") or "    (none)",
            siblings="\n".join(lines) or "    (none)",
            wi_number=format_wi(wi),
            wi_raw=wi,
            name=row["name"],
            is_review="yes" if row["is_review_wi"] else "no",
            description=row["description"] or "    (none)",
            images=image_text,
            notes=note_text,
        )
        return prompt

    # ------------------------------------------------------------------
    # reconcile
    # ------------------------------------------------------------------
    async def reconcile(self) -> None:
        for row in self.store.lane_sessions(["assigned", "running"]):
            await self._reconcile_session(row)
        for row in self.store.lane_sessions(["stalled", "stopped"]):
            await self._reconcile_stalled(row)
        self.store.fix_dangling_projects()

    async def _reconcile_stalled(self, lane_row: dict) -> None:
        """Keep a stalled lane parked until a human retries it."""
        if not lane_row.get("current_wi"):
            return
        wi = self.store.get(lane_row["current_wi"])
        if wi is not None and wi["status"] in (STATUS_CLS, "CAN"):
            self.store.set_lane_session_state(
                lane_row["owner_wi"], lane_row["lane"], "idle", current_wi=None, nudges=0
            )

    async def _reconcile_session(self, lane_row: dict) -> None:
        session_id = lane_row["session_id"]
        owner = lane_row["owner_wi"]
        lane = lane_row["lane"]
        try:
            agent = self._get_agent(session_id)
            running = agent.is_running()
        except Exception:
            # The session directory is gone: rebuild it and re-queue the WI.
            wi = lane_row.get("current_wi")
            self.store.drop_lane_session(owner, lane)
            if wi:
                row = self.store.get(wi)
                if row is not None and row["status"] == STATUS_WRK:
                    self.store.retry_item(wi, author="scheduler")
                    self.store.set_attention(wi, "error", "lane session was lost, recreated")
            return

        wi = self.store.get(lane_row["current_wi"]) if lane_row.get("current_wi") else None
        if lane_row["state"] == "assigned" and not running:
            # Crash window between "reserved" and "started": return the lane
            # to idle and put the WI back to ASN so dispatch picks it up again.
            self.store.set_lane_session_state(owner, lane, "idle", current_wi=None)
            if wi is not None and wi["status"] == STATUS_WRK:
                self.store.retry_item(wi["wi_number"], author="scheduler")
            return
        if lane_row["state"] == "running" and running:
            return
        if lane_row["state"] == "running" and not running:
            if wi is not None and wi["status"] == STATUS_WRK:
                nudges = (lane_row.get("nudges") or 0) + 1
                if nudges <= MAX_NUDGES:
                    self.store.set_lane_session_state(
                        owner, lane, "running", nudges=nudges
                    )
                    agent.set_wbs_current_wi(wi["wi_number"])
                    await agent.start(
                        WBS_NUDGE_PROMPT.format(
                            n=nudges,
                            wi_display=format_wi(wi["wi_number"]),
                            wi_name=wi["name"],
                            wi_raw=wi["wi_number"],
                        )
                    )
                else:
                    self.store.set_lane_session_state(owner, lane, "stalled", nudges=nudges)
                    self.store.set_attention(wi["wi_number"], "stalled", "no closure tool call")
                    self.store.add_event(
                        wi["wi_number"], session_id, "stall", {"nudges": nudges}
                    )
            else:
                self.store.set_lane_session_state(
                    owner, lane, "idle", current_wi=None, nudges=0
                )
            return


def review_feedback(review_wi: int, iteration: int, notes: str) -> str:
    return WBS_REVIEW_FEEDBACK_TEMPLATE.format(
        review_wi=format_wi(review_wi), iteration=iteration, notes=notes
    )


__all__ = ["WorkItemScheduler", "DISPATCH_PER_TICK", "WbsError", "USER_ROLE", "STATUS_ASN"]
