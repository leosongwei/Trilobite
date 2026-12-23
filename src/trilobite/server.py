import asyncio
import base64
import calendar
import json
import os
import re
import secrets
import shutil
import socket
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.trilobite.agent import Agent
from src.trilobite.agent_primary import PrimaryAgent
from src.trilobite.agent_subagent import SubagentAgent
from src.trilobite.agent_wbs import WbsAgent
from src.trilobite.config import (
    AUTH_COOKIE,
    DEFAULT_MAX_CONTEXT_TOKENS,
    TOKEN_FILE,
    get_config_dir,
    get_pid_path,
    get_socket_path,
    get_default_model_name,
    get_model,
    get_sessions_dir,
    init_config,
    load_models,
    resolve_model_name,
)
from src.trilobite.file_access import (
    normalize_dir,
    normalize_dirs,
    resolve_file_path,
)
from src.trilobite.file_ops import detect_line_ending, materialize
from src.trilobite.git_ops import (
    MAX_DIFF_ROWS,
    build_diff_rows,
    default_diff_base,
    is_git_repo,
    list_dir,
    nearest_git_root,
    ref_exists,
    show_base_content,
)
from src.trilobite.image_storage import ext_to_mime, save_image
from src.trilobite.messages import Image, UserMessage
from src.trilobite.projects import (
    create_project as projects_create,
    delete_project as projects_delete,
    get_project,
    load_projects,
    project_additional_dirs,
    project_for_session,
    update_project as projects_update,
)
from src.trilobite.concurrency import create_limiter
from src.trilobite.jsonio import write_json_atomic
from src.trilobite.sandbox import bwrap_available, session_tmp_dir
from src.trilobite.timer import TimerService
from src.trilobite.version import get_version as get_pkg_version
from src.trilobite.wbs_db import open_database
from src.trilobite.wbs_scheduler import WorkItemScheduler
from src.trilobite.wbs_store import WbsError, WorkItemStore, format_wi, parse_wi
from src.trilobite.wi_files import (
    MAX_IMAGE_BYTES as WI_IMAGE_MAX_BYTES,
    file_path as wi_file_path,
    store_image as store_wi_image,
)

app = FastAPI(title="Trilobite")

agents: dict[str, Agent] = {}
config: dict = {}
timer_service: TimerService | None = None
limiter = None
wbs_store: WorkItemStore | None = None
wbs_scheduler: WorkItemScheduler | None = None
wbs_health: dict = {"status": "ok", "detail": "", "at": 0.0}

#: Max file size the file manager will read/diff/save (bytes). Larger files
#: are refused and the agent's read tool (paged) is the suggested fallback.
MAX_FILE_SIZE = 512 * 1024

#: Extensions the file manager's image view renders: every picture format a
#: browser displays natively, SVG included.
IMAGE_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif", ".svg",
})

#: Max size of an image the file manager will serve (bytes). Pictures are
#: legitimately bigger than the text files MAX_FILE_SIZE caps.
MAX_IMAGE_SIZE = 20 * 1024 * 1024

# ── token auth ──────────────────────────────────────────────────────────────
# The web server is guarded by an access token (like Jupyter Notebook). The
# token is generated on first start and persisted to the config dir
# (access_token.txt); later starts reuse the existing token so the access
# link stays stable. Browsers exchange it once for an HttpOnly session
# cookie; every /api/* request must carry that cookie. Static assets stay
# public (they are just the compiled frontend), so the login dialog can
# render before authentication.

auth_token: str | None = None


def ensure_auth_token() -> str:
    """Load the persisted access token, or generate and persist one on first run."""
    global auth_token
    if auth_token is None:
        token_path = get_config_dir() / TOKEN_FILE
        if token_path.is_file():
            existing = token_path.read_text().strip()
            if existing:
                auth_token = existing
        if auth_token is None:
            auth_token = secrets.token_urlsafe(32)
            get_config_dir().mkdir(parents=True, exist_ok=True)
            token_path.write_text(auth_token)
    return auth_token


def _is_authenticated(request: Request) -> bool:
    return secrets.compare_digest(request.cookies.get(AUTH_COOKIE, ""), ensure_auth_token())


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and not path.startswith("/api/auth/"):
        if not _is_authenticated(request):
            return JSONResponse(status_code=401, content={"detail": "unauthorized"})
    response = await call_next(request)
    if path.startswith("/api/"):
        # API 响应（尤其 SSE 流）一律禁止缓存：没有 Cache-Control 时浏览器
        # 可能对 GET 响应做启发式缓存/重验证。"多开时第二个 tab 卡住"的
        # 根因是 Firefox 对同 URL 在途 GET 的 single-flight 合并，由前端
        # 随机 query 参数绕过（见 api.ts）；no-store 负责其余情况（如中断
        # 的流不被缓存）。
        response.headers["Cache-Control"] = "no-store"
    return response


class AuthRequest(BaseModel):
    key: str


@app.get("/api/auth/status")
async def auth_status(request: Request):
    return {"authenticated": _is_authenticated(request)}


@app.post("/api/auth/login")
async def auth_login(request: Request, req: AuthRequest):
    if not secrets.compare_digest(req.key, ensure_auth_token()):
        raise HTTPException(status_code=401, detail="invalid key")
    response = Response(json.dumps({"status": "ok"}), media_type="application/json")
    response.set_cookie(
        AUTH_COOKIE,
        ensure_auth_token(),
        httponly=True,
        samesite="strict",
        max_age=365 * 24 * 3600,  # 长期有效：token 持久化，cookie 无需频繁重登
    )
    return response

class SessionCreate(BaseModel):
    name: str
    working_dir: str | None = None
    project_id: str | None = None
    mode: str = "normal"  # "normal" | "chat"

class ProjectCreate(BaseModel):
    name: str
    working_dir: str

class ProjectUpdate(BaseModel):
    name: str | None = None
    working_dir: str | None = None
    additional_dirs: list[str] | None = None

class SessionProjectRequest(BaseModel):
    project_id: str | None = None

class UseBwrapRequest(BaseModel):
    enabled: bool

class RenameRequest(BaseModel):
    name: str

class CleanupRequest(BaseModel):
    amount: int
    unit: str

class ImageAttachment(BaseModel):
    mime_type: str
    data_url: str
    original_name: str | None = None


class MessageRequest(BaseModel):
    message: str
    images: list[ImageAttachment] | None = None


class AddDirRequest(BaseModel):
    path: str

class FsWriteRequest(BaseModel):
    path: str
    content: str

class PermissionRequest(BaseModel):
    approved: bool

class SessionInfo(BaseModel):
    name: str
    working_dir: str
    is_running: bool
    history_length: int


def _decode_data_url(data_url: str) -> bytes:
    m = re.match(r"^data:([^;]+);base64,(.+)$", data_url)
    if not m:
        raise ValueError("invalid data URL")
    return base64.b64decode(m.group(2))


def _save_attachment(session_dir: Path, att) -> Image:
    """Store an uploaded image attachment, rejecting unconvertible formats."""
    data = _decode_data_url(att.data_url)
    image = save_image(
        session_dir,
        data,
        att.mime_type,
        original_name=att.original_name or "",
        low_quality=bool(config.get("low_quality_images", True)),
    )
    if image is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"unsupported image: {att.original_name or att.mime_type} "
                f"could not be converted to a supported format"
            ),
        )
    return image


@app.on_event("startup")
async def startup():
    global config, timer_service, limiter, wbs_store, wbs_scheduler, wbs_health
    config = init_config()
    limiter = create_limiter(config)
    # Reload persisted sleep_until suspensions and resume the tick loop.
    timer_service = TimerService(get_sessions_dir(), _get_or_create_agent)
    timer_service.load_all()
    timer_service.start()

    # Work items: open/repair the database, then start the scheduler. It runs
    # by default; the pause switch lives in the db (scheduler_enabled).
    db, wbs_health = open_database()
    wbs_store = WorkItemStore(db, list_projects=lambda: load_projects(get_sessions_dir()))
    wbs_scheduler = WorkItemScheduler(
        store=wbs_store,
        sessions_dir=get_sessions_dir(),
        config=config,
        get_agent=_get_or_create_agent,
        create_session=create_wbs_session,
        limiter=limiter,
        db_health=wbs_health,
    )
    await wbs_scheduler.reconcile()
    wbs_scheduler.start()


@app.on_event("shutdown")
async def shutdown():
    if wbs_scheduler is not None:
        await wbs_scheduler.shutdown()
    if timer_service is not None:
        await timer_service.shutdown()
    if wbs_store is not None:
        wbs_store.db.checkpoint_and_backup()
        wbs_store.db.close()


@app.get("/api/cwd")
async def get_cwd():
    return {"cwd": str(Path.cwd())}


@app.get("/api/version")
async def get_version():
    return {"version": get_pkg_version()}


@app.get("/api/config")
async def get_config():
    return {"enable_vl": load_models(config)[0].enable_vl}


@app.get("/api/models")
async def list_models():
    """The predefined model definitions (frontend shape, no api_key)."""
    return [m.to_frontend_dict() for m in load_models(config)]


