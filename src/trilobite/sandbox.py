"""Bubblewrap sandbox shared by the bash tool and the file tools.

The sandbox mounts the whole tree read-only and rebinds the session's writable
set on top: the working directory plus every granted additional directory, and
-- for bash -- the session scratch directory as ``/tmp``. Subprocesses also run
with a cleaned environment (see ``clean_env``): the server's virtual env must
not leak into commands the model runs or into the file-operation worker, which
is executed by the user's system interpreter.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path

import src.trilobite.file_ops as file_ops

#: The base bind layout: everything read-only, then fresh /dev, /proc and the
#: host's /dev/shm. Writable directories are rebound after these.
BWRAP_BASE_ARGS = (
    "--ro-bind", "/", "/",
    "--dev", "/dev",
    "--proc", "/proc",
    "--bind", "/dev/shm", "/dev/shm",
)

#: GPU device pass-through: compute stacks (CUDA/NVIDIA, ROCm/AMD) talk to the
#: hardware through device nodes that the fresh devtmpfs from ``--dev /dev``
#: does not contain. Existing entries are bound with ``--dev-bind-try`` -- the
#: caller filters out missing ones so the bwrap command line (as seen in ``ps``)
#: only carries devices the machine actually has.
#: The binds must come AFTER ``--dev`` -- a fresh devtmpfs is mounted there and
#: would shadow earlier device binds.
_GPU_DEVICE_PATHS = (
    "/dev/dri",
    "/dev/kfd",
    "/dev/nvidia0",
    "/dev/nvidiactl",
    "/dev/nvidia-uvm",
    "/dev/nvidia-uvm-tools",
    "/dev/nvidia-modeset",
)

#: Variables stripped from every sandboxed subprocess. They point at the
#: server's own virtual env (or a conda env), so without this a sandboxed
#: ``python``/``pip`` resolves into trilobite's environment instead of the
#: user's.
_DROP_ENV = frozenset(
    {
        "VIRTUAL_ENV",
        "VIRTUAL_ENV_PROMPT",
        "PYTHONHOME",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "PYTHONEXECUTABLE",
        "__PYVENV_LAUNCHER__",
        "CONDA_PREFIX",
        "CONDA_DEFAULT_ENV",
        "CONDA_PROMPT_MODIFIER",
        "CONDA_SHLVL",
        "PIP_REQUIRE_VIRTUALENV",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PROJECT",
    }
)

#: Fallback PATH when everything the server inherited came from a venv.
_DEFAULT_PATH = ("/usr/local/bin", "/usr/bin", "/bin")

#: The worker script, run by the system interpreter inside the sandbox.
_WORKER = Path(file_ops.__file__)

_WORKER_TIMEOUT_SECONDS = 120


def _venv_bin_dirs() -> set[str]:
    """The ``bin``/``Scripts`` dirs of the envs running/owning this process."""
    dirs: set[str] = set()
    for prefix in (sys.prefix, sys.base_prefix, os.environ.get("VIRTUAL_ENV", "")):
        if not prefix:
            continue
        for binname in ("bin", "Scripts"):
            try:
                dirs.add(str((Path(prefix) / binname).resolve()))
            except OSError:
                continue
    return dirs


def _is_env_dir(entry: str) -> bool:
    """Whether a PATH entry belongs to a virtual env (ours or any other)."""
    if entry in _venv_bin_dirs():
        return True
    return any(part in (".venv", "venv", "virtualenv") for part in Path(entry).parts)


def clean_env() -> dict[str, str]:
    """The server's environment minus its own virtual env.

    Subprocesses must start in the user's default environment: an inherited
    ``VIRTUAL_ENV``/``PYTHONPATH`` makes the sandboxed ``python`` pick up
    trilobite's packages, and a venv entry on ``PATH`` shadows the system
    interpreter.
    """
    env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV}
    entries = [
        entry
        for entry in env.get("PATH", "").split(os.pathsep)
        if entry and not _is_env_dir(entry)
    ]
    env["PATH"] = os.pathsep.join(entries or _DEFAULT_PATH)
    return env


@lru_cache(maxsize=1)
def system_python() -> str | None:
    """Interpreter for sandboxed workers: the user's, never the server's.

    The worker only needs the standard library, so the first python3 on the
    cleaned PATH wins; running it through the server's own venv interpreter
    would defeat the environment cleanup.
    """
    found = shutil.which("python3", path=clean_env()["PATH"])
    if found and not _is_env_dir(str(Path(found).parent)):
        return found
    for fallback in ("/usr/bin/python3", "/usr/local/bin/python3", "/bin/python3"):
        if os.access(fallback, os.X_OK):
            return fallback
    return found


@lru_cache(maxsize=1)
def bwrap_available() -> bool:
    """Probe whether a working bubblewrap sandbox is available (cached).

    The probe mirrors the real invocation minus the writable bind mounts, so a
    sandbox that passes here is expected to work for actual commands.
    """
    try:
        result = subprocess.run(
            ["bwrap", *BWRAP_BASE_ARGS, "--die-with-parent", "--", "true"],
            capture_output=True,
            timeout=10,
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def session_tmp_dir(session_dir: Path) -> Path:
    """Host path of the session's ``/tmp``.

    Under bwrap it is the session's own ``tmp/`` (bound over ``/tmp`` for bash
    and the file-tool worker alike); with the sandbox off it is the host's
    ``/tmp``. The session switch lives in ``session.json``; old sessions
    default to sandboxed, like the server.
    """
    try:
        info = json.loads((Path(session_dir) / "session.json").read_text())
    except (OSError, ValueError):
        info = {}
    return Path(session_dir) / "tmp" if info.get("use_bwrap", True) else Path("/tmp")


def build_bwrap_argv(
    command: Sequence[str],
    writable_dirs: Sequence[Path] = (),
    tmp_bind: Path | None = None,
) -> list[str]:
    """Build the bwrap argv that runs *command* under the sandbox.

    Mount order matters: the read-only root bind comes first, then each
    writable directory is rebound (later binds override earlier ones). Missing
    or duplicate directories are skipped -- bubblewrap requires bind targets to
    exist. *tmp_bind* is bound onto ``/tmp``: the session's scratch directory,
    so sandboxed commands get a session-scoped area that persists across
    invocations. ``--die-with-parent`` guarantees the sandboxed process tree is
    torn down when the bwrap process itself dies (e.g. our SIGKILL on
    interrupt/timeout).
    """
    argv = ["bwrap", *BWRAP_BASE_ARGS]
    for dev in _GPU_DEVICE_PATHS:
        if os.path.exists(dev):
            argv += ["--dev-bind-try", dev, dev]
    if tmp_bind is not None:
        argv += ["--bind", str(tmp_bind), "/tmp"]
    seen: set[str] = set()
    for directory in writable_dirs:
        try:
            resolved = directory.resolve()
        except OSError:
            continue
        key = str(resolved)
        if key in seen or not resolved.is_dir():
            continue
        seen.add(key)
        argv += ["--bind", key, key]
    argv += ["--die-with-parent", "--", *command]
    return argv


class FileSandbox:
    """Runs one file operation, in-process or inside the bubblewrap sandbox.

    With ``enabled`` False the very same ``file_ops`` function runs in the
    server process (no sandbox available, or the session opted out); with it
    True the operation happens in a one-shot ``python3 file_ops.py`` process
    under bwrap (the same mount layout as bash, session scratch bound onto
    ``/tmp``), so no disk access escapes the sandbox boundary.
    """

    def __init__(
        self,
        enabled: bool,
        writable_dirs: Sequence[Path] = (),
        tmp_bind: Path | None = None,
    ):
        self.enabled = enabled and bwrap_available()
        self._writable_dirs = list(writable_dirs)
        self._tmp_bind = tmp_bind

    def run(self, op: str, args: dict) -> dict:
        """Execute the ``file_ops`` operation *op* with *args*."""
        if not self.enabled:
            return file_ops.run_op(op, args)
        return self._run_sandboxed(op, args)

    def _run_sandboxed(self, op: str, args: dict) -> dict:
        python = system_python()
        if python is None:
            return file_ops.failure(
                "Error: no system python3 found for the sandboxed file worker"
            )
        if self._tmp_bind is not None:
            # Same layout as the bash sandbox: the session scratch is bound
            # onto /tmp, so paths the model writes as /tmp/... name the
            # session's own area here too. bwrap requires the bind target to
            # exist.
            try:
                self._tmp_bind.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        argv = build_bwrap_argv(
            [python, "-B", "-E", "-s", str(_WORKER)],
            self._writable_dirs,
            tmp_bind=self._tmp_bind,
        )
        try:
            proc = subprocess.run(
                argv,
                input=json.dumps(file_ops.request(op, args)),
                capture_output=True,
                text=True,
                env=clean_env(),
                timeout=_WORKER_TIMEOUT_SECONDS,
            )
        except (FileNotFoundError, OSError) as e:
            return file_ops.failure(
                f"Error: sandboxed file worker failed to start: {e}"
            )
        except subprocess.TimeoutExpired:
            return file_ops.failure(
                f"Error: sandboxed file worker timed out after "
                f"{_WORKER_TIMEOUT_SECONDS}s"
            )
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            detail = (proc.stderr or proc.stdout).strip()[:500]
            return file_ops.failure(
                f"Error: sandboxed file worker returned no result: {detail}"
            )
