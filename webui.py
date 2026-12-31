#!/usr/bin/env python3
"""
ClipForge Web — local web interface for ClipForge.
Run:  ./webui.sh    (or .venv/bin/python webui.py)
Then open  http://localhost:8765  in your browser.
"""

import html
import json
import os
import re
import shutil
import subprocess
import threading
import time
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote

import clipforge as cf

# HTML escape helper (used by history/summary rendering)
esc = html.escape

HERE = Path(__file__).resolve().parent
SOURCES = HERE / "sources"
HISTORY = HERE / "history"
TMP_JOBS = HERE / "tmp_jobs"

# ------------------------------------------------------------------ state
LOCK = threading.RLock()
TLS = threading.local()          # per-thread job_id so old runs never log into new runs
ACTIVE = {"cancel": None, "sel": None}
T_START = [time.monotonic()]
QUOTA_CACHE = {"t": 0.0, "data": None, "key": ""}


def get_quota(key, force=False):
    if not key:
        return None
    now = time.time()
    if force or QUOTA_CACHE["key"] != key or now - QUOTA_CACHE["t"] > 300:
        q = cf.openrouter_quota(key)
        QUOTA_CACHE.update(t=now, data=q, key=key)
    return QUOTA_CACHE["data"]


class JobCancelled(Exception):
    """Raised internally when a run is cancelled or superseded."""


def is_stale(job_id, cancel_event=None):
    if cancel_event is not None and cancel_event.is_set():
        return True
    with LOCK:
        return STATE["job_id"] != job_id


def ensure_alive(job_id, cancel_event):
    if is_stale(job_id, cancel_event):
        raise JobCancelled()

STATE = {
    "job_id": 0,
    "state": "idle",        # idle|working|select|cutting|done|error
    "log": [],
    "candidates": [],
    "clips": [],
    "error": None,
    "title": "",
    "mood": "auto",
    "count": 5,
    "cut_done": 0,
    "cut_total": 0,
    "cancel": False,
    "picked_ids": [],
    # progress & timing
    "stage": 0,             # 0 download, 1 AI scan, 2 find moments, 3 your pick, 4 cut
    "pct": 0.0,
    "detail": "",
    "eta": None,            # estimated seconds remaining (or None)
    "work_time": 0.0,       # accumulated active work seconds
    "clock_running": False,
    "finished_in": None,
    "url": "",
    "video_id": "",
    "duration": 0,
    "quality": "original",
    "archive_id": "",
    "source_file": "",
    "trims": {},
    # Cloudflare Tunnel
    "tunnel_url": "",
    "tunnel_proc": None,
}



def yt_video_id(url):
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([\w-]{11})", url or "")
    if m:
        return m.group(1)
    return ""