def _session_last_activity(sd: Path, info: dict) -> float:
    """Last activity: history.json mtime (written at the end of each run);
    never-messaged sessions fall back to created_at."""
    hist = sd / "history.json"
    try:
        ts = hist.stat().st_mtime if hist.is_file() else None
    except OSError:
        ts = None
    return ts or info.get("created_at") or 0


# Run in a child process so walking a large sessions directory never stalls the
# shared event loop.
_DISK_USAGE_SCRIPT = """
import os, sys

total = 0
for root, _dirs, files in os.walk(sys.argv[1]):
    for name in files:
        try:
            total += os.lstat(os.path.join(root, name)).st_size
        except OSError:
            pass
print(total)
"""


@app.get("/api/sessions/disk-usage")
async def sessions_disk_usage():
    """Total bytes the whole sessions directory occupies, computed by an async
    child process each time the clean-up dialog opens."""
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _DISK_USAGE_SCRIPT,
            str(get_sessions_dir()),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
    except Exception as exc:
        raise HTTPException(500, f"disk usage failed: {exc}")
    if proc.returncode != 0:
        raise HTTPException(500, f"disk usage failed: {err.decode(errors='replace').strip()}")
    try:
        total = int(out.decode().strip() or "0")
    except ValueError:
        raise HTTPException(500, "disk usage failed: unexpected output")
    return {"bytes": total}


@app.get("/api/sessions")
async def list_sessions():
    sessions_dir = get_sessions_dir()
    result = []
    if sessions_dir.exists():
        for sd in sorted(sessions_dir.iterdir()):
            if sd.is_dir() and (sd / "session.json").exists():
                try:
                    info = json.loads((sd / "session.json").read_text())
                    # A session marked as a group channel or a group member is
                    # not a session the app offers.
                    if info.get("mode") == "group" or info.get("subagent_type") == "group":
                        continue
                    info["id"] = sd.name
                    agent = agents.get(sd.name)
                    info["is_running"] = agent.is_running() if agent else False
                    info["history_length"] = len(agent.history) if agent else 0
                    info["model"] = agent.model_name if agent else resolve_model_name(config, info.get("model"))
                    info["sealed"] = agent.is_sealed() if agent else bool(info.get("subagent_type"))
                    # WBS lane sessions show their lane/role badge and the WI
                    # they are working on in the sidebar and the top banner;
                    # the banner also spells out the WI's title path.
                    if info.get("wbs_role"):
                        current_wi = wbs_store.wi_of_session(sd.name) if wbs_store else None
                        info["wbs_current_wi"] = current_wi
                        info["wbs_current_wi_title"] = (
                            wbs_store.title_path(current_wi) if current_wi else None
                        )
                    # A session suspended via sleep_until shows the sidebar's
                    # blue dot and sorts to the top; the target time feeds the
                    # tooltip. Suspended sessions can also be woken from the
                    # UI (POST /wake).
                    info["has_sleep"] = timer_service.is_sleeping(sd.name) if timer_service else False
                    info["sleep_until"] = timer_service.sleep_until(sd.name) if timer_service else None
                    info["updated_at"] = _session_last_activity(sd, info)
                    result.append(info)
                except Exception:
                    pass
    return result


def create_agent(
    *,
    name: str,
    working_dir: str,
    session_dir: Path,
    config: dict,
    session_id: str | None = None,
    subagent_type: str | None = None,
    description: str | None = None,
    wbs_role: str | None = None,
    wbs_lane: str | None = None,
    wbs_owner_wi: int | None = None,
    timer_service: Any = None,
    **kwargs: Any,
) -> Agent:
    """Build the concrete :class:`Agent` subclass a session's kind calls for.

    The kind is decided here, once per construction: a session carrying a
    ``subagent_type`` is a subagent (spawned or restored from disk), one
    carrying a ``wbs_role`` is a WBS lane session, anything else is a primary
    session. A WBS lane session never gets a timer service: the scheduler owns
    the clock.
    """
    if subagent_type:
        return SubagentAgent(
            name=name,
            working_dir=working_dir,
            session_dir=session_dir,
            config=config,
            session_id=session_id,
            subagent_type=subagent_type,
            description=description,
            **kwargs,
        )
    if wbs_role:
        return WbsAgent(
            name=name,
            working_dir=working_dir,
            session_dir=session_dir,
            config=config,
            session_id=session_id,
            wbs_role=wbs_role,
            wbs_lane=wbs_lane,
            wbs_owner_wi=wbs_owner_wi,
            **kwargs,
        )
    return PrimaryAgent(
        name=name,
        working_dir=working_dir,
        session_dir=session_dir,
        config=config,
        session_id=session_id,
        timer_service=timer_service,
        **kwargs,
    )


def create_session_internal(
    name: str,
    working_dir: str | Path,
    *,
    mode: str = "normal",
    project_id: str | None = None,
    wbs_role: str | None = None,
    wbs_lane: str | None = None,
    wbs_owner_wi: int | None = None,
    titled: bool = False,
    session_id: str | None = None,
) -> tuple[str, Agent]:
    """Create a session directory + agent; shared by the API and the scheduler."""
    # The directory name is a stable UUID identifier; the human-readable name
    # lives in session.json and can be renamed freely without moving files.
    session_id = session_id or uuid.uuid4().hex
    session_dir = get_sessions_dir() / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    info: dict = {
        "name": name,
        "working_dir": str(working_dir),
        "additional_dirs": [],
        "use_bwrap": True,
        "created_at": time.time(),
        "model": get_default_model_name(config),
    }
    if mode == "chat":
        info["mode"] = "chat"
    if project_id:
        info["project_id"] = project_id
    if wbs_role:
        info["wbs_role"] = wbs_role
        info["wbs_lane"] = wbs_lane or wbs_role
        if wbs_owner_wi is not None:
            info["wbs_owner_wi"] = wbs_owner_wi
    if titled:
        info["titled"] = True
    write_json_atomic(session_dir / "session.json", info)

    agent = create_agent(
        name=session_id,
        working_dir=str(working_dir),
        session_dir=session_dir,
        config=config,
        registry=agents,
        timer_service=timer_service,
        wbs_role=wbs_role,
        wbs_lane=wbs_lane,
        wbs_owner_wi=wbs_owner_wi,
        wbs_service=wbs_scheduler,
        limiter=limiter,
    )
    info["session_id"] = agent.session_id
    write_json_atomic(session_dir / "session.json", info)
    agents[session_id] = agent
    return session_id, agent


def create_wbs_session(
    *,
    name: str,
    working_dir: str,
    project_id: str | None,
    wbs_role: str,
    wbs_lane: str,
    wbs_owner_wi: int | None,
) -> tuple[str, Agent]:
    """Session factory handed to the WBS scheduler."""
    return create_session_internal(
        name,
        working_dir,
        project_id=project_id,
        wbs_role=wbs_role,
        wbs_lane=wbs_lane,
        wbs_owner_wi=wbs_owner_wi,
        titled=True,
    )


@app.post("/api/sessions")
async def create_session(req: SessionCreate):
    if req.project_id is not None:
        projects = load_projects(get_sessions_dir())
        if not any(p.get("id") == req.project_id for p in projects):
            raise HTTPException(404, "Project not found")

    session_id = uuid.uuid4().hex
    session_dir = get_sessions_dir() / session_id

    # Chat mode: a normal session whose working directory lives inside the
    # session folder itself, so no workspace needs to be chosen up front.
    if req.mode == "chat":
        session_dir.mkdir(parents=True, exist_ok=True)
        working_dir = session_dir / "chat_files"
        working_dir.mkdir(parents=True, exist_ok=True)
        name = req.name or "Chat"
    elif req.working_dir:
        working_dir = req.working_dir
        name = req.name
    else:
        raise HTTPException(400, "working_dir is required for normal sessions")

    session_id, agent = create_session_internal(
        name,
        working_dir,
        mode=req.mode,
        project_id=req.project_id,
        session_id=session_id,
    )
    return {"status": "ok", "id": session_id, "name": name}


@app.post("/api/sessions/{name}/rename")
async def rename_session(name: str, req: RenameRequest):
    session_dir = get_sessions_dir() / name
    if not session_dir.exists():
        raise HTTPException(404, "Session not found")
    info = json.loads((session_dir / "session.json").read_text())
    info["name"] = req.name
    # A manual rename finalizes the title: the auto-namer must not overwrite a
    # user-chosen name on the first message.
    info["titled"] = True
    (session_dir / "session.json").write_text(json.dumps(info, indent=2))
    return {"status": "ok", "name": req.name}


def _wbs_lane_row(name: str) -> dict | None:
    """The lane mapping of a WBS role session, or None for ordinary sessions."""
    if wbs_store is None:
        return None
    return wbs_store.lane_session_by_session(name)


def _wbs_wi_open(lane_row: dict) -> bool:
    """Whether the work item a lane session currently serves is unfinished, so
    the session must not vanish under the scheduler."""
    current = wbs_store.get(lane_row["current_wi"]) if lane_row.get("current_wi") else None
    return current is not None and current["status"] not in ("CLS", "CAN")


