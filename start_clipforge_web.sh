#!/usr/bin/env bash
# One-click launcher for ClipForge Web (starts engine in background + opens browser)
cd "$(dirname "$0")" || exit 1
URL="http://localhost:8765"

if curl -s -m 2 "$URL/api/health" 2>/dev/null | grep -q "clipforge"; then
  echo "✅ ClipForge Web is already running at $URL"
  (xdg-open "$URL" >/dev/null 2>&1 &)
  exit 0
fi

nohup .venv/bin/python webui.py --no-browser > webui.log 2>&1 &
PID=$!

for i in $(seq 1 60); do
  sleep 0.25
  if curl -s -m 1 "$URL/api/health" 2>/dev/null | grep -q "clipforge"; then
    echo "✅ ClipForge Web started (pid $PID) → $URL"
    (xdg-open "$URL" >/dev/null 2>&1 &)
    exit 0
  fi
done

# Fallback port chosen by webui.py (8766+)? Check log
ALT=$(grep -o "http://localhost:[0-9]*" webui.log | head -1)
if [ -n "$ALT" ]; then
  echo "✅ ClipForge Web started → $ALT"
  (xdg-open "$ALT" >/dev/null 2>&1 &)
  exit 0
fi

echo "❌ Could not start ClipForge Web. Last log lines:"
tail -20 webui.log
exit 1
