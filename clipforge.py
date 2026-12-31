#!/usr/bin/env python3
"""
ClipForge 2 — free AI clip maker with an AI brain (Gemini / OpenRouter /
Grok / NVIDIA — all have free tiers).

Menu flow:  paste link  →  how many clips  →  mood (funny/aggressive/sad/
exciting/auto)  →  AI scans the whole video  →  you pick clips  →  it makes
them in Instagram 9:16 with word-highlighted captions. No watermark, $0.

  ./run.sh                # menu mode
  .venv/bin/python clipforge.py <URL> --mood funny --count 3   # CLI mode
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import html
import math
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
DOWNLOADS = HERE / "downloads"
CLIPS = HERE / "clips"
CACHE = HERE / "cache"
SOURCES = HERE / "sources"
HISTORY = HERE / "history"
TMP_JOBS = HERE / "tmp_jobs"

# HTML escape helper (kept for compatibility, not used for subtitles)
esc = html.escape

# ASS subtitle escape: only escape chars that break ASS formatting (\ { } newline)
# Do NOT use html.escape — it turns apostrophes into &#X27; which shows as literal code in videos.
def ass_esc(text):
    """Escape text for ASS subtitles without HTML-encoding apostrophes/quotes."""
    s = str(text)
    s = s.replace("\\", "\\\\")
    s = s.replace("{", "\\{")
    s = s.replace("}", "\\}")
    s = s.replace("\n", "\\N")
    return s

# ASS subtitle color override tags (BGR format)
YEL = "\\c&H00FFFF&"   # yellow highlight for the active word
WHT = "\\c&HFFFFFF&"   # white (reset to default)
SETTINGS = HERE / "settings.json"

FREE_MODELS = {
    "openrouter": ["openrouter/free"],  # resolved dynamically to verified $0/:free models only
    "groq": ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b", "allam-2-7b"],
    "gemini": ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
    "nvidia": ["nvidia/nemotron-3.5-lightning-30b-a3b", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"],
    "grok": ["grok-3-mini"],
}
GROQ_STT_MODEL = "whisper-large-v3-turbo"
_KEY_COOLDOWN = {}   # (key_id, model_or_*) -> until_ts
_KEY_STATUS = {}     # key_id -> dict

# ---------------------------------------------------------------- lexicons
LAUGH = {"haha", "hahaha", "hahahaha", "ha", "haa", "lol", "lmao", "lmfao",
         "rofl", "hehe", "heh", "🤣", "😂", "xd"}
JOY = {"funny", "joke", "joking", "hilarious", "laugh", "laughing", "laughed",
       "comedy", "silly", "ridiculous", "bruh", "meme", "clown", "goofy"}
ANGRY = {"kill", "killed", "shut", "angry", "mad", "rage", "raging", "hate",
         "fight", "fighting", "punch", "punched", "destroy", "destroyed",
         "screw", "damn", "idiot", "stupid", "dumb", "trash", "garbage",
         "annoying", "furious", "smash", "wreck", "ruined"}
SWEARS = {"fuck", "fucking", "fucked", "shit", "bitch", "bastard", "asshole",
          "dick", "crap", "piss", "goddamn", "motherfucker"}
SAD = {"sad", "sadly", "cry", "cried", "crying", "cries", "tears", "tear",
       "miss", "missed", "missing", "lost", "loss", "died", "death", "dead",
       "passed", "gone", "hurt", "hurting", "pain", "painful", "lonely",
       "alone", "broke", "broken", "sorry", "goodbye", "regret",
       "worst", "failed", "failure", "tired", "empty", "hopeless", "wish"}
EXCITE = {"wow", "insane", "crazy", "unbelievable", "amazing", "incredible",
          "omg", "way", "let's", "lets", "yolo", "huge", "massive",
          "biggest", "ever", "holy", "sick", "wild", "legendary",
          "record", "won", "win", "winner", "champion", "finally", "look"}
HOOK = {"so", "you", "this", "why", "how", "what", "when", "imagine",
        "listen", "okay", "ok", "believe", "truth", "story", "happened"}
STOPWORDS = set("a an the and or but if then than that this these those is "
                "are was were be been being to of in on at for with from by "
                "as it its i me my we our you your he she they them his her "
                "their not no do does did doing have has had having will "
                "would can could should just so very really like get got go "
                "going know think about what when where who how why all more "
                "most some there here now new one two also because while "
                "yeah yes okay ok oh going gone really".split())
MOODS = {"1": ("auto", "the most viral-worthy, engaging, attention-grabbing moments"),
         "2": ("funny", "genuinely FUNNY, laugh-out-loud, hilarious moments"),
         "3": ("aggressive", "the most AGGRESSIVE, intense, raging, hype "
                              "moments (roasts, rage, drama, fights)"),
         "4": ("sad", "emotional, SAD, heartbreaking, tear-jerking moments"),
         "5": ("exciting", "high-energy, EXCITING, hype, jaw-dropping moments")}
MOODDESC = {"auto": MOODS["1"][1], "funny": MOODS["2"][1],
            "aggressive": MOODS["3"][1], "sad": MOODS["4"][1],
            "exciting": MOODS["5"][1]}
PROVIDERS = {"1": ("gemini", "Google Gemini (free key: aistudio.google.com/apikey)"),
             "2": ("openrouter", "OpenRouter (free key: openrouter.ai/keys — "
                                 "uses the free models like Gemma/DeepSeek)"),
             "3": ("grok", "Grok / xAI (free credits: console.x.ai)"),
             "4": ("nvidia", "NVIDIA NIM (free credits: build.nvidia.com)")}


def log(m):
    print(m, flush=True)


def hms(sec):
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def run_quiet(cmd):
    return subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL)


# ================================================================ settings
def _default_keys():
    # Default key configurations (keys loaded from settings.json / env).
    # User adds/edits keys in the UI — no hardcoded secrets in source.
    return [
        {"id":"or1","provider":"openrouter","label":"OpenRouter #1 (free tier)","key":"","model":"auto"},
        {"id":"or2","provider":"openrouter","label":"OpenRouter #2 ($100 credit, FREE models only)","key":"","model":"auto"},
        {"id":"nv1","provider":"nvidia","label":"NVIDIA Build","key":"","model":"auto"},
        {"id":"groq1","provider":"groq","label":"Groq (fast + Whisper STT)","key":"","model":"auto"},
        {"id":"gm1","provider":"gemini","label":"Gemini AI Studio (free)","key":"","model":"auto"},
    ]

def mask_key(key):
    key = str(key or "")
    if len(key) <= 8: return "••••"
    return "••••••••" + key[-4:]

def _key_on_cooldown(key_id, model="*"):
    now = time.time()
    for k,v in list(_KEY_COOLDOWN.items()):
        if v <= now: _KEY_COOLDOWN.pop(k, None)
    if _KEY_COOLDOWN.get((key_id, "*"), 0) > now: return True
    if model != "*" and _KEY_COOLDOWN.get((key_id, model), 0) > now: return True
    return False

def _set_key_cooldown(key_id, model, seconds):
    _KEY_COOLDOWN[(key_id, model)] = time.time() + max(1, seconds)

def _normalize_cfg(cfg):
    cfg = dict(cfg or {})
    keys = cfg.get("keys")
    if not isinstance(keys, list) or not keys:
        keys = _default_keys()
        lk = (cfg.get("api_key") or "").strip()
        lp = (cfg.get("provider") or "openrouter").strip() or "openrouter"
        lm = (cfg.get("model") or "auto").strip() or "auto"
        if lk and not any(k.get("key")==lk for k in keys):
            keys.insert(0, {"id":"legacy","provider":lp,"label":"Imported key","key":lk,"model":lm})
        cfg["keys"] = keys
    norm = []
    seen = set()
    for i, k in enumerate(keys):
        if not isinstance(k, dict): continue
        kk = dict(k)
        kk["id"] = str(kk.get("id") or f"k{i+1}")
        if kk["id"] in seen: kk["id"] = kk["id"] + str(i+1)
        seen.add(kk["id"])
        kk["provider"] = str(kk.get("provider") or "openrouter").lower().strip()
        if kk["provider"] == "grok" and str(kk.get("key","")).startswith("gsk_"):
            kk["provider"] = "groq"
        kk["label"] = str(kk.get("label") or kk["provider"])
        kk["key"] = str(kk.get("key") or "").strip()
        kk["model"] = str(kk.get("model") or "auto").strip() or "auto"
        norm.append(kk)
    cfg["keys"] = norm
    cfg.setdefault("active_key_id", "auto")
    cfg.setdefault("multi_key_parallel", True)
    cfg.setdefault("ai_enabled", True)
    cfg.setdefault("transcribe_engine", "auto")  # auto|groq|local
    cfg.setdefault("quality", "original")         # original|1080|720
    cfg.setdefault("caption_style", "yellow-pop")
    sync_legacy_cfg(cfg)
    return cfg

def sync_legacy_cfg(cfg):
    if not cfg.get("ai_enabled", True):
        cfg["provider"] = None
        return cfg
    ak = cfg.get("active_key_id", "auto")
    keys = [k for k in cfg.get("keys", []) if k.get("key")]
    chosen = None
    if ak == "auto":
        chosen = next((k for k in keys if not _key_on_cooldown(k.get("id"), "*")), keys[0] if keys else None)
    else:
        chosen = next((k for k in keys if k.get("id") == ak), None) or (keys[0] if keys else None)
    if chosen:
        cfg["provider"] = chosen.get("provider")
        cfg["api_key"] = chosen.get("key")
        cfg["model"] = chosen.get("model") or "auto"
    else:
        cfg["provider"] = None
    return cfg

def load_cfg():
    cfg = {}
    if SETTINGS.exists():
        try: cfg = json.loads(SETTINGS.read_text())
        except Exception: cfg = {}
    return _normalize_cfg(cfg)

def save_cfg(cfg):
    cfg = _normalize_cfg(cfg)
    tmp = SETTINGS.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    os.replace(str(tmp), str(SETTINGS))
    try: os.chmod(str(SETTINGS), 0o600)
    except Exception: pass
    return cfg

def ai_enabled(cfg=None):
    cfg = cfg or load_cfg()
    if not cfg.get("ai_enabled", True): return False
    keys = [k for k in cfg.get("keys", []) if k.get("key")]
    if not keys: return False
    ak = cfg.get("active_key_id", "auto")
    if ak == "auto": return True
    return any(k.get("id") == ak for k in keys)

def active_keys(cfg=None, include_cooldown=False):
    cfg = cfg or load_cfg()
    keys = [k for k in cfg.get("keys", []) if k.get("key")]
    ak = cfg.get("active_key_id", "auto")
    if ak != "auto":
        ordered = [k for k in keys if k.get("id") == ak] + [k for k in keys if k.get("id") != ak]
    else:
        # Auto mode: hit fastest reliable free providers first (Groq, Gemini, NVIDIA), OpenRouter free after
        prio = {"groq": 0, "gemini": 1, "nvidia": 2, "grok": 2, "openrouter": 3}
        ordered = sorted(keys, key=lambda k: prio.get(k.get("provider"), 4))
    if include_cooldown: return ordered
    hot = [k for k in ordered if not _key_on_cooldown(k.get("id"), "*")]
    cold = [k for k in ordered if _key_on_cooldown(k.get("id"), "*")]
    return hot + cold


# ================================================================ AI brain
UA_CHROME = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

def http_json(url, data=None, headers=None, timeout=90):
    h = {"User-Agent": UA_CHROME, "Accept": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


OR_PREF_MODELS = [
    "particle-ai/particle-1:free",                 # fast, non-reasoning, clean JSON
    "google/gemma-4-26b-a4b-it:free",              # non-reasoning, strong JSON
    "google/gemma-4-31b-it:free",                  # non-reasoning
    "nvidia/nemotron-3.5-lightning:free",          # backups below
    "nvidia/nemotron-3.5-super-vl:free",
]
_OR_CACHE = {"t": 0.0, "ids": []}
_OR_PARAMS = {}  # model id -> set(supported_parameters) from live API


def or_free_candidates(key=None):
    """Live list of usable $0 text models on OpenRouter, best/fastest first."""
    now = time.time()
    if _OR_CACHE["ids"] and now - _OR_CACHE["t"] < 600:
        return list(_OR_CACHE["ids"])
    ids = []
    try:
        hdrs = {"Authorization": f"Bearer {key}"} if key else {}
        data = http_json("https://openrouter.ai/api/v1/models",
                         headers=hdrs, timeout=15)
        for m in data.get("data", []):
            mid = m.get("id") or ""
            try:
                pr = m.get("pricing") or {}
                zero_cost = (float(pr.get("prompt", 1)) == 0
                             and float(pr.get("completion", 1)) == 0)
            except Exception:
                zero_cost = False
            if not (zero_cost and (mid.endswith(":free") or mid == "openrouter/free")):
                continue
            arch = m.get("architecture") or {}
            outs = arch.get("output_modalities") or ["text"]
            if "text" not in outs:
                continue
            low = mid.lower()
            if any(bad in low for bad in ("toolcall", "lyria", "embed", "audio",
                                         "image", "music", "guard", "ultra-550b")):
                continue
            _OR_PARAMS[mid] = set(m.get("supported_parameters") or [])
            ids.append(mid)
    except Exception:
        pass
    ordered = [m for m in OR_PREF_MODELS if m in ids]
    ordered += [m for m in ids if m not in ordered and m != "openrouter/free"]
    ordered += [m for m in OR_PREF_MODELS if m not in ordered]
    if "openrouter/free" not in ordered:
        ordered.append("openrouter/free")
    if ordered:
        _OR_CACHE["t"], _OR_CACHE["ids"] = now, ordered
    return ordered or list(OR_PREF_MODELS)


def is_reasoning_model(model):
    if model in _OR_PARAMS:
        return "reasoning" in _OR_PARAMS[model]
    low = (model or "").lower()
    return any(k in low for k in ("reasoning", "nemotron", "glm", "qwen3",
                                  "lfm", "flint", "intellect", "deepseek-r",
                                  "thinking", "o1", "o3", "r1"))


def free_models_for(provider, key=None, live=False):
    provider = (provider or "").lower()
    if provider == "openrouter":
        try:
            cands = or_free_candidates(key)
            if cands: return cands[:12]
        except Exception:
            pass
        return ["openrouter/free"]
    if provider == "groq":
        base = list(FREE_MODELS["groq"])
        if live and key:
            try:
                data = http_json("https://api.groq.com/openai/v1/models", headers={"Authorization": f"Bearer {key}"}, timeout=15)
                ids = []
                for m in data.get("data", []):
                    mid = m.get("id","")
                    low = mid.lower()
                    if not mid: continue
                    if any(b in low for b in ("whisper", "guard", "safeguard", "orpheus", "embed", "tool-use", "safety", "prompt-guard")): continue
                    ids.append(mid)
                # prefer known-good order
                ordered = [m for m in base if m in ids] + [m for m in ids if m not in base]
                return ordered[:12] or base
            except Exception:
                return base
        return base
    if provider == "gemini":
        base = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
        if live and key:
            try:
                data = http_json("https://generativelanguage.googleapis.com/v1beta/models", headers={"x-goog-api-key": key}, timeout=15)
                names=[]
                for m in data.get("models", []):
                    name = (m.get("name","").split("/")[-1])
                    methods = m.get("supportedGenerationMethods", [])
                    low=name.lower()
                    if "generateContent" not in methods: continue
                    if "flash" not in low: continue
                    if any(b in low for b in ("embedding","aqa","imagen","veo","tts","audio","image")): continue
                    if "2.5" in low: continue # known 404 for this key/project in practice; avoid
                    names.append(name)
                ordered = [m for m in base if m in names] + [m for m in names if m not in base]
                return ordered[:12] or base
            except Exception:
                return base
        return base
    if provider == "nvidia":
        base = list(FREE_MODELS["nvidia"])
        if live and key:
            try:
                data = http_json("https://integrate.api.nvidia.com/v1/models", headers={"Authorization": f"Bearer {key}"}, timeout=15)
                ids=[]
                for m in data.get("data", []):
                    mid=m.get("id",""); low=mid.lower()
                    if not mid: continue
                    if any(b in low for b in ("embed","nvclip","guard","safety","rerank","tts","asr","whisper","transcribe","image","bolt","reward","ocr","vision-language")): continue
                    ids.append(mid)
                ordered=[m for m in base if m in ids] + [m for m in ids if m not in base]
                return ordered[:12] or base
            except Exception:
                return base
        return base
    if provider == "grok":
        return ["grok-3-mini", "grok-4-fast-non-reasoning", "grok-3-fast"]
    return ["auto"]

def is_free_openrouter_model(model):
    m = str(model or "")
    return m == "openrouter/free" or m.endswith(":free")


def resolve_model(cfg):
    """Resolve 'auto' model names for providers; enforce $0-only on OpenRouter."""
    prov = (cfg.get("provider") or "openrouter").lower()
    model = (cfg.get("model") or "auto").strip() or "auto"
    if prov == "openrouter":
        if model == "auto" or not is_free_openrouter_model(model):
            cands = free_models_for("openrouter", cfg.get("api_key"), live=False)
            return cands[0] if cands else "openrouter/free"
        return model
    if model != "auto":
        return model
    cands = free_models_for(prov, cfg.get("api_key"), live=False)
    return cands[0] if cands else "auto"


def _chat_once_text(prov, key, model, prompt, max_tokens=3000, timeout=40, want_json=False):
    """Single LLM call to one concrete model. Raises on error/empty reply."""
    prov = (prov or '').lower()
    if prov == "gemini":
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
               f"{model}:generateContent")
        gen = {"temperature": 0.25, "maxOutputTokens": max_tokens}
        # IMPORTANT: do NOT send thinkingConfig for gemini-3.5-flash-lite (400)
        body = {"contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": gen}
        out = http_json(url, data=json.dumps(body).encode(), timeout=timeout,
                        headers={"Content-Type": "application/json",
                                 "x-goog-api-key": key,
                                 "User-Agent": UA_CHROME})
        parts = (out.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        txt = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    else:
        base = {"openrouter": "https://openrouter.ai/api/v1",
                "grok": "https://api.x.ai/v1",
                "groq": "https://api.groq.com/openai/v1",
                "nvidia": "https://integrate.api.nvidia.com/v1"}[prov]
        body = {"model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.25, "max_tokens": max_tokens}
        if prov in ("groq",) and want_json:
            body["response_format"] = {"type": "json_object"}
        hdrs = {"Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
                "User-Agent": UA_CHROME}
        if prov == "nvidia":
            hdrs["Accept"] = "application/json"
            # avoid reasoning dumps / empty content
            body["chat_template_kwargs"] = {"enable_thinking": False}
            body["max_tokens"] = max(max_tokens, 700)
        if prov == "openrouter":
            hdrs["HTTP-Referer"] = "http://localhost:8765"
            hdrs["X-Title"] = "ClipForge"
            body["provider"] = {"sort": "latency", "allow_fallbacks": True}
            # never send paid-only settings; reasoning off by default
        def _post(body_obj):
            return http_json(f"{base}/chat/completions",
                            data=json.dumps(body_obj).encode(), headers=hdrs,
                            timeout=timeout)
        try:
            out = _post(body)
        except urllib.error.HTTPError as e:
            # Never retry same key/model on 401/403/429/5xx — fail over immediately to next key/provider!
            if e.code not in (400, 404, 422):
                raise
            raw = e.read().decode("utf-8", "replace") if hasattr(e, 'read') else ''
            body2 = dict(body)
            changed = False
            if "chat_template_kwargs" in body2:
                body2.pop("chat_template_kwargs", None); changed=True
            if "response_format" in body2:
                body2.pop("response_format", None); changed=True
            if "provider" in body2 and "provider" in raw:
                body2.pop("provider", None); changed=True
            if changed:
                out = _post(body2)
            else:
                raise
        msg = ((out.get("choices") or [{}])[0].get("message") or {})
        txt = (msg.get("content") or "").strip()
        # some providers put text in reasoning fields when content empty; avoid
        if not txt and isinstance(msg.get("reasoning_content"), str):
            # try to salvage JSON block from reasoning_content
            txt = msg.get("reasoning_content","").strip()
    if not txt:
        raise RuntimeError("empty reply (model used all tokens thinking)")
    return txt


def parse_json_any(text):
    """Parse the first complete JSON array OR object out of an LLM reply."""
    if not text:
        return None
    t = str(text).strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.I)
    t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except Exception:
        pass
    # candidate opening brackets in left-to-right order
    positions = sorted(
        [m.start() for m in re.finditer(r"[\[{]", t)]
    )
    pairs = {"{": "}", "[": "]"}
    for i in positions[:400]:
        open_c = t[i]
        close_c = pairs[open_c]
        depth = 0
        in_str = False
        esc = False
        for j in range(i, min(len(t), i + 400000)):
            ch = t[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == open_c:
                    depth += 1
                elif ch == close_c:
                    depth -= 1
                    if depth == 0:
                        chunk = t[i:j + 1]
                        try:
                            return json.loads(chunk)
                        except Exception:
                            break
    return None


def _key_model_candidates(key_entry, cfg=None):
    prov = (key_entry.get("provider") or "openrouter").lower()
    model = (key_entry.get("model") or "auto").strip() or "auto"
    key = key_entry.get("key")
    if model != "auto":
        # enforce OpenRouter free-only
        if prov == "openrouter" and not is_free_openrouter_model(model):
            return free_models_for(prov, key, live=False)[:4]
        return [model] + [m for m in free_models_for(prov, key, live=False) if m != model][:2]
    return free_models_for(prov, key, live=False)[:3]


def llm_call(prompt, cfg, max_tokens=3400, timeout=25, want_json=False,
             max_fallbacks=12, overall_timeout=None):
    """Try configured key(s) then fail over across all saved free-model keys.

    - active_key_id != 'auto' => selected key tried first, but others still used as failover.
    - OpenRouter is restricted to :free/$0 candidates by model picker.
    - Per-key/model cooldown on 429/quota; per-key cooldown on 401/403.
    """
    cfg = _normalize_cfg(cfg or load_cfg())
    if not ai_enabled(cfg):
        return None
    keys = active_keys(cfg, include_cooldown=False)
    if not keys:
        keys = active_keys(cfg, include_cooldown=True)
    if not keys:
        return None
    # SPEED_PATCH_V1: hard overall wall-clock budget so AI never stalls a job
    deadline = time.time() + (float(overall_timeout) if overall_timeout else max(float(timeout) + 8.0, 30.0))

    def ok_answer(txt):
        if not txt: return False
        return (parse_json_any(txt) is not None) if want_json else True

    attempts = 0
    last_err = None
    # Build ordered attempts: round-robin one model per key first for speed/failover
    plan = []  # (key_entry, model)
    per_key = {}
    for k in keys:
        per_key[k["id"]] = _key_model_candidates(k, cfg)
    # interleave
    max_depth = max((len(v) for v in per_key.values()), default=0)
    for depth in range(max_depth):
        for k in keys:
            models = per_key.get(k["id"], [])
            if depth < len(models):
                plan.append((k, models[depth]))
    # de-dup while preserving order
    seen=set(); plan2=[]
    for k,m in plan:
        sig=(k.get("id"),m)
        if sig in seen: continue
        seen.add(sig); plan2.append((k,m))
    plan = plan2[:max_fallbacks]

    for k, model in plan:
        rem = deadline - time.time()
        if rem < 1.5:
            break
        kid = k.get("id"); prov=k.get("provider"); key=k.get("key")
        if not key: continue
        if _key_on_cooldown(kid, model) or _key_on_cooldown(kid, "*"):
            continue
        attempts += 1
        t0 = time.time()
        try:
            txt = _chat_once_text(prov, key, model, prompt, max_tokens=max_tokens, timeout=min(timeout, max(3.0, rem)), want_json=want_json)
            if ok_answer(txt):
                _KEY_STATUS[kid] = {"ok": True, "provider": prov, "model": model, "last_ok": time.time(), "latency": round(time.time()-t0,2)}
                log(f"🤖 AI answered via {prov} {model} ({mask_key(key)})")
                return txt
            last_err = f"unreadable/empty answer from {model}"
            _KEY_STATUS[kid] = {"ok": False, "provider": prov, "model": model, "last_err": last_err, "last_fail": time.time()}
            continue
        except urllib.error.HTTPError as e:
            body = ""
            try: body = e.read().decode("utf-8", "replace")[:300]
            except Exception: pass
            last_err = f"HTTP {e.code} {body[:120]}".replace(str(key), mask_key(key))
            log(f"⚠️  AI key {prov} {mask_key(key)} model {model} failed ({last_err[:80]}) — switching key…")
            _KEY_STATUS[kid] = {"ok": False, "provider": prov, "model": model, "last_err": last_err, "last_fail": time.time(), "code": e.code}
            if e.code == 429 and prov == "openrouter":
                # OpenRouter free daily quota is shared across all :free models
                _set_key_cooldown(kid, "*", 600)
                continue
            if e.code in (429, 402, 503):
                _set_key_cooldown(kid, model, 90)
                continue
            if e.code in (401, 403):
                _set_key_cooldown(kid, "*", 600)
                continue
            if e.code in (400, 404, 410):
                # model unavailable for this key/provider; try next model
                continue
            continue
        except Exception as e:
            last_err = str(e)[:160].replace(str(key), mask_key(key))
            log(f"⚠️  AI key {prov} {mask_key(key)} model {model} hiccup ({last_err[:80]}) — switching key…")
            _KEY_STATUS[kid] = {"ok": False, "provider": prov, "model": model, "last_err": last_err, "last_fail": time.time()}
            continue
    if last_err:
        log(f"⚠️  AI unavailable after failover ({last_err}) — built-in engine takes over.")
    return None


def parallel_llm_tasks(prompts, cfg, max_tokens=900, timeout=20, want_json=True, overall_timeout=None):
    """Run independent LLM prompts in parallel across keys (best effort)."""
    cfg = _normalize_cfg(cfg or load_cfg())
    if not ai_enabled(cfg) or not cfg.get("multi_key_parallel", True) or len(prompts) <= 1:
        return [llm_call(p, cfg, max_tokens=max_tokens, timeout=timeout, want_json=want_json,
                         overall_timeout=overall_timeout) for p in prompts]
    keys = active_keys(cfg, include_cooldown=True)
    hot = [k for k in keys if not _key_on_cooldown(k.get("id"), "*")]
    pool = hot or keys
    if not pool:
        return [llm_call(p, cfg, max_tokens=max_tokens, timeout=timeout, want_json=want_json) for p in prompts]
    ak = cfg.get("active_key_id", "auto")
    results = [None] * len(prompts)
    eff_timeout = min(timeout, 20)
    eff_overall = float(overall_timeout) if overall_timeout else (eff_timeout + 8.0)

    def run_one(i, prompt):
        local = dict(cfg)
        if ak == "auto":
            # Spread tasks across distinct non-cooled keys so every provider works in parallel
            start_k = pool[i % len(pool)]
            local["active_key_id"] = start_k.get("id")
        else:
            # User explicitly selected one key: use it first on all parallel workers
            local["active_key_id"] = ak
        try:
            return i, llm_call(prompt, local, max_tokens=max_tokens, timeout=eff_timeout,
                               want_json=want_json, max_fallbacks=4, overall_timeout=eff_overall)
        except Exception:
            return i, None

    max_workers = min(5, len(prompts))
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(run_one, i, p) for i, p in enumerate(prompts)]
        for fut in as_completed(futs):
            try:
                i, val = fut.result()
                results[i] = val
            except Exception:
                pass
    return results

def parse_json_block(text):
    """Extract the first JSON array from an LLM answer."""
    t = text or ""
    try:
        i, j = t.find("["), t.rfind("]")
        if i == -1 or j <= i:
            return None
        return json.loads(t[i:j + 1])
    except Exception:
        return None


# ================================================================ download
_META_CACHE = {}


class _QuietYDLLogger:
    def __init__(self):
        self.errors = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        self.errors.append(str(msg))


def _flatpak_brave_root():
    return Path.home() / ".var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser"


def _cookie_tuple(browser):
    if not browser:
        return None
    b = browser.lower().strip()
    if b == "brave":
        default_db = Path.home() / ".config/BraveSoftware/Brave-Browser/Default/Cookies"
        flat = _flatpak_brave_root()
        if not default_db.exists() and flat.exists():
            return ("brave", str(flat))
    return (b,)


def _installed_cookie_browsers():
    home = Path.home()
    found = []
    if list((home / ".mozilla/firefox").glob("*/cookies.sqlite")):
        found.append("firefox")
    if _flatpak_brave_root().exists() or (home / ".config/BraveSoftware/Brave-Browser").exists():
        found.append("brave")
    for name, rel in (("chrome", ".config/google-chrome"),
                      ("chromium", ".config/chromium"),
                      ("edge", ".config/microsoft-edge")):
        if (home / rel).exists():
            found.append(name)
    return found


def _cookie_hint(cookies_browser=None):
    found = _installed_cookie_browsers()
    tip = "💡 For 'sign in' / bot-check errors, retry with browser cookies"
    if found:
        tip += f" — detected on this PC: {', '.join(found)} (options → cookies)."
    else:
        tip += " (options → cookies)."
    if cookies_browser == "chrome" and "chrome" not in found:
        tip += (" Chrome is not installed on this PC — pick 'firefox' or 'brave' instead.")
    return tip


def _ydl_opts(cookies_browser=None, extra=None):
    opts = {"noplaylist": True, "quiet": True, "no_warnings": True,
            "logger": _QuietYDLLogger(), "socket_timeout": 20,
            "retries": 3, "fragment_retries": 3}
    ct = _cookie_tuple(cookies_browser)
    if ct:
        opts["cookiesfrombrowser"] = ct
    if extra:
        opts.update(extra)
    return opts


def fetch_meta(url, cookies_browser=None):
    import yt_dlp
    key = (url, cookies_browser or "")
    hit = _META_CACHE.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    logger = _QuietYDLLogger()
    try:
        with yt_dlp.YoutubeDL(_ydl_opts(cookies_browser, {"logger": logger})) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        tail = (logger.errors[-1] if logger.errors else str(e))[:400]
        raise SystemExit(f"\n❌ Could not read video info.\n{tail}\n\n"
                         + _cookie_hint(cookies_browser))
    if not info or not (info.get("title") or info.get("duration")):
        # URL might point to a playlist/channel — grab first video only
        raise SystemExit("❌ That link doesn't look like a single video. "
                         "Please paste a direct YouTube video link.")
    _META_CACHE[key] = (time.time(), info)
    if len(_META_CACHE) > 4:
        _META_CACHE.pop(next(iter(_META_CACHE)), None)
    return info


def normalize_video_id(url_or_path):
    s = str(url_or_path or "").strip()
    if not s: return "video"
    # local path
    p = Path(s)
    if p.exists():
        # stable-ish id for local files
        st = p.stat()
        return "local_" + hashlib.sha1(f"{p.resolve()}|{st.st_size}".encode()).hexdigest()[:12]
    m = re.search(r'(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})', s)
    if m: return m.group(1)
    m = re.search(r'([A-Za-z0-9_-]{11})', s)
    if m and ('youtube' in s or 'youtu.be' in s): return m.group(1)
    return "vid_" + hashlib.sha1(s.encode()).hexdigest()[:12]


def source_cache_dir(video_id):
    d = SOURCES / str(video_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _quality_selector(quality="original"):
    q = str(quality or "original").lower()
    if q in ("720", "720p"):
        return ("bv*[height<=720][protocol^=http]+ba[protocol^=http]/b[height<=720][protocol^=http]", "720")
    if q in ("1080", "1080p"):
        return ("bv*[height<=1080][protocol^=http]+ba[protocol^=http]/b[height<=1080][protocol^=http]", "1080")
    # original/best
    return ("bv*[protocol^=http]+ba[protocol^=http]/b[protocol^=http]", "original")


_DL_LOCKS = {}
_DL_LOCKS_GUARD = threading.Lock()


def _dl_lock_for(key):
    with _DL_LOCKS_GUARD:
        return _DL_LOCKS.setdefault(key, threading.Lock())


def download_video(url, cookies_browser=None, progress_cb=None, height=720, quality=None, out_dir=None):
    """Download source video with per-(video, quality) lock so parallel prefetch never double-downloads."""
    if quality is None:
        quality = "720" if int(height or 720) <= 720 else ("1080" if int(height) <= 1080 else "original")
    _, qlabel = _quality_selector(quality)
    vid = normalize_video_id(url)
    with _dl_lock_for((vid, qlabel)):
        return _download_video_impl(url, cookies_browser=cookies_browser, progress_cb=progress_cb,
                                    height=height, quality=quality, out_dir=out_dir)


def find_cached_source(vid, quality="original"):
    """Return cached video Path matching requested quality tier, or None."""
    cdir = SOURCES / str(vid)
    if not vid or not cdir.exists():
        return None
    qtry = str(quality or "original").lower()
    order = {
        "original": ["original.mp4", "original.mkv", "original.webm"],
        "1080": ["1080.mp4", "original.mp4", "1080.mkv"],
        "720": ["720.mp4", "1080.mp4", "original.mp4", "source.mp4"],
    }.get(qtry, ["original.mp4"])
    if qtry in ("720", "720p"):
        order = ["720.mp4", "1080.mp4", "original.mp4", "source.mp4"]
    elif qtry in ("1080", "1080p"):
        order = ["1080.mp4", "original.mp4"]
    else:
        order = ["original.mp4"]
    for name in order:
        p = cdir / name
        if p.exists() and p.stat().st_size > 1024 * 1024:
            return p
    return None


def download_audio(url, cookies_browser=None, out_dir=None, progress_cb=None):
    """Download ONLY the small audio stream fast (for cloud transcription). Cached per video."""
    import yt_dlp
    vid = normalize_video_id(url)
    cache_dir = Path(out_dir) if out_dir else source_cache_dir(vid)
    cache_dir.mkdir(parents=True, exist_ok=True)
    with _dl_lock_for((vid, "audio")):
        for ext in ("m4a", "mp3", "webm", "opus", "ogg"):
            p = cache_dir / f"audio_dl.{ext}"
            if p.exists() and p.stat().st_size > 50 * 1024:
                log(f"♻️  Reusing cached audio stream ({p.stat().st_size/1048576:.1f} MB)")
                return p
        logger = _QuietYDLLogger()
        last_bucket = [-10]

        def hook(d):
            if d.get("status") == "downloading":
                dl = d.get("downloaded_bytes") or 0
                tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                pct = min(100.0, (100.0 * dl / tot) if tot else 0.0)
                spd = d.get("speed") or 0
                eta = d.get("eta")
                line = (f"audio {pct:.0f}% ({dl/1048576:.1f}/{tot/1048576:.1f} MB)" if tot
                        else f"audio {dl/1048576:.1f} MB")
                if progress_cb and (int(pct) // 4 != last_bucket[0] // 4):
                    last_bucket[0] = int(pct)
                    try:
                        progress_cb({"pct": pct, "line": line, "downloaded_bytes": dl, "total_bytes": tot,
                                     "speed": spd, "eta": eta})
                    except TypeError:
                        progress_cb(pct, line)

        outtmpl = str(cache_dir / "audio_dl.%(ext)s")
        for part in cache_dir.glob("audio_dl.*.part"):
            try:
                part.unlink()
            except Exception:
                pass
        base_opts = {
            "format": "ba[protocol^=http][ext=m4a]/ba[protocol^=http]/b[protocol^=http]",
            "format_sort": ["abr"],
            "outtmpl": outtmpl,
            "overwrites": True,
            "noplaylist": True,
            "concurrent_fragment_downloads": 4,
            "progress_hooks": [hook],
        }
        strategies = [(cookies_browser, {})] if cookies_browser else [(None, {}), ("firefox", {})]
        errors = []
        for cb, extra in strategies:
            try:
                opts = _ydl_opts(cb, {**base_opts, **extra, "logger": logger})
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                for ext in ("m4a", "mp3", "webm", "opus", "ogg"):
                    p = cache_dir / f"audio_dl.{ext}"
                    if p.exists() and p.stat().st_size > 50 * 1024:
                        log(f"🎧 Audio track ready in seconds ({p.stat().st_size/1048576:.1f} MB) — no full video needed to start AI!")
                        return p
                rds = (info or {}).get("requested_downloads") or []
                for rd in rds:
                    fp = rd.get("filepath")
                    if fp and Path(fp).exists():
                        return Path(fp)
            except Exception as e:
                msg = (logger.errors[-1] if logger.errors else str(e))[:260]
                errors.append(msg)
        raise RuntimeError("Could not download audio track: " + (errors[-1] if errors else "unknown"))


def download_segment(url, start, end, quality="original", out_dir=None, cookies_browser=None):
    """Download ONLY the [start,end] time range — NOT the whole video.

    This is what makes long videos fast: instead of pulling a 4 GB source, we fetch
    just the few seconds the user picked. Cached per (video, start, end) on disk.
    Returns the local Path to the downloaded segment.
    """
    import yt_dlp
    vid = normalize_video_id(url)
    cache_dir = Path(out_dir) if out_dir else source_cache_dir(vid)
    cache_dir.mkdir(parents=True, exist_ok=True)
    start = max(0.0, float(start))
    end = max(start + 1.0, float(end))
    key = f"seg_{int(round(start))}_{int(round(end))}"
    with _dl_lock_for((vid, key)):
        for ext in ("mp4", "mkv", "webm", "mov"):
            p = cache_dir / f"{key}.{ext}"
            if p.exists() and p.stat().st_size > 1000:
                log(f"♻️  Reusing cached segment {key} ({p.stat().st_size/1048576:.1f} MB)")
                return p
        fmt, qlabel = _quality_selector(quality)
        outtmpl = str(cache_dir / f"{key}.%(ext)s")
        logger = _QuietYDLLogger()
        base_opts = {
            "format": fmt,
            "format_sort": ["res", "fps", "vcodec:h264", "channels", "br"],
            "merge_output_format": "mp4",
            "download_sections": f"*{start:.2f}-{end:.2f}",
            "outtmpl": outtmpl,
            "overwrites": True,
            "noplaylist": True,
            "concurrent_fragment_downloads": 4,
        }
        strategies = [(cookies_browser, {})] if cookies_browser else [(None, {}), ("firefox", {})]
        errors = []
        for cb, extra in strategies:
            try:
                opts = _ydl_opts(cb, {**base_opts, **extra, "logger": logger})
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                for ext in ("mp4", "mkv", "webm", "mov"):
                    p = cache_dir / f"{key}.{ext}"
                    if p.exists() and p.stat().st_size > 1000:
                        mb = p.stat().st_size / 1048576
                        log(f"⬇️  Downloaded just your clip segment ({mb:.1f} MB) — not the whole video!")
                        return p
                rds = (info or {}).get("requested_downloads") or []
                for rd in rds:
                    fp = rd.get("filepath")
                    if fp and Path(fp).exists():
                        return Path(fp)
            except Exception as e:
                msg = (logger.errors[-1] if logger.errors else str(e))[:260]
                errors.append(msg)
        raise RuntimeError("Segment download failed: " + (errors[-1] if errors else "unknown"))


def _download_video_impl(url, cookies_browser=None, progress_cb=None, height=720, quality=None, out_dir=None):
    """Download source video. Caches per video ID+quality on project disk.

    quality: original|1080|720 (default original unless legacy height passed)
    Returns local Path.
    """
    import yt_dlp
    if quality is None:
        quality = "720" if int(height or 720) <= 720 else ("1080" if int(height) <= 1080 else "original")
    fmt, qlabel = _quality_selector(quality)
    vid = normalize_video_id(url)
    cache_dir = Path(out_dir) if out_dir else source_cache_dir(vid)
    cache_dir.mkdir(parents=True, exist_ok=True)
    # reuse existing cached file for this quality
    for ext in ("mp4","mkv","webm","m4v"):
        cand = cache_dir / f"{qlabel}.{ext}"
        if cand.exists() and cand.stat().st_size > 1024*1024:
            (cache_dir / "source_url.txt").write_text(url)
            log(f"♻️  Reusing cached {qlabel} source: {cand.name}")
            return cand
    # also accept legacy name
    legacy = cache_dir / "source.mp4"
    if legacy.exists() and legacy.stat().st_size > 1024*1024 and qlabel == "720":
        return legacy

    abort_err = []
    last_bucket = [-10]

    def emit(pct, line, extra=None):
        payload = {"pct": pct, "line": line}
        if extra: payload.update(extra)
        try:
            if progress_cb:
                try:
                    progress_cb(payload)
                except TypeError:
                    progress_cb(pct, line)
        except BaseException as e:
            abort_err.append(e); raise

    def hook(d):
        st = d.get("status")
        if st == "downloading":
            tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            dl = d.get("downloaded_bytes") or 0
            pct = min(100.0, (100.0 * dl / tot) if tot else 0.0)
            spd = d.get("speed") or 0
            eta = d.get("eta")
            spd_s = f"{spd / 1048576:.2f} MB/s" if spd > 1048576 else (f"{spd / 1024:.0f} KB/s" if spd > 0 else "")
            line = f"downloading {pct:.1f}% {f'({dl/1048576:.1f}/{tot/1048576:.1f} MB)' if tot else ''} {spd_s} {f'ETA {int(eta)}s' if eta else ''}".strip()
            if int(pct) // 5 != last_bucket[0] // 5 or (eta is not None and int(eta)%10==0):
                last_bucket[0] = int(pct)
            emit(pct, line, {"downloaded_bytes": dl, "total_bytes": tot, "speed": spd, "eta": eta, "quality": qlabel})
        elif st == "finished":
            emit(100.0, "merging downloaded streams…", {"downloaded_bytes": d.get("downloaded_bytes") or 0, "total_bytes": d.get("total_bytes") or d.get("downloaded_bytes") or 0, "speed": 0, "eta": 0, "quality": qlabel, "merging": True})

    # unique temp prefix in cache dir so old runs don't clash
    outtmpl = str(cache_dir / f"{qlabel}.%(ext)s")
    # clear partials for this quality only
    for part in cache_dir.glob(f"{qlabel}.*.part"):
        try: part.unlink()
        except Exception: pass

    ydl_opts_base = {
        "format": fmt,
        "format_sort": ["res", "fps", "vcodec:h264", "channels", "br"],
        "merge_output_format": "mp4",
        "outtmpl": outtmpl,
        "overwrites": True,
        "noplaylist": True,
        "concurrent_fragment_downloads": 4,
        "progress_hooks": [hook],
    }

    errors = []
    # cookie strategy: anonymous, then firefox; explicit cookies if requested and different
    strategies = [(cookies_browser, {} )]
    if not cookies_browser:
        strategies = [(None, {}), ("firefox", {})]
    # if explicit brave requested, honor it but it's last-resort
    tried = set()
    for cb, extra in strategies:
        key = (cb or "none")
        if key in tried: continue
        tried.add(key)
        try:
            opts = _ydl_opts(cb, {**ydl_opts_base, **extra})
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            if isinstance(info, dict) and info:
                _META_CACHE[(url, cb or "")] = (time.time(), info)
            # prefer requested_downloads filepath / actual merged output
            cand_path = None
            try:
                rds = info.get("requested_downloads") or []
                for rd in rds:
                    fp = rd.get("filepath")
                    if fp and Path(fp).exists():
                        cand_path = Path(fp)
            except Exception:
                cand_path = None
            if cand_path is None:
                # find newest matching quality file
                cands = [p for p in cache_dir.glob(f"{qlabel}.*") if p.suffix.lstrip('.') in ("mp4","mkv","webm","m4v") and p.exists()]
                if cands:
                    cand_path = sorted(cands, key=lambda p: p.stat().st_mtime, reverse=True)[0]
            if cand_path and cand_path.exists() and cand_path.stat().st_size > 0:
                (cache_dir / "source_url.txt").write_text(url)
                meta = {"video_id": vid, "url": url, "title": (info or {}).get("title"), "quality": qlabel, "file": cand_path.name}
                try: (cache_dir / "meta.json").write_text(json.dumps(meta, indent=2))
                except Exception: pass
                return cand_path
            errors.append(f"{cb or 'default'}: downloaded file missing")
        except Exception as e:
            if abort_err:
                raise abort_err[0]
            msg = str(e)[:350]
            errors.append(f"{cb or 'default'}: {msg}")
            low = msg.lower()
            # one more retry without cookies if SABR/format issue and we used cookies
            if cb and ("sabr" in low or "format" in low or "nsig" in low or "empty" in low):
                continue
            continue
    hint = _cookie_hint(cookies_browser)
    raise SystemExit("❌ Download failed.\n" + "\n".join(errors[-3:]) + (f"\n\n{hint}" if hint else ""))


def extract_wav(video, wav_path=None):
    wav = Path(wav_path) if wav_path else (Path(video).with_suffix(".wav"))
    wav.parent.mkdir(parents=True, exist_ok=True)
    run_quiet(["ffmpeg", "-y", "-i", str(video), "-vn", "-ac", "1", "-ar",
               "16000", "-acodec", "pcm_s16le", "-threads", "0", str(wav)])
    return wav


def energy_per_second(wav_path):
    import numpy as np
    out = []
    with wave.open(str(wav_path), "rb") as w:
        rate, total = w.getframerate(), w.getnframes()
        read = 0
        while read < total:
            raw = w.readframes(min(rate, total - read))
            if not raw:
                break
            a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            out.append(float(np.sqrt((a * a).mean())) if a.size else 0.0)
            read += a.size
    peak = max(out) if out else 1.0
    return [min(1.0, v / peak) if peak > 0 else 0.0 for v in out]


_WHISPER_CACHE = {}


def transcribe(wav_path, model_name, progress_cb=None):
    import numpy as np
    from faster_whisper import WhisperModel
    if model_name in _WHISPER_CACHE:
        model = _WHISPER_CACHE[model_name]
        log(f"🧠  AI ear '{model_name}' already loaded in memory — starting now!")
    else:
        _WHISPER_CACHE.clear()  # keep RAM low: never hold two models at once
        log(f"🧠  Loading AI ear '{model_name}'"
            " (first run downloads it once, then stays in memory)…")
        model = WhisperModel(model_name, device="cpu", compute_type="int8",
                             cpu_threads=4)
        _WHISPER_CACHE[model_name] = model
    log("🎧  AI scanning the WHOLE video — every word…")
    with wave.open(str(wav_path), "rb") as w:
        total_frames = w.getnframes()
        raw = w.readframes(total_frames)
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    dur_audio = total_frames / 16000.0
    segments, _ = model.transcribe(audio, word_timestamps=True,
                                   vad_filter=True, beam_size=1,
                                   condition_on_previous_text=False)
    words = []
    for seg in segments:
        if progress_cb:
            progress_cb(seg.end, dur_audio)
        for wd in (seg.words or []):
            t = wd.word.strip()
            if t:
                words.append({"s": wd.start, "e": wd.end, "t": t})
    if not words:
        raise SystemExit("❌ No speech found in this video.")
    log(f"   ✅ {len(words)} words transcribed")
    return words


# ============================================================ analysis
def window_score(words, energy, i0, i1, mood, start, end):
    toks = [w["t"].strip(".,!?;:()'\"").lower() for w in words[i0:i1]]
    n = len(toks)
    laugh = sum(1 for t in toks if t in LAUGH or
                (len(t) >= 4 and set(t) <= {"h", "a"}))
    joy = sum(1 for t in toks if t in JOY)
    swears = sum(1 for t in toks if t in SWEARS)
    angry = sum(1 for t in toks if t in ANGRY)
    sad = sum(1 for t in toks if t in SAD)
    exc = sum(1 for t in toks if t in EXCITE)
    hook = sum(1 for t in toks[:12] if t in HOOK)
    s0, s1 = int(max(0, start)), int(min(len(energy), end)) or int(start) + 1
    e = energy[s0:s1] or [0.0]
    e_mean, e_peak = sum(e) / len(e), max(e)
    rate = n / max(1.0, end - start)
    gaps = [words[i0 + k + 1]["s"] - words[i0 + k]["e"] for k in range(n - 1)]
    slow = max(0.0, 2.2 - rate)
    if mood == "funny":
        sc = 2.5 * laugh + 1.2 * joy + .5 * hook + .3 * e_peak - .6 * sad
    elif mood == "aggressive":
        sc = 1.6 * swears + 1.1 * angry + 2.2 * e_mean + 1.2 * e_peak \
             - .5 * sad - .4 * laugh
    elif mood == "sad":
        sc = 1.8 * sad + 1.0 * (1 - e_mean) + .8 * slow - .4 * laugh - .5 * swears
    elif mood == "exciting":
        sc = 1.2 * exc + 2.0 * e_mean + 1.0 * rate + .8 * laugh + .5 * hook
    else:  # auto
        sc = (1.4 * laugh + .9 * joy + .7 * exc + 1.2 * e_mean + .9 * e_peak
              + .4 * rate + .5 * hook + .5 * swears + .4 * angry + .4 * sad)
    if gaps:
        sc -= 1.5 * max(0.0, sum(gaps) / len(gaps) - 0.8)
    return sc


def heuristic_candidates(words, energy, mood, dur, min_len, max_len, pool=20):
    target = (min_len + max_len) / 2
    step = max(1.0, target / 8)
    wins, t, idx, n = [], 0.0, 0, len(words)
    while t < dur - min_len / 2 and idx < n - 8:
        while idx < n and words[idx]["s"] < t:
            idx += 1
        j = idx
        while j < n and words[j]["s"] < t + target:
            j += 1
        if j - idx >= 8:
            start, end = words[idx]["s"], min(dur, words[idx]["s"] + target)
            sc = window_score(words, energy, idx, j, mood, start, end)
            wins.append({"start": start, "end": end, "score": sc,
                         "i0": idx, "i1": j})
        t += step
    wins.sort(key=lambda w: -w["score"])
    kept, gap = [], target * 0.45
    for w in wins:
        if all(abs(w["start"] - k["start"]) > gap for k in kept):
            kept.append(w)
            if len(kept) == pool:
                break
    for w in kept:  # average energy per candidate (for the AI prompt)
        s0, s1 = int(max(0, w["start"])), int(min(len(energy), w["end"]))
        seg = energy[s0:s1] or [0.0]
        w["emean"] = sum(seg) / len(seg)
    log(f"🎯  {len(wins)} candidate moments found")
    return kept


def window_text(words, w, limit=230):
    txt = " ".join(x["t"] for x in words[w["i0"]:w["i1"]])
    txt = re.sub(r"\s+", " ", txt).strip()
    return (txt[:limit] + "…") if len(txt) > limit else txt


def snap_to_words(words, start, end, dur, min_len, max_len):
    i0 = next((k for k, w in enumerate(words) if w["e"] >= start), 0)
    i1 = next((k for k in range(len(words) - 1, -1, -1)
               if words[k]["s"] <= end), len(words) - 1)
    if i1 <= i0:
        return None
    start = max(0.0, words[i0]["s"] - 0.25)
    end = min(dur, words[i1]["e"] + 0.35)
    if end - start < min_len:
        end = min(dur, start + min_len)
    if end - start > max_len:
        end = min(dur, start + max_len)
    return start, end, i0, i1


def auto_title_tags(words, w):
    import collections
    toks = [t.strip(".,!?;:()'\"").lower() for t in
            (x["t"] for x in words[w["i0"]:w["i1"]])]
    key = [t for t, _ in collections.Counter(
        [t for t in toks if t not in STOPWORDS and len(t) > 3]).most_common(6)]
    title = " ".join(x["t"] for x in words[w["i0"]:w["i0"] + 8]).strip()
    tags = " ".join("#" + t for t in key[:4])
    return title, tags


# ================================================================ AI pick
def local_caption_pack(title, text, tags, mood, info):
    """Build good IG + YT copy locally (used as instant fallback & filler)."""
    import collections
    clean_title = (title or "").strip().rstrip(".") or "You Won't Believe This"
    clean_title = clean_title[:78]
    toks = [t.strip(".,!?;:()\"'").lower() for t in text.split()]
    key = [t for t, _ in collections.Counter(
        [t for t in toks if t not in STOPWORDS and len(t) > 3]).most_common(5)]
    base_tags = [f"#{t}" for t in key[:3]]
    mood_tag = {"funny": "#funny #comedy #memes",
                "aggressive": "#rage #drama #viral",
                "sad": "#emotional #sad #storytime",
                "exciting": "#hype #viral #reaction",
                "auto": "#viral #fyp #trending"}.get(mood, "#viral #fyp")
    ig_tags = list(dict.fromkeys(base_tags))[:4]
    for t in mood_tag.split():
        if t not in ig_tags and len(ig_tags) < 7:
            ig_tags.append(t)
    snippet = text.strip()
    if len(snippet) > 150:
        snippet = snippet[:147].rsplit(" ", 1)[0] + "…"
    hook = clean_title if len(clean_title) <= 46 else clean_title[:45].rsplit(" ", 1)[0]
    ig_caption = (f"{hook} 👀\n\n{snippet}" if snippet else hook).strip()
    yt_title = (clean_title if "#shorts" in clean_title.lower()
                else f"{clean_title} #shorts")[:95]
    ch = info.get("uploader") or info.get("channel") or ""
    yt_desc = (f"{clean_title}\n\n"
               + (f"Moment from {ch}. " if ch else "")
               + f"Watch till the end! {' '.join(ig_tags[:5])} #shorts #youtubeShorts").strip()
    return {
        "title": clean_title,
        "hook": hook[:52],
        "caption": ig_caption,
        "hashtags": ig_tags,
        "ig_caption": ig_caption,
        "ig_tags": ig_tags,
        "yt_title": yt_title,
        "yt_desc": yt_desc,
    }


def normalize_pick_fields(raw, words, w, info, mood_key):
    """Merge AI fields with guaranteed local fallback so no field is empty."""
    txt = window_text(words, w, limit=320)
    fallback_title, _ = auto_title_tags(words, w)
    pack = local_caption_pack(raw.get("title") or fallback_title, txt,
                              None, mood_key, info)
    ai_ig = str(raw.get("ig_caption") or raw.get("caption") or "").strip()
    if ai_ig:
        pack["ig_caption"] = ai_ig[:900]
        pack["caption"] = ai_ig[:900]
    tags = raw.get("ig_tags") or raw.get("hashtags")
    if isinstance(tags, str):
        tags = [t if t.startswith("#") else "#" + t for t in tags.split()]
    if isinstance(tags, list) and tags:
        clean_tags = [str(t)[:30] for t in tags if str(t).strip()][:8]
        clean_tags = [t if t.startswith("#") else "#" + t for t in clean_tags]
        if clean_tags:
            pack["ig_tags"] = clean_tags
            pack["hashtags"] = clean_tags
    yt_t = str(raw.get("yt_title") or "").strip()
    pack["yt_title"] = (yt_t if "#shorts" in yt_t.lower()
                        else (yt_t + " #shorts") if yt_t else pack["yt_title"])[:100]
    yt_d = str(raw.get("yt_desc") or "").strip()
    if yt_d:
        pack["yt_desc"] = yt_d[:1200]
    hk = str(raw.get("hook") or "").strip()
    if hk:
        pack["hook"] = hk[:58]
    elif pack["hook"]:
        pass
    pack["reason"] = (str(raw.get("reason") or "").strip()[:240]
                      or "Strong hook, clear speech and high audience-retention energy for Shorts/Reels.")
    return pack


def _ai_select_single(cands, words, mood_desc, count, info, cfg):
    """Single-call failover picker (fallback to parallel ensemble)."""
    if not ai_enabled(cfg):
        return None
    log(f"🤖  AI brain choosing & writing copy for {count} clips (multi-key pool, free models only)…")
    mood_key = next((k for k, v in MOODDESC.items() if v == mood_desc), "auto")
    lines = [f'Source video: "{info.get("title", "")}" by '
             f'{info.get("uploader", info.get("channel", ""))}',
             f"Find clips that are {mood_desc}.",
             "CANDIDATE MOMENTS (id, time, energy 0-1, speech rate w/s, raw score): "]
    for cid, w in enumerate(cands):
        n = w["i1"] - w["i0"]
        rate = n / max(1.0, w["end"] - w["start"])
        lines.append(f"[{cid}] {w['start']:.0f}s-{w['end']:.0f}s | e {w.get('emean', 0):.2f} "
                     f"| {rate:.1f}w/s | sc {w['score']:.1f} | "
                     f"{window_text(words, w, limit=240)}")
    lines.append(f"""