def _delete_session_tree(name: str) -> list[str]:
    """Delete a session directory; returns the ids of every session removed
    (subagent children are cascaded)."""
    sessions_dir = get_sessions_dir()
    child_names = []
    if sessions_dir.exists():
        for sd in sessions_dir.iterdir():
            if sd.is_dir() and (sd / "session.json").exists():
                try:
                    info = json.loads((sd / "session.json").read_text())
                    if info.get("parent_session") == name:
                        child_names.append(sd.name)
                except Exception:
                    pass
    removed = []
    for n in [name] + child_names:
        if n in agents:
            agents.pop(n)
        sd = sessions_dir / n
        if sd.exists():
            shutil.rmtree(sd)
            removed.append(n)
    if timer_service is not None:
        timer_service.remove_session(name)
    return removed


def _cleanup_cutoff(amount: int, unit: str) -> float:
    """Epoch seconds `amount` days/months before now; months are calendar
    months with the day-of-month clamped to the target month's length."""
    now = datetime.now()
    if unit == "day":
        return (now - timedelta(days=amount)).timestamp()
    total = now.year * 12 + (now.month - 1) - amount
    year, month0 = divmod(total, 12)
    month = month0 + 1
    day = min(now.day, calendar.monthrange(year, month)[1])
    return now.replace(year=year, month=month, day=day).timestamp()


@app.post("/api/sessions/cleanup")
async def cleanup_sessions(req: CleanupRequest):
    """Delete every session whose last activity is older than `amount`
    day/month. Running sessions, sessions suspended via sleep_until and WBS
    role sessions with an open work item are skipped."""
    if req.unit not in ("day", "month"):
        raise HTTPException(400, "unit must be 'day' or 'month'")
    if req.amount < 1:
        raise HTTPException(400, "amount must be at least 1")
    cutoff = _cleanup_cutoff(req.amount, req.unit)
    sessions_dir = get_sessions_dir()
    candidates: list[str] = []
    skipped = 0
    if sessions_dir.exists():
        for sd in sorted(sessions_dir.iterdir()):
            if not (sd.is_dir() and (sd / "session.json").exists()):
                continue
            try:
                info = json.loads((sd / "session.json").read_text())
            except Exception:
                continue
            # Group channels and group members are not sessions the app offers.
            if info.get("mode") == "group" or info.get("subagent_type") == "group":
                continue
            if _session_last_activity(sd, info) >= cutoff:
                continue
            agent = agents.get(sd.name)
            if (agent is not None and agent.is_running()) or (
                timer_service is not None and timer_service.is_sleeping(sd.name)
            ):
                skipped += 1
                continue
            lane_row = _wbs_lane_row(sd.name)
            if lane_row is not None and _wbs_wi_open(lane_row):
                skipped += 1
                continue
            candidates.append(sd.name)

    removed: list[str] = []
    for name in candidates:
        if not (sessions_dir / name).exists():
            # Already gone as a child of an earlier cascade.
            continue
        lane_row = _wbs_lane_row(name)
        if lane_row is not None:
            wbs_store.drop_lane_session(lane_row["owner_wi"], lane_row["lane"])
        removed.extend(_delete_session_tree(name))
    return {"status": "ok", "removed": removed, "skipped": skipped}


@app.delete("/api/sessions/{name}")
async def delete_session(name: str):
    # A session the WBS scheduler is using must not vanish under a running WI:
    # refuse while its work item is unfinished, and drop the mapping otherwise.
    lane_row = _wbs_lane_row(name)
    if lane_row is not None:
        if _wbs_wi_open(lane_row):
            raise HTTPException(
                409,
                "this is a WBS role session and its work item is still open; finish or cancel it in the WorkItems view first",
            )
        wbs_store.drop_lane_session(lane_row["owner_wi"], lane_row["lane"])
    _delete_session_tree(name)
    return {"status": "ok"}


@app.get("/api/projects")
async def list_projects():
    return load_projects(get_sessions_dir())


@app.post("/api/projects")
async def create_project(req: ProjectCreate):
    project = projects_create(get_sessions_dir(), req.name, req.working_dir)
    return {"status": "ok", "id": project["id"], "name": project["name"]}


@app.put("/api/projects/{project_id}")
async def update_project(project_id: str, req: ProjectUpdate):
    """Update a project's name, working directory and secondary directories."""
    project = projects_update(
        get_sessions_dir(),
        project_id,
        name=req.name,
        working_dir=req.working_dir,
        additional_dirs=req.additional_dirs,
    )
    if project is None:
        raise HTTPException(404, "Project not found")
    # Live agents of member sessions pick up the new secondary-directory
    # grants immediately (the prompt's env block is fixed at session start).
    if req.additional_dirs is not None:
        dirs = [str(d) for d in project_additional_dirs(project)]
        for agent in list(agents.values()):
            if agent.session_project_id() == project_id:
                agent.set_project_dirs(dirs)
    return {"status": "ok", "project": project}


@app.delete("/api/projects/{project_id}")
async def delete_project(project_id: str):
    sessions_dir = get_sessions_dir()
    if not projects_delete(sessions_dir, project_id):
        raise HTTPException(404, "Project not found")
    # The project is a grouping only: member sessions are kept and become
    # unassigned (their working_dir is untouched). Live agents drop the
    # project's secondary-directory grants.
    if sessions_dir.exists():
        for sd in sessions_dir.iterdir():
            if sd.is_dir() and (sd / "session.json").exists():
                try:
                    info = json.loads((sd / "session.json").read_text())
                    if info.get("project_id") == project_id:
                        info.pop("project_id", None)
                        (sd / "session.json").write_text(json.dumps(info, indent=2))
                        agent = agents.get(sd.name)
                        if agent is not None:
                            agent.reload_project()
                except Exception:
                    pass
    return {"status": "ok"}


@app.put("/api/sessions/{name}/project")
async def set_session_project(name: str, req: SessionProjectRequest):
    """Assign a session to a project (or unassign with null). This only
    changes the sidebar grouping and the project's secondary-directory
    grants; the session's working_dir is untouched."""
    session_dir = get_sessions_dir() / name
    if not session_dir.exists():
        raise HTTPException(404, "Session not found")
    if req.project_id is not None:
        if get_project(get_sessions_dir(), req.project_id) is None:
            raise HTTPException(404, "Project not found")
    info = json.loads((session_dir / "session.json").read_text())
    if req.project_id is None:
        info.pop("project_id", None)
    else:
        info["project_id"] = req.project_id
    (session_dir / "session.json").write_text(json.dumps(info, indent=2))
    agent = agents.get(name)
    if agent is not None:
        agent.reload_project()
    return {"status": "ok"}


class ModelSelectRequest(BaseModel):
    model: str


@app.put("/api/sessions/{name}/model")
async def set_session_model(name: str, req: ModelSelectRequest):
    """Switch the session's main model. The choice is persisted to
    session.json and takes effect from the next send (an in-flight run picks
    it up at its next completion call)."""
    try:
        get_model(config, req.model)
    except KeyError:
        raise HTTPException(status_code=400, detail=f"unknown model: {req.model}")
    session_dir = get_sessions_dir() / name
    if not session_dir.exists():
        raise HTTPException(404, "Session not found")
    info = json.loads((session_dir / "session.json").read_text())
    info["model"] = req.model
    (session_dir / "session.json").write_text(json.dumps(info, indent=2))
    agent = agents.get(name)
    if agent is not None and agent.kind == "main":
        agent.apply_model(req.model)
    return {"status": "ok", "model": req.model}


@app.put("/api/sessions/{name}/bwrap")
async def set_session_bwrap(name: str, req: UseBwrapRequest):
    """Turn the session's bubblewrap sandbox on or off.

    Persisted to session.json and applied from the next tool call: bash and
    the file tools both run under the sandbox while it is on.
    """
    session_dir = get_sessions_dir() / name
    if not session_dir.exists():
        raise HTTPException(404, "Session not found")
    agent = agents.get(name)
    if agent is not None:
        agent.set_use_bwrap(req.enabled)
    else:
        info = json.loads((session_dir / "session.json").read_text())
        info["use_bwrap"] = req.enabled
        (session_dir / "session.json").write_text(json.dumps(info, indent=2))
    return {"status": "ok", "use_bwrap": req.enabled}


def _load_session_info(session_dir: Path) -> dict:
    """Read ``session.json``, correcting a model choice that no longer names a
    configured model (the ``models`` list in config.yaml can be edited while
    sessions are on disk). The corrected name is written back so the sidebar
    and the next load agree."""
    info = json.loads((session_dir / "session.json").read_text())
    resolved = resolve_model_name(config, info.get("model"))
    if info.get("model") != resolved:
        info["model"] = resolved
        write_json_atomic(session_dir / "session.json", info)
    return info


