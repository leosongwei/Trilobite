from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import subprocess
import time
from pathlib import Path

from abc import ABC, abstractmethod
from typing import Any, ClassVar

from src.trilobite.agent_sleep import SleepController
from src.trilobite.agent_state import SessionState
from src.trilobite.agent_tools import ToolRunner
from src.trilobite.broker import StreamBroker
from src.trilobite.compaction import should_compact, build_compact_prompt
from src.trilobite.history import MessageList, TurnsView
from src.trilobite.image_storage import archive_reply_images
from src.trilobite.model_client import ModelClient
from src.trilobite.messages import (
    CompactMarker,
    Image,
    ModelMessage,
    SystemMessage,
    ToolResult,
    UserMessage,
)
from src.trilobite.prompts import (
    IMAGE_READ_PROMPT,
    IMAGE_REPLY_PROMPT,
    IMAGE_SCRATCH_PROMPT,
)
from src.trilobite.permission import AgentPermission
from src.trilobite.skills import discover_skills, format_skill_listing
from src.trilobite.tools.bash import kill_process_group, truncate_output
from src.trilobite.virtual_tools import VirtualTool

_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

# ── opencode-compatible session ID ──────────────────────────────────────────

def _generate_session_id() -> str:
    """Generate an opencode-style session ID: ses_ + 26 chars."""
    ts_ms = int(time.time() * 1000)
    current = ts_ms << 12  # * 4096, counter 0 is fine
    value = ~current & 0xFFFFFFFFFFFFFFFF  # 64-bit NOT, descending
    time_hex = "".join(f"{(value >> (40 - 8 * i)) & 0xFF:02x}" for i in range(6))
    rand = "".join(_CHARS[b % 62] for b in os.urandom(14))
    return f"ses_{time_hex}{rand}"