Pick the {count} BEST candidates for YouTube Shorts & Instagram Reels.
Rules:
- moments must make sense on their own (not starting mid-sentence)
- strong hook in the first 2 seconds, satisfying payoff
- ONLY use candidate ids listed above, never invent ids
Return ONLY valid JSON (no markdown fences) with this exact shape:
{{"picks": [
  {{"id": <candidate id>,
    "score": <0-100 virality score integer>,
    "title": "<catchy 3-7 word title>",
    "hook": "<punchy 2-6 word on-screen hook, ALL CAPS ok>",
    "ig_caption": "<engaging 1-2 sentence Instagram caption with emojis>",
    "ig_tags": ["#tag1", "#tag2", "#tag3", "#tag4", "#tag5"],
    "yt_title": "<catchy YouTube Shorts title, max 70 chars>",
    "yt_desc": "<2 line YouTube Shorts description with 2-3 hashtags>",
    "reason": "<one short sentence why this moment will go viral>"}}
]}}""")
    out = llm_call("\n".join(lines), cfg, max_tokens=3200, timeout=20, want_json=True,
                     max_fallbacks=6, overall_timeout=26)
    if not out:
        log("⚠️  AI unavailable — using the built-in engine instead.")
        return None
    parsed = parse_json_any(out)
    arr = None
    if isinstance(parsed, list):
        arr = parsed
    elif isinstance(parsed, dict):
        for k in ("picks", "clips", "results", "moments"):
            if isinstance(parsed.get(k), list):
                arr = parsed[k]
                break
    if not arr:
        log("⚠️  AI answer had no clip list — using the built-in engine instead.")
        return None
    picks, used = [], set()
    for it in arr:
        if not isinstance(it, dict):
            continue
        try:
            cid = int(it.get("id"))
        except Exception:
            continue
        if not (0 <= cid < len(cands)) or cid in used:
            continue
        used.add(cid)
        w = cands[cid]
        entry = {"cand": w}
        entry.update(normalize_pick_fields(it, words, w, info, mood_key))
        try:
            entry["ai_score"] = max(1, min(99, int(float(it.get("score", 85)))))
        except Exception:
            entry["ai_score"] = None
        picks.append(entry)
        if len(picks) == count:
            break
    if not picks:
        return None
    log(f"   ✅ AI picked {len(picks)} clips + wrote Instagram & YouTube captions!")
    return picks


def ai_select(cands, words, mood_desc, count, info, cfg):
    """Parallel multi-key ensemble moment picker + caption writer.
    Splits candidates into overlapping shards so saved keys work simultaneously,
    merges the best-scored unique picks, and fills any gap locally (never errors).
    """
    if not ai_enabled(cfg):
        return None
    cfg = _normalize_cfg(cfg)
    mood_key = next((k for k, v in MOODDESC.items() if v == mood_desc), "auto")
    n = len(cands)
    if n == 0:
        return None
    t0 = time.time()

    def build_prompt(idxs, want_n):
        lines = [f'Source: "{info.get("title", "")}" by {info.get("uploader", info.get("channel", ""))}',
                 f"Find moments that are {mood_desc}.",
                 "CANDIDATES (id, time, energy, speech rate, transcript):"]
        for cid in idxs:
            w = cands[cid]
            rate = (w["i1"] - w["i0"]) / max(1.0, w["end"] - w["start"])
            lines.append(f"[{cid}] {w['start']:.0f}-{w['end']:.0f}s e={w.get('emean', 0):.2f} r={rate:.1f} | {window_text(words, w, limit=145)}")
        lines.append(
            f"\nPick the {want_n} BEST moments for Shorts/Reels from ONLY the ids above. "
            "Must make sense alone with a strong first-2s hook.\n"
            "Return ONLY compact valid JSON (no markdown fences):\n"
            '{"picks":[{"id":<id>,"score":<int 1-99>,"title":"<3-6 word title>",'
            '"hook":"<2-5 word punchy HOOK>","ig_caption":"<1-2 engaging sentences with emojis>",'
            '"ig_tags":["#tag1","#tag2","#tag3","#tag4"],'
            '"yt_title":"<catchy max 70 chars>","yt_desc":"<1-2 short lines + #shorts>",'
            '"reason":"<one short reason why this goes viral>"}]}'
        )
        return "\n".join(lines)

    if cfg.get("multi_key_parallel", True):
        cs = min(n, max(count, int(math.ceil(n / 3.0)) + 2))
        starts = sorted({0, max(0, (n - cs) // 2), max(0, n - cs)}) if n > cs else []
        tasks = []
        if len(starts) >= 2:
            for st in starts[:3]:
                idxs = list(range(st, min(n, st + cs)))
                tasks.append((idxs, build_prompt(idxs, min(len(idxs), count))))
        else:
            full_idx = list(range(n))
            p = build_prompt(full_idx, min(n, count))
            tasks = [(full_idx, p), (full_idx, p)]
        tasks = tasks[:5]
        log(f"⚡ All AI keys working together: {len(tasks)} parallel AI workers picking moments & writing captions…")
        try:
            outs = parallel_llm_tasks([t[1] for t in tasks], cfg, max_tokens=2600,
                                      timeout=18, want_json=True, overall_timeout=26)
        except Exception as e:
            log(f"⚠️ Parallel ensemble hiccup ({str(e)[:70]}) — trying failover call")
            outs = []

        by_cid = {}
        workers_ok = 0
        for (idxs, _), out in zip(tasks, outs or []):
            if not out:
                continue
            parsed = parse_json_any(out)
            arr = None
            if isinstance(parsed, list):
                arr = parsed
            elif isinstance(parsed, dict):
                for k in ("picks", "clips", "results", "moments"):
                    if isinstance(parsed.get(k), list):
                        arr = parsed[k]
                        break
            if not arr:
                continue
            allowed = set(idxs)
            added = 0
            for it in arr:
                if not isinstance(it, dict):
                    continue
                try:
                    cid = int(it.get("id"))
                except Exception:
                    continue
                if cid not in allowed or cid < 0 or cid >= n:
                    continue
                w = cands[cid]
                entry = {"cand": w}
                entry.update(normalize_pick_fields(it, words, w, info, mood_key))
                try:
                    sc = max(1, min(99, int(float(it.get("score", 85)))))
                except Exception:
                    sc = 80
                entry["ai_score"] = sc
                prev = by_cid.get(cid)
                if prev is None or sc > (prev.get("ai_score") or 0):
                    by_cid[cid] = entry
                added += 1
            if added:
                workers_ok += 1

        if by_cid:
            ranked = sorted(by_cid.values(),
                            key=lambda p: (-(p.get("ai_score") or 0), -float(p["cand"].get("score", 0))))
            picks = ranked[:count]
            for w in cands:
                if len(picks) >= count:
                    break
                if all(w is not p["cand"] for p in picks):
                    p_new = {"cand": w}
                    title, _ = auto_title_tags(words, w)
                    p_new.update(normalize_pick_fields({"title": title}, words, w, info, mood_key))
                    p_new["ai_score"] = None
                    picks.append(p_new)
            log(f"✅ {workers_ok} parallel AI workers delivered — {len(picks)} moments + IG/YT captions ready in {time.time() - t0:.1f}s!")
            return picks[:count]
        log("⚠️ Parallel workers gave no usable JSON — trying single failover call…")

    return _ai_select_single(cands, words, mood_desc, count, info, cfg)


def regen_caption(kind, title, text, mood_key, info, cfg):
    """Regenerate one platform's caption/title on demand. Returns dict."""
    kind = "yt" if kind == "yt" else "ig"
    fallback = local_caption_pack(title, text, None, mood_key, info)
    if ai_enabled(cfg):
        if kind == "ig":
            ask = (f'Write a fresh, scroll-stopping Instagram Reels caption for a '
                   f'clip titled "{title}". Transcript snippet: "{text[:350]}". '
                   f'Return ONLY JSON: {{"ig_caption": "<caption with emojis, max 280 chars>", '
                   f'"ig_tags": ["#tag1", "#tag2", "#tag3", "#tag4", "#tag5", "#tag6"]}}')
        else:
            ask = (f'Write a fresh high-CTR YouTube Shorts title and description for a '
                   f'clip about "{title}". Transcript snippet: "{text[:350]}". '
                   f'Return ONLY JSON: {{"yt_title": "<max 70 chars, no clickbait lies>", '
                   f'"yt_desc": "<2 short lines with 3 hashtags including #shorts>"}}')
        out = llm_call(ask, cfg, max_tokens=1100, timeout=22, want_json=True,
                       max_fallbacks=6)
        j = parse_json_any(out) if out else None
        if isinstance(j, list) and j and isinstance(j[0], dict):
            j = j[0]
        if isinstance(j, dict):
            if kind == "ig" and j.get("ig_caption"):
                fallback["ig_caption"] = str(j["ig_caption"]).strip()[:900]
                tags = j.get("ig_tags")
                if isinstance(tags, list) and tags:
                    fallback["ig_tags"] = [
                        (t if str(t).startswith("#") else "#" + str(t))[:30]
                        for t in tags[:8]]
            elif kind == "yt" and (j.get("yt_title") or j.get("yt_desc")):
                if j.get("yt_title"):
                    fallback["yt_title"] = str(j["yt_title"]).strip()[:100]
                if j.get("yt_desc"):
                    fallback["yt_desc"] = str(j["yt_desc"]).strip()[:1200]
            fallback["fresh"] = True
            return fallback
    # Local variation fallback so button always produces something new
    import random
    openers_ig = ["Wait for it… 😳", "POV: you can't look away 👀",
                  "Nobody saw this coming 😂", "This is too good 🔥",
                  "Watch till the end 👇", "Instant classic 🎬"]
    openers_yt = ["You won't believe what happens", "The ending is wild",
                  "This moment broke the internet", "Wait for the punchline"]
    snippet = text.strip()[:140]
    if kind == "ig":
        fallback["ig_caption"] = (
            f"{random.choice(openers_ig)} {title}\n\n{snippet}".strip())
        extra = ["#shorts", "#reels", "#explore", "#trending", "#viralvideo"]
        tags = list(dict.fromkeys(fallback["ig_tags"] + random.sample(extra, 3)))[:8]
        fallback["ig_tags"] = tags
    else:
        base = title.split("#")[0].strip()[:58]
        fallback["yt_title"] = f"{base} — {random.choice(openers_yt)} #shorts"[:100]
        fallback["yt_desc"] = f"{random.choice(openers_yt)}! {snippet}\n\n#shorts #viral #trending"
    return fallback