def _get_or_create_agent(name: str) -> Agent:
    """Return the in-memory agent for a session, creating it from disk if needed.

    Shared by the message, stream, cancel and other endpoints so that a session
    is always loaded consistently.
    """
    agent = agents.get(name)
    if agent is not None:
        return agent
    session_dir = get_sessions_dir() / name
    if not session_dir.exists():
        raise HTTPException(404, "Session not found")
    info = _load_session_info(session_dir)
    subagent_type = info.get("subagent_type")
    if subagent_type:
        # A subagent session restored from disk: rebuild as a sealed, view-only
        # agent (its run is long over; it cannot accept new input).
        agent = create_agent(
            name=name,
            working_dir=info["working_dir"],
            session_dir=session_dir,
            config=config,
            session_id=info.get("session_id"),
            registry=agents,
            parent_session=info.get("parent_session"),
            subagent_type=subagent_type,
            description=info.get("description"),
            depth=info.get("depth", 1),
            sealed=True,
            model_name=info.get("model"),
            use_bwrap=info.get("use_bwrap", True),
        )
        agent.set_additional_dirs(info.get("additional_dirs", []))
        agents[name] = agent
        return agent
    wbs_role = info.get("wbs_role")
    agent = create_agent(
        name=name,
        working_dir=info["working_dir"],
        session_dir=session_dir,
        config=config,
        session_id=info.get("session_id"),
        registry=agents,
        timer_service=timer_service,
        model_name=info.get("model"),
        use_bwrap=info.get("use_bwrap", True),
        wbs_role=wbs_role,
        wbs_lane=info.get("wbs_lane"),
        wbs_owner_wi=info.get("wbs_owner_wi"),
        wbs_service=wbs_scheduler,
        limiter=limiter,
    )
    agent.set_additional_dirs(info.get("additional_dirs", []))
    agent.restore_persisted_tokens(info)
    agents[name] = agent
    if wbs_role:
        lane = info.get("wbs_lane") or wbs_role
        row = wbs_store.get_lane_session(info.get("wbs_owner_wi"), lane) if wbs_store else None
        if row and row.get("current_wi"):
            agent.set_wbs_current_wi(row["current_wi"])
    return agent


@app.post("/api/sessions/{name}/message")
async def send_message(name: str, req: MessageRequest):
    agent = _get_or_create_agent(name)
    if agent.is_sealed():
        raise HTTPException(status_code=409, detail="subagent session has ended, no longer accepts input")
    # "/compact" needs no special casing here: it rides this endpoint as plain
    # text (start or steer), so it can also queue behind an in-flight run; the
    # agent turns it into the compaction turn when the run loop reads it.
    if agent.is_running():
        # Steering only carries text; attached images are ignored mid-run.
        await agent.steer(req.message)
        return {"status": "steered"}
    # The agent runs as an independent task; the HTTP response returns
    # immediately. Output is delivered through the /stream subscription
    # endpoint, so closing the browser never cancels an in-progress run.
    if not agent.enable_vl:
        # Image support is disabled for the session's current model: do not
        # save new attachments, but keep any images already stored in the
        # session history.
        req.images = None
    images: list[Image] = []
    for att in req.images or []:
        images.append(_save_attachment(agent.session_dir, att))
    await agent.start(req.message, images=images or None)
    return {"status": "started"}


class RevertRequest(BaseModel):
    message_id: str
    message: str
    # Filenames (from the edited message's own attachments) to keep; anything
    # unlisted is dropped by the edit.
    keep_images: list[str] = []
    # Newly uploaded attachments, same shape as MessageRequest.images.
    images: list[ImageAttachment] | None = None


@app.post("/api/sessions/{name}/revert")
async def revert_message(name: str, req: RevertRequest):
    agent = _get_or_create_agent(name)
    if agent.is_sealed():
        raise HTTPException(status_code=409, detail="subagent session has ended, no longer accepts input")
    # Rolling back history also drops any armed suspension: the deferred
    # wake result would otherwise land in a context that no longer matches
    # what the model asked to sleep on. (The sleeping turn is the last
    # turn, so any revert point truncates it away entirely.)
    agent.sleep.until = None
    if timer_service is not None and timer_service.is_sleeping(name):
        timer_service.cancel(name)
    new_images: list[Image] = []
    if agent.enable_vl:
        for att in req.images or []:
            new_images.append(_save_attachment(agent.session_dir, att))
    try:
        status = await agent.revert(
            req.message_id,
            req.message,
            keep_images=req.keep_images,
            images=new_images or None,
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="user message not found")
    return {"status": status}


class ForkRequest(BaseModel):
    message_id: str
    message: str
    # Same semantics as RevertRequest: which of the forked message's own
    # attachments survive the (optional) edit, plus new uploads.
    keep_images: list[str] = []
    images: list[ImageAttachment] | None = None


