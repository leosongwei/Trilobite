#!/usr/bin/env bash
# Ensure the Material Symbols Outlined icon subset exists and matches
# frontend/public/icons.json.
#
# Why subset: the full variable font is ~4 MB; the app uses a handful of
# icons, so the subset is a few KB.
#
# The icon list lives in ONE place: frontend/public/icons.json (single source
# of truth). This script reads it to build the subset and verifies that the
# codepoints in frontend/src/icons.css match it; the debug page
# (frontend/public/debug-icons.html) reads the same file at runtime.
#
# Run by build.sh before the frontend build: vite copies public/ into the
# bundle, so the font has to exist by then or the shipped UI has no icons.
# Re-run it by hand whenever you add an icon to public/icons.json.
#
# Output (gitignored, generated artifacts):
#   frontend/public/vendor/material-symbols/material-symbols-outlined.woff2
#   frontend/public/vendor/material-symbols/LICENSE  (Apache-2.0, required
#       alongside the redistributed font)
#   frontend/public/vendor/material-symbols/icons.fingerprint  (sha256 of the
#       icons.json the subset was built from)
#
# Caching: when the fingerprint matches the current icons.json the subset is
# already up to date and nothing is fetched at all. The full variable font is
# cached in ${XDG_CACHE_HOME:-~/.cache}/trilobite/material-symbols/full.woff2,
# so re-subsetting after an icon change needs no second download. `--force`
# ignores both caches and rebuilds from scratch.
#
# Requirements: curl, uv (for a throwaway fonttools environment), python3.

set -euo pipefail
cd "$(dirname "$0")/.."

FAMILY="Material+Symbols+Outlined:opsz,wght,FILL,GRAD@20..48,100..700,0..1,-50..200"
# A modern UA makes Google Fonts return the full font as a single file
# instead of unicode-range slices.
UA="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
OUT="public/vendor/material-symbols"
FONT="$OUT/material-symbols-outlined.woff2"
FINGERPRINT="$OUT/icons.fingerprint"
CACHE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/trilobite/material-symbols"
CACHE_FONT="$CACHE_DIR/full.woff2"
ICONS_JSON="public/icons.json"
ICONS_CSS="src/icons.css"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

FORCE=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    *) echo "error: unknown argument: $arg" >&2; exit 2 ;;
  esac
done

# The codepoints in icons.css must stay in sync with icons.json; otherwise the
# .ms-* classes would render the wrong (or no) glyph.
echo "==> Verifying $ICONS_CSS matches $ICONS_JSON"
UNICODES="$(python3 - "$ICONS_JSON" "$ICONS_CSS" <<'EOF'
import hashlib, json, re, sys

icons_path, css_path = sys.argv[1], sys.argv[2]
raw = open(icons_path, "rb").read()
icons = json.loads(raw)
expected = {".ms-" + i["class"]: i["codepoint"] for i in icons}
css = open(css_path).read()
actual = dict(re.findall(r'\.ms-([\w-]+)::before\s*\{\s*content:\s*"\\([0-9a-fA-F]+)";', css))
actual = {".ms-" + k: v for k, v in actual.items()}
if actual != expected:
    print("error: icons.css out of sync with icons.json (re-run after editing either):", file=sys.stderr)
    for k in sorted(set(actual) | set(expected)):
        if actual.get(k) != expected.get(k):
            print(f"  {k}: css={actual.get(k)} json={expected.get(k)}", file=sys.stderr)
    sys.exit(1)
print(f"    {len(expected)} icons, codepoints in sync", file=sys.stderr)
# stdout: the font subset unicodes, then the icons.json fingerprint.
print(",".join("U+" + i["codepoint"] for i in icons))
print(hashlib.sha256(raw).hexdigest())
EOF
)"
WANT_FP="$(printf '%s\n' "$UNICODES" | tail -1)"
UNICODES="$(printf '%s\n' "$UNICODES" | head -1)"

if [ "$FORCE" -eq 0 ] && [ -f "$FONT" ] && [ -f "$OUT/LICENSE" ] \
   && [ -f "$FINGERPRINT" ] && [ "$(cat "$FINGERPRINT")" = "$WANT_FP" ]; then
  echo "==> Icon subset up to date (icons.json ${WANT_FP:0:12}), skipping"
  exit 0
fi

if [ "$FORCE" -eq 1 ] || [ ! -f "$CACHE_FONT" ]; then
  echo "==> Resolving font URL from Google Fonts CSS"
  CSS="$(curl -fsSL -A "$UA" "https://fonts.googleapis.com/css2?family=$FAMILY")"
  URL="$(printf '%s' "$CSS" | grep -oP 'url\(\K[^)]+' | head -1)"
  [ -n "$URL" ] || { echo "error: could not extract font URL"; exit 1; }
  echo "    $URL"
  echo "==> Downloading full variable font into $CACHE_FONT"
  mkdir -p "$CACHE_DIR"
  curl -fsSL "$URL" -o "$CACHE_FONT.part"
  mv "$CACHE_FONT.part" "$CACHE_FONT"
else
  echo "==> Using cached full font $CACHE_FONT"
fi

echo "==> Subsetting to $(printf '%s' "$UNICODES" | tr ',' '\n' | grep -c .) icons"
uv run --with fonttools --with brotli pyftsubset \
  "$CACHE_FONT" \
  --unicodes="$UNICODES" \
  --layout-features='' \
  --flavor=woff2 \
  --output-file="$TMP/subset.woff2"

mkdir -p "$OUT"
mv "$TMP/subset.woff2" "$FONT"

if [ ! -f "$OUT/LICENSE" ]; then
  echo "==> Fetching Apache-2.0 license text"
  curl -fsSL "https://www.apache.org/licenses/LICENSE-2.0.txt" -o "$OUT/LICENSE"
fi

printf '%s' "$WANT_FP" > "$FINGERPRINT"

echo "==> Done:"
ls -l "$OUT"
