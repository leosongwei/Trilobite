"""YAML work-item templates (``~/.config/trilobite/wi_template/``).

A template is a small, parameterised tree description: it is *not* data, just a
script that produces the same node specs ``wbs create`` takes, so instantiating
one uses the very same store path (single transaction, same validation).

Templates are rescanned on every call, so editing a YAML file never needs a
restart; a broken file only takes itself out of action (its ``errors`` are
reported instead).
"""

import re
from pathlib import Path
from typing import Any

import yaml

from src.trilobite.config import get_config_dir
from src.trilobite.wbs_store import MAX_DEPTH, MAX_NODES, WbsError, WorkItemStore

TEMPLATE_DIR_NAME = "wi_template"
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")
_STRING_FIELDS = ("name", "description")
_TABLES = ("item", "root", "tree")

EXAMPLE_TEMPLATE = """\
name: Feature development
description: From reading the code to a human sign-off
params:
  - name: feature
    required: true
    description: feature name
  - name: repo_path
    default: src/
    description: source root

item:
  name: "{{ feature }}"
  description: |
    Implement: {{ feature }}
    Source root: {{ repo_path }}
  children:
    - name: confirm workitems
      role: user
      description: |
        Confirm the plan and scope before anything runs: {{ feature }}
    - name: understand context
      role: reviewer
      description: Read {{ repo_path }} and write down the implementation points
    - name: design
      role: builder
      description: Write the design (interfaces and data structures)
    - name: design review
      role: reviewer
      is_review_wi: true
      description: Review the design; a rejection starts the next iteration
    - name: coding
      role: builder
    - name: code review
      role: reviewer
      is_review_wi: true
    - name: final review
      role: user
      is_review_wi: true
"""


def get_template_dir() -> Path:
    return get_config_dir() / TEMPLATE_DIR_NAME


def ensure_template_dir() -> Path:
    """Create the template directory, seeding ``example.yaml`` once when empty."""
    directory = get_template_dir()
    directory.mkdir(parents=True, exist_ok=True)
    if not any(directory.iterdir()):
        (directory / "example.yaml").write_text(EXAMPLE_TEMPLATE, encoding="utf-8")
    return directory


def _template_id(path: Path, base: Path) -> str:
    return path.relative_to(base).with_suffix("").as_posix()


def discover_templates() -> list[dict]:
    """Parse every template on disk; failures are reported, not raised."""
    base = ensure_template_dir()
    out: list[dict] = []
    for path in sorted(base.rglob("*.y*ml")):
        if not path.is_file():
            continue
        template = parse_template_file(path, base)
        out.append(template)
    out.sort(key=lambda t: t["id"])
    return out


def get_template(template_id: str) -> dict:
    for template in discover_templates():
        if template["id"] == template_id:
            return template
    available = ", ".join(t["id"] for t in discover_templates()) or "(none)"
    raise WbsError(f'Error: template "{template_id}" not found. Available: {available}.')


def parse_template_file(path: Path, base: Path | None = None) -> dict:
    base = base or get_template_dir()
    template: dict[str, Any] = {
        "id": _template_id(path, base),
        "name": _template_id(path, base),
        "description": "",
        "params": [],
        "item": None,
        "errors": [],
    }
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        template["errors"].append(f"YAML could not be parsed: {e}")
        return template
    if not isinstance(raw, dict):
        template["errors"].append("the template root must be a mapping.")
        return template

    template["name"] = str(raw.get("name") or template["id"])
    template["description"] = str(raw.get("description") or "")

    params = raw.get("params") or []
    if not isinstance(params, list):
        template["errors"].append("params must be a list.")
        params = []
    seen: set[str] = set()
    for entry in params:
        if not isinstance(entry, dict) or not entry.get("name"):
            template["errors"].append("every param needs a name.")
            continue
        name = str(entry["name"]).strip()
        if name in seen:
            template["errors"].append(f"duplicate param name: {name}")
            continue
        seen.add(name)
        required = bool(entry.get("required"))
        default = entry.get("default")
        if required and default not in (None, ""):
            template["errors"].append(f"param {name} declares both required and default.")
        template["params"].append(
            {
                "name": name,
                "required": required,
                "default": default,
                "description": str(entry.get("description") or ""),
            }
        )

    item = None
    for key in _TABLES:
        if key in raw:
            item = raw[key]
            break
    if item is None:
        template["errors"].append("no tree root: describe the tree under item: {...}.")
        return template
    template["item"] = item

    declared = {p["name"] for p in template["params"]}
    errors = _validate_node(item, declared, depth=1, is_root=True)
    template["errors"].extend(errors)

    if not template["errors"]:
        try:
            template["node_count"] = len(_flatten(item))
        except Exception:
            template["node_count"] = 0
    return template