@app.post("/api/sessions/{name}/fork")
async def fork_session(name: str, req: ForkRequest):
    """Branch a new session off this one at a user message.

    The new session copies the source history up to (excluding) the given
    message, inherits the source's model / additional_dirs / project, and
    starts a run with the (possibly edited) message text. The
    source session itself is left untouched. The new session's title comes
    from the forked message.
    """
    src = _get_or_create_agent(name)
    if src.is_sealed():
        raise HTTPException(status_code=409, detail="subagent session cannot be forked")
    try:
        idx = src.history.index_of(req.message_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="fork point must be an existing user message")
    if not isinstance(src.history.raw[idx], UserMessage):
        raise HTTPException(status_code=400, detail="fork point must be an existing user message")
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="message must not be empty")

    src_info = json.loads((src.session_dir / "session.json").read_text())
    session_id = uuid.uuid4().hex
    session_dir = get_sessions_dir() / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    # Inherit everything that defines the session's identity: model choice,
    # granted directories, sandbox switch, project grouping. The title is
    # derived from the forked message (same rule as the auto-namer) and
    # finalized via ``titled`` so the first run never overwrites it.
    info = {
        "name": " ".join(req.message.split())[:50],
        "working_dir": src_info.get("working_dir", str(Path.cwd())),
        "additional_dirs": src_info.get("additional_dirs", []),
        "use_bwrap": src_info.get("use_bwrap", True),
        "model": src.model_name,
        "titled": True,
        "created_at": time.time(),
    }
    if src_info.get("project_id"):
        info["project_id"] = src_info["project_id"]
    (session_dir / "session.json").write_text(json.dumps(info, indent=2))

    # Copy the history prefix as-is (v3 storage dicts keep the message ids, so
    # the fork keeps addressing its own copy). The prefix ends right before a
    # user message, which is always a valid boundary.
    prefix = src.history.raw[:idx]
    payload = {"version": 3, "messages": [m.to_storage_dict() for m in prefix]}
    (session_dir / "history.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False))

    # Image bytes live in the session's images/ directory; the copied history
    # only carries filenames. Copy every file the prefix references, plus the
    # kept attachments of the forked message itself.
    kept = set(req.keep_images)
    needed: set[str] = set()
    for m in prefix:
        for img in getattr(m, "images", None) or []:
            needed.add(img.filename)
    for img in src.history.raw[idx].images or []:
        if img.filename in kept:
            needed.add(img.filename)
    if needed:
        src_images = src.session_dir / "images"
        dst_images = session_dir / "images"
        dst_images.mkdir(parents=True, exist_ok=True)
        for fn in needed:
            f = src_images / fn
            if f.is_file():
                (dst_images / fn).write_bytes(f.read_bytes())

    agent = create_agent(
        name=session_id,
        working_dir=info["working_dir"],
        session_dir=session_dir,
        config=config,
        registry=agents,
        timer_service=timer_service,
        model_name=info["model"],
        use_bwrap=info.get("use_bwrap", True),
    )
    agent.set_additional_dirs(info["additional_dirs"])
    agents[session_id] = agent

    # New attachments for the (possibly edited) forked message are saved into
    # the new session like a normal send.
    images: list[Image] = []
    if agent.enable_vl:
        for att in req.images or []:
            images.append(_save_attachment(agent.session_dir, att))
    await agent.start(req.message, images=images or None)
    return {"status": "ok", "id": session_id, "name": info["name"]}


@app.get("/api/sessions/{name}/stream")
async def stream_session(name: str, request: Request):
    agent = _get_or_create_agent(name)
    queue, snapshot = await agent.attach_subscriber()

    async def event_stream():
        try:
            # init carries a consistent snapshot of committed history plus the
            # current run state; the broker then replays the in-progress run's
            # buffered events through this same queue before live events.
            yield f"data: {json.dumps({'type': 'init', **snapshot}, ensure_ascii=False)}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": keepalive\n\n"
                    continue
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        finally:
            agent.detach_subscriber(queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        # SSE 响应必须禁止一切缓存：没有 Cache-Control 时浏览器可能对 GET
        # 响应做启发式缓存/重验证。多开时"第二个 tab 卡住"的根因（Firefox
        # 对同 URL 在途 GET 的 single-flight 合并）由前端随机 query 绕过。
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/sessions/{name}/cancel")
async def cancel_session(name: str):
    agent = agents.get(name)
    if agent and agent.is_running():
        agent.cancel()
    return {"status": "ok"}


@app.post("/api/sessions/{name}/wake")
async def wake_session(name: str):
    """Wake a session suspended via sleep_until: end the suspension and start
    the wake-up run now (same run the timer would start at the target time)."""
    if timer_service is None:
        raise HTTPException(status_code=500, detail="timer service not ready")
    if not timer_service.is_sleeping(name):
        raise HTTPException(status_code=409, detail="session is not suspended")
    agent = agents.get(name)
    if agent is not None and agent.is_running():
        # Long sibling tools from the sleeping turn are still executing; the
        # wake-up is armed and will fire when the run ends. A plain message
        # can still steer it right now.
        raise HTTPException(status_code=409, detail="session is running; the wake-up is armed for when it goes idle")
    await timer_service.wake(name)
    return {"status": "ok"}


@app.post("/api/sessions/{name}/interrupt")
async def interrupt_session(name: str):
    """Interrupt a running subagent: it stops work and produces a summary.

    A session suspended via sleep_until has no run to interrupt -- the stop
    button cancels the sleep instead: the deferred results are delivered as
    aborted, no wake-up run starts, and the session idles waiting for user
    input (like any stopped tool call). A run that is still executing the
    sleeping turn's batch takes the normal interrupt path (its Cancelled
    handler drops the armed suspension too).
    """
    agent = _get_or_create_agent(name)
    if agent.is_running():
        agent.interrupt()
        # A WBS lane interrupted by the user must not be nudged back to life:
        # mark the item as interrupted and park the lane until a human retries
        # or cancels it from the todo panel.
        if wbs_store is not None and agent.kind == "wbs":
            lane_row = wbs_store.lane_session_by_session(name)
            if lane_row is not None and lane_row.get("current_wi"):
                wbs_store.set_lane_session_state(
                    lane_row["owner_wi"], lane_row["lane"], "stopped"
                )
                wbs_store.set_attention(lane_row["current_wi"], "interrupted", "interrupted by user")
        return {"status": "ok"}
    if timer_service is not None and timer_service.is_sleeping(name):
        await timer_service.abort(name)
    return {"status": "ok"}


@app.post("/api/sessions/{name}/permission")
async def permission_decision(name: str, req: PermissionRequest):
    agent = agents.get(name)
    if agent:
        agent.resolve_permission(req.approved)
    return {"status": "ok"}


@app.post("/api/sessions/{name}/dirs")
async def add_dir(name: str, req: AddDirRequest):
    session_dir = get_sessions_dir() / name
    if not session_dir.exists():
        raise HTTPException(404, "Session not found")

    info = json.loads((session_dir / "session.json").read_text())
    base = Path(info["working_dir"])
    # Grants are stored canonicalized (normalize_dir) so `/foo/`, `/foo` and
    # `~/foo` collapse into one entry; the string-level dedup below then
    # actually works.
    dirs = [str(normalize_dir(d, base)) for d in info.get("additional_dirs", [])]
    path = str(normalize_dir(req.path, base))
    if path not in dirs:
        dirs.append(path)
    info["additional_dirs"] = dirs
    (session_dir / "session.json").write_text(json.dumps(info, indent=2))

    agent = agents.get(name)
    if agent:
        agent.set_additional_dirs(dirs)

    return {"status": "ok", "additional_dirs": dirs}


@app.delete("/api/sessions/{name}/dirs")
async def remove_dir(name: str, req: AddDirRequest):
    session_dir = get_sessions_dir() / name
    if not session_dir.exists():
        raise HTTPException(404, "Session not found")

    info = json.loads((session_dir / "session.json").read_text())
    base = Path(info["working_dir"])
    path = str(normalize_dir(req.path, base))
    # Compare canonical forms: legacy entries like `/foo/` are removed by a
    # `/foo` request (and rewritten in canonical form).
    dirs = [d for d in info.get("additional_dirs", []) if str(normalize_dir(d, base)) != path]
    info["additional_dirs"] = dirs
    (session_dir / "session.json").write_text(json.dumps(info, indent=2))

    agent = agents.get(name)
    if agent:
        agent.set_additional_dirs(dirs)

    return {"status": "ok", "additional_dirs": dirs}


@app.get("/api/sessions/{name}/info")
async def get_session_info(name: str):
    agent = agents.get(name)
    if agent is None:
        session_dir = get_sessions_dir() / name
        if not session_dir.exists():
            raise HTTPException(404, "Session not found")
        info = _load_session_info(session_dir)
        project = project_for_session(get_sessions_dir(), info)
        return {
            "name": name,
            "working_dir": info["working_dir"],
            "is_running": False,
            "token_count": info.get("token_count", 0),
            "max_context_tokens": int(config.get("max_context_tokens", DEFAULT_MAX_CONTEXT_TOKENS)),
            "additional_dirs": info.get("additional_dirs", []),
            "global_dirs": [str(d) for d in normalize_dirs(config.get("allowed_dirs", []) or [], Path(info["working_dir"]))],
            "project_dirs": [str(d) for d in project_additional_dirs(project)],
            "model": info["model"],
        }
    return {
        "name": name,
        "working_dir": str(agent.working_dir),
        "is_running": agent.is_running(),
        "token_count": agent.token_count,
        "max_context_tokens": agent.max_context_tokens,
        "additional_dirs": [str(d) for d in agent.state.additional_dirs],
        "global_dirs": [str(d) for d in agent.state.global_dirs],
        "project_dirs": [str(d) for d in agent.state.project_dirs],
        "model": agent.model_name,
    }


@app.get("/api/sessions/{name}/history")
async def get_history(name: str):
    agent = agents.get(name)
    if agent is not None:
        return agent.history.to_flat_dicts()
    # Agent not loaded: read the file and expand to the flat v1-style list the
    # frontend expects.
    session_dir = get_sessions_dir() / name
    if not session_dir.exists():
        raise HTTPException(404, "Session not found")
    history_path = session_dir / "history.json"
    if history_path.exists():
        from src.trilobite.history import MessageList
        return MessageList(history_path).to_flat_dicts()
    return []


# ── file manager ────────────────────────────────────────────────────────────
# The file manager (issue #49) lets the user browse, diff and edit files in
# the session's workspace directly. It is a user-operated IDE surface, fully
# decoupled from the agent: no history, no permission prompts (paths outside
# the workspace are refused outright). Every path
# goes through resolve_file_path so the workspace boundary and the sensitive
# file filter are enforced exactly like the agent's file tools.

#: Host ``/tmp``. ``resolve_file_path`` allows it implicitly (agent tools need
#: no permission request for scratch files), and the file manager browses it as
#: the session's own ``/tmp`` when the sandbox is off.
_HOST_TMP = Path("/tmp")


def _fs_workspace_roots(agent: Agent) -> list[Path]:
    return [Path(agent.working_dir)] + agent.all_additional_dirs


def _fs_tmp_root(agent: Agent) -> Path:
    """The host directory the session's ``/tmp`` names.

    With the bubblewrap sandbox on, bash and the file tools see the session
    scratch directory as ``/tmp`` (bwrap binds it there, see
    ``sandbox.build_bwrap_argv``), so the file manager browses that same
    directory while addressing it as ``/tmp``. With the sandbox off, ``/tmp``
    is the host's.
    """
    if not (agent.use_bwrap and bwrap_available()):
        return _HOST_TMP
    tmp = agent.session_dir / "tmp"
    try:
        tmp.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return tmp


def _fs_roots(agent: Agent) -> list[Path]:
    return _fs_workspace_roots(agent) + [_fs_tmp_root(agent)]


def _fs_resolve(agent: Agent, path: str) -> Path:
    """Resolve a file-manager path, enforcing the workspace boundary.

    ``/tmp`` names the directory ``_fs_tmp_root`` returns -- the same ``/tmp``
    the agent's tools see, so a worktree the model created as ``/tmp/foo``
    shows up under ``/tmp`` in the tree whatever the sandbox switch says.
    """
    filepath, error, perm_path = resolve_file_path(
        path, Path(agent.working_dir), agent.all_additional_dirs
    )
    if perm_path or error:
        raise HTTPException(status_code=400, detail=error or "path outside workspace")
    tmp_root = _fs_tmp_root(agent)
    roots = _fs_workspace_roots(agent)
    # A workspace that itself lives under /tmp keeps its real path.
    if (
        tmp_root != _HOST_TMP
        and filepath.is_relative_to(_HOST_TMP)
        and not any(filepath.is_relative_to(r) for r in roots)
    ):
        filepath = tmp_root / filepath.relative_to(_HOST_TMP)
    # The /tmp rewrite looks the path up a second time, and every open below
    # follows symlinks at read time rather than here: a link inside the session
    # scratch (or the workspace) must not lead out of the session's roots.
    allowed = [r.resolve() for r in roots + [tmp_root]]
    resolved = filepath.resolve()
    if not any(resolved.is_relative_to(r) for r in allowed):
        raise HTTPException(status_code=400, detail="path outside workspace")
    return resolved


def _fs_root_for(agent: Agent, path: Path) -> Path:
    """The root *path* is listed and diffed against.

    Normally its workspace root (working_dir, an additional_dir or the
    session's ``/tmp``), unless a git repository -- e.g. a linked worktree
    (``.git`` file) created under ``/tmp`` -- sits in between: that repository
    becomes the root, so its files get their own git statuses and diffs.
    """
    for root in _fs_roots(agent):
        try:
            path.relative_to(root)
        except ValueError:
            continue
        return nearest_git_root(path, root)
    raise HTTPException(status_code=400, detail="path outside workspace")


def _fs_read_text(filepath: Path) -> str:
    """Read a text file for the file manager; binary and oversized files are refused."""
    if not filepath.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    if filepath.stat().st_size > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="file too large (use the agent's read tool for paging)")
    raw = filepath.read_bytes()
    if b"\x00" in raw:
        raise HTTPException(status_code=400, detail="binary file")
    return raw.decode("utf-8", errors="replace")


def _fs_diff_base(root: Path, base: str | None) -> str:
    """The ref to diff the workspace against: the caller's choice when it still
    resolves, otherwise the repo's own default branch. ``""`` when there is
    nothing to compare with (outside git, or a repo without commits)."""
    if not is_git_repo(root):
        return ""
    if base and ref_exists(root, base):
        return base
    return default_diff_base(root)


@app.get("/api/sessions/{name}/fs/list")
async def fs_list(name: str, path: str, base: str | None = None):
    agent = _get_or_create_agent(name)
    dir_path = _fs_resolve(agent, path)
    if not dir_path.is_dir():
        raise HTTPException(status_code=400, detail="not a directory")
    root = _fs_root_for(agent, dir_path)
    relpath = str(dir_path.relative_to(root)) if dir_path != root else ""
    resolved_base = _fs_diff_base(root, base)
    listing = list_dir(root, relpath, resolved_base or None)
    return {
        "path": str(dir_path),
        "name": dir_path.name or str(dir_path),
        "base": resolved_base,
        **listing,
    }


@app.get("/api/sessions/{name}/fs/file")
async def fs_read(name: str, path: str):
    agent = _get_or_create_agent(name)
    filepath = _fs_resolve(agent, path)
    return {"path": str(filepath), "content": _fs_read_text(filepath)}


@app.get("/api/sessions/{name}/fs/image")
async def fs_image(name: str, path: str):
    """Serve a picture for the file manager's image view.

    Any format the browser renders is served as-is (SVG included); the frontend
    always displays it through an ``<img>``, where scripts never run, and SVG
    responses additionally carry a sandboxing CSP for a directly opened URL.
    """
    agent = _get_or_create_agent(name)
    filepath = _fs_resolve(agent, path)
    ext = filepath.suffix.lower()
    if ext not in IMAGE_EXTS:
        raise HTTPException(status_code=400, detail="not an image file")
    if not filepath.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    if filepath.stat().st_size > MAX_IMAGE_SIZE:
        raise HTTPException(status_code=413, detail="image too large")
    raw = filepath.read_bytes()
    headers = {}
    if ext == ".svg":
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    headers["X-Content-Type-Options"] = "nosniff"
    return Response(raw, media_type=ext_to_mime(ext), headers=headers)


@app.get("/api/sessions/{name}/fs/diff")
async def fs_diff(name: str, path: str, base: str | None = None):
    agent = _get_or_create_agent(name)
    filepath = _fs_resolve(agent, path)
    current = _fs_read_text(filepath)
    root = _fs_root_for(agent, filepath)
    relpath = str(filepath.relative_to(root))
    resolved_base = _fs_diff_base(root, base)
    if resolved_base:
        base_content, error = show_base_content(root, resolved_base, relpath)
        if error:
            raise HTTPException(status_code=400, detail=error)
    else:
        # No baseline to compare with: the whole file counts as new.
        base_content = None
    rows = build_diff_rows(base_content, current)
    if len(rows) > MAX_DIFF_ROWS:
        raise HTTPException(status_code=413, detail="diff too large")
    return {"rows": rows, "base": resolved_base, "untracked": base_content is None}


@app.put("/api/sessions/{name}/fs/file")
async def fs_write(name: str, req: FsWriteRequest):
    agent = _get_or_create_agent(name)
    filepath = _fs_resolve(agent, req.path)
    if not filepath.parent.is_dir():
        raise HTTPException(status_code=400, detail="parent directory not found")
    style = "lf"
    if filepath.is_file():
        style = detect_line_ending(_fs_read_text(filepath))
    # Normalize whatever the textarea sent to LF, then restore the original
    # line-ending style (same as the edit tool).
    content = req.content.replace("\r\n", "\n").replace("\r", "\n")
    filepath.write_bytes(materialize(content, style).encode("utf-8"))
    return {"ok": True}


@app.get("/api/sessions/{name}/images/{filename}")
async def get_image(name: str, filename: str):
    session_dir = get_sessions_dir() / name
    if not session_dir.exists():
        raise HTTPException(404, "Session not found")
    # Only serve hash-style filenames under the session's images directory.
    if not re.fullmatch(r"[a-f0-9]{12}\.[a-z0-9]+", filename):
        raise HTTPException(400, "invalid image filename")
    path = session_dir / "images" / filename
    if not path.is_file():
        raise HTTPException(404, "image not found")
    mime = ext_to_mime(path.suffix)
    return Response(path.read_bytes(), media_type=mime)


#: Extensions the scratch-dir endpoint serves: the raster formats a browser
#: renders as a picture (an SVG would run script when opened directly).
TMP_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})