# ================================================================ captions
def ass_time(sec):
    sec = max(0.0, sec)
    cs = int(round(sec * 100))
    h, rem = divmod(cs, 360000)
    m, rem2 = divmod(rem, 6000)
    s, c = divmod(rem2, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def vertical_hook_h(H):
    return H > 1000


CAPTION_STYLES = {
    "yellow-pop": {"fs_mult":0.95, "primary":"&H00FFFFFF", "outline":"&H00000000", "back":"&H80000000", "border":None, "shadow":2, "hook_color":"&H0050D8FF", "upper":True, "highlight":True},
    "clean-white": {"fs_mult":0.85, "primary":"&H00FFFFFF", "outline":"&H00000000", "back":"&H96000000", "border":None, "shadow":1, "hook_color":"&H00FFFFFF", "upper":False, "highlight":False},
    "bold-box": {"fs_mult":0.9, "primary":"&H00FFFFFF", "outline":"&H00000000", "back":"&HCC000000", "border":3, "shadow":0, "hook_color":"&H0000FFFF", "upper":True, "highlight":True},
    "none": {"fs_mult":0, "primary":"&H00FFFFFF", "outline":"&H00000000", "back":"&H00000000", "border":None, "shadow":0, "hook_color":"&H00FFFFFF", "upper":False, "highlight":False},
}


def write_ass(words, start, end, path, W, H, fs, y, hook="", style="yellow-pop"):
    st = CAPTION_STYLES.get(style, CAPTION_STYLES["yellow-pop"])
    # "none" style = no captions at all
    if style == "none":
        Path(path).write_text("", encoding="utf-8")
        return 0
    fs = int(fs * st["fs_mult"])
    ev = []

    # Keep only words inside the clip's time range
    clip_words = [w for w in words if w["e"] > start and w["s"] < end]

    # Show exactly 3 words at a time; highlight middle word if style supports it
    highlight = st.get("highlight", True)
    for i in range(0, len(clip_words), 3):
        group = clip_words[i:i + 3]
        if not group:
            continue
        gstart = max(group[0]["s"], start)
        gend = min(group[-1]["e"], end)
        if gend <= gstart:
            continue
        parts = []
        for j, w in enumerate(group):
            t = ass_esc(w["t"])
            t = t.upper() if st["upper"] else t
            if highlight and len(group) >= 2 and j == 1:   # middle word highlighted
                parts.append(YEL + t + WHT)
            else:
                parts.append(t)
        ev.append((gstart - start, gend - start, " ".join(parts)))
    cap_bstyle = 3 if st["border"] == 3 else 1
    border = st["border"] if st["border"] is not None else (max(4, fs // 16) if cap_bstyle == 1 else 6)
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,DejaVu Sans,{fs},{st['primary']},&H00FFFFFF,{st['outline']},{st['back']},-1,0,0,0,100,100,0,0,{cap_bstyle},{border},{st['shadow']},5,60,60,60,1
Style: Hook,DejaVu Sans,{max(30, fs // 2)},{st['hook_color']},{st['hook_color']},&H00141414,&H00141414,-1,0,0,0,100,100,1,0,3,9,0,8,60,60,55,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [head]
    if hook and hook.strip():
        words_h = hook.strip().upper().split()
        rows, cur = [], ""
        for w in words_h:
            if len(cur) + len(w) + 1 > 24 and cur:
                rows.append(cur); cur = w
            else:
                cur = (cur + " " + w).strip()
            if len(rows) >= 2: break
        if cur and len(rows) < 3: rows.append(cur)
        htext = r"\N".join(ass_esc(r) for r in rows[:3])
        hpos = rf"\an8\pos({W // 2},{175 if vertical_hook_h(H) else 90})"
        lines.append(f"Dialogue: 1,{ass_time(0.0)},{ass_time(min(end - start, 5.5))},Hook,,0,0,0,,{hpos}{htext}")
    for ts, te, text in ev:
        pos = rf"\an5\pos({W // 2},{y})"
        lines.append(f"Dialogue: 0,{ass_time(ts)},{ass_time(te)},Cap,,0,0,0,,{pos}{text}")
    Path(path).write_text("\n".join(lines), encoding="utf-8")
    return len(ev)


def cut_clip(video, start, end, words, index, vertical, tmp,
             progress_cb=None, hook="", out_dir=None, style="yellow-pop"):
    dur = end - start
    base = Path(out_dir) if out_dir else CLIPS
    base.mkdir(parents=True, exist_ok=True)
    clip = base / f"clip_{index:02d}.mp4"
    assfile = tmp / f"cap_{index:02d}.ass"
    if vertical:
        W, H, fs, y = 1080, 1920, 74, 1240
        if style == "none":
            vf = ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
                  "crop=1080:1920,scale=180:320,boxblur=8:1,scale=1080:1920,eq=brightness=-0.07[bg];"
                  "[0:v]scale=1080:-2[fg];"
                  f"[bg][fg]overlay=(W-w)/2:(H-h)/2,fps=30[vout]")
        else:
            vf = ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
                  "crop=1080:1920,scale=180:320,boxblur=8:1,scale=1080:1920,eq=brightness=-0.07[bg];"
                  "[0:v]scale=1080:-2[fg];"
                  f"[bg][fg]overlay=(W-w)/2:(H-h)/2,fps=30,ass='{assfile}'[vout]")
    else:
        W, H, fs, y = 1280, 720, 44, 540
        if style == "none":
            vf = f"[0:v]scale=1280:-2[vout]"
        else:
            vf = f"[0:v]scale=1280:-2,ass='{assfile}'[vout]"
    ncap = write_ass(words, start, end, assfile, W, H, fs, y, hook=hook, style=style)
    cmd = ["ffmpeg", "-y", "-ss", f"{start:.2f}", "-i", str(video),
           "-t", f"{dur:.2f}", "-filter_complex", vf,
           "-map", "[vout]", "-map", "0:a?",
           "-c:v", "libx264", "-crf", "23", "-preset", "ultrafast", "-threads", "0", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
           "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
           "-movflags", "+faststart", str(clip)]
    if progress_cb is None:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    else:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        tail = []
        try:
            for line in proc.stderr:
                if "time=" in line:
                    m = re.search(r"time=(\d+):(\d+):([\d.]+)", line)
                    if m:
                        t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 \
                            + float(m.group(3))
                        progress_cb(min(100.0, 100.0 * t / max(0.5, dur)))
                if line.strip():
                    tail.append(line.strip())
                    del tail[:-6]
            proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        if proc.returncode != 0:
            raise RuntimeError("ffmpeg failed:\n" + "\n".join(tail))
    return clip, ncap


# ================================================================ pipeline
def _probe_duration(path):
    try:
        import av
        with av.open(str(path)) as c:
            if c.duration and c.duration > 0:
                return c.duration / 1_000_000
            for st in c.streams:
                if st.type == 'video' and st.duration and st.time_base:
                    return float(st.duration * st.time_base)
    except Exception:
        pass
    return 0.0


GROQ_MAX_BYTES = 23 * 1024 * 1024  # 23 MB — safe under Groq's 25 MB upload limit


def _clear_key_cooldown(key_id, model="whisper"):
    """Remove a cooldown so we can immediately retry a rate-limited key."""
    _KEY_COOLDOWN.pop((key_id, model), None)


def _groq_post_file(m4a_path, keys):
    """Send ONE m4a file to Groq Whisper, trying keys with failover. Returns (words, last_err)."""
    last_err = None
    for k in keys:
        if _key_on_cooldown(k["id"], "whisper") or _key_on_cooldown(k["id"], "*"):
            continue
        try:
            cmd = ["curl","-sS","-m","600","https://api.groq.com/openai/v1/audio/transcriptions",
                   "-H", f"Authorization: Bearer {k['key']}",
                   "-H", f"User-Agent: {UA_CHROME}",
                   "-F", f"file=@{m4a_path}",
                   "-F", f"model={GROQ_STT_MODEL}",
                   "-F", "response_format=verbose_json",
                   "-F", "timestamp_granularities[]=word"]
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=650)
            if p.returncode != 0:
                last_err = (p.stderr or p.stdout or '')[:180]
                continue
            data = json.loads(p.stdout.strip() or '{}')
            if data.get('error'):
                msg = str(data['error'])
                last_err = msg[:180]
                if '429' in msg or 'quota' in msg.lower() or 'rate' in msg.lower():
                    _set_key_cooldown(k['id'], 'whisper', 20)
                continue
            items = data.get('words') or []
            words = []
            for w in items:
                t = (w.get('word') or '').strip()
                if not t:
                    continue
                try:
                    ws = float(w.get('start', 0)); we = float(w.get('end', ws + 0.2))
                except Exception:
                    continue
                words.append({"s": ws, "e": max(we, ws + 0.05), "t": t})
            if words:
                _KEY_STATUS[k['id']] = {"ok": True, "provider": "groq", "model": GROQ_STT_MODEL, "last_ok": time.time()}
                return words, None
            last_err = 'no words in Groq response'
        except Exception as e:
            last_err = str(e)[:160]
            continue
    return None, last_err


def transcribe_groq_media(media_path, cfg, progress_cb=None):
    """Fast cloud transcription via Groq Whisper (free). Returns words [{s,e,t}] or None.

    Long videos (>23 MB audio) are split into chunks so they still use the FAST cloud
    path instead of falling back to slow local Whisper. Chunk word-timestamps are
    offset by each chunk's start time and merged back into one transcript.
    """
    cfg = _normalize_cfg(cfg or load_cfg())
    keys = [k for k in active_keys(cfg, include_cooldown=False) + active_keys(cfg, include_cooldown=True)
            if k.get("provider") == "groq" and k.get("key")]
    seen = set(); uniq = []
    for k in keys:
        if k["id"] in seen:
            continue
        seen.add(k["id"]); uniq.append(k)
    keys = uniq
    if not keys:
        return None
    media = Path(media_path)
    if not media.exists():
        return None
    # Convert to 16 kHz mono m4a for upload
    m4a = media.with_suffix('.groq.m4a')
    cmd = ["ffmpeg","-y","-i",str(media),"-vn","-ac","1","-ar","16000","-c:a","aac","-b:a","40k",str(m4a)]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900)
    except Exception:
        return None
    if not m4a.exists() or m4a.stat().st_size == 0:
        return None

    size_bytes = m4a.stat().st_size
    size_mb = size_bytes / 1048576
    total_dur = _probe_duration(m4a) or 0

    # ---- Small enough for a single Groq request? ----
    if size_bytes <= GROQ_MAX_BYTES:
        if progress_cb:
            try: progress_cb("whisper", pct=10, note=f"Groq Whisper cloud STT ({size_mb:.1f} MB)…")
            except TypeError: pass
        words, last_err = _groq_post_file(m4a, keys)
        try: m4a.unlink()
        except Exception: pass
        if words:
            if progress_cb:
                try: progress_cb("whisper", pct=100, note=f"Groq Whisper done ({len(words)} words)")
                except TypeError: pass
            return words
        if last_err:
            log(f"⚠️  Groq Whisper unavailable ({last_err}) — falling back to local Whisper.")
        return None

    # ---- Too large for one request → chunk it (keeps long videos on the fast cloud path) ----
    log(f"📦 Audio is {size_mb:.0f} MB (> {GROQ_MAX_BYTES // 1048576} MB Groq limit) — splitting into chunks for fast cloud STT…")
    bytes_per_sec = size_bytes / max(1.0, total_dur)
    # Target ~16 MB chunks (fewer requests = fewer rate-limits), capped at 55 min
    chunk_dur = min(3300.0, (GROQ_MAX_BYTES * 0.7) / max(1.0, bytes_per_sec))
    chunk_dur = max(60.0, chunk_dur)
    n_chunks = max(1, int(math.ceil(total_dur / chunk_dur))) if total_dur else 1
    log(f"   {n_chunks} chunk(s) × ~{chunk_dur / 60:.0f} min each")

    all_words = []
    chunk_dir = media.parent / (media.stem + "_groqchunks")
    chunk_dir.mkdir(parents=True, exist_ok=True)
    last_err = None
    failed = 0
    got = 0
    for ci in range(n_chunks):
        off = ci * chunk_dur
        cfile = chunk_dir / f"chunk_{ci:03d}.m4a"
        ccmd = ["ffmpeg","-y","-ss",f"{off:.2f}","-i",str(m4a),"-t",f"{chunk_dur:.2f}",
                "-vn","-ac","1","-ar","16000","-c:a","aac","-b:a","40k",str(cfile)]
        try:
            subprocess.run(ccmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
        except Exception:
            failed += 1
            continue
        if not cfile.exists() or cfile.stat().st_size == 0:
            failed += 1
            continue
        if progress_cb:
            try: progress_cb("whisper", pct=int(100 * ci / n_chunks), note=f"Groq Whisper chunk {ci + 1}/{n_chunks}…")
            except TypeError: pass

        # Retry with backoff — rate limits reset, so don't give up after one try
        cwords = None
        err = None
        for attempt, wait in enumerate((0, 25, 70, 150)):
            if wait:
                for k in keys:
                    _clear_key_cooldown(k["id"], "whisper")
                time.sleep(wait)
            cwords, err = _groq_post_file(cfile, keys)
            if cwords:
                break
        try:
            cfile.unlink()
        except Exception:
            pass
        if cwords:
            got += 1
            for w in cwords:
                all_words.append({"s": w["s"] + off, "e": w["e"] + off, "t": w["t"]})
        else:
            failed += 1
            if err:
                last_err = err
            log(f"   ⚠️ chunk {ci + 1}/{n_chunks} failed after retries ({str(err)[:70]})")
        # Small pause between chunks to stay under Groq's per-minute rate limit
        if ci < n_chunks - 1:
            time.sleep(6)

    try:
        shutil.rmtree(chunk_dir, ignore_errors=True)
    except Exception:
        pass
    try: m4a.unlink()
    except Exception: pass

    if all_words:
        all_words.sort(key=lambda w: w["s"])
        if progress_cb:
            try: progress_cb("whisper", pct=100, note=f"Groq Whisper done ({len(all_words)} words)")
            except TypeError: pass
        if failed:
            log(f"⚠️  Transcribed {n_chunks - failed}/{n_chunks} chunks via Groq ({failed} skipped)")
        return all_words
    if last_err:
        log(f"⚠️  Groq Whisper chunked transcription failed ({last_err}) — falling back to local Whisper.")
    return None


def fetch_youtube_transcript(url):
    """Fetch YouTube's built-in transcript instantly via youtube-transcript-api (<1s)."""
    vid = normalize_video_id(url)
    if not vid or len(vid) < 5:
        return None
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        ytt = YouTubeTranscriptApi()
        transcript_list = ytt.list(vid)
        transcript = None
        for t in transcript_list:
            if 'en' in t.language_code.lower() or t.is_translatable:
                transcript = t.fetch()
                break
        if not transcript:
            transcript = transcript_list[0].fetch()
        
        words = []
        for entry in transcript:
            txt = getattr(entry, 'text', str(entry)).replace('\n', ' ').strip()
            if not txt:
                continue
            s = float(getattr(entry, 'start', 0.0))
            d = float(getattr(entry, 'duration', 2.0))
            e = s + d
            for w in txt.split():
                words.append({"s": s, "e": e, "t": w})
        if words:
            log(f"⚡ Instant YouTube Transcript fetched: {len(words)} words in <1s!")
            return words
    except Exception as e:
        log(f"ℹ️ YouTube transcript not available ({e}) — falling back to AI Whisper STT.")
    return None


def analyze(url, cookies, model_name, progress_cb=None, quality="original", video_path=None, job_dir=None, transcribe_engine="auto", cfg=None):
    """Fetch -> transcribe (cached) -> energy. Returns (words, energy, info, dur)."""
    cfg = _normalize_cfg(cfg or load_cfg())
    local = Path(video_path) if video_path else None
    if local and local.exists():
        vid = normalize_video_id(str(local))
        info = {"title": local.stem.replace('_',' ').replace('-',' ').strip()[:120] or "Uploaded video", "id": vid, "uploader": "local", "webpage_url": str(local)}
        dur = _probe_duration(local)
        video = local
        if progress_cb:
            try: progress_cb("meta", info=info)
            except TypeError: pass
        log(f"📺  {info['title']}")
    else:
        log(f"🔎  Reading video info…")
        t0 = time.time()
        info = fetch_meta(url, cookies)
        if progress_cb:
            try: progress_cb("meta", info=info)
            except TypeError: pass
        log(f"🔎  Info ready in {time.time() - t0:.1f}s")
        title = info.get("title", "Untitled video")
        dur = float(info.get("duration") or 0)
        log(f"📺  {title}")
        if dur:
            log(f"⏱️   Length: {hms(dur)}")
        vid = info.get("id") or normalize_video_id(url)
        info["id"] = vid
        video = None

    CACHE.mkdir(exist_ok=True)
    cache = CACHE / f"{vid}.json"
    if cache.exists():
        try:
            obj = json.loads(cache.read_text())
            words = obj["words"]
            energy = obj.get("energy") or []
            log(f"♻️  Using saved transcript ({len(words)} words) — no download needed.")
            if progress_cb:
                try: progress_cb("cached", words=len(words))
                except TypeError: pass
            if not dur and words:
                dur = words[-1]["e"] + 5
            if not video:
                video = find_cached_source(vid, quality)
            info["local_video"] = str(video) if video else ""
            return words, energy, info, dur
        except Exception:
            cache.unlink(missing_ok=True)

    # Try instant YouTube transcript first (<1s for any video length!)
    words = None
    if url and not str(url).startswith("local:"):
        if progress_cb:
            try: progress_cb("whisper", pct=10, note="Checking instant YouTube transcript…")
            except TypeError: pass
        words = fetch_youtube_transcript(url)

    if words:
        if not dur and words:
            dur = words[-1]["e"] + 5
        # Generate dummy energy if needed
        energy = [0.5] * int(math.ceil(dur)) if dur else [0.5] * 60
        # Save cache
        try:
            cache.write_text(json.dumps({"words": words, "energy": energy}))
        except Exception:
            pass
        if not video:
            video = find_cached_source(vid, quality)
        info["local_video"] = str(video) if video else ""
        return words, energy, info, dur

    if video is None:
        # Fast path: grab only the small audio track to transcribe + pick moments;
        # webui downloads the requested full-quality video in parallel while user picks.
        video = download_audio(url, cookies, out_dir=source_cache_dir(vid), progress_cb=progress_cb)
        if not dur:
            dur = float(info.get("duration") or 0) or _probe_duration(video)

    wav_target = (Path(job_dir) / "audio.wav") if job_dir else (source_cache_dir(vid) / "audio.wav")
    wav = extract_wav(video, wav_target)
    if progress_cb:
        try: progress_cb("wav")
        except TypeError: pass
    energy = energy_per_second(wav)
    if progress_cb:
        try: progress_cb("energy")
        except TypeError: pass

    words = None
    engine = (transcribe_engine or cfg.get("transcribe_engine") or "auto").lower()
    use_groq = engine in ("auto", "groq") and (engine == "groq" or any(k.get("provider")=="groq" and k.get("key") for k in cfg.get("keys",[])))
    if use_groq:
        log("⚡ Using Groq Whisper cloud STT (fast/free)…")
        words = transcribe_groq_media(video, cfg, progress_cb=progress_cb)
    if not words:
        words = transcribe(wav, model_name, progress_cb=progress_cb)
    if not words:
        raise SystemExit("❌ No speech was detected in this video.")
    tmp_cache = cache.with_name(f"{cache.name}.{os.getpid()}.tmp")
    tmp_cache.write_text(json.dumps({"words": words, "energy": energy}))
    os.replace(str(tmp_cache), str(cache))
    if not dur and words:
        dur = words[-1]["e"] + 5
    if local and local.exists():
        info["local_video"] = str(local)
    else:
        cached_v = find_cached_source(vid, quality)
        info["local_video"] = str(cached_v) if cached_v else ""
    return words, energy, info, dur

def openrouter_quota(key):
    """Return dict with daily free request remaining/limit (or None on error)."""
    try:
        kd = http_json("https://openrouter.ai/api/v1/key",
                       headers={"Authorization": f"Bearer {key}"}, timeout=10)
        d = kd.get("data") or {}
        fr = d.get("free_model_daily_requests") or {}
        return {"used": fr.get("used"), "limit": fr.get("limit"),
                "remaining": fr.get("remaining"),
                "is_free_tier": d.get("is_free_tier")}
    except Exception:
        return None


def test_ai_connection(cfg, log_cb=None):
    """Test a single concrete key/provider/model. Returns {ok, model, message}."""
    prov = (cfg.get("provider") or "openrouter").lower()
    key = (cfg.get("api_key") or "").strip()
    want_model = (cfg.get("model") or "auto").strip() or "auto"
    if not key:
        return {"ok": False, "model": None, "message": "Missing API key."}
    if prov == "openrouter" and want_model != "auto" and not is_free_openrouter_model(want_model):
        want_model = "auto"
        msg_extra = " (paid model blocked — using :free only)"
    else:
        msg_extra = ""
    cands = [want_model] if want_model != "auto" else free_models_for(prov, key, live=True)
    last_err = ""
    for model in cands[:6]:
        try:
            txt = _chat_once_text(prov, key, model, "Reply with exactly: OK",
                                  max_tokens=800, timeout=30)
            _KEY_STATUS[hashlib.md5(key.encode()).hexdigest()[:8]] = {
                "ok": True, "provider": prov, "model": model, "last_ok": time.time()}
            return {"ok": True, "model": model,
                    "message": (f"Connected via {prov} · {model} — replied: {txt[:30]}{msg_extra}").replace(key, mask_key(key))}
        except urllib.error.HTTPError as e:
            try:
                raw = e.read().decode("utf-8", "replace")[:220]
            except Exception:
                raw = ""
            hints = {400: "bad request / unsupported model params",
                     401: "invalid or expired API key",
                     402: "paid model (needs credits — use :free only)",
                     403: "key not allowed for this model",
                     404: "model not available for this key",
                     429: "free rate limit / daily quota reached"}
            last_err = f"HTTP {e.code} ({hints.get(e.code, '')}): {raw[:120]}"
            if e.code in (401, 403):
                break
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:180]}"
    return {"ok": False, "model": None, "message": (last_err or "No working model found.").replace(key, mask_key(key))}


