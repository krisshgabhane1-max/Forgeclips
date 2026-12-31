#!/usr/bin/env bash
# ClipForge — double-clickable launcher (interactive mode)
cd "$(dirname "$0")"
exec .venv/bin/python clipforge.py "$@"