@app.get("/api/sessions/{name}/tmp/{filepath:path}")
async def get_tmp_image(name: str, filepath: str):
    """Serve a picture the session wrote into its own scratch dir.

    The model shows the user a picture with an ordinary markdown image whose
    target is the ``/tmp`` path it knows (``![chart](/tmp/chart.png)``); the
    browser cannot read that path, so the chat view rewrites it to this URL.
    Only image files inside the session's scratch dir are served, and the path
    may not climb out of it. All ``/api/*`` responses carry
    ``Cache-Control: no-store``: a regenerated file keeps its path, and the
    chat must never show the previous picture from cache.
    """
    if name in ("", ".", ".."):
        raise HTTPException(404, "Session not found")
    session_dir = get_sessions_dir() / name
    if not session_dir.is_dir():
        raise HTTPException(404, "Session not found")
    # Sandbox on: the session's own tmp/ is its /tmp; off: the host's /tmp.
    tmp_dir = session_tmp_dir(session_dir).resolve()
    target = (tmp_dir / filepath).resolve()
    if not target.is_relative_to(tmp_dir):
        raise HTTPException(400, "invalid image path")
    if target.suffix.lower() not in TMP_IMAGE_EXTS:
        raise HTTPException(400, "not an image")
    if not target.is_file():
        raise HTTPException(404, "image not found")
    if target.stat().st_size > MAX_IMAGE_SIZE:
        raise HTTPException(413, "image too large")
    return Response(target.read_bytes(), media_type=ext_to_mime(target.suffix))


# Debug page: every icon used by the frontend, standard Unicode vs the
# vendored Material Symbols subset (see frontend/public/debug-icons.html).
# Served outside /api so it works without a token, like the static assets.
@app.get("/debug/icons")
async def debug_icons():
    path = Path(__file__).parent / "static" / "debug-icons.html"
    if not path.is_file():
        raise HTTPException(404, "debug-icons.html not found — rebuild the frontend (npm run build)")
    return HTMLResponse(path.read_text(encoding="utf-8"))


# ── work items (WBS) ───────────────────────────────────────────────────────
# The whole tree lives in one SQLite database and is driven by the scheduler:
# these endpoints are the UI's fine-grained access, while the agent gets the
# coarse one through the ``wbs`` tool. Both funnel into the same store methods.

class WbsItemsRequest(BaseModel):
    parent_wi: int | None = None
    project: str | None = None
    place: str = "end"
    anchor: int | None = None
    items: list[dict] | None = None
    dry_run: bool = False
    work_dir: str | None = None


class WbsUpdateRequest(BaseModel):
    name: str | None = None
    depends_on: list[int] | None = None
    description: str | None = None
    role: str | None = None
    lane: str | None = None
    sequence_num: int | None = None
    project_id: str | None = None
    review: bool | None = None
    # Complete image list for the description ([{filename, name}]): images are
    # stored as rows, never derived from the description text.
    images: list[dict] | None = None
    move_to: int | None = None
    place: str | None = None
    anchor: int | None = None
    dry_run: bool = False


class WbsActionRequest(BaseModel):
    notes: str | None = None
    passed: bool | None = None


class WbsSchedulerRequest(BaseModel):
    enabled: bool


class WbsFiltersRequest(BaseModel):
    active: list[dict] = []
    presets: list[list[dict]] = []


class WbsCommentRequest(BaseModel):
    text: str


def _wbs_store() -> WorkItemStore:
    if wbs_store is None:
        raise HTTPException(503, "WBS is not initialised yet")
    return wbs_store