def build_picks(cands, words, mood_key, count, info, cfg):
    ai = ai_select(cands, words, MOODDESC[mood_key], count, info, cfg)
    if ai:
        picks = ai
    else:
        picks = []
        for w in cands[:count]:
            title, tags = auto_title_tags(words, w)
            pk = normalize_pick_fields(
                {"title": title, "ig_tags": tags.split(),
                 "reason": "High energy + dense speech in this moment."},
                words, w, info, mood_key)
            pk["ai_score"] = min(96, max(62, int(round(65 + w.get("score", 1.0) * 8))))
            picks.append({"cand": w, **pk})
    # Parallel per-clip copy polish across distinct saved keys when enabled
    try:
        if ai_enabled(cfg) and cfg.get("multi_key_parallel", True) and len(picks) > 1:
            enrich_picks_parallel(picks, words, info, mood_key, cfg)
    except Exception as e:
        log(f"⚠️  Parallel polish skipped ({str(e)[:80]})")
    return picks


def enrich_picks_parallel(picks, words, info, mood_key, cfg):
    picks = picks[:5]
    prompts = []
    for p in picks:
        w = p["cand"]
        snippet = window_text(words, w, limit=320)
        prompts.append(
            f'Source video: "{info.get("title", "")}". Clip title: "{p.get("title", "")}". '
            f'Transcript: "{snippet}". Mood: {mood_key}.\n'
            'Write fresh social copy for this clip. Return ONLY JSON: '
            '{"ig_caption": "<catchy 1-2 sentence IG Reels caption with 2-3 emojis>", '
            '"ig_tags": ["#tag1", "#tag2", "#tag3", "#tag4", "#tag5"], '
            '"yt_title": "<high-CTR YouTube Shorts title max 70 chars>", '
            '"yt_desc": "<2 short lines + 2-3 hashtags including #shorts>"}'
        )
    t0 = time.time()
    outs = parallel_llm_tasks(prompts, cfg, max_tokens=800, timeout=24, want_json=True)
    used = 0
    for p, out in zip(picks, outs):
        j = parse_json_any(out) if out else None
        if isinstance(j, list) and j and isinstance(j[0], dict):
            j = j[0]
        if isinstance(j, dict):
            w = p["cand"]
            merged = dict(p)
            merged.update({k: v for k, v in j.items() if v not in (None, "", [])})
            pk = normalize_pick_fields(merged, words, w, info, mood_key)
            for k in ("ig_caption", "caption", "ig_tags", "hashtags", "yt_title", "yt_desc"):
                if pk.get(k):
                    p[k] = pk[k]
            used += 1
    if used:
        log(f"⚡ Polished {used} caption packs in parallel across keys in {time.time()-t0:.1f}s")


