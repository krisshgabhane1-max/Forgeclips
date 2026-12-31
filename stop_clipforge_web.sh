#!/usr/bin/env bash
# Safely stop ClipForge Web using its PID file (never kills unrelated shells)
cd "$(dirname "$0")" || exit 1
STOPPED=0
if [ -f webui.pid ]; then
  PID=$(cat webui.pid 2>/dev/null)
  if [ -n "$PID" ] && [ -r "/proc/$PID/cmdline" ] && tr '\0' ' ' < "/proc/$PID/cmdline" | grep -q "webui\.py"; then
    kill "$PID" 2>/dev/null && STOPPED=1
  fi
  rm -f webui.pid
fi
if [ "$STOPPED" = "1" ]; then
  echo "🛑 ClipForge Web stopped."
else
  echo "ClipForge Web is not running (no matching webui.pid process)."
fi