def _wbs_item(store: WorkItemStore, row: dict, ready_ids: set[int] | None = None) -> dict:
    """Project a database row into the shape the frontend consumes."""
    wi = row["wi_number"]
    item = {
        "wi_number": wi,
        "display": format_wi(wi),
        "parent_wi": row.get("parent_wi"),
        "sequence_num": row["sequence_num"],
        "name": row["name"],
        # Set by the todo pass (ancestor titles joined with ' . '); list and
        # tree rows carry only their own name.
        "title_path": row.get("title_path"),
        "description": row.get("description") or "",
        "role": row.get("role"),
        "lane": row.get("lane"),
        "lane_effective": row.get("lane") or row.get("role"),
        "status": row["status"],
        "is_atomic": store.is_atomic(wi),
        "is_review_wi": bool(row.get("is_review_wi")),
        "review_result": row.get("review_result"),
        "project_id": row.get("project_id"),
        "project_name": store.project_name(row.get("project_id")),
        "iteration": row.get("iteration") or 0,
        "iteration_of": row.get("iteration_of"),
        "attention": row.get("attention"),
        "attempts": row.get("attempts") or 0,
        "last_error": row.get("last_error"),
        "create_time": row.get("create_time"),
        "start_time": row.get("start_time"),
        "complete_time": row.get("complete_time"),
        "updated_at": row.get("updated_at"),
        "depends_on": row.get("depends_on") or store.deps_of(wi),
        "images": store.files_of(wi),
        "pending_deps": row.get("pending_deps") or [],
        "deps_ok": bool(row.get("deps_ok", True)),
        "sessions": [
            {
                "role": session["role"],
                "lane": session["lane"],
                "session_id": session["session_id"],
                "state": session["state"],
                "current_wi": session["current_wi"],
            }
            for session in store.lane_sessions_of(wi)
        ],
        "ready": bool(ready_ids and wi in ready_ids),
        # The session behind the WI: its directory still exists (created), it
        # is gone (removed), or no session ever ran this WI (none).
        "session": _wbs_session_ref(store, wi),
    }
    if item["parent_wi"]:
        peers = [
            sibling["wi_number"]
            for sibling in store.children_of(item["parent_wi"])
            if sibling["sequence_num"] == row["sequence_num"] and sibling["wi_number"] != wi
        ]
        item["parallel_peers"] = peers
    else:
        item["parallel_peers"] = []
    return item


def _wbs_session_ref(store: WorkItemStore, wi: int) -> dict:
    # Only atomic WIs run in a session; a decomposition node never has one.
    session_id = store.session_of(wi) if store.is_atomic(wi) else None
    if not session_id:
        return {"state": "none", "session_id": None}
    exists = (get_sessions_dir() / session_id / "session.json").exists()
    return {"state": "created" if exists else "removed", "session_id": session_id}


def _wbs_pick_item(row: dict, project_names: dict[str, str]) -> dict:
    """Lean projection for search results: what a picker row renders, nothing
    that needs another query."""
    wi = row["wi_number"]
    return {
        "wi_number": wi,
        "display": format_wi(wi),
        "parent_wi": row.get("parent_wi"),
        "name": row["name"],
        "role": row.get("role"),
        "lane": row.get("lane"),
        "lane_effective": row.get("lane_effective") or row.get("lane") or row.get("role"),
        "status": row["status"],
        "review_result": row.get("review_result"),
        "attention": row.get("attention"),
        "is_atomic": bool(row.get("is_atomic", True)),
        "project_id": row.get("project_id"),
        "project_name": project_names.get(row.get("project_id") or ""),
    }


def _ready_ids(store: WorkItemStore) -> set[int]:
    ready, _ = store._readiness()
    return {row["wi_number"] for row in ready}


@app.post("/api/wbs/files")
async def wbs_upload_file(req: ImageAttachment):
    """Store an image a WI description embeds; returns its hashed file name.

    The returned ``path`` is the markdown target the editor inserts
    (``/tmp/<name>``): the scheduler stages the stored file at that path in
    the lane session's scratch directory."""
    mime = (req.mime_type or "").lower()
    if not mime.startswith("image/"):
        raise HTTPException(400, f"unsupported image type: {mime or 'unknown'}")
    try:
        data = _decode_data_url(req.data_url)
    except ValueError:
        raise HTTPException(400, "invalid data URL")
    if not data:
        raise HTTPException(400, "empty image")
    if len(data) > WI_IMAGE_MAX_BYTES:
        raise HTTPException(400, "image too large")
    filename = store_wi_image(data, mime, req.original_name or "")
    return {"filename": filename, "path": f"/tmp/{filename}"}


@app.get("/api/wbs/files/{filename}")
async def wbs_file(filename: str):
    path = wi_file_path(filename)
    if path is None:
        raise HTTPException(400, "invalid image filename")
    if not path.is_file():
        raise HTTPException(404, "image not found")
    return Response(path.read_bytes(), media_type=ext_to_mime(path.suffix))


@app.get("/api/wbs/state")
async def wbs_state(since: int | None = None):
    store = _wbs_store()
    state = wbs_scheduler.state() if wbs_scheduler is not None else {"version": store.version()}
    state["since"] = since
    return state


@app.post("/api/wbs/scheduler")
async def wbs_scheduler_toggle(req: WbsSchedulerRequest):
    _wbs_store().set_scheduler_enabled(req.enabled)
    return {"status": "ok", "enabled": req.enabled}


@app.get("/api/wbs/filters")
async def wbs_get_filters():
    return _wbs_store().wbs_filters()


@app.put("/api/wbs/filters")
async def wbs_put_filters(req: WbsFiltersRequest):
    try:
        return _wbs_store().set_wbs_filters(req.active, req.presets)
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.get("/api/wbs/projects")
async def wbs_projects():
    store = _wbs_store()
    counts: dict[str, int] = {}
    for row in store._rows():
        pid = row.get("project_id")
        if pid:
            counts[pid] = counts.get(pid, 0) + 1
    projects = []
    for project in load_projects(get_sessions_dir()):
        work_dir = project.get("working_dir") or ""
        projects.append(
            {
                "id": project.get("id"),
                "name": project.get("name"),
                "working_dir": work_dir,
                "wi_count": counts.get(project.get("id"), 0),
                "exists": bool(work_dir) and os.path.isdir(work_dir),
            }
        )
    return projects


@app.get("/api/wbs/items")
async def wbs_items(
    name: str | None = None,
    status: str | None = None,
    role: str | None = None,
    lane: str | None = None,
    project: str | None = None,
    parent_wi: int | None = None,
    is_atomic: bool | None = None,
    limit: int = 500,
    offset: int = 0,
):
    store = _wbs_store()
    parent: Any = parent_wi if parent_wi is not None else "any"
    statuses = [s.strip().upper() for s in status.split(",")] if status else None
    try:
        rows = store.list_items(
            parent=parent,
            name=name,
            status=statuses,
            role=role,
            lane=lane,
            project=project,
            atomic_only=bool(is_atomic),
            limit=limit,
            offset=offset,
        )
    except WbsError as e:
        raise HTTPException(400, str(e))
    ready = _ready_ids(store)
    return [_wbs_item(store, row, ready) for row in rows]


@app.get("/api/wbs/search")
async def wbs_search(q: str = "", limit: int = 10, exclude_subtree: int | None = None):
    """Picker lookup: a WI number or name substring, capped at ``limit`` rows.

    Unlike ``/items`` it neither scans the tree for readiness nor runs a query
    per row, so it stays cheap however large the WBS grows."""
    store = _wbs_store()
    rows = store.search_items(q, limit=limit, exclude_subtree=exclude_subtree)
    project_names = {p.get("id"): p.get("name") for p in store.projects()}
    return [_wbs_pick_item(row, project_names) for row in rows]


@app.get("/api/wbs/tree")
async def wbs_tree(project_id: str | None = None, root_wi: int | None = None, depth: int = 10):
    store = _wbs_store()
    ready = _ready_ids(store)

    def walk(wi: int, level: int) -> dict:
        row = store.must_get(wi)
        item = _wbs_item(store, row, ready)
        item["children"] = [
            walk(child["wi_number"], level - 1) for child in store.children_of(wi)
        ] if level > 0 else []
        return item

    roots = [root_wi] if root_wi else [r["wi_number"] for r in store.children_of(None)]
    out = []
    for root in roots:
        row = store.get(root)
        if row is None:
            continue
        if project_id and row.get("project_id") != project_id:
            continue
        out.append(walk(root, depth))
    return out


@app.get("/api/wbs/items/{wi}")
async def wbs_item(wi: str):
    store = _wbs_store()
    try:
        wi_number = parse_wi(wi)
    except WbsError as e:
        raise HTTPException(400, str(e))
    if store.get(wi_number) is None:
        raise HTTPException(404, "Work item not found")
    ready = _ready_ids(store)
    row = store.inspect(wi_number, with_notes=True, depth=2)
    item = _wbs_item(store, row, ready)
    item["notes"] = row.get("notes", [])
    item["lineage"] = [_wbs_item(store, parent, ready) for parent in store.lineage(wi_number)]
    item["children"] = [_wbs_item(store, child, ready) for child in row["children"]]
    return item