def make_clips(picks, words, info, mood_key, vertical, video_getter):
    CLIPS.mkdir(exist_ok=True)
    tmp = HERE / "tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(exist_ok=True)
    video = video_getter()
    results = []
    log("✂️  Making your clips (Instagram 9:16, captions burned in)…")
    for i, p in enumerate(picks, 1):
        w = p["cand"]
        clip, ncap = cut_clip(video, w["start"], w["end"], words, i,
                              vertical, tmp, hook=p.get("hook", ""))
        results.append({"file": str(clip), "start": w["start"],
                        "end": w["end"], "title": p.get("title", ""),
                        "caption": p.get("caption", ""),
                        "hashtags": p.get("hashtags", []),
                        "reason": p.get("reason", "")})
        log(f"   ✅ clip_{i:02d}.mp4  {w['end']-w['start']:.0f}s, "
            f"{ncap} caption cards")
    write_posting(results, words, info, mood_key, vertical)
    (CLIPS / "clips.json").write_text(
        json.dumps({"source": info.get("title"), "mood": mood_key,
                    "clips": results}, indent=2))
    shutil.rmtree(tmp, ignore_errors=True)
    return results


def write_posting(results, words, info, mood, vertical, out_dir=None, link_prefix=None):
    md = ["# 📋 ClipForge — Posting Guide", "",
          f"**Source:** {info.get('title', '?')} — "
          f"{info.get('uploader', info.get('channel', '?'))}",
          f"**Mood:** {mood}   |   **Format:** "
          f"{'9:16 Shorts / Reels (1080x1920)' if vertical else '16:9'}", "",
          "Every clip below includes ready-to-paste **Instagram** and "
          "**YouTube Shorts** copy.", ""]
    for i, r in enumerate(results, 1):
        ig_cap = r.get("ig_caption") or r.get("caption") or ""
        ig_tags = r.get("ig_tags") or r.get("hashtags") or []
        if isinstance(ig_tags, str):
            ig_tags = ig_tags.split()
        yt_title = r.get("yt_title") or r.get("title") or f"Clip {i:02d}"
        yt_desc = r.get("yt_desc") or ""
        fname = Path(r.get("file") or f"clip_{i:02d}.mp4").name
        loc = (link_prefix.rstrip("/") + "/" + fname) if link_prefix else f"clips/{fname}"
        md.append(f"## Clip {i:02d} — {hms(r['start'])} → {hms(r['end'])} "
                  f"(`{loc}`)")
        if r.get("title"):
            md.append(f"**Title:** {r['title']}")
        if r.get("hook"):
            md.append(f"**Hook:** {r['hook']}")
        md.append("")
        md.append("### 📸 Instagram Reels")
        md.append("```")
        md.append(ig_cap)
        if ig_tags:
            md.append(" ".join(ig_tags))
        md.append("```")
        md.append("")
        md.append("### ▶️ YouTube Shorts")
        md.append(f"**Title:** {yt_title}")
        md.append("")
        md.append("**Description:**")
        md.append("```")
        md.append(yt_desc)
        md.append("```")
        md.append("")
        if r.get("reason"):
            md.append(f"💡 _Why it works:_ {r['reason']}")
        md.append("")
        md.append("---")
        md.append("")
    outp = (Path(out_dir) if out_dir else CLIPS) / "POSTING.md"
    outp.parent.mkdir(parents=True, exist_ok=True)
    tmpf = outp.with_suffix(".md.tmp")
    tmpf.write_text("\n".join(md), encoding="utf-8")
    os.replace(str(tmpf), str(outp))


