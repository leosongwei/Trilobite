"""Project persistence.

Projects are lightweight session-grouping folders: each project records a
name, a working directory (used as the default when creating sessions from
it) and a list of secondary directories (extra allowed directories granted
to every member session), while member sessions keep their own working_dir
and merely reference the project id in session.json. Deleting a project only
removes the grouping - member sessions stay as unassigned sessions.

Projects live in a single ``projects.json`` next to the session
directories (``get_sessions_dir()``), so copying the sessions directory
also carries the grouping.
"""

import json
import time
import uuid
from pathlib import Path
from src.trilobite.file_access import normalize_dirs
from src.trilobite.jsonio import write_json_atomic

PROJECTS_FILE = "projects.json"


def load_projects(sessions_dir: Path) -> list[dict]:
    path = sessions_dir / PROJECTS_FILE
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text())
        projects = data.get("projects", [])
        for p in projects:
            p.setdefault("additional_dirs", [])
        return projects
    except Exception:
        return []


def save_projects(sessions_dir: Path, projects: list[dict]) -> None:
    write_json_atomic(sessions_dir / PROJECTS_FILE, {"version": 1, "projects": projects})


def create_project(sessions_dir: Path, name: str, working_dir: str) -> dict:
    projects = load_projects(sessions_dir)
    project = {
        "id": uuid.uuid4().hex,
        "name": name,
        "working_dir": working_dir,
        "additional_dirs": [],
        "created_at": time.time(),
    }
    projects.append(project)
    save_projects(sessions_dir, projects)
    return project


def get_project(sessions_dir: Path, project_id: str | None) -> dict | None:
    """Look up a project by id, or None when missing / no id."""
    if not project_id:
        return None
    for p in load_projects(sessions_dir):
        if p.get("id") == project_id:
            return p
    return None


def project_for_session(sessions_dir: Path, info: dict) -> dict | None:
    """The project a session belongs to (from its session.json ``info``)."""
    return get_project(sessions_dir, info.get("project_id"))


def project_additional_dirs(project: dict | None) -> list[Path]:
    """The project's secondary directories as canonical absolute paths."""
    if not project:
        return []
    return normalize_dirs(
        project.get("additional_dirs", []), Path(project["working_dir"])
    )


def update_project(
    sessions_dir: Path,
    project_id: str,
    *,
    name: str | None = None,
    working_dir: str | None = None,
    additional_dirs: list[str] | None = None,
) -> dict | None:
    """Update a project's name / working directory / secondary directories.

    Secondary directories are canonicalized (``~`` expanded, symlinks
    resolved, relative paths against the project's working directory - the
    new one when it changes in the same call). Returns the updated project,
    or None if it did not exist.
    """
    projects = load_projects(sessions_dir)
    for p in projects:
        if p.get("id") != project_id:
            continue
        if name is not None:
            p["name"] = name
        if working_dir is not None:
            p["working_dir"] = working_dir
        if additional_dirs is not None:
            p["additional_dirs"] = [
                str(d) for d in normalize_dirs(additional_dirs, Path(p["working_dir"]))
            ]
        save_projects(sessions_dir, projects)
        return p
    return None


def delete_project(sessions_dir: Path, project_id: str) -> bool:
    """Remove a project. Returns True if it existed, False otherwise."""
    projects = load_projects(sessions_dir)
    remaining = [p for p in projects if p.get("id") != project_id]
    if len(remaining) == len(projects):
        return False
    save_projects(sessions_dir, remaining)
    return True