@app.post("/api/wbs/items")
async def wbs_create_item(req: WbsItemsRequest):
    store = _wbs_store()
    if not req.items:
        raise HTTPException(400, "items is required")
    try:
        return store.create_tree(
            req.items,
            parent=req.parent_wi,
            place=req.place,
            anchor=req.anchor,
            project=req.project,
            work_dir=req.work_dir or str(Path.cwd()),
            dry_run=req.dry_run,
            author="user",
        )
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.post("/api/wbs/items/{wi}/children")
async def wbs_create_children(wi: str, req: WbsItemsRequest):
    store = _wbs_store()
    try:
        parent = parse_wi(wi)
        if not req.items:
            raise HTTPException(400, "items is required")
        return store.create_tree(
            req.items,
            parent=parent,
            place=req.place,
            anchor=req.anchor,
            dry_run=req.dry_run,
            author="user",
        )
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.put("/api/wbs/items/{wi}/children")
async def wbs_save_children(wi: str, req: WbsItemsRequest):
    """Apply a whole child list (edits + order + new items) in one transaction."""
    store = _wbs_store()
    if not req.items:
        raise HTTPException(400, "items is required")
    try:
        return store.save_children(parse_wi(wi), req.items, author="user")
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.post("/api/wbs/items/tree")
async def wbs_create_tree(req: WbsItemsRequest):
    store = _wbs_store()
    if not req.items:
        raise HTTPException(400, "items is required")
    try:
        return store.create_tree(
            req.items,
            parent=req.parent_wi,
            place=req.place,
            anchor=req.anchor,
            project=req.project,
            work_dir=req.work_dir or str(Path.cwd()),
            dry_run=req.dry_run,
            author="user",
        )
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.patch("/api/wbs/items/{wi}")
async def wbs_update_item(wi: str, req: WbsUpdateRequest):
    store = _wbs_store()
    try:
        # Prerequisites live in their own table, so they are written by their own
        # call -- same request, one transaction each.
        if req.depends_on is not None:
            store.set_deps(parse_wi(wi), req.depends_on, author="user")
        return store.update_item(
            parse_wi(wi),
            name=req.name,
            description=req.description,
            role=req.role if req.role is not None else "keep",
            lane=req.lane if req.lane is not None else "keep",
            seq=req.sequence_num,
            project=req.project_id if req.project_id is not None else "keep",
            review=req.review,
            images=req.images,
            dry_run=req.dry_run,
            author="user",
        )
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.post("/api/wbs/items/{wi}/move")
async def wbs_move_item(wi: str, req: WbsUpdateRequest):
    store = _wbs_store()
    if req.move_to is None:
        raise HTTPException(400, "move_to is required")
    try:
        return store.update_item(
            parse_wi(wi),
            move_to=req.move_to,
            place=req.place or "end",
            anchor=req.anchor,
            dry_run=req.dry_run,
            author="user",
        )
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.post("/api/wbs/items/{wi}/close")
async def wbs_close_item(wi: str, req: WbsActionRequest):
    store = _wbs_store()
    try:
        return store.close_item(parse_wi(wi), notes=req.notes, author="user")
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.post("/api/wbs/items/{wi}/cancel")
async def wbs_cancel_item(wi: str, req: WbsActionRequest):
    store = _wbs_store()
    try:
        return store.cancel_item(parse_wi(wi), notes=req.notes, author="user")
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.post("/api/wbs/items/{wi}/review")
async def wbs_review_item(wi: str, req: WbsActionRequest):
    store = _wbs_store()
    if req.passed is None:
        raise HTTPException(400, "passed is required")
    try:
        return store.review_item(
            parse_wi(wi), passed=bool(req.passed), notes=req.notes, author="user"
        )
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.post("/api/wbs/items/{wi}/retry")
async def wbs_retry_item(wi: str):
    store = _wbs_store()
    try:
        return store.retry_item(parse_wi(wi))
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.post("/api/wbs/items/{wi}/comments")
async def wbs_comment(wi: str, req: WbsCommentRequest):
    store = _wbs_store()
    try:
        wi_number = parse_wi(wi)
        store.must_get(wi_number)
        with store.db.transaction():
            store.add_note(wi_number, "user", "comment", req.text)
            store.bump_version()
        return {"status": "ok"}
    except WbsError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/wbs/items/{wi}")
async def wbs_delete_item(wi: str):
    """Delete a subtree recursively. Running items are refused, closed ones are fine."""
    store = _wbs_store()
    try:
        deleted = store.delete_subtree(parse_wi(wi))
        return {"status": "ok", "deleted": deleted}
    except WbsError as e:
        raise HTTPException(409, str(e))


@app.get("/api/wbs/todo")
async def wbs_todo():
    store = _wbs_store()
    ready = _ready_ids(store)
    todo = store.todo()
    return {
        key: [_wbs_item(store, row, ready) for row in rows]
        for key, rows in todo.items()
    }


@app.get("/api/wbs/events")
async def wbs_events(limit: int = 200, wi: int | None = None):
    return _wbs_store().recent_events(limit=limit, wi=wi)


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")


def _read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _socket_is_live(path: Path) -> bool:
    """Whether something is listening on the unix socket at ``path``.

    The socket, not the pid file, decides: a shutdown / power-off / ``kill -9``
    leaves both files behind, and after a reboot the pid in the file usually
    belongs to an unrelated process -- only a socket that accepts a connection
    proves a server is still there. Everything else (missing file, refused
    connection, not a socket at all) marks a leftover that may be removed.
    """
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(str(path))
    except (TimeoutError, BlockingIOError):  # accept queue full: it is alive
        return True
    except OSError:  # ENOENT / ECONNREFUSED / ENOTSOCK / EACCES: not connectable
        return False
    else:
        return True
    finally:
        probe.close()


def _claim_socket(sock_path: Path, pid_path: Path) -> None:
    """Refuse to steal a live server's socket; drop the leftovers of a dead one.

    A crashed or power-cut server leaves ``sock_path`` and ``pid_path`` behind.
    Those are cleaned up (``bind`` also refuses an existing path) so startup
    always recovers on its own; only a socket that is actually listening blocks
    a second server, and then the pid file says who to stop.
    """
    if _socket_is_live(sock_path):
        pid = _read_pid(pid_path)
        who = f" (pid {pid})" if pid is not None else ""
        raise RuntimeError(
            f"another Trilobite server is already listening on {sock_path}{who};"
            f" stop it, or delete {sock_path} if it is stale"
        )
    for path in (sock_path, pid_path):
        try:
            path.unlink()
        except OSError:  # missing, or not ours to remove: bind() reports the rest
            pass


def _bind_uds(path: Path) -> socket.socket:
    """Bind the unix socket the CLI talks to.

    Mode 0600: the CLI runs as the same user, nobody else needs it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.setblocking(False)
    sock.bind(str(path))
    os.chmod(path, 0o600)
    return sock


def _release_socket(sock_path: Path | None, pid_path: Path) -> None:
    """Remove the socket and pid file if they still belong to this process."""
    if _read_pid(pid_path) == os.getpid():
        try:
            pid_path.unlink()
        except OSError:
            pass
    if sock_path is not None:
        try:
            sock_path.unlink()
        except OSError:
            pass


def main():
    """Start the web server (``trilobite -s`` / ``python -m src.trilobite.server``).

    Argument parsing and mode dispatch live in ``src/trilobite/main.py`` so the
    CLI modes never import this module.
    """
    import uvicorn

    cfg = init_config()
    token = ensure_auth_token()
    token_path = get_config_dir() / TOKEN_FILE
    host = str(cfg["host"]).strip()
    port = int(cfg["port"])
    print(f"Trilobite {get_pkg_version()}")
    print(f"Trilobite web UI: http://{host}:{port}/?token={token}")
    print(f"Access key: {token}")
    print(f"Access key saved to {token_path}")
    log_level = str(cfg.get("log_level", "WARNING")).lower()

    # Two listeners: TCP for browsers, the unix socket for `trilobite -t/-c`.
    uv_config = uvicorn.Config(app, host=host, port=port, access_log=False, log_level=log_level)
    server = uvicorn.Server(uv_config)
    tcp = uv_config.bind_socket()

    sock_path = get_socket_path()
    pid_path = get_pid_path()
    try:
        _claim_socket(sock_path, pid_path)
    except RuntimeError as e:  # a live server owns the socket
        tcp.close()
        print(f"✗ {e}", file=sys.stderr)
        sys.exit(1)
    try:
        uds = _bind_uds(sock_path)
    except OSError as e:
        # No unix socket here -- path too long for sun_path, unwritable dir,
        # unsupported platform, ... The CLI falls back to TCP as well.
        print(f"! unix socket unavailable (socket {sock_path}: {e}); using TCP only", file=sys.stderr)
        try:
            server.run(sockets=[tcp])
        finally:
            tcp.close()
        return
    print(f"CLI socket: {sock_path}")

    # Record the owner: a later start names this pid when the socket is taken,
    # and cleanup only removes files that are still ours.
    pid_path.write_text(f"{os.getpid()}\n")
    try:
        server.run(sockets=[tcp, uds])
    finally:
        for s in (tcp, uds):
            s.close()
        _release_socket(sock_path, pid_path)


if __name__ == "__main__":
    main()
