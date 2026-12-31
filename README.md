# 🎬 ClipForge 2 — Free AI Clip Maker (with AI brain)

Paste a YouTube link → choose how many clips → choose the mood
(funny / aggressive / sad / exciting / auto) → pick the clips you like →
get Instagram-style 9:16 clips with word-highlighted captions.

**No watermark. No cost. Works on this PC (4-core, no GPU needed).**

## Quick start — Web app (recommended, full browser interface)

1. Double-click **ClipForge Web** on your Desktop, **or** run:
   ```bash
   cd clipforge
   ./start_clipforge_web.sh
   ```
2. It starts the local engine and opens **http://localhost:8765** in your browser.

> ⚠️ **Do NOT double-click `index.html` directly.** Opening it as a `file://` page
> has no engine attached, so AI settings, loading %, and timers cannot work.
> Always use `http://localhost:8765` (the address bar must start with `http://localhost`).

To stop the background web engine: `./stop_clipforge_web.sh` (or close via terminal `./webui.sh` if run in foreground).

### What you get in the browser
- Paste YouTube link → how many clips → mood → speed/quality.
- **Live progress %, progress bar, ticking work timer (`mm:ss`), and ETA (`~Xm Ys left`)**
  during download, AI-ear scan, and cutting, plus a live activity log.
- **Moment picker**: AI finds a pool of moments, pre-selects your requested number,
  and shows clickable cards (click to add/remove). The work timer pauses while you choose.
- **Live clip previews** (`<video>` player with seeking), **Download MP4**, **Copy caption**,
  hashtags, and the `POSTING.md` guide.
- **⚙️ AI settings modal**: shows your currently saved key (masked), lets you leave the
  key box blank to keep it, tests the connection live with a spinner + seconds counter,
  saves the working model name, and shows the **exact API error** if a key fails
  (previous settings stay untouched). "Save without testing" and "Turn AI off" also available.
- Optional **browser cookies** selector for age-restricted / bot-checked videos.

## Quick start — Terminal menu
```bash
cd clipforge
./run.sh
```
Menu flow:
```
1) 🎯 Make clips from a YouTube link
2) ⚙️  AI settings (Gemini / OpenRouter / Grok / NVIDIA — free)
3) 🚪 Exit
```
In "Make clips" it asks: **link → how many clips → mood → speed/quality**,
shows the best moments it found (with transcript previews), you type which
ones to make (e.g. `1,3` or Enter = all), and it cuts them.

## Turn on the AI brain (optional but recommended)
Menu **2 → pick provider → paste free key**. The AI reads the whole
transcript and picks genuinely good moments with titles, captions and
hashtags — far fewer bad cuts than the built-in engine.

| Provider | Free key from | Notes |
|---|---|---|
| **Google Gemini** ✅ easiest | aistudio.google.com/apikey | free tier, auto-picks newest Flash model |
| **OpenRouter** | openrouter.ai/keys | auto-picks a free model (Gemma/DeepSeek/Qwen) |
| **Grok / xAI** | console.x.ai | free credits |
| **NVIDIA NIM** | build.nvidia.com | free 1000 credits |

Without a key it still works 100% with the built-in engine
(Whisper + audio-energy + keyword scoring).

## Output
- `clips/clip_01.mp4 …` — 1080×1920 Instagram/Shorts clips, captions burned in
- `clips/POSTING.md` — titles, captions, hashtags per clip (AI-written if AI is on)
- `clips/clips.json` — machine-readable results

## Speed on this PC
- First run on a video: ~1–3 min of processing per 10 min of video (Whisper CPU scan)
- Re-runs on the same video: **~5 seconds** (AI scan is cached)
- `cache/` stores past scans — deleting it is safe

## CLI mode (power users)
```bash
.venv/bin/python clipforge.py "https://youtube.com/watch?v=XXXX" \
    --mood funny --count 3 --model tiny --list-only
```
| Flag | Meaning |
|---|---|
| `--mood auto/funny/aggressive/sad/exciting` | which emotion to hunt |
| `--count N` | how many clips |
| `--model tiny/base/small` | faster / balanced / best captions |
| `--horizontal` | 16:9 instead of 9:16 |
| `--list-only` | just show best moments |
| `--no-ai` | skip the AI brain even if a key is set |
| `--cookies-from-browser chrome` | for age-restricted / bot-checked videos |

## Notes
- The downloaded source video is auto-deleted after clipping (saves disk).
- Only clip videos you have rights to use.