class Agent(ABC):
    """One agent session: history, model endpoint, run loop, tool execution.

    The base class owns everything a session needs regardless of its kind --
    session directory and identity, model client, history and compaction
    state, the stream broker, the run loop and its cancellation paths, the
    tool runner and the sleep controller. What differs between session kinds
    is declared by the subclasses (:mod:`agent_primary`, :mod:`agent_wbs`,
    :mod:`agent_subagent`) through class attributes and the two abstract
    hooks below, so the run loop never branches on "what kind of session am
    I": it asks the object.

    Class attributes a subclass sets:

    * ``KIND`` -- the string the frontend routes on (``main``/``wbs``/
      ``subagent``);
    * ``USES_QUOTA`` -- whether the session counts against the global
      auto-session gate (:class:`~src.trilobite.concurrency.AutoSessionLimiter`);
    * ``WBS_TOOL_KIND`` -- the ``wbs`` tool's view of this session
      (``main`` may create/restructure work items, ``wbs`` may only close its
      own).
    """

    #: session kind for the frontend (see ``attach_subscriber`` snapshot).
    KIND: ClassVar[str] = "main"
    #: whether this session counts against the auto-session quota gate.
    USES_QUOTA: ClassVar[bool] = False
    #: the ``wbs`` tool's view of this session (``main`` or ``wbs``).
    WBS_TOOL_KIND: ClassVar[str] = "main"

    # Session-kind facts a subclass fills in; the defaults describe a plain
    # primary session so ``getattr``-free reads are safe everywhere.
    subagent_type: str | None = None
    description: str = ""
    wbs_role: str | None = None
    wbs_lane: str | None = None
    wbs_owner_wi: int | None = None
    wbs_current_wi: int | None = None
    #: the subagent spawner, set by :class:`PrimaryAgent`.
    spawner: Any = None

    def __init__(
        self,
        name: str,
        working_dir: str,
        session_dir: Path,
        config: dict[str, str],
        session_id: str | None = None,
        *,
        registry: dict[str, Agent] | None = None,
        parent: Agent | None = None,
        parent_session: str | None = None,
        depth: int = 0,
        sealed: bool = False,
        timer_service: Any = None,
        model_name: str | None = None,
        use_bwrap: bool = True,
        wbs_service: Any = None,
        limiter: Any = None,
    ):
        self.name = name
        self.working_dir = Path(working_dir).resolve()
        self.session_dir = session_dir
        self.config = config
        self._session_id = session_id or _generate_session_id()
        self._log = logging.getLogger(f"trilobite.agent.{name}")
        if not self._log.handlers:
            _fh = logging.FileHandler(self.session_dir / "agent.log", encoding="utf-8")
            _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            self._log.addHandler(_fh)
        self._log.setLevel(config.get("log_level", "WARNING"))
        self._log.propagate = False
        # The session's model endpoint: chosen model, its key/limits/VL flag.
        # New sessions default to ``default_model``; a session restored from
        # disk carries its persisted choice, falling back to the default when
        # that name is no longer in the config; subagents inherit the parent's
        # model at spawn time.
        self.model_client = ModelClient(config, self._session_id, model_name, self._log)
        # The role prompt is the subclass's contribution (primary + WBS
        # discipline block, a WBS lane's procedures, or a subagent role).
        role_prompt = self.build_role_prompt()
        # The session's persisted configuration: project, directory grants,
        # sandbox switch (see :mod:`src.trilobite.agent_state`).
        self.state = SessionState(session_dir, self.working_dir, config, use_bwrap=use_bwrap)
        # Prepend a dynamic environment block (working dir, git, platform)
        # so the model knows where it is and prefers relative paths over
        # guessed absolute paths that drift outside the workspace.
        self._is_git_repo = self._detect_git_repo()
        self._system_base = self._build_env_block() + "\n\n" + role_prompt
        # Append the available-skills listing (name/description/path only;
        # the full body loads on demand via the skill tool). Like the env
        # block and AGENTS.md, the listing is baked into the system message
        # at session start; the VLM block (below) depends on the model's
        # enable_vl and is re-evaluated on model switches.
        listing = format_skill_listing(
            discover_skills(self.working_dir, self.config.get("skill_dirs", []))
        )
        self._skills_listing = listing
        self.system_prompt = self._build_system_prompt()
        self.working_context = self._load_working_context()
        self.history = MessageList(session_dir / "history.json")
        self._turns = TurnsView(self.history)
        self._broker = StreamBroker(len(self.history.raw))
        self._token_count: int = 0
        self._task: asyncio.Task | None = None
        # Continuation signals for the run loop. The loop runs another turn if
        # either (a) the previous turn produced tool_calls whose results the
        # model has not seen yet, or (b) a user message (start/steer) arrived
        # since the model last read history. ``_force_run`` is set after
        # compaction so the model gets one turn on the rebuilt context.
        # ``need_compact`` requests the next turn produce a handoff summary;
        # tools are still advertised (for cache stability) but any call is
        # intercepted. The turn after that rebuilds the context.
        self._pending_tool_results: bool = False
        # Everything already on disk counts as read. The cursor is in-memory
        # only, so a cold load (server restart) must not re-serve old queued
        # inputs: an old ``/compact`` command would otherwise be re-detected
        # as unread on the first message after a restart and spuriously start
        # a compaction turn regardless of the token threshold.
        self._user_read_cursor: int = self._count_user_messages()
        self._force_run: bool = False
        self.need_compact: bool = False
        # The permission policy is the subclass's contribution (its role,
        # fixed at construction: a role, not a mode).
        self.permission: AgentPermission = self.create_permission()
        self._permission_event: asyncio.Event = asyncio.Event()
        self._permission_approved: bool = False
        # ── subagent lifecycle ───────────────────────────────────────────
        self._registry: dict[str, Agent] | None = registry
        self._parent_ref: Agent | None = parent
        self._parent_session: str | None = parent.name if parent is not None else parent_session
        self._depth: int = depth
        self._sealed: bool = sealed
        self._interrupted: bool = False
        self._children: list[Agent] = []
        # The Popen of the bash command currently running in a worker thread
        # (None when idle). Set/cleared via register_proc so interrupt() can
        # kill it instead of blocking until the command finishes on its own.
        self._current_proc = None
        # The event loop of the run coroutine, captured so worker-thread
        # callbacks (bash on_output) can schedule stream events back onto it
        # via asyncio.run_coroutine_threadsafe.
        self._loop = None
        # Per-tool-call buffer of streamed bash output lines (text, stream).
        # When a run is cancelled mid-command, the asyncio.to_thread future is
        # cancelled and execute_tool's return value is lost; this buffer lets
        # the CancelledError handler salvage the partial output the on_output
        # callback already collected. Keyed by tool_call_id.
        self._tool_output_buffer: dict[str, list[tuple[str, str]]] = {}
        self._final_state: str = "completed"
        self._final_result: str = ""
        # The TimerService backing the sleep_until virtual tool (injected by
        # the server for primary agents; None for CLI/subagents -> the tool
        # returns an error). The controller owns the armed target and the
        # delivery of the deferred results.
        self.timer_service = timer_service
        self.sleep = SleepController(self)
        self.wbs_service = wbs_service
        #: Global gate for automatically created sessions (subagent / WBS).
        self._limiter = limiter
        self._auto_slot_held = False
        # The tool-call executor (virtual-tool table + real-tool dispatch).
        self.tool_runner = ToolRunner(self)

    @property
    def model_name(self) -> str:
        """Display name of the session's chosen model."""
        return self.model_client.model_name

    @property
    def model(self) -> str:
        """Wire model name sent to the provider."""
        return self.model_client.model

    @property
    def enable_vl(self) -> bool:
        """Whether the session's model accepts image input."""
        return self.model_client.enable_vl

    @property
    def max_context_tokens(self) -> int:
        """Context window of the session's model."""
        return self.model_client.max_context_tokens

    @property
    def max_tokens(self) -> int:
        """Per-response output budget of the session's model."""
        return self.model_client.max_tokens

    @property
    def compaction_trigger_ratio(self) -> float:
        """Fraction of the context window that triggers compaction."""
        return self.model_client.compaction_trigger_ratio

    @property
    def session_id(self) -> str:
        return self._session_id

    # ── subclass hooks ───────────────────────────────────────────────────

    @abstractmethod
    def build_role_prompt(self) -> str:
        """The role prompt this session kind runs under."""

    @abstractmethod
    def create_permission(self) -> AgentPermission:
        """The permission policy this session kind operates under."""

    def virtual_tools(self) -> list[VirtualTool]:
        """Virtual tools this session offers the model (:mod:`virtual_tools`)."""
        return []

    def on_first_user_message(self, message: str) -> None:
        """Hook: the session's first real user message (auto-titling)."""

    def on_run_finished(self) -> None:
        """Hook: the run ended (for any reason); seal if bounded."""

    def session_snapshot(self) -> dict:
        """Snapshot fields describing this session kind to the frontend."""
        return {
            "is_subagent": self.subagent_type is not None,
            "subagent_type": self.subagent_type,
            "description": self.description,
        }

    async def ask_permission(self, perm_path: str, tool_name: str, message: str) -> bool:
        """Ask the user to grant ``perm_path`` for ``tool_name``; await the answer.

        Also fans the prompt out to running children, so it is visible no
        matter which session the user is viewing.
        """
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

    @property
    def _parent(self) -> Agent | None:
        """The parent agent, resolved lazily from the registry.

        Spawned children hold a direct reference; a session restored from
        disk resolves through ``_parent_session`` once the parent appears in
        the registry.
        """
        if self._parent_ref is not None:
            return self._parent_ref
        if self._parent_session is not None and self._registry is not None:
            return self._registry.get(self._parent_session)
        return None

    async def _stream_turn(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        model: ModelMessage,
        *,
        require_content: bool = True,
    ) -> None:
        """Stream one turn into ``model``; the retry gate is the model client's.

        The agent supplies what the transport must not own: the history the
        failed attempts are discarded from, the stream-event sink, the token
        accounting callback, and the compaction-mode flag that suppresses the
        finish_reason consistency checks (see
        :meth:`~src.trilobite.model_client.ModelClient.stream_turn`).
        """
        await self.model_client.stream_turn(
            messages,
            tools,
            model,
            history=self.history,
            emit=self.send_stream_event,
            on_usage=self._record_usage,
            require_content=require_content,
            skip_content_checks=self.need_compact,
        )

    def _load_working_context(self) -> str:
        """Load AGENTS.md and other context from the working directory."""
        agents_md = self.working_dir / "AGENTS.md"
        if agents_md.exists():
            try:
                content = agents_md.read_text(encoding="utf-8", errors="replace")
                return f"\n\n<AGENTS.md>\n{content}\n</AGENTS.md>"
            except Exception:
                return ""
        return ""

    def _detect_git_repo(self) -> bool:
        """True when the working directory is inside a git work tree."""
        try:
            result = subprocess.run(
                ["git", "-C", str(self.working_dir), "rev-parse", "--is-inside-work-tree"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return result.returncode == 0 and result.stdout.strip() == "true"
        except Exception:
            return False

    def _build_env_block(self) -> str:
        """Build the dynamic environment block prepended to the system prompt.

        Mirrors opencode's ``<env>`` block: gives the model its concrete
        working directory and surroundings so it works with relative paths
        instead of guessing absolute paths that land outside the workspace.
        A project's secondary directories are listed explicitly so the model
        knows they are pre-approved secondary directories (not drift).
        """
        lines = [
            "<env>",
            f"  Working directory: {self.working_dir}",
            f"  Is directory a git repo: {'yes' if self._is_git_repo else 'no'}",
            f"  Platform: {platform.system().lower()}",
        ]
        if self.state.project_name:
            lines.append(f"  Project: {self.state.project_name}")
        if self.state.project_dirs:
            lines.append("  Secondary directories (pre-approved extra directories):")
            for d in self.state.project_dirs:
                lines.append(f"    - {d}")
        lines.append("</env>")
        return "\n".join(lines)

    def _build_system_prompt(self) -> str:
        """Assemble the full system prompt from the role base plus the image
        blocks and skills listing. The VLM block depends on the session's
        current model (``enable_vl``), so model switches rebuild it; the
        ``/tmp/images`` and reply-markdown blocks apply in both modes."""
        prompt = self._system_base
        if self.enable_vl:
            prompt += "\n\n" + IMAGE_READ_PROMPT
        prompt += "\n\n" + IMAGE_SCRATCH_PROMPT
        prompt += "\n\n" + IMAGE_REPLY_PROMPT
        if self._skills_listing:
            prompt += "\n\n" + self._skills_listing
        return prompt

    def apply_model(self, name: str) -> None:
        """Switch the session to a predefined model.

        The change takes effect from the next LLM request (i.e. the next
        send; an in-flight run picks it up at its next completion call).
        Persisting the choice to ``session.json`` is the caller's job; the
        model client updates the effective settings (endpoint, key, limits,
        VL flag). The system prompt is rebuilt when the switch flips
        ``enable_vl``, and the persisted SystemMessage is rewritten to match
        (the model change already invalidates the provider cache, so touching
        the API prefix is free).
        """
        self.model_client.apply_model(name)
        self.system_prompt = self._build_system_prompt()
        if self.history and isinstance(self.history[0], SystemMessage):
            self.history[0].content = self.system_prompt + self.working_context

    def _ensure_system_message(self):
        """Ensure history starts with a system message.

        For new sessions or old histories without one, create it from current
        config. Once recorded, the system message is immutable in history.
        """
        if not self.history or not isinstance(self.history[0], SystemMessage):
            self.history.insert(0, SystemMessage(self.system_prompt + self.working_context))

    def is_sealed(self) -> bool:
        """True for a subagent whose run has ended (view-only, no new input)."""
        return self._sealed

    @property
    def kind(self) -> str:
        """Session kind for the frontend: 'main' | 'subagent' | 'wbs'."""
        return self.KIND

    @property
    def is_auto_session(self) -> bool:
        """True for sessions the program creates in batches (quota-counted)."""
        return self.USES_QUOTA

    @property
    def wbs_tool_kind(self) -> str:
        """The ``wbs`` tool's view of this session ('main' | 'wbs')."""
        return self.WBS_TOOL_KIND

    def set_wbs_current_wi(self, wi: int | None) -> None:
        """Tell the session which WI it is working on (scheduler-owned state)."""
        self.wbs_current_wi = wi

    def interrupt(self) -> None:
        """Hard-stop a running subagent's current work, then summarize.

        Immediately cancels the in-progress run -- this interrupts an LLM
        stream (the ``async for chunk in stream`` await) or a bash call right
        away, instead of waiting for the run loop to reach the next safe
        point. The run's ``CancelledError`` handler sees the interrupt flag
        and, rather than a bare cancel, runs one tool-less summary turn and
        exits. Also kills a running bash process group and unblocks a pending
        permission wait so nothing is left stuck.
        """
        self._interrupted = True
        self._permission_approved = False
        self._permission_event.set()
        self._kill_current_proc()
        if self._task is not None and not self._task.done():
            self._task.cancel()

    def register_proc(self, proc) -> None:
        """Record the bash subprocess currently running (or None when idle).

        Called from the worker thread that runs execute_tool; interrupt()
        reads this from the event loop thread. Reference assignment is atomic
        under the GIL, and Popen.kill()/poll() are safe to call cross-thread.
        """
        self._current_proc = proc

    def _kill_current_proc(self) -> None:
        """Kill a running bash process group so a cancelled/interrupted run
        does not leave an orphaned command behind.

        ``cancel()``/``stop()``/``interrupt()`` all cancel the run task, which
        raises CancelledError at the ``await asyncio.to_thread`` and orphans
        the worker thread; without killing the process group the command would
        keep running in the background. Reads ``_current_proc`` (set by the
        worker thread via ``register_proc``).
        """
        proc = self._current_proc
        if proc is not None and proc.poll() is None:
            kill_process_group(proc)

    def make_output_callback(self, tool_call_id: str):
        """Build a line-by-line output callback for a bash tool call.

        Runs in the worker thread that executes bash; each output line is
        forwarded to the event loop as a ``tool_output`` stream event keyed by
        ``tool_call_id`` so the frontend can append it to the matching tool.
        Lines are also accumulated in ``_tool_output_buffer`` so a cancelled
        run can salvage the partial output (the cancelled execute_tool never
        returns its result).
        """
        self._tool_output_buffer.pop(tool_call_id, None)  # fresh start
        def _on_output(text: str, stream: str) -> None:
            self._tool_output_buffer.setdefault(tool_call_id, []).append((text, stream))
            if self._loop is None:
                return
            event = {
                "type": "tool_output",
                "tool_call_id": tool_call_id,
                "stream": stream,
                "text": text,
            }
            asyncio.run_coroutine_threadsafe(
                self.send_stream_event(event), self._loop
            )
        return _on_output

    @property
    def all_additional_dirs(self) -> list[Path]:
        """Effective grants: global config dirs, project secondary dirs, session dirs."""
        return self.state.all_dirs

    def set_project_dirs(self, dirs: list[str]) -> None:
        """Replace the project's secondary-directory grants, canonicalized.

        Kept in sync to running subagents so they share the project's
        pre-approved directories.
        """
        old = list(self.state.project_dirs)
        self.state.set_project_dirs(dirs)
        if self._children and self.state.project_dirs != old:
            for c in list(self._children):
                c.set_project_dirs([str(d) for d in self.state.project_dirs])

    def set_additional_dirs(self, dirs: list[str]):
        """Replace the allowed-directory grants, canonicalized and deduped.

        When this session's grants change, running subagents are kept in sync:
        they inherit the new grants (so they stop re-requesting what the user
        already allowed) and lose the ones this session dropped.
        """
        old = list(self.state.additional_dirs)
        self.state.set_additional_dirs(dirs)
        new = self.state.additional_dirs
        if self._children and new != old:
            removed = [d for d in old if d not in new]
            for c in list(self._children):
                # Keep the child's own grants, drop what the parent removed,
                # then add the parent's current grants (union semantics).
                merged = [d for d in c.state.additional_dirs if d not in removed]
                for d in new:
                    if d not in merged:
                        merged.append(d)
                c.set_additional_dirs([str(d) for d in merged])

    def add_additional_dir(self, path: str):
        """Grant one more directory, persist it, and share it with children."""
        self.set_additional_dirs([str(d) for d in self.state.additional_dirs] + [path])
        self.state.persist_additional_dirs()

    def resolve_permission(self, approved: bool):
        self._permission_approved = approved
        self._permission_event.set()

    def restore_persisted_tokens(self, info: dict):
        """Hydrate the token count persisted in session.json (``info`` is its dict).

        Called on cold load so the token bar reflects the real context length
        instead of 0 until the next API response reports fresh usage. The
        persisted value is the real usage of the last request, which is exactly
        what compaction compares against its threshold.
        """
        self._token_count = SessionState.restore_token_count(info)

    @property
    def token_count(self) -> int:
        """Real token usage reported by the provider's last response."""
        return self._token_count

    @property
    def use_bwrap(self) -> bool:
        """Whether this session's disk access runs under the sandbox."""
        return self.state.use_bwrap

    def set_use_bwrap(self, enabled: bool) -> None:
        """Turn the session sandbox on or off and persist the choice.

        Applies to the bash tool and the file tools from the next tool call;
        running subagents are kept in sync so children never access disk
        outside the boundary their parent runs under.
        """
        self.state.use_bwrap = bool(enabled)
        self.state.persist_use_bwrap()
        for child in self._children:
            child.set_use_bwrap(self.state.use_bwrap)

    def _record_usage(self, total_tokens: int) -> None:
        """Record the provider-reported token count of the last response."""
        self._token_count = total_tokens
        self.state.persist_token_count(self._token_count)

    def _maybe_auto_title(self, message: str) -> None:
        """Auto-name the session from its first user message (see SessionState)."""
        self.state.auto_title(message)

    async def send_stream_event(self, event: dict):
        await self._broker.publish(event, len(self.history.raw))

    def _count_user_messages(self) -> int:
        """Count real user messages, excluding compact summaries and mode notices.

        Compact summaries are stored as :class:`UserMessage` (so the API sees
        them as user content) but are not real user turns, so they must not
        receive a ``user_seq`` - otherwise revert/edit numbering would drift.
        Legacy mode-change notices (histories written before plan mode was
        removed) are the same: persisted as user content for cache
        stability, but not real user turns.
        """
        return sum(
            1 for m in self.history.raw
            if isinstance(m, UserMessage)
            and not m.compact_summary
            and not m.is_mode_notification
        )

    async def append_image_user_message(self, image: Image) -> None:
        """Insert a follow-up user message carrying an image read by a tool.

        This mirrors opencode: after a tool reads an image, the image is sent as
        a separate ``user`` message (with empty text) so the next assistant turn
        sees it as an image input. The ``<image .../>`` marker in the tool result
        serves as metadata only.
        """
        user_seq = self._count_user_messages()
        user = UserMessage("", images=[image])
        self.history.append(user)
        await self.send_stream_event({
            "type": "user",
            "id": user._id,
            "text": "",
            "images": [image.to_frontend_dict()],
            "user_seq": user_seq,
        })

    def _is_compact_command(self, msg: UserMessage) -> bool:
        """Whether a real user message is a ``/compact`` command.

        Matching is deliberately loose (any message starting with the word):
        the full text stays visible to the model in the merged turn anyway,
        so extra words ride along as context.
        """
        return msg.content.strip().startswith("/compact")

    def _has_unread_compact_command(self) -> bool:
        """Whether an unread real user message is a ``/compact`` command.

        Read state mirrors the run loop: a message counts as read once its
        ordinal among real user messages is below ``_user_read_cursor``.
        """
        ordinal = 0
        for msg in self.history.raw:
            if isinstance(msg, UserMessage) and not msg.compact_summary and not msg.is_mode_notification:
                ordinal += 1
                if ordinal > self._user_read_cursor and self._is_compact_command(msg):
                    return True
        return False

    async def _trigger_compact_command(self) -> None:
        """Turn a queued ``/compact`` message into a compaction turn.

        The command rides the normal start/steer path as plain text; when the
        run loop is about to read it, the compact prompt is appended at the
        end of history so combine_new_messages folds everything pending --
        the command itself, any steering messages queued around it, and the
        prompt last -- into one user turn asking for the handoff summary.
        With nothing to compact, the bare text goes to the model unchanged.
        """
        if not self._has_unread_compact_command() or not self._has_compactable_content():
            return
        self.need_compact = True
        prompt = build_compact_prompt(self)
        user_seq = self._count_user_messages()
        user = UserMessage(prompt, is_compact_prompt=True)
        self.history.append(user)
        await self.send_stream_event({"type": "user", "id": user._id, "text": prompt, "user_seq": user_seq})

    def _has_compactable_content(self) -> bool:
        """Whether there is real conversation after the last compact marker.

        Synthetic user messages (compact summaries, the compact prompt itself,
        queued ``/compact`` commands, mode notices) are not conversation
        content; compaction on a session holding only those would be empty.
        """
        start = 0
        for i, msg in enumerate(self.history.raw):
            if isinstance(msg, CompactMarker):
                start = i + 1
        for msg in self.history.raw[start:]:
            if isinstance(msg, ModelMessage):
                return True
            if isinstance(msg, UserMessage) and not (
                msg.compact_summary
                or msg.is_compact_prompt
                or msg.is_mode_notification
                or self._is_compact_command(msg)
            ):
                return True
        return False

    def _collect_pending_steers(self) -> list[UserMessage]:
        """Real user messages that arrived after the compact prompt.

        During a compact turn the user may steer; those messages land after the
        compact prompt (and possibly after the in-flight note). They were folded
        into the note's context via ``combine_new_messages`` but are genuine
        user turns the model must still respond to on the fresh context. Left
        behind the compact marker they would be dropped from the API context,
        so the caller re-appends them after the compact summary.
        """
        raw = self.history.raw
        prompt_idx = -1
        for i in range(len(raw) - 1, -1, -1):
            m = raw[i]
            if isinstance(m, UserMessage) and m.is_compact_prompt:
                prompt_idx = i
                break
        if prompt_idx < 0:
            return []
        return [
            m for m in raw[prompt_idx + 1:]
            if isinstance(m, UserMessage) and not m.compact_summary and not m.is_compact_prompt
            and not m.is_mode_notification
        ]

    def _finalize_compaction(self, summary: str) -> list[UserMessage]:
        """Rebuild the context after a compaction turn.

        Drops a contentless :class:`CompactMarker` (the API-context boundary),
        a fresh :class:`SystemMessage` with the rebuilt prompt, and the summary
        wrapped in ``<compact>`` tags as a ``compact_summary`` user message.
        ``get_api_messages()`` starts just past the marker, so pre-compaction
        messages are dropped from the API context while remaining in persisted
        history.

        Returns the steering user messages that arrived during the compact turn
        so the caller can re-append them (with user events) after the summary;
        otherwise they would sit behind the marker and be lost from the API
        context.
        """
        pending_steers = self._collect_pending_steers()
        rebuilt_system = self.system_prompt + self.working_context
        self.history.append(CompactMarker())
        self.history.append(SystemMessage(rebuilt_system))
        self.history.append(UserMessage(f"<compact>\n{summary}</compact>", compact_summary=True))
        self.need_compact = False
        self._force_run = True
        self._token_count = 0
        return pending_steers

    async def run(self):
        self._task = asyncio.current_task()
        self._loop = asyncio.get_running_loop()

        # Automatically created sessions (subagent / WBS lane) share one global
        # concurrency gate. The scheduler may have reserved the slot before
        # starting the run (_auto_slot_held); everything else queues here.
        if self.USES_QUOTA and self._limiter is not None and not self._auto_slot_held:
            await self._limiter.acquire()
            self._auto_slot_held = True

        # A run starting on a suspended session is a user interrupt: the
        # user message (already appended by start()) wakes the session
        # early. Deliver the deferred sleep results -- marked as
        # interrupted, ahead of the user's message -- cancel the timer and
        # clear the blue dot; whether to sleep again is the model's next
        # decision. The in-memory flag alone is not enough after a restart:
        # an instance restored from disk starts with no flag while the
        # TimerService still holds the armed suspension, so consult the
        # service too -- otherwise an early user message would leave the
        # stale timer armed and the session would be woken twice.
        await self.sleep.on_run_start()

        self._ensure_system_message()
        # Guard against a dangling assistant(tool_calls) lacking results left
        # behind by a crashed/interrupted run -- the API would reject it.
        self._patch_dangling_tool_calls()

        # The model message being streamed/mutated in the current turn
        # (None outside a turn). Held as locals so the CancelledError handler
        # can salvage or discard partial output.
        current_model: ModelMessage | None = None
        current_model_persisted = False

        try:
            while True:
                # ── continuation check ── run another turn only when there is
                # something new for the model to respond to: tool results it
                # has not seen, a user message (start/steer) it has not read,
                # or a forced turn after compaction. Otherwise the run ends.
                has_unread_user = self._count_user_messages() > self._user_read_cursor
                if not (self._pending_tool_results or has_unread_user or self._force_run):
                    break
                # A sleep_until suspension ends this run here (or is
                # cancelled when a steering message landed meanwhile).
                if await self.sleep.gate(has_unread_user):
                    break
                # About to run a turn, which consumes any pending tool results
                # and forced run; clear them so a plain-text turn afterwards
                # does not spuriously continue.
                self._force_run = False
                self._pending_tool_results = False

                # A queued "/compact" command (sent like any message, so it can
                # also wait out an in-flight run) turns this turn into the
                # compaction turn: mark it and append the compact prompt, which
                # combine_new_messages folds in last among the unread inputs.
                if not self.need_compact:
                    await self._trigger_compact_command()
                messages = self.history.get_api_messages(
                    image_dir=self.session_dir / "images",
                    enable_vl=self.enable_vl,
                )
                # Record how many user messages the model is reading this turn
                # (at get_api_messages time, before the stream drains). A steer
                # arriving mid-drain lands after this cursor and drives the
                # next continuation check.
                self._user_read_cursor = self._count_user_messages()

                await self.send_stream_event({"type": "turn"})

                # The tools list is identical on every turn, so the request
                # prefix stays cache-stable. Tool differences (subagent roles,
                # compaction turn) are enforced by permission.intercept at
                # execution time, not by withholding tool definitions; any
                # tool call during the compaction turn is intercepted (see
                # the need_compact branch below) so the tools never actually
                # execute.
                tools = self.permission.filter_definitions(
                    enable_vl=self.enable_vl
                )
                # Begin the turn: append an empty model message and mutate it as
                # the stream drains. It is persisted only once finalized, so a
                # crash mid-turn leaves no half-written entry on disk.
                model = ModelMessage()
                self.history.append_model(model)
                current_model = model
                current_model_persisted = False
                # Drop buffered bash output from previous turns -- it is only
                # needed to salvage a cancelled in-flight command, and a new
                # turn means the previous one completed (or was salvaged).
                self._tool_output_buffer.clear()
                # One unified retry loop covers every kind of bad stream (HTTP
                # errors, premature disconnects without a completion signal):
                # the partial output is discarded and the identical request is
                # re-issued (status + turn_restart events) until
                # max_stream_retries attempts are spent.
                await self._stream_turn(messages, tools, model)

                await self.send_stream_event({
                    "type": "usage",
                    "token_count": self._token_count,
                    "max_context_tokens": self.max_context_tokens,
                })

                # The reply's `/tmp/...` pictures are archived now (a later
                # turn may overwrite those paths) and the live view switches
                # to the archived copies.
                self._archive_turn_images(model)
                if model.image_refs:
                    await self.send_stream_event({"type": "turn_images", "image_refs": model.image_refs})

                self._log.info(
                    "TURN result content_len=%d thinking_len=%d tool_calls=%d token_count=%d",
                    len(model.content), len(model.think), len(model.tool_calls), self._token_count,
                )
                if not model.content and not model.think and not model.tool_calls:
                    self._log.warning("TURN produced EMPTY model output (no content/thinking/tool_calls)")

                closed_work_item = False
                if model.tool_calls:
                    # Persist the model message (with tool_calls) before
                    # executing tools, so a crash between tools leaves a
                    # patchable dangling entry rather than nothing.
                    self.history.save()
                    current_model_persisted = True
                    self._pending_tool_results = True
                    outcome = await self.tool_runner.run_batch(model)
                    closed_work_item = outcome.closed_work_item
                else:
                    self.history.save()
                    current_model_persisted = True

                if closed_work_item:
                    # A closed WI ends this run without another model turn.
                    self._final_state = "completed"
                    self._final_result = "work item closed"
                    break

                # ── compaction handling after the turn ──
                if self.need_compact and model.tool_calls:
                    # The model called tools during the compaction turn despite
                    # the prompt; they were intercepted above (no side effects).
                    # Do not finalize with an empty/partial summary -- loop
                    # again so the model, now seeing the interception results,
                    # retries with a text-only handoff summary.
                    pass
                elif self.need_compact:
                    # This was the compaction turn and the model produced a
                    # text-only handoff summary. Rebuild the context (marker +
                    # fresh system + compact_summary), then re-append any
                    # steering messages that arrived during the compact turn so
                    # the model responds to them on the fresh context instead
                    # of losing them behind the marker.
                    pending_steers = self._finalize_compaction(model.content)
                    for s in pending_steers:
                        user_seq = self._count_user_messages()
                        user = self.add_user_message(s.content, images=s.images or None)
                        await self.send_stream_event({
                            "type": "user",
                            "id": user._id,
                            "text": s.content,
                            "images": [img.to_frontend_dict() for img in s.images] or None,
                            "user_seq": user_seq,
                        })
                    self.state.persist_token_count(self._token_count)
                    await self._broker.commit(len(self.history.raw))
                    await self.send_stream_event({"type": "compact"})
                elif should_compact(self):
                    # Token threshold exceeded: request a compaction turn next.
                    # The compact prompt is a marked user message -- it combines
                    # with any pending steering via combine_new_messages and the
                    # next turn asks for a handoff summary (tools advertised but
                    # intercepted). Steering that arrives during the compact
                    # turn is re-appended past the marker by _finalize_compaction
                    # so it is not lost.
                    self.need_compact = True
                    prompt = build_compact_prompt(self)
                    user_seq = self._count_user_messages()
                    user = UserMessage(prompt, is_compact_prompt=True)
                    self.history.append(user)
                    await self.send_stream_event({"type": "user", "id": user._id, "text": prompt, "user_seq": user_seq})
                elif not model.tool_calls:
                    # Plain-text final turn, nothing pending: the run completes.
                    self._final_state = "completed"
                    self._final_result = model.content

            # Loop exited normally: the run completed with no pending work.
            # Emit ``done`` only for a completed run (an error/interrupt path
            # has already emitted its own terminal event).
            if self._final_state == "completed":
                await self.send_stream_event({"type": "done"})

        except asyncio.CancelledError:
            if self._interrupted:
                # A subagent interrupt hard-stops the current turn mid-flight
                # (LLM stream or bash). Clear the pending cancellation, keep
                # any partial output (e.g. half-streamed thinking) so the
                # summary turn carries it to the API, salvage partial bash
                # output, then run one summary turn before exiting cleanly --
                # so the parent's task tool gets a summary result instead of a
                # bare cancellation. (A real cancel from the parent leaves
                # _interrupted False and falls through to the hard-stop path.)
                if self._task is not None:
                    self._task.uncancel()
                # Keep partial output from an interrupted in-flight turn
                # (mid-drain, unpersisted) so the summary turn's API call
                # carries the half-streamed thinking -- a bare discard would
                # lose the model's reasoning. Only drop a truly empty
                # placeholder (nothing streamed yet). A persisted turn (mid
                # tool-execution) is already in history.
                if current_model is not None and not current_model_persisted:
                    if current_model.think or current_model.content or current_model.tool_calls:
                        self._archive_turn_images(current_model)
                        self.history.save()
                    else:
                        self.history.remove(current_model)
                # Salvage partial bash output for the in-flight tool call.
                self._salvage_inflight_tool(current_model)
                self._patch_dangling_tool_calls()
                try:
                    await self._summarize_and_exit()
                except asyncio.CancelledError:
                    # Parent cancelled us mid-summary: hard-stop, no summary.
                    raise
                except Exception as e:
                    self._final_state = "error"
                    self._final_result = f"interrupt summary failed: {e}"
                    await self.send_stream_event({"type": "error", "text": self._final_result})
                return
            # Hard cancel: salvage partial output from the in-flight turn.
            self._final_state = "error"
            self._final_result = "cancelled"
            await self.sleep.on_hard_cancel()
            # Propagate cancellation to running subagents (hard stop, no summary).
            for c in list(self._children):
                if c._task and not c._task.done():
                    c._task.cancel()
            # Salvage partial bash output for the in-flight tool call before
            # persisting, so the model sees what the cancelled command produced
            # instead of a bare [interrupted] placeholder on the next run.
            self._salvage_inflight_tool(current_model)
            # Persist the in-flight model message if it has any content,
            # thinking, or tool_calls; otherwise drop the empty placeholder so
            # history stays clean.
            if current_model is not None:
                if current_model.content or current_model.think or current_model.tool_calls:
                    self._archive_turn_images(current_model)
                    self.history.save()
                    self._log.warning(
                        "RUN cancelled content_len=%d thinking_len=%d tool_calls=%d",
                        len(current_model.content), len(current_model.think), len(current_model.tool_calls))
                else:
                    self.history.remove(current_model)
                    self._log.warning("RUN cancelled (no partial output)")
            else:
                self._log.warning("RUN cancelled")
            await self.send_stream_event({"type": "cancelled"})
            raise
        except Exception as e:
            msg = str(e)
            error_type: str | None = None
            error_code: str | None = None
            status_code: int | None = None

            if hasattr(e, "body") and isinstance(e.body, dict):
                err = e.body.get("error", {})
                msg = err.get("message", msg)
                error_type = err.get("type")
                error_code = err.get("code")

            if hasattr(e, "status_code"):
                status_code = e.status_code

            self._final_state = "error"
            self._final_result = msg
            self._log.exception("RUN error status=%s type=%s code=%s msg=%s",
                                status_code, error_type, error_code, msg)
            await self.send_stream_event({
                "type": "error",
                "text": msg,
                "status_code": status_code,
                "error_type": error_type,
                "error_code": error_code,
            })
        finally:
            # Some session kinds become view-only once their run is over.
            self.on_run_finished()
            # The run is over regardless of how it ended; clear the running
            # flag (a safety net -- done/cancelled/error already set it) and
            # drop the task reference so is_running() is accurate.
            self.history.close_model()
            self._broker.set_running(False)
            self._task = None
            if self._auto_slot_held and self._limiter is not None:
                self._auto_slot_held = False
                self._limiter.release()

    async def steer(self, message: str, images: list[Image] | None = None):
        """Append a steering user message mid-run.

        The message goes straight into history (no queue): the run loop is
        alive, so its next continuation check picks it up and runs another turn
        so the model can respond. It lands after the in-flight assistant turn,
        never splitting tool_calls from their results.
        """
        user_seq = self._count_user_messages()
        user = self.add_user_message(message, images=images)
        await self.send_stream_event({
            "type": "user",
            "id": user._id,
            "text": message,
            "images": [img.to_frontend_dict() for img in (images or [])] or None,
            "user_seq": user_seq,
        })

    def add_user_message(self, message: str, images: list[Image] | None = None) -> UserMessage:
        user = UserMessage(message, images=images)
        self.history.append(user)
        return user

    def is_running(self) -> bool:
        return self._broker.is_running

    async def start(self, message: str, images: list[Image] | None = None) -> None:
        """Begin a run independently of any HTTP request lifecycle.

        Closing a browser only drops SSE subscribers; the agent keeps running
        because the task created here is not tied to any request. The user
        message is emitted as a stream event so every subscriber (and any
        reconnecting client) renders it consistently.
        """
        user_seq = self._count_user_messages()
        # Let the session kind decide what its first user message means (the
        # primary session auto-titles itself from it; subagents carry a
        # description instead).
        if user_seq == 0:
            self.on_first_user_message(message)
        user = self.add_user_message(message, images=images)
        self._broker.set_running(True)
        await self.send_stream_event({
            "type": "user",
            "id": user._id,
            "text": message,
            "images": [img.to_frontend_dict() for img in (images or [])] or None,
            "user_seq": user_seq,
        })
        self._task = asyncio.create_task(self.run())

    async def attach_subscriber(self) -> tuple[asyncio.Queue, dict]:
        """Subscribe a client: replay the current run and snapshot history."""
        q, snapshot = await self._broker.attach(
            self.history.raw,
            self._token_count,
            self.max_context_tokens,
            [str(d) for d in self.state.additional_dirs],
        )
        # Expand the committed typed messages into the flat role-based dict list
        # the frontend expects (a ModelMessage unfolds into its assistant
        # dict; a ToolResults into its tool-result dicts).
        snapshot["history"] = [
            d for m in snapshot["history"] for d in m.to_frontend_dicts()
        ]
        snapshot.update(self.session_snapshot())
        snapshot["kind"] = self.kind
        snapshot["sealed"] = self._sealed
        snapshot["enable_vl"] = self.enable_vl
        # Global config grants are session-independent; the sidebar shows
        # them in gray with no remove button. Project secondary dirs are
        # managed in the project configuration panel, also not removable here.
        snapshot["global_dirs"] = [str(d) for d in self.state.global_dirs]
        snapshot["project_dirs"] = [str(d) for d in self.state.project_dirs]
        snapshot["is_running"] = self.is_running()
        return q, snapshot

    def detach_subscriber(self, q: asyncio.Queue) -> None:
        self._broker.detach(q)

    async def aclose(self) -> None:
        """Release async resources (the httpx client).

        Web mode keeps agents alive for the process lifetime, so this is only
        needed by the CLI, which owns a single short-lived agent.
        """
        await self.model_client.aclose()

    def cancel(self):
        self._kill_current_proc()
        if self._task and not self._task.done():
            self._task.cancel()
        # Propagate cancellation to running subagents (hard stop, no summary).
        for c in list(self._children):
            c.cancel()

    async def stop(self) -> None:
        """Cancel an in-progress run and wait for it to fully finish."""
        self._kill_current_proc()
        task = self._task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        for c in list(self._children):
            await c.stop()
        self._task = None
        self._broker.set_running(False)

    # ── timers (sleep_until) ───────────────────────────────────────────────

    async def resume_from_sleep(self, wake_at: float, reason: str = "wake") -> None:
        """Wake a suspended session (timer tick or ``POST /wake``)."""
        await self.sleep.wake(wake_at, reason)

    async def interrupt_sleep(self, wake_at: float) -> None:
        """Stop-button interrupt of a suspension (no run starts)."""
        await self.sleep.abort(wake_at)

    def session_project_id(self) -> str | None:
        """The project this session belongs to (see :meth:`SessionState.project_id`)."""
        return self.state.project_id()

    def reload_project(self) -> None:
        """Re-read the session's project (name + secondary dirs) from disk.

        Called when the session moves to another project or the project's
        configuration changes; live subagents follow the new grants.
        """
        self.state.load_project()
        for c in list(self._children):
            c.set_project_dirs([str(d) for d in self.state.project_dirs])

    def _format_partial_bash_output(self, tool_call_id: str, args: dict) -> str | None:
        """Reconstruct the partial output streamed so far for a bash call.

        Mirrors BashTool's output shape (stdout, then a ``[stderr]`` section)
        but from the ``on_output`` buffer accumulated in the worker thread,
        since the cancelled ``execute_tool`` never returns its result. Returns
        None when nothing was streamed.
        """
        buf = self._tool_output_buffer.get(tool_call_id)
        if not buf:
            return None
        snapshot = list(buf)  # copy: reader threads may still append
        out_lines = [text for text, src in snapshot if src == "stdout"]
        err_lines = [text for text, src in snapshot if src == "stderr"]
        output = "\n".join(out_lines)
        if err_lines:
            if output:
                output += "\n"
            output += "[stderr]\n" + "\n".join(err_lines)
        if not output:
            return None
        max_lines = args.get("max_output_lines", 100)
        max_chars = args.get("max_output_chars", 10000)
        return truncate_output(output, max_lines, max_chars)

    def _salvage_inflight_tool(self, model: ModelMessage | None) -> None:
        """Fill the in-flight bash tool's result with partial output on cancel.

        When a run is cancelled mid-tool-execution, the executing tool call has
        no result yet. For bash, salvage the output streamed so far (via
        ``on_output``) and insert a note that the user cancelled, so the model
        sees what the command produced instead of a bare ``[interrupted]``
        placeholder. Only the first unanswered tool call (the one actually
        executing) is considered; later, not-yet-started calls are left for
        ``_patch_dangling_tool_calls``.
        """
        if model is None or not model.tool_calls:
            return
        entry = self.history.tool_results_of(model)
        answered = {tr.tool_call_id for tr in entry.results} if entry else set()
        for tc in model.tool_calls:
            if tc.id and tc.id not in answered:
                # The first unanswered tool call is the one that was executing.
                if tc.name == "bash":
                    try:
                        args = json.loads(tc.arguments)
                    except (json.JSONDecodeError, TypeError):
                        args = {}
                    partial = self._format_partial_bash_output(tc.id, args)
                    note = "\n[command cancelled by user; output above is partial]"
                    content = (partial + note) if partial else "[command cancelled by user]"
                    self.history.insert_result(
                        ToolResult(tool_call_id=tc.id, content=content),
                        after=model,
                    )
                    self._tool_output_buffer.pop(tc.id, None)
                break

    def _patch_dangling_tool_calls(self) -> None:
        """Fill placeholder tool results for tool_calls lacking a result.

        An interrupt or crash can leave a :class:`ModelMessage` with
        ``tool_calls`` but not all results in its :class:`ToolResults` entry.
        OpenAI-compatible APIs reject ``tool_calls`` without matching results,
        which would break the next turn. Scan for the last such model (it may
        not be the trailing entry -- steering messages can sit after it) and
        insert a placeholder result for any unanswered ``tool_call_id``.
        """
        raw = self.history.raw
        last_model: ModelMessage | None = None
        for m in raw:
            if isinstance(m, ModelMessage) and m.tool_calls:
                last_model = m
        if last_model is None:
            return
        entry = self.history.tool_results_of(last_model)
        answered = {tr.tool_call_id for tr in entry.results} if entry else set()
        pending = [
            tc for tc in last_model.tool_calls
            if tc.id and tc.id not in answered
        ]
        if pending:
            self.history.insert_results(
                [ToolResult(tool_call_id=tc.id, content="[interrupted]") for tc in pending],
                after=last_model,
            )

    def _archive_turn_images(self, model: ModelMessage) -> None:
        """Archive the session pictures a reply points at.

        A reply embeds a picture by a path the model knows -- its session
        scratch dir (``![chart](/tmp/chart.png)``) or a workspace file
        (``![chart](docs/chart.png)``). Both can change after the fact (a later
        turn overwrites the scratch name, an edit rewrites the file). The bytes
        are copied into the session's content-addressed ``images/`` store and
        the mapping is kept on the message (``image_refs``), so history always
        renders the picture as it was when the reply was written.
        """
        model.image_refs = archive_reply_images(
            self.session_dir,
            model.content,
            Path(self.working_dir),
            self.all_additional_dirs,
        )

    async def _summarize_and_exit(self) -> None:
        """Produce a final summary turn after an interrupt, then exit.

        No further tool calls are allowed; one tool-less LLM call yields the
        summary that becomes this subagent's result.
        """
        summary_prompt = "你被中断了。请简明总结你目前的发现/进展，然后停止。"
        user = UserMessage(summary_prompt)
        self.history.append(user)
        await self.send_stream_event({"type": "user", "id": user._id, "text": summary_prompt, "user_seq": self._count_user_messages() - 1})
        await self.send_stream_event({"type": "turn"})
        messages = self.history.get_api_messages(
            image_dir=self.session_dir / "images",
            enable_vl=self.enable_vl,
        )
        model = ModelMessage()
        self.history.append_model(model)
        # Same unified retry loop as regular turns: flaky providers get a
        # second chance instead of failing the interrupted subagent outright.
        # require_content=False keeps the [no summary produced] fallback.
        await self._stream_turn(messages, None, model, require_content=False)
        if not model.content:
            model.content = "[no summary produced]"
        self._archive_turn_images(model)
        self.history.save()
        self.history.close_model()
        self._final_state = "interrupted"
        self._final_result = model.content
        await self.send_stream_event({"type": "interrupted"})

    async def emit_fs_changed(self, tool_name: str) -> None:
        """Announce that the workspace may have changed.

        The frontend reloads the sidebar's "Session files" tree and the file
        manager's open file on this. A subagent shares the parent's workspace
        and has no tree of its own, so it overrides this to route the
        announcement through the parent (see :class:`SubagentAgent`).
        """
        await self.send_stream_event(
            {"type": "fs_changed", "session": self.name, "tool": tool_name}
        )

    async def broadcast_to_children(self, event: dict) -> None:
        """Send an event to this agent's own stream and, for the main session,
        to all its running children. Used for the main session's own approval
        requests (permission) so the prompt is visible no matter which session
        the user is currently viewing."""
        await self.send_stream_event(event)
        for c in list(self._children):
            await c.send_stream_event(event)

    async def _broadcast_subagent_permission(self, child: Agent, path: str, tool: str, message: str) -> None:
        """Fan a subagent's permission request to the parent and all running
        sibling subagents, so the prompt is visible no matter which session
        the user is currently viewing."""
        event = {
            "type": "subagent_permission_request",
            "child_session": child.name,
            "child_type": child.subagent_type,
            "child_description": child.description,
            "path": path,
            "tool": tool,
            "message": message,
        }
        await self.send_stream_event(event)
        for c in list(self._children):
            await c.send_stream_event(event)

    async def revert(
        self,
        message_id: str,
        message: str,
        keep_images: list[str] | None = None,
        images: list[Image] | None = None,
    ) -> str:
        """Edit a previously sent user message and rerun from there.

        Two cases:

        * The message has already been read by the model (its user_seq is
          below the read cursor): stop the run, truncate history at that
          message, then start a fresh run with the edited text.
        * The message has not been read yet (a steering message still pending
          in history): swap its text in place without interrupting the run.

        The edited message keeps its attachments per the image arguments:
        ``keep_images`` names files (from the original message's own
        attachments) to preserve, anything unlisted is dropped by the edit,
        and ``images`` are newly uploaded ones. With no names and no uploads
        the edit produces the same plain-text result as before.

        Returns ``"rerun"`` or ``"queued"`` so the client knows whether to
        reconnect (rerun rebuilds from the truncated history) or just apply a
        local text update (queued).
        """
        target = self._turns.find_user(message_id)
        kept_names = set(keep_images or [])
        final_images = [img for img in target.images if img.filename in kept_names] + list(images or [])
        seq = self.history.user_seq_of(target)
        if seq < self._user_read_cursor or not self.is_running():
            # Stop first: the cancelled run's salvage logic may still reference
            # messages that are about to be truncated away.
            if self.is_running():
                await self.stop()
            self.history.truncate_at(message_id)
            # Truncation removed the messages the cursor counted past; align it
            # to the truncated history so start()'s new message reads as unread
            # and the run loop actually turns. Otherwise (k+1) > old_cursor is
            # false and the run exits immediately without calling the model.
            self._user_read_cursor = self._count_user_messages()
            await self._broker.commit(len(self.history.raw))
            await self.start(message, images=final_images or None)
            return "rerun"

        # Not yet read and a run is live (steering message pending): edit in place.
        target.content = message
        target.images = final_images
        self.history.save()
        await self.send_stream_event({
            "type": "user_edit",
            "message_id": message_id,
            "text": message,
            "images": [img.to_frontend_dict() for img in final_images] or None,
        })
        return "queued"