# ================================================================ menus
def banner():
    print(r"""
   ____ _ _     __  __
  / ___| (_)_ _|  \/  | __ _ _ __
 | |   | | | '_ \ |\/| |/ _` | '_ \
 | |___| | | |_) | |  | | (_| | |_) |
  \____|_|_| .__/|_|  |_|\__,_| .__/
  free AI clip maker  |_|          |_|
""")


def ai_status(cfg):
    if cfg.get("provider") and cfg.get("api_key"):
        return f"🤖 AI brain: {cfg['provider']} ({cfg.get('model', 'auto')})"
    return "🤖 AI brain: OFF (built-in engine only — turn it on in menu 2!)"


def ai_settings(cfg):
    print("\n⚙️  AI SETTINGS — pick an AI provider (all have FREE tiers)")
    for k, (_, desc) in PROVIDERS.items():
        print(f"   {k}) {desc}")
    print("   0) No AI — use built-in engine only")
    print(f"\n   Current: {ai_status(cfg)}")
    c = input("\nChoose (1-4, 0=off, Enter=keep): ").strip()
    if not c:
        return cfg
    if c == "0":
        cfg.update({"provider": None, "api_key": None})
        save_cfg(cfg)
        print("✅ AI turned off — built-in engine will pick clips.")
        return cfg
    if c not in PROVIDERS:
        print("❌ Invalid choice.")
        return cfg
    prov = PROVIDERS[c][0]
    key = input("Paste your FREE API key: ").strip()
    if not key:
        print("❌ No key entered — nothing changed.")
        return cfg
    model = input("Model name (Enter = auto-pick the best free one): ").strip() \
        or "auto"
    cfg.update({"provider": prov, "api_key": key, "model": model})
    save_cfg(cfg)
    print("🔌 Testing the AI…")
    out = llm_call("Reply with exactly: OK", cfg)
    if out and "ok" in out.lower():
        m = resolve_model(cfg)
        print(f"✅ AI connected — provider '{prov}', model '{m}'. "
              "Clip picking is now AI-powered!")
    else:
        print("⚠️  Test failed — check the key. The built-in engine still "
              "works meanwhile.")
    return cfg


