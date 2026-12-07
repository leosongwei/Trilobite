"""Command-line interactive mode for Trilobite.

The CLI is a client of the local Trilobite server, not a second agent host:

* the server listens on a unix socket in the config dir (``trilobite.sock``,
  alongside its TCP listener for browsers);
* ``trilobite -t [dir]`` creates a new session, ``trilobite -c`` continues the
  newest session of the current directory -- both over that socket;
* when nothing answers, the CLI forks a detached server process and waits for
  it (the server then keeps running for later CLI / browser sessions).

Every run is one SSE subscription (``GET /stream``, the exact stream the web UI
consumes) plus one ``POST /message``; permission decisions and Ctrl+C go back
as ``POST /permission`` / ``POST /cancel``. Sessions therefore live in one
place only: the CLI and the browser share the same agent, the same in-flight
run and the same history.
"""

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx

try:
    import readline  # noqa: F401  enables line editing (arrows/backspace/history) for input()
except ImportError:  # non-readline platforms (e.g. Windows)
    pass

from src.trilobite.config import (
    AUTH_COOKIE,
    TOKEN_FILE,
    get_config_dir,
    get_socket_path,
    init_config,
)
from src.trilobite.version import get_version


# --- ANSI colors -------------------------------------------------------------

_COLOR = sys.stdout.isatty()


def _ansi(codes: str, text: str) -> str:
    return f"\033[{codes}m{text}\033[0m" if _COLOR else text


def _blue(text: str) -> str:
    return _ansi("34", text)


def _green(text: str) -> str:
    return _ansi("32", text)


def _red(text: str) -> str:
    return _ansi("31", text)


def _yellow(text: str) -> str:
    return _ansi("33", text)


def _dim(text: str) -> str:
    return _ansi("2", text)


def _yellow_dim(text: str) -> str:
    return _ansi("2;33", text)


def _orange(text: str) -> str:
    # Matches the web ToolEntry .tool-action color (#ce9178).
    return _ansi("38;2;206;145;120", text)


def _white(text: str) -> str:
    # Force white explicitly: terminal default foreground varies by user config.
    return _ansi("37", text)


def _gray(text: str) -> str:
    # Dark gray for thinking; \033[2m (faint) is ignored/too bright on some terminals.
    return _ansi("38;2;110;118;129", text)


def _rl_wrap(text: str) -> str:
    """Wrap ANSI escapes with readline's \\001..\\002 markers so readline
    excludes them from cursor-width math. Without this, colored prompts throw
    off the cursor position and break line editing."""
    if not _COLOR:
        return text
    return re.sub(r"(\033\[[0-9;]*m)", lambda m: f"\001{m.group(1)}\002", text)


# --- event classification ----------------------------------------------------

_TERMINAL = {"done", "cancelled", "error", "interrupted"}
_INTERACTIVE = {"permission_request", "subagent_permission_request"}
_EXIT_CODE_RE = re.compile(r"\[exit code: (-?\d+)\]")


# --- tool call / diff formatting --------------------------------------------

def _tool_call_str(tool: str, args: dict) -> str:
    """One-line tool label, matching the web ToolEntry ``label`` format."""
    if tool == "bash" and args.get("command"):
        return f"bash: {args['command']}"
    if tool == "read" and args.get("filename"):
        return f"read: {args['filename']}"
    if tool == "edit" and args.get("filename"):
        return f"edit: {args['filename']}"
    if tool == "write" and args.get("filename"):
        return f"write: {args['filename']}"
    if tool == "glob" and args.get("pattern"):
        return f"glob: {args['pattern']}" + (f" in {args['path']}" if args.get("path") else "")
    if tool == "grep" and args.get("pattern"):
        s = f"grep: {args['pattern']}"
        if args.get("glob"):
            s += f" ({args['glob']})"
        if args.get("path"):
            s += f" in {args['path']}"
        return s
    if tool == "task":
        tasks = args.get("tasks") or []
        return f"task: {len(tasks)} subagent" + ("" if len(tasks) == 1 else "s")
    return tool


def _line_no(n) -> str:
    return str(n) if n is not None else ""


def _usage_text(token_count: int, max_tokens: int) -> str:
    """Token-usage line, matching the web TokenBar format."""
    if max_tokens > 0:
        pct = token_count / max_tokens * 100
        return f"Tokens: {token_count:,} / {max_tokens:,} ({pct:.1f}%)"
    if token_count > 0:
        return f"Tokens: {token_count:,}"
    return "Tokens: -"


