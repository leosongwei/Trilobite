#!/usr/bin/env python3
"""Make sure the vendored icon font matches public/icons.json.

The Material Symbols subset (public/vendor/material-symbols/*.woff2) is a
gitignored generated artifact, so a checkout that pulled a commit adding an
icon still carries the old subset: the new `.ms-*` class then renders a .notdef
tofu box. This check runs before `npm run dev` / `npm run build`:

* icons.css codepoints must match icons.json (same check as the fetch script);
* the subset's fingerprint must match icons.json -- otherwise the fetch script
  runs to regenerate the font.
"""
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

FRONTEND = Path(__file__).resolve().parent.parent
ICONS_JSON = FRONTEND / "public" / "icons.json"
ICONS_CSS = FRONTEND / "src" / "icons.css"
VENDOR = FRONTEND / "public" / "vendor" / "material-symbols"
FONT = VENDOR / "material-symbols-outlined.woff2"
FINGERPRINT = VENDOR / "icons.fingerprint"
FETCH = FRONTEND / "scripts" / "fetch-material-icons.sh"


def fingerprint(icons: list[dict]) -> str:
    codepoints = sorted(i["codepoint"] for i in icons)
    return hashlib.sha256(",".join(codepoints).encode()).hexdigest()


def main() -> int:
    icons = json.loads(ICONS_JSON.read_text())

    expected = {".ms-" + i["class"]: i["codepoint"] for i in icons}
    css = ICONS_CSS.read_text()
    actual = {
        ".ms-" + k: v
        for k, v in re.findall(
            r'\.ms-([\w-]+)::before\s*\{\s*content:\s*"\\([0-9a-fA-F]+)";', css
        )
    }
    if actual != expected:
        print("error: icons.css out of sync with public/icons.json:", file=sys.stderr)
        for key in sorted(set(actual) | set(expected)):
            if actual.get(key) != expected.get(key):
                print(
                    f"  {key}: css={actual.get(key)} json={expected.get(key)}",
                    file=sys.stderr,
                )
        return 1

    want = fingerprint(icons)
    have = FINGERPRINT.read_text().strip() if FINGERPRINT.is_file() else ""
    if FONT.is_file() and have == want:
        return 0

    print("==> icon font is missing or stale; regenerating the subset")
    proc = subprocess.run(["bash", str(FETCH)], cwd=FRONTEND)
    if proc.returncode != 0:
        print(
            "error: could not regenerate the icon font; run"
            " frontend/scripts/fetch-material-icons.sh manually",
            file=sys.stderr,
        )
        return 1
    if FINGERPRINT.read_text().strip() != want:
        print("error: regenerated icon font is still out of sync", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
