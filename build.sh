#!/usr/bin/env bash
# Build the Trilobite pip package: frontend first, then the Python wheel/sdist.
set -euo pipefail

# Always run from the repo root, no matter where the script is invoked from.
cd "$(dirname "$0")"

echo "==> Ensuring the Material Symbols icon subset"
# Generated (gitignored) frontend asset: vite copies public/ into the bundle,
# so the font must be in place before `npm run build` or the UI ships without
# icons. The script is a no-op when its cached output already matches
# public/icons.json.
./frontend/scripts/fetch-material-icons.sh

echo "==> Building frontend"
(
  cd frontend
  # `npm ci` requires package-lock.json and gives a clean, reproducible install.
  npm ci
  npm run build
)
if [ ! -f src/trilobite/static/vendor/material-symbols/material-symbols-outlined.woff2 ]; then
  echo "error: icon font missing from the frontend build output" >&2
  exit 1
fi

echo "==> Building Python package (sdist + wheel)"
# uv build builds the sdist first, then the wheel from the sdist, so MANIFEST.in
# controls which data files (frontend assets, config_example) end up inside.
uv build

echo "==> Done. Artifacts in dist/:"
ls -1 dist/