def _flatten(node: Any) -> list[Any]:
    out = [node]
    for child in (node.get("children") or []) if isinstance(node, dict) else []:
        out.extend(_flatten(child))
    return out


def _validate_node(node: Any, declared: set[str], depth: int, is_root: bool = False) -> list[str]:
    errors: list[str] = []
    if not isinstance(node, dict):
        return ["a node must be a mapping (name: ..., role: ...)."]
    if depth > MAX_DEPTH:
        return [f"deeper than {MAX_DEPTH} levels."]
    name = node.get("name")
    if not name or not isinstance(name, str):
        errors.append("every node needs a string name.")
    elif len(name) > 200 and "{{" not in name:
        errors.append(f"name too long (>200): {name[:20]}...")
    description = node.get("description") or ""
    if isinstance(description, str) and len(description) > 2000 and "{{" not in description:
        errors.append("description too long (>2000).")
    children = node.get("children") or []
    if children and not isinstance(children, list):
        errors.append("children must be a list.")
        children = []
    if children and (node.get("role") or node.get("is_review_wi")):
        errors.append(f'a node with children cannot carry role/is_review_wi: {name}')
    if node.get("is_review_wi") and not children and not node.get("role"):
        errors.append(f"a review node needs a role: {name}")
    for field in _STRING_FIELDS:
        value = node.get(field)
        if isinstance(value, str):
            for placeholder in _PLACEHOLDER.findall(value):
                if placeholder not in declared:
                    errors.append(f"placeholder {{{{{placeholder}}}}} is not declared in params ({name}).")
    for child in children:
        errors.extend(_validate_node(child, declared, depth + 1))
    if is_root and len(_flatten(node)) > MAX_NODES:
        errors.append(f"more than {MAX_NODES} nodes.")
    return errors


def render_tree(item: Any, values: dict[str, Any]) -> Any:
    """Replace ``{{ param }}`` in string fields (single pass)."""
    def render_value(value: Any) -> Any:
        if isinstance(value, str):
            return _PLACEHOLDER.sub(
                lambda m: str(values.get(m.group(1), m.group(0))), value
            )
        return value

    if not isinstance(item, dict):
        return item
    out = dict(item)
    out["name"] = render_value(item.get("name"))
    out["description"] = render_value(item.get("description"))
    children = item.get("children") or []
    out["children"] = [render_tree(child, values) for child in children]
    return out


def resolve_params(template: dict, values: dict[str, Any] | None) -> dict[str, Any]:
    values = dict(values or {})
    declared = {p["name"]: p for p in template["params"]}
    unknown = [k for k in values if k not in declared]
    if unknown:
        raise WbsError(
            f"Error: unknown parameter(s): {', '.join(sorted(unknown))}. "
            f"Available: {', '.join(sorted(declared)) or '(none)'}."
        )
    resolved: dict[str, Any] = {}
    missing: list[str] = []
    for name, param in declared.items():
        if name in values and values[name] not in (None, ""):
            resolved[name] = values[name]
        elif param["default"] not in (None, ""):
            resolved[name] = param["default"]
        elif param["required"]:
            missing.append(name)
        else:
            resolved[name] = ""
    if missing:
        described = []
        for name in missing:
            param = declared[name]
            default = (
                f'default "{param["default"]}"' if param["default"] not in (None, "") else "required"
            )
            described.append(f"{name} ({default})")
        raise WbsError(
            f"Error: missing parameter(s): {', '.join(missing)}. Available: {', '.join(described)}."
        )
    return resolved


def template_preview(template_id: str, values: dict[str, Any] | None = None) -> dict:
    template = get_template(template_id)
    if template["errors"]:
        raise WbsError(f'Error: template "{template_id}" is invalid: {template["errors"][0]}')
    resolved = resolve_params(template, values)
    return {"id": template["id"], "tree": render_tree(template["item"], resolved)}


def instantiate(
    store: WorkItemStore,
    template_id: str,
    values: dict[str, Any] | None = None,
    parent: int | None = None,
    place: str = "end",
    anchor: int | None = None,
    project: Any = None,
    work_dir: str | None = None,
    dry_run: bool = False,
) -> dict:
    template = get_template(template_id)
    if template["errors"]:
        raise WbsError(f'Error: template "{template_id}" is invalid: {template["errors"][0]}')
    resolved = resolve_params(template, values)
    tree = render_tree(template["item"], resolved)
    return store.create_tree(
        [tree],
        parent=parent,
        place=place,
        anchor=anchor,
        project=project,
        work_dir=work_dir,
        dry_run=dry_run,
        author="user",
    )