def pick_mood():
    print("\nWhat kind of clips do you want?")
    for k, (name, _) in MOODS.items():
        print(f"   {k}) {name.capitalize()}")
    c = input("Choose (1-5, Enter=1 auto): ").strip() or "1"
    return MOODS.get(c, MOODS["1"])


def make_flow(cfg):
    print("\n" + "=" * 58)
    print("🎯  MAKE CLIPS — answer 4 quick questions")
    print("=" * 58)
    url = input("\n1) Paste the YouTube link: ").strip()
    if not url:
        print("❌ No link — back to menu.")
        return
    try:
        count = max(1, int(input("2) How many clips do you want? (5): ")
                        .strip() or 5))
    except ValueError:
        count = 5
    mood_key, mood_desc = pick_mood()
    print(f"\n4) Caption quality / speed:")
    print("   1) ⚡ Fastest   2) ⚖️  Balanced (recommended)   3) 🏆 Best")
    q = input("   Choose (1-3, Enter=2): ").strip() or "2"
    model = {"1": "tiny", "2": "base", "3": "small"}.get(q, "base")
    cookies = input("\n(If the video is age-restricted, type your browser "
                   "name like chrome, else press Enter): ").strip() or None
    min_len = 15.0
    max_len = 60.0
    print(f"\n🚀 Starting! AI ear: {model} | clips: {count} | mood: {mood_key} "
          f"| {ai_status(cfg)}")
    words, energy, info, dur = analyze(url, cookies, model)
    if not dur:
        dur = words[-1]["e"]
    cands = heuristic_candidates(words, energy, mood_key, dur, min_len, max_len)
    picks = build_picks(cands, words, mood_key, count, info, cfg)
    # show + select
    print("\n" + "=" * 58)
    print("🎉  BEST MOMENTS FOUND — pick which ones to make:")
    print("=" * 58)
    for i, p in enumerate(picks, 1):
        w = p["cand"]
        title = p.get("title") or ""
        print(f"\n   {i}) ⏱ {hms(w['start'])} → {hms(w['end'])}  "
              f"(score {w['score']:.1f})")
        if title:
            print(f"      🏷️ {title}")
        print(f"      “{window_text(words, w, 160)}”")
    sel = input(f"\nType the numbers to make (e.g. 1,3) — Enter = all "
               f"{len(picks)}: ").strip()
    chosen = []
    if sel:
        for part in re.split(r"[,\s]+", sel):
            if part.isdigit() and 1 <= int(part) <= len(picks) \
                    and picks[int(part) - 1] not in chosen:
                chosen.append(picks[int(part) - 1])
        if not chosen:
            print("❌ Nothing valid — making all of them.")
            chosen = picks
    else:
        chosen = picks
    video_url_holder = {"url": url, "cookies": cookies}
    results = make_clips(chosen, words, info, mood_key, True,
                         lambda: download_video(video_url_holder["url"],
                                                video_url_holder["cookies"]))
    print(f"\n🎉 DONE! {len(results)} clips in:\n   {CLIPS}")
    print("📄 clips/POSTING.md has captions + hashtags ready to paste.")
    print("💧 No watermarks. 100% free. Made on your PC.")