def _fmt_time(ts) -> str:
    try:
        return time.strftime("%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return "-"


def _warn(text: str) -> None:
    sys.stdout.write(_red(f"✗ {text}\n"))
    sys.stdout.flush()


# --- renderer ----------------------------------------------------------------

class Renderer:
    """Renders broker events to stdout, tracking whether the cursor sits at the
    start of a line so block events can be placed on their own line."""

    def __init__(self) -> None:
        self.at_line_start = True
        self._subagent_desc: dict[str, str] = {}
        # Last streaming section ("thinking" / "text" / None) so we can insert a
        # blank separator when the model switches from reasoning to its reply.
        self._last_stream: str | None = None

    def write(self, text: str) -> None:
        sys.stdout.write(text)
        self.at_line_start = text.endswith("\n")
        sys.stdout.flush()

    def ensure_newline(self) -> None:
        if not self.at_line_start:
            self.write("\n")

    def block(self, text: str) -> None:
        """Emit a block (own line): ensure we're at line start, then write."""
        self.ensure_newline()
        self.write(text)

    def render(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "thinking":
            self.write(_gray(ev.get("text", "")))
            self._last_stream = "thinking"
        elif t == "text":
            # Separate the reasoning from the reply: if thinking just streamed
            # without a trailing newline, start the reply on its own line.
            if self._last_stream == "thinking":
                self.ensure_newline()
            self.write(ev.get("text", ""))
            self._last_stream = "text"
        elif t == "tool_output":
            # bash streams complete lines (newline already stripped upstream).
            self.write(_white(ev.get("text", "")) + "\n")
        elif t == "tool_start":
            self.block(_orange(f"[{_tool_call_str(ev.get('tool', '?'), ev.get('args') or {})}]") + "\n")
        elif t == "tool_result":
            self._render_tool_result(ev)
        elif t == "usage":
            self.block(_dim(_usage_text(ev.get("token_count", 0), ev.get("max_context_tokens", 0)) + "\n"))
        elif t == "status":
            # Empty text retires a retry banner after a successful request.
            if ev.get("text"):
                self.block(_yellow_dim(ev.get("text", "") + "\n"))
        elif t == "turn_restart":
            # A failed stream attempt is being retried (the status banner
            # marks the retry). Reset the streaming-section marker so the
            # retried attempt's thinking/text start cleanly after it.
            self._last_stream = None
        elif t == "compact":
            self.block(_dim("── context compacted ──\n"))
        elif t == "sleep_start":
            self._last_stream = None
            self.block(_dim(f"── sleeping until {_fmt_time(ev.get('until'))} ──\n"))
        elif t == "sleep_end":
            self.block(_dim("── sleep ended ──\n"))
        elif t == "subagents":
            self.ensure_newline()
            for child in ev.get("children", []):
                desc = child.get("description") or child.get("session", "")
                self._subagent_desc[child.get("session", "")] = desc
                self.write(_dim(f"agent: {desc} started\n"))
        elif t == "subagent_state":
            sess = ev.get("session", "")
            desc = self._subagent_desc.get(sess, sess)
            self.block(_dim(f"agent: {desc} exited ({ev.get('state', '')})\n"))
        elif t == "cancelled":
            self.block(_dim("── cancelled ──\n"))
        elif t == "interrupted":
            self.block(_dim("── interrupted ──\n"))
        elif t == "error":
            self.block(_red(f"✗ {ev.get('text', '')}\n"))
        # init / user / turn / tool_stream / done: skipped

    def _render_tool_result(self, ev: dict) -> None:
        tool = ev.get("tool", "")
        if tool == "edit" and "diff" in ev:
            self.ensure_newline()
            self._render_diff(ev["diff"])
            return
        if tool == "bash":
            # Output was already streamed via tool_output; surface only a
            # non-zero exit code.
            m = _EXIT_CODE_RE.search(ev.get("result", ""))
            if m and int(m.group(1)) != 0:
                self.block(_red(f"✗ exit code: {m.group(1)}\n"))
            return
        if tool == "task":
            # Subagent start/exit are already shown via subagents /
            # subagent_state events; the aggregated <task_result> conclusion is
            # suppressed.
            return
        text = ev.get("result", "")
        self.block(_white(text) + ("" if text.endswith("\n") else "\n"))

    def _render_diff(self, diff: list) -> None:
        for row in diff:
            typ = row.get("type")
            text = row.get("text", "")
            if typ == "added":
                self.write(_green(f"{_line_no(row.get('new'))} + {text}\n"))
            elif typ == "removed":
                self.write(_red(f"{_line_no(row.get('old'))} - {text}\n"))
            else:  # equal
                self.write(_dim(f"{_line_no(row.get('new') or row.get('old'))}   {text}\n"))


# --- session backend ---------------------------------------------------------
# The REPL only talks to this small surface: a queue of broker events (exactly
# what an SSE subscriber receives) plus ways to send input, cancel, answer a
# permission prompt and clean up.

class ServerBackend:
    """Drives a session on the local server over HTTP + SSE.

    Each turn opens its own SSE subscription: the broker replays the current
    run's buffered events to a fresh subscriber, so subscribing and starting the
    run cannot race, and no stale events accumulate while the CLI sits at the
    prompt.
    """

    #: Reconnect attempts when the SSE stream breaks mid-run.
    RECONNECT_TRIES = 3

    def __init__(self, client: httpx.AsyncClient, session_id: str) -> None:
        self._client = client
        self.session_id = session_id
        self.queue: asyncio.Queue = asyncio.Queue()
        self._stream: asyncio.Task | None = None

    def _url(self, path: str) -> str:
        return f"/api/sessions/{self.session_id}{path}"

    async def send(self, text: str) -> None:
        await self._open_stream()
        resp = await self._client.post(self._url("/message"), json={"message": text})
        resp.raise_for_status()

    def cancel(self) -> None:
        # Called from the SIGINT loop handler, so this must stay sync: hand the
        # HTTP round-trip to the loop as a task.
        try:
            asyncio.get_running_loop().create_task(self._post("/cancel"))
        except RuntimeError:  # no running loop (should not happen in the REPL)
            pass

    async def resolve_permission(self, approved: bool) -> None:
        await self._post("/permission", json_body={"approved": approved})

    async def _post(self, path: str, json_body: dict | None = None) -> None:
        try:
            resp = await self._client.post(self._url(path), json=json_body or {})
            resp.raise_for_status()
        except httpx.HTTPError as e:
            _warn(f"{path} request failed: {e}")

    async def _open_stream(self) -> None:
        if self._stream is not None and not self._stream.done():
            self._stream.cancel()
        self.queue = asyncio.Queue()
        first: asyncio.Future = asyncio.get_running_loop().create_future()
        self._stream = asyncio.create_task(self._pump(self.queue, first))
        try:
            await asyncio.wait_for(first, timeout=15)
        except asyncio.TimeoutError:
            self._stream.cancel()
            raise RuntimeError("timed out subscribing to the session stream (server not responding)") from None

    async def _pump(self, queue: asyncio.Queue, first: asyncio.Future) -> None:
        attempts = 0
        while True:
            try:
                async with self._client.stream("GET", self._url("/stream")) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if not line.startswith("data: "):
                            continue  # ": keepalive" comments and blanks
                        ev = json.loads(line[len("data: "):])
                        if not first.done():
                            first.set_result(None)
                        await queue.put(ev)
                        if ev.get("type") in _TERMINAL:
                            return
                    raise httpx.RemoteProtocolError("stream closed")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 -- any transport error is retried
                if not first.done():
                    first.set_exception(e)
                    return
                attempts += 1
                if attempts > self.RECONNECT_TRIES:
                    await queue.put({"type": "error", "text": f"lost connection to the server: {e}"})
                    return
                await queue.put({"type": "status", "text": "connection lost, reconnecting…"})
                await asyncio.sleep(0.5)

    async def aclose(self) -> None:
        if self._stream is not None and not self._stream.done():
            self._stream.cancel()
            try:
                await self._stream
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass


# --- interactive prompts (permission) ----------------------------------------

async def _handle_interactive(backend: ServerBackend, ev: dict, renderer: Renderer) -> str:
    """Prompt for a y/n answer to a permission request.

    The agent is blocked on its resolution event during this call, so no other
    output streams compete for the terminal. Returns "exit" if stdin hit EOF
    (caller cancels + exits the CLI), "continue" otherwise.

    RUNNING keeps ``loop.add_signal_handler(SIGINT, backend.cancel)`` active,
    but that handler swallows Ctrl+C during a blocking ``input()``: readline
    defers to the installed Python signal handler, which only schedules a loop
    callback that cannot run while input() has the loop parked. So we drop the
    loop handler for the prompt (restoring Python's default SIGINT ->
    KeyboardInterrupt), then re-install it afterwards.
    """
    loop = asyncio.get_running_loop()
    try:
        loop.remove_signal_handler(signal.SIGINT)
    except (NotImplementedError, RuntimeError):
        pass

    renderer.ensure_newline()
    if ev.get("type") == "permission_request":
        sys.stdout.write(_yellow(f"⚠ {ev.get('message', '')}\n"))
        sys.stdout.write(_dim(f"   path: {ev.get('path', '')}   tool: {ev.get('tool', '')}\n"))
    else:  # subagent_permission_request
        sys.stdout.write(_yellow(f"⚠ {ev.get('message', '')}\n"))
        sys.stdout.write(
            _dim(
                f"   subagent: {ev.get('child_description', '')}"
                f"   path: {ev.get('path', '')}   tool: {ev.get('tool', '')}\n"
            )
        )
    sys.stdout.flush()

    result = "continue"
    try:
        line = input(_rl_wrap(_yellow("Allow? [y/N] ")))
    except EOFError:  # Ctrl+D: deny, then exit
        sys.stdout.write("\n")
        sys.stdout.flush()
        renderer.at_line_start = True
        await backend.resolve_permission(False)
        result = "exit"
    except KeyboardInterrupt:  # Ctrl+C: cancel the run, drop back to IDLE
        sys.stdout.write("\n")
        sys.stdout.flush()
        renderer.at_line_start = True
        backend.cancel()  # the permission wait breaks via CancelledError
    else:
        approved = line.strip().lower() in ("y", "yes")
        # Enter already moved the cursor to a new line.
        renderer.at_line_start = True
        await backend.resolve_permission(approved)
    finally:
        try:
            loop.add_signal_handler(signal.SIGINT, backend.cancel)
        except (NotImplementedError, RuntimeError):
            pass
    return result


# --- REPL states -------------------------------------------------------------

async def _running(backend: ServerBackend, renderer: Renderer) -> bool:
    """Consume events until the run ends.

    SIGINT cancels the run via a loop signal handler and surfaces as a
    ``cancelled`` terminal event. There is no steering and no stdin read while
    running -- to interrupt, press Ctrl+C. Returns True if the user asked to
    exit (EOF on an interactive prompt).
    """
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGINT, backend.cancel)
    except (NotImplementedError, RuntimeError):
        pass

    should_exit = False
    try:
        while True:
            ev = await backend.queue.get()
            t = ev.get("type")
            if t in _INTERACTIVE:
                if await _handle_interactive(backend, ev, renderer) == "exit":
                    backend.cancel()
                    should_exit = True
            else:
                renderer.render(ev)
                if t in _TERMINAL:
                    return should_exit
    finally:
        try:
            loop.remove_signal_handler(signal.SIGINT)
        except (NotImplementedError, RuntimeError):
            pass
    return should_exit


async def _repl(backend: ServerBackend, banner: str, server_line: str) -> None:
    # asyncio.run installs a SIGINT handler that cancels the main task -- useless
    # while blocked in a synchronous input(), since the cancel can't land until
    # input() returns and Ctrl+C is simply swallowed. Switch to Python's default
    # handler so Ctrl+C raises KeyboardInterrupt out of input(). RUNNING
    # temporarily installs a loop-level handler (backend.cancel) and restores
    # this default on exit.
    signal.signal(signal.SIGINT, signal.default_int_handler)

    renderer = Renderer()
    sys.stdout.write(f"Trilobite {get_version()}\n")
    sys.stdout.write(_dim(f"{server_line}\n"))
    sys.stdout.write(_dim(f"{banner} · Ctrl+C interrupts / /exit quits\n"))
    sys.stdout.flush()
    renderer.at_line_start = True

    try:
        while True:
            # --- IDLE ---
            renderer.ensure_newline()
            try:
                line = input(_rl_wrap(_blue("❯ ")))
            except (KeyboardInterrupt, EOFError):
                if _COLOR:
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                break
            renderer.at_line_start = True  # Enter moved to a new line
            stripped = line.strip()
            if stripped == "":
                continue
            if stripped in ("/exit", "/quit"):
                break
            if stripped == "/stop":
                sys.stdout.write(_dim("(not running)\n"))
                sys.stdout.flush()
                renderer.at_line_start = True
                continue

            # Re-render the human input in blue (IDLE has no concurrent output,
            # so readline's echo can be safely overwritten). Single-line input.
            if _COLOR:
                sys.stdout.write("\033[A\033[2K" + _blue(f"❯ {line}") + "\n")
            else:
                sys.stdout.write(f"❯ {line}\n")
            sys.stdout.flush()
            renderer.at_line_start = True

            # --- RUNNING ---
            try:
                await backend.send(line)
            except (httpx.HTTPError, OSError, RuntimeError) as e:
                _warn(f"send failed: {e}")
                continue
            if await _running(backend, renderer):
                break
    finally:
        await backend.aclose()


# --- local server connection -------------------------------------------------

#: Seconds to wait for a forked server to accept requests.
SERVER_START_TIMEOUT = 20.0

#: Placeholder origin for requests over the unix socket (httpcore dials the
#: socket and ignores host/port; the URL still needs an absolute form).
UDS_ORIGIN = "http://localhost"


def _server_log_path() -> Path:
    return get_config_dir() / "server.log"


def _tcp_base_url(config: dict) -> str:
    """HTTP origin of the TCP listener (browsers; CLI fallback).

    A wildcard bind address is not connectable, so probe loopback instead.
    """
    host = str(config.get("host", "127.0.0.1")).strip()
    if host in ("", "0.0.0.0", "*"):
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6 literal
    return f"http://{host}:{int(config['port'])}"


def _read_token() -> str | None:
    """Access token persisted by the server (``access_token.txt``)."""
    try:
        token = (get_config_dir() / TOKEN_FILE).read_text().strip()
    except OSError:
        return None
    return token or None


async def _probe(client: httpx.AsyncClient, token: str | None) -> str:
    """Classify what answers on this transport: up / unauthorized / down / foreign."""
    headers = {"Cookie": f"{AUTH_COOKIE}={token}"} if token else {}
    try:
        resp = await client.get("/api/version", headers=headers, timeout=0.6)
    except (httpx.HTTPError, OSError):  # OSError: unusable unix socket path
        return "down"
    if resp.status_code == 401:
        return "unauthorized"
    if resp.status_code != 200:
        return "foreign"
    try:
        if "version" not in resp.json():
            return "foreign"
    except ValueError:
        return "foreign"
    return "up"


def _client_candidates(config: dict) -> list[tuple[httpx.AsyncClient, str]]:
    """Clients for the local server, in preference order (unix socket first).

    timeout: margins over the server's 15s SSE keepalive, so a dead connection
    is still detected.
    """
    timeout = httpx.Timeout(60.0, connect=2.0)
    # trust_env is irrelevant on the socket: a unix socket never goes through a
    # proxy. Whether the path is usable is the OS's call -- an unusable one
    # (sun_path length, permissions) just fails the probe below.
    sock_path = get_socket_path()
    transport = httpx.AsyncHTTPTransport(uds=str(sock_path))
    candidates: list[tuple[httpx.AsyncClient, str]] = [
        (httpx.AsyncClient(transport=transport, base_url=UDS_ORIGIN, timeout=timeout), f"unix:{sock_path}")
    ]
    # TCP fallback: a server predating the socket, or a socket the OS refuses.
    candidates.append(
        (
            httpx.AsyncClient(base_url=_tcp_base_url(config), trust_env=False, timeout=timeout),
            _tcp_base_url(config),
        )
    )
    return candidates


async def _close_others(
    candidates: list[tuple[httpx.AsyncClient, str]], keep: httpx.AsyncClient | None
) -> None:
    for client, _label in candidates:
        if client is not keep:
            await client.aclose()


def _spawn_server() -> subprocess.Popen:
    """Fork a detached server process: survives the CLI exiting, owns the socket."""
    log_path = _server_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    # ``python -m src.trilobite.server`` resolves the package from the parent of
    # ``src`` (repo root in dev, site-packages when installed).
    root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    log = open(log_path, "ab", buffering=0)
    try:
        return subprocess.Popen(
            [sys.executable, "-m", "src.trilobite.server"],
            cwd=str(Path.home()),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # detach: Ctrl+C / CLI exit must not kill it
        )
    finally:
        log.close()


def _log_tail(lines: int = 15) -> str:
    try:
        text = _server_log_path().read_text(errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _occupied_error(states: list[tuple[str, str]]) -> str | None:
    """Explain an endpoint that answers but is not a usable server, if any."""
    for label, state in states:
        if state == "unauthorized":
            return (
                f"{label} is a Trilobite server but the access token does not match"
                f" ({get_config_dir() / TOKEN_FILE})"
            )
    for label, state in states:
        if state == "foreign":
            return f"{label} is in use by another program"
    return None


async def _ensure_server(config: dict) -> tuple[httpx.AsyncClient, str, bool]:
    """Return ``(client, endpoint_label, spawned)`` for a reachable local server."""
    candidates = _client_candidates(config)
    states: list[tuple[str, str]] = []
    for client, label in candidates:
        state = await _probe(client, _read_token())
        if state == "up":
            await _close_others(candidates, client)
            return client, label, False
        states.append((label, state))
    message = _occupied_error(states)
    if message is not None:
        await _close_others(candidates, None)
        raise RuntimeError(message)

    proc = _spawn_server()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SERVER_START_TIMEOUT
    while loop.time() < deadline:
        for client, label in candidates:
            if await _probe(client, _read_token()) == "up":
                await _close_others(candidates, client)
                return client, label, True
        if proc.poll() is not None:
            await _close_others(candidates, None)
            raise RuntimeError(f"failed to start the server (see {_server_log_path()})\n{_log_tail()}")
        await asyncio.sleep(0.05)  # short: a cold start must still feel instant
    await _close_others(candidates, None)
    raise RuntimeError(
        f"timed out waiting for the server ({SERVER_START_TIMEOUT:.0f}s, see {_server_log_path()})"
    )


async def _latest_session(
    client: httpx.AsyncClient, cwd: Path
) -> tuple[str, dict] | None:
    """Newest main session of ``cwd`` on the server."""
    target = cwd.resolve()
    resp = await client.get("/api/sessions")
    resp.raise_for_status()
    best: dict | None = None
    for info in resp.json():
        if info.get("subagent_type") or info.get("mode") in ("chat", "group"):
            continue
        wd = info.get("working_dir")
        # Only absolute paths can be reliably matched to a cwd; a relative
        # working_dir would resolve against the server's cwd and match wrongly.
        if not wd or not Path(wd).is_absolute():
            continue
        try:
            if Path(wd).resolve() != target:
                continue
        except OSError:
            continue
        # ``updated_at`` is history.json's mtime, falling back to created_at.
        if best is None or (info.get("updated_at") or 0) > (best.get("updated_at") or 0):
            best = info
    if best is None:
        return None
    return best["id"], best


async def _create_session(client: httpx.AsyncClient, working_dir: str) -> str:
    """Create a session on the server (same endpoint the web UI uses)."""
    path = Path(working_dir).resolve()
    resp = await client.post(
        "/api/sessions", json={"name": path.name or "cli", "working_dir": str(path)}
    )
    resp.raise_for_status()
    return resp.json()["id"]


# --- entry point -------------------------------------------------------------

async def run_cli(working_dir: str | None, resume: bool) -> None:
    """``-t`` (new session) and ``-c`` (continue cwd's newest) over the local server."""
    config = init_config()
    client, endpoint, spawned = await _ensure_server(config)
    try:
        token = _read_token() or ""
        # Every later request (sessions, message, permission, cancel, stream)
        # authenticates with the same cookie the browser gets at login.
        client.headers["Cookie"] = f"{AUTH_COOKIE}={token}"
        if spawned:
            sys.stdout.write(_dim(f"# started server in background (log {_server_log_path()})\n"))
            sys.stdout.write(_dim(f"# web UI: {_tcp_base_url(config)}/?token={token}\n"))

        if resume:
            cwd = Path.cwd()
            found = await _latest_session(client, cwd)
            if found is None:
                session_id = await _create_session(client, str(cwd))
                sys.stdout.write(_dim(f"# no session for {cwd}, creating one\n"))
                banner = f"# trilobite cli · {cwd}"
            else:
                session_id, info = found
                banner = f"# resumed · {info.get('name', session_id)} · {info.get('working_dir', cwd)}"
        else:
            cwd = Path(working_dir or Path.cwd())
            session_id = await _create_session(client, str(cwd))
            banner = f"# trilobite cli · {cwd}"
        sys.stdout.flush()

        await _repl(ServerBackend(client, session_id), banner, server_line=f"# server {endpoint}")
    finally:
        await client.aclose()
