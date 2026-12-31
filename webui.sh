#!/usr/bin/env bash
# ClipForge Web — foreground launcher (shows logs in this terminal)
cd "$(dirname "$0")" || exit 1
URL="http://localhost:8765"
if curl -s -m 2 "$URL/api/health" 2>/dev/null | grep -q "clipforge"; then
  echo "✅ ClipForge Web is ALREADY running → open $URL in your browser"
  (xdg-open "$URL" >/dev/null 2>&1 &)
  exit 0
fi
exec .venv/bin/python webui.py "$@"
