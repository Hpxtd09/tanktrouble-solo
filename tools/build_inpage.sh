#!/usr/bin/env bash
# Rebuild the single-file in-page bundle:
#   js/adapter.js + js/autopilot_core.js  ->  js/autopilot.js (and .min.js)
set -euo pipefail

cd "$(dirname "$0")/.."

cat js/adapter.js js/autopilot_core.js > js/autopilot.js
echo "wrote js/autopilot.js ($(wc -c < js/autopilot.js) bytes)"

if command -v npx >/dev/null 2>&1; then
  if npx --yes terser js/autopilot.js -c -m -o js/autopilot.min.js 2>/dev/null; then
    echo "wrote js/autopilot.min.js ($(wc -c < js/autopilot.min.js) bytes)"
  else
    echo "terser not available; skipped js/autopilot.min.js" >&2
  fi
else
  echo "npx not found; skipped js/autopilot.min.js" >&2
fi