def main_menu():
    cfg = load_cfg()
    while True:
        banner()
        print("   1) 🎯 Make clips from a YouTube link")
        print("   2) ⚙️  AI settings (Gemini / OpenRouter / Grok / NVIDIA — free)")
        print("   3) 🚪 Exit")
        print(f"\n   {ai_status(cfg)}")
        c = input("\nChoose (1-3): ").strip()
        if c == "1":
            make_flow(cfg)
        elif c == "2":
            cfg = ai_settings(cfg)
        elif c == "3":
            print("👋 Bye!")
            return
        else:
            print("❌ Invalid choice.\n")


# ================================================================ CLI
def cli_main(args):
    cfg = load_cfg()
    if args.no_ai:
        cfg = {}
    banner()
    print(f"🚀 {ai_status(cfg)}")
    words, energy, info, dur = analyze(args.url, args.cookies_from_browser,
                                       args.model)
    if not dur:
        dur = words[-1]["e"]
    cands = heuristic_candidates(words, energy, args.mood, dur,
                                 args.min_len, args.max_len)
    picks = build_picks(cands, words, args.mood, args.count, info, cfg)
    for i, p in enumerate(picks, 1):
        w = p["cand"]
        print(f"   #{i}: {hms(w['start'])}-{hms(w['end'])} score "
              f"{w['score']:.1f}  “{window_text(words, w, 60)}”")
    if args.list_only:
        print("👀 List-only — done.")
        return
    holder = {"url": args.url, "cookies": args.cookies_from_browser}
    make_clips(picks, words, info, args.mood, not args.horizontal,
               lambda: download_video(holder["url"], holder["cookies"]))
    print(f"\n🎉 DONE! Clips in:\n   {CLIPS}")


def main():
    p = argparse.ArgumentParser(description="ClipForge 2 — free AI clip maker")
    p.add_argument("url", nargs="?", help="YouTube link (skip = menu mode)")
    p.add_argument("--mood", default="auto",
                   choices=["auto", "funny", "aggressive", "sad", "exciting"])
    p.add_argument("--count", type=int, default=5)
    p.add_argument("--min-len", type=float, default=15)
    p.add_argument("--max-len", type=float, default=60)
    p.add_argument("--horizontal", action="store_true")
    p.add_argument("--model", default="base",
                   choices=["tiny", "base", "small"])
    p.add_argument("--cookies-from-browser", default=None)
    p.add_argument("--list-only", action="store_true")
    p.add_argument("--no-ai", action="store_true", help="skip the AI brain")
    args = p.parse_args()
    try:
        if args.url:
            if args.no_ai:
                pass  # handled by build_picks via cfg emptiness
            cli_main(args)
        else:
            main_menu()
    except KeyboardInterrupt:
        raise SystemExit("\n🛑 Stopped.")
    except SystemExit:
        raise
    except Exception as e:
        raise SystemExit(f"❌ Error: {e}")


if __name__ == "__main__":
    main()