def source_path_for(url, quality="original"):
    """Return local cached/downloaded source file for this URL or video ID."""
    with LOCK:
        sf = STATE.get("source_file")
        if sf and Path(sf).exists() and (not url or STATE.get("url") == url):
            return Path(sf)
    vid = cf.normalize_video_id(url or "")
    cdir = SOURCES / vid
    if cdir.is_dir():
        qtry = str(quality or "original").lower()
        names = [f"{qtry}.mp4"] + (["original.mp4"] if qtry != "original" else ["1080.mp4", "720.mp4", "source.mp4"])
        names += ["1080.mp4", "720.mp4", "source.mp4"]
        seen = set()
        for nm in names:
            if nm in seen: continue
            seen.add(nm)
            f = cdir / nm
            if f.is_file() and f.stat().st_size > 10000:
                return f
        # any video file in cache dir
        for f in sorted(cdir.glob("*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True):
            if not f.name.startswith("preview") and f.stat().st_size > 10000:
                return f
    if not url:
        return None
    ufile = cf.DOWNLOADS / "source_url.txt"
    try:
        if ufile.exists() and ufile.read_text().strip() == url:
            for ext in (".mp4", ".mkv", ".webm", ".mov"):
                f = cf.DOWNLOADS / ("source" + ext)
                if f.exists() and f.stat().st_size > 10000:
                    return f
    except Exception:
        pass
    return None


def display_score(p, idx):
    if p.get("ai_score"):
        return int(p["ai_score"])
    sc = p["cand"].get("score", 0)
    return int(max(58, min(95, round(74 + sc * 3.0 - idx * 1.5))))


def pack_for_web(p, words, info, mood_key):
    if not p.get("ig_caption") or not p.get("yt_desc"):
        merged = dict(cf.normalize_pick_fields(
            p, words, p["cand"], info, mood_key))
        merged.update({k: v for k, v in p.items() if v not in (None, "", [])})
        p = merged
    return p


def mask_key(k):
    return cf.mask_key(k or "")


def add_log(msg):
    jid = getattr(TLS, "job_id", None)
    with LOCK:
        if jid is not None and STATE["job_id"] != jid:
            return
        STATE["log"].append(str(msg))
        del STATE["log"][:-200]


# capture library logs into the web console
cf.log = add_log


def cur_work_time():
    t = STATE["work_time"]
    if STATE["clock_running"]:
        t += time.monotonic() - T_START[0]
    return t


def set_progress(pct, stage=None, detail=None, eta="keep", job_id=None):
    with LOCK:
        if job_id is not None and STATE["job_id"] != job_id:
            return
        if pct is not None:
            STATE["pct"] = max(STATE["pct"], min(100.0, float(pct))) \
                if pct >= 0 else STATE["pct"]
        if stage is not None:
            STATE["stage"] = stage
        if detail is not None:
            STATE["detail"] = detail
        if eta != "keep":
            STATE["eta"] = eta


def clock_pause(job_id=None):
    with LOCK:
        if job_id is not None and STATE["job_id"] != job_id:
            return
        if STATE["clock_running"]:
            STATE["work_time"] += time.monotonic() - T_START[0]
            STATE["clock_running"] = False


def clock_resume(job_id=None):
    with LOCK:
        if job_id is not None and STATE["job_id"] != job_id:
            return
        T_START[0] = time.monotonic()
        STATE["clock_running"] = True


def snapshot():
    cfg = cf.load_cfg()
    quota = QUOTA_CACHE.get("data") if QUOTA_CACHE.get("key") == cfg.get("api_key") else None
    ai_on = cf.ai_enabled(cfg)
    with LOCK:
        q = STATE.get("quality", "original")
        arc = STATE.get("archive_id", "")
        sf = STATE.get("source_file", "")
        return {
            "job_id": STATE["job_id"],
            "state": STATE["state"],
            "log": STATE["log"][-200:],
            "candidates": STATE["candidates"],
            "clips": STATE["clips"],
            "error": STATE["error"],
            "title": STATE["title"],
            "mood": STATE["mood"],
            "count": STATE["count"],
            "cut_done": STATE["cut_done"],
            "cut_total": STATE["cut_total"],
            "stage": STATE["stage"],
            "pct": round(STATE["pct"], 1),
            "detail": STATE["detail"],
            "eta": round(STATE["eta"]) if STATE["eta"] is not None else None,
            "work_time": round(cur_work_time(), 1),
            "clock_running": STATE["clock_running"],
            "finished_in": STATE["finished_in"],
            "url": STATE["url"],
            "video_id": STATE["video_id"],
            "duration": STATE["duration"],
            "quality": q,
            "caption_style": STATE.get("caption_style", "yellow-pop"),
            "archive_id": arc,
            "trims": STATE.get("trims", {}),
            "source_ready": (bool(sf) and Path(sf).exists()) or (source_path_for(STATE["url"], q) is not None),
            "source_url": f"/source?job={STATE['job_id']}" + (f"&archive={arc}" if arc else ""),
            "source_download_url": f"/source?download=1&job={STATE['job_id']}" + (f"&archive={arc}" if arc else ""),
            "preview_url": f"/source?preview=1&job={STATE['job_id']}" + (f"&archive={arc}" if arc else ""),
            "posting_url": f"/api/posting" + (f"?archive={arc}" if arc else ""),
            "zip_url": f"/api/download_all" + (f"?archive={arc}" if arc else ""),
            "has_posting": bool(STATE["clips"]),
            "ai": {
                "on": ai_on,
                "provider": cfg.get("provider") if ai_on else None,
                "model": cfg.get("model", "auto"),
                "key_id": cfg.get("active_key_id", "auto"),
                "parallel": bool(cfg.get("multi_key_parallel", True)),
                "num_keys": sum(1 for k in cfg.get("keys", []) if k.get("key")),
                "quota": quota,
            },
        }



# ---------------------------------------------------------------- history helpers
HIST_LOCK = threading.RLock()
PREVIEW_LOCKS = {}
PREVIEW_GUARD = threading.Lock()


def _atomic_write_json(path, obj):
    path = Path(path)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{int(time.time()*1000)}.tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(str(tmp), str(path))


def _link_into(dirpath, src, name):
    dirpath = Path(dirpath)
    dirpath.mkdir(parents=True, exist_ok=True)
    dst = dirpath / name
    try:
        if dst.exists():
            return dst
        os.link(str(src), str(dst))
    except Exception:
        try:
            shutil.copy2(str(src), str(dst))
        except Exception:
            return None
    return dst


def archive_dir_for(archive_id):
    if not archive_id or not re.match(r"^[A-Za-z0-9_-]+$", str(archive_id)):
        return None
    d = HISTORY / str(archive_id)
    return d if d.is_dir() else None


def _archive_summary(arc_dir, meta=None):
    arc_dir = Path(arc_dir)
    if meta is None:
        mf = arc_dir / "meta.json"
        meta = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {}
    clips = []
    cj = arc_dir / "clips.json"
    if cj.exists():
        try:
            data = json.loads(cj.read_text(encoding="utf-8"))
            raw_clips = data.get("clips", []) if isinstance(data, dict) else data
            for i, c in enumerate(raw_clips or [], 1):
                if not isinstance(c, dict):
                    continue
                fname = Path(str(c.get("file") or f"clip_{i:02d}.mp4")).name
                row = dict(c)
                row["file"] = fname
                row["url"] = f"/history/{arc_dir.name}/{fname}"
                row["download_url"] = f"/history/{arc_dir.name}/{fname}?download=1"
                row["title"] = row.get("title") or f"Clip {i:02d}"
                if row.get("start") is not None and row.get("end") is not None:
                    row["time"] = f"{cf.hms(row['start'])} → {cf.hms(row['end'])}"
                clips.append(row)
        except Exception:
            pass
    out = dict(meta or {})
    out["id"] = arc_dir.name
    out["clips"] = clips
    out["count"] = len(clips) or int(meta.get("count") or 0)
    sname = meta.get("source_name") or "source.mp4"
    if not (arc_dir / sname).exists() and (arc_dir / "source.mp4").exists():
        sname = "source.mp4"
    has_src = (arc_dir / sname).exists()
    out["has_source"] = has_src
    if has_src:
        out["source_url"] = f"/history/{arc_dir.name}/{sname}"
        out["source_download_url"] = f"/history/{arc_dir.name}/{sname}?download=1"
        out["source_preview_url"] = f"/history/{arc_dir.name}/{sname}?preview=1"
    out["posting_url"] = f"/api/posting?archive={arc_dir.name}"
    out["zip_url"] = f"/api/download_all?archive={arc_dir.name}"
    return out


def load_history_index():
    with HIST_LOCK:
        items = []
        f = HISTORY / "index.json"
        if f.exists():
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                items = data if isinstance(data, list) else data.get("runs", [])
            except Exception:
                items = []
        known = {x.get("id") for x in items if isinstance(x, dict)}
        valid = [x for x in items if isinstance(x, dict) and archive_dir_for(x.get("id"))]
        if HISTORY.is_dir():
            for d in HISTORY.iterdir():
                if not d.is_dir() or d.name in known:
                    continue
                if not re.match(r"^[A-Za-z0-9_-]+$", d.name):
                    continue
                if (d / "meta.json").exists():
                    try:
                        valid.append(_archive_summary(d))
                    except Exception:
                        pass
        # refresh clip counts/summaries cheaply from clips.json when present
        refreshed = []
        for it in valid:
            d = archive_dir_for(it.get("id"))
            if d:
                mf = d / "meta.json"
                meta = it
                if mf.exists():
                    try:
                        meta = json.loads(mf.read_text(encoding="utf-8"))
                    except Exception:
                        pass
                refreshed.append(_archive_summary(d, meta))
        refreshed.sort(key=lambda x: x.get("created_at", 0), reverse=True)
        return refreshed


def save_history_index(items):
    with HIST_LOCK:
        _atomic_write_json(HISTORY / "index.json", items[:200])


def source_is_h264(path):
    try:
        import av
        with av.open(str(path)) as c:
            if not c.streams.video:
                return False
            return c.streams.video[0].codec_context.codec.name == "h264"
    except Exception:
        return False


def preview_proxy_path(vid):
    return SOURCES / str(vid) / "preview.mp4"


def ensure_preview_async(video_path, vid, arc_dir=None):
    if not video_path or not Path(video_path).exists() or not vid:
        return
    ppath = preview_proxy_path(vid)
    if ppath.exists() and ppath.stat().st_size > 10000:
        if arc_dir:
            _link_into(arc_dir, ppath, "preview.mp4")
        return
    import fcntl
    lock_path = Path(str(ppath) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lfd = open(lock_path, "w")
    try:
        fcntl.flock(lfd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        lfd.close()
        return

    def work():
        tmp_out = ppath.with_name(f"preview_building_{os.getpid()}_{id(lfd)%100000}.mp4")
        try:
            if ppath.exists() and ppath.stat().st_size > 10000:
                if arc_dir:
                    _link_into(arc_dir, ppath, "preview.mp4")
                return
            ppath.parent.mkdir(parents=True, exist_ok=True)
            tw = 854
            try:
                import av
                with av.open(str(video_path)) as c:
                    w = int(c.streams.video[0].codec_context.width or 854)
                    tw = max(2, min(854, w) // 2 * 2)
            except Exception:
                pass
            # Lightweight preview proxy (speed over bitrate) so it builds in seconds
            cmd = ["nice", "-n", "10", "ffmpeg", "-y", "-i", str(video_path),
                   "-vf", f"scale={tw}:-2,fps=24", "-c:v", "libx264", "-preset", "ultrafast",
                   "-crf", "26", "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
                   "-movflags", "+faststart", str(tmp_out)]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=1800, check=True)
            os.replace(str(tmp_out), str(ppath))
            if arc_dir:
                _link_into(arc_dir, ppath, "preview.mp4")
        except Exception:
            try:
                tmp_out.unlink()
            except Exception:
                pass
        finally:
            try:
                fcntl.flock(lfd.fileno(), fcntl.LOCK_UN)
                lfd.close()
            except Exception:
                pass

    threading.Thread(target=work, daemon=True).start()


def _migrate_verify_one(args):
    f, exp_dur = args
    try:
        p = subprocess.run(["ffmpeg", "-v", "error", "-sseof", "-2", "-i", str(f),
                            "-f", "null", "-"], capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            return False
        import av
        with av.open(str(f)) as c:
            dur = float(c.duration or 0) / 1e6
        if exp_dur and abs(dur - exp_dur) > 6.0:
            return False
        return dur > 1.0
    except Exception:
        return False


def migrate_legacy_clips():
    marker = HISTORY / ".legacy_job7_migrated"
    if marker.exists():
        return
    try:
        HISTORY.mkdir(exist_ok=True)
        sources = sorted(cf.CLIPS.glob("clip_*.mp4")) if cf.CLIPS.is_dir() else []
        if not sources:
            marker.touch()
            return
        snap = {}
        sf = HERE / "backup_pre_keys" / "job7_status_snapshot.json"
        if sf.exists():
            try:
                snap = json.loads(sf.read_text(encoding="utf-8"))
            except Exception:
                snap = {}
        cands = snap.get("candidates") or []
        aid = "legacy_" + time.strftime("%Y%m%d_%H%M%S")
        arc_dir = HISTORY / aid
        arc_dir.mkdir(parents=True, exist_ok=True)

        jobs = []
        for i in range(1, 13):
            f = cf.CLIPS / f"clip_{i:02d}.mp4"
            if not f.is_file() or f.stat().st_size < 100000:
                continue
            exp_dur = None
            if i - 1 < len(cands):
                exp_dur = float(cands[i - 1].get("end", 0)) - float(cands[i - 1].get("start", 0))
            jobs.append((f, exp_dur))

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as ex:
            flags = list(ex.map(_migrate_verify_one, jobs))

        mood = snap.get("mood") or "funny"
        results = []
        for (f, exp_dur), ok in zip(jobs, flags):
            if not ok:
                continue
            i = int(f.stem.split("_")[1])
            c = cands[i - 1] if i - 1 < len(cands) else {}
            _link_into(arc_dir, f, f.name)
            ig_tags = c.get("ig_tags") or c.get("hashtags") or []
            ig_cap = c.get("ig_caption") or c.get("caption") or ""
            st, en = c.get("start", 0), c.get("end", 0)
            results.append({
                "file": f.name, "start": st, "end": en,
                "duration": round(en - st, 1) if en and st else round(exp_dur or 0, 1),
                "size_mb": round(f.stat().st_size / 1048576, 1),
                "width": 1080, "height": 1920,
                "score": c.get("score") or 80,
                "title": c.get("title") or f"Clip {i:02d}",
                "hook": c.get("hook", ""),
                "caption": ig_cap, "hashtags": ig_tags,
                "ig_caption": ig_cap, "ig_tags": ig_tags,
                "yt_title": c.get("yt_title") or c.get("title") or "",
                "yt_desc": c.get("yt_desc", ""),
                "reason": c.get("reason", ""),
            })
        if results:
            info = {"title": snap.get("title") or "Migrated ClipForge clips", "uploader": "YouTube"}
            url = snap.get("url") or "https://youtu.be/ctIxFOiY1TA"
            vid = cf.normalize_video_id(url)
            cf.write_posting(results, [], info, mood, True, out_dir=arc_dir,
                             link_prefix=f"/history/{aid}")
            _atomic_write_json(arc_dir / "clips.json",
                               {"source": info["title"], "mood": mood, "clips": results})
            src_file = source_path_for(url, "720") or (HERE / "downloads" / "source.mp4")
            if src_file and Path(src_file).exists():
                _link_into(arc_dir, Path(src_file), "source.mp4")
                if not source_is_h264(src_file):
                    ensure_preview_async(Path(src_file), vid, arc_dir)
            created = min((f.stat().st_mtime for f, _ in jobs if (arc_dir / f.name).exists()), default=time.time())
            meta = {"id": aid, "title": info["title"], "url": url, "video_id": vid,
                    "mood": mood, "quality": "720", "caption_style": "yellow-pop",
                    "created_at": created, "finished_in": snap.get("finished_in"),
                    "ai": True, "migrated": True, "source_name": "source.mp4",
                    "note": f"Recovered {len(results)} verified complete clips from clips/ (originals kept)."}
            _atomic_write_json(arc_dir / "meta.json", meta)
            items = load_history_index()
            items = [x for x in items if x.get("id") != aid]
            items.insert(0, _archive_summary(arc_dir, meta))
            save_history_index(items)
        marker.touch()
        add_log(f"🕘 History ready — migrated legacy clips into History.")
    except Exception as e:
        try:
            print("legacy migration warning:", e, flush=True)
        except Exception:
            pass


def keys_payload():
    cfg = cf.load_cfg()
    now = time.time()
    out = []
    for k in cfg.get("keys", []):
        kid = k["id"]
        prov = k["provider"]
        raw_key = k["key"]
        cd_rem = 0
        for (ck, cm), until in list(cf._KEY_COOLDOWN.items()):
            if ck == kid and until > now:
                cd_rem = max(cd_rem, int(until - now))
        st = dict(cf._KEY_STATUS.get(kid) or {})
        if st.get("last_err"):
            st["last_err"] = str(st["last_err"]).replace(raw_key, "***")[:160]
        out.append({
            "id": kid, "label": k.get("label") or prov, "provider": prov,
            "masked": mask_key(raw_key), "tail": raw_key[-4:] if raw_key else "",
            "model": k.get("model") or "auto",
            "models": cf.free_models_for(prov, raw_key, live=False),
            "status": st, "cooldown_sec": cd_rem, "on_cooldown": cd_rem > 0,
        })
    return {
        "ok": True, "keys": out,
        "active_key_id": cfg.get("active_key_id", "auto"),
        "ai_enabled": cfg.get("ai_enabled", True),
        "multi_key_parallel": bool(cfg.get("multi_key_parallel", True)),
        "transcribe_engine": cfg.get("transcribe_engine", "auto"),
        "quality": cfg.get("quality", "original"),
        "caption_style": cfg.get("caption_style", "yellow-pop"),
        "free_only": True,
    }


def _rebuild_archive_posting(arc_dir):
    cj = arc_dir / "clips.json"
    mf = arc_dir / "meta.json"
    data = json.loads(cj.read_text(encoding="utf-8")) if cj.exists() else {"clips": []}
    meta = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {}
    clips = data.get("clips", []) if isinstance(data, dict) else data
    info = {"title": meta.get("title") or data.get("source", ""), "uploader": ""}
    mood = meta.get("mood") or data.get("mood") or "auto"
    cf.write_posting(clips, [], info, mood, True, out_dir=arc_dir,
                     link_prefix=f"/history/{arc_dir.name}")
    items = load_history_index()
    new_items = [_archive_summary(arc_dir, meta) if x.get("id") == arc_dir.name else x for x in items]
    if not any(x.get("id") == arc_dir.name for x in new_items):
        new_items.insert(0, _archive_summary(arc_dir, meta))
    save_history_index(new_items)


# ------------------------------------------------------------------ helpers
def make_analysis_progress(count, job_id, cancel_event):
    scan_t0 = [None]

    def sp(pct, st, d, eta="keep"):
        set_progress(pct, st, d, eta, job_id=job_id)

    def cb(*args, **kw):
        ensure_alive(job_id, cancel_event)  # raises JobCancelled -> stops child procs
        if not args:
            return
        if len(args) >= 2 and isinstance(args[0], (int, float)) and isinstance(args[1], (int, float)) and not isinstance(args[1], bool):
            done_s, total_s = float(args[0]), max(1.0, float(args[1]))
            frac = min(1.0, done_s / total_s)
            eta = None
            if scan_t0[0] and done_s > 3:
                el = time.monotonic() - scan_t0[0]
                eta = el * (1 - frac) / frac + 30 + 8 * count
            sp(28 + 57 * frac, 1, f"🎧 AI ear listening: {cf.hms(done_s)} / {cf.hms(total_s)} ({frac*100:.0f}%)", eta=eta)
            return
        if len(args) >= 2 and isinstance(args[0], (int, float)) and isinstance(args[1], str):
            # download_video rich fallback style
            pct, line = float(args[0]), args[1]
            m = re.search(r'at\s+(\S+)', line or '')
            spd = f" at {m.group(1)}" if m else ""
            sp(4 + 21 * pct / 100.0, 0, f"⬇️ Downloading source video: {pct:.0f}%{spd}", eta=None)
            return
        if isinstance(args[0], dict):
            kw0 = args[0]
            pct = float(kw0.get("pct") or 0.0)
            line = kw0.get("line") or ""
            sp(4 + 21 * pct / 100.0, 0, f"⬇️ {line}", eta=kw0.get("eta") if kw0.get("eta") is not None else "keep")
            return
        stage = args[0]
        if isinstance(stage, str) and stage.startswith("downloading"):
            return
        if stage == "meta":
            sp(1, 0, "⬇️ Reading video info from YouTube…", eta=None)
        elif stage == "meta_done":
            dur = kw.get("duration") or 0
            info = kw.get("info") or {}
            with LOCK:
                if STATE["job_id"] == job_id:
                    STATE["title"] = info.get("title", "")
            sp(3, 0, f"✅ Found: {info.get('title', '?')} ({cf.hms(dur)})", eta=None)
        elif stage == "cached":
            sp(85, 1, "⚡ Cached AI scan found — skipped downloading "
                      "and transcribing!", eta=30)
            add_log("⚡ Cache hit — jumping straight to picking moments!")
        elif stage == "download":
            sp(4, 0, "⬇️ Downloading video for AI scan…", eta=None)
        elif stage == "download_pct":
            p = kw["pct"]
            m = re.search(r"at\s+(\S+)", kw.get("line", ""))
            spd = f" at {m.group(1)}" if m else ""
            sp(4 + 21 * p / 100, 0,
               f"⬇️ Downloading video: {p:.0f}%{spd}", eta=None)
        elif stage == "wav":
            sp(25.5, 1, "🔊 Extracting clear audio for AI ear…", eta=None)
        elif stage == "energy":
            sp(27, 1, "🔊 Mapping loudness & energy per second…", eta=None)
        elif stage == "whisper":
            scan_t0[0] = time.monotonic()
            note = kw.get("note")
            p = kw.get("pct")
            if note:
                sp(28 + (30 * float(p) / 100.0 if p else 0), 1, f"⚡ {note}", eta=45 if p and p < 90 else None)
            else:
                sp(28, 1, f"🧠 Loading AI ear '{kw.get('model')}'…", eta=None)
        elif stage == "whisper_pct":
            done_s, total_s = kw["done_s"], kw["total_s"]
            frac = min(1.0, done_s / max(1.0, total_s))
            eta = None
            if scan_t0[0] and done_s > 3:
                el = time.monotonic() - scan_t0[0]
                rem_scan = el * (1 - frac) / frac
                eta = rem_scan + 30 + 8 * count  # include picking + cutting buffer
            sp(28 + 57 * frac, 1,
               f"🎧 AI ear listening: {cf.hms(done_s)} / "
               f"{cf.hms(total_s)} of video ({frac * 100:.0f}%)", eta=eta)
        elif stage == "scan_done":
            sp(86, 2, "✅ Full video scanned!", eta=40)

    return cb


# ------------------------------------------------------------------ job
def _download_progress_cb(pct_lo, pct_hi, label, job_id, cancel_event, count):
    t0 = [time.monotonic()]
    last_log = [0.0]

    def cb(*args, **kw):
        ensure_alive(job_id, cancel_event)
        pct = 0.0
        line = ""
        eta = None
        spd = 0.0
        dl = 0
        tot = 0
        if args and isinstance(args[0], dict):
            d = args[0]
            pct = float(d.get("pct") or 0.0)
            line = d.get("line") or ""
            eta = d.get("eta")
            spd = float(d.get("speed") or 0)
            dl = d.get("downloaded_bytes") or 0
            tot = d.get("total_bytes") or 0
        elif len(args) >= 2:
            pct = float(args[0] or 0)
            line = str(args[1] or "")
            m = re.search(r"at\s+([\d.]+\s*[KM]B/s)", line)
            if m:
                pass
        overall = pct_lo + (pct_hi - pct_lo) * min(100.0, max(0.0, pct)) / 100.0
        if dl and tot:
            mb_txt = f"{dl/1048576:.1f}/{tot/1048576:.1f} MB"
        else:
            m = re.search(r"\(([\d.]+/[\d.]+\s*MB)\)", line)
            mb_txt = m.group(1) if m else ""
        if spd and spd > 0:
            spd_txt = f"{spd/1048576:.2f} MB/s" if spd >= 1048576 else f"{spd/1024:.0f} KB/s"
            if not eta:
                eta = (tot - dl) / spd if tot > dl else None
        else:
            spd_txt = ""
        eta_txt = ""
        if eta and pct < 99:
            eta_s = int(max(1, eta))
            eta_txt = f" · ETA {eta_s//60}m{eta_s%60:02d}s" if eta_s >= 60 else f" · ETA {eta_s}s"
        parts = [p for p in (f"{pct:.1f}%", mb_txt, spd_txt) if p]
        msg = f"⬇️ {label}: " + (" · ".join(parts) if parts else line) + eta_txt
        set_progress(overall, 0, msg, eta=(eta + 30 + 8 * count) if eta and pct < 100 else None, job_id=job_id)
        now = time.monotonic()
        if now - last_log[0] > 12 and pct < 99:
            last_log[0] = now
            if spd and 0 < spd < 350000:
                add_log(f"💡 Download speed is {spd/1024:.0f} KB/s — you can switch to 720p for a faster run anytime (auto-cancels this one cleanly).")
            else:
                add_log(f"⬇️ {label}: {pct:.1f}% {spd_txt}")

    return cb


def run_job(job_id, sel_event, cancel_event, url, count, mood, model, cookies=None,
            quality="original", caption_style="yellow-pop", local_path=None):
    TLS.job_id = job_id
    t_wall0 = time.time()
    tmp = TMP_JOBS / f"job_{job_id}"
    results = []
    archive_id = ""
    arc_dir = None

    def finish_clock_locked():
        if STATE["clock_running"]:
            STATE["work_time"] += time.monotonic() - T_START[0]
            STATE["clock_running"] = False
        STATE["finished_in"] = round(STATE["work_time"], 1)

    try:
        ensure_alive(job_id, cancel_event)
        tmp.mkdir(parents=True, exist_ok=True)
        ai_cfg = cf.load_cfg()
        ai_on = cf.ai_enabled(ai_cfg)
        q_label = {"original": "Original (best)", "1080": "1080p", "720": "720p (fast)"}.get(quality, quality)
        add_log(f"🚀 Starting on {url if not local_path else (local_path and Path(local_path).name)}")
        add_log(f"🎛️  Mood: {mood} | Clips: {count} | Quality: {q_label} | Caption style: {caption_style} | "
                f"AI brain: {'ON (multi-key free pool)' if ai_on else 'OFF (built-in engine)'}")
        set_progress(1, 0, "Starting…", eta=None, job_id=job_id)

        words, energy, info, dur = cf.analyze(
            url, cookies, model,
            progress_cb=make_analysis_progress(count, job_id, cancel_event),
            quality=quality, video_path=local_path, job_dir=tmp,
            transcribe_engine=ai_cfg.get("transcribe_engine", "auto"), cfg=ai_cfg)
        ensure_alive(job_id, cancel_event)
        if not dur:
            dur = words[-1]["e"] if words else 60
        vid = info.get("id") or cf.normalize_video_id(url)
        with LOCK:
            if STATE["job_id"] == job_id:
                STATE["title"] = info.get("title", "")
                STATE["duration"] = dur
                STATE["video_id"] = vid

        # SPEED_PATCH_V1: never block AI moment selection on full-quality video download.
        video_local = None
        if info.get("local_video") and Path(info["local_video"]).exists():
            video_local = Path(info["local_video"])
        if video_local is None and local_path and Path(local_path).exists():
            video_local = Path(local_path)
        cached_now = cf.find_cached_source(vid, quality) if (url and not str(url).startswith("local:")) else None
        prefetch = {"thread": None, "done": True, "path": cached_now,
                    "pct": 100.0 if cached_now else 0.0, "mb": 0.0, "tot_mb": 0.0,
                    "speed": 0.0, "eta": None, "err": None}
        if video_local is None and cached_now is not None:
            video_local = cached_now
        # Long videos (>10 min): skip the full-video download entirely. Each clip is cut
        # from ONLY the moment the user picked (a few MB), so no multi-GB download ever.
        use_segments = bool(url) and not str(url).startswith("local:") and not local_path \
            and dur > 600 and video_local is None
        if use_segments:
            add_log(f"🎞️  Long video ({cf.hms(dur)}) — no full download needed. I'll fetch ONLY the moments you pick (a few MB each).")
        if video_local is None and not use_segments and not local_path and url and not str(url).startswith("local:"):
            prefetch["done"] = False

            def _prefetch_run():
                TLS.job_id = job_id
                try:
                    def phook(*args, **kw):
                        if cancel_event.is_set():
                            raise JobCancelled()
                        with LOCK:
                            if STATE["job_id"] != job_id:
                                raise JobCancelled()
                        if args and isinstance(args[0], dict):
                            d = args[0]
                            prefetch["pct"] = float(d.get("pct") or prefetch["pct"])
                            if d.get("downloaded_bytes"):
                                prefetch["mb"] = round(d["downloaded_bytes"] / 1048576, 1)
                            if d.get("total_bytes"):
                                prefetch["tot_mb"] = round(d["total_bytes"] / 1048576, 1)
                            prefetch["speed"] = float(d.get("speed") or 0.0)
                            prefetch["eta"] = d.get("eta")

                    pth = cf.download_video(url, cookies, progress_cb=phook,
                                            quality=quality, out_dir=cf.source_cache_dir(vid))
                    prefetch["path"] = pth
                    prefetch["pct"] = 100.0
                except BaseException as e:
                    prefetch["err"] = e
                finally:
                    prefetch["done"] = True
                    TLS.job_id = None

            pt = threading.Thread(target=_prefetch_run, daemon=True)
            prefetch["thread"] = pt
            pt.start()
            add_log(f"⬇️ Downloading {q_label} full video in background while AI picks moments and while you choose!")
        elif video_local is not None:
            with LOCK:
                if STATE["job_id"] == job_id:
                    STATE["source_file"] = str(video_local)
            add_log(f"⚡ Reusing ready source file {video_local.name} ({video_local.stat().st_size/1048576:.1f} MB) — no re-download needed.")

        set_progress(88, 2, "🎯 Finding the best moments…",
                     eta=25 if ai_on else 5, job_id=job_id)
        if dur < 120:
            min_l = max(6.0, min(15.0, dur * 0.30))
            max_l = max(min_l + 3.0, min(40.0, dur * 0.60))
        else:
            min_l, max_l = 15.0, 60.0
        cands = cf.heuristic_candidates(words, energy, mood, dur, min_l, max_l, pool=24)
        ensure_alive(job_id, cancel_event)
        if not cands:
            raise RuntimeError("Couldn't find clear speaking moments in this video — try a video with dialogue/speech.")

        show_n = min(len(cands), max(count, min(12, len(cands))))
        ai_picks = None
        if ai_on:
            set_progress(89, 2, "🤖 AI brain picking moments & writing captions (multi-key failover)…",
                         eta=25, job_id=job_id)
            ai_picks = cf.ai_select(cands, words, cf.MOODDESC[mood], show_n, info, ai_cfg)

        ensure_alive(job_id, cancel_event)
        picks = []
        if ai_picks:
            picks.extend(ai_picks)
        for w in cands:
            if len(picks) >= show_n:
                break
            if all(w is not p["cand"] for p in picks):
                title, _ = cf.auto_title_tags(words, w)
                p_new = {"cand": w}
                p_new.update(cf.normalize_pick_fields({"title": title}, words, w, info, mood))
                p_new["ai_score"] = None
                picks.append(p_new)
        # Only fill missing caption packs in parallel (ensemble already wrote full copy for AI picks)
        missing_copy = [p for p in picks if not p.get("yt_title") or not p.get("ig_caption")][:5]
        if ai_on and ai_cfg.get("multi_key_parallel", True) and missing_copy:
            set_progress(89.5, 2, "⚡ Filling remaining captions in parallel across keys…", eta=15, job_id=job_id)
            try:
                cf.enrich_picks_parallel(missing_copy, words, info, mood, ai_cfg)
            except Exception as e:
                add_log(f"⚠️ Parallel polish skipped ({str(e)[:80]})")
        ensure_alive(job_id, cancel_event)
        picks = [pack_for_web(p, words, info, mood) for p in picks]

        with LOCK:
            if STATE["job_id"] != job_id or cancel_event.is_set():
                raise JobCancelled()
            cand_list = []
            for i, p in enumerate(picks, 1):
                w = p["cand"]
                ig_tags = p.get("ig_tags") or p.get("hashtags") or []
                ig_cap = p.get("ig_caption") or p.get("caption") or ""
                cand_list.append({
                    "id": i,
                    "start": round(w["start"], 2),
                    "end": round(w["end"], 2),
                    "time": f"{cf.hms(w['start'])} → {cf.hms(w['end'])}",
                    "score": display_score(p, i - 1),
                    "len": round(w["end"] - w["start"]),
                    "title": p.get("title", ""),
                    "hook": p.get("hook", ""),
                    "caption": ig_cap,
                    "hashtags": ig_tags,
                    "ig_caption": ig_cap,
                    "ig_tags": ig_tags,
                    "yt_title": p.get("yt_title", ""),
                    "yt_desc": p.get("yt_desc", ""),
                    "reason": p.get("reason", ""),
                    "ai": bool(ai_picks and i <= len(ai_picks)),
                    "pre": i <= count,
                    "text": cf.window_text(words, w, limit=500),
                })
            STATE["candidates"] = cand_list
            STATE["pct"] = 90.0
            STATE["stage"] = 3
            STATE["detail"] = "🎯 Pick moments, adjust start/end if you like, then press 'Make selected clips'"
            STATE["eta"] = None
            if STATE["clock_running"]:
                STATE["work_time"] += time.monotonic() - T_START[0]
                STATE["clock_running"] = False
            STATE["state"] = "select"
        add_log(f"🎯 {len(picks)} best moments ready — your turn to pick!")

        sel_event.wait(4 * 3600)
        ensure_alive(job_id, cancel_event)
        with LOCK:
            ids = list(STATE["picked_ids"])
            trims = dict(STATE.get("trims") or {})
        if not ids:
            ids = list(range(1, min(count, len(picks)) + 1))
        chosen = []
        for cid in ids:
            if not (1 <= cid <= len(picks)):
                continue
            p = picks[cid - 1]
            w = dict(p["cand"])
            tr = trims.get(str(cid)) or trims.get(cid) or {}
            if isinstance(tr, dict):
                try:
                    ts = float(tr.get("start", w["start"]))
                    te = float(tr.get("end", w["end"]))
                    ts = max(0.0, min(float(dur) - 2.0, ts))
                    te = max(ts + 2.0, min(float(dur), te))
                    w["start"], w["end"] = ts, te
                except Exception:
                    pass
            p2 = dict(p)
            p2["cand"] = w
            chosen.append(p2)
        if not chosen:
            raise RuntimeError("No clips were selected.")

        archive_id = time.strftime("%Y%m%d_%H%M%S") + f"_{job_id}"
        arc_dir = HISTORY / archive_id
        arc_dir.mkdir(parents=True, exist_ok=True)

        with LOCK:
            if STATE["job_id"] != job_id or cancel_event.is_set():
                raise JobCancelled()
            T_START[0] = time.monotonic()
            STATE["clock_running"] = True
            STATE["state"] = "cutting"
            STATE["archive_id"] = archive_id
            STATE["cut_total"] = len(chosen)
            STATE["cut_done"] = 0

        # Resolve source video (cached / uploaded / background download) — OR skip for long videos
        if use_segments:
            # Long video: no full source needed. Each clip is cut from its own segment.
            used_q = quality
            add_log("✂️ Each clip will be cut from its own downloaded segment — no full-video download.")
        else:
            if prefetch.get("thread") is not None and not prefetch["done"]:
                add_log("⬇️ Waiting for source video download to finish so we can cut at your chosen quality…")
                last_dl_log = [0.0]
                while not prefetch["done"]:
                    ensure_alive(job_id, cancel_event)
                    p = prefetch
                    mb_txt = f"{p['mb']}/{p['tot_mb']} MB" if p["tot_mb"] else ""
                    spd = p["speed"] or 0
                    spd_txt = (f"{spd/1048576:.2f} MB/s" if spd >= 1048576 else f"{spd/1024:.0f} KB/s") if spd > 0 else ""
                    eta = p.get("eta")
                    eta_txt = (f" · ETA {int(eta)//60}m{int(eta)%60:02d}s" if eta and int(eta) >= 60
                               else (f" · ETA {int(eta)}s" if eta else ""))
                    parts = [x for x in (f"{p['pct']:.1f}%", mb_txt, spd_txt) if x]
                    detail_dl = f"⬇️ Downloading {q_label} source: " + (" · ".join(parts) if parts else "connecting…") + eta_txt
                    set_progress(91.0, 4, detail_dl, eta=eta, job_id=job_id)
                    now_dl = time.monotonic()
                    if now_dl - last_dl_log[0] > 15:
                        last_dl_log[0] = now_dl
                        add_log(detail_dl + "  (tip: restart with 720p Fast for instant download)")
                    prefetch["thread"].join(timeout=0.6)
            ensure_alive(job_id, cancel_event)
            if prefetch.get("path") and Path(prefetch["path"]).exists():
                video_local = Path(prefetch["path"])
            if prefetch.get("err") is not None and (video_local is None or not Path(video_local).exists()):
                err_txt = str(prefetch["err"])
                if isinstance(prefetch["err"], SystemExit) or "JobCancelled" in type(prefetch["err"]).__name__:
                    raise JobCancelled()
                raise RuntimeError(f"Could not download source video: {err_txt[:260]}")
            if video_local is None or not Path(video_local).exists():
                # Last-resort fallback: try cached source directly
                fb = cf.find_cached_source(vid, quality) if (url and not str(url).startswith("local:")) else None
                if fb and Path(fb).exists():
                    video_local = Path(fb)
                if video_local is None or not Path(video_local).exists():
                    raise RuntimeError("Source video file is not ready yet — please press Make selected clips again.")
            with LOCK:
                if STATE["job_id"] == job_id:
                    STATE["source_file"] = str(video_local)
            used_q = video_local.stem if video_local.stem in ("original", "1080", "720") else quality
            if not source_is_h264(video_local):
                ensure_preview_async(video_local, vid)

        workers = min(8, max(1, len(chosen)))
        add_log(f"✂️ Cutting {len(chosen)} 9:16 clips at 1080×1920 in parallel (×{workers} encoders) into History ({archive_id})…")
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def build_result(i, clip, ncap, p, w):
            ig_tags = p.get("ig_tags") or p.get("hashtags") or []
            ig_cap = p.get("ig_caption") or p.get("caption") or ""
            return {"file": clip.name,
                    "url": f"/history/{archive_id}/{clip.name}",
                    "download_url": f"/history/{archive_id}/{clip.name}?download=1",
                    "start": round(w["start"], 2), "end": round(w["end"], 2),
                    "duration": round(w["end"] - w["start"], 1),
                    "size_mb": round(clip.stat().st_size / 1048576, 1),
                    "width": 1080, "height": 1920,
                    "score": display_score(p, i - 1),
                    "title": p.get("title", ""),
                    "hook": p.get("hook", ""),
                    "caption": ig_cap,
                    "hashtags": ig_tags,
                    "ig_caption": ig_cap,
                    "ig_tags": ig_tags,
                    "yt_title": p.get("yt_title", "") or p.get("title", ""),
                    "yt_desc": p.get("yt_desc", ""),
                    "reason": p.get("reason", ""),
                    "text": cf.window_text(words, w, limit=600),
                    "ncap": ncap}

        results_by_idx = {}
        prog_map = {}
        cut_state_lock = threading.Lock()
        last_prog_push = [0.0]
        cut_t0 = time.monotonic()

        def one_cut(i, p):
            w = p["cand"]

            def cprog(cpct, _i=i):
                ensure_alive(job_id, cancel_event)
                with cut_state_lock:
                    prog_map[_i] = float(cpct)
                    avg = sum(prog_map.values()) / max(1, len(chosen))
                    done_now = sum(1 for v in prog_map.values() if v >= 99.9)
                    now_p = time.monotonic()
                    if now_p - last_prog_push[0] > 0.35 or done_now == len(chosen):
                        last_prog_push[0] = now_p
                        el = now_p - cut_t0
                        eta = el * (100.0 - avg) / avg if avg > 0.5 else None
                        set_progress(91 + 9 * avg / 100.0, 4,
                                     f"✂️ Cutting {len(chosen)} clips in parallel ({done_now}/{len(chosen)} done · {avg:.0f}%)",
                                     eta=eta, job_id=job_id)

            if use_segments:
                # Download ONLY this moment's few seconds, then cut from it
                ensure_alive(job_id, cancel_event)
                seg = cf.download_segment(url, w["start"], w["end"], quality=quality,
                                          cookies_browser=cookies, out_dir=cf.source_cache_dir(vid))
                ensure_alive(job_id, cancel_event)
                seg_dur = w["end"] - w["start"]
                seg_words = [{"s": max(0.0, ww["s"] - w["start"]), "e": max(0.0, ww["e"] - w["start"]), "t": ww["t"]}
                             for ww in words if ww["e"] > w["start"] and ww["s"] < w["end"]]
                clip, ncap = cf.cut_clip(seg, 0.0, seg_dur, seg_words, i,
                                         True, tmp, progress_cb=cprog,
                                         hook=p.get("hook", ""), out_dir=arc_dir,
                                         style=caption_style)
            else:
                clip, ncap = cf.cut_clip(video_local, w["start"], w["end"], words, i,
                                         True, tmp, progress_cb=cprog,
                                         hook=p.get("hook", ""), out_dir=arc_dir,
                                         style=caption_style)
            row = build_result(i, clip, ncap, p, w)
            ensure_alive(job_id, cancel_event)
            with cut_state_lock:
                results_by_idx[i] = row
                done_n = len(results_by_idx)
                with LOCK:
                    if STATE["job_id"] == job_id:
                        STATE["cut_done"] = done_n
                add_log(f"   ✅ {clip.name} done ({ncap} caption cards, {clip.stat().st_size/1048576:.1f} MB)")
            set_progress(91 + 9 * (done_n / len(chosen)), 4,
                         f"✅ {done_n}/{len(chosen)} clips rendered in parallel…", job_id=job_id)
            return i

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(one_cut, i, p): i for i, p in enumerate(chosen, 1)}
            try:
                for fut in as_completed(futs):
                    fut.result()
            except BaseException:
                for f2 in futs:
                    f2.cancel()
                raise

        results = [results_by_idx[i] for i in sorted(results_by_idx)]
        add_log(f"⚡ Parallel cutting finished {len(results)} clips in {time.monotonic() - cut_t0:.1f}s!")

        ensure_alive(job_id, cancel_event)
        cf.write_posting(results, words, info, mood, True, out_dir=arc_dir,
                         link_prefix=f"/history/{archive_id}")
        _atomic_write_json(arc_dir / "clips.json",
                           {"source": info.get("title"), "mood": mood, "clips": results})
        # Link original source into archive (hardlink = zero extra disk, survives cache changes)
        if use_segments:
            src_name = ""  # long video — clips come from segments, no single full source to archive
        else:
            src_name = "source" + (video_local.suffix if video_local.suffix.lower() in (".mp4", ".webm", ".mkv", ".mov") else ".mp4")
            _link_into(arc_dir, video_local, src_name)
        ppath = preview_proxy_path(vid)
        if ppath.exists() and ppath.stat().st_size > 10000:
            _link_into(arc_dir, ppath, "preview.mp4")
        shutil.rmtree(tmp, ignore_errors=True)

        finished_in_val = None
        with LOCK:
            finished_in_val = round(STATE["work_time"] + (time.monotonic() - T_START[0] if STATE["clock_running"] else 0), 1)
        meta = {"id": archive_id, "title": info.get("title", ""),
                "url": url if not str(url).startswith("local:") else "",
                "local_name": Path(local_path).name if local_path else "",
                "video_id": vid, "mood": mood, "quality": used_q,
                "requested_quality": quality, "caption_style": caption_style,
                "created_at": time.time(), "finished_in": finished_in_val,
                "count": len(results), "ai": bool(ai_on),
                "source_name": src_name}
        _atomic_write_json(arc_dir / "meta.json", meta)
        items = load_history_index()
        items = [x for x in items if x.get("id") != archive_id]
        items.insert(0, _archive_summary(arc_dir, meta))
        save_history_index(items)

        with LOCK:
            if STATE["job_id"] != job_id or cancel_event.is_set():
                raise JobCancelled()
            finish_clock_locked()
            STATE["clips"] = []
            for i, r in enumerate(results, 1):
                row = dict(r)
                row["title"] = r["title"] or f"Clip {i:02d}"
                row["time"] = f"{cf.hms(r['start'])} → {cf.hms(r['end'])}"
                STATE["clips"].append(row)
            STATE["pct"] = 100.0
            STATE["stage"] = 4
            STATE["detail"] = f"🎉 All {len(results)} clips finished! Saved to History."
            STATE["eta"] = 0
            STATE["state"] = "done"
        add_log(f"🎉 All done in {cf.hms(time.time() - t_wall0)}! Saved in History — downloadable anytime.")
    except JobCancelled:
        shutil.rmtree(tmp, ignore_errors=True)
        with LOCK:
            if STATE["job_id"] == job_id:
                finish_clock_locked()
                STATE["clock_running"] = False
                STATE["state"] = "idle"
    except SystemExit as e:
        shutil.rmtree(tmp, ignore_errors=True)
        with LOCK:
            if STATE["job_id"] == job_id:
                finish_clock_locked()
                msg = e.code if isinstance(e.code, str) else f"Exited with code {e.code}"
                STATE["state"] = "error"
                STATE["error"] = msg
                STATE["detail"] = "Stopped with an error"
                STATE["eta"] = None
        add_log(f"❌ {msg}")
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        with LOCK:
            if STATE["job_id"] == job_id:
                finish_clock_locked()
                STATE["state"] = "error"
                STATE["error"] = f"{type(e).__name__}: {e}"
                STATE["detail"] = "Stopped with an error"
                STATE["eta"] = None
        add_log(f"❌ {type(e).__name__}: {e}")
    finally:
        if getattr(TLS, "job_id", None) == job_id:
            TLS.job_id = None


def cfg_ready(cfg):
    return bool(cfg.get("provider") and cfg.get("api_key"))


# ------------------------------------------------------------------ server
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------- helpers
    def send_json(self, code, obj):
        try:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if not getattr(self, "_head_only", False):
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            pass

    def send_bytes(self, code, data, ctype, extra=None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if not getattr(self, "_head_only", False):
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except Exception:
            n = 0
        if n <= 0:
            return {}
        if n > 20 * 1024 * 1024:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def log_message(self, *a):
        pass

    def _api_tunnel_start(self, body):
        """Start Cloudflare Tunnel to expose local server publicly."""
        if STATE.get("tunnel_proc") and STATE["tunnel_proc"].poll() is None:
            return self.send_json(200, {"ok": True, "url": STATE.get("tunnel_url", ""), "message": "Tunnel already running"})
        
        # Check if cloudflared is available (system PATH or local directory)
        import shutil
        cloudflared_path = shutil.which("cloudflared")
        if not cloudflared_path:
            # Check local directory
            local_cf = HERE / "cloudflared"
            if local_cf.exists() and os.access(local_cf, os.X_OK):
                cloudflared_path = str(local_cf)
        if not cloudflared_path:
            return self.send_json(400, {"error": "cloudflared not installed. Download it to this folder or install system-wide."})
        
        # Get port from server
        port = self.server.server_address[1] if hasattr(self.server, 'server_address') else 8765
        
        try:
            proc = subprocess.Popen(
                [cloudflared_path, "tunnel", "--url", f"http://localhost:{port}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True
            )
            # Wait a moment for tunnel to establish
            import time
            time.sleep(2)
            
            # Try to extract the tunnel URL from stderr
            tunnel_url = ""
            for _ in range(10):
                line = proc.stderr.readline()
                if line:
                    import re
                    m = re.search(r"(https://[a-z0-9-]+\.trycloudflare\.com)", line)
                    if m:
                        tunnel_url = m.group(1)
                        break
                time.sleep(0.5)
            
            STATE["tunnel_proc"] = proc
            STATE["tunnel_url"] = tunnel_url
            
            return self.send_json(200, {
                "ok": True, 
                "url": tunnel_url,
                "message": "Tunnel started! Open the URL on any device."
            })
        except Exception as e:
            return self.send_json(500, {"error": f"Failed to start tunnel: {str(e)}"})

    def _api_tunnel_stop(self, body):
        """Stop Cloudflare Tunnel."""
        proc = STATE.get("tunnel_proc")
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        STATE["tunnel_proc"] = None
        STATE["tunnel_url"] = ""
        return self.send_json(200, {"ok": True, "message": "Tunnel stopped"})

    def do_HEAD(self):
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    # ---------- GET
    def do_GET(self):
        p = urlparse(self.path)
        qs = parse_qs(p.query or "")

        def qget(name, default=""):
            v = qs.get(name)
            return v[0] if v else default

        try:
            if p.path in ("/", "/index.html"):
                return self.send_bytes(200, (HERE / "index.html").read_bytes(),
                                       "text/html; charset=utf-8", {"Cache-Control": "no-store"})
            if p.path == "/favicon.ico":
                return self.send_bytes(200, b"", "image/x-icon")
            if p.path == "/api/health":
                return self.send_json(200, {"ok": True, "app": "clipforge"})
            if p.path == "/api/status":
                return self.send_json(200, snapshot())
            if p.path == "/api/keys":
                return self.send_json(200, keys_payload())
            if p.path == "/api/history":
                return self.send_json(200, {"ok": True, "runs": load_history_index()})
            if p.path == "/api/settings":
                cfg = cf.load_cfg()
                prov = cfg.get("provider")
                key = cfg.get("api_key") or ""
                quota = QUOTA_CACHE.get("data") if QUOTA_CACHE.get("key") == key else None
                masked_list = [{"id": k["id"], "provider": k["provider"], "label": k.get("label"),
                                "masked": mask_key(k["key"]), "model": k.get("model", "auto")}
                               for k in cfg.get("keys", [])]
                return self.send_json(200, {
                    "provider": prov if cf.ai_enabled(cfg) else None,
                    "model": cfg.get("model", "auto"),
                    "has_key": bool(key),
                    "masked_key": mask_key(key),
                    "quota": quota,
                    "active_key_id": cfg.get("active_key_id", "auto"),
                    "ai_enabled": cfg.get("ai_enabled", True),
                    "multi_key_parallel": bool(cfg.get("multi_key_parallel", True)),
                    "transcribe_engine": cfg.get("transcribe_engine", "auto"),
                    "keys": masked_list,
                })
            if p.path == "/api/tunnel/status":
                return self.send_json(200, {"url": STATE.get("tunnel_url", "")})
            if p.path == "/api/models":
                prov_q = (qget("provider") or "").lower()
                if prov_q:
                    cfg = cf.load_cfg()
                    kid = qget("key_id")
                    k = next((x for x in cfg.get("keys", []) if x["id"] == kid), None)
                    if k:
                        prov_q = k["provider"]
                        raw_k = k["key"]
                    else:
                        raw_k = next((x["key"] for x in cfg.get("keys", []) if x["provider"] == prov_q), None)
                    models = cf.free_models_for(prov_q, raw_k, live=True)[:30]
                    return self.send_json(200, {"models": models, "provider": prov_q})
                cfg = cf.load_cfg()
                try:
                    or_list = cf.or_free_candidates(cfg.get("api_key"))[:40]
                except Exception:
                    or_list = ["openrouter/free"]
                return self.send_json(200, {
                    "openrouter": or_list, "pref": cf.OR_PREF_MODELS,
                    "groq": cf.FREE_MODELS["groq"],
                    "gemini": cf.FREE_MODELS["gemini"],
                    "nvidia": cf.FREE_MODELS["nvidia"],
                })
            if p.path == "/api/posting":
                arc_name = qget("archive") or (STATE.get("archive_id") or "")
                f = None
                d = archive_dir_for(arc_name)
                if d and (d / "POSTING.md").exists():
                    f = d / "POSTING.md"
                elif not arc_name and (cf.CLIPS / "POSTING.md").exists():
                    f = cf.CLIPS / "POSTING.md"
                if f and f.exists():
                    extra = {"Cache-Control": "no-store"}
                    if qget("download") == "1":
                        extra["Content-Disposition"] = 'attachment; filename="POSTING.md"'
                    return self.send_bytes(200, f.read_bytes(), "text/plain; charset=utf-8", extra)
                return self.send_json(404, {"error": "POSTING.md not found for this run yet."})
            if p.path.startswith("/fonts/"):
                name = Path(p.path[len("/fonts/"):]).name
                f = HERE / "fonts" / name
                if f.is_file() and name.endswith(".woff2"):
                    return self.send_bytes(200, f.read_bytes(), "font/woff2",
                                           {"Cache-Control": "public, max-age=86400"})
                return self.send_json(404, {"error": "font not found"})
            if p.path.startswith("/history/"):
                rest = p.path[len("/history/"):]
                parts = rest.split("/")
                if len(parts) != 2:
                    return self.send_json(400, {"error": "bad history path"})
                d = archive_dir_for(parts[0])
                fname = Path(parts[1]).name
                if not d or fname != parts[1] or not re.match(r"^[A-Za-z0-9_.-]+$", fname) or fname.startswith("."):
                    return self.send_json(400, {"error": "bad file name"})
                target = d / fname
                if qget("preview") == "1" and fname.startswith("source"):
                    prev = self._preview_for_archive(d, fname)
                    if prev:
                        target = prev
                if not target.exists() or not target.is_file():
                    return self.send_json(404, {"error": "file not found"})
                ctype = self._ctype_for(fname)
                dl_name = fname if fname != (self._src_name(d) or "") else self._download_name(d, fname)
                return self.serve_path(target, ctype,
                                       download=(qget("download") == "1"),
                                       filename=dl_name if qget("download") == "1" else None)
            if p.path == "/source":
                return self._serve_source(qget)
            if p.path == "/api/download_all":
                return self._download_all(qget("archive") or (STATE.get("archive_id") or ""))
            if p.path.startswith("/clips/"):
                return self.serve_clip(p.path[len("/clips/"):], qget("download") == "1")
            return self.send_json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    # ---------- file serving helpers
    def _ctype_for(self, name):
        low = name.lower()
        if low.endswith(".mp4") or low.endswith(".m4v"):
            return "video/mp4"
        if low.endswith(".webm"):
            return "video/webm"
        if low.endswith(".mkv"):
            return "video/x-matroska"
        if low.endswith(".mov"):
            return "video/quicktime"
        if low.endswith(".md"):
            return "text/markdown; charset=utf-8"
        if low.endswith(".json"):
            return "application/json"
        return "application/octet-stream"

    def _src_name(self, d):
        try:
            mf = d / "meta.json"
            if mf.exists():
                m = json.loads(mf.read_text(encoding="utf-8"))
                if m.get("source_name") and (d / m["source_name"]).exists():
                    return m["source_name"]
        except Exception:
            pass
        for nm in ("source.mp4", "source.webm", "source.mkv", "source.mov"):
            if (d / nm).exists():
                return nm
        return None

    def _preview_for_archive(self, d, fname):
        pv = d / "preview.mp4"
        if pv.exists():
            return pv
        try:
            meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
            vid = meta.get("video_id")
            if vid:
                pv2 = preview_proxy_path(vid)
                if pv2.exists():
                    return pv2
        except Exception:
            pass
        src = d / fname
        if src.exists() and source_is_h264(src):
            return src
        # kick off proxy build in background, serve original now
        if src.exists():
            try:
                meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
                ensure_preview_async(src, meta.get("video_id") or d.name, d)
            except Exception:
                pass
        return src

    def _download_name(self, d, fname):
        try:
            meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
            base = re.sub(r"[^A-Za-z0-9_-]+", "_", (meta.get("title") or "source").strip())[:50].strip("_")
            if base:
                return f"{base}_source.mp4"
        except Exception:
            pass
        return fname

    def _serve_source(self, qget):
        arc_name = qget("archive")
        vid = ""
        src = None
        preview_only = qget("preview") == "1"
        want_dl = qget("download") == "1"
        d = archive_dir_for(arc_name) if arc_name else None
        if d:
            sname = self._src_name(d)
            if sname:
                src = d / sname
                if preview_only:
                    pv = self._preview_for_archive(d, sname)
                    if pv:
                        src = pv
                try:
                    meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
                    vid = meta.get("video_id") or ""
                except Exception:
                    pass
        if src is None or not src.exists():
            with LOCK:
                sf = STATE.get("source_file")
                st_url = STATE.get("url")
                st_q = STATE.get("quality", "original")
                vid = STATE.get("video_id") or ""
            if sf and Path(sf).exists():
                src = Path(sf)
            else:
                src = source_path_for(st_url, st_q) if st_url else None
            if preview_only and src and src.exists() and not want_dl:
                if vid:
                    pv = preview_proxy_path(vid)
                    if pv.exists():
                        src = pv
                    elif not source_is_h264(src):
                        ensure_preview_async(src, vid)
        if src is None or not src.exists():
            return self.send_json(404, {"error": "source video not ready yet"})
        ctype = self._ctype_for(src.name)
        return self.serve_path(src, ctype, download=want_dl,
                               filename=(f"{vid or 'clipforge'}_original{src.suffix}" if want_dl else None))

    def serve_clip(self, name, download=False):
        name = Path(name).name
        if not re.match(r"^[\w.-]+$", name) or name.startswith("."):
            return self.send_json(400, {"error": "bad name"})
        # 1) current archive, 2) legacy CLIPS, 3) newest archive containing it
        candidates = []
        with LOCK:
            cur_arc = STATE.get("archive_id")
        if cur_arc:
            d = archive_dir_for(cur_arc)
            if d:
                candidates.append(d / name)
        candidates.append(cf.CLIPS / name)
        try:
            for d in sorted(HISTORY.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
                if d.is_dir():
                    candidates.append(d / name)
        except Exception:
            pass
        path = next((c for c in candidates if c.exists() and c.is_file()), None)
        if not path:
            return self.send_json(404, {"error": "not found"})
        return self.serve_path(path, self._ctype_for(name), download=download, filename=name if download else None)

    def _download_all(self, archive_id):
        arc_dir = archive_dir_for(archive_id)
        if arc_dir:
            try:
                data = json.loads((arc_dir / "clips.json").read_text(encoding="utf-8"))
                raw_clips = data.get("clips", []) if isinstance(data, dict) else data
            except Exception:
                raw_clips = []
            base_dir = arc_dir
            label = archive_id
        else:
            with LOCK:
                raw_clips = list(STATE["clips"])
            base_dir = cf.CLIPS
            label = f"job{STATE['job_id']}"
        paths = []
        for i, c in enumerate(raw_clips or [], 1):
            fn = Path(str(c.get("file") or f"clip_{i:02d}.mp4")).name
            if not re.match(r"^[\w.-]+\.mp4$", fn):
                continue
            f = base_dir / fn
            if f.exists():
                paths.append((f, f"clip_{i:02d}.mp4" if not (arc_dir) else fn))
        if not paths:
            return self.send_json(404, {"error": "no clips ready to download yet"})

        TMP_JOBS.mkdir(exist_ok=True)
        zip_path = TMP_JOBS / f"zip_{os.getpid()}_{int(time.time()*1000)}.zip"
        try:
            with zipfile.ZipFile(str(zip_path), "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                for f, arcname in paths:
                    zf.write(str(f), arcname=arcname)
                if (base_dir / "POSTING.md").exists():
                    zf.write(str(base_dir / "POSTING.md"), arcname="POSTING.md")
            self.serve_path(zip_path, "application/zip", download=True,
                            filename=f"clipforge_{re.sub(r'[^A-Za-z0-9_-]', '_', label)[:40]}.zip")
        finally:
            try:
                zip_path.unlink()
            except Exception:
                pass

    def serve_path(self, path, ctype, download=False, filename=None):
        try:
            path = Path(path)
            size = path.stat().st_size
            rng = self.headers.get("Range")
            start, end, code = 0, size - 1, 200
            if rng:
                m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
                if m:
                    g1, g2 = m.group(1), m.group(2)
                    if g1 == "" and g2:
                        length = int(g2)
                        start = max(0, size - length)
                    elif g1 != "":
                        start = int(g1)
                        end = min(int(g2), size - 1) if g2 else size - 1
                    if start >= size or start > end or size == 0:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    code = 206
            length = end - start + 1
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            if download or filename:
                fn = filename or path.name
                ascii_fn = re.sub(r"[^A-Za-z0-9_.-]+", "_", fn) or "download"
                disp = f'attachment; filename="{ascii_fn}"'
                if fn != ascii_fn:
                    disp += f"; filename*=UTF-8''{quote(fn)}"
                self.send_header("Content-Disposition", disp)
            self.end_headers()
            if getattr(self, "_head_only", False):
                return
            remaining = length
            with open(path, "rb") as f:
                f.seek(start)
                while remaining > 0:
                    chunk = f.read(min(1048576, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            self.close_connection = True

    # ---------- POST
    def do_POST(self):
        p = urlparse(self.path)
        qs = parse_qs(p.query or "")

        # Raw binary upload MUST be handled before JSON body parsing
        if p.path == "/api/upload":
            return self._handle_upload(qs)

        body = self.read_body()
        try:
            if p.path == "/api/start":
                return self._api_start(body)
            if p.path == "/api/select":
                ids = []
                for x in (body.get("ids") or []):
                    try:
                        ids.append(int(x))
                    except Exception:
                        pass
                trims = {}
                raw_trims = body.get("trims") or {}
                if isinstance(raw_trims, dict):
                    for k, v in raw_trims.items():
                        try:
                            cid = int(k)
                            st = float(v.get("start"))
                            en = float(v.get("end"))
                            if en - st >= 2.0 and st >= 0:
                                trims[str(cid)] = {"start": round(st, 2), "end": round(en, 2)}
                        except Exception:
                            continue
                with LOCK:
                    if STATE["state"] != "select":
                        return self.send_json(409, {"error": "Not waiting for a clip selection right now (run may have finished or been superseded)."})
                    if body.get("job_id") is not None:
                        try:
                            if int(body["job_id"]) != STATE["job_id"]:
                                return self.send_json(409, {"error": "Those moments are from an older run — pick from the current list."})
                        except Exception:
                            pass
                    STATE["picked_ids"] = ids
                    STATE["trims"] = trims
                    sel_ev = ACTIVE["sel"]
                if sel_ev is not None:
                    sel_ev.set()
                return self.send_json(200, {"ok": True})

            if p.path == "/api/reset":
                with LOCK:
                    if ACTIVE["cancel"] is not None:
                        ACTIVE["cancel"].set()
                    sel_ev = ACTIVE["sel"]
                    ACTIVE["cancel"] = None
                    ACTIVE["sel"] = None
                    STATE["job_id"] += 1
                    STATE.update(state="idle", log=["🛑 Reset by user."],
                                 candidates=[], clips=[], error=None, title="",
                                 cut_done=0, cut_total=0, stage=0, pct=0.0,
                                 detail="", eta=None, clock_running=False,
                                 work_time=0.0, finished_in=None, picked_ids=[],
                                 cancel=True, url="", video_id="", duration=0,
                                 archive_id="", source_file="", trims={})
                if sel_ev is not None:
                    sel_ev.set()
                return self.send_json(200, {"ok": True})

            if p.path == "/api/keys":
                return self._api_keys(body)

            if p.path == "/api/history/delete":
                aid = str(body.get("id") or body.get("archive") or "")
                d = archive_dir_for(aid)
                if not d:
                    return self.send_json(404, {"error": "archive not found"})
                try:
                    shutil.rmtree(str(d))
                except Exception as e:
                    return self.send_json(500, {"error": str(e)[:200]})
                items = [x for x in load_history_index() if x.get("id") != aid]
                save_history_index(items)
                with LOCK:
                    if STATE.get("archive_id") == aid and STATE["state"] != "done":
                        STATE["archive_id"] = ""
                return self.send_json(200, {"ok": True})

            if p.path == "/api/settings":
                return self._api_settings_legacy(body)

            if p.path == "/api/tunnel/start":
                return self._api_tunnel_start(body)
            if p.path == "/api/tunnel/stop":
                return self._api_tunnel_stop(body)
            if p.path == "/api/regen_caption":
                return self._api_regen_caption(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as e:
            return self.send_json(500, {"error": f"{type(e).__name__}: {str(e)[:200]}"})
        return self.send_json(404, {"error": "not found"})

    # ---------- POST handlers
    def _handle_upload(self, qs):
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except Exception:
            n = 0
        if n <= 0:
            return self.send_json(400, {"error": "Empty upload."})
        if n > 4 * 1024 * 1024 * 1024:
            return self.send_json(413, {"error": "File too large (4 GB max)."})
        raw_name = (qs.get("name") or ["video.mp4"])[0]
        clean_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(raw_name).name)[:120] or "video.mp4"
        ext = Path(clean_name).suffix.lower()
        if ext not in (".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"):
            ext = ".mp4"
        folder = SOURCES / f"local_{int(time.time())}_{os.getpid()}"
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"upload{ext}"
        part = folder / f"upload{ext}.part"
        remaining = n
        received = 0
        try:
            with open(part, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1048576, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
                    received += len(chunk)
            if received < n:
                raise IOError(f"Upload interrupted ({received}/{n} bytes)")
            os.replace(str(part), str(dest))
        except Exception as e:
            try:
                part.unlink()
            except Exception:
                pass
            return self.send_json(500, {"error": f"Upload failed: {str(e)[:120]}"})
        try:
            dur = cf._probe_duration(dest)
        except Exception:
            dur = 0
        return self.send_json(200, {"ok": True, "local_path": str(dest), "name": raw_name,
                                    "size_mb": round(received / 1048576, 1), "duration": round(dur or 0, 1)})

    def _api_start(self, body):
        local_path = str(body.get("local_path") or "").strip()
        url = str(body.get("url", "")).strip()
        lp_obj = None
        if local_path:
            lp_obj = Path(local_path).resolve()
            try:
                lp_obj.relative_to(SOURCES.resolve())
            except Exception:
                return self.send_json(400, {"error": "Invalid local video path — upload the file first."})
            if not lp_obj.is_file():
                return self.send_json(400, {"error": "Uploaded file no longer exists — please re-upload."})
            if not url:
                url = f"local:{lp_obj.name}"
        else:
            if not url:
                return self.send_json(400, {"error": "Paste a YouTube link (or upload a video file) first!"})
            if re.match(r"^[A-Za-z0-9_-]{11}$", url):
                url = f"https://youtu.be/{url}"
            elif not re.match(r"^https?://", url, flags=re.I):
                return self.send_json(400, {"error": "That doesn't look like a valid link — paste a full YouTube URL like https://youtu.be/..."})

        try:
            count = max(1, min(12, int(body.get("count", 5) or 5)))
        except Exception:
            count = 5
        mood = body.get("mood", "auto")
        if mood not in ("auto", "funny", "aggressive", "sad", "exciting"):
            mood = "auto"
        model = body.get("model", "base")
        if model not in ("tiny", "base", "small"):
            model = "base"
        cfg = cf.load_cfg()
        quality = str(body.get("quality") or cfg.get("quality") or "original").lower().replace("p", "")
        if quality not in ("original", "1080", "720"):
            quality = "original"
        caption_style = str(body.get("caption_style") or cfg.get("caption_style") or "yellow-pop")
        if caption_style not in cf.CAPTION_STYLES:
            caption_style = "yellow-pop"
        cookies = str(body.get("cookies", "")).strip().lower() or None
        if cookies and cookies not in ("chrome", "firefox", "chromium", "edge", "brave", "safari"):
            cookies = None

        superseded = False
        with LOCK:
            prev_busy = STATE["state"] in ("working", "select", "cutting")
            # Auto-cancel & supersede ANY running/stuck/previous job — NEVER return 409 here
            if ACTIVE["cancel"] is not None:
                ACTIVE["cancel"].set()
            if ACTIVE["sel"] is not None:
                ACTIVE["sel"].set()
            superseded = prev_busy

            STATE["job_id"] += 1
            jid = STATE["job_id"]
            cancel_ev = threading.Event()
            sel_ev = threading.Event()
            ACTIVE["cancel"] = cancel_ev
            ACTIVE["sel"] = sel_ev

            STATE.update(state="working", log=[], candidates=[], clips=[],
                         error=None, title=("Uploaded video" if lp_obj else ""),
                         mood=mood, count=count, quality=quality,
                         caption_style=caption_style,
                         archive_id="", source_file=(str(lp_obj) if lp_obj else ""),
                         trims={}, cancel=False, cut_done=0, cut_total=0, stage=0,
                         pct=0.5, detail=(f"New run started (superseded run #{jid-1})" if superseded else "Starting…"),
                         eta=None, finished_in=None, picked_ids=[], work_time=0.0,
                         clock_running=True, url=url,
                         video_id=(cf.normalize_video_id(str(lp_obj)) if lp_obj else yt_video_id(url)),
                         duration=0)
            T_START[0] = time.monotonic()

        if superseded:
            add_log(f"♻️ Auto-cancelled previous run and started new run #{jid} — no 409 conflict.")
        threading.Thread(
            target=run_job,
            args=(jid, sel_ev, cancel_ev, url, count, mood, model, cookies, quality, caption_style, local_path),
            daemon=True).start()
        return self.send_json(200, {"ok": True, "job_id": jid, "superseded": superseded, "quality": quality})

    def _api_keys(self, body):
        action = str(body.get("action") or "list")
        cfg = cf.load_cfg()

        if action == "list":
            return self.send_json(200, keys_payload())

        if action == "select":
            kid = str(body.get("key_id") or "auto")
            if kid not in ("auto", "off") and not any(k["id"] == kid for k in cfg.get("keys", [])):
                return self.send_json(400, {"error": "Unknown key id."})
            cfg["active_key_id"] = kid
            cfg["ai_enabled"] = (kid != "off")
            cf.save_cfg(cfg)
            lbl = "Auto (all keys, failover)" if kid == "auto" else ("OFF (local engine)" if kid == "off" else next(k["label"] for k in cfg["keys"] if k["id"] == kid))
            return self.send_json(200, {**keys_payload(), "message": f"Using {lbl}"})

        if action == "settings":
            if "multi_key_parallel" in body:
                cfg["multi_key_parallel"] = bool(body["multi_key_parallel"])
            if "ai_enabled" in body and body.get("key_id") is None:
                cfg["ai_enabled"] = bool(body["ai_enabled"])
            if "transcribe_engine" in body and body["transcribe_engine"] in ("auto", "groq", "local"):
                cfg["transcribe_engine"] = body["transcribe_engine"]
            if "quality" in body and str(body["quality"]) in ("original", "1080", "720"):
                cfg["quality"] = str(body["quality"])
            if "caption_style" in body and body["caption_style"] in cf.CAPTION_STYLES:
                cfg["caption_style"] = body["caption_style"]
            cf.save_cfg(cfg)
            return self.send_json(200, {**keys_payload(), "message": "Settings saved."})

        if action == "model":
            kid = str(body.get("key_id") or "")
            model = str(body.get("model") or "auto").strip()
            k = next((x for x in cfg.get("keys", []) if x["id"] == kid), None)
            if not k:
                return self.send_json(400, {"error": "Unknown key id."})
            if k["provider"] == "openrouter" and model != "auto" and not cf.is_free_openrouter_model(model):
                return self.send_json(400, {"error": "Only free OpenRouter models (:free or $0) are allowed — your $100 credit is protected."})
            k["model"] = model
            cf.save_cfg(cfg)
            return self.send_json(200, {**keys_payload(), "message": f"Model set to {model} for {k['label']}."})

        if action == "add":
            raw_key = str(body.get("key") or "").strip()
            label = str(body.get("label") or "").strip()[:60]
            prov = str(body.get("provider") or "").lower().strip()
            if not raw_key or len(raw_key) < 8:
                return self.send_json(400, {"error": "Paste a valid API key first."})
            if raw_key.startswith("gsk_"):
                prov = "groq"
            if prov not in ("groq", "gemini", "nvidia", "openrouter", "grok"):
                return self.send_json(400, {"error": "Choose a provider: groq, gemini, nvidia or openrouter."})
            model = str(body.get("model") or "auto").strip() or "auto"
            if prov == "openrouter" and model != "auto" and not cf.is_free_openrouter_model(model):
                model = "auto"
            kid = f"{prov}_{int(time.time()) % 1000000}"
            existing = next((x for x in cfg["keys"] if x["key"] == raw_key), None)
            if existing:
                existing["provider"] = prov
                if label:
                    existing["label"] = label
                existing["model"] = model
                kid = existing["id"]
            else:
                cfg["keys"].append({"id": kid, "provider": prov, "label": label or f"{prov.upper()} key", "key": raw_key, "model": model})
            cf.save_cfg(cfg)
            resp = {**keys_payload(), "message": f"Saved {label or prov} ({mask_key(raw_key)})", "added_id": kid}
            return self.send_json(200, resp)

        if action == "remove":
            kid = str(body.get("key_id") or "")
            cfg["keys"] = [k for k in cfg.get("keys", []) if k["id"] != kid]
            if cfg.get("active_key_id") == kid:
                cfg["active_key_id"] = "auto"
                cfg["ai_enabled"] = True
            cf.save_cfg(cfg)
            return self.send_json(200, {**keys_payload(), "message": "Key removed from pool."})

        if action == "test":
            kid = str(body.get("key_id") or "")
            k = next((x for x in cfg.get("keys", []) if x["id"] == kid), None)
            if not k:
                return self.send_json(404, {"error": "Key not found."})
            model = str(body.get("model") or k.get("model") or "auto")
            res = cf.test_ai_connection({"provider": k["provider"], "api_key": k["key"], "model": model})
            cf._KEY_STATUS[kid] = {"ok": bool(res.get("ok")), "provider": k["provider"],
                                   "model": res.get("model") or model,
                                   "last_ok": time.time() if res.get("ok") else None,
                                   "last_err": None if res.get("ok") else res.get("message", "")[:150],
                                   "last_fail": None if res.get("ok") else time.time()}
            if res.get("ok"):
                for (ck, cm) in list(cf._KEY_COOLDOWN.keys()):
                    if ck == kid:
                        cf._KEY_COOLDOWN.pop((ck, cm), None)
            return self.send_json(200, {**res, "pool": keys_payload()})

        return self.send_json(400, {"error": f"Unknown action {action}"})

    def _api_settings_legacy(self, body):
        cfg = cf.load_cfg()
        prov = body.get("provider")
        key_in = str(body.get("api_key", "")).strip()
        model = str(body.get("model", "")).strip() or "auto"
        want_test = body.get("test", True)
        active_key = next((k for k in cfg.get("keys", []) if k["id"] == cfg.get("active_key_id")), None)

        if prov in (None, "", "off"):
            cfg["ai_enabled"] = False
            cfg["active_key_id"] = "off"
            cf.save_cfg(cfg)
            return self.send_json(200, {"ok": True, "tested": None, "on": False,
                                        "msg": "✅ AI brain is OFF — saved! All your keys stay saved for one-click re-enable."})

        if prov == "groq" and key_in.startswith("gsk_"):
            pass
        if prov not in ("gemini", "openrouter", "grok", "nvidia", "groq"):
            return self.send_json(400, {"error": "Please choose a valid provider (gemini, groq, openrouter, nvidia)."})
        if prov == "grok" and key_in.startswith("gsk_"):
            prov = "groq"
        if prov == "openrouter" and model != "auto" and not cf.is_free_openrouter_model(model):
            model = "auto"

        # Decide which key entry to update
        target = None
        if active_key and active_key["provider"] == prov and (not key_in or key_in == active_key["key"]):
            target = active_key
        if target is None and key_in:
            target = next((k for k in cfg.get("keys", []) if k["key"] == key_in), None)
        key_val = key_in or (target["key"] if target else "") or cfg.get("api_key", "")
        if not key_val:
            return self.send_json(400, {"error": f"No API key yet for {prov}."})

        if target is None:
            kid = f"{prov}_{int(time.time()) % 1000000}"
            target = {"id": kid, "provider": prov, "label": f"{prov} key", "key": key_val, "model": model}
            cfg["keys"].append(target)
        target["key"] = key_val
        target["provider"] = prov
        target["model"] = model
        cfg["active_key_id"] = target["id"]
        cfg["ai_enabled"] = True

        if not want_test:
            cf.save_cfg(cfg)
            return self.send_json(200, {"ok": True, "tested": None, "on": True, "provider": prov,
                                        "model": model, "masked_key": mask_key(key_val),
                                        "msg": f"💾 Saved {prov} ({model}). Failover across other saved keys is still active."})

        res = cf.test_ai_connection({"provider": prov, "api_key": key_val, "model": model})
        if res["ok"]:
            if model == "auto":
                target["model"] = res["model"]
            cf.save_cfg(cfg)
            quota = get_quota(key_val, force=True) if prov == "openrouter" else None
            extra = ""
            if quota and quota.get("remaining") is not None:
                extra = f" ({quota['remaining']}/{quota.get('limit')} free calls left today)"
            return self.send_json(200, {"ok": True, "tested": True, "on": True, "provider": prov,
                                        "model": res["model"], "masked_key": mask_key(key_val), "quota": quota,
                                        "msg": "✅ " + res["message"] + extra + " — saved & active!"})
        # Do NOT drop other keys; don't save broken change if it was a brand-new unsaved key
        cfg["keys"] = [k for k in cfg["keys"] if not (k["id"] == target["id"] and target["key"] != key_val)]
        return self.send_json(200, {"ok": False, "tested": False, "on": True, "error": res["message"],
                                    "msg": "❌ " + res["message"] + "\n\nTip: Auto failover across your other saved keys still works. You can also save without testing."})

    def _api_regen_caption(self, body):
        kind = "yt" if body.get("kind") == "yt" else "ig"
        title = str(body.get("title", ""))[:120]
        text = str(body.get("text", ""))[:600]
        mood = str(body.get("mood", "auto"))
        if mood not in cf.MOODDESC:
            mood = "auto"
        cfg = cf.load_cfg()
        arc_name = str(body.get("archive") or "")
        arc_dir = archive_dir_for(arc_name) if arc_name else None
        idx = None
        try:
            if body.get("index") is not None:
                idx = int(body["index"]) - 1
        except Exception:
            idx = None
        fname = Path(str(body.get("file") or "")).name

        info = {"title": STATE.get("title", ""), "uploader": ""}
        if arc_dir:
            try:
                meta = json.loads((arc_dir / "meta.json").read_text(encoding="utf-8"))
                info["title"] = meta.get("title") or info["title"]
                meta_mood = meta.get("mood") or mood
                if meta_mood in cf.MOODDESC:
                    mood = meta_mood
            except Exception:
                pass
        try:
            res = cf.regen_caption(kind, title, text, mood, info, cfg)
        except Exception as e:
            return self.send_json(200, {"ok": False, "kind": kind, "error": f"{type(e).__name__}: {str(e)[:200]}"})

        if arc_dir and (arc_dir / "clips.json").exists():
            try:
                data = json.loads((arc_dir / "clips.json").read_text(encoding="utf-8"))
                clips = data.get("clips", []) if isinstance(data, dict) else data
                target_i = None
                if fname:
                    target_i = next((i for i, c in enumerate(clips) if c.get("file") == fname), None)
                if target_i is None and idx is not None and 0 <= idx < len(clips):
                    target_i = idx
                if target_i is not None:
                    c = clips[target_i]
                    if kind == "ig":
                        c["ig_caption"] = res.get("ig_caption") or c.get("ig_caption")
                        c["caption"] = c["ig_caption"]
                        if res.get("ig_tags"):
                            c["ig_tags"] = res["ig_tags"]
                            c["hashtags"] = res["ig_tags"]
                    else:
                        c["yt_title"] = res.get("yt_title") or c.get("yt_title")
                        c["yt_desc"] = res.get("yt_desc") or c.get("yt_desc")
                    _atomic_write_json(arc_dir / "clips.json", data)
                    _rebuild_archive_posting(arc_dir)
                    # Also update live STATE if it points to this archive
                    with LOCK:
                        if STATE.get("archive_id") == arc_dir.name and 0 <= target_i < len(STATE["clips"]):
                            STATE["clips"][target_i].update({k: c.get(k) for k in ("yt_title", "yt_desc", "ig_caption", "ig_tags", "caption", "hashtags")})
            except Exception as e:
                return self.send_json(200, {"ok": True, "kind": kind, **res, "saved_warning": str(e)[:120]})
        return self.send_json(200, {"ok": True, "kind": kind, **res})


# ------------------------------------------------------------------ main
def main():
    import sys
    import os
    no_browser = "--no-browser" in sys.argv
    ThreadingHTTPServer.daemon_threads = True
    
    # Render sets PORT environment variable; default to 8765 for local dev
    port = int(os.environ.get("PORT", "8765"))
    host = os.environ.get("HOST", "0.0.0.0")
    
    srv = None
    try:
        srv = ThreadingHTTPServer((host, port), Handler)
    except OSError:
        # Try fallback ports only for local development
        if host == "127.0.0.1" or host == "localhost":
            for fallback_port in (8765, 8766, 8767, 8768):
                try:
                    srv = ThreadingHTTPServer(("127.0.0.1", fallback_port), Handler)
                    port = fallback_port
                    break
                except OSError:
                    continue
    
    if srv is None:
        print("❌ Could not start server on any port")
        if not no_browser:
            print("   Try: PORT=8766 python webui.py --no-browser")
        return
    
    port = srv.server_address[1]
    import os
    pidfile = HERE / "webui.pid"
    try:
        pidfile.write_text(str(os.getpid()))
    except Exception:
        pass
    url = f"http://localhost:{port}"
    print(r"""
   ____ _ _     __  __
  / ___| (_)_ _|  \/  | __ _ _ __
 | |   | | | '_ \ |\/| |/ _` | '_ \
 | |___| | | |_) | |  | | (_| | |_) |
  \____|_|_| .__/|_|  |_|\__,_| .__/
  free AI clip maker — WEB  |_|
""")
    print(f"  ✅ Open this in your browser:  {url}")
    print("  (Keep this window open while making clips. Ctrl+C stops the app.)")
    if not no_browser:
        try:
            threading.Timer(0.8, lambda: webbrowser.open(url)).start()
        except Exception:
            pass
    srv.daemon_threads = True
    threading.Thread(target=migrate_legacy_clips, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Bye!")


if __name__ == "__main__":
    main()
