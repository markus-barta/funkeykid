"""funkeykid v2 — aiohttp web server + keyboard handler with sets."""
import asyncio
import atexit
import bisect
import contextlib
import contextvars
import errno
import functools
import ipaddress
import json
import calendar
import datetime
import math
import os
import subprocess
import queue
import random
import shutil
import signal
import stat
import re
import tempfile
import threading
import time
import unicodedata
import uuid
import weakref
from collections import deque
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

import aiaccounts
import aireach
from aiaccounts import Failure
import atomicwrite
import keymap
import profiles
import progress
import quiz
import setbackup
import setbundle
from keyboard import KeyboardListener, is_battery_low
from display import Display, HEARTBEAT_SECONDS
from version import VERSION, VERSION_SCHEME, RELEASE_CHANNEL, RELEASE_SEQUENCE, BUILD, REPO

# SSE: connected clients
sse_clients = weakref.WeakSet()
_loop = None  # asyncio event loop ref for thread-safe SSE

DATA_DIR = os.environ.get("FUNKEYKID_DATA", "/data")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
SOUNDS_DIR = os.path.join(DATA_DIR, "sounds")
IMAGES_DIR = os.path.join(DATA_DIR, "images")
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
PORT = int(os.environ.get("FUNKEYKID_PORT", "8081"))

# Global state
settings = {}
keyboard = None
display = None
active_processes = []
current_volume = 100
startup_time = time.time()
STARTUP_GRACE_SECONDS = 3  # Ignore keypresses for 3s after start (prevents stale BT events)
DEFAULT_KEYBOARD = "ACME BK03"
DEFAULT_BATTERY_LOW_THRESHOLD = 20


def _keyboard_env():
    """FUNKEYKID_KEYBOARD: the host pins the keyboard (its udev isolation must match)."""
    return (os.environ.get("FUNKEYKID_KEYBOARD") or "").strip()


def _keyboard_device_name():
    """Configured keyboard: env (host-pinned) > settings.keyboard_device > default."""
    return _keyboard_env() or (settings.get("keyboard_device") or "").strip() or DEFAULT_KEYBOARD


def _battery_low_threshold():
    """settings.battery_low_threshold in percent, 0 = warning off (FUNK-58).
    Rechargeable NiMH cells report low levels early, hence configurable."""
    try:
        return max(0, min(100, int(settings.get("battery_low_threshold", DEFAULT_BATTERY_LOW_THRESHOLD))))
    except (TypeError, ValueError):
        return DEFAULT_BATTERY_LOW_THRESHOLD


KB_SEEN_EVERY = 15 * 60     # while connected: so a crash or a restart costs at most this much of "when"
KB_SEEN_PAUSE = 60          # between two writes, also after one that failed


def _battery_percent(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100 else None


def _keyboard_known(name):
    """What is kept about this keyboard from before a restart (FUNK-123): (when it was last connected, its last
    battery level), each None if unknown. Called by the listener under its status lock."""
    kept = settings.get("keyboard_seen")
    if not isinstance(kept, dict) or kept.get("device") != name:
        return None, None
    return progress.second(kept.get("at")), _battery_percent(kept.get("battery"))


def _keyboard_seen_tick(state, now, clock):
    """One round of the progress loop: keep when the keyboard was last connected and its last battery level. Not in
    the listener's callbacks: the thread that reads the keys never waits for the disk. ``clock``: the time of day."""
    if keyboard is None or now < state.get("kb_retry", 0):
        return
    seen = keyboard.observed()
    if seen is None:                # what was only taken over from the settings never replaces what is there
        return
    name, connected, last_seen, level = seen
    at = progress.second(int(clock if connected else last_seen or 0))
    if at is None:                  # the clock is not set
        return
    new = {"device": name, "at": at, "battery": _battery_percent(level)}
    old_at, old_battery = _keyboard_known(name)
    if old_at is not None and old_battery == new["battery"] and abs(at - old_at) < (KB_SEEN_EVERY if connected else 1):
        return
    state["kb_retry"] = now + KB_SEEN_PAUSE
    with _saving("keyboard_seen"):
        settings["keyboard_seen"] = new


_kb_status_lock = threading.Lock()
_kb_status_seq = 0


def _keyboard_status():
    """Keyboard status enriched with derived fields, for UI, SSE and MQTT. Numbered under the lock that also
    covers the reading: within one server process (boot) a higher seq is always the newer snapshot (FUNK-101)."""
    global _kb_status_seq
    with _kb_status_lock:
        _kb_status_seq += 1
        status = keyboard.get_status() if keyboard else {
            "connected": False, "exclusive": False, "battery_level": None, "searching": False,
            "settling": False, "gen": 0, "device_name": _keyboard_device_name()}
        status["battery_low_threshold"] = _battery_low_threshold()
        status["battery_low"] = is_battery_low(status.get("battery_level"), status["battery_low_threshold"])
        status["keyboard_env_pinned"] = bool(_keyboard_env())
        status["seq"], status["boot"] = _kb_status_seq, BOOT_ID
    return status


def _publish_keyboard_status():
    if display:
        display.publish_keyboard_status(_keyboard_status())
# The place in the words: the word played last of each letter, {letter: (its id or None, its index then)}.
# A word, no number: what is added, removed or switched off meanwhile does not move it (FUNK-116).
letter_place = {}
last_letter = None
# Per-digit background cycling state: {digit: bg_index}
number_cycle_index = {}
last_number = None
# What was heard last, for "Nochmal" (FUNK-116): ("word", letter, id, index), ("number", digit, image),
# ("key", id, action), ("random", path) or None
_heard = None
# All of it belongs to one set. A key press reads its words and moves the place under the lock, so a press
# during a switch never carries the old set's place into the new one (FUNK-114 review).
_place_lock = threading.Lock()      # never held while something is saved: a save holds _settings_write_lock and comes here
_place_set = None            # that set (None: not known yet)
# The place is kept across a restart, in a small file of its own (FUNK-139, _place_save)
PLACE_PATH = os.path.join(DATA_DIR, "place.json")
NUMBER_KEYS = ("0","1","2","3","4","5","6","7","8","9")
# Default number content — seeded into any set missing a `numbers` key on load
DEFAULT_NUMBERS = {
    "0": {"word": "Null",           "image_subject": "an empty wooden bowl, nothing inside, plain background"},
    "1": {"word": "Ein Apfel",      "image_subject": "one red apple"},
    "2": {"word": "Zwei Bananen",   "image_subject": "two yellow bananas"},
    "3": {"word": "Drei Enten",     "image_subject": "three ducks"},
    "4": {"word": "Vier Autos",     "image_subject": "four toy cars"},
    "5": {"word": "Fünf Sterne",    "image_subject": "five yellow stars"},
    "6": {"word": "Sechs Bälle",    "image_subject": "six colorful balls"},
    "7": {"word": "Sieben Fische",  "image_subject": "seven fish"},
    "8": {"word": "Acht Blumen",    "image_subject": "eight flowers"},
    "9": {"word": "Neun Marienkäfer","image_subject": "nine ladybugs"},
}
# Default ElevenLabs voice id for number TTS (overridable in settings.numbers_tts.voice_id)
DEFAULT_NUMBER_VOICE_ID = "21m00Tcm4TlvDq8ikWAM"

# ── Multi-track audio model ────────────────────────────────────────────────
# Each entry (letter or number) has a `tracks` dict keyed by kind:
#   { "FX": {"file": "x.mp3", "enabled": true, "prompt": "..."}, "DE": {...} }
# Sets carry a `track_order` list describing playback order + per-kind enable:
#   [{"kind": "FX", "enabled": true}, {"kind": "DE", "enabled": true}, ...]
TRACK_KINDS = ("FX", "DE", "EN")
TRACK_KIND_META = {
    "FX": {"label": "Effekt",   "short": "FX", "generator": "sfx"},
    "DE": {"label": "Deutsch",  "short": "DE", "generator": "tts", "lang": "de"},
    "EN": {"label": "Englisch", "short": "EN", "generator": "tts", "lang": "en"},
}
DEFAULT_TRACK_ORDER = [
    {"kind": "FX", "enabled": True},
    {"kind": "DE", "enabled": True},
    {"kind": "EN", "enabled": False},
]
# Default voices per language. Can be overridden via settings.tts_voices.
DEFAULT_TTS_VOICES = {
    "de": DEFAULT_NUMBER_VOICE_ID,      # Rachel (existing default)
    "en": "pNInz6obpgDQGcFmaJgB",       # Adam
}
# ── Languages and their voices (FUNK-85) ───────────────────────────────────
# settings.voice_languages is the one source for every spoken track: per language code its label,
# ElevenLabs voice and model. The track kind is the code in capitals (de → DE). tts_voices and
# numbers_tts stay as copies for older versions (rollback), never read for generation.
# eleven_multilingual_v2 guesses the language from the text, so one-word texts ("Ball", "Bär") came out
# English; models that take language_code are told the language.
TTS_MODEL_DEFAULT = "eleven_v4"
TTS_MODELS = {                          # model id → label; the ones in TTS_MODELS_WITH_LANGUAGE take language_code
    "eleven_v4": "Eleven v4 (beste Qualität)",
    "eleven_flash_v2_5": "Flash v2.5 (schnell, halber Preis)",
    "eleven_multilingual_v2": "Multilingual v2 (alt: rät die Sprache)",
}
TTS_MODELS_WITH_LANGUAGE = {"eleven_v4", "eleven_v4_turbo", "eleven_v3", "eleven_v3_conversational",
                            "eleven_flash_v2_5", "eleven_turbo_v2_5"}
VOICE_LANGUAGE_LABELS = {"de": "Deutsch", "en": "Englisch", "fr": "Französisch", "it": "Italienisch",
                         "es": "Spanisch", "tr": "Türkisch", "hr": "Kroatisch", "sl": "Slowenisch"}
KNOWN_VOICE_NAMES = {DEFAULT_NUMBER_VOICE_ID: "Rachel (amerikanisch)", "pNInz6obpgDQGcFmaJgB": "Adam (amerikanisch)"}
KNOWN_VOICE_LANGS = {DEFAULT_NUMBER_VOICE_ID: "en", "pNInz6obpgDQGcFmaJgB": "en"}   # the defaults speak English (FUNK-89)
_LANG_CODE_RE = re.compile(r"^[a-z]{2}$")
_LANG_NAMES = {"german": "de", "deutsch": "de", "english": "en", "englisch": "en", "french": "fr", "französisch": "fr",
               "francais": "fr", "français": "fr", "italian": "it", "italienisch": "it", "spanish": "es", "spanisch": "es",
               "turkish": "tr", "türkisch": "tr", "croatian": "hr", "kroatisch": "hr", "slovenian": "sl", "slowenisch": "sl"}


def _voice_lang_code(label):
    """A voice's language as a two-letter code from the library ("de") or an account label ("DE", "German"),
    or "" if it is not clear: an unclear label never claims a foreign voice (FUNK-89)."""
    v = str(label or "").strip().lower()
    if _LANG_CODE_RE.match(v):
        return v
    return _LANG_NAMES.get(v, "")
_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9]{8,64}$")


def _normalize_tracks(entry, legacy_kind):
    """Ensure entry has a valid `tracks` dict. Synthesize from legacy `sound` once.

    `legacy_kind` is the kind to migrate a legacy `.sound` file into:
      - letters: "FX" (historically sound effects)
      - numbers: "DE" (historically German TTS)
    Does not strip the legacy `sound` key (kept for back-compat reads until
    a full save writes the new shape back).
    """
    tracks = entry.get("tracks")
    if not isinstance(tracks, dict):
        tracks = {}
        entry["tracks"] = tracks
    legacy_sound = entry.get("sound")
    if legacy_sound and legacy_kind not in tracks:
        tracks[legacy_kind] = {
            "file": legacy_sound,
            "enabled": True,
            "prompt": entry.get("_soundDesc", "") or "",
            "volume": 100,
        }
    # Drop any unknown kinds / malformed entries silently
    for k in list(tracks.keys()):
        if k not in TRACK_KINDS:
            del tracks[k]
            continue
        t = tracks[k]
        if not isinstance(t, dict):
            del tracks[k]
            continue
        t.setdefault("file", "")
        t.setdefault("enabled", True)
        t.setdefault("prompt", "")
        # Volume: 0-200 percent. Defaults to 100 (neutral). Clamp silently.
        try:
            v = int(t.get("volume", 100))
        except (TypeError, ValueError):
            v = 100
        t["volume"] = max(0, min(200, v))
    return entry


def _normalize_letter_entry(e):
    return _normalize_tracks(e, "FX")


# ── Entry ids (FUNK-72) ──
# Every letter entry carries an id, unique within its letter. The editor and the generation
# jobs find an entry by it, never by word or position: a word can change or repeat, and the
# list can be reordered while a job runs.
_ENTRY_ID = re.compile(r"[A-Za-z0-9_-]{6,40}")


def _ensure_entry_ids(entries):
    """Give every entry a valid id that no other entry in the list has. True if any changed."""
    if not isinstance(entries, list):
        return False
    valid = [e.get("id") for e in entries
             if isinstance(e, dict) and isinstance(e.get("id"), str) and _ENTRY_ID.fullmatch(e["id"])]
    reserved = set(valid)
    taken, changed = set(), False
    for e in entries:
        if not isinstance(e, dict):
            continue
        eid = e.get("id")
        if not (isinstance(eid, str) and _ENTRY_ID.fullmatch(eid)) or eid in taken:
            eid = uuid.uuid4().hex[:10]
            while eid in reserved or eid in taken:
                eid = uuid.uuid4().hex[:10]
            e["id"] = eid
            changed = True
        taken.add(eid)
    return changed


def _ensure_all_entry_ids():
    """Ids for every letter entry of every set (startup, after an import). True if any changed."""
    changed = False
    for s in (settings.get("sets") or {}).values():
        if not isinstance(s, dict):
            continue
        for cfg in (s.get("letters") or {}).values():
            if isinstance(cfg, dict) and _ensure_entry_ids(cfg.get("entries")):
                changed = True
    return changed


def _normalize_number_entry(n):
    return _normalize_tracks(n, "DE")


def _add_legacy_sound_alias(entry, preferred_kind):
    """Back-compat: expose `sound` + `_soundDesc` keys synthesized from `tracks`
    so the pre-multi-track UI continues to work. Returns the entry.

    Prefers `preferred_kind` (FX for letters, DE for numbers). Falls back to
    any other track so a legacy client still sees *something* selected.
    """
    tracks = entry.get("tracks") or {}
    chosen = None
    if preferred_kind in tracks and tracks[preferred_kind].get("file"):
        chosen = tracks[preferred_kind]
    else:
        for k in TRACK_KINDS:
            if k in tracks and tracks[k].get("file"):
                chosen = tracks[k]
                break
    if chosen:
        entry["sound"] = chosen.get("file", "")
        if chosen.get("prompt"):
            entry["_soundDesc"] = chosen["prompt"]
    return entry


def _strip_legacy_sound(entry):
    """After tracks are in place, drop the legacy `sound` + `_soundDesc` keys."""
    entry.pop("sound", None)
    entry.pop("_soundDesc", None)
    return entry


def _normalize_track_order(order):
    """Ensure order is a list of {kind, enabled} with every known kind present."""
    if not isinstance(order, list):
        order = []
    seen = set()
    out = []
    for cfg in order:
        if not isinstance(cfg, dict):
            continue
        kind = cfg.get("kind")
        if kind in TRACK_KINDS and kind not in seen:
            seen.add(kind)
            out.append({"kind": kind, "enabled": bool(cfg.get("enabled", True))})
    for default in DEFAULT_TRACK_ORDER:
        if default["kind"] not in seen:
            out.append({"kind": default["kind"], "enabled": default["enabled"]})
    return out


def _active():
    """(the active set's id, its full dict: metadata + letters + numbers + track_order). Both are of one set:
    the first one while the active one is just being deleted."""
    set_id = settings.get("active_set", "")
    sets = dict(settings.get("sets", {}))       # as it is now
    return (set_id, sets[set_id]) if set_id in sets else next(iter(sets.items()), (set_id, {}))


def _get_active_set_cfg():
    return _active()[1]


def _get_active_track_order():
    """Return normalized track_order of the active set."""
    return _normalize_track_order(_get_active_set_cfg().get("track_order"))


def _voice_profile(lang):
    """What a spoken track in this language is made with (FUNK-85): {lang, voice_id, voice_name, model}."""
    lang = (lang or "de").lower()
    cfg = (settings.get("voice_languages") or {}).get(lang) or {}
    voice_id = cfg.get("voice_id") or DEFAULT_TTS_VOICES.get(lang, DEFAULT_NUMBER_VOICE_ID)
    model = cfg.get("model") if cfg.get("model") in TTS_MODELS else TTS_MODEL_DEFAULT
    return {"lang": lang, "voice_id": voice_id, "model": model,
            "voice_name": cfg.get("voice_name") or KNOWN_VOICE_NAMES.get(voice_id, "")}


def _voice_native(lang, cfg):
    """True/False if the language the chosen voice speaks is known (FUNK-89), else None."""
    vid = (cfg or {}).get("voice_id") or DEFAULT_TTS_VOICES.get(lang, DEFAULT_NUMBER_VOICE_ID)
    spoken = (cfg or {}).get("voice_language") if (cfg or {}).get("voice_id") else None
    spoken = spoken or KNOWN_VOICE_LANGS.get(vid)
    return None if not spoken else spoken == lang


def _profile_for_kind(kind):
    """The voice profile of a spoken track kind (DE/EN), or None for FX."""
    meta = TRACK_KIND_META.get(kind, {})
    if meta.get("generator") != "tts":
        return None
    return _voice_profile(meta.get("lang", "de"))


def _voice_for_kind(kind):
    """ElevenLabs voice id for a TTS kind (DE/EN). Returns None for non-TTS kinds."""
    p = _profile_for_kind(kind)
    return p["voice_id"] if p else None


def _collect_playable_files(entry, order=None):
    """Resolve entry + track_order (None: the active set's) into a list of (path, volume_pct)."""
    return [(path, vol) for _, path, vol in _playable_tracks(entry, order)]


def _playable_tracks(entry, order=None):
    """The same with the kind of each track: a list of (kind, path, volume_pct)."""
    if order is None:
        order = _get_active_track_order()
    tracks = entry.get("tracks") or {}
    files = []
    for cfg in order:
        if not cfg.get("enabled", True):
            continue
        t = tracks.get(cfg["kind"])
        if not t or not t.get("enabled", True):
            continue
        fname = t.get("file")
        if not fname:
            continue
        path = os.path.join(SOUNDS_DIR, fname)
        if os.path.exists(path):
            try:
                vol = int(t.get("volume", 100))
            except (TypeError, ValueError):
                vol = 100
            files.append((cfg["kind"], path, max(0, min(200, vol))))
    return files


# AI generation jobs tracking
gen_jobs = {}  # {job_id: {type, kind, word, status, filename, started, finished, error, error_code, error_detail}}
BOOT_ID = uuid.uuid4().hex[:12]   # this server process: a page sees from it that the server restarted (jobs are in memory)
gen_ops = {}               # a page's id of a start → its job (FUNK-130); kept longer than the jobs
GEN_OPS_KEEP = 3000
GEN_JOBS_KEEP = 300        # finished jobs kept for the activity list (FUNK-72); running ones always stay


def _attribution(bound, provider):
    if not bound or not bound.get(provider):
        return {}
    return {"account_id": bound[provider], "account_name": bound.get("_names", {}).get(provider)}


def _register_job(job):
    """Add a generation job; forget the oldest finished ones beyond GEN_JOBS_KEEP."""
    gen_jobs[job["id"]] = job
    done = [j for j in gen_jobs.values() if j.get("status") in ("done", "error")]
    for j in sorted(done, key=lambda j: j.get("finished") or j.get("started") or 0)[:max(0, len(done) - GEN_JOBS_KEEP)]:
        gen_jobs.pop(j["id"], None)
        if _job_open(j):
            _forgotten_open.add(j.get("filename"))
    return job


_forgotten_open = set()     # files of forgotten jobs that a page may still offer for review (FUNK-137)


def _job_open(j):
    """Runs, or its file waits for review."""
    return j.get("status") in ("queued", "generating") or bool((j.get("target") or j.get("held_target")) and not j.get("applied"))


def _open_job_names():
    return _forgotten_open | {j.get("filename") for j in gen_jobs.values() if _job_open(j)}


# AI request/response log: the newest AI_LOG_MAX entries, kept in DATA_DIR/ai-log.jsonl so a restart or a
# roll does not empty "KI-Anfragen & Antworten" (FUNK-90). Prompts and short answers only, never keys.
ai_log = []
AI_LOG_MAX = 200
AI_LOG_LINE_MAX = 64 * 1024
_ai_log_refresh = threading.Event()
AI_LOG_PATH = os.path.join(DATA_DIR, "ai-log.jsonl")
_ai_log_lock = threading.Lock()          # guards the in-memory list only: entries come from the loop and workers
_ai_log_lines = 0                        # lines in the file (writer thread only); rewritten to the newest at 2 × MAX
_ai_log_queue = queue.Queue(maxsize=1000)  # entries for the one writer thread: no disk I/O on the request path
_ai_log_writer = None
_ai_log_writer_lock = threading.Lock()
_ai_log_tail_checked = False             # writer: the file's last byte was checked (a crash can leave no newline)
_ai_log_saved = []                       # writer: the newest entries already in the file (compaction source)


def load_settings():
    global settings, current_volume
    if os.path.exists(SETTINGS_PATH):
        with open(SETTINGS_PATH) as f:
            settings = json.load(f)
    _keep_sets("start")                         # FUNK-114: as read, before a migration of a new version changes them
    # Migrate old flat format → sets format
    if "letters" in settings and "sets" not in settings:
        _migrate_to_sets()
    _ensure_numbers_defaults()
    _migrate_to_tracks_v2()
    _migrate_sz_letter()
    if _ensure_voice_languages():               # FUNK-85
        try:
            save_settings()
            print("[migrate] voice_languages created", flush=True)
        except Exception as e:
            print(f"[migrate] voice_languages not saved: {e}", flush=True)
    if _ensure_all_entry_ids():                 # FUNK-72: entries are found by id
        try:
            save_settings()
            print("[migrate] letter entries got ids", flush=True)
        except Exception as e:
            print(f"[migrate] entry ids not saved: {e}", flush=True)
    _migrate_favorites()                        # FUNK-117: by those ids
    current_volume = settings.get("volume", 100)
    return settings


def _move_sz_letters(s):
    """One set: the entries under a legacy ß key move to ß, after those it has. Yields (legacy key, enabled
    ß entries before them, how many moved)."""
    letters = s.get("letters") if isinstance(s, dict) else None
    if not isinstance(letters, dict):
        return
    for legacy in keymap.LEGACY_SZ_KEYS:
        if legacy not in letters:
            continue
        old = letters.pop(legacy) or {}
        cur = letters.setdefault("ß", {"entries": []})
        before = sum(1 for e in cur.get("entries", []) if e.get("enabled", True))
        cur.setdefault("entries", []).extend(old.get("entries") or [])
        yield legacy, before, len(old.get("entries") or [])


def _migrate_sz_letter():
    """Move ß content stored under "SS" (ß.upper()) or "ẞ" before FUNK-46 to "ß".

    Only the API could write it there (the Letters tab had no ß card), but it
    would be unreachable now. Entries already under ß come first; a blacklist is
    merged. An older image ignores the "ß" key, so a rollback loses nothing.
    """
    active = settings.get("active_set")
    shift = {}   # legacy key → enabled ß entries before its own in the active set (favorites index those)
    for sid, s in (settings.get("sets") or {}).items():
        for legacy, before, n in _move_sz_letters(s):
            if sid == active:
                shift[legacy] = before
            print(f"[migrate] set {sid}: {n} ß entries moved from {legacy} to ß", flush=True)
    favs = settings.get("favorites")
    for fav in favs if isinstance(favs, list) else []:
        if isinstance(fav, dict) and fav.get("letter") in keymap.LEGACY_SZ_KEYS:
            if isinstance(fav.get("entry_index"), int):
                fav["entry_index"] += shift.get(fav["letter"], 0)
            fav["letter"] = "ß"
    blacklist = settings.get("blacklist")
    if isinstance(blacklist, dict):
        for legacy in keymap.LEGACY_SZ_KEYS:
            if legacy in blacklist:
                words = list(blacklist.get("ß") or [])
                words += [w for w in (blacklist.pop(legacy) or []) if w not in words]
                blacklist["ß"] = words


def _migrate_to_tracks_v2():
    """Migrate legacy {sound: "x.mp3"} entries → {tracks: {KIND: {...}}}.

    Letters migrate legacy sound → FX (sound effects).
    Numbers migrate legacy sound → DE (German TTS).
    Each set also gets a default track_order if missing.
    Runs at most once per entry — once `tracks` exists, this is a no-op.
    """
    changed = False
    sets = settings.get("sets", {})
    for set_id, set_data in sets.items():
        # Set-level: track_order
        if "track_order" not in set_data:
            set_data["track_order"] = [dict(c) for c in DEFAULT_TRACK_ORDER]
            changed = True
        # Letters
        for letter_cfg in set_data.get("letters", {}).values():
            for entry in letter_cfg.get("entries", []):
                had_tracks = "tracks" in entry
                _normalize_letter_entry(entry)
                if entry.get("sound"):
                    _strip_legacy_sound(entry)
                    changed = True
                elif not had_tracks:
                    # Blank entry, just added tracks:{} — record it but no data change
                    pass
        # Numbers
        for digit_cfg in set_data.get("numbers", {}).values():
            had_tracks = "tracks" in digit_cfg
            _normalize_number_entry(digit_cfg)
            if digit_cfg.get("sound"):
                _strip_legacy_sound(digit_cfg)
                changed = True
    # tts_voices default block
    if "tts_voices" not in settings:
        settings["tts_voices"] = dict(DEFAULT_TTS_VOICES)
        changed = True
    if changed:
        try:
            save_settings()
            print("[migrate] tracks v2: settings.json rewritten", flush=True)
        except Exception as e:
            print(f"[migrate] failed: {e}", flush=True)


def _ensure_voice_languages():
    """settings.voice_languages from the older tts_voices (FUNK-85); True if it changed. The voices stay
    what they were: the parent picks new ones (with free previews) in Einstellungen."""
    vl = settings.get("voice_languages")
    if isinstance(vl, dict) and vl:
        return False
    old = settings.get("tts_voices") or {}
    out = {}
    for lang in ("de", "en"):
        vid = old.get(lang) or DEFAULT_TTS_VOICES[lang]
        out[lang] = {"label": VOICE_LANGUAGE_LABELS[lang], "voice_id": vid,
                     "voice_name": KNOWN_VOICE_NAMES.get(vid, ""), "model": TTS_MODEL_DEFAULT}
    settings["voice_languages"] = out
    return True


def _ensure_numbers_defaults():
    """Seed `numbers` block into every set if missing. Ships metadata only — sound/image files are generated later via the web UI."""
    changed = False
    for set_data in settings.get("sets", {}).values():
        changed = _seed_numbers(set_data) or changed
    if "numbers_tts" not in settings:
        settings["numbers_tts"] = {"voice_id": DEFAULT_NUMBER_VOICE_ID}
        changed = True
    if changed:
        try:
            save_settings()
        except Exception as e:
            print(f"[settings] failed to persist numbers defaults: {e}", flush=True)


def _seed_numbers(set_data):
    """The digits a set does not have yet, without sounds and pictures. True if any was added."""
    changed = False
    nums = set_data.get("numbers")
    if nums is None:
        nums = set_data["numbers"] = {}
        changed = True
    for digit, default in DEFAULT_NUMBERS.items():
        if digit not in nums:
            nums[digit] = {
                "word": default["word"],
                "image_subject": default["image_subject"],
                "sound": "",
                "backgrounds": [],
            }
            changed = True
    return changed


def _migrate_to_sets():
    """Migrate old flat {letters: {A: {words, sounds, image}}} to sets format."""
    old = settings.pop("letters", {})
    new_letters = {}
    for letter, cfg in old.items():
        entries = []
        words = cfg.get("words", [])
        sounds = cfg.get("sounds", [])
        image = cfg.get("image", "")
        if words:
            for i, word in enumerate(words):
                entries.append({
                    "word": word,
                    "sound": sounds[i] if i < len(sounds) else (sounds[0] if sounds else ""),
                    "image": image,
                    "enabled": i == 0,
                })
        new_letters[letter] = {"entries": entries}
    settings["sets"] = {
        "default": {
            "name": "Standard",
            "description": "Migriert aus alter Konfiguration",
            "letters": new_letters,
        }
    }
    settings["active_set"] = "default"
    save_settings()


def save_settings():
    """Write settings.json. Everything is serialized *before* the file is touched.

    A lone Unicode surrogate from some request cannot be written as UTF-8: the
    file then uses ASCII escapes, which json.load reads back identically
    (FUNK-43 review). The write itself is crash-safe where the mount allows it
    (see _write_settings_bytes, FUNK-67).

    A save that fails leaves the file as it was (FUNK-111): a failure can come after the
    rename, too, and a file rewritten in place can be cut off. If that cannot be put back,
    it raises _SaveUncertain: the file may hold the new settings. What a failed save means
    for the settings in memory is the caller's part: see _saving and _keep.
    """
    with _settings_write_lock:              # the asyncio thread and the keyboard thread both save
        try:
            payload = (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        except UnicodeEncodeError:
            payload = (json.dumps(settings, indent=2, ensure_ascii=True) + "\n").encode("ascii")
        _check_save(payload)
        before = _settings_bytes()
        try:
            _write_settings_bytes(payload)
        except Exception as e:
            # a restore can report an error after its own rename: what counts is what the file holds
            if _settings_file_unchanged(before) or _restore_settings_file(before) or _settings_file_unchanged(before):
                raise
            raise _SaveUncertain(str(e)) from e


_UNSET = object()


class _SaveFailed(Exception):
    """Nothing was changed: not in memory, not in settings.json."""


class _SaveUncertain(Exception):
    """The save reported an error, and settings.json may hold the new settings."""


class _Refused(ValueError):
    """What the server does not take. The text is for the parent: German, what is wrong or what to do (FUNK-131)."""


_BAD_REQUEST = "Ungültige Anfrage. Bitte die Seite neu laden."


class _BadRequest(_Refused):
    """What no page of this version sends: the parent reads what to do, "detail" is for whoever wrote the request."""

    def __init__(self, detail):
        super().__init__(_BAD_REQUEST)
        self.detail = detail


# Their texts are written for the parent. Every other ValueError is Python's own (a body that is not JSON).
_REFUSALS = (_Refused, aiaccounts.TTSInputError, keymap.KeymapError, profiles.ProfileError, progress.ProgressError, quiz.QuizError, setbundle.BundleError)


def _refused(e):
    """The answer to a request that was refused with e (400)."""
    if not isinstance(e, _REFUSALS):
        e = _BadRequest(str(e)[:200])
    return web.json_response({"error": str(e), **({"detail": e.detail} if isinstance(e, _BadRequest) else {})}, status=400)


def _bad_request(detail):
    return _refused(_BadRequest(detail))


_NO_WORD = {"error": "Das Wort gibt es nicht mehr", "error_code": "entry_gone"}      # the page goes by the code
_NO_SET = {"error": "Das Set gibt es nicht mehr"}


def _no_key(provider):
    return f"Für {provider} ist kein Schlüssel hinterlegt. Mehr unter KI & Dienste."


_SAVE_FAILED = {"error": "Die Einstellungen konnten nicht gespeichert werden; nichts wurde geändert"}
_SAVE_UNCERTAIN = {"error": "Das Speichern meldete einen Fehler und ließ sich nicht zurücknehmen; die Änderung gilt jetzt. Bitte prüfen."}


@contextlib.contextmanager
def _saving(*slots, after=None):
    """The one way a request changes the settings (FUNK-111): the body's change and the save are one step, or
    nothing happens. slots name what the body sets: a key of settings, or (dict, key). The body replaces these
    values and never changes one in place: if it or the save fails, the old ones are put back (_SaveFailed).
    Only when settings.json may hold the change all the same does it stay (_SaveUncertain), as after a restart.
    after() runs when the change stands, outside the lock: announcements, runtime state."""
    uncertain = None
    with _settings_write_lock:              # the keyboard thread's changes (_keep) wait: none is lost by putting back
        old = [(d, k, d.get(k, _UNSET)) for d, k in (s if isinstance(s, tuple) else (settings, s) for s in slots)]
        try:
            yield
        except BaseException:
            _put_back(old)
            raise
        try:
            save_settings()
        except _SaveUncertain as e:
            uncertain = e
            print(f"[settings] save failed and could not be undone, the change stands: {e}", flush=True)
        except Exception as e:
            _put_back(old)
            print(f"[settings] save failed, change undone: {e}", flush=True)
            raise _SaveFailed() from e
    if after:
        after()
    if uncertain:
        raise uncertain


def _put_back(old):
    for d, k, value in old:
        if d is settings and k == "keyboard_profiles":
            _set_customs(value)              # also drops the cache of the valid ones
        elif value is _UNSET:
            d.pop(k, None)
        else:
            d[k] = value


def _keep(**changes):
    """Change the settings for a key press: a key always does what it says (the volume down, the next set), also
    when nothing can be saved. The next save that works remembers it (FUNK-111)."""
    with _settings_write_lock:
        settings.update(changes)
        try:
            save_settings()
        except Exception as e:
            print(f"[settings] {', '.join(changes)} not saved, kept until the next save: {e}", flush=True)


def _save_ids():
    """New entry ids are saved when a page opens a set or letter (FUNK-72); reading works without it."""
    try:
        save_settings()
    except Exception as e:
        print(f"[settings] entry ids not saved: {e}", flush=True)


_PROTECTED = "Antwort enthielt geschützte Daten und wurde nicht gesendet."
# Some handlers translate save failures into their own responses after rollback.
# Remember a refusal for this request only, even when such a handler catches it.
_save_blocked = contextvars.ContextVar("save_blocked", default=False)


def _check_save(payload):
    try:
        ai_accounts.check_output(payload)
    except aiaccounts.ProtectedData:
        _save_blocked.set(True)
        raise


@web.middleware
async def _protect_response(request, handler):
    """Check buffered output last, including cache hits and error responses.
    SSE checks each event at write time. FileResponse streams bypass this
    middleware. Generated audio and image bytes are checked before storage.
    """
    token = _save_blocked.set(False)
    try:
        try:
            response = await handler(request)
        except web.HTTPException as error:
            response = error
        if _save_blocked.get():
            raise aiaccounts.ProtectedData
        # ZIPs have their own final check, including the uncompressed manifest.
        if (isinstance(response, web.Response) and response.body is not None
                and response.content_type != "application/zip"):
            ai_accounts.check_output(response.body)
        if isinstance(response, web.HTTPException):
            raise response
        return response
    except aiaccounts.ProtectedData:
        return web.json_response({"error": _PROTECTED}, status=500)
    finally:
        _save_blocked.reset(token)


@web.middleware
async def _save_errors(request, handler):
    """A change that could not be saved answers 500 with the reason (FUNK-111); a body nobody can read, 400."""
    try:
        return await handler(request)
    except _SaveFailed:
        return web.json_response(_SAVE_FAILED, status=500)
    except _SaveUncertain:
        return web.json_response(_SAVE_UNCERTAIN, status=500)
    except _Refused as e:
        return _refused(e)
    except _NotNow as e:
        return web.json_response({"error": e.msg}, status=e.status)


_refs_seen = None       # what the sets, key maps and open jobs referred to at the last look (FUNK-137)
_refs_left = {}         # name → when it was seen to be referred to no more (time.monotonic)


def _note_refs():
    """Remember when a file name leaves the sets, key maps and open jobs: a page's "Rückgängig" may want it back soon,
    or a reviewed file is about to be put on its word."""
    global _refs_seen
    refs, now = _referenced_names() | _open_job_names(), time.monotonic()
    for name in (_refs_seen or set()) - refs:
        _refs_left[name] = now
    for name in [n for n, at in _refs_left.items() if n in refs or now - at > ARCHIVE_LEFT_S]:
        del _refs_left[name]
    _refs_seen = refs


def _authority(value, scheme):
    """Normalize one Host or URL authority, rejecting userinfo and ambiguous ports."""
    match = re.fullmatch(r"(\[[a-fA-F0-9:.]+\]|[a-zA-Z0-9.-]+)(?::([0-9]{1,5}))?", value)
    if not match or scheme not in ("http", "https"):
        raise ValueError
    host, port = match.groups()
    if host.startswith("["):
        host = str(ipaddress.IPv6Address(host[1:-1]))
    else:
        host = host.lower()
        for label in host.removesuffix(".").split("."):
            if not label or len(label) > 63 or label.startswith("-") or label.endswith("-"):
                raise ValueError
    port = int(port) if port else (443 if scheme == "https" else 80)
    if not 0 < port <= 65535:
        raise ValueError
    return host, port


def _allowed_host(request):
    """A rebinding request can have a matching Origin. Check Host without DNS."""
    try:
        value, = request.headers.getall("Host", [])
        host, _ = _authority(value, request.scheme)
    except ValueError:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        names = {"localhost", "hsb1", "hsb1.lan"}
        names.update(name.strip().lower().removesuffix(".")
                     for name in os.environ.get("FUNKEYKID_ALLOWED_HOSTS", "").split(","))
        return host.removesuffix(".") in names


def _same_origin(request):
    """DEPLOY.md specifies direct HTTP on 8081. Trust the connection scheme only,
    never forwarded headers. Absolute request targets must agree with the Host header."""
    try:
        host, = request.headers.getall("Host", [])
        scheme = request.scheme
        authority = _authority(host, scheme)
        target = request.raw_path
        if not target.startswith("/"):
            url = urlsplit(target)
            if url.scheme != scheme or _authority(url.netloc, scheme) != authority:
                return False
        header = "Origin" if "Origin" in request.headers else "Referer"
        if header not in request.headers:
            return True
        source, = request.headers.getall(header)
        if re.search(r"[\x00-\x20\x7f\\#]", source):
            return False
        if header == "Origin" and not re.fullmatch(r"https?://[^/?#]+", source, re.I):
            return False
        url = urlsplit(source)
        return url.scheme == scheme and _authority(url.netloc, scheme) == authority
    except ValueError:
        return False


@web.middleware
async def _check_writes(request, handler):
    """Check browser writes before any handler or side effect. Scripts may omit both headers."""
    unsafe = request.method not in ("GET", "HEAD", "OPTIONS")
    sensitive = request.path in ("/api/status", "/api/integrations/status", "/api/ai-accounts") or request.path.startswith("/api/ai-accounts/")
    if (unsafe or sensitive) and not _allowed_host(request):
        return web.json_response({"error": "Dieser Hostname ist nicht erlaubt."}, status=403)
    if unsafe:
        if not _same_origin(request):
            return web.json_response({"error": "Anfragen von anderen Seiten sind nicht erlaubt."}, status=403)
        if request.can_read_body:
            upload = request.match_info.handler in (api_upload_sound, api_upload_image, api_import_set_preview)
            expected = "multipart/form-data" if upload else "application/json"
            if len(request.headers.getall("Content-Type", [])) != 1 or request.content_type != expected:
                return web.json_response({"error": _BAD_REQUEST, "detail": f"expected {expected}"}, status=415)
    return await handler(request)


@web.middleware
async def _note_changes(request, handler):
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return await handler(request)
    _note_refs()            # also what came in without a request: a file a job or a fill run put on a word
    try:
        return await handler(request)
    finally:
        _note_refs()


def _settings_bytes():
    """What settings.json holds (None: there is none, or it cannot be read)."""
    try:
        with open(SETTINGS_PATH, "rb") as f:
            return f.read()
    except OSError:
        return None


_settings_write_lock = threading.RLock()   # serialize + write as one step: the newest snapshot is written last
ai_accounts = aiaccounts.Accounts(DATA_DIR, _settings_write_lock)
_settings_write_mode = None     # atomicwrite.RENAME or IN_PLACE: found on the first save, logged once


def _write_settings_bytes(payload):
    """Replace settings.json with payload, crash-safe where the mount allows it (FUNK-67).

    atomicwrite renames a fsynced temp file over it. On a single-file bind mount
    (hsb1 before FUNK-67) that is impossible, and it is rewritten in place as
    before; this process then stays in that mode.
    """
    global _settings_write_mode
    with _settings_write_lock:
        mode, why = atomicwrite.replace(SETTINGS_PATH, payload, in_place=_settings_write_mode == atomicwrite.IN_PLACE)
        if mode != _settings_write_mode:
            how = ("atomically (temp file + rename)" if mode == atomicwrite.RENAME
                   else f"in place: it cannot be renamed over ({why.strerror if why else 'single-file mount'})")
            print(f"[settings] settings.json is written {how}", flush=True)
        _settings_write_mode = mode


def get_active_set():
    """Return the active set's letters dict."""
    return _get_active_set_cfg().get("letters", {})


def get_enabled_entries(letter):
    """Get enabled entries for a letter in the active set."""
    letters = get_active_set()
    letter_cfg = letters.get(letter, {})
    return [e for e in letter_cfg.get("entries", []) if e.get("enabled", True)]


def _new_place():
    """The active set was switched: its words start from the beginning."""
    with _place_lock:
        _drop_place(_active()[0])


def _own_place(set_id):
    """With _place_lock held: the place belongs to this set from now on. One of another set is dropped
    (the switch is on its way to _new_place)."""
    global _place_set
    if _place_set not in (None, set_id):
        _drop_place(set_id)
    _place_set = set_id


def _drop_place(set_id):
    global letter_place, last_letter, number_cycle_index, last_number, _heard, _place_set
    letter_place, last_letter, number_cycle_index, last_number, _heard = {}, None, {}, None, None
    _place_set = set_id


# A key press reads the active set once (cfg, with _place_lock held) and takes everything from that one: its
# words, its numbers and its track order. The set may be switched, deleted or edited meanwhile.

def _entries(letter, cfg):
    """A letter's words at this moment: [(index, entry, is it on)]. Read once per press."""
    return [(i, e, e.get("enabled", True))
            for i, e in enumerate(list(cfg.get("letters", {}).get(letter, {}).get("entries", [])))]


def _order(cfg):
    return _normalize_track_order(cfg.get("track_order"))


def _spot(letter, entries):
    """Where the word played last of this letter is in these entries: its index, or half a step before the
    word that has its index now if it is gone. None if none was played."""
    if letter not in letter_place:
        return None
    word_id, index = letter_place[letter]
    if word_id is None:
        return index
    return next((i for i, e, _ in entries if e.get("id") == word_id), index - 0.5)


def _go(letter, index, entry, entries):
    """With _place_lock held: this word is the place, and what is heard. Returns its index among the enabled ones."""
    global last_letter, _heard
    word_id = entry.get("id")
    letter_place[letter] = (word_id, index)
    last_letter = letter
    _heard = ("word", letter, word_id, index)
    return sum(1 for i, _, on in entries if on and i < index)


def _hear(what, set_id):
    """Something that is no word is heard, while ``set_id`` is the active set."""
    global _heard
    with _place_lock:
        if _active()[0] == set_id:
            _own_place(set_id)
            _heard = what


def _heard_word(cfg):
    """With _place_lock held: (letter, entry, index among the enabled words) of the word heard last, or None
    if it was no word or is none any more."""
    if not _heard or _heard[0] != "word":
        return None
    _, letter, word_id, index = _heard
    for n, (i, e) in enumerate([(i, e) for i, e, on in _entries(letter, cfg) if on]):
        if e.get("id") == word_id if word_id is not None else i == index:
            return letter, e, n
    return None


def _again(cfg):
    """With _place_lock held: what plays once more what was heard last, or None."""
    kind, *what = _heard or (None,)
    if kind == "word":
        word = _heard_word(cfg)
        return functools.partial(_play_entry, *word, _order(cfg)) if word else None
    if kind == "number":
        digit, image = what
        num = cfg.get("numbers", {}).get(digit)
        if not num:
            return None
        images = [b.get("image", "") for b in _enabled_backgrounds(num)]     # the same picture while it is one of them
        idx = images.index(image) if image in images else 0
        return functools.partial(_show_number, digit, num, idx, images[idx] if images else "", _order(cfg))
    if kind == "key":
        return functools.partial(_play_key_sound, *what)
    if kind == "random":
        return functools.partial(play_sound_sequence, what)
    return None


def _all_entries(cfg):
    """The set's words at this moment, in the arrow keys' order, A to Z: {letter: entries}."""
    return {letter: _entries(letter, cfg) for letter in sorted(cfg.get("letters", {}))}


def _step(spots, here, delta):
    """Which of these spots (sorted) comes after ``here`` (delta > 0) or before it. Wraps around.
    With no place yet (None): the first one or the last one."""
    if here is None:
        return 0 if delta > 0 else len(spots) - 1
    n = bisect.bisect_right(spots, here) if delta > 0 else bisect.bisect_left(spots, here) - 1
    return n % len(spots)


# ── The place across a restart (FUNK-139) ────────────────────────────────────
# An update restarts funkeykid several times a day. Without this each letter began at its first word again, and
# Enter had nothing to repeat. A key press only changes the memory; the progress loop and SIGTERM write the file.

PLACE_SAVE_SECONDS = 10       # the place reaches the disk at most this long after a press
PLACE_BYTES_MAX = 256 * 1024
PLACE_INDEX_MAX = 100_000
PLACE_LETTERS_MAX = 200
_place_write_lock = threading.Lock()    # the progress loop and SIGTERM write: one at a time, the newest wins
_place_saved = None                     # what the file holds, as far as this run knows


def _place_payload():
    """The place as the file holds it."""
    with _place_lock:
        heard = list(_heard) if _heard else None
        if heard and heard[0] == "random":      # a name in the sounds folder, no path
            folder, name = os.path.split(heard[1])
            heard = ["random", name] if folder == SOUNDS_DIR else None
        doc = {"version": 1, "set": _place_set, "heard": heard, "letter": last_letter,
               "place": {letter: list(spot) for letter, spot in letter_place.items()},
               "digit": last_number, "pictures": dict(number_cycle_index)}
    return (json.dumps(doc) + "\n").encode("ascii")


def _place_save(timeout=-1):
    """Write the place if it changed. The key presses never wait for this: no lock of theirs is held meanwhile."""
    global _place_saved
    if not _place_write_lock.acquire(timeout=timeout):
        return False
    try:
        payload = _place_payload()
        if payload == _place_saved:
            return False
        atomicwrite.replace(PLACE_PATH, payload)
        _place_saved = payload
        return True
    finally:
        _place_write_lock.release()


def _place_tick(state, now):
    """One round of the progress loop."""
    if now >= state.get("place_at", now) and _place_payload() != _place_saved:
        state["place_at"] = now + PLACE_SAVE_SECONDS        # also after a write that failed
        _place_save()


def _place_keep():
    """The process ends. Never raises, and waits only for a write that is under way."""
    try:
        _place_save(timeout=2.0)
    except Exception as e:
        print(f"[place] not saved: {e!r}", flush=True)


def _place_index(v):
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= PLACE_INDEX_MAX


def _place_text(v, limit):
    return isinstance(v, str) and 0 < len(v) <= limit


def _place_spot(v):
    """A word's place as it is kept: (its id or None, its index then), or None if this is none."""
    if isinstance(v, list) and len(v) == 2 and (v[0] is None or _place_text(v[0], 200)) and _place_index(v[1]):
        return v[0], v[1]
    return None


def _place_heard(v):
    """What was heard last as it is kept, or None if this is nothing that can be played again."""
    kind, *what = v if isinstance(v, list) and v else (None,)
    if kind == "word" and len(what) == 3 and _place_text(what[0], 40) and _place_spot(what[1:]):
        return "word", what[0], *_place_spot(what[1:])
    if kind == "number" and len(what) == 2 and what[0] in NUMBER_KEYS and isinstance(what[1], str):
        return "number", what[0], what[1]
    if kind == "key" and len(what) == 2 and _place_text(what[0], 60):
        try:
            action = keymap.validate(what[1])
        except keymap.KeymapError:
            return None
        return ("key", what[0], action) if action["action"] in ("sound", "imgsound") else None
    if kind == "random" and len(what) == 1 and _safe_file(SOUNDS_DIR, what[0]) and os.path.basename(what[0]) == what[0]:
        return "random", os.path.join(SOUNDS_DIR, what[0])
    return None


def _place_load():
    """At start: go on where the keys were, if that was in the set that is active now."""
    global _place_saved
    print(f"[place] {_place_take_over()}", flush=True)
    _place_saved = _place_payload()     # nothing to write until a key changes it


def _place_take_over():
    """Take over what the file holds; what is no place is left out. Returns what to say."""
    global letter_place, last_letter, number_cycle_index, last_number, _heard, _place_set
    try:
        with open(PLACE_PATH, "rb") as f:
            raw = f.read(PLACE_BYTES_MAX + 1)
        doc = json.loads(raw) if len(raw) <= PLACE_BYTES_MAX else None
        json.dumps(doc, ensure_ascii=False).encode("utf-8")         # no half characters: printing them raises
    except FileNotFoundError:
        return "none kept, the words start from the beginning"
    except Exception as e:              # the next press writes it anew
        return f"unreadable, the words start from the beginning: {e!r}"
    if not isinstance(doc, dict) or doc.get("version") != 1:
        return "unknown, the words start from the beginning"
    with _place_lock:
        set_id = _active()[0]
        if not set_id or doc.get("set") != set_id:
            return "of another set, the words start from the beginning"
        places, pictures = doc.get("place"), doc.get("pictures")
        places = list(places.items())[:PLACE_LETTERS_MAX] if isinstance(places, dict) else []
        pictures = pictures if isinstance(pictures, dict) else {}
        letter, digit = doc.get("letter"), doc.get("digit")
        letter_place = {k: _place_spot(v) for k, v in places if _place_text(k, 40) and _place_spot(v)}
        last_letter = letter if isinstance(letter, str) and letter in letter_place else None     # a letter has its place
        number_cycle_index = {k: v for k, v in pictures.items() if k in NUMBER_KEYS and _place_index(v)}
        last_number = digit if digit in NUMBER_KEYS else None
        _heard = _place_heard(doc.get("heard"))
        _place_set = set_id
        return f"{set_id}: {len(letter_place)} letters, last {last_letter}, heard {' '.join(_heard[:2]) if _heard else None}"


def _navigate_flat(delta):
    """The next (+1) or previous (-1) word of the set. Wraps around."""
    with _place_lock:
        set_id, cfg = _active()
        letters = _all_entries(cfg)
        words = [((letter, i), e) for letter, entries in letters.items() for i, e, on in entries if on]
        if not words:
            return
        _own_place(set_id)
        here = None if last_letter is None else (last_letter, _spot(last_letter, letters.get(last_letter, [])))
        (letter, index), entry = words[_step([spot for spot, _ in words], here, delta)]
        entry_index = _go(letter, index, entry, letters[letter])
    _play_entry(letter, entry, entry_index, _order(cfg))


def _navigate_letter(delta):
    """The first word of the next (+1) or previous (-1) letter. Wraps A↔Z."""
    with _place_lock:
        set_id, cfg = _active()
        letters = {l: entries for l, entries in _all_entries(cfg).items() if any(on for _, _, on in entries)}
        if not letters:
            return
        _own_place(set_id)
        letter = list(letters)[_step(list(letters), last_letter, delta)]
        index, entry = next((i, e) for i, e, on in letters[letter] if on)
        entry_index = _go(letter, index, entry, letters[letter])
    _play_entry(letter, entry, entry_index, _order(cfg))


# Every stop and every new sequence bumps the generation: a sequence plays only while its
# generation is current. (A shared abort flag let a cut-short sequence play its next track
# once a newer sequence had reset the flag.) FUNK-39
_play_gen = 0
_play_lock = threading.Lock()


def stop_all_sounds():
    """Stop every sound. Returns the new generation: a sequence started right after owns it."""
    global _play_gen
    with _play_lock:
        _play_gen += 1
        gen = _play_gen
        procs = active_processes[:]
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            active_processes.remove(proc)
        except ValueError:
            pass
    return gen


_sequences = {}         # a sequence that starts or plays → its files: some are opened later (FUNK-137)


def play_sound_sequence(paths, gap_ms=120, on_done=None, voice=None, on_voice=None):
    """Play sound files back-to-back in a daemon thread. Stops when a newer sound starts.

    `paths` accepts either raw path strings (uses global volume) or
    (path, per_track_volume_pct) tuples — the per-track pct multiplies the
    global volume so users can trim quiet/loud clips individually.

    `gap_ms` is a small silence inserted between tracks so FX doesn't step on TTS.

    `on_done()` (FUNK-39) is called once when the sequence has ended, however it
    ended: played through, failed, or cut short by stop_all_sounds or a newer sound.

    `voice` is the index of the spoken track (FUNK-141). `on_voice(heard)` is called once when it is known
    whether it was heard: True when it has ended, False when the sequence was cut short before that. Not
    called if the spoken track failed or was muted, or no player could be started: then nothing is known.
    """
    # Normalize to list of (path, vol_pct) tuples
    norm = []
    for p in paths or ():
        if isinstance(p, (tuple, list)):
            norm.append((p[0], int(p[1]) if len(p) > 1 else 100))
        else:
            norm.append((p, 100))
    me = object()
    _sequences[me] = [str(p) for p, _ in norm]          # from now on, until it has ended or could not start
    try:
        _start_sequence(me, norm, gap_ms, on_done, voice, on_voice)
    except BaseException:
        _sequences.pop(me, None)
        raise


def _start_sequence(me, norm, gap_ms, on_done, voice=None, on_voice=None):
    # the generation comes with the stop, atomically: two sequences started at once never share one
    gen = stop_all_sounds()
    if not norm:
        _sequences.pop(me, None)
        if on_done:
            threading.Thread(target=on_done, daemon=True).start()
        return
    env = os.environ.copy()
    try:
        subprocess.run(
            ["pactl", "set-sink-volume", "@DEFAULT_SINK@", "100%"],
            env=env, timeout=2, capture_output=True,
        )
    except Exception:
        pass

    def _runner(file_list):
        waiting = on_voice is not None and voice is not None         # for the end of the spoken track
        # what the spoken track is started with: a later change is not heard in it. Until then the volume at the start
        voice_vol = current_volume * file_list[voice][1] if waiting else 0

        def said(heard):
            nonlocal waiting
            waiting = False
            try:
                on_voice(heard)
            except Exception as e:
                print(f"[sound] on_voice error: {e}", flush=True)

        try:
            for i, (p, vol_pct) in enumerate(file_list):
                if _play_gen != gen:
                    return
                # global × per-track scaling. paplay --volume units: 65536 = 100%.
                # Go up to 200% per track (131072); paplay clamps safely.
                pa_vol = int(current_volume / 100 * vol_pct / 100 * 65536)
                try:
                    proc = subprocess.Popen(
                        ["paplay", f"--volume={pa_vol}", str(p)],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        env=env,
                    )
                except Exception as e:
                    print(f"[sound] sequence error on {p}: {e}", flush=True)
                    waiting = False
                    return
                if i == voice:
                    voice_vol = pa_vol
                with _play_lock:
                    current = _play_gen == gen
                    if current:
                        active_processes.append(proc)
                if not current:          # stopped between start and registration
                    proc.terminate()
                    return
                failed = proc.wait()
                try:
                    active_processes.remove(proc)
                except ValueError:
                    pass
                if _play_gen != gen:     # cut short: what paplay answers to a stop says nothing about the sound
                    return
                if failed:
                    print(f"[sound] {os.path.basename(str(p))}: paplay ended with {failed}", flush=True)
                if waiting and i == voice:
                    if failed or voice_vol <= 0:
                        waiting = False
                    else:
                        said(True)
                if i < len(file_list) - 1 and gap_ms > 0:
                    time.sleep(gap_ms / 1000.0)
        finally:
            _sequences.pop(me, None)
            if waiting and _play_gen != gen and voice_vol > 0:       # cut short before the spoken track had ended
                said(False)
            if on_done:
                try:
                    on_done()
                except Exception as e:
                    print(f"[sound] on_done error: {e}", flush=True)

    threading.Thread(target=_runner, args=(norm,), daemon=True).start()


def play_sound(sound_file):
    global active_processes, current_volume
    if not os.path.exists(sound_file):
        print(f"[sound] Not found: {sound_file}", flush=True)
        return
    stop_all_sounds()
    pa_vol = int(current_volume / 100 * 65536)
    env = os.environ.copy()
    # Pin PipeWire sink to 100% before every play — prevents drift from affecting output.
    # Node-RED babycam is unaffected (controls VLC internal volume via telnet, not the sink).
    try:
        subprocess.run(
            ["pactl", "set-sink-volume", "@DEFAULT_SINK@", "100%"],
            env=env, timeout=2, capture_output=True,
        )
    except Exception:
        pass  # non-fatal — paplay still works, just at whatever sink level
    try:
        proc = subprocess.Popen(
            ["paplay", f"--volume={pa_vol}", str(sound_file)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env,
        )
        active_processes.append(proc)
        # Quick check if it failed immediately
        import time as _t
        _t.sleep(0.1)
        if proc.poll() is not None:
            _, stderr = proc.communicate()
            if stderr:
                print(f"[sound] paplay error: {stderr.decode()[:200]}", flush=True)
            else:
                print(f"[sound] paplay exited with code {proc.returncode}", flush=True)
    except Exception as e:
        print(f"[sound] Popen error: {e}", flush=True)


def change_volume(delta):
    _set_volume(lambda v: v + delta)


VOLUME_KEY_MAX = 100        # the default: no limit
VOLUME_KEY_MIN = 10


def _volume_key_max():
    """How loud a key can make it (FUNK-118)."""
    v = settings.get("volume_key_max")
    return v if isinstance(v, int) and not isinstance(v, bool) and VOLUME_KEY_MIN <= v <= VOLUME_KEY_MAX else VOLUME_KEY_MAX


def _set_volume(new):
    """A key changes the volume: new(the volume now). One step with what a page's settings write sets (FUNK-111).
    No key makes it louder than the parents' limit; one above it (set on the page) stays until a key lowers it."""
    global current_volume
    with _settings_write_lock:
        now = settings.get("volume", 100)               # a page's write may be ahead of current_volume
        level = current_volume = max(0, min(100, max(now, _volume_key_max()), new(now)))
        if level != now:
            _keep(volume=level)
        sse_broadcast("volume", {"volume": level})      # queued before a page can write the next one: never an old level after it
    print(f"[volume] {level}%", flush=True)
    if display:                                         # may wait for the network: outside the lock, with the level of now
        display.publish_volume(settings.get("volume", level))


def _play_entry(key_name, entry, entry_index, order):
    """Play an entry's tracks in this order: its set's, read together with it (a switch may have come since)."""
    _normalize_letter_entry(entry)
    word = entry.get("word", key_name)
    image = entry.get("image", "")

    files, voice = _playable_word(entry, order)
    first_sound = os.path.basename(files[0][0]) if files else ""
    print(f"[key] {key_name} → {word} ({len(files)} tracks, image={image})", flush=True)

    try:
        sse_broadcast("keypress", {
            "letter": key_name, "word": word, "sound": first_sound, "image": image,
            "entry_index": entry_index, "timestamp": time.time(),
        })
    except Exception as e:
        print(f"[sse] broadcast error: {e}", flush=True)

    if files:
        play_sound_sequence(files, voice=voice, on_voice=_word_counter())
    if display:
        display.publish_letter(key_name, word, image)


def _playable_word(entry, order):
    """A word's files in the order they play, and the index of the first spoken one (None: it has none)."""
    tracks = _playable_tracks(entry, order)
    voice = next((i for i, (kind, _, _) in enumerate(tracks)
                  if TRACK_KIND_META.get(kind, {}).get("generator") == "tts"), None)
    return [(path, vol) for _, path, vol in tracks], voice


def _replay_last():
    """Play again what was heard last. Moves no place."""
    with _place_lock:
        set_id, cfg = _active()
        _own_place(set_id)
        play = _again(cfg)
    if play:
        play()
    else:
        print("[key] nothing to play again", flush=True)


def _enabled_backgrounds(num):
    """A number's enabled backgrounds (cycled on repeated presses)."""
    return [b for b in num.get("backgrounds", []) if b.get("enabled", True)]


def _play_number(digit):
    """Play a number entry — tracks in set order, cycling background on repeat."""
    global last_number, _heard
    with _place_lock:
        set_id, cfg = _active()
        num = cfg.get("numbers", {}).get(digit)
        if not num:
            print(f"[num] {digit}: no config", flush=True)
            return
        _own_place(set_id)
        bgs = _enabled_backgrounds(num)
        idx, image = 0, ""
        if bgs:
            idx = (number_cycle_index.get(digit, 0) + (digit == last_number)) % len(bgs)
            number_cycle_index[digit] = idx
            image = bgs[idx].get("image", "")
        last_number = digit
        _heard = ("number", digit, image)
    _show_number(digit, num, idx, image, _order(cfg))


def _show_number(digit, num, idx, image, order):
    _normalize_number_entry(num)
    word = num.get("word", digit)
    files, voice = _playable_word(num, order)
    first_sound = os.path.basename(files[0][0]) if files else ""
    print(f"[num] {digit} → {word} ({len(files)} tracks, image={image})", flush=True)
    try:
        sse_broadcast("keypress", {
            "letter": digit, "word": word, "sound": first_sound, "image": image,
            "entry_index": idx, "timestamp": time.time(),
        })
    except Exception as e:
        print(f"[sse] broadcast error: {e}", flush=True)
    if files:
        play_sound_sequence(files, voice=voice, on_voice=_word_counter())
    if display:
        display.publish_letter(digit, word, image)


# Validated custom profiles, rebuilt on demand. Key presses read it from the listener
# thread, so rebuilding and every write of settings["keyboard_profiles"] hold the same
# lock: a rebuild never sees a half-written dict, and a write always clears whatever a
# concurrent rebuild produced (FUNK-63 review).
_customs_lock = threading.Lock()
_customs_cache = None


def _custom_profiles():
    """Valid custom keyboard profiles from settings (FUNK-63): {id: profile}. Read-only: copy to change."""
    global _customs_cache
    with _customs_lock:
        if _customs_cache is None:
            _customs_cache = profiles.customs(settings.get("keyboard_profiles"))
        return _customs_cache


def _set_customs(stored):
    """Replace the stored custom profiles (_UNSET: none) under the lock and drop the cache.
    Requests call it within _saving("keyboard_profiles"), which puts the old ones back the same way."""
    global _customs_cache
    with _customs_lock:
        if stored is _UNSET:
            settings.pop("keyboard_profiles", None)
        else:
            settings["keyboard_profiles"] = stored
        _customs_cache = None


def _customs_with(prof):
    return {**(settings.get("keyboard_profiles") or {}), prof["id"]: prof}


def _language():
    """Keyboard language (FUNK-64): settings["language"], migrated from keyboard_layout."""
    return profiles.language_of(settings)


def _default_profile():
    """What "Standard" means: the generic profile of language × PC/Mac × number pad."""
    return profiles.default_id(_language(), profiles.family_of(settings), profiles.numpad_of(settings))


def _selected_profile():
    """The profile choice as stored: a profile id or "default" (FUNK-64)."""
    return settings.get("keyboard_profile") or keymap.DEFAULT_PROFILE


def _keymap_profile():
    """The active keyboard profile id; an unknown or deleted one falls back to the BK03."""
    pid = _selected_profile()
    if pid == profiles.DEFAULT_ALIAS:
        pid = _default_profile()
    return pid if profiles.get(pid, _custom_profiles()) else keymap.DEFAULT_PROFILE


def _active_keymap(pid=None):
    """The key map of the active keyboard profile (FUNK-62): {key_id: action}."""
    return (settings.get("keymaps") or {}).get(pid or _keymap_profile()) or {}


def _key_aliases(pid=None):
    """{further id: key code} of the active keyboard profile (FUNK-106)."""
    prof = profiles.get(pid or _keymap_profile(), _custom_profiles())
    return profiles.aliases(prof) if prof else {}


def _resolve_press(key_name, raw_key, mods=(), without=None, pid=None):
    """(key_id, matched_id, action, code) for a press on one profile.

    ``code`` is the profile key behind an id it sends in another mode, else None. Shift+digit
    stays the favourite shortcut. ``without`` leaves one entry out: what the press would do if
    that entry were removed.
    """
    pid = pid or _keymap_profile()         # once: another thread may switch the keyboard meanwhile
    kid = keymap.key_id(raw_key, mods)
    aliases = _key_aliases(pid)
    if key_name.startswith("SHIFT_"):      # Shift alone is ignored by keymap.resolve (RESERVED)
        return kid, None, None, None
    km = _active_keymap(pid)
    if without:
        km = {k: v for k, v in km.items() if k != without}
    matched, action = keymap.resolve(km, raw_key, mods, aliases)
    return kid, matched, action, aliases.get(kid)


_pressed_at = float("-inf")     # the last press (time.monotonic): for a moment it holds the files it found (FUNK-137)


def handle_key(key_name, raw_key=None, mods=(), virtual=False):
    """Handle a key press: a key-map entry wins (FUNK-62), else the built-in behaviour.

    ``virtual`` presses (test keyboard, /api/press) behave the same, but never
    confirm a guessed key code: only the real keyboard can do that (FUNK-63).
    """
    global _pressed_at
    raw_key = raw_key or key_name
    if time.time() - startup_time < STARTUP_GRACE_SECONDS:
        return
    _pressed_at = time.monotonic()
    pid = _keymap_profile()                # the profile this press belongs to
    kid, matched, action, code = _resolve_press(key_name, raw_key, mods, pid=pid)
    has_content = bool(get_enabled_entries(key_name)) if action is None and len(key_name) <= 2 else False
    unassigned = keymap.is_unassigned(key_name, raw_key, action, has_content)
    # FUNK-106: META+X is the BK03's scissors key. Without an entry of its own the plain key
    # answers (as before), but the scissors count as a key without its own effect, not as the
    # letter: no press of X in the progress and no answer in the quiz (FUNK-107).
    stand_in = code is not None and matched not in (kid, code)
    print(f"[key] handle_key({key_name}, raw={raw_key}, id={kid})"
          + (f" → keymap {matched}: {keymap.describe(action)}" if action else "")
          + (" (no function)" if unassigned else "") + (f" ({code}: no own function)" if stand_in else ""), flush=True)
    if not virtual:
        _remember(keyboard_seen, kid)
    silent = kid if unassigned or stand_in else None      # what was sent; _seen_unassigned finds the key
    if not virtual:                     # FUNK-42: any real key keeps the play session going
        _progress_key(silent)           # FUNK-113: before the event that makes the page ask for the list
    elif silent:
        _remember(keymap_seen_unassigned, silent)
    sse_broadcast("rawkey", {
        "key": key_name, "raw": raw_key, "id": kid, "mods": list(keymap.canonical_mods(mods)),
        "matched": matched, "action": action, "describe": keymap.describe(action),
        "default": keymap.default_label(key_name, has_content), "unassigned": unassigned,
        "profile": pid, "code": code, "stand_in": stand_in, "virtual": virtual, "timestamp": time.time(),
    })
    if quiz_engine.active:              # FUNK-39: the quiz owns the keyboard while it runs
        if stand_in:                    # FUNK-107: the scissors key is no answer "X"
            quiz_engine.touch()
        else:
            _quiz_key(key_name, action, virtual)
        return
    counts = not virtual and not stand_in       # FUNK-40: the child's presses; test keys and the scissors do not count
    if counts:
        _progress_press(key_name, action)
    _counted_press.on = counts
    try:
        if action is not None:
            _run_keymap_action(matched, action)
        else:
            _handle_builtin(key_name)
    finally:
        _counted_press.on = False


def _handle_builtin(key_name):
    """Today's built-in key behaviour (unchanged by FUNK-62)."""
    # Space = stop
    if key_name == "SPACE":
        stop_all_sounds()
        sse_broadcast("keypress", {"letter": "SPACE", "word": "Stop", "sound": "", "image": "", "entry_index": 0, "timestamp": time.time()})
        return

    # Volume
    if key_name in ("EQUAL", "KPPLUS"):
        change_volume(10)
        return
    if key_name in ("MINUS", "KPMINUS"):
        change_volume(-10)
        return

    # Enter = what was heard last, again
    if key_name == "ENTER":
        _replay_last()
        return

    # Tab = toggle favorite for the word heard last
    if key_name == "TAB":
        _toggle_favorite()
        return

    # Arrow keys: LEFT/RIGHT = step through all sounds, UP/DOWN = jump by letter
    if key_name == "RIGHT":
        _navigate_flat(+1)
        return
    if key_name == "LEFT":
        _navigate_flat(-1)
        return
    if key_name == "DOWN":
        _navigate_letter(+1)
        return
    if key_name == "UP":
        _navigate_letter(-1)
        return

    # Shift+digit = play favorite (1..9 → 0..8, 0 → 9)
    if key_name.startswith("SHIFT_") and key_name[6:] in NUMBER_KEYS:
        d = key_name[6:]
        fav_idx = int(d) - 1 if d != "0" else 9
        _play_favorite(fav_idx)
        return

    # Digit alone = play number entry (word + sound + cycling bg)
    if key_name in NUMBER_KEYS:
        _play_number(key_name)
        return

    with _place_lock:
        set_id, cfg = _active()
        entries = _entries(key_name, cfg)
        words = [(i, e) for i, e, on in entries if on]
        if words:
            _own_place(set_id)
            # Position memory: the next word if it is the same letter again, the same word if returning to it
            spot = _spot(key_name, entries)
            same = key_name == last_letter
            index, entry = next((w for w in words if spot is None or w[0] > spot or (w[0] == spot and not same)), words[0])
            entry_index = _go(key_name, index, entry, entries)

    if not words:
        if settings.get("random_sounds_enabled"):
            _play_random_sound()
        return

    _play_entry(key_name, entry, entry_index, _order(cfg))


def _play_random_sound():
    """Play one random enabled track of the active set."""
    all_sounds = []
    set_id, cfg = _active()
    for ldata in cfg.get("letters", {}).values():
        for e in ldata.get("entries", []):
            if not e.get("enabled"):
                continue
            _normalize_letter_entry(e)
            for t in (e.get("tracks") or {}).values():
                if t.get("enabled", True) and t.get("file"):
                    p = os.path.join(SOUNDS_DIR, t["file"])
                    if os.path.exists(p):
                        all_sounds.append(p)
    if all_sounds:
        path = random.choice(all_sounds)
        _hear(("random", path), set_id)
        play_sound_sequence([path])


# ── Key map actions (FUNK-62) ────────────────────────────────────────────────

keymap_seen_unassigned = {}   # key_id → last virtual press time: no function (in memory; real ones: letter_progress)
keyboard_seen = {}            # key_id → last physical press time: confirms guessed codes (FUNK-63)
SEEN_MAX = 300                # /api/press can invent ids: keep both maps bounded


def _remember(seen, kid):
    seen.pop(kid, None)
    seen[kid] = time.time()
    while len(seen) > SEEN_MAX:
        seen.pop(next(iter(seen)))
_muted_from = None            # volume before "Stumm" (func mute)


def _toggle_mute():
    global _muted_from
    if current_volume > 0:
        stop_all_sounds()          # a running paplay keeps its own volume: silence it now

    def toggled(volume):
        global _muted_from
        if volume > 0:
            _muted_from = volume
            return 0
        back, _muted_from = _muted_from or 50, None
        return back
    _set_volume(toggled)


def _activate_next_set():
    with _settings_write_lock:              # never counted from a switch that is taken back (its save failed)
        sets = settings.get("sets", {})
        ids = list(sets)
        if len(ids) < 2:
            return
        cur = settings.get("active_set")
        nxt = ids[(ids.index(cur) + 1) % len(ids)] if cur in ids else ids[0]
        name = sets[nxt].get("name", nxt)
        _keep(active_set=nxt)
    _new_place()
    print(f"[keymap] next set → {nxt} ({name})", flush=True)
    sse_broadcast("active_set", {"active_set": nxt, "name": name})
    sse_broadcast("keypress", {"letter": "★", "word": name, "sound": "", "image": "", "entry_index": 0, "timestamp": time.time()})


_KEYMAP_FUNCS = {
    "volup": lambda: change_volume(10),
    "voldown": lambda: change_volume(-10),
    "mute": _toggle_mute,
    "stop": lambda: _handle_builtin("SPACE"),
    "replay": lambda: _replay_last(),
    "fav": lambda: _toggle_favorite(),
    "nextset": _activate_next_set,
    "random": lambda: _play_random_sound(),
    "prevsound": lambda: _navigate_flat(-1),
    "nextsound": lambda: _navigate_flat(+1),
    "prevletter": lambda: _navigate_letter(-1),
    "nextletter": lambda: _navigate_letter(+1),
    "quiz": lambda: _quiz_toggle(),
}


def _run_keymap_action(kid, action):
    kind = action.get("action")
    if kind == "none":
        return
    if kind == "letter":
        _handle_builtin(action["letter"])
        return
    if kind == "func":
        fn = _KEYMAP_FUNCS.get(action.get("func"))
        if fn:
            fn()
        return
    if kind in ("sound", "imgsound"):
        action = dict(action)
        _hear(("key", kid, action), _active()[0])
        _play_key_sound(kid, action)


def _play_key_sound(kid, action):
    """A key's own sound, with its picture if it has one."""
    shown = action.get("action") == "imgsound"
    path = os.path.join(SOUNDS_DIR, action.get("file", ""))
    image = action.get("image", "") if shown else ""
    word = action.get("word", "") if shown else ""
    if os.path.exists(path):
        play_sound_sequence([(path, action.get("volume", 100))])
    else:
        print(f"[keymap] {kid}: sound file missing: {action.get('file')}", flush=True)
    sse_broadcast("keypress", {"letter": "", "word": word or kid, "sound": action.get("file", ""),
                               "image": image, "entry_index": 0, "timestamp": time.time()})
    if display and shown:
        display.publish_letter("", word, image)


# ── Progress per letter (FUNK-40) ────────────────────────────────────────────
# The counters live in progress.py (pure, own lock). This feeds them presses and
# quiz results from the real keyboard, keeps settings["progress"] in step and
# pushes changes to the parent page.

PROGRESS_SAVE_SECONDS = 10    # counts reach settings.json at most this long after a press
PROGRESS_SSE_SECONDS = 1      # the parent page gets changes at most this often

letter_progress = progress.Progress(keymap.LETTER_TARGETS)
_progress_saved_rev = 0       # the rev that settings.json holds


def _progress_key(silent=None):
    """A key from the real keyboard, counted or not: the play session goes on (FUNK-42).
    ``silent``: its id if it has no effect of its own (FUNK-113)."""
    try:
        letter_progress.key(silent)
    except Exception as e:          # counting must never break a key press
        print(f"[progress] key not counted: {e}", flush=True)


def _progress_press(key_name, action):
    """Count a press outside the quiz: its letter or digit (a key-map letter key counts for
    the letter it plays). Other keys are not counted."""
    if action is None:
        letter = key_name
    elif action.get("action") == "letter":
        letter = action.get("letter")
    else:
        return
    try:
        letter_progress.press(letter)
    except Exception as e:          # counting must never break a key press
        print(f"[progress] press not counted: {e}", flush=True)


_counted_press = threading.local()      # .on while this thread does what a counted press does (handle_key)


def _word_counter():
    """What counts whether the word that plays now is heard (FUNK-141); None if no counted press plays it."""
    return _progress_word if getattr(_counted_press, "on", False) else None


def _progress_word(heard):
    try:
        letter_progress.word(heard)
    except Exception as e:          # counting must never break what plays
        print(f"[progress] word not counted: {e}", flush=True)


def _progress_quiz_result(letter, right, first_try, origin):
    """quiz.Quiz result hook: a question ended. Only answers from the real keyboard count."""
    if origin != "keyboard":
        return
    try:
        letter_progress.quiz_result(letter, right, first_try)
    except Exception as e:
        print(f"[progress] quiz result not counted: {e}", flush=True)


def _progress_save():
    """Write the counters to settings.json if they changed since the last write.

    Export, assign and write happen under the settings write lock, so of two
    writers the later one always writes the newer counts. Returns True if written.
    """
    global _progress_saved_rev
    with _settings_write_lock:
        rev, data = letter_progress.export()
        if rev == _progress_saved_rev:
            return False
        settings["progress"], settings["heard"] = data, letter_progress.export_heard()
        save_settings()
        _progress_saved_rev = rev
        return True


def _progress_tick(state, day, now):
    """One round of the progress loop. Push a change to the parent page (SSE "progress"),
    also a new day, so an open page does not keep yesterday's "heute"; save at most every
    PROGRESS_SAVE_SECONDS. ``state`` carries what was sent and when it was saved."""
    letter_progress.roll_day()          # also while nobody plays: drop past days, new rev for the new day
    rev = letter_progress.rev
    if rev != state["sent"] or day != state["day"]:
        state["sent"], state["day"] = rev, day
        sse_broadcast("progress", letter_progress.snapshot())
    if rev != _progress_saved_rev and now - state["saved_at"] >= PROGRESS_SAVE_SECONDS:
        state["saved_at"] = now
        _progress_save()


def _progress_loop():
    state = {"sent": letter_progress.rev, "day": time.strftime("%Y-%m-%d"), "saved_at": time.monotonic()}
    while True:
        time.sleep(PROGRESS_SSE_SECONDS)
        try:
            _progress_tick(state, time.strftime("%Y-%m-%d"), time.monotonic())
        except Exception as e:      # a full disk must not end the loop: the next round retries
            print(f"[progress] not saved: {e}", flush=True)
        try:
            _keyboard_seen_tick(state, time.monotonic(), time.time())
        except Exception as e:
            print(f"[keyboard] last seen not saved: {e!r}", flush=True)
        try:
            _place_tick(state, time.monotonic())
        except Exception as e:
            print(f"[place] not saved: {e!r}", flush=True)
        if time.monotonic() >= state.get("vault_check", 0):
            state["vault_check"] = time.monotonic() + 3600
            try:
                ai_accounts.purge()
            except OSError:
                print("[vault] expired accounts could not be removed", flush=True)
        _sets_day_tick(state, time.strftime("%Y-%m-%d"), time.monotonic())


def _progress_start():
    """At start: take over the saved counters and start the loop."""
    letter_progress.load(settings.get("progress"), settings.get("heard"))
    settings["progress"] = letter_progress.export()[1]     # the keys exist from now on (only replaced, never added)
    settings["heard"] = letter_progress.export_heard()
    threading.Thread(target=_progress_loop, daemon=True, name="progress").start()


# ── Quiz (FUNK-39) ───────────────────────────────────────────────────────────
# The game logic lives in quiz.py (a pure state machine); this wires it to the
# active set, the speakers, the Pixoo, SSE and settings.json.

QUIZ_SOUNDS_DIR = os.path.join(tempfile.gettempdir(), "funkeykid-quiz")
QUIZ_COLORS = {"question": "#FFFFFF", "help": "#00C8FF", "right": "#00CC44", "revealed": "#FF9900", "done": "#FFCC00"}
# built-in keys that keep a role during the quiz (layout-translated names → function)
QUIZ_BUILTIN_KEYS = {"ENTER": "replay", "SPACE": "stop", "EQUAL": "volup", "KPPLUS": "volup",
                     "MINUS": "voldown", "KPMINUS": "voldown"}


def _write_quiz_jingles():
    """The quiz's built-in jingles as WAV files (synthesized, so no assets are needed)."""
    os.makedirs(QUIZ_SOUNDS_DIR, exist_ok=True)
    for name in quiz.JINGLES:
        path = os.path.join(QUIZ_SOUNDS_DIR, f"{name}.wav")
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(quiz.jingle_wav(name))
        os.replace(tmp, path)


def _quiz_alphabet():
    """The letters a quiz may ask: A–Z, and Ä Ö Ü ß on a German keyboard."""
    return keymap.LETTERS if _language() == "de" else tuple("ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def _quiz_clip(tracks, kind):
    t = tracks.get(kind)
    if not isinstance(t, dict) or not t.get("enabled", True) or not t.get("file"):
        return None
    path = os.path.join(SOUNDS_DIR, t["file"])
    if not os.path.isfile(path):
        return None
    try:
        vol = max(0, min(200, int(t.get("volume", 100))))
    except (TypeError, ValueError):
        vol = 100
    return (path, vol)


def _quiz_entry(e):
    _normalize_letter_entry(e)
    tracks = e.get("tracks") or {}
    clips = {"word": _quiz_clip(tracks, "DE"), "sound": _quiz_clip(tracks, "FX")}
    files = _collect_playable_files(e)
    if not (clips["word"] or clips["sound"]) or not files:
        return None
    return {"word": e.get("word", ""), "image": e.get("image", ""), "clips": clips, "files": files}


def _quiz_pool(letters):
    """{letter: [entry]} of the active set: enabled entries with a word or sound file."""
    allowed = set(letters or ())
    pool = {}
    for letter in _quiz_alphabet():
        if allowed and letter not in allowed:
            continue
        entries = [x for x in (_quiz_entry(e) for e in get_enabled_entries(letter)) if x]
        if entries:
            pool[letter] = entries
    return pool


def _quiz_play(clips, on_done):
    paths = [(os.path.join(QUIZ_SOUNDS_DIR, f"{c}.wav"), 100) if isinstance(c, str) else c for c in clips]
    play_sound_sequence(paths, on_done=on_done)


_quiz_shown = None           # what the display got last: an open question is renewed, and logged once


def _quiz_show(kind, letter, word, image):
    # FUNK-41 adds the Pixoo reward animation here (kind == "right" / "done")
    global _quiz_shown
    what, before = (quiz_engine.round, kind, letter, word, image), _quiz_shown
    _quiz_shown = what
    if what != before:
        print(f"[quiz] {kind}: {letter} {word}".rstrip(), flush=True)
    if display:
        try:
            display.publish_letter(letter, word, image or None, color=QUIZ_COLORS[kind])
        except Exception as e:
            print(f"[quiz] display error: {e}", flush=True)


def _quiz_record(summary):
    try:
        history = settings.get("quiz_history")
        settings["quiz_history"] = ([summary] + (history if isinstance(history, list) else []))[:quiz.HISTORY_MAX]
        save_settings()
    except Exception as e:      # the session is over either way
        print(f"[quiz] history not saved: {e}", flush=True)


def _quiz_schedule(seconds, fn, *args):
    t = threading.Timer(seconds, fn, args)
    t.daemon = True
    t.start()
    return t


quiz_engine = quiz.Quiz(pool=_quiz_pool, play=_quiz_play, show=_quiz_show,
                        broadcast=lambda snap: sse_broadcast("quiz", snap),
                        record=_quiz_record, schedule=_quiz_schedule, result=_progress_quiz_result)


def _quiz_config():
    """The saved quiz settings, completed with defaults."""
    try:
        return quiz.validate_config(settings.get("quiz"), keymap.LETTERS)
    except quiz.QuizError:
        return dict(quiz.DEFAULT_CONFIG)


def _quiz_toggle():
    """Key-map function "quiz": start with the saved settings, or stop."""
    if quiz_engine.active:
        quiz_engine.stop()
        return
    try:
        quiz_engine.start(_quiz_config())
    except quiz.QuizError as e:
        print(f"[quiz] not started: {e}", flush=True)


def _quiz_key(key_name, action, virtual=False):
    """A key press while the quiz runs: letters answer; Enter repeats, Space stops the
    sound, volume keys work; every other key stays silent (no noise over the question).
    Only answers from the real keyboard count for the progress (FUNK-40)."""
    quiz_engine.touch()
    kind = (action or {}).get("action")
    letter = None
    if kind == "letter":
        letter = action.get("letter")
    elif action is None and key_name in keymap.LETTERS:
        letter = key_name
    if letter is not None:
        if letter in keymap.LETTERS:
            result = quiz_engine.answer(letter, "test" if virtual else "keyboard")
            print(f"[quiz] answer {letter}: {result}", flush=True)
        return
    if kind == "func":
        func = action.get("func")
    elif action is None:
        func = QUIZ_BUILTIN_KEYS.get(key_name)
    else:
        func = None                     # sound, picture or "none" keys: silent during the quiz
    if func == "replay":
        quiz_engine.repeat()
    elif func == "stop":
        stop_all_sounds()
    elif func == "quiz":
        quiz_engine.stop()
    elif func in ("volup", "voldown", "mute"):
        _KEYMAP_FUNCS[func]()


# ── Favorites (FUNK-117) ─────────────────────────────────────────────────────
# A favorite is a word of a set: {"set", "letter", "id"}. Shift + digit plays the active set's favorites in the
# order of the list. One whose word is gone stays in the list (the word may come back) and takes no place.
# "entry_index" is where the word was among the enabled ones when it was marked: a release before FUNK-117 knows
# a favorite by its letter and that number. The list is replaced, never changed in place.

FAVORITES_MAX = 10          # of a set: the digits
FAVORITES_KEPT = 100        # in all, with those whose word is gone
_fav_rev = 0                # a page takes the newest snapshot
_fav_ops = {}               # a page's change by its id: {"key", "on", "changed", "was"}; a retry answers the same, an undo names it
FAV_OPS_KEPT = 300
_fav_made = {}              # which of them made a favorite what it is now: {key: op}
_fav_order = {}             # set → its favorites in order, with those taken away since the start: an undo puts one back there.
                            # The very dicts of the list: a word marked anew is another one, with a place of its own


def _favorites():
    return settings.get("favorites") or []


def _fav_key(f):
    return f["set"], f["letter"], f["id"]


def _fav_is(f, fav):
    return _fav_key(f) == _fav_key(fav)


def _fav_word(cfg, fav):
    """(index, entry, is it on) of a favorite's word in its set, or None if it is gone."""
    return next((w for w in _entries(fav["letter"], cfg) if w[1].get("id") == fav["id"]), None)


def _favorites_there(set_id, cfg):
    """The set's favorites whose word is there, in the order of their keys."""
    return [f for f in _favorites() if f["set"] == set_id and _fav_word(cfg, f)]


def _fav_line(set_id):
    """A set's order. Looked at before every change, so that a favorite taken away keeps its place in it."""
    line = _fav_order.setdefault(set_id, [])
    there = [f for f in _favorites() if f["set"] == set_id]
    line.extend(f for f in there if not any(f is x for x in line))
    away = [f for f in line if not any(f is x for x in there)]
    for f in away[:max(0, len(line) - 2 * FAVORITES_KEPT)]:
        del line[next(i for i, x in enumerate(line) if x is f)]
    return line


def _favorites_with(fav, back=False):
    """The list with this one more: the last one, or (back) where it was."""
    favs = list(_favorites())
    n, line = len(favs), _fav_line(fav["set"])
    place = next((i for i, x in enumerate(line) if x is fav), None) if back else None
    if place is not None:
        n = next((i for i, f in enumerate(favs) if any(f is x for x in line[place:])), n)
    favs.insert(n, fav)
    sets = settings.get("sets", {})
    for f in [f for f in favs if f is not fav and not (f["set"] in sets and _fav_word(sets[f["set"]], f))]:
        if len(favs) > FAVORITES_KEPT:
            favs.remove(f)          # the oldest whose word is gone
    return favs


def _fav_sets():
    """The sets that a favorite names, or a page's change that may still be undone."""
    return {f["set"] for f in _favorites()} | {done["key"][0] for done in _fav_ops.values()}


def _fav_snapshot():
    with _settings_write_lock:
        return {"boot": BOOT_ID, "rev": _fav_rev,
                "favorites": [{k: f[k] for k in ("set", "letter", "id")} for f in _favorites()]}


def _tell_favorites():
    global _fav_rev
    with _settings_write_lock:
        _fav_rev += 1
        sse_broadcast("favorites", _fav_snapshot())


def _say(symbol, text):
    sse_broadcast("keypress", {"letter": symbol, "word": text, "sound": "", "image": "", "entry_index": 0, "timestamp": time.time()})


def _toggle_favorite():
    """The word heard last becomes a favorite, or is none any more."""
    with _settings_write_lock:                  # not in the middle of a page's write that may not be saved
        with _place_lock:
            set_id, cfg = _active()
            _own_place(set_id)
            heard, word = _heard, _heard_word(cfg)
        if not heard:
            return
        if not word or not word[1].get("id"):
            _say("!", "Nur Wörter werden Favorit")
            return
        letter, entry, idx = word
        fav = {"set": set_id, "letter": letter, "id": entry["id"], "entry_index": idx}
        name = entry.get("word") or letter
        _fav_line(set_id)
        rest = [f for f in _favorites() if not _fav_is(f, fav)]
        on = len(rest) == len(_favorites())
        n = len(_favorites_there(set_id, cfg)) + 1
        if on and n > FAVORITES_MAX:
            _say("!", f"Max {FAVORITES_MAX} Favoriten")
            return
        _keep(favorites=_favorites_with(fav) if on else rest)
        _fav_made.pop(_fav_key(fav), None)      # no page's change any more
        _tell_favorites()
        _say("★", f"{name}: Favorit {n}" if on else f"{name}: kein Favorit mehr")
    print(f"[fav] {letter} → {name}: {f'favorite {n}' if on else 'no favorite any more'}", flush=True)


def _play_favorite(fav_idx):
    """Play the active set's favorite by number (0-9). Its word is the place from then on."""
    with _settings_write_lock, _place_lock:     # not in the middle of a page's write that may not be saved
        set_id, cfg = _active()
        favs = _favorites_there(set_id, cfg)
        if fav_idx >= len(favs):
            return
        letter = favs[fav_idx]["letter"]
        entries = _entries(letter, cfg)
        found = next((w for w in entries if w[1].get("id") == favs[fav_idx]["id"]), None)
        if not found or not found[2]:           # switched off: its key keeps its place and is silent
            return
        _own_place(set_id)
        entry_index = _go(letter, found[0], found[1], entries)
        import copy as _copy
        entry, order = _copy.deepcopy(found[1]), _order(cfg)     # as it stands now
    _play_entry(letter, entry, entry_index, order)


def _migrate_favorites():
    """Favorites kept as letter and number (before FUNK-117) become the words they are now, in the active set.
    Saved with the next save: until then a start finds the same words again."""
    stored = settings.get("favorites")
    if stored is None:
        return
    set_id, cfg = _active()
    favs, moved = [], 0
    for f in stored if isinstance(stored, list) else []:
        if not isinstance(f, dict) or not isinstance(f.get("letter"), str):
            continue
        n = f.get("entry_index")
        n = n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else None
        if isinstance(f.get("set"), str) and isinstance(f.get("id"), str):
            fav = {"set": f["set"], "letter": f["letter"], "id": f["id"], "entry_index": n or 0}
        else:
            on = [e for _, e, on in _entries(f["letter"], cfg) if on]
            if n is None or n >= len(on) or not on[n].get("id"):
                continue
            fav = {"set": set_id, "letter": f["letter"], "id": on[n]["id"], "entry_index": n}
            moved += 1
        if not any(_fav_is(x, fav) for x in favs):
            favs.append(fav)
    settings["favorites"] = favs
    lost = len(stored) - len(favs) if isinstance(stored, list) else 0
    if moved or lost:
        print(f"[migrate] favorites: {moved} became words" + (f", {lost} had no word and are gone" if lost else ""), flush=True)


async def api_get_favorites(request):
    return web.json_response(_fav_snapshot())


def _fav_op(value):
    if value is None or (isinstance(value, str) and 0 < len(value) <= 64):
        return value
    raise ValueError


async def api_put_favorite(request):
    """{letter, id, on, op?, undo?}: a word of this set becomes its favorite, or is none any more. Answers the
    favorites and whether this changed anything. op: the change's own id, a retry with it changes nothing more.
    undo: the op this takes back. A removal is put back where it was, also as an eleventh; a favorite is only
    taken away if it is still the one that op made."""
    set_id = request.match_info["set_id"]
    try:
        data = await request.json()
        if not isinstance(data, dict) or not isinstance(data.get("letter"), str) or not isinstance(data.get("id"), str) \
                or not isinstance(data.get("on"), bool):
            raise ValueError
        op, undo = _fav_op(data.get("op")), _fav_op(data.get("undo"))
    except ValueError:
        return _bad_request("letter, id and on expected")
    fav = {"set": set_id, "letter": keymap.norm_letter(data["letter"]), "id": data["id"], "entry_index": 0}
    key, on = _fav_key(fav), data["on"]
    with _settings_write_lock:
        done = _fav_ops.get(op)
        if done is None:
            _fav_line(set_id)
            was = next((f for f in _favorites() if _fav_is(f, fav)), None)
            undone = _fav_ops.get(undo)
            if undone and (undone["key"] != key or undone["on"] == on or not undone["changed"]):
                undone = None
            done = {"key": key, "on": on, "changed": on != (was is not None), "was": was}
            if undo is not None and (not undone if on else _fav_made.get(key) != undo):
                done["changed"] = False                 # an undo of what is not remembered, or marked anew since
            if done["changed"] and on and undone:       # as it was: its word or set may be gone and come back, too
                new = _favorites_with(undone["was"], back=True)
            elif done["changed"] and on:
                cfg = settings.get("sets", {}).get(set_id)
                if not isinstance(cfg, dict):
                    return web.json_response(_NO_SET, status=404)
                word = _fav_word(cfg, fav)
                if not word:
                    return web.json_response(_NO_WORD, status=404)
                if len(_favorites_there(set_id, cfg)) >= FAVORITES_MAX:
                    return web.json_response({"error": f"Es gibt schon {FAVORITES_MAX} Favoriten. Nimm zuerst einen weg."}, status=409)
                fav["entry_index"] = sum(1 for i, _, e_on in _entries(fav["letter"], cfg) if e_on and i < word[0])
                new = _favorites_with(fav)
            elif done["changed"]:
                new = [f for f in _favorites() if not _fav_is(f, fav)]
            if done["changed"]:
                with _saving("favorites", after=lambda: _fav_changed(op, done, undone)):
                    settings["favorites"] = new
            else:
                _fav_remember(op, done)
        return web.json_response({"ok": True, "changed": done["changed"], **_fav_snapshot()})


def _fav_changed(op, done, undone):
    """A page's change stands."""
    if undone:
        undone["changed"] = False               # taken back once
    if done["on"] and op:
        _fav_made[done["key"]] = op
    else:
        _fav_made.pop(done["key"], None)
    _fav_remember(op, done)
    _tell_favorites()


def _fav_remember(op, done):
    if op:
        _fav_ops[op] = done
        while len(_fav_ops) > FAV_OPS_KEPT:
            _fav_ops.pop(next(iter(_fav_ops)))


# ── SSE (Server-Sent Events) ──────────────────────────────────────────────────

SSE_PING_SECONDS = 15      # a page that hears nothing for 45 s takes its connection for dead (FUNK-142)
SSE_PING = "event: ping\ndata: {}\n\n"


def _sse_put(msg):
    """On the event loop only: pages come and go there, so the set never changes under this loop."""
    for q in list(sse_clients):
        q.put_nowait(msg)


def sse_broadcast(event_type, data):
    """Broadcast an event to all connected SSE clients. Thread-safe."""
    if not _loop or not sse_clients:
        return
    msg = f"event: {event_type}\ndata: {json.dumps(data)}\n\n"
    try:
        _loop.call_soon_threadsafe(_sse_put, msg)
    except RuntimeError:                     # the loop has ended
        pass


async def _sse_pings(app):
    """Every open page hears from the server at least this often, so silence means its connection is dead (asleep,
    another Wi-Fi), not that nothing happens. It also ends the handler of a page that is gone."""
    async def run():
        while True:
            await asyncio.sleep(SSE_PING_SECONDS)
            _sse_put(SSE_PING)
    task = asyncio.create_task(run())
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def api_sse(request):
    """SSE endpoint — streams real-time events to the web UI."""
    resp = web.StreamResponse()
    resp.content_type = "text/event-stream"
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    # Send initial status immediately
    status = _keyboard_status()
    status["volume"] = current_volume
    status["mqtt_connected"] = display._mqtt_connected if display else False
    # the ping first: a page that has the status knows whether this server pings, whatever comes after it
    initial = f"{SSE_PING}event: status\ndata: {json.dumps(status)}\n\n".encode()
    ai_accounts.check_output(initial)
    await resp.prepare(request)
    q = asyncio.Queue()
    sse_clients.add(q)

    try:
        payload = initial  # prepare() may have yielded across a credential change
        while True:
            try:
                ai_accounts.check_output(payload)
            except aiaccounts.ProtectedData:
                # The HTTP status is committed. Replace only this event.
                error = json.dumps({"status": 500, "error": _PROTECTED})
                payload = f"event: error\ndata: {error}\n\n".encode()
            await resp.write(payload)
            payload = (await q.get()).encode()
    except (asyncio.CancelledError, ConnectionResetError):
        pass
    finally:
        sse_clients.discard(q)

    return resp


# ── Web API ──────────────────────────────────────────────────────────────────

async def api_get_status(request):
    status = _keyboard_status()
    status["volume"] = current_volume
    status["mqtt_connected"] = display._mqtt_connected if display else False
    status["active_set"] = settings.get("active_set", "")
    return web.json_response(status)


async def api_get_diagnostics(request):
    """Detailed keyboard + BT diagnostics for troubleshooting."""
    diag = keyboard.get_diagnostics() if keyboard else {"error": "Kein Tastatur-Dienst"}
    diag = dict(diag)
    km = _active_keymap()
    seen = [kid for kid, _, _ in _seen_unassigned(km)]
    diag["keymap_unassigned_seen"] = seen     # pressed, but no function of its own (FUNK-62, FUNK-106)
    if seen and isinstance(diag.get("logs"), list):
        diag["logs"] = diag["logs"] + [f"Gedrückt ohne eigene Wirkung: {', '.join(seen)}"]
    return web.json_response(diag)


async def api_reconnect_keyboard(request):
    """Restart the keyboard listener thread to pick up newly connected devices."""
    if keyboard:
        await asyncio.get_running_loop().run_in_executor(None, keyboard.restart)
        return web.json_response({"ok": True, "status": _keyboard_status()})   # every later snapshot is newer
    return web.json_response({"error": "Kein Tastatur-Dienst"}, status=500)


async def api_get_settings(request):
    return web.json_response({**settings, "volume_key_max": _volume_key_max()})     # the limit that counts (FUNK-118)


PROMPT_FIELDS = ("suggest_model", "suggest", "sound", "image", "image_model")
PROMPT_MAX = 8000


def _setting_number(label, low, high, whole=False):
    def check(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
            raise _Refused(f"{label}: Zahl von {low} bis {high} erwartet")
        return int(v) if whole else v
    return check


def _setting_bool(label):
    def check(v):
        if not isinstance(v, bool):
            raise _Refused(f"{label}: an oder aus erwartet")
        return v
    return check


def _setting_text(label, limit):
    def check(v):
        if v is None:
            return ""
        if not isinstance(v, str) or len(v) > limit:
            raise _Refused(f"{label}: Text mit höchstens {limit} Zeichen erwartet")
        return v
    return check


def _setting_object(label):
    def check(v):
        if not isinstance(v, dict):
            raise _BadRequest(f"{label}: object expected")
        return v
    return check


def _setting_prompts(v):
    """The prompt fields that are sent, others stay (FUNK-108). A blank one means "the default"."""
    if not isinstance(v, dict):
        raise _BadRequest("ai_prompts: object expected")
    out = {}
    for k, text in v.items():
        if k in PROMPT_FIELDS:
            out[k] = _setting_text("KI-Anweisung", PROMPT_MAX)(text)
    # a page from before FUNK-108 that never got the settings sends four blank fields: not a wish
    if all(k in out and not out[k].strip() for k in ("suggest_model", "suggest", "sound", "image")):
        return {}
    return out


# What PUT /api/settings accepts. Not the sets (own endpoints); not active_set: it changes only via
# /api/sets/{id}/activate or the key map, so that a stale browser copy never switches the set back
# (FUNK-62 review); not keyboard_layout: it follows the language (PUT /api/language, FUNK-64); not
# numbers_tts: a copy (FUNK-85).
SETTING_CHECKS = {
    "keyboard_device": _setting_text("Tastatur-Gerät", 200),
    "volume": _setting_number("Lautstärke", 0, 100, whole=True),
    "volume_key_max": _setting_number("Lauter-Taste höchstens", VOLUME_KEY_MIN, VOLUME_KEY_MAX, whole=True),
    "random_sounds_enabled": _setting_bool("Zufällige Töne"),
    "display_mode": _setting_text("Anzeige", 40),
    "pixoo_ip": _setting_text("Pixoo-Adresse", 200),
    "debounce_seconds": _setting_number("Entprellen", 0, 10),
    "mqtt": _setting_object("MQTT"),
    "ai_prompts": _setting_prompts,
    "battery_low_threshold": _setting_number("Akku-Warnung", 0, 100),
    "audio_normalize": _setting_bool("Gleiche Lautheit"),
    "audio_normalize_lufs": _setting_number("Ziel-Lautheit", -70, 0),
}


async def api_put_settings(request):
    """Change the settings that are sent; all of them or, if one is wrong, none (FUNK-108)."""
    try:
        data = await request.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return _bad_request("body must be an object")
    if "error" in data:                  # a page from before FUNK-108 that took an error answer for the settings
        return web.json_response({"error": "Das sind keine Einstellungen. Bitte die Seite neu laden."}, status=400)
    try:
        new = {k: check(data[k]) for k, check in SETTING_CHECKS.items() if k in data}
    except ValueError as e:
        return _refused(e)
    prompts = new.pop("ai_prompts", None)
    lowered = False

    def applied():
        _reload_runtime()
        sse_broadcast("settings", {"origin": _origin(request)})      # the other pages read them again (FUNK-120)
        if lowered:
            with _settings_write_lock:          # the level of now: a key may have come meanwhile
                sse_broadcast("volume", {"volume": settings.get("volume", 100)})

    with _saving("ai_prompts", "volume", *new, after=applied):
        limit, volume = new.get("volume_key_max"), settings.get("volume", 100)
        if limit is not None and "volume" not in new and isinstance(volume, (int, float)) and volume > limit:
            new["volume"], lowered = limit, True        # FUNK-118: a limit below the volume now lowers it
        if prompts:
            merged = dict(settings.get("ai_prompts") or {})
            for k, text in prompts.items():
                if text.strip():
                    merged[k] = text
                else:
                    merged.pop(k, None)
            settings["ai_prompts"] = merged
        settings.update(new)
    if prompts is not None:
        new["ai_prompts"] = {k: (settings.get("ai_prompts") or {}).get(k, "") for k in prompts}
    return web.json_response({"ok": True, "settings": new})


# ── Sets CRUD ────────────────────────────────────────────────────────────────

async def api_get_sets(request):
    """List all sets with metadata (not full letter data)."""
    sets = settings.get("sets", {})
    result = {}
    for sid, s in sets.items():
        letter_count = len(s.get("letters", {}))
        entry_count = sum(len(l.get("entries", [])) for l in s.get("letters", {}).values())
        result[sid] = {
            "name": s.get("name", sid),
            "description": s.get("description", ""),
            "letter_count": letter_count,
            "entry_count": entry_count,
            "active": sid == settings.get("active_set"),
        }
    return web.json_response(result)


async def api_get_set(request):
    """Get full set data including all letters, entries and track_order."""
    set_id = request.match_info["set_id"]
    sets = settings.get("sets", {})
    if set_id not in sets:
        return web.json_response(_NO_SET, status=404)
    s = sets[set_id]
    import copy as _copy
    # Normalize in-place, then deep-copy for output and decorate with legacy aliases.
    for letter_cfg in s.get("letters", {}).values():
        for e in letter_cfg.get("entries", []):
            _normalize_letter_entry(e)
    for n in s.get("numbers", {}).values():
        _normalize_number_entry(n)
    s["track_order"] = _normalize_track_order(s.get("track_order"))
    if any(_ensure_entry_ids(c.get("entries")) for c in list(s.get("letters", {}).values()) if isinstance(c, dict)):
        _save_ids()                          # FUNK-72: the editor finds entries by id

    out = _copy.deepcopy(s)
    for letter_cfg in out.get("letters", {}).values():
        for e in letter_cfg.get("entries", []):
            _add_legacy_sound_alias(e, "FX")
    for n in out.get("numbers", {}).values():
        _add_legacy_sound_alias(n, "DE")
    return web.json_response(out)


async def api_create_set(request):
    data = await _json_object(request)
    sets = settings.get("sets", {})
    # a new id never replaces an existing set: before, "Neues Set" twice (or "Maße"
    # next to "Masse") gave the same id and silently emptied the first set
    set_id = data.get("id")
    if set_id is not None:
        if not isinstance(set_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,59}", set_id):
            return _bad_request("id: lower-case letters, digits and -")
        if set_id in sets or set_id in _fav_sets():
            return web.json_response({"error": "Ein Set mit dieser Kennung gibt es schon"}, status=409)
    else:
        set_id = _new_set_id(data.get("name") or "new-set", sets)
    # Duplicate from existing set if specified
    source_id = data.get("duplicate_from")
    if source_id and source_id in sets:
        import copy
        new = copy.deepcopy(sets[source_id])
        new["name"] = data.get("name", f"Kopie von {sets[source_id].get('name', source_id)}")
    else:
        new = {
            "name": data.get("name", "Neues Set"),
            "description": data.get("description", ""),
            "letters": {},
        }
    with _saving("sets", after=lambda: _sets_changed(request, set_id)):
        settings["sets"] = {**sets, set_id: new}
    return web.json_response({"ok": True, "id": set_id})


async def api_update_set(request):
    set_id = request.match_info["set_id"]
    data = await _json_object(request)
    sets = settings.get("sets", {})
    if set_id not in sets:
        return web.json_response(_NO_SET, status=404)
    s = sets[set_id]
    new = {k: data[k] for k in ("name", "description") if k in data}
    if "track_order" in data:
        new["track_order"] = _normalize_track_order(data["track_order"])
    with _saving(*((s, k) for k in new), after=lambda: _sets_changed(request, set_id)):
        s.update(new)
    return web.json_response({"ok": True})


async def api_delete_set(request):
    """Delete a set. Its state is kept first (FUNK-114); if that fails, nothing is deleted."""
    set_id = request.match_info["set_id"]
    switched = False

    def stands():
        if switched:
            _active_set_changed()             # FUNK-114: before, the pages and the key order kept the deleted set
        _sets_changed(request, set_id)
    with _settings_write_lock:                # no key switches the set between the check and the deletion
        sets = settings.get("sets", {})
        if set_id not in sets:
            return web.json_response(_NO_SET, status=404)
        if len(sets) <= 1:
            return web.json_response({"error": "Das letzte Set kann nicht gelöscht werden"}, status=400)
        try:
            set_backups.take(sets, settings.get("active_set"), "delete")
        except Exception as e:
            print(f"[sets] {set_id} not deleted: its state could not be kept: {e}", flush=True)
            return web.json_response({"error": "Der Stand vor dem Löschen konnte nicht aufgehoben werden; nichts wurde gelöscht"},
                                     status=500)
        switched = settings.get("active_set") == set_id
        with _saving("sets", "active_set", after=stands):   # the sets keep their order: "Nächstes Set" follows it
            left = settings["sets"] = {k: s for k, s in sets.items() if k != set_id}
            if switched:
                settings["active_set"] = next(iter(left))
    print(f"[sets] {set_id} deleted", flush=True)
    return web.json_response({"ok": True})


# ── Earlier states of the sets (FUNK-114) ─────────────────────────────────────
# setbackup.py keeps and compares them. A state is kept at start, on a new day and before a set is
# deleted; bringing a set back adds it as another set and replaces nothing.

SETS_KEEP_RETRY_SECONDS = 600
SET_NAME_MAX = 60             # as the page's dialogs take it


def _state_set(s):
    """A set from a kept state, or the same set now, in the shape they are compared and brought back in."""
    out = _export_copy({**s, "numbers": s.get("numbers") or {}})      # null before the first start (_seed_numbers)
    list(_move_sz_letters(out))               # as at a start (FUNK-46)
    _seed_numbers(out)                        # a set made today gets its digits at the next start
    for n in out["numbers"].values():
        _normalize_number_entry(n)
        _strip_legacy_sound(n)
    return out


set_backups = setbackup.SetBackups(os.path.join(DATA_DIR, "set-backups"), lambda s: _state_set(s), check_output=_check_save)


def _keep_sets(why):
    """Keep the sets as they are now, if they changed. Never stops what it is called from. True if it worked."""
    try:
        with _settings_write_lock:
            kept = set_backups.take(settings.get("sets"), settings.get("active_set"), why)
    except Exception as e:
        print(f"[sets] state not kept ({why}): {e}", flush=True)
        return False
    if kept:
        print(f"[sets] state kept ({why})", flush=True)
    return True


def _sets_day_tick(state, day, now):
    """One round of the progress loop: a new day keeps the sets as they were at its start."""
    if day == state.get("sets_day", day) or now < state.get("sets_retry", 0):
        state.setdefault("sets_day", day)
        return
    if _keep_sets("day"):
        state["sets_day"] = day
    else:
        state["sets_retry"] = now + SETS_KEEP_RETRY_SECONDS


async def api_set_backups(request):
    """The kept sets that differ from now, newest first."""
    try:
        states, unread = await asyncio.get_running_loop().run_in_executor(None, set_backups.read)
        now = {sid: setbackup.summary(_state_set(s)) for sid, s in (settings.get("sets") or {}).items()}
    except Exception as e:
        print(f"[sets] kept states not read: {e}", flush=True)
        return web.json_response({"error": "Die früheren Stände konnten nicht gelesen werden"}, status=500)
    return web.json_response({"rows": setbackup.rows(states, now), "kept": len(states), "unread": unread,
                              "damaged": sum(1 for st in states if st["damaged"])})


async def api_set_backup_restore(request):
    """Bring a set back from a kept state as another set, not active. Body: {"set": its id}."""
    try:
        sid = (await _json_object(request)).get("set")
    except ValueError as e:
        return _refused(e)
    state_id = request.match_info["state_id"]
    if not isinstance(sid, str):
        return _bad_request("set missing")
    try:
        data = await asyncio.get_running_loop().run_in_executor(None, set_backups.get, state_id, sid)
        if data is None:
            return web.json_response({"error": "Diesen Stand gibt es nicht mehr"}, status=404)
        for cfg in data.get("letters", {}).values():
            _ensure_entry_ids(cfg.get("entries"))
        missing = _missing_media(data)
    except Exception as e:
        print(f"[sets] kept state {state_id} not read: {e}", flush=True)
        return web.json_response({"error": "Dieser Stand konnte nicht gelesen werden"}, status=500)
    name = data.get("name") if isinstance(data.get("name"), str) and data["name"].strip() else sid
    with _settings_write_lock:
        sets = settings.get("sets") or {}
        new_id = sid                          # a deleted set comes back as it was
        if sid in sets:
            tail = time.strftime(" (Stand %d.%m.)", time.localtime(int(state_id) / 1000))
            name = name[:SET_NAME_MAX - len(tail)].rstrip() + tail
            new_id = _new_set_id(name, sets)
        data["name"] = name
        with _saving("sets", after=lambda: _sets_changed(request, new_id)):
            settings["sets"] = {**sets, new_id: data}
    print(f"[sets] {sid} brought back from {state_id} as {new_id}, {missing} files missing", flush=True)
    return web.json_response({"ok": True, "id": new_id, "name": name, "missing": missing})


def _missing_media(s):
    """How many sounds and pictures a set refers to are not in the library (archived since)."""
    sounds, images = set(), set()
    for e in [e for cfg in s.get("letters", {}).values() for e in cfg.get("entries", [])] + list(s.get("numbers", {}).values()):
        sounds |= {t.get("file") for t in e.get("tracks", {}).values()}
        images |= {e.get("image")} | {b.get("image") for b in e.get("backgrounds") or [] if isinstance(b, dict)}
    return sum(1 for folder, names in ((SOUNDS_DIR, sounds), (IMAGES_DIR, images)) for n in names
               if n and isinstance(n, str) and not os.path.isfile(os.path.join(folder, n)))


def _set_active(set_id):
    """The active-set state change, without saving."""
    settings["active_set"] = set_id
    _new_place()


def _announce_active(set_id):
    sse_broadcast("active_set", {"active_set": set_id, "name": settings["sets"][set_id].get("name", set_id)})


def _activate_set(set_id):
    """Make a set active (it must exist); saves and tells the browsers."""
    with _saving("active_set", after=_active_set_changed):
        settings["active_set"] = set_id


def _active_set_changed():
    """The active set was switched: its words start from the beginning, and the pages learn of it."""
    _new_place()
    _announce_active(settings["active_set"])           # a key may have switched on meanwhile


async def api_activate_set(request):
    set_id = request.match_info["set_id"]
    if set_id not in settings.get("sets", {}):
        return web.json_response(_NO_SET, status=404)
    _activate_set(set_id)
    return web.json_response({"ok": True, "active_set": set_id})


# ── Set export / import as ZIP (FUNK-43) ─────────────────────────────────────

IMPORT_DIR = os.path.join(DATA_DIR, "import-staging")
IMPORT_TTL_SECONDS = 3600
MAX_PENDING_IMPORTS = 3                       # uploads running + previews waiting
MAX_STAGING_BYTES = 1024 * 1024 * 1024        # all staged uploads together
DISK_RESERVE_BYTES = 512 * 1024 * 1024        # never fill a disk below this
set_imports = {}      # token → {"path", "created", "set", "members"}: previews waiting for commit
_uploading = {}       # token → bytes received so far
_committing = {}      # token → staged ZIP of a commit still running (counted until it is removed)
_import_lock = asyncio.Lock()   # one commit at a time: publish, save and commit/rollback together


def _remove_quiet(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _purge_imports():
    """Drop previews older than an hour, and staged files no preview knows (e.g. from before a restart)."""
    now = time.time()
    for token, imp in list(set_imports.items()):
        if now - imp["created"] > IMPORT_TTL_SECONDS:
            set_imports.pop(token, None)
            _remove_quiet(imp["path"])
    known = {imp["path"] for imp in set_imports.values()} | set(_committing.values())
    try:
        for name in os.listdir(IMPORT_DIR):
            path = os.path.join(IMPORT_DIR, name)
            if path not in known and now - os.path.getmtime(path) > IMPORT_TTL_SECONDS:
                _remove_quiet(path)
    except OSError:
        pass


def _staged_bytes():
    total = sum(_uploading.values())
    for path in [imp["path"] for imp in set_imports.values()] + list(_committing.values()):
        try:
            total += os.path.getsize(path)
        except OSError:
            pass
    return total


def _pending_imports():
    return len(set_imports) + len(_uploading) + len(_committing)


def _settings_file_unchanged(before):
    """True if settings.json still holds exactly the bytes it had before a failed save."""
    try:
        with open(SETTINGS_PATH, "rb") as f:
            return f.read() == before
    except FileNotFoundError:
        return before is None
    except OSError:
        return False


def _restore_settings_file(before):
    """Put settings.json back exactly as it was."""
    if before is None:
        return False
    try:
        _write_settings_bytes(before)
        return True
    except OSError:
        return False


def _purge_import_dir_at_start():
    """Tokens live in memory: after a restart every staged upload is an orphan."""
    try:
        for name in os.listdir(IMPORT_DIR):
            _remove_quiet(os.path.join(IMPORT_DIR, name))
    except OSError:
        pass
    setbundle.purge_temp_files(SOUNDS_DIR, IMAGES_DIR)


async def _import_janitor():
    """Expire abandoned previews even when nobody starts another import."""
    while True:
        await asyncio.sleep(300)
        try:
            _purge_imports()
        except Exception as e:
            print(f"[sets] import cleanup failed: {e}", flush=True)


def _export_copy(set_data):
    """A normalized deep copy of a stored set, as the export writes it."""
    import copy as _copy
    out = _copy.deepcopy(set_data)
    for letter_cfg in out.get("letters", {}).values():
        for e in letter_cfg.get("entries", []):
            _normalize_letter_entry(e)
            _strip_legacy_sound(e)
    for n in out.get("numbers", {}).values():
        _normalize_number_entry(n)
        _strip_legacy_sound(n)
    out["track_order"] = _normalize_track_order(out.get("track_order"))
    return out


def _new_set_id(name, sets):
    """A free, URL-safe set id for a new or imported set. Not that of a deleted set which a favorite (or its undo)
    still names: a copy has the same words' ids (FUNK-117)."""
    base = re.sub(r"[^a-z0-9-]+", "-", _slugify(name)).strip("-") or "set"
    sid, n = base, 2
    taken = set(sets) | _fav_sets()
    while sid in taken:
        sid, n = f"{base}-{n}", n + 1
    return sid


async def api_export_set(request):
    set_id = request.match_info["set_id"]
    stored = settings.get("sets", {}).get(set_id)
    if stored is None:
        return web.json_response(_NO_SET, status=404)
    data = _export_copy(stored)               # snapshot now; the ZIP is built off the event loop
    # A key may become known while the worker is building the archive or
    # waiting for the web loop. Only publish a ZIP checked for this revision.
    while True:
        secrets = ai_accounts.snapshot()
        body = await asyncio.get_running_loop().run_in_executor(
            None, setbundle.build_zip, set_id, data, SOUNDS_DIR, IMAGES_DIR, VERSION,
            secrets.check)
        if ai_accounts.snapshot() is secrets:
            break
    fname = re.sub(r"[^A-Za-z0-9._-]+", "-", set_id)[:60] or "set"
    print(f"[sets] exported {set_id} ({len(body)} bytes)", flush=True)
    return web.Response(body=body, content_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="funkeykid-set-{fname}.zip"'})


async def api_import_set_preview(request):
    """Upload a set ZIP (multipart field "file"): check it and say what importing would do."""
    _purge_imports()
    try:
        reader = await request.multipart()
        field = await reader.next()
    except Exception:
        return _bad_request("upload the ZIP as multipart field 'file'")
    if field is None or field.name != "file":
        return _bad_request("upload the ZIP as multipart field 'file'")
    os.makedirs(IMPORT_DIR, exist_ok=True)
    if _pending_imports() >= MAX_PENDING_IMPORTS:
        return web.json_response({"error": "Zu viele Importe gleichzeitig offen: erst einen importieren oder abbrechen"}, status=429)
    if shutil.disk_usage(IMPORT_DIR).free < setbundle.MAX_UPLOAD_BYTES + DISK_RESERVE_BYTES:
        return web.json_response({"error": "Zu wenig freier Speicher für einen Import"}, status=507)
    token = uuid.uuid4().hex
    path = os.path.join(IMPORT_DIR, f"{token}.zip")
    loop = asyncio.get_running_loop()
    _uploading[token] = 0
    try:
        size = 0
        with open(path, "wb") as f:
            while True:
                chunk = await field.read_chunk(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                _uploading[token] = size
                if size > setbundle.MAX_UPLOAD_BYTES:
                    raise setbundle.BundleError(f"Die Datei ist zu groß (höchstens {setbundle.MAX_UPLOAD_BYTES >> 20} MB)")
                if _staged_bytes() > MAX_STAGING_BYTES:
                    raise setbundle.BundleError("Zu viele Importe gleichzeitig offen: erst einen importieren oder abbrechen")
                f.write(chunk)
        set_data, members = await loop.run_in_executor(None, setbundle.read_zip, path)
        files = await loop.run_in_executor(None, setbundle.plan, path, set_data, members, SOUNDS_DIR, IMAGES_DIR)
    except setbundle.BundleError as e:
        _remove_quiet(path)
        return _refused(e)
    except BaseException:
        _remove_quiet(path)
        raise
    finally:
        _uploading.pop(token, None)
    set_imports[token] = {"path": path, "created": time.time(), "set": set_data, "members": members}
    letters = set_data["letters"]
    print(f"[sets] import preview {token[:8]}: {set_data['name']} ({len(files)} files)", flush=True)
    return web.json_response({
        "token": token, "name": set_data["name"], "description": set_data["description"],
        "counts": {"letters": len(letters), "entries": sum(len(c["entries"]) for c in letters.values()),
                   "numbers": len(set_data["numbers"])},
        "files": files,
    })


async def api_import_set_commit(request):
    """Import a previewed set as a new set. Body: {"token", "name"?, "resolutions"?, "activate"?}."""
    try:
        body = await _json_object(request)
        token, name = body.get("token"), body.get("name")
        resolutions = body.get("resolutions") or {}
        if not isinstance(token, str):
            raise _BadRequest("token missing")
        if name is not None and (not isinstance(name, str) or len(name) > setbundle.NAME_MAX
                                 or not setbundle._utf8(name)):
            raise _Refused(f"Der Name ist zu lang oder unlesbar (höchstens {setbundle.NAME_MAX} Zeichen)")
        if not isinstance(resolutions, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                         for k, v in resolutions.items()):
            raise _BadRequest("resolutions must map file paths to rename, keep or overwrite")
    except ValueError as e:
        return _refused(e)
    if _normalize_all_lock.locked():          # FUNK-145: an import writes over sounds by name (or takes them away
        # again) that the batch has read and backed up; the preview stays for a second try
        return web.json_response({"error": "Die Töne werden gerade angeglichen. Versuch es danach nochmal."}, status=409)
    imp = set_imports.pop(token, None)        # claimed now: a second commit of the same preview finds nothing
    if imp is None:
        return web.json_response({"error": "Diese Vorschau ist abgelaufen oder schon importiert. Ist das Set nicht in der Liste, lade die Datei nochmal hoch."},
                                 status=404)
    _committing[token] = imp["path"]          # still staged: counted and protected until removed
    try:
        async with _import_lock:              # publish, save and commit/rollback as one unit
            return await _commit_import(imp, name, resolutions, body.get("activate") is True, lambda sid: _sets_changed(request, sid))
    finally:
        _committing.pop(token, None)
        _remove_quiet(imp["path"])


async def _commit_import(imp, name, resolutions, activate, stands=lambda sid: None):
    needed = sum(imp["members"].values())
    for base in (SOUNDS_DIR, IMAGES_DIR):
        os.makedirs(base, exist_ok=True)
        if shutil.disk_usage(base).free < needed + DISK_RESERVE_BYTES:
            return web.json_response({"error": "Zu wenig freier Speicher für die Dateien des Sets"}, status=507)
    try:
        data, summary, txn = await asyncio.get_running_loop().run_in_executor(
            None, setbundle.apply, imp["path"], imp["set"], imp["members"], SOUNDS_DIR, IMAGES_DIR, resolutions)
    except setbundle.BundleError as e:
        return _refused(e)
    # no await from here on: choose the id, add the set and save in one step, or undo everything
    if name and name.strip():
        data["name"] = name.strip()
    sets = settings.setdefault("sets", {})
    sid = _new_set_id(data["name"], sets)
    # From reading "before" to a restore, no other thread may save: a restore would undo that
    # save, e.g. progress counts the keyboard thread had just written (FUNK-40 review).
    with _settings_write_lock:
        previous_active = settings.get("active_set")
        before = _settings_bytes()
        sets[sid] = data
        _ensure_all_entry_ids()               # FUNK-72: imported entries get ids before the save
        try:
            if activate:
                _set_active(sid)
            save_settings()
        except Exception as e:
            sets.pop(sid, None)
            if activate:
                _set_active(previous_active)
            if _settings_file_unchanged(before) or _restore_settings_file(before):
                txn.rollback()                    # settings.json does not name the set: its files can go
                print(f"[sets] import of {sid} undone: settings not saved ({e})", flush=True)
                return web.json_response({"error": "Die Einstellungen konnten nicht gespeichert werden; nichts wurde importiert"}, status=500)
            txn.commit()                          # settings.json may name the set: keep its files
            print(f"[sets] import of {sid} failed and settings.json could not be restored ({e})", flush=True)
            return web.json_response({"error": "Die Einstellungen konnten nicht gespeichert und nicht wiederhergestellt werden: "
                                               "bitte nach einem Neustart unter Sets prüfen"}, status=500)
    txn.commit()
    if activate:
        _announce_active(sid)
    stands(sid)
    print(f"[sets] imported {sid}: {len(summary['written'])} written, {len(summary['renamed'])} renamed, "
          f"{len(summary['reused'])} reused, {len(summary['missing'])} missing", flush=True)
    return web.json_response({"ok": True, "id": sid, "name": data["name"], "active": activate, "summary": summary})


async def api_import_set_cancel(request):
    try:
        token = (await _json_object(request)).get("token")
    except ValueError as e:
        return _refused(e)
    imp = set_imports.pop(token, None) if isinstance(token, str) else None
    if imp:
        _remove_quiet(imp["path"])
    return web.json_response({"ok": True})


# ── Letter entries within a set ──────────────────────────────────────────────

async def api_get_letter(request):
    set_id = request.match_info["set_id"]
    letter = keymap.norm_letter(request.match_info["letter"])
    sets = settings.get("sets", {})
    if set_id not in sets:
        return web.json_response(_NO_SET, status=404)
    letter_cfg = sets[set_id].get("letters", {}).get(letter, {"entries": []})
    if _ensure_entry_ids(letter_cfg.get("entries")):
        _save_ids()                          # FUNK-72
    # Clone entries for response so we can decorate with legacy aliases
    # without mutating the persisted in-memory state.
    out_entries = []
    for e in letter_cfg.get("entries", []):
        _normalize_letter_entry(e)
        import copy as _copy
        alias = _copy.deepcopy(e)
        _add_legacy_sound_alias(alias, "FX")
        out_entries.append(alias)
    return web.json_response({**letter_cfg, "entries": out_entries,
                              "track_order": _normalize_track_order(sets[set_id].get("track_order"))})


async def api_put_letter(request):
    """Replace all entries for a letter in a set.

    Accepts entries with either `tracks` dict (new shape) or legacy `sound`
    field (auto-migrated). Always persists the new shape.
    """
    set_id = request.match_info["set_id"]
    letter = keymap.norm_letter(request.match_info["letter"])
    try:
        data = await request.json()
    except ValueError:
        return _bad_request("body is not JSON")
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        return _bad_request("entries must be a list of objects")
    sets = settings.get("sets", {})
    if set_id not in sets:
        return web.json_response(_NO_SET, status=404)
    cleaned = []
    for e in entries:
        _normalize_letter_entry(e)
        _strip_legacy_sound(e)
        cleaned.append(e)
    _ensure_entry_ids(cleaned)                # the editor sends its own ids; a bad or repeated one is replaced
    with _saving((sets[set_id], "letters"), after=lambda: _letter_changed(request, set_id, letter)):
        sets[set_id]["letters"] = {**sets[set_id].get("letters", {}), letter: {"entries": cleaned}}
    return web.json_response({"ok": True, "ids": [e["id"] for e in cleaned]})


MEDIA_KINDS = ("IMG",) + tuple(TRACK_KINDS)
ENTRY_WORD_MAX, ENTRY_DESC_MAX, TRACK_PROMPT_MAX = 60, 500, 300


def _letter_entries(set_id, letter, create=False):
    """The entry list of a set's letter, or None (no such set, or no such letter and not create)."""
    sets = settings.get("sets", {})
    if set_id not in sets or not isinstance(sets[set_id], dict):
        return None
    letters = sets[set_id].setdefault("letters", {})
    cfg = letters.get(letter)
    if not isinstance(cfg, dict):
        if not create:
            return None
        cfg = letters[letter] = {"entries": []}
    if not isinstance(cfg.get("entries"), list):
        cfg["entries"] = []
    return cfg["entries"]


def _find_entry(entries, entry_id):
    for i, e in enumerate(entries or []):
        if isinstance(e, dict) and e.get("id") == entry_id:
            return i, e
    return -1, None


def _entry_patch(data, require_files=True):
    # an undo (require_files=False) restores what an entry already had: a set import allows longer
    # text (setbundle.WORD_MAX / MAX_TEXT), so a restore must too, or the word could not come back
    word_max = ENTRY_WORD_MAX if require_files else setbundle.WORD_MAX
    text_max = (ENTRY_DESC_MAX, TRACK_PROMPT_MAX) if require_files else (setbundle.MAX_TEXT, setbundle.MAX_TEXT)
    """Check the fields of an entry change (FUNK-72); returns them or raises ValueError.

    word, enabled, image ("" or a picture in the library), _imageDesc, and tracks:
    {KIND: {file ("" or a sound in the library), enabled, prompt, volume 0-200}}.
    """
    if not isinstance(data, dict):
        raise _BadRequest("body must be an object")
    unknown = set(data) - {"word", "enabled", "image", "_imageDesc", "tracks"}
    if unknown:
        raise _BadRequest(f"unknown field: {sorted(unknown)[0]}")
    out = {}
    if "word" in data:
        if not isinstance(data["word"], str) or len(data["word"]) > word_max:
            raise _Refused(f"Wort: höchstens {word_max} Zeichen")
        out["word"] = data["word"]
    if "enabled" in data:
        if not isinstance(data["enabled"], bool):
            raise _BadRequest("enabled must be true or false")
        out["enabled"] = data["enabled"]
    if "_imageDesc" in data:
        if not isinstance(data["_imageDesc"], str) or len(data["_imageDesc"]) > text_max[0]:
            raise _Refused(f"Bildidee: höchstens {text_max[0]} Zeichen")
        out["_imageDesc"] = data["_imageDesc"]
    if "image" in data:
        out["image"] = _library_name(data["image"], IMAGES_DIR, "image", require_files)
    if "tracks" in data:
        if not isinstance(data["tracks"], dict):
            raise _BadRequest("tracks must be an object")
        tracks = {}
        for kind, t in data["tracks"].items():
            if kind not in TRACK_KINDS or not isinstance(t, dict):
                raise _BadRequest("tracks: unknown kind")
            if set(t) - {"file", "enabled", "prompt", "volume"}:
                raise _BadRequest(f"tracks.{kind}: unknown field")
            tt = {}
            if "file" in t:
                tt["file"] = _library_name(t["file"], SOUNDS_DIR, f"tracks.{kind}.file", require_files)
            if "enabled" in t:
                if not isinstance(t["enabled"], bool):
                    raise _BadRequest(f"tracks.{kind}.enabled must be true or false")
                tt["enabled"] = t["enabled"]
            if "prompt" in t:
                if not isinstance(t["prompt"], str) or len(t["prompt"]) > text_max[1]:
                    raise _Refused(f"{'Geräusch' if kind == 'FX' else 'Stimme'}: Text mit höchstens {text_max[1]} Zeichen")
                tt["prompt"] = t["prompt"]
            if "volume" in t:
                v = t["volume"]
                if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 200:
                    raise _Refused("Lautstärke: ganze Zahl von 0 bis 200")
                tt["volume"] = v
            tracks[kind] = tt
        out["tracks"] = tracks
    return out


def _library_name(value, folder, what, require=True):
    """"" or the plain name of a file that exists in folder; else ValueError. An undo restores what an
    entry had (require=False): a plain name is enough there, the file may be missing (an import)."""
    if value == "":
        return ""
    if not isinstance(value, str) or not _MEDIA_NAME.fullmatch(value) or value.startswith("."):
        raise _BadRequest(f"{what}: invalid file name")
    if require and not os.path.isfile(os.path.join(folder, value)):
        raise _Refused(("Das Bild gibt es nicht mehr: " if folder == IMAGES_DIR else "Den Ton gibt es nicht mehr: ") + value)
    return value


def _apply_entry_patch(entry, patch):
    _normalize_letter_entry(entry)
    for k in ("word", "enabled", "image", "_imageDesc"):
        if k in patch:
            entry[k] = patch[k]
    for kind, t in patch.get("tracks", {}).items():
        track = entry["tracks"].setdefault(kind, {"file": "", "enabled": True, "prompt": "", "volume": 100})
        track.update(t)
    _normalize_letter_entry(entry)


def _save_or_restore(entries, snapshot):
    """save_settings(), or put the entry list back as it was and raise _SaveFailed (FUNK-72):
    memory never keeps a change the file does not have (a retry would then wrongly succeed)."""
    try:
        save_settings()
    except Exception as e:
        entries[:] = snapshot
        print(f"[settings] save failed, change undone: {e}", flush=True)
        raise _SaveFailed() from e


@contextlib.contextmanager
def _entries_saving(entries, snapshot):
    """The body's change of an entry list and its save are one step, or nothing happens (_SaveFailed): nobody
    else saves a change that is taken back."""
    with _settings_write_lock:
        yield
        _save_or_restore(entries, snapshot)


def _drop_jobs_for_entry(set_id, letter, entry_id):
    """The entry is gone (removed or archived, FUNK-74): every job aiming at it, running or waiting for
    review, now only fills the library, and the pages drop its slot and its "Prüfen" offer."""
    for j in gen_jobs.values():
        t = j.get("target")
        if t and (t.get("set_id"), t.get("letter"), t.get("entry_id")) == (set_id, letter, entry_id):
            j["target"] = None
            sse_broadcast("gen_update", j)


def _detach_jobs_for(set_id, letter, entry_id, kinds):
    """An explicit choice for a slot, from any page: running jobs for that slot only fill the library."""
    for j in gen_jobs.values():
        t = j.get("target")
        if (t and j.get("status") in ("queued", "generating") and t["set_id"] == set_id and t["letter"] == letter
                and t["entry_id"] == entry_id and t["kind"] in kinds):
            j["target"] = None


def _origin(request):
    """The page that asked, as it names itself."""
    return (request.headers.get("X-FK-Client", "") if request is not None and hasattr(request, "headers") else "")[:40]


_page_writes = {}          # (page, what) → the number of the newest of its writes that arrived (FUNK-130)
PAGE_WRITES_KEEP = 500
_OVERTAKEN = {"error": "Inzwischen ist etwas anderes gewählt"}


def _overtaken(request, what):
    """True for a write that its page gave up waiting for and that arrives after a later one of the same thing:
    it must not undo that one. Pages number these writes (X-FK-Seq)."""
    page = _origin(request)
    seq = request.headers.get("X-FK-Seq", "") if page else ""
    if not re.fullmatch(r"[0-9]{1,9}", seq):
        return False
    newest = _page_writes.pop((page, what), 0)
    _page_writes[(page, what)] = max(newest, int(seq))
    while len(_page_writes) > PAGE_WRITES_KEEP:
        _page_writes.pop(next(iter(_page_writes)))
    return int(seq) < newest


def _sets_changed(request, set_id):
    """Tell every page that a set came, went or changed as a whole: its name, its order (FUNK-126)."""
    sse_broadcast("sets", {"set_id": set_id, "origin": _origin(request)})


def _letter_changed(request, set_id, letter, entry_id=None):
    """Tell every page a letter changed; origin = the page that changed it (it ignores its own echo)."""
    data = {"set_id": set_id, "letter": letter, "origin": _origin(request)}
    if entry_id:
        data["entry_id"] = entry_id
    sse_broadcast("letter", data)


async def api_patch_entry(request):
    """Change some fields of one entry, found by id (FUNK-72): every edit in the editor is one
    of these, so two pages editing different words or fields never overwrite each other."""
    set_id = request.match_info["set_id"]
    letter = keymap.norm_letter(request.match_info["letter"])
    entry_id = request.match_info["entry_id"]
    try:
        data = await request.json()
        restore = isinstance(data, dict) and data.get("restore") is True
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if k != "restore"}
        patch = _entry_patch(data, require_files=not restore)
    except ValueError as e:
        return _refused(e)
    entries = _letter_entries(set_id, letter)
    _, entry = _find_entry(entries, entry_id)
    if entry is None:
        return web.json_response(_NO_WORD, status=404)
    if restore:
        _bring_back(_patch_files(patch))
    import copy as _copy
    snapshot = _copy.deepcopy(entries)
    try:
        with _entries_saving(entries, snapshot):
            _apply_entry_patch(entry, patch)
    except _SaveFailed:
        return web.json_response(_SAVE_FAILED, status=500)
    chosen = (["IMG"] if "image" in patch else []) + [k for k, t in patch.get("tracks", {}).items() if "file" in t]
    if chosen:
        _detach_jobs_for(set_id, letter, entry_id, chosen)
    _letter_changed(request, set_id, letter, entry_id)
    return web.json_response({"ok": True, "entry": _copy.deepcopy(entry)})


async def api_delete_entry_by_id(request):
    """Remove one entry, found by id (FUNK-72); its files stay in the library."""
    set_id = request.match_info["set_id"]
    letter = keymap.norm_letter(request.match_info["letter"])
    entries = _letter_entries(set_id, letter)
    i, entry = _find_entry(entries, request.match_info["entry_id"])
    if entry is None:
        return web.json_response(_NO_WORD, status=404)
    snapshot = list(entries)
    try:
        with _entries_saving(entries, snapshot):
            entries.pop(i)
    except _SaveFailed:
        return web.json_response(_SAVE_FAILED, status=500)
    _drop_jobs_for_entry(set_id, letter, entry["id"])
    _letter_changed(request, set_id, letter, entry["id"])
    return web.json_response({"ok": True, "index": i, "entry": entry})


def _names_used_elsewhere(skip):
    """Every string in the sets and key maps except inside the object skip."""
    out, stack = set(), [settings.get("sets"), settings.get("keymaps")]
    while stack:
        v = stack.pop()
        if v is skip:
            continue
        if isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
        elif isinstance(v, str):
            out.add(v)
    return out


_entry_ops = {}             # (set, letter, entry, op id) → the first answer of an archiving or an add (FUNK-138)
ENTRY_OPS_KEEP = 200


def _entry_op_done(key, answer):
    if key[-1] is not None:
        _entry_ops[key] = answer
        while len(_entry_ops) > ENTRY_OPS_KEEP:
            _entry_ops.pop(next(iter(_entry_ops)))
    return web.json_response(answer)


async def api_archive_entry(request):
    """Archive one entry (FUNK-72): its files go to the archive (only those nothing else uses),
    then the entry goes. All or nothing: if a file cannot be archived, the ones already
    moved come back and the entry stays. Body: {"op"?}: the same op again (its answer got lost) hears the
    first answer. Answers the entry and its place too, for an undo (FUNK-138): an add with "restore"."""
    import copy as _copy
    try:
        data = await request.json()
    except ValueError:
        data = None
    op = data.get("op") if isinstance(data, dict) else None
    if op is not None and (not isinstance(op, str) or not 6 <= len(op) <= 40):
        return _bad_request("op must be an id")
    set_id = request.match_info["set_id"]
    letter = keymap.norm_letter(request.match_info["letter"])
    key = (set_id, letter, request.match_info["entry_id"], op)
    if key in _entry_ops:
        return web.json_response(_entry_ops[key])
    entries = _letter_entries(set_id, letter)
    i, entry = _find_entry(entries, request.match_info["entry_id"])
    if entry is None:
        return web.json_response(_NO_WORD, status=404)
    _normalize_letter_entry(entry)
    was = _copy.deepcopy(entry)
    files = ([("image", entry["image"])] if entry.get("image") else []) + \
            [("sound", t["file"]) for t in entry["tracks"].values() if t.get("file")]
    used = _names_used_elsewhere(entry)
    moved, kept = [], []
    for file_type, name in dict.fromkeys(files):
        folder = SOUNDS_DIR if file_type == "sound" else IMAGES_DIR
        if name in used or not os.path.isfile(os.path.join(folder, name)):
            kept.append(name)
            continue
        try:
            moved.append((file_type, name, _archive_one(file_type, name)))
        except _ArchiveError as e:
            for ft, n, dst in reversed(moved):
                _unarchive(ft, n, dst)
            return web.json_response({"error": f"{name}: {e.msg}"}, status=e.status)
    snapshot = list(entries)
    try:
        with _entries_saving(entries, snapshot):
            entries.pop(i)
    except _SaveFailed:
        for ft, n, dst in reversed(moved):                # the entry stays: its files come back too
            _unarchive(ft, n, dst)
        return web.json_response(_SAVE_FAILED, status=500)
    _drop_jobs_for_entry(set_id, letter, entry["id"])
    _letter_changed(request, set_id, letter, entry["id"])
    return _entry_op_done(key, {"ok": True, "archived": [n for _, n, _ in moved], "kept": kept, "entry": was, "index": i})


async def api_entry_media(request):
    """Put a finished file on one entry's picture or track, found by entry id (FUNK-72).

    Body: {"kind": "IMG"|"FX"|"DE"|"EN", "file": <name in the library>, "if_empty": bool}.
    A generation job's file is put on its entry only when the job is done, never before
    (a name that does not exist yet showed as a broken picture). With if_empty an occupied
    slot stays as it is (applied: false): a job that ends after the parent chose something
    else never overwrites that choice.
    """
    set_id = request.match_info["set_id"]
    letter = keymap.norm_letter(request.match_info["letter"])
    entry_id = request.match_info["entry_id"]
    try:
        data = await request.json()
    except ValueError:
        return _bad_request("body is not JSON")
    if not isinstance(data, dict):
        return _bad_request("body must be an object")
    kind, fname = data.get("kind"), data.get("file")
    if "if_empty" in data and not isinstance(data["if_empty"], bool):
        return _bad_request("if_empty must be true or false")
    if kind not in MEDIA_KINDS:
        return _bad_request(f"kind must be one of {', '.join(MEDIA_KINDS)}")
    if not isinstance(fname, str) or not _MEDIA_NAME.fullmatch(fname) or fname.startswith("."):
        return _bad_request("invalid file name")
    if not os.path.isfile(os.path.join(IMAGES_DIR if kind == "IMG" else SOUNDS_DIR, fname)):
        return web.json_response({"error": f"{'Das Bild' if kind == 'IMG' else 'Den Ton'} gibt es nicht mehr: {fname}"}, status=404)
    sets = settings.get("sets", {})
    if set_id not in sets:
        return web.json_response(_NO_SET, status=404)
    cfg = sets[set_id].get("letters", {}).get(letter)
    entries = cfg.get("entries") if isinstance(cfg, dict) else None
    entry = next((e for e in entries or [] if isinstance(e, dict) and e.get("id") == entry_id), None)
    if entry is None:
        return web.json_response(_NO_WORD, status=404)
    _normalize_letter_entry(entry)
    if kind == "IMG":
        current = entry.get("image") or ""
    else:
        current = (entry["tracks"].get(kind) or {}).get("file") or ""
    if data.get("if_empty") is True and current:
        return web.json_response({"ok": True, "applied": False, "current": current})
    import copy as _copy
    snapshot = _copy.deepcopy(entries)
    try:
        with _entries_saving(entries, snapshot):
            if kind == "IMG":
                entry["image"] = fname
            else:
                track = entry["tracks"].setdefault(kind, {"file": "", "enabled": True, "prompt": "", "volume": 100})
                track["file"] = fname
                track["enabled"] = True
    except _SaveFailed:
        return web.json_response(_SAVE_FAILED, status=500)
    if data.get("if_empty") is not True:
        _detach_jobs_for(set_id, letter, entry_id, [kind])
    _letter_changed(request, set_id, letter, entry_id)
    return web.json_response({"ok": True, "applied": True})


async def api_add_entry(request):
    """Add an entry to a letter (FUNK-72): {id?, index?, word, enabled?, image?, _imageDesc?, tracks?}.

    The editor sends its own id (kept when valid and free, else a new one) and, to undo a
    removal, the position the entry had."""
    set_id = request.match_info["set_id"]
    letter = keymap.norm_letter(request.match_info["letter"])
    try:
        data = await request.json()
    except ValueError:
        return _bad_request("body is not JSON")
    if not isinstance(data, dict):
        return _bad_request("body must be an object")
    data = dict(data)
    eid, index, op = data.pop("id", None), data.pop("index", None), data.pop("op", None)
    restore = data.pop("restore", None) is True             # an undo: the entry as it was, files may be missing
    if op is not None and (not isinstance(op, str) or not 6 <= len(op) <= 40):
        return _bad_request("op must be an id")
    key = (set_id, letter, "add", op)
    if key in _entry_ops:                       # done already, its answer got lost: not again, also if the word or a file went since
        return web.json_response(_entry_ops[key])
    if index is not None and (isinstance(index, bool) or not isinstance(index, int)):
        return _bad_request("index must be a number")
    try:
        patch = _entry_patch(data, require_files=not restore)
    except ValueError as e:
        return _refused(e)
    import copy as _copy
    entries = _letter_entries(set_id, letter, create=True)
    if entries is None:
        return web.json_response(_NO_SET, status=404)
    if isinstance(eid, str) and _ENTRY_ID.fullmatch(eid):
        i, have = _find_entry(entries, eid)
        if have is not None:                    # a repeat of an add whose answer got lost: nothing twice
            return _entry_op_done(key, {"ok": True, "id": eid, "index": i, "existed": True, "entry": _copy.deepcopy(have)})
    if restore:
        _bring_back(_patch_files(patch))
    entry = {"word": "", "image": "", "enabled": True, "tracks": {}}
    if isinstance(eid, str) and _ENTRY_ID.fullmatch(eid):
        entry["id"] = eid
    _apply_entry_patch(entry, patch)
    i = len(entries) if index is None else max(0, min(index, len(entries)))
    snapshot = list(entries)
    try:
        with _entries_saving(entries, snapshot):
            entries.insert(i, entry)
            _ensure_entry_ids(entries)
    except _SaveFailed:
        return web.json_response(_SAVE_FAILED, status=500)
    _letter_changed(request, set_id, letter, entry["id"])
    return _entry_op_done(key, {"ok": True, "id": entry["id"], "index": i, "entry": _copy.deepcopy(entry)})


# ── Numbers (per set) ────────────────────────────────────────────────────────

async def api_get_numbers(request):
    """Return the numbers dict of a set."""
    set_id = request.match_info["set_id"]
    sets = settings.get("sets", {})
    if set_id not in sets:
        return web.json_response(_NO_SET, status=404)
    nums = sets[set_id].get("numbers", {})
    import copy as _copy
    out = {}
    for digit, n in nums.items():
        _normalize_number_entry(n)
        alias = _copy.deepcopy(n)
        _add_legacy_sound_alias(alias, "DE")
        out[digit] = alias
    return web.json_response(out)


async def api_put_number(request):
    """Replace the full config for a digit.

    Accepts legacy (with `sound` field) or new (`tracks` dict) shapes.
    Always persists the new shape.
    """
    set_id = request.match_info["set_id"]
    digit = request.match_info["digit"]
    if digit not in NUMBER_KEYS:
        return _bad_request("no such digit")
    data = await _json_object(request)
    sets = settings.get("sets", {})
    if set_id not in sets:
        return web.json_response(_NO_SET, status=404)
    new_cfg = {
        "word": data.get("word", ""),
        "image_subject": data.get("image_subject", ""),
        "tracks": data.get("tracks", {}),
        "sound": data.get("sound", ""),  # transient — stripped below
        "backgrounds": [
            {"image": b.get("image", ""), "enabled": bool(b.get("enabled", True))}
            for b in data.get("backgrounds", [])
        ],
    }
    _normalize_number_entry(new_cfg)
    _strip_legacy_sound(new_cfg)

    def stands():
        for key in [k for k in _bg_tokens if k[:2] == (set_id, digit)]:
            _bg_tokens.pop(key, None)        # whatever is there now was not put there by an add (FUNK-76)
    with _saving((sets[set_id], "numbers"), after=stands):
        sets[set_id]["numbers"] = {**sets[set_id].get("numbers", {}), digit: new_cfg}
    return web.json_response({"ok": True})


# ── Numbers in the entry editor (FUNK-76) ───────────────────────────────────
# The Zahlen tab uses the letters' editor (FUNK-72): a digit is shown as one entry with the fixed id
# "number" (word; picture idea = image_subject; tracks), plus its backgrounds. Writes are small and
# by field, validated like the entries', and never kept when the save fails. Generation jobs target
# {set_id, letter: <digit>, entry_id: "number"}: a track fills only an empty slot, a picture job
# adds a background. The whole-digit PUT above stays for scripts/.
NUMBER_ENTRY_ID = "number"
NUMBER_BG_MAX = 60
_bg_ops = {}                # op id of an add, switch or removal → its first answer: a retry answers the same
BG_OPS_KEEP = 500
# (set_id, digit, image) → the token of the insertion that put that background there (in memory): an undo
# of an add deletes only that insertion, never one another page made after removing it
_bg_tokens = {}


def _bg_token_new(set_id, digit, image):
    tok = uuid.uuid4().hex[:12]
    _bg_tokens[(set_id, digit, image)] = tok
    return tok


def _number_entry_view(n):
    import copy as _copy
    _normalize_number_entry(n)
    return {"id": NUMBER_ENTRY_ID, "word": n.get("word") if isinstance(n.get("word"), str) else "",
            "enabled": True, "image": "",
            "_imageDesc": n.get("image_subject") if isinstance(n.get("image_subject"), str) else "",
            "tracks": _copy.deepcopy(n.get("tracks") or {})}


def _number_bgs(n):
    """The backgrounds as the editor shows them: plain names only, enabled true/false."""
    out = []
    for b in n.get("backgrounds") or [] if isinstance(n.get("backgrounds"), list) else []:
        if isinstance(b, dict) and isinstance(b.get("image"), str) and b["image"]:
            out.append({"image": b["image"], "enabled": b.get("enabled", True) is not False})
    return out


def _number_slot(set_id, digit):
    """(numbers dict of the set, the digit's config or None); (None, None) if the set does not exist."""
    sets = settings.get("sets", {})
    if digit not in NUMBER_KEYS or set_id not in sets or not isinstance(sets[set_id], dict):
        return None, None
    nums = sets[set_id].get("numbers")
    if not isinstance(nums, dict):
        nums = sets[set_id]["numbers"] = {}
    n = nums.get(digit)
    return nums, (n if isinstance(n, dict) else None)


def _number_for_write(set_id, digit):
    """(numbers dict, the digit's config, snapshot to restore); the config is created when missing."""
    import copy as _copy
    nums, n = _number_slot(set_id, digit)
    if nums is None:
        return None, None, None
    snapshot = _copy.deepcopy(n) if n is not None else None
    if n is None:
        n = nums[digit] = {"word": "", "image_subject": "", "tracks": {}, "backgrounds": []}
    _normalize_number_entry(n)
    _strip_legacy_sound(n)
    if not isinstance(n.get("backgrounds"), list):
        n["backgrounds"] = []
    return nums, n, snapshot


def _number_save_or_restore(nums, digit, snapshot):
    """save_settings(), or put the digit back as it was and raise _SaveFailed (like _save_or_restore)."""
    try:
        save_settings()
    except Exception as e:
        if snapshot is None:
            nums.pop(digit, None)
        else:
            nums[digit] = snapshot
        print(f"[settings] save failed, number change undone: {e}", flush=True)
        raise _SaveFailed() from e


def _number_route(request):
    set_id, digit = request.match_info["set_id"], request.match_info["digit"]
    if digit not in NUMBER_KEYS:
        return None, None, _bad_request("no such digit")
    if set_id not in settings.get("sets", {}):
        return None, None, web.json_response(_NO_SET, status=404)
    return set_id, digit, None


async def api_get_number(request):
    """One digit for the editor: {entries: [the digit as an entry], backgrounds, track_order}."""
    set_id, digit, err = _number_route(request)
    if err:
        return err
    _, n = _number_slot(set_id, digit)
    n = n if n is not None else {"word": "", "image_subject": "", "tracks": {}, "backgrounds": []}
    return web.json_response({"entries": [_number_entry_view(n)], "backgrounds": _number_bgs(n),
                              "track_order": _normalize_track_order(settings["sets"][set_id].get("track_order"))})


async def api_patch_number(request):
    """Change some fields of a digit (word, _imageDesc, tracks), like PATCH of an entry."""
    set_id, digit, err = _number_route(request)
    if err:
        return err
    if request.match_info["entry_id"] != NUMBER_ENTRY_ID:
        return web.json_response(_NO_WORD, status=404)
    try:
        data = await request.json()
        restore = isinstance(data, dict) and data.get("restore") is True
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if k != "restore"}
        patch = _entry_patch(data, require_files=not restore)
    except ValueError as e:
        return _refused(e)
    if "image" in patch or "enabled" in patch:
        return _bad_request("a number has backgrounds, not one picture, and is always on")
    if restore:
        _bring_back(_patch_files(patch))
    nums, n, snapshot = _number_for_write(set_id, digit)
    if "word" in patch:
        n["word"] = patch["word"]
    if "_imageDesc" in patch:
        n["image_subject"] = patch["_imageDesc"]
    for kind, t in patch.get("tracks", {}).items():
        n["tracks"].setdefault(kind, {"file": "", "enabled": True, "prompt": "", "volume": 100}).update(t)
    _normalize_number_entry(n)
    try:
        _number_save_or_restore(nums, digit, snapshot)
    except _SaveFailed:
        return web.json_response(_SAVE_FAILED, status=500)
    chosen = [k for k, t in patch.get("tracks", {}).items() if "file" in t]
    if chosen:
        _detach_jobs_for(set_id, digit, NUMBER_ENTRY_ID, chosen)
    _letter_changed(request, set_id, digit, NUMBER_ENTRY_ID)
    return web.json_response({"ok": True, "entry": _number_entry_view(n)})


def _bg_index(n, image):
    for i, b in enumerate(n.get("backgrounds") or []):
        if isinstance(b, dict) and b.get("image") == image:
            return i
    return -1


async def api_number_bg_add(request):
    """Add a background by name: {image, enabled?, index?, restore?}. Already there → existed: true."""
    set_id, digit, err = _number_route(request)
    if err:
        return err
    try:
        data = await request.json()
    except ValueError:
        return _bad_request("body is not JSON")
    if not isinstance(data, dict) or set(data) - {"image", "enabled", "index", "restore", "op"}:
        return _bad_request("body must be {image, enabled?, index?, restore?, op?}")
    op = data.get("op")
    if op is not None and (not isinstance(op, str) or not 6 <= len(op) <= 40):
        return _bad_request("op must be an id")
    if op is not None and op in _bg_ops:
        return web.json_response(_bg_ops[op])          # the same add again (a retry): its first answer
    restore = data.get("restore") is True
    try:
        image = _library_name(data.get("image"), IMAGES_DIR, "image", require=not restore)
    except ValueError as e:
        return _refused(e)
    enabled, index = data.get("enabled", True), data.get("index")
    if not image or not isinstance(enabled, bool) or (index is not None and (isinstance(index, bool) or not isinstance(index, int))):
        return _bad_request("image, enabled (true/false) and index (a number) please")
    if restore:
        _bring_back([("image", image)])
    nums, n, snapshot = _number_for_write(set_id, digit)
    if _bg_index(n, image) >= 0:
        return web.json_response(_bg_answer(op, {"ok": True, "existed": True}))
    if len(n["backgrounds"]) >= NUMBER_BG_MAX and not restore:   # an undo puts back what was just there
        return web.json_response({"error": f"Diese Zahl hat schon {NUMBER_BG_MAX} Hintergründe. Entferne zuerst einen."}, status=400)
    at = len(n["backgrounds"]) if index is None else max(0, min(index, len(n["backgrounds"])))
    n["backgrounds"].insert(at, {"image": image, "enabled": enabled})
    try:
        _number_save_or_restore(nums, digit, snapshot)
    except _SaveFailed:
        return web.json_response(_SAVE_FAILED, status=500)
    _letter_changed(request, set_id, digit, NUMBER_ENTRY_ID)
    return web.json_response(_bg_answer(op, {"ok": True, "index": at, "token": _bg_token_new(set_id, digit, image)}))


def _bg_answer(op, answer):
    if op is not None:
        _bg_ops[op] = answer
        while len(_bg_ops) > BG_OPS_KEEP:
            _bg_ops.pop(next(iter(_bg_ops)))
    return answer


async def api_number_bg_patch(request):
    """Switch a background on or off: {enabled, op?, if_enabled?, if_token?}. Answers whether it changed, what
    it was and the background's identity token; with if_enabled and if_token (an undo) it switches only if it
    is still that background (not a removed-and-added-again one) and still as that page left it."""
    set_id, digit, err = _number_route(request)
    if err:
        return err
    try:
        data = await request.json()
    except ValueError:
        return _bad_request("body is not JSON")
    if (not isinstance(data, dict) or not {"enabled"} <= set(data) <= {"enabled", "op", "if_enabled", "if_token"}
            or not isinstance(data["enabled"], bool) or not isinstance(data.get("if_enabled", True), bool)
            or not isinstance(data.get("if_token", ""), str)):
        return _bad_request("body must be {enabled: true|false, op?, if_enabled?, if_token?}")
    op = data.get("op")
    if op is not None and (not isinstance(op, str) or not 6 <= len(op) <= 40):
        return _bad_request("op must be an id")
    if op is not None and op in _bg_ops:
        return web.json_response(_bg_ops[op])          # a retry never re-applies a choice made since
    nums, n = _number_slot(set_id, digit)
    i = _bg_index(n, request.match_info["image"]) if n is not None else -1
    if i < 0:
        return web.json_response({"error": "Den Hintergrund gibt es nicht mehr"}, status=404)
    image = request.match_info["image"]
    tok = _bg_tokens.get((set_id, digit, image)) or _bg_token_new(set_id, digit, image)   # its identity
    was = n["backgrounds"][i].get("enabled", True) is not False
    if (was == data["enabled"] or ("if_enabled" in data and was != data["if_enabled"])
            or ("if_token" in data and data["if_token"] != tok)):
        # nothing to do, or changed (or replaced) by someone else since: no write, nothing for an undo
        return web.json_response(_bg_answer(op, {"ok": True, "changed": False, "was": was, "token": tok}))
    nums, n, snapshot = _number_for_write(set_id, digit)
    n["backgrounds"][i]["enabled"] = data["enabled"]
    try:
        _number_save_or_restore(nums, digit, snapshot)
    except _SaveFailed:
        return web.json_response(_SAVE_FAILED, status=500)
    _letter_changed(request, set_id, digit, NUMBER_ENTRY_ID)
    return web.json_response(_bg_answer(op, {"ok": True, "changed": True, "was": was, "token": tok}))


async def api_number_bg_delete(request):
    """Take a background off the digit (the picture stays in the library). Not there → removed: false.
    Body (optional): {op, if_token}: a retry with the same op gets the first answer; with if_token
    (an undo of an add) only the insertion with that token is taken off."""
    set_id, digit, err = _number_route(request)
    if err:
        return err
    try:
        data = await request.json()
    except Exception:
        data = None
    op = data.get("op") if isinstance(data, dict) else None
    if op is not None and (not isinstance(op, str) or not 6 <= len(op) <= 40):
        return _bad_request("op must be an id")
    if op is not None and op in _bg_ops:
        return web.json_response(_bg_ops[op])
    if_token = data.get("if_token") if isinstance(data, dict) else None
    if if_token is not None and not isinstance(if_token, str):
        return _bad_request("if_token must be text")
    image = request.match_info["image"]
    nums, n = _number_slot(set_id, digit)
    i = _bg_index(n, image) if n is not None else -1
    if i < 0 or (if_token is not None and _bg_tokens.get((set_id, digit, image)) != if_token):
        return web.json_response(_bg_answer(op, {"ok": True, "removed": False}))
    nums, n, snapshot = _number_for_write(set_id, digit)
    gone = n["backgrounds"].pop(i)
    try:
        _number_save_or_restore(nums, digit, snapshot)
    except _SaveFailed:
        return web.json_response(_SAVE_FAILED, status=500)
    _bg_tokens.pop((set_id, digit, image), None)
    _letter_changed(request, set_id, digit, NUMBER_ENTRY_ID)
    return web.json_response(_bg_answer(op, {"ok": True, "removed": True, "index": i, "enabled": gone.get("enabled", True) is not False}))


async def api_delete_entry(request):
    """Delete an entry by index from a letter."""
    set_id = request.match_info["set_id"]
    letter = keymap.norm_letter(request.match_info["letter"])
    index = int(request.match_info["index"])
    sets = settings.get("sets", {})
    if set_id not in sets:
        return web.json_response(_NO_SET, status=404)
    cfg = sets[set_id].get("letters", {}).get(letter, {})
    entries = cfg.get("entries", [])
    if 0 <= index < len(entries):
        with _saving((cfg, "entries")):
            cfg["entries"] = entries[:index] + entries[index + 1:]
        return web.json_response({"ok": True})
    return web.json_response(_NO_WORD, status=400)


# ── Files ────────────────────────────────────────────────────────────────────

async def api_get_sounds(request):
    os.makedirs(SOUNDS_DIR, exist_ok=True)
    files = sorted(f for f in os.listdir(SOUNDS_DIR) if f.endswith((".mp3", ".wav", ".ogg")))
    return web.json_response(files)


_normalize_all_lock = threading.Lock()         # one run at a time: two would write the same files


def _same_bytes(a, b):
    """True when both files hold exactly the same bytes."""
    if os.path.getsize(a) != os.path.getsize(b):
        return False
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            ca, cb = fa.read(65536), fb.read(65536)
            if ca != cb:
                return False
            if not ca:
                return True


def _file_id(st):
    """What tells one state of a file from another: the same inode, size and change time."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _normalize_backup(src, backup):
    """FUNK-145: make sure a complete copy of the sound sits under the backup name.

    Returns (reason, None, False) when the sound must stay as it is (reason in German), else
    (None, identity of the sound the backup was checked against (see _normalize_swap),
    whether this call made the backup). The sound is looked at under _library_names_lock:
    a name is only made under it, with the whole file, so a copy still being written is
    finished first. The backup is copied in the private staging folder, compared byte for
    byte and only then hard-linked into place, never over a name and never by copying into
    it, so a copy that breaks off never looks like a backup (where links do not work there is
    no backup and the sound stays). A backup that is already there counts only when it is a
    regular file with the same bytes as the sound: without a marker the sound is still the
    original, so anything else is a broken or foreign copy. A sound that changes while it is
    read stays as it is."""
    import shutil
    changing = "Der Ton wird gerade geändert, Ton unverändert"
    try:
        with _library_names_lock:
            st = os.lstat(src)
        if not stat.S_ISREG(st.st_mode):
            return "Kein normaler Ton, Ton unverändert", None, False
        before = _file_id(st)
        if os.path.lexists(backup):
            if not stat.S_ISREG(os.lstat(backup).st_mode):        # a link to the sound itself would "match"
                return "Die Sicherung ist keine normale Datei, Ton unverändert", None, False
            if not _same_bytes(src, backup):
                return "Die Sicherung passt nicht zum Ton, Ton unverändert", None, False
            return (None, before, False) if _file_id(os.lstat(src)) == before else (changing, None, False)
    except OSError:
        return "Die Sicherung lässt sich nicht prüfen, Ton unverändert", None, False
    part = None
    try:
        part = _staging("mp3")
        shutil.copy2(src, part)
        if not _same_bytes(src, part):
            raise OSError("copy differs")
        if _file_id(os.lstat(src)) != before:
            return changing, None, False
        with _library_names_lock:               # a link only: the backup is whole or not there, even
            os.link(part, backup, follow_symlinks=False)    # if the process ends (no copy into its name)
        return None, before, True
    except Exception as e:
        print(f"[norm] no backup of {src}: {e}", flush=True)
        return "Keine Sicherung möglich, Ton unverändert", None, False
    finally:
        if part:
            _remove_quiet(part)


def _normalize_swap(src, backup, out, ident):
    """FUNK-145: put the normalized file over the sound, only while the sound is still exactly
    the one that was backed up. Returns None when done, else the reason (German).

    Every name in the library is made (_publish_exact) or taken away (_archive_one) under
    _library_names_lock; held here from the last look until the replace, no other writer
    comes in between: a sound taken away is not brought back, a newer one is not written
    over, and a copy still being written is finished first and then seen as changed.
    The bytes are compared before, outside the lock (FUNK-150: it is held only for moments,
    request handlers wait for it on the event loop); under it, the sound and the backup must
    still be the very files that were compared (same inode, size and change time).
    (A set import writes names its own way: the batch and an import never run together.)"""
    changed = "Der Ton hat sich inzwischen geändert, Ton unverändert"
    try:
        st = os.lstat(src)
    except FileNotFoundError:
        return "Der Ton ist inzwischen weg"
    if not stat.S_ISREG(st.st_mode) or _file_id(st) != ident:
        return changed
    try:
        bst = os.lstat(backup)
        whole = stat.S_ISREG(bst.st_mode) and _same_bytes(src, backup)
    except FileNotFoundError:
        if not os.path.lexists(src):
            return "Der Ton ist inzwischen weg"
        whole = False
    if not whole:
        return "Die Sicherung passt nicht mehr zum Ton, Ton unverändert"
    with _library_names_lock:
        try:
            st = os.lstat(src)
        except FileNotFoundError:
            return "Der Ton ist inzwischen weg"
        if not stat.S_ISREG(st.st_mode) or _file_id(st) != ident:
            return changed
        try:
            bnow = os.lstat(backup)
        except FileNotFoundError:
            return "Die Sicherung passt nicht mehr zum Ton, Ton unverändert"
        if not stat.S_ISREG(bnow.st_mode) or _file_id(bnow) != _file_id(bst):
            return "Die Sicherung passt nicht mehr zum Ton, Ton unverändert"
        os.replace(out, src)
    return None


async def api_normalize_all_state(request):
    return web.json_response({"running": _normalize_all_lock.locked()})


async def api_normalize_all_sounds(request):
    """Batch-normalize every mp3 in /data/sounds (FUNK-1).

    Run this once after enabling normalization on an existing library. Each
    file is backed up into /data/ai-generated/sounds/<name>_original.mp3 the
    first time it's processed (idempotent — detects the backup to avoid
    re-processing).

    Progress is streamed via SSE `normalize_progress` events; also returned
    as a summary when complete.
    """
    if not _normalize_enabled():
        return web.json_response({"error": "„Gleiche Lautheit“ ist ausgeschaltet (Einstellungen → Ton)"}, status=400)
    try:
        proc = await asyncio.get_running_loop().run_in_executor(
            None, lambda: subprocess.run(["ffmpeg", "-version"], capture_output=True, timeout=5))
        if proc.returncode != 0:
            return web.json_response({"error": "ffmpeg nicht verfügbar"}, status=500)
    except FileNotFoundError:
        return web.json_response({"error": "ffmpeg nicht installiert"}, status=500)
    except subprocess.TimeoutExpired:
        return web.json_response({"error": "ffmpeg antwortet nicht"}, status=500)
    if not _normalize_all_lock.acquire(blocking=False):
        return web.json_response({"error": "Das Angleichen läuft schon"}, status=409)
    if _committing:                           # FUNK-145: the other way round (both checks run without a pause)
        _normalize_all_lock.release()
        return web.json_response({"error": "Gerade wird ein Set importiert. Versuch es gleich nochmal."}, status=409)

    def _run():
        summary = {"total": 0, "done": 0, "skipped": 0, "failed": 1, "errors": ["Das Angleichen ist abgebrochen"]}
        try:
            summary = _normalize_all()
        except Exception as e:
            print(f"[norm] batch broke off: {e}", flush=True)
        finally:
            _normalize_all_lock.release()      # before the end is told: who asks then hears the same
        sse_broadcast("normalize_progress", {"status": "complete", **summary})
        print(f"[norm] batch complete: {summary}", flush=True)

    def _normalize_all():
        os.makedirs(AI_SOUNDS_DIR, exist_ok=True)
        files = sorted(f for f in os.listdir(SOUNDS_DIR) if f.lower().endswith(".mp3") and not f.startswith("."))
        total = len(files)
        done = 0
        skipped = 0
        failed = 0
        errors = []                            # FUNK-145: the first few reasons, for the end
        def fail(i, fname, why):
            nonlocal failed
            failed += 1
            if len(errors) < 3:
                errors.append(f"{fname}: {why}")
            sse_broadcast("normalize_progress", {"file": fname, "index": i, "total": total, "status": "error", "error": why})
        for i, fname in enumerate(files):
            sse_broadcast("normalize_progress", {"file": fname, "index": i, "total": total, "status": "start"})
            src = os.path.join(SOUNDS_DIR, fname)
            backup = os.path.join(AI_SOUNDS_DIR, fname.rsplit(".", 1)[0] + "_original.mp3")
            marker = os.path.join(AI_SOUNDS_DIR, fname.rsplit(".", 1)[0] + "_normalized.marker")
            if os.path.exists(marker):
                skipped += 1
                sse_broadcast("normalize_progress", {"file": fname, "index": i, "total": total, "status": "skipped"})
                continue
            # FUNK-145: the original is only written over when a complete backup of it is there,
            # and only while it is still that very file
            why, ident, made = _normalize_backup(src, backup)
            if why:
                fail(i, fname, why)
                continue
            out = None
            try:
                out = _staging("mp3")
                ok = normalize_mp3(backup, out)        # from the backup: what was checked is what is normalized
                if not (ok and os.path.isfile(out) and os.path.getsize(out) > 0):
                    fail(i, fname, "Angleichen fehlgeschlagen, Ton unverändert")
                    continue
                why = _normalize_swap(src, backup, out, ident)
            except OSError as e:
                print(f"[norm] {fname} not saved: {e}", flush=True)
                why = "Die angeglichene Datei konnte nicht gespeichert werden, Ton unverändert"
            finally:
                if out:
                    _remove_quiet(out)                 # gone already when it replaced the sound
            if why:
                if made:                               # this run's backup is of a sound that is not there any more
                    _remove_quiet(backup)
                fail(i, fname, why)
                continue
            try:                                       # so it is not normalized twice
                with open(marker, "w") as m:
                    m.write(str(int(time.time())))
            except OSError as e:                       # next time the backup differs from the sound: it stays
                print(f"[norm] {fname} normalized, marker not written: {e}", flush=True)
            done += 1
            sse_broadcast("normalize_progress", {"file": fname, "index": i, "total": total, "status": "done"})
        return {"total": total, "done": done, "skipped": skipped, "failed": failed, "errors": errors}

    try:
        threading.Thread(target=_run, daemon=True).start()
    except RuntimeError as e:
        _normalize_all_lock.release()
        print(f"[norm] batch not started: {e}", flush=True)
        return web.json_response({"error": "Das Angleichen konnte nicht starten"}, status=500)
    return web.json_response({"ok": True, "message": "Normalisierung läuft — siehe SSE normalize_progress."})


UPLOAD_EXTS = {"sound": ("mp3", "wav", "ogg"), "image": ("png", "jpg", "jpeg", "gif")}   # what the library lists
# FUNK-149: what a phone's recorder or a browser makes; taken only to be turned into mp3 (paplay plays no AAC)
UPLOAD_CONVERT = {"sound": ("m4a", "aac", "webm", "opus"), "image": ()}
# the demuxer ffmpeg must use for a file of this ending: never the one it guesses from the content, so a
# "recording" that is a playlist (HLS, concat) cannot make it read other files
FFMPEG_DEMUXER = {"mp3": "mp3", "wav": "wav", "ogg": "ogg", "m4a": "mov", "aac": "aac", "webm": "matroska", "opus": "ogg"}
UPLOAD_MAX_BYTES = {"sound": 20 * 1024 * 1024, "image": 10 * 1024 * 1024}


class _UploadTooLarge(Exception):
    pass


def _upload_name(raw, kind):
    """The plain name an upload asks for, or None (FUNK-73).

    Only the last part of the browser's name counts (it was joined onto the data folder
    as is, "../" included); no hidden files and only the kind's extensions. The name it
    gets in the end is a free one (see _publish_new).
    """
    if not isinstance(raw, str):
        return None
    name = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name.startswith(".") or not _MEDIA_NAME.fullmatch(name):
        return None
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem or ext.lower() not in UPLOAD_EXTS[kind] + UPLOAD_CONVERT[kind]:
        return None
    return name


FFMPEG_ERR_KEEP = 4096          # what is kept of ffmpeg's error output: a broken file can write megabytes of it
RECORDING_MAX_S = 120          # FUNK-149: a word's recording is seconds long; longer ones are refused
RECORDING_BYTES_PER_S = 16000  # 128 kbit/s CBR mp3
RECORDING_MAX_BYTES = RECORDING_BYTES_PER_S * RECORDING_MAX_S + 8192
RECORDING_MIN_BYTES = 1024     # less is a header without sound (a real word's recording is several KB)
_convert_slots = threading.BoundedSemaphore(2)      # conversions at once: each one is a whole ffmpeg


def _run_ffmpeg(argv, timeout):
    """Run ffmpeg without input; its error output is read as it comes and only the first FFMPEG_ERR_KEEP
    bytes are kept, so neither memory nor disk fills up. Returns (exit code, error head). Raises
    FileNotFoundError (no ffmpeg) and subprocess.TimeoutExpired (the process is killed first)."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    kept, reader = bytearray(), None

    def drain():
        for chunk in iter(lambda: proc.stderr.read(65536), b""):
            if len(kept) < FFMPEG_ERR_KEEP:
                kept.extend(chunk[:FFMPEG_ERR_KEEP - len(kept)])
    try:
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()                      # no thread to be had: the process is still ended below
        code = proc.wait(timeout=timeout)
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        if reader is not None and reader.is_alive():
            reader.join(5)
        proc.stderr.close()
    return code, bytes(kept)


class _UnreadableAudio(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status, self.msg = status, msg


def _convert_to_mp3(path):
    """FUNK-149: a recording (m4a, aac, webm, opus) as a complete mp3 in the staging folder; returns its path.
    The demuxer comes from the file's ending (FFMPEG_DEMUXER), never from a guess. At most RECORDING_MAX_S
    are decoded and written, and only two conversions run at once. Raises _UnreadableAudio."""
    ext = path.rpartition(".")[2].lower()
    if not _convert_slots.acquire(timeout=30):
        raise _UnreadableAudio(503, "Gerade werden andere Aufnahmen umgewandelt. Versuch es gleich nochmal.")
    out = None
    try:
        out = _staging("mp3")
        try:
            # -xerror: the first broken frame ends it; -t: never much more than allowed is decoded and
            # written, so a small file that decodes to hours fills neither time nor disk
            # -fs: a hard cap on what is written, whatever the input's timestamps say; -abort_on: no sound, no file
            code, err = _run_ffmpeg(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-xerror",
                                     "-abort_on", "empty_output",
                                     "-f", FFMPEG_DEMUXER[ext], "-i", path, "-vn", "-t", str(RECORDING_MAX_S + 1),
                                     "-fs", str(RECORDING_MAX_BYTES + 1),
                                     "-ar", "44100", "-b:a", "128k", "-f", "mp3", out], timeout=120)
        except RuntimeError:                # no thread for reading its output
            raise _UnreadableAudio(503, "Gerade geht das nicht. Versuch es gleich nochmal.") from None
        except FileNotFoundError:
            raise _UnreadableAudio(500, "ffmpeg fehlt auf dem Server: so lassen sich nur mp3, wav und ogg hochladen") from None
        except subprocess.TimeoutExpired:
            raise _UnreadableAudio(415, "Diese Aufnahme ließ sich nicht umwandeln (zu lange). Versuch es mit einer kürzeren.") from None
        size = os.path.getsize(out) if os.path.isfile(out) else 0
        if code != 0 or size == 0:
            print(f"[upload] not converted ({ext}): {err.decode('utf-8', 'replace')[:300]}", flush=True)
            raise _UnreadableAudio(415, "Diese Aufnahme lässt sich nicht lesen. Ist es wirklich eine Tonaufnahme?")
        if size < RECORDING_MIN_BYTES:
            raise _UnreadableAudio(415, "In dieser Aufnahme ist kein Ton.")
        if size > RECORDING_MAX_BYTES:
            raise _UnreadableAudio(413, f"Die Aufnahme ist zu lang (höchstens {RECORDING_MAX_S // 60} Minuten).")
        return out
    except BaseException:
        if out:
            _remove_quiet(out)
        raise
    finally:
        _convert_slots.release()


def _submit(fn, *args):
    """fn(*args) on the event loop's executor; a future (raises at once if it cannot be submitted)."""
    return asyncio.get_running_loop().run_in_executor(None, fn, *args)


async def _publish_upload(publish, want, folders, cleanup):
    """FUNK-150: an upload's publication. The name is claimed on the event loop (_claim_media_name keeps names
    unique only there, against generation jobs too); the file work runs in the executor, so where it has to
    copy (staging on another file system) the loop does not wait. publish(name) puts the files under that
    name and raises FileExistsError if another writer took it meanwhile: then the next free name. cleanup()
    runs once at the end; after a cancelled request once the running publish has ended (the file is then in
    the library all the same). A publication that cannot be started raises _UnreadableAudio(503)."""
    stem, _, ext = want.rpartition(".")
    deferred = False
    try:
        for _ in range(8):
            name = _claim_media_name(want, stem, ext, folders)
            try:
                fut = _submit(publish, name)
            except Exception as e:
                print(f"[upload] not published: {e!r}", flush=True)
                raise _UnreadableAudio(503, "Gerade geht das nicht. Versuch es gleich nochmal.") from None
            try:
                await asyncio.shield(fut)
            except asyncio.CancelledError:
                deferred = True

                def ended(f):
                    try:
                        if not f.cancelled() and f.exception() is not None:
                            print(f"[upload] publication after a cancelled request failed: {f.exception()!r}", flush=True)
                    finally:
                        cleanup()
                fut.add_done_callback(ended)
                raise
            except FileExistsError:
                continue
            return name
        raise FileExistsError(want)
    finally:
        if not deferred:
            cleanup()


def _upload_sound_prepare(tmp, convert):
    """The upload's files, made off the event loop: (raw, src, normalized). raw = the complete sound to keep as
    the reference (tmp itself, or its mp3), src = the file to publish (raw, or its normalized copy)."""
    raw = _convert_to_mp3(tmp) if convert else tmp
    try:
        src, normed = _normalize_staged(raw)
    except BaseException:
        if raw != tmp:
            _remove_quiet(raw)
        raise
    return raw, src, normed


def _staging(ext):
    """A fresh path in the private staging folder: on the data volume (links work), outside
    every folder a route serves (FUNK-73: /ai served the old upload temp files)."""
    folder = os.path.join(DATA_DIR, ".staging")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, f"{uuid.uuid4().hex}.{ext}")


_library_names_lock = threading.Lock()   # FUNK-145: a name of the library is made or taken away, or a sound
                                          # is written over by the loudness batch: one at a time (see _normalize_swap)


_LINK_ERRNOS = (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP)


def _link_or_none(src, dst):
    """os.link without following links; False where links do not work, FileExistsError if dst is taken."""
    try:
        os.link(src, dst, follow_symlinks=False)
        return True
    except FileExistsError:
        raise
    except NotImplementedError:
        return False
    except OSError as e:
        if e.errno not in _LINK_ERRNOS:
            raise
        return False


def _copy_exclusive(src, dst):
    """Copy src into a new file dst ("x": never over a name, never through a link); a failed copy leaves nothing."""
    made = False
    try:
        with open(src, "rb") as fi, open(dst, "xb") as fo:
            made = True
            shutil.copyfileobj(fi, fo)
    except BaseException:
        if made:
            _remove_quiet(dst)
        raise


def _publish_exact(src, dst):
    """Put a complete file at dst, never over an existing path and never through one.

    link() and open(..., "x") fail on any existing name, a dangling symlink included, and
    never follow it. Raises FileExistsError if dst is taken; a failed copy leaves nothing.
    The name appears under _library_names_lock (FUNK-145), which is held only for that moment
    (FUNK-150: request handlers wait for it on the event loop): where src cannot be linked
    (another file system), it is first copied to a hidden file beside dst outside the lock and
    that one is linked in. Only where the folder takes no links at all is the copy made under it.
    """
    with _library_names_lock:
        if _link_or_none(src, dst):
            return
    side = os.path.join(os.path.dirname(dst) or ".", f".{uuid.uuid4().hex}.part")
    _copy_exclusive(src, side)
    try:
        with _library_names_lock:
            if not _link_or_none(side, dst):
                _copy_exclusive(side, dst)
    finally:
        _remove_quiet(side)


def _publish_new(src, folder, want, folders):
    """Put src into folder under a free name based on want; return that name (FUNK-73).

    Another writer (a set import) taking the name meanwhile just means the next free one.
    """
    stem, _, ext = want.rpartition(".")
    for _ in range(8):
        name = _claim_media_name(want, stem, ext, folders)
        try:
            _publish_exact(src, os.path.join(folder, name))
            return name
        except FileExistsError:
            continue
    raise FileExistsError(want)


def _normalize_staged(raw, *, generated=False):
    """Normalize a staged sound into a second staged file. Returns (path to publish, normalized).

    Uploads retain their original file on failure. A failed encode of provider
    audio must stop the job before either file enters the library.
    """
    out = _staging(raw.rpartition(".")[2])
    try:
        normed = normalize_mp3(raw, out, generated=generated)
    except OSError:                         # its own fallback copy failed (disk full): the raw file is complete
        _remove_quiet(out)
        if generated:
            raise
        return raw, False
    except BaseException:
        _remove_quiet(out)
        raise
    if normed and os.path.isfile(out) and os.path.getsize(out) > 0:
        return out, True
    _remove_quiet(out)
    return raw, False


def _store_generated_sound(audio_data, filename):
    """A generation job's sound: staged, normalized, published exclusively as /sounds/<filename>,
    the raw file kept next to the AI sounds (best effort). Returns whether it was normalized."""
    raw = _staging(filename.rpartition(".")[2] or "mp3")
    src = raw
    try:
        with open(raw, "xb") as f:
            f.write(audio_data)
        src, normed = _normalize_staged(raw, generated=True)
        os.makedirs(SOUNDS_DIR, exist_ok=True)
        parts = (audio_data, Path(src).read_bytes()) if normed else (audio_data,)
        with ai_accounts.provider_commit(*parts):
            _publish_exact(src, os.path.join(SOUNDS_DIR, filename))
            try:
                os.makedirs(AI_SOUNDS_DIR, exist_ok=True)
                _publish_exact(raw, os.path.join(AI_SOUNDS_DIR, filename))
            except OSError:
                pass
        return normed
    finally:
        _remove_quiet(raw)
        if src != raw:
            _remove_quiet(src)


async def _receive_upload(request, kind):
    """The request's first file field, read into a private temp file.

    Returns (temp path, wanted name, None) or (None, None, error response). The temp
    file is removed on every failure, a cancelled request included.
    """
    try:
        reader = await request.multipart()
        field = await reader.next()
    except Exception:
        return None, None, _bad_request("multipart upload expected")
    want = _upload_name(getattr(field, "filename", None), kind) if field is not None else None
    if not want:
        allowed = ", ".join(UPLOAD_EXTS[kind] + UPLOAD_CONVERT[kind])
        return None, None, web.json_response({"error": f"Dateiname ungültig (erlaubt: {allowed})"}, status=400)
    tmp, size, ok = None, 0, False
    try:
        tmp = _staging(want.rpartition(".")[2])
        with open(tmp, "xb") as f:
            while True:
                chunk = await field.read_chunk()
                if not chunk:
                    break
                size += len(chunk)
                if size > UPLOAD_MAX_BYTES[kind]:
                    raise _UploadTooLarge()
                f.write(chunk)
        ok = True
    except _UploadTooLarge:
        mb = UPLOAD_MAX_BYTES[kind] // (1024 * 1024)
        return None, None, web.json_response({"error": f"Datei zu groß (höchstens {mb} MB)"}, status=413)
    except OSError:
        return None, None, web.json_response({"error": "Die Datei konnte nicht gespeichert werden (Speicher voll?)"}, status=507)
    finally:
        if not ok and tmp:
            _remove_quiet(tmp)
    return tmp, want, None


async def api_upload_sound(request):
    """Upload a sound file. Normalizes the result (FUNK-1) unless disabled.

    The upload is staged privately, normalized there, and only a complete file is
    published into /data/sounds under a free name (FUNK-73): use the response. The
    original stays next to the AI sounds for reference (best effort, never partial).
    """
    tmp, want, err = await _receive_upload(request, "sound")
    if err:
        return err
    stem, _, ext = want.rpartition(".")
    convert = ext.lower() in UPLOAD_CONVERT["sound"]          # FUNK-149: a phone's recording becomes an mp3
    if convert:
        want = stem + ".mp3"
    try:
        fut = _submit(_upload_sound_prepare, tmp, convert)
    except Exception as e:                  # FUNK-150: not even started (no executor): the upload goes
        _remove_quiet(tmp)
        print(f"[upload] not started: {e!r}", flush=True)
        return web.json_response({"error": "Gerade geht das nicht. Versuch es gleich nochmal."}, status=503)
    try:
        raw, src, normed = await asyncio.shield(fut)
    except asyncio.CancelledError:
        # the worker keeps running: it owns tmp until it ends; clean all of it up then
        def _after(f):
            _remove_quiet(tmp)
            if not f.cancelled() and f.exception() is None:
                for p in set(f.result()[:2]) - {tmp}:
                    _remove_quiet(p)
        fut.add_done_callback(_after)
        raise
    except _UnreadableAudio as e:
        _remove_quiet(tmp)
        return web.json_response({"error": e.msg}, status=e.status)
    except OSError:
        _remove_quiet(tmp)
        return web.json_response({"error": "Die Datei konnte nicht gespeichert werden (Speicher voll?)"}, status=507)
    except Exception as e:                  # FUNK-149: whatever else, the upload is not left in staging
        _remove_quiet(tmp)
        print(f"[upload] sound not prepared: {e!r}", flush=True)
        return web.json_response({"error": "Die Datei konnte nicht verarbeitet werden. Versuch es gleich nochmal."}, status=500)
    def publish(name):
        os.makedirs(SOUNDS_DIR, exist_ok=True)
        _publish_exact(src, os.path.join(SOUNDS_DIR, name))
        try:
            os.makedirs(AI_SOUNDS_DIR, exist_ok=True)
            _publish_exact(raw, os.path.join(AI_SOUNDS_DIR, name))
        except OSError:
            pass

    def cleanup():
        for p in {tmp, raw, src}:
            _remove_quiet(p)
    try:
        name = await _publish_upload(publish, want, SOUND_DIRS, cleanup)
    except _UnreadableAudio as e:
        return web.json_response({"error": e.msg}, status=e.status)
    except OSError:
        return web.json_response({"error": "Die Datei konnte nicht gespeichert werden (Speicher voll?)"}, status=507)
    return web.json_response({"ok": True, "file": name, "normalized": normed})


async def api_get_images(request):
    os.makedirs(IMAGES_DIR, exist_ok=True)
    files = sorted(f for f in os.listdir(IMAGES_DIR) if f.endswith((".png", ".jpg", ".jpeg", ".gif")))
    return web.json_response(files)


async def api_upload_image(request):
    """Upload a picture into the library under a plain, free name (FUNK-73): use the response."""
    tmp, want, err = await _receive_upload(request, "image")
    if err:
        return err
    def publish(name):
        os.makedirs(IMAGES_DIR, exist_ok=True)
        _publish_exact(tmp, os.path.join(IMAGES_DIR, name))
    try:
        name = await _publish_upload(publish, want, IMAGE_DIRS, lambda: _remove_quiet(tmp))
    except _UnreadableAudio as e:              # not started: the same answer as for a sound
        return web.json_response({"error": e.msg}, status=e.status)
    except OSError:
        return web.json_response({"error": "Die Datei konnte nicht gespeichert werden (Speicher voll?)"}, status=507)
    return web.json_response({"ok": True, "file": name})


async def api_stop(request):
    """Stop what plays on the device (the page's "Alles stoppen", FUNK-130). No key press: whatever the space bar is
    assigned to, right after a start too, and neither a key to learn nor activity in the quiz, which goes on."""
    stop_all_sounds()
    return web.json_response({"ok": True, "quiz": quiz_engine.active})


async def api_test_key(request):
    letter = keymap.norm_letter(request.match_info["letter"])
    handle_key(letter, _raw_for_key(letter), virtual=True)
    return web.json_response({"ok": True, "letter": letter})


def _raw_for_key(key_name):
    """The code a physical key sends for a (layout-translated) key name: inverse layout.

    The main block wins over the number pad: the test key "1" is the digit-row 1
    (not KP1), and German "+" is the + key (RIGHTBRACE), as before FUNK-64.
    """
    from keyboard import LAYOUTS
    layout = LAYOUTS.get(_language(), {})
    for raw, key in layout.items():
        if key == key_name and not raw.startswith("KP"):
            return raw
    return key_name


# ── Quiz API (FUNK-39) ───────────────────────────────────────────────────────

def _quiz_payload():
    pool = _quiz_pool([])
    history = settings.get("quiz_history")
    return {
        **quiz_engine.snapshot(),
        "config": _quiz_config(),
        "history": history[:quiz.HISTORY_MAX] if isinstance(history, list) else [],
        "alphabet": list(_quiz_alphabet()),
        "available": {letter: len(entries) for letter, entries in pool.items()},
        "options": {"modes": quiz.MODES, "questions": list(quiz.QUESTION_COUNTS),
                    "remind_seconds": list(quiz.REMIND_CHOICES), "max_tries": quiz.MAX_TRIES},
    }


async def _quiz_body(request):
    if not request.can_read_body:
        return {}
    return await _json_object(request)


async def api_quiz_get(request):
    return web.json_response(_quiz_payload())


def _quiz_config_changed(request):
    sse_broadcast("quiz_config", {"origin": _origin(request)})      # the other pages read it (FUNK-126)


async def api_quiz_config(request):
    """Change the settings that are sent; the others stay, also as another page set them a moment ago (FUNK-126).
    The page sends all of them, for a server from before that, and names what it changes in "change"."""
    try:
        body = await _quiz_body(request)
        change = body.pop("change", None)
        if isinstance(change, list):
            body = {k: v for k, v in body.items() if k in change}
        cfg = quiz.validate_config({**_quiz_config(), **body}, keymap.LETTERS)
    except (quiz.QuizError, ValueError) as e:
        return _refused(e)
    with _saving("quiz", after=lambda: _quiz_config_changed(request)):
        settings["quiz"] = cfg
    return web.json_response(_quiz_payload())


async def api_quiz_start(request):
    """Start with the settings sent along (they are saved), else the saved ones."""
    try:
        body = await _quiz_body(request)
        cfg = quiz.validate_config(body["config"], keymap.LETTERS) if "config" in body else _quiz_config()
    except (quiz.QuizError, ValueError) as e:
        return _refused(e)
    if "config" in body:
        with _saving("quiz", after=lambda: _quiz_config_changed(request)):
            settings["quiz"] = cfg
    try:
        # playback starts processes (pactl): off the event loop
        await asyncio.get_running_loop().run_in_executor(None, quiz_engine.start, cfg)
    except quiz.QuizError as e:
        return web.json_response({**_quiz_payload(), "error": str(e)}, status=409)
    return web.json_response(_quiz_payload())


async def api_quiz_stop(request):
    await asyncio.get_running_loop().run_in_executor(None, quiz_engine.stop)
    return web.json_response(_quiz_payload())


async def api_quiz_repeat(request):
    await asyncio.get_running_loop().run_in_executor(None, quiz_engine.repeat)
    return web.json_response(_quiz_payload())


# ── Progress API (FUNK-40) ───────────────────────────────────────────────────

async def api_progress_get(request):
    return web.json_response(letter_progress.snapshot())


async def api_dashboard_get(request):
    """The parent dashboard (FUNK-42): days, periods, latest sessions."""
    return web.json_response(letter_progress.dashboard())


def _csv_response(text, name):
    """A CSV download: UTF-8 with a byte-order mark, so spreadsheet apps read the umlauts."""
    filename = f"funkeykid-{name}-{time.strftime('%Y-%m-%d')}.csv"
    return web.Response(body=("\ufeff" + text).encode("utf-8"), content_type="text/csv", charset="utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"',
                                 "Cache-Control": "no-store"})


async def api_progress_sessions_csv(request):
    return _csv_response(letter_progress.sessions_csv(), "sitzungen")


async def api_progress_letters_csv(request):
    return _csv_response(letter_progress.letters_csv(), "tasten")


async def _progress_saved_snapshot():
    """Save now (off the event loop), tell every parent page, answer with the new state."""
    await asyncio.get_running_loop().run_in_executor(None, _progress_save)
    snap = letter_progress.snapshot()
    sse_broadcast("progress", snap)
    return web.json_response(snap)


async def api_progress_config(request):
    try:
        data = await request.json()
        if not isinstance(data, dict) or "mastery" not in data:
            raise _BadRequest("body must be {\"mastery\": n}")
        if _overtaken(request, "mastery"):
            return web.json_response(_OVERTAKEN, status=409)
        letter_progress.set_mastery(data["mastery"])
    except ValueError as e:         # ProgressError, and a body that is not JSON
        return _refused(e)
    return await _progress_saved_snapshot()


async def api_progress_reset(request):
    if _overtaken(request, "reset"):                # reset again meanwhile, and played since
        return web.json_response(_OVERTAKEN, status=409)
    letter_progress.reset()
    print("[progress] reset by the parent page", flush=True)
    return await _progress_saved_snapshot()


# ── Key map API (FUNK-62) ────────────────────────────────────────────────────

def _key_name(raw):
    """The (layout-translated) key name for a code the keyboard sends."""
    from keyboard import LAYOUTS
    return LAYOUTS.get(_language(), {}).get(raw, raw)


def _builtin_for(raw):
    """(label, kind) of what a code does without a key-map entry; (None, None) if nothing."""
    key_name = _key_name(raw)
    has_content = bool(get_enabled_entries(key_name)) if len(key_name) <= 2 else False
    return keymap.default_label(key_name, has_content), keymap.default_kind(key_name, has_content)


def _seen_unassigned(km):
    """[(key_id, presses, last press)] pressed without an effect of its own, the most pressed first.

    Real presses are counted and kept (FUNK-113), virtual ones are known for this run and count 0. Judged for the active profile and its map: what was sent belongs to a key (FUNK-106) or not,
    and either of them may have an entry by now. Several ids of one key are listed as that key.
    """
    aliases = _key_aliases()
    out = {}
    real = [(kid, n, at) for kid, (n, at) in letter_progress.silent_keys().items()]
    for kid, n, at in real + [(kid, 0, at) for kid, at in list(keymap_seen_unassigned.items())]:
        try:
            raw, mods = keymap.parse_key_id(kid, allow_reserved=True)
        except keymap.KeymapError:
            continue
        code = aliases.get(kid)
        matched, _ = keymap.resolve(km, raw, mods, aliases)
        if matched in (kid, code) and matched is not None:
            continue
        if code is None and (matched is not None or _builtin_for(raw)[0] is not None):
            continue
        before = out.get(code or kid, (0, 0))
        out[code or kid] = (before[0] + n, max(at, before[1]))
    return sorted(((kid, n, at) for kid, (n, at) in out.items()), key=lambda x: (-x[1], -x[2]))


def _open_suggestions(prof, km):
    """[(key, action)] of a profile's suggestions that are still open (FUNK-110): a press of any id the
    key sends finds neither an entry nor a built-in function. Nothing is assigned until somebody asks for it."""
    aliases = profiles.aliases(prof)
    ids = {}
    for kid, code in aliases.items():
        ids.setdefault(code, []).append(kid)

    def does_something(kid):               # like a press: exact, its key, then the plain key, then built in
        raw, mods = keymap.parse_key_id(kid)
        return keymap.resolve(km, raw, mods, aliases)[0] is not None or _builtin_for(raw)[0] is not None
    out, seen = [], set()
    for key in profiles.iter_keys(prof):
        code = key.get("code")
        if not code or not key.get("suggest") or code in seen or code in profiles.SHIFT_CODES:
            continue
        seen.add(code)                     # two keys with the same code are one key here
        if not any(does_something(kid) for kid in [code] + ids.get(code, [])):
            out.append((key, key["suggest"]))
    return out


def _keymap_payload():
    km = _active_keymap()
    pid = _keymap_profile()
    prof = profiles.get(pid, _custom_profiles())
    defaults = {}
    for code in profiles.codes(prof):
        raw, _ = keymap.parse_key_id(code) if code not in profiles.SHIFT_CODES else (code, ())
        label, kind = _builtin_for(raw)
        defaults[code] = {"label": label, "kind": kind}
    return {
        "profile": pid,
        "profile_name": prof["name"],
        "map": km,
        "describe": {kid: keymap.describe(a) for kid, a in km.items()},
        "functions": keymap.FUNCTIONS,
        "letters": list(keymap.LETTER_TARGETS),
        "seen_unassigned": [{"id": kid, "n": n, "at": at} for kid, n, at in _seen_unassigned(km)],
        "seen_codes": list(keyboard_seen),
        "suggestions": [{"id": key["code"], "name": key.get("name") or key["code"], "describe": keymap.describe(a), "action": a}
                        for key, a in _open_suggestions(prof, km)],
        "defaults": defaults,
        # the state these defaults belong to: the UI installs a map only next to the same
        # language and "Standard" in its profile list (FUNK-64 review)
        "language": _language(), "default": _default_profile(), "selected": _selected_shown(),
    }


async def api_get_keymap(request):
    return web.json_response(_keymap_payload())


def _profile_mismatch(request):
    """409 if the request names a profile that is no longer the active one (it was switched meanwhile)."""
    wanted = request.query.get("profile")
    if wanted and wanted != _keymap_profile():
        return web.json_response({"error": "Die Tastatur wurde umgeschaltet: bitte neu laden", "profile": _keymap_profile()},
                                 status=409)
    return None


def _key_mismatch(request, kid):
    """409 if the drawn key the page means (slot) does not send the code it did there any more, or the id belongs to
    another key by now: relabelled on another page meanwhile (FUNK-128). Without a slot the request means the id alone."""
    slot, code = request.query.get("slot"), request.query.get("code", "")
    if not slot:
        return None
    if kid == code or _key_aliases().get(kid) == code:
        for key in profiles.iter_keys(profiles.get(_keymap_profile(), _custom_profiles())):
            if key["slot"] == slot and key.get("code", "") == code:
                return None
    return web.json_response({"error": "Diese Taste wurde auf einer anderen Seite geändert: nicht gespeichert", "key": slot}, status=409)


def _keymap_of(pid):
    return (settings.get("keymaps") or {}).get(pid, {})


def _set_keymap(pid, km):
    """The key map of a profile, replaced as a whole: within _saving("keymaps")."""
    settings["keymaps"] = {**(settings.get("keymaps") or {}), pid: km}


async def api_put_keymap(request):
    kid = request.match_info["key_id"]
    try:
        keymap.parse_key_id(kid)
        action = keymap.validate(await request.json())
    except (keymap.KeymapError, ValueError) as e:
        return _refused(e)
    # checked after the body is read: no await between here and the write
    mismatch = _profile_mismatch(request) or _key_mismatch(request, kid)
    if mismatch:
        return mismatch
    if action["action"] in ("sound", "imgsound") and not os.path.isfile(os.path.join(SOUNDS_DIR, action["file"])):
        return web.json_response({"error": f"Den Ton gibt es nicht mehr: {action['file']}"}, status=400)
    if action["action"] == "imgsound" and not os.path.isfile(os.path.join(IMAGES_DIR, action["image"])):
        return web.json_response({"error": f"Das Bild gibt es nicht mehr: {action['image']}"}, status=400)
    with _saving("keymaps", after=_keyboards_changed(request)):
        _set_keymap(_keymap_profile(), {**_keymap_of(_keymap_profile()), kid: action})
    print(f"[keymap] {kid} = {keymap.describe(action)}", flush=True)
    return web.json_response(_keymap_payload())


async def api_delete_keymap(request):
    kid = request.match_info["key_id"]
    try:
        keymap.parse_key_id(kid, allow_reserved=True)   # an old Shift entry can still be removed
    except keymap.KeymapError as e:
        return _refused(e)
    mismatch = _profile_mismatch(request) or _key_mismatch(request, kid)
    if mismatch:
        return mismatch
    km = _keymap_of(_keymap_profile())
    if kid in km:
        with _saving("keymaps", after=_keyboards_changed(request)):
            _set_keymap(_keymap_profile(), {k: a for k, a in km.items() if k != kid})
        print(f"[keymap] {kid} back to built-in behaviour", flush=True)
    return web.json_response(_keymap_payload())


async def api_apply_suggestions(request):
    """Assign the suggestions the page showed ({"suggestions": {id: action}}), in one write: those that are
    still open and still the same (a custom keyboard may have been edited meanwhile)."""
    try:
        data = await request.json()
    except ValueError:
        data = None
    shown = data.get("suggestions") if isinstance(data, dict) else None
    if not isinstance(shown, dict) or not shown or not all(isinstance(a, dict) for a in shown.values()):
        return _bad_request("suggestions: {key id: action} expected")
    if not request.query.get("profile"):
        return _bad_request("profile missing")
    # from here on no await: what is still open is decided in the same step as the write
    mismatch = _profile_mismatch(request)
    if mismatch:
        return mismatch
    pid = _keymap_profile()
    new = {key["code"]: json.loads(json.dumps(a))
           for key, a in _open_suggestions(profiles.get(pid, _custom_profiles()), _active_keymap(pid)) if shown.get(key["code"]) == a}
    if new:
        with _saving("keymaps", after=_keyboards_changed(request)):
            _set_keymap(pid, {**_keymap_of(pid), **new})
        print(f"[keymap] suggestions assigned: {', '.join(sorted(new))}", flush=True)
    return web.json_response(dict(_keymap_payload(), applied=sorted(new)))


async def api_press(request):
    """Press a key by id, like the physical keyboard (virtual input; ?dry=1 only resolves,
    and with &without=<id> as if that entry did not exist)."""
    kid = request.match_info["key_id"]
    try:
        raw, mods = keymap.parse_key_id(kid)
    except keymap.KeymapError as e:
        return _refused(e)
    key_name = _key_name(raw)
    dry = request.query.get("dry") in ("1", "true")
    _, matched, action, _ = _resolve_press(key_name, raw, mods, request.query.get("without") if dry else None)
    result = {"id": kid, "key": key_name, "matched": matched, "action": action,
              "describe": keymap.describe(action), "default": _builtin_for(raw)[0]}
    if not dry:
        handle_key(key_name, raw, mods, virtual=True)
        result["pressed"] = True
    return web.json_response(result)


# ── Keyboard profiles API (FUNK-63) ──────────────────────────────────────────

def _selected_shown():
    """The choice to show in the UI: "default", a profile id, or what is really active for an unknown one."""
    selected = _selected_profile()
    if selected != profiles.DEFAULT_ALIAS and not profiles.get(selected, _custom_profiles()):
        return _keymap_profile()
    return selected


def _keyboards_payload():
    custom = _custom_profiles()
    default = _default_profile()
    return {"active": _keymap_profile(), "selected": _selected_shown(),
            "default": default, "default_name": profiles.BUILTIN[default]["name"],
            "language": _language(), "family": profiles.family_of(settings), "numpad": profiles.numpad_of(settings),
            "languages": profiles.LANGUAGES, "families": profiles.FAMILIES,
            "icons": list(profiles.ICONS),
            "profiles": [profiles.summary(p) for p in profiles.all_profiles(custom)]}


async def _json_object(request, optional=False):
    """The request body as a dict; raises ValueError with a readable message."""
    if optional and not request.can_read_body:
        return {}
    try:
        body = await request.json()
    except ValueError:
        raise _BadRequest("body is not JSON") from None
    if body is None and optional:
        return {}
    if not isinstance(body, dict):
        raise _BadRequest("body must be an object")
    return body


def _custom_or_error(pid):
    """(profile, None) for a custom profile, else (None, error response)."""
    prof = _custom_profiles().get(pid)
    if prof:
        return prof, None
    if pid in profiles.BUILTIN:
        return None, web.json_response({"error": "Eingebaute Tastaturen lassen sich nicht ändern: bitte zuerst kopieren"}, status=400)
    return None, web.json_response({"error": "Die Tastatur gibt es nicht mehr"}, status=404)


def _keyboards_changed(request, switched=False):
    """after() of a change to a keyboard or a key map: every page learns of it (FUNK-128). switched: also of
    the active keyboard's change. Switching alone has its own event."""
    def after():
        if switched:
            _profile_switched()
        sse_broadcast("keyboards", {"origin": _origin(request)})
    return after


def _store_custom(prof, after):
    with _saving("keyboard_profiles", after=after):
        _set_customs(_customs_with(prof))


def _profile_switched():
    pid = _keymap_profile()
    sse_broadcast("keyboard_profile", {"profile": pid, "selected": _selected_shown(),
                                       "language": _language(), "default": _default_profile(), "name": profiles.get(pid, _custom_profiles())["name"]})


async def api_get_keyboards(request):
    return web.json_response(_keyboards_payload())


async def api_get_keyboard(request):
    pid = request.match_info["profile_id"]
    prof = profiles.get(_default_profile() if pid == profiles.DEFAULT_ALIAS else pid, _custom_profiles())
    if not prof:
        return web.json_response({"error": "Die Tastatur gibt es nicht mehr"}, status=404)
    return web.json_response(profiles.render(prof))


async def api_activate_keyboard(request):
    pid = request.match_info["profile_id"]
    if pid != profiles.DEFAULT_ALIAS and not profiles.get(pid, _custom_profiles()):
        return web.json_response({"error": "Die Tastatur gibt es nicht mehr"}, status=404)
    with _saving("keyboard_profile", after=_profile_switched):
        settings["keyboard_profile"] = pid    # "default" follows language × PC/Mac × number pad
    print(f"[keyboard] profile → {pid}", flush=True)
    return web.json_response(_keyboards_payload())


async def api_duplicate_keyboard(request):
    try:
        body = await _json_object(request, optional=True)
    except ValueError as e:
        return _refused(e)
    # from here on no await: read, allocate the id and write in one step (FUNK-63 review)
    custom = _custom_profiles()
    source = profiles.get(request.match_info["profile_id"], custom)
    if not source:
        return web.json_response({"error": "Die Tastatur gibt es nicht mehr"}, status=404)
    if len(settings.get("keyboard_profiles") or {}) >= profiles.MAX_CUSTOM:
        return web.json_response({"error": f"Höchstens {profiles.MAX_CUSTOM} eigene Tastaturen: bitte zuerst eine löschen"}, status=400)
    try:
        name = body.get("name") or profiles.copy_name(source["name"])
        if not isinstance(name, str):
            raise _BadRequest("name must be text")
        prof = profiles.duplicate(source, profiles.new_id(name, set(custom) | set(settings.get("keyboard_profiles") or {})), name)
    except ValueError as e:      # ProfileError is a ValueError
        return _refused(e)
    # "activate_if_active": the copy becomes active only if its source still is, decided
    # here in the same step as the copy (another browser may have switched meanwhile)
    follow = body.get("activate_if_active") is True and _keymap_profile() == source["id"]
    with _saving("keyboard_profiles", "keymaps", "keyboard_profile", after=_keyboards_changed(request, follow)):
        _set_customs(_customs_with(prof))
        # the copy starts with the source's key map
        _set_keymap(prof["id"], json.loads(json.dumps(_keymap_of(source["id"]))))
        if follow:
            settings["keyboard_profile"] = prof["id"]
    print(f"[keyboard] profile {source['id']} duplicated → {prof['id']}" + (" (active)" if follow else ""), flush=True)
    return web.json_response(dict(_keyboards_payload(), id=prof["id"], activated=follow))


async def api_put_keyboard(request):
    try:
        body = await _json_object(request)
    except ValueError as e:
        return _refused(e)
    prof, err = _custom_or_error(request.match_info["profile_id"])   # current state, after the await
    if err:
        return err
    try:
        prof = profiles.rename(prof, name=body.get("name"), note=body.get("note"))
    except ValueError as e:
        return _refused(e)
    _store_custom(prof, after=_keyboards_changed(request, prof["id"] == _keymap_profile()))
    return web.json_response(_keyboards_payload())


async def api_put_keyboard_key(request):
    try:
        patch = await _json_object(request)
    except ValueError as e:
        return _refused(e)
    prof, err = _custom_or_error(request.match_info["profile_id"])   # current state, after the await
    if err:
        return err
    try:
        prof = profiles.edit_key(prof, request.match_info["slot"], patch)
    except ValueError as e:
        return _refused(e)
    _store_custom(prof, after=_keyboards_changed(request))
    print(f"[keyboard] {prof['id']}: key {request.match_info['slot']} edited", flush=True)
    return web.json_response(profiles.render(prof))


async def api_delete_keyboard(request):
    pid = request.match_info["profile_id"]
    _, err = _custom_or_error(pid)
    if err:
        return err
    was_active = pid == _keymap_profile()
    with _saving("keyboard_profiles", "keymaps", "keyboard_profile", after=_keyboards_changed(request, was_active)):
        _set_customs({k: p for k, p in (settings.get("keyboard_profiles") or {}).items() if k != pid})
        settings["keymaps"] = {k: m for k, m in (settings.get("keymaps") or {}).items() if k != pid}
        if was_active:
            settings["keyboard_profile"] = keymap.DEFAULT_PROFILE
    print(f"[keyboard] profile {pid} deleted", flush=True)
    return web.json_response(_keyboards_payload())


# ── Language, export / import (FUNK-64) ──────────────────────────────────────

async def api_get_language(request):
    return web.json_response(_keyboards_payload())


async def api_put_language(request):
    """Set language, PC/Mac and number pad. Body: any of {"language", "family", "numpad"}."""
    try:
        body = await _json_object(request)
        lang = body.get("language", _language())
        family = body.get("family", profiles.family_of(settings))
        numpad = body.get("numpad", profiles.numpad_of(settings))
        if not isinstance(lang, str) or lang not in profiles.LANGUAGES:
            raise _BadRequest(f"language must be one of {', '.join(profiles.LANGUAGES)}")
        if not isinstance(family, str) or family not in profiles.FAMILIES:
            raise _BadRequest(f"family must be one of {', '.join(profiles.FAMILIES)}")
        if not isinstance(numpad, bool):
            raise _BadRequest("numpad must be true or false")
    except ValueError as e:
        return _refused(e)
    # no await from here on: read, write and announce in one step
    from keyboard import LAYOUTS
    # keyboard_layout is kept in step: an older image (rollback) reads it
    new = {"language": lang, "keyboard_layout": lang, "keyboard_family": family, "keyboard_numpad": numpad}

    def stands():
        if keyboard:
            keyboard.layout = LAYOUTS.get(lang, {})
        _profile_switched()                   # letters, "Standard" and maybe the active profile changed
    with _saving(*new, after=stands):
        settings.update(new)
    print(f"[keyboard] language {lang}, standard = {_default_profile()}", flush=True)
    return web.json_response(_keyboards_payload())


async def api_export_keyboard(request):
    pid = request.match_info["profile_id"]
    prof = profiles.get(_default_profile() if pid == profiles.DEFAULT_ALIAS else pid, _custom_profiles())
    if not prof:
        return web.json_response({"error": "Die Tastatur gibt es nicht mehr"}, status=404)
    bundle = profiles.export_bundle(prof, (settings.get("keymaps") or {}).get(prof["id"], {}))
    return web.json_response(bundle, headers={
        "Content-Disposition": f'attachment; filename="funkeykid-{prof["id"]}.json"'})


async def api_import_keyboard(request):
    """Import an exported keyboard as a new custom profile with its key map (never activates it)."""
    try:
        body = await _json_object(request)
        name = body.get("name")
        if name is not None and not isinstance(name, str):
            raise _BadRequest("name must be text")
        bundle = body.get("bundle")
    except ValueError as e:
        return _refused(e)
    # no await from here on: validate, allocate the id and write in one step
    if len(settings.get("keyboard_profiles") or {}) >= profiles.MAX_CUSTOM:
        return web.json_response({"error": f"Höchstens {profiles.MAX_CUSTOM} eigene Tastaturen: bitte zuerst eine löschen"}, status=400)
    custom = _custom_profiles()
    src = bundle.get("profile") if isinstance(bundle, dict) else None
    src_name = src.get("name") if isinstance(src, dict) else None
    wanted = (name or (src_name if isinstance(src_name, str) else "")).strip() or "Importierte Tastatur"
    try:
        prof, entries = profiles.import_bundle(
            bundle, profiles.new_id(wanted, set(custom) | set(settings.get("keyboard_profiles") or {})), wanted)
    except ValueError as e:
        return _refused(e)
    # sounds and images must exist here; entries pointing elsewhere are skipped, not fatal
    kept, skipped = {}, []
    for kid, action in entries.items():
        missing = False
        if action["action"] in ("sound", "imgsound"):
            missing = not os.path.isfile(os.path.join(SOUNDS_DIR, action["file"]))
        if action["action"] == "imgsound":
            missing = missing or not os.path.isfile(os.path.join(IMAGES_DIR, action["image"]))
        if missing:
            skipped.append(kid)
        else:
            kept[kid] = action
    with _saving("keyboard_profiles", "keymaps", after=_keyboards_changed(request)):
        _set_customs(_customs_with(prof))
        _set_keymap(prof["id"], kept)
    print(f"[keyboard] imported {prof['id']} ({len(kept)} key-map entries, {len(skipped)} skipped)", flush=True)
    return web.json_response(dict(_keyboards_payload(), id=prof["id"], imported=len(kept), skipped=skipped))


async def api_get_layout(request):
    from keyboard import LAYOUTS
    name = request.match_info["name"]
    return web.json_response(LAYOUTS.get(name, {}))


def _safe_file(folder, name):
    """The path of an existing regular file inside folder, or None (FUNK-73).

    name comes from a request: aiohttp decodes %2f inside a route's {filename} too, so
    "..%2f..%2fproc%2fself%2fenviron" arrives as a path. The resolved path (symlinks
    followed) must stay inside folder; a NUL or an invalid path is simply not found.
    """
    if not isinstance(name, str) or not name or "\x00" in name:
        return None
    if any(part.startswith(".") for part in name.replace("\\", "/").split("/")):
        return None                         # FUNK-150: hidden names (a .part being copied, …) are never served
    try:
        base = os.path.realpath(folder)
        path = os.path.realpath(os.path.join(base, name))
    except (ValueError, OSError):
        return None
    if path == base or os.path.commonpath([base, path]) != base or not os.path.isfile(path):
        return None
    return path


def _safe_media(folder, name, kind):
    """Only direct library files of the requested kind, including after resolution."""
    if not isinstance(name, str) or os.path.basename(name) != name or "\\" in name:
        return None
    extensions = tuple("." + ext for ext in UPLOAD_EXTS[kind])
    path = _safe_file(folder, name)
    if (path and name.lower().endswith(extensions) and path.lower().endswith(extensions)
            and os.path.dirname(path) == os.path.realpath(folder)):
        return path


async def serve_sound(request):
    path = _safe_media(SOUNDS_DIR, request.match_info["filename"], "sound")
    if not path:
        return web.Response(status=404)
    return web.FileResponse(path)


async def serve_image(request):
    path = _safe_media(IMAGES_DIR, request.match_info["filename"], "image")
    if not path:
        return web.Response(status=404)
    return web.FileResponse(path)


THUMB_SIZES = (160, 480)


def _make_thumb(src, dst, size, pixel):
    """Write dst: an AI original scaled down to fit size×size (JPEG), or a library picture as PNG:
    a small one (the Pixoo's 64×64) scaled up by whole pixels, so it stays sharp; a big one
    (an uploaded photo) scaled down to fit."""
    from PIL import Image
    with Image.open(src) as im:
        if pixel:
            im = im.convert("RGBA")
            if max(im.size) > size:
                im.thumbnail((size, size), Image.LANCZOS)
            else:
                n = max(1, size // max(im.size))
                im = im.resize((im.width * n, im.height * n), Image.NEAREST)
            fmt, opts = "PNG", {"optimize": True}
        else:
            im = im.convert("RGB")
            im.thumbnail((size, size), Image.LANCZOS)
            fmt, opts = "JPEG", {"quality": 84, "optimize": True}
        tmp = f"{dst}.{uuid.uuid4().hex}.tmp"
        try:
            im.save(tmp, fmt, **opts)
            os.replace(tmp, dst)
        finally:
            _remove_quiet(tmp)


async def serve_thumb(request):
    """A picture sized for the parent page (FUNK-72): the AI original scaled down when there is
    one (a 1 MB original per tile was too heavy), else the library picture scaled up sharp.
    Cached under ai-generated/thumbs; rebuilt when the picture is newer."""
    try:
        size = int(request.match_info["size"])
    except ValueError:
        return web.Response(status=404)
    name = request.match_info["filename"]
    if size not in THUMB_SIZES or not isinstance(name, str) or not _MEDIA_NAME.fullmatch(name) or name.startswith("."):
        return web.Response(status=404)
    orig, lib = _safe_media(AI_IMAGES_ORIG_DIR, name, "image"), _safe_media(IMAGES_DIR, name, "image")   # FUNK-73 containment
    if orig and lib and os.path.getmtime(lib) - os.path.getmtime(orig) > 60:
        orig = None                             # the library picture was replaced later (a set import): it wins
    if orig:
        src, pixel = orig, False
    elif lib:
        src, pixel = lib, True
    else:
        return web.Response(status=404)
    dst = os.path.join(AI_DIR, "thumbs", str(size), name + (".png" if pixel else ".jpg"))
    try:
        fresh = os.path.isfile(dst) and os.path.getmtime(dst) >= os.path.getmtime(src)
        if not fresh:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            await asyncio.get_running_loop().run_in_executor(None, _make_thumb, src, dst, size, pixel)
    except Exception as e:                       # not a picture PIL reads: the file itself, as it is
        print(f"[thumbs] {name}: {e}", flush=True)
        return web.FileResponse(src)
    safe = _safe_media(os.path.dirname(dst), os.path.basename(dst), "image")
    if not safe:
        return web.Response(status=404)
    resp = web.FileResponse(safe)
    resp.headers["Cache-Control"] = "no-cache"   # revalidated each time (304 if unchanged): a replaced picture shows at once
    return resp


async def serve_index(request):
    resp = web.FileResponse(os.path.join(STATIC_DIR, "index.html"))
    resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


async def api_version(request):
    from version import build_time
    # Machine-facing: canonical version + explicit scheme (never inferred from shape).
    return web.json_response({
        "version": VERSION,
        "version_scheme": VERSION_SCHEME,
        "release_channel": RELEASE_CHANNEL,
        "release_sequence": RELEASE_SEQUENCE,
        "build": BUILD,
        "repo": REPO,
        "build_time": build_time(),
    })


# ── Release history (FUNK-88) ──────────────────────────────────────────────
# The committed release-history/history.json (inspr.release-history.v1, see releasehistory.py), loaded and
# validated once; a broken file only disables these routes (503), never the server.
import releasehistory  # noqa: E402

RELEASE_HISTORY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), releasehistory.HISTORY_PATH)
PROCESS_START = releasehistory.rfc3339(releasehistory.utc_now())


def _load_release_history(path=None):
    try:
        with open(path or RELEASE_HISTORY_PATH, "rb") as f:
            h = json.loads(f.read().decode("utf-8"))
        releasehistory.validate(h)
        return h
    except Exception as e:
        print(f"[releases] history unavailable: {e}", flush=True)
        return None


RELEASE_HISTORY = _load_release_history()


def _rh_json(obj, status=200):
    return web.Response(body=(releasehistory.gojson(obj) + "\n").encode("utf-8"), status=status,
                        content_type="application/json", headers={"Cache-Control": "no-store"})


async def api_releases(request):
    h = RELEASE_HISTORY
    if h is None:
        return _rh_json({"error": "release history unavailable"}, 503)
    return _rh_json({**h, "current": VERSION, "live_since": PROCESS_START})


async def api_releases_pending(request):
    h = RELEASE_HISTORY
    if h is None:
        return _rh_json({"error": "release history unavailable"}, 503)
    p = h.get("pending")
    if not p or p.get("base_version") != VERSION:
        p = {"base_version": VERSION, "source_commit": "", "source_ref": "", "changes": [], "changes_omitted": 0,
             "unavailable": [releasehistory.PENDING_SYNTH]}
    return _rh_json(p)


async def api_release(request):
    h = RELEASE_HISTORY
    if h is None:
        return _rh_json({"error": "release history unavailable"}, 503)
    v = request.match_info["version"]
    v = v[1:] if v.startswith("v") else v
    if not releasehistory.valid_version(v):
        return _rh_json({"error": "not a calendar version"}, 400)
    r = next((r for r in h["releases"] if r["version"] == v), None)
    if r is None:
        return _rh_json({"error": "no such release in this build's history"}, 404)
    return _rh_json(r)


# ── AI Generation ───────────────────────────────────────────────────────────

AI_DIR = os.path.join(DATA_DIR, "ai-generated")
AI_SOUNDS_DIR = os.path.join(AI_DIR, "sounds")
AI_IMAGES_ORIG_DIR = os.path.join(AI_DIR, "images-original")
AI_IMAGES_RESIZED_DIR = os.path.join(AI_DIR, "images-resized")
SOUND_DIRS = (SOUNDS_DIR, AI_SOUNDS_DIR)          # where a generated sound lands
IMAGE_DIRS = (IMAGES_DIR, AI_IMAGES_ORIG_DIR, AI_IMAGES_RESIZED_DIR)


# ── Loudness normalization (FUNK-1) ─────────────────────────────────────────
# EBU R128 loudnorm applied to every sound that lands in /data/sounds, so FX,
# TTS and parent recordings all sit at the same perceived loudness.
# Pipeline: raw clip → ffmpeg loudnorm → /data/sounds/<name>.mp3
# The untouched AI original stays in /data/ai-generated/sounds so re-generation
# and A/B comparison remain possible.

def _normalize_enabled():
    return bool(settings.get("audio_normalize", True))


def _normalize_target_lufs():
    try:
        return float(settings.get("audio_normalize_lufs", -16.0))
    except (TypeError, ValueError):
        return -16.0


def normalize_mp3(in_path, out_path, *, generated=False):
    """Apply EBU R128 loudnorm with ffmpeg. Returns True on success.

    Copy when disabled or unavailable. Only user files may fall back to
    the original after FFmpeg rejects the input.
    """
    import shutil
    if not _normalize_enabled():
        shutil.copy2(in_path, out_path)
        return False
    target = _normalize_target_lufs()
    try:
        # Two-pass would be more accurate but slow. Single-pass with loudnorm
        # is sufficient for kid-toy fidelity and finishes in ~1s per clip.
        demux = FFMPEG_DEMUXER.get(str(in_path).rpartition(".")[2].lower())     # FUNK-149: never guessed
        code, err = _run_ffmpeg(                                              # FUNK-149: error output bounded
            [
                "ffmpeg", "-nostdin", "-y",
                *(["-f", demux] if demux else []),
                "-i", str(in_path),
                "-af", f"loudnorm=I={target}:LRA=11:TP=-1.5",
                "-ar", "44100",  # keep sample rate consistent
                "-b:a", "128k",
                "-loglevel", "error",
                str(out_path),
            ],
            timeout=60,
        )
        if generated and (code != 0 or not os.path.isfile(out_path) or not os.path.getsize(out_path)):
            raise aiaccounts.InvalidAudio
        if code != 0:
            err = err.decode("utf-8", errors="replace")[:300]
            print(f"[norm] ffmpeg failed on {in_path}: {err}", flush=True)
            shutil.copy2(in_path, out_path)
            return False
        return True
    except FileNotFoundError:
        print("[norm] ffmpeg not installed — copying raw", flush=True)
        shutil.copy2(in_path, out_path)
        return False
    except subprocess.TimeoutExpired:
        if generated:
            raise aiaccounts.InvalidAudio from None
        print(f"[norm] ffmpeg timeout on {in_path}", flush=True)
        try:
            shutil.copy2(in_path, out_path)
        except Exception:
            pass
        return False
    except Exception as e:
        if generated:
            raise
        print(f"[norm] unexpected error on {in_path}: {e}", flush=True)
        try:
            shutil.copy2(in_path, out_path)
        except Exception:
            pass
        return False

FALLBACK_SOUND_PROMPT = "Clear, distinct {word} sound effect, high quality, recognizable for children"
FALLBACK_IMAGE_PROMPT = "Pixar-style 3D cartoon of {description}. Vibrant saturated colors, soft lighting, rounded friendly shapes, big expressive eyes. Simple composition, recognizable at 64x64 pixels. Studio quality children's animation style."
FALLBACK_SUGGEST_PROMPT = """Schlage EIN deutsches Wort vor, das mit dem Buchstaben {letter} beginnt.

Anforderungen:
- Sprache: Deutsch (Österreich)
- Zielgruppe: Kinder 2-5 Jahre
- Das Wort muss ein konkretes Ding/Tier/Objekt sein (kein abstraktes Konzept)
- Es muss ein dazu passendes, klar erkennbares Geräusch geben
- Nicht anstößig, kindgerecht
- VERBOTEN — diese Wörter dürfen NICHT vorgeschlagen werden: {excluded}
- Wenn du eines dieser verbotenen Wörter vorschlägst, ist die Antwort FALSCH

Antworte NUR mit einem JSON-Objekt (keine Erklärung):
{{"word": "Wort", "sound_description": "Geräusch auf Englisch", "image_description": "Bildbeschreibung auf Englisch"}}"""


def _ai_prompt(field, fallback):
    """A prompt setting; blank (also from before FUNK-108) means the default."""
    text = (settings.get("ai_prompts") or {}).get(field)
    return text if isinstance(text, str) and text.strip() else fallback


def _get_sound_prompt():
    return _ai_prompt("sound", FALLBACK_SOUND_PROMPT)


def _get_image_prompt():
    return _ai_prompt("image", FALLBACK_IMAGE_PROMPT)


def _get_suggest_prompt():
    return _ai_prompt("suggest", FALLBACK_SUGGEST_PROMPT)


_LOG_ERROR = {
    Failure.VOICE: "Diese Stimme ist für das Konto nicht verfügbar.",
    Failure.QUOTA: "Das Kontingent ist aufgebraucht.",
    Failure.PAYMENT: "Das Guthaben oder das Abo reicht nicht aus.",
    Failure.ACCOUNT_GONE: "Das gewählte Konto wurde während der Arbeit entfernt oder ist nicht mehr verfügbar.",
    Failure.KEY_INVALID: "Der Anbieter hat den Schlüssel abgelehnt.",
    Failure.PERMISSION: "Dem Schlüssel fehlt eine Berechtigung.",
    Failure.RATE_LIMIT: "Es gab zu viele Anfragen. Versuch es später nochmal.",
    Failure.VALIDATION: "Der Anbieter hat die Anfrage abgelehnt.",
    Failure.NETWORK: "Keine Verbindung zum Anbieter.",
    Failure.INVALID_RESPONSE: "Die Antwort war unlesbar.",
    Failure.OTHER: "Die Anfrage ist fehlgeschlagen.",
}


def _log_kind(e):
    try:
        return Failure(e.get("error_kind"))
    except (ValueError, TypeError):
        pass
    if e.get("status") == "parse_error":
        return Failure.INVALID_RESPONSE
    # Before FUNK-152 we prefixed the provider text with the HTTP status.
    code = e.get("error_code")
    response = e.get("response")
    if type(code) is not int:
        prefix = response[:4].strip() if isinstance(response, str) else ""
        code = int(prefix) if len(prefix) == 3 and prefix.isdecimal() else None
    return aiaccounts.HTTP_KIND.get(code, Failure.OTHER)


def _ai_log_text(v, secrets):
    v = v if isinstance(v, str) else "" if v is None else str(v)
    v = v.encode("utf-8", "replace").decode("utf-8")
    return "" if secrets.contains(v) else v[:500]


def _ai_log_clean(e, secrets=None):
    """Project a stored or new entry onto the public log schema."""
    try:
        if not isinstance(e, dict) or type(e.get("timestamp")) not in (int, float):
            return None
        ts = float(e["timestamp"])
        if not math.isfinite(ts):
            return None
        if secrets is None:
            secrets = ai_accounts.snapshot()
        out = {"timestamp": ts}
        for k in ("action", "model", "status"):
            out[k] = _ai_log_text(e.get(k), secrets)
        if e.get("status") in ("error", "parse_error"):
            kind = _log_kind(e)
            out.update(prompt="", response=_LOG_ERROR[kind], error_kind=kind)
        else:
            for k in ("prompt", "response"):
                out[k] = _ai_log_text(e.get(k), secrets)
        usd, chars = _cost_num(e.get("cost_usd")), _cost_num(e.get("chars"))
        if usd is not None:
            out["cost_usd"] = usd if out["action"] == "test" else round(float(usd), 6)
        ident = e.get("account_id")
        if (isinstance(ident, str) and re.fullmatch(r"env-(?:openrouter|elevenlabs)|[0-9a-f]{32}", ident)
                and not secrets.contains(ident)):
            out["account_id"] = ident
            if isinstance(e.get("account_name"), str):
                out["account_name"] = _ai_log_text(e["account_name"], secrets)
        if out["action"] == "test" and _cost_num(e.get("test_credits")) is not None:
            out.update(test_credits=e["test_credits"], estimated=e.get("estimated") is True,
                       minimum=e.get("minimum") is True)
        if chars is not None:
            out["chars"] = int(chars)
        return out
    except Exception:
        return None


def _clean_history(entries, secrets):
    return [clean for entry in entries if (clean := _ai_log_clean(entry, secrets))]


def _ai_secrets_changed(secrets):
    # The account lock orders this with admission of new log entries. Never
    # perform disk I/O here. Only the single writer owns the persisted buffer.
    with _ai_log_lock:
        ai_log[:] = _clean_history(ai_log, secrets)
        if not (ai_log or _ai_log_lines):
            return
        _ai_log_refresh.set()
        _ai_log_start_writer()
        try:
            _ai_log_queue.put_nowait(_COSTS_SAVE)  # wake the writer even when idle
        except queue.Full:
            pass  # the writer also checks the event on every queued item


def _log_snapshot():
    secrets = ai_accounts.snapshot()
    ai_accounts.on_secrets_changed = _ai_secrets_changed
    return secrets


def _log_lines(f):
    """Skip a whole oversized record, including any JSON-looking suffix."""
    while line := f.readline(AI_LOG_LINE_MAX + 1):
        if len(line) > AI_LOG_LINE_MAX:
            while line and not line.endswith(b"\n"):
                line = f.readline(AI_LOG_LINE_MAX + 1)
            yield None
        else:
            yield line


def _replace_log(path, entries, mode, secrets):
    payload = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries).encode()
    secrets.check(payload)
    atomicwrite.replace(path, payload, mode=mode, require_atomic=True)


def _ai_log_load(path=None):
    """Scan all lines once. Retain only the newest AI_LOG_MAX safe entries."""
    # FUNK-152 release: both backups use
    # FILES="settings.json .vault/ai-accounts.json ai-log.jsonl ai-costs.json"
    # Protect historical logs as secrets. Keep the sanitized log on rollback.
    # Preserve .corrupt-* files, verify 0700/0600 and recover the master separately.
    global _ai_log_lines
    path = path or AI_LOG_PATH
    entries = deque(maxlen=AI_LOG_MAX)
    lines, dirty = 0, False
    secrets = _log_snapshot()
    try:
        with open(path, "rb") as f:
            mode = stat.S_IMODE(os.fstat(f.fileno()).st_mode)
            for line in _log_lines(f):
                lines += 1
                if line is None:
                    dirty = True
                    continue
                try:
                    raw = json.loads(line)
                    e = _ai_log_clean(raw, secrets)
                    dirty |= not e or any(k not in e or e[k] != v for k, v in raw.items())
                except (ValueError, RecursionError):
                    dirty = True
                    continue
                if e:
                    entries.append(e)
        if dirty:
            _replace_log(path, entries, mode, secrets)
            lines = len(entries)
    except FileNotFoundError:
        pass
    except Exception:
        print("[ai-log] Log konnte nicht vollständig geladen oder erneuert werden.", flush=True)
    with _ai_log_lock:
        ai_log[:] = entries
    _ai_log_saved[:] = entries
    _ai_log_lines = lines


def _ai_log_needs_newline():
    """True if the file ends without a newline (an append the process did not finish)."""
    try:
        with open(AI_LOG_PATH, "rb") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                return False
            f.seek(-1, os.SEEK_END)
            return f.read(1) != b"\n"
    except FileNotFoundError:
        return False


def _ai_log_persist(entry):
    """Writer thread: append one entry; past 2 × AI_LOG_MAX lines, rewrite the file to the newest entries."""
    global _ai_log_lines, _ai_log_tail_checked
    try:
        secrets = ai_accounts.snapshot()
        if entry is None or _ai_log_lines >= 2 * AI_LOG_MAX:
            # Compact from the writer's buffer only. Entries still queued will
            # be checked against the current snapshot before their own append.
            try:
                mode = stat.S_IMODE(os.stat(AI_LOG_PATH).st_mode)
            except FileNotFoundError:
                mode = 0o600
                _ai_log_lines, _ai_log_tail_checked = 0, False
                _ai_log_saved.clear()
            _ai_log_saved[:] = _clean_history(_ai_log_saved, secrets)
            newest = (_ai_log_saved + ([entry] if entry is not None else []))[-AI_LOG_MAX:]
            _replace_log(AI_LOG_PATH, newest, mode, secrets)
            _ai_log_saved[:] = newest
            _ai_log_lines = len(newest)
            _ai_log_tail_checked = True
            return
        else:
            line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8", "replace")
            secrets.check(line)
            if not _ai_log_tail_checked:                  # never glue an entry onto an unfinished last line
                if _ai_log_needs_newline():
                    line = b"\n" + line
                _ai_log_tail_checked = True
            with open(AI_LOG_PATH, "ab", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
                f.write(line)
            _ai_log_lines += 1
        _ai_log_saved.append(entry)
        del _ai_log_saved[:-AI_LOG_MAX]
    except Exception as e:                                # never takes the writer down
        _ai_log_tail_checked = False                      # a partial write: check the end again next time
        print(f"[ai-log] not written: {e}", flush=True)


def _ai_log_write_loop():
    while True:
        entry = _ai_log_queue.get()
        try:
            if _ai_log_refresh.is_set():
                _ai_log_refresh.clear()
                _ai_log_persist(None)
            if entry is not _COSTS_SAVE:
                _ai_log_persist(entry)
            _costs_persist()                              # FUNK-52: the ledger, whenever it has unsaved changes
        finally:
            _ai_log_queue.task_done()


def _ai_log_start_writer():
    global _ai_log_writer
    if _ai_log_writer is None:
        with _ai_log_writer_lock:
            if _ai_log_writer is None:
                _ai_log_writer = threading.Thread(target=_ai_log_write_loop, name="ai-log-writer", daemon=True)
                _ai_log_writer.start()


def _ai_log_flush(timeout=None):
    """Wait until every queued entry is on disk, at most timeout seconds. True if everything was written."""
    deadline = None if timeout is None else time.monotonic() + timeout
    with _ai_log_queue.all_tasks_done:
        while _ai_log_queue.unfinished_tasks:
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return False
            _ai_log_queue.all_tasks_done.wait(left)
    return True


def _on_sigterm():
    """docker stop sends SIGTERM. As the container's PID 1 without a handler the process ignored it until Docker's
    SIGKILL 10 s later, losing queued AI log entries. Now it writes them (at most 2 s) and ends (FUNK-90).
    This runs as an event-loop callback (loop.add_signal_handler), never inside an interrupted frame, so it cannot
    wait for a lock that frame holds; os._exit ends PID 1 too, where a default-action signal would be ignored."""
    print("[funkeykid] SIGTERM: writing the AI log, then stopping", flush=True)
    if not _ai_log_flush(2.0):
        print("[ai-log] not everything written before the stop", flush=True)
    _costs_persist()                         # FUNK-52: even if a save marker was dropped
    _place_keep()                            # FUNK-139: an update goes on where the keys were
    os._exit(128 + signal.SIGTERM)


def _watch_sigterm(loop):
    try:
        loop.add_signal_handler(signal.SIGTERM, _on_sigterm)
    except (NotImplementedError, RuntimeError, ValueError) as e:      # e.g. not the main thread
        print(f"[funkeykid] no SIGTERM handler: {e}", flush=True)


# ── AI costs (FUNK-52) ────────────────────────────────────────────────────────
# What funkeykid's own AI calls cost, per UTC day (OpenRouter's periods are UTC too), for the current and
# the previous month, in DATA_DIR/ai-costs.json. OpenRouter states every call's charge in the response
# (usage.cost, always included); ElevenLabs states no per-call cost, so its characters (speech) and
# sounds are counted, and its own monthly counter (the subscription) stays the authority for that bill.
AI_COSTS_PATH = os.path.join(DATA_DIR, "ai-costs.json")
_costs_lock = threading.Lock()
_costs = {"days": {}, "since": None}     # days: "YYYY-MM-DD" → provider → action → {"n", "usd"?, …};
                                         # since: when counting began (epoch, UTC; FUNK-97), never pruned
_COST_KINDS = {"openrouter": ("image", "suggest", "translate"), "elevenlabs": ("tts", "sfx")}
_COSTS_SAVE = object()                   # marker in the AI log writer's queue
_costs_rev = 0                           # bumped by every record; the writer saves while it differs from _costs_saved_rev
_costs_saved_rev = 0
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COST_SETTING_MAX = 10000.0
_COST_SETTINGS = {"daily_cap_usd": "Tageslimit OpenRouter", "elevenlabs_usd_per_1k_chars": "ElevenLabs-Preis"}


def _cost_num(v):
    """A finite, non-negative number (not a bool), else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        return v if math.isfinite(v) and v >= 0 else None
    except OverflowError:
        return None


def _or_cost(d):
    """OpenRouter's own charge for one call: usage.cost of its response, or None."""
    try:
        return _cost_num(((d or {}).get("usage") or {}).get("cost"))
    except AttributeError:
        return None


def _provider_object(value):
    if not isinstance(value, dict) or value.get("error") is not None:
        raise ValueError
    return value


class _MissingImage(ValueError):
    pass


def _generation(response, *, image=False):
    """Keep billing even on invalid envelopes. None denotes a protocol
    failure, distinct from a string the suggestion parser can retry.
    """
    data = json.load(response)
    cost = _or_cost(data)
    try:
        choices = _provider_object(data).get("choices")
        if not isinstance(choices, list) or not choices:
            return cost, None
        message = _provider_object(_provider_object(choices[0]).get("message"))
        if image:
            images = message.get("images")
            if not isinstance(images, list) or not images:
                return cost, None
            value = _provider_object(_provider_object(images[0]).get("image_url")).get("url")
        else:
            value = message.get("content")
        return cost, value if isinstance(value, str) else None
    except ValueError:
        return cost, None


def _el_units(resp, fallback):
    """ElevenLabs' own billing figure for a response (the `character-cost` header its SDK examples read; its
    unit is not documented), else the fallback estimate."""
    try:
        h = resp.headers.get("character-cost") if getattr(resp, "headers", None) is not None else None
        h = str(h).strip() if h is not None else ""
        if len(h) <= 32 and re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", h):
            amount = Decimal(h)
            if amount < 10**12:
                return int(amount) if amount == amount.to_integral_value() else amount
        return fallback
    except Exception:
        return fallback


def _cost_day(ts=None):
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() if ts is None else ts))


def _month_before(month):
    y, m = int(month[:4]), int(month[5:7])
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def _costs_prune_locked(today):
    keep_from = _month_before(today[:7]) + "-01"
    for day in [d for d in _costs["days"] if d < keep_from]:
        del _costs["days"][day]


def _cost_record(provider, action, usd=None, chars=None, seconds=None, units=None, ts=None, estimated=False):
    """Count one paid call. Never raises and never touches the disk here (the writer thread saves).
    units: ElevenLabs billing units (characters, Flash models at half: its documented price)."""
    global _costs_rev
    try:
        if action not in _COST_KINDS.get(provider, ()):
            return
        day = _cost_day(ts)
        with _costs_lock:
            a = _costs["days"].setdefault(day, {}).setdefault(provider, {}).setdefault(action, {"n": 0})
            a["n"] += 1
            if _cost_num(usd) is not None:
                a["usd"] = round(a.get("usd", 0.0) + float(usd), 6)
            measured = usd if provider == "openrouter" else units
            if isinstance(units, Decimal):
                units = float(units)  # Keep the header decimal for the measured ledger below.
            if not estimated and _cost_num(usd if provider == "openrouter" else units) is not None:
                a["measured_n"] = a.get("measured_n", 0) + 1
                # Preserve all decimal places across saves, even for mixed exponents.
                with localcontext() as ctx:
                    ctx.prec = 700  # spans the full range of finite JSON floats
                    a["measured"] = str(Decimal(str(a.get("measured", 0))) + Decimal(str(measured)))
            if _cost_num(chars) is not None:
                a["chars"] = a.get("chars", 0) + int(chars)
            if _cost_num(units) is not None:
                a["units"] = float(Decimal(str(a.get("units", 0))) + Decimal(str(units)))
                a["units_n"] = a.get("units_n", 0) + 1        # calls whose units are known (an estimate needs all)
            if _cost_num(seconds) is not None:
                a["seconds"] = round(a.get("seconds", 0.0) + float(seconds), 2)
            _costs_prune_locked(_cost_day())
            _costs_rev += 1
        _ai_log_start_writer()
        try:
            _ai_log_queue.put_nowait(_COSTS_SAVE)
        except queue.Full:                    # still saved: the writer checks the revision after every item
            pass
        sse_broadcast("ai_costs", {})        # open pages reload (some paid calls write no log line)
    except Exception as e:
        print(f"[ai-costs] not counted: {e}", flush=True)


_costs_write_lock = threading.Lock()     # the writer thread, SIGTERM and exit may save; one at a time, newest wins


def _costs_persist():
    """The whole ledger, atomically, if it has changes not yet on disk. Never raises."""
    global _costs_saved_rev
    with _costs_write_lock:
        try:
            with _costs_lock:
                rev = _costs_rev
                if rev == _costs_saved_rev:
                    return
                payload = (json.dumps({"version": 1, "tracking_since": _costs.get("since"), "days": _costs["days"]},
                                      sort_keys=True) + "\n").encode("utf-8")
            atomicwrite.replace(AI_COSTS_PATH, payload)
            _costs_saved_rev = rev
        except Exception as e:
            print(f"[ai-costs] not written: {e}", flush=True)


def _costs_load(path=None):
    """The ledger at start: unknown or broken parts are dropped; an unreadable file is kept aside."""
    path = path or AI_COSTS_PATH
    raw = None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[ai-costs] unreadable, kept as {path}.broken: {e}", flush=True)
        try:
            os.replace(path, path + ".broken")
        except OSError:
            pass
    days = {}
    src = raw.get("days") if isinstance(raw, dict) else None
    for day, provs in (src.items() if isinstance(src, dict) else ()):
        if not (isinstance(day, str) and _DAY_RE.match(day)) or not isinstance(provs, dict) or _utc_ts(day) is None:
            continue                                  # FUNK-97 review: "2026-00-01" matches the pattern but is no date
        for prov, acts in provs.items():
            if prov not in _COST_KINDS or not isinstance(acts, dict):
                continue
            for act, v in acts.items():
                if act not in _COST_KINDS[prov] or not isinstance(v, dict):
                    continue
                n = v.get("n")
                if isinstance(n, bool) or not isinstance(n, int) or n < 0:
                    continue
                rec = {"n": n}
                for k in ("usd", "chars", "units", "units_n", "seconds"):
                    x = _cost_num(v.get(k))
                    if x is not None:
                        rec[k] = int(x) if k in ("chars", "units_n") else float(x)
                count = v.get("measured_n")
                if type(count) is int and 0 < count <= n:
                    try:
                        total = Decimal(str(v.get("measured")))
                        if (total.is_finite() and total >= 0 and total.adjusted() <= 308
                                and total.as_tuple().exponent >= -324 and math.isfinite(float(total))):
                            rec.update(measured_n=count, measured=str(total))
                    except InvalidOperation:
                        pass
                days.setdefault(day, {}).setdefault(prov, {})[act] = rec
    # FUNK-97: when counting began. Kept from the file; else the earliest recorded day (a FUNK-52 file had no
    # start); else now, the first start of this version. Saved at once, so a restart never moves it forward.
    global _costs_rev
    now = time.time()
    stored = raw.get("tracking_since") if isinstance(raw, dict) else None
    since = float(stored) if _cost_num(stored) is not None and 1.5e9 < stored <= now + 86400 else None
    if since is None:                                 # derived or new: never later than now
        since = min(_utc_ts(min(days)), now) if days else now
    new_start = since != stored                       # kept exactly as stored, else saved at once
    with _costs_lock:
        _costs["days"] = days
        _costs["since"] = since
        _costs_prune_locked(_cost_day())
        if new_start:
            _costs_rev += 1
    if new_start:
        _costs_persist()


def _period_coverage(since, start, end):
    """FUNK-97: "full" if counting ran for the whole period [start, end), "partial" if it began inside it,
    "none" if it began only afterwards (the period was not recorded: never show it as $0)."""
    if since is None or since >= end:
        return "none"
    return "full" if since <= start else "partial"


def _utc_ts(day):
    """Midnight UTC of a "YYYY-MM-DD" day as epoch seconds, or None if it is no real date."""
    try:
        return float(calendar.timegm(datetime.date(*(int(x) for x in day.split("-"))).timetuple()))
    except (ValueError, TypeError):
        return None


def _costs_config():
    c = settings.get("ai_costs") if isinstance(settings.get("ai_costs"), dict) else {}
    def val(k):
        v = _cost_num(c.get(k))
        return float(v) if v is not None and 0 < v <= _COST_SETTING_MAX else None
    return {"daily_cap_usd": val("daily_cap_usd"), "elevenlabs_usd_per_1k_chars": val("elevenlabs_usd_per_1k_chars")}


def _costs_summary(now=None):
    """Today, this month and last month (UTC), per provider and purpose; the optional limit and rate."""
    today = _cost_day(now)
    month = today[:7]
    prev = _month_before(month)
    with _costs_lock:
        days = json.loads(json.dumps(_costs["days"]))
    def agg(pick):
        o = {"openrouter": {"usd": 0.0, "n": 0, "by": {a: {"usd": 0.0, "n": 0} for a in _COST_KINDS["openrouter"]}},
             "elevenlabs": {"chars": 0, "units": 0.0, "tts_n": 0, "sfx_n": 0, "sfx_seconds": 0.0, "sfx_units": 0.0, "sfx_units_n": 0}}
        for day, provs in days.items():
            if not pick(day):
                continue
            for act, v in (provs.get("openrouter") or {}).items():
                o["openrouter"]["by"][act]["usd"] += v.get("usd", 0.0)
                o["openrouter"]["by"][act]["n"] += v.get("n", 0)
                o["openrouter"]["usd"] += v.get("usd", 0.0)
                o["openrouter"]["n"] += v.get("n", 0)
            el = provs.get("elevenlabs") or {}
            o["elevenlabs"]["chars"] += (el.get("tts") or {}).get("chars", 0)
            o["elevenlabs"]["units"] += (el.get("tts") or {}).get("units", (el.get("tts") or {}).get("chars", 0))
            o["elevenlabs"]["sfx_units"] += (el.get("sfx") or {}).get("units", 0)       # only if ElevenLabs stated it
            o["elevenlabs"]["sfx_units_n"] += (el.get("sfx") or {}).get("units_n", 0)
            o["elevenlabs"]["tts_n"] += (el.get("tts") or {}).get("n", 0)
            o["elevenlabs"]["sfx_n"] += (el.get("sfx") or {}).get("n", 0)
            o["elevenlabs"]["sfx_seconds"] += (el.get("sfx") or {}).get("seconds", 0.0)
        o["openrouter"]["usd"] = round(o["openrouter"]["usd"], 6)        # a translation costs ~$0.00002
        for a in o["openrouter"]["by"].values():
            a["usd"] = round(a["usd"], 6)
        o["elevenlabs"]["sfx_seconds"] = round(o["elevenlabs"]["sfx_seconds"], 1)
        return o
    cfg = _costs_config()
    with _costs_lock:
        since = _costs.get("since")
    t0, m0, p0 = _utc_ts(today), _utc_ts(month + "-01"), _utc_ts(prev + "-01")
    nxt = month[:5] + f"{int(month[5:]) + 1:02d}" if month[5:] != "12" else f"{int(month[:4]) + 1}-01"
    res = {"today_label": today, "month_label": month, "prev_label": prev,
           "since": _cost_day(since) if since is not None else None, "since_ts": since,
           "coverage": {"today": _period_coverage(since, t0, t0 + 86400),
                        "month": _period_coverage(since, m0, _utc_ts(nxt + "-01")),
                        "prev_month": _period_coverage(since, p0, m0)},
           "today": agg(lambda d: d == today), "month": agg(lambda d: d.startswith(month + "-")),
           "prev_month": agg(lambda d: d.startswith(prev + "-")), **cfg}
    for k in ("today", "month", "prev_month"):        # FUNK-97 review: what was recorded is shown, whatever the clock did
        p = res[k]
        if res["coverage"][k] == "none" and p["openrouter"]["n"] + p["elevenlabs"]["tts_n"] + p["elevenlabs"]["sfx_n"] > 0:
            res["coverage"][k] = "partial"
    rate = cfg["elevenlabs_usd_per_1k_chars"]
    for k in ("today", "month", "prev_month"):
        el = res[k]["elevenlabs"]                 # voices and sounds estimated separately (each shown on its own row)
        el["est_usd"] = round(el["units"] / 1000 * rate, 4) if rate else None
        complete = el["sfx_n"] > 0 and el["sfx_units_n"] == el["sfx_n"]     # never a partial total (round 4)
        el["sfx_est_usd"] = round(el["sfx_units"] / 1000 * rate, 4) if rate and complete else None
    cap = cfg["daily_cap_usd"]
    res["over_cap"] = cap is not None and res["today"]["openrouter"]["usd"] >= cap
    return res


async def api_ai_costs(request):
    return web.json_response(_costs_summary(), headers={"Cache-Control": "no-store"})


async def api_put_ai_costs_config(request):
    """The optional OpenRouter daily limit (a warning) and the optional ElevenLabs price per 1,000 characters."""
    try:
        data = await request.json()
    except Exception:
        return _bad_request("body is not JSON")
    if not isinstance(data, dict) or not set(data) <= set(_COST_SETTINGS):
        return _bad_request("only " + " and ".join(_COST_SETTINGS))
    old = settings.get("ai_costs", _UNSET)
    cfg = dict(old) if isinstance(old, dict) else {}
    for k, v in data.items():
        if v is None:
            cfg.pop(k, None)
        elif _cost_num(v) is not None and 0 < v <= _COST_SETTING_MAX:
            cfg[k] = float(v)
        else:
            return web.json_response({"error": f"{_COST_SETTINGS[k]}: eine Zahl über 0 (höchstens {int(_COST_SETTING_MAX)}) oder leer"}, status=400)
    with _settings_write_lock:
        settings["ai_costs"] = cfg
        try:
            save_settings()
        except Exception as e:
            # a save can fail after settings.json was already replaced (e.g. the directory fsync):
            # memory then follows the file, so a restart never brings up a different limit than shown
            on_disk = _UNSET
            try:
                with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                    on_disk = json.load(f).get("ai_costs", _UNSET)
            except Exception:
                on_disk = old                     # unreadable: assume the old file is still in place
            if on_disk is _UNSET:
                settings.pop("ai_costs", None)
            else:
                settings["ai_costs"] = on_disk
            sse_broadcast("ai_costs", {})
            return web.json_response({"error": "Das Speichern meldete einen Fehler. Es gilt, was jetzt hier steht.", "costs": _costs_summary()}, status=500)
    sse_broadcast("ai_costs", {})
    return web.json_response(_costs_summary(), headers={"Cache-Control": "no-store"})


def _ai_log_entry(action, model, prompt_sent, response_text, status="ok", cost_usd=None, chars=None, error_kind=None, test_cost=None, account_id=None, account_name=None):
    """Log an AI request/response for the KI & Dienste page (kept across restarts, FUNK-90).
    Never raises and never touches the disk here: workers call it before their own error handling."""
    try:
        raw = {"timestamp": time.time(), "action": action, "model": model, "prompt": prompt_sent,
               "response": response_text or "", "status": status, "error_kind": error_kind, "cost_usd": cost_usd, "chars": chars}
        raw.update(account_id=account_id, account_name=account_name)
        if test_cost and test_cost["unit"] == "Credits":
            raw.update(test_credits=test_cost["amount"], estimated=test_cost["basis"] == "estimate",
                       minimum=test_cost["basis"] == "minimum")
        with _settings_write_lock:
            entry = _ai_log_clean(raw, _log_snapshot())
            if entry is None:
                return
            _ai_log_start_writer()
            with _ai_log_lock:                                # one order for the list and the writer's queue
                ai_log.append(entry)
                if len(ai_log) > AI_LOG_MAX:
                    del ai_log[:len(ai_log) - AI_LOG_MAX]
                try:
                    _ai_log_queue.put_nowait(entry)
                except queue.Full:                            # the disk is stuck: the page still has the entry
                    print("[ai-log] writer behind: entry kept in memory only", flush=True)
    except Exception as e:
        print(f"[ai-log] entry dropped: {e}", flush=True)
        return
    sse_broadcast("ai_log", entry)


_PROVIDER_NAMES = {"elevenlabs": "ElevenLabs", "openrouter": "OpenRouter"}


def _http_message(provider, code, kind=None):
    name = _PROVIDER_NAMES[provider]
    kind = kind or aiaccounts.HTTP_KIND.get(code)
    if kind == Failure.VOICE:
        msg = _LOG_ERROR[kind]
    elif kind == Failure.QUOTA and provider == "elevenlabs":
        msg = "Das ElevenLabs-Kontingent ist aufgebraucht. Unter KI & Dienste siehst du den Stand."
    elif kind == Failure.QUOTA:
        msg = "Das OpenRouter-Guthaben reicht nicht. Lade es auf openrouter.ai auf."
    elif kind == Failure.KEY_INVALID:
        msg = f"{name} hat den Schlüssel abgelehnt (ungültig oder abgelaufen). Prüfe ihn unter KI & Dienste."
    elif code == 402 and provider == "openrouter":
        msg = "Das OpenRouter-Guthaben reicht nicht. Lade es auf openrouter.ai auf."
    elif code == 402:
        msg = (f"{name} verlangt dafür ein bezahltes Abo (zum Beispiel für diese Stimme). "
               "Prüfe unter KI & Dienste, zu welchem Konto der Schlüssel von funkeykid gehört.")
    elif kind == Failure.PERMISSION and provider == "openrouter":
        msg = aireach.error_text(kind, "suggest")
    elif kind == Failure.PERMISSION:
        msg = f"{name} erlaubt diesem Schlüssel das nicht. Prüfe seine Berechtigungen bei {name}."
    elif kind == Failure.RATE_LIMIT:
        msg = f"{name} bekommt gerade zu viele Anfragen. Versuch es in einer Minute nochmal."
    elif 500 <= code < 600:
        msg = f"{name} hat gerade ein Problem (Fehler {code}). Versuch es gleich nochmal."
    elif code in (400, 422):
        msg = f"{name} hat die Anfrage abgelehnt."
    else:
        msg = f"{name} hat mit Fehler {code} geantwortet."
    return msg


def _provider_error(provider, exc):
    """Only our sentences and structured classifications leave the provider boundary."""
    import urllib.error
    name = _PROVIDER_NAMES[provider]
    if isinstance(exc, aiaccounts.AccountUnavailable):
        return _LOG_ERROR[Failure.ACCOUNT_GONE], None, Failure.ACCOUNT_GONE
    if isinstance(exc, urllib.error.HTTPError):
        kind = getattr(exc, "kind", aiaccounts.HTTP_KIND.get(exc.code, Failure.OTHER))
        return _http_message(provider, exc.code, kind), exc.code, kind
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError)):
        return f"Keine Verbindung zu {name}. Ist das Internet erreichbar?", None, Failure.NETWORK
    if isinstance(exc, aiaccounts.TTSInputError):
        return str(exc), None, Failure.VALIDATION
    if isinstance(exc, aiaccounts.InvalidAudio):
        return "ElevenLabs hat keine lesbare Audiodatei geliefert.", None, Failure.INVALID_RESPONSE
    if isinstance(exc, _MissingImage):
        return "OpenRouter: Keine Bilddaten erhalten", None, Failure.INVALID_RESPONSE
    if isinstance(exc, _Refused):                   # our own checks: empty result, no image data
        return f"{name}: {exc}", None, Failure.OTHER
    if isinstance(exc, ValueError):
        return f"{name} hat eine unlesbare Antwort geschickt. Versuch es gleich nochmal.", None, Failure.INVALID_RESPONSE
    return f"Bei {name} ist ein unerwarteter Fehler aufgetreten.", None, Failure.OTHER


JOB_NOT_PREPARED = "Konnte nicht vorbereitet werden (Speicher voll oder keine Schreibrechte?). Versuch es gleich nochmal."


def _job_prep_failed(job_id, exc, action, model, prompt):
    """FUNK-146: a job that failed before its provider was asked: nothing was sent, nothing is paid."""
    detail = JOB_NOT_PREPARED
    job = gen_jobs[job_id]
    job.update({"status": "error", "error": JOB_NOT_PREPARED, "error_code": None,
                             "error_detail": detail, "finished": time.time()})
    _diag(f"[gen] {job_id}: not prepared: {detail}")
    try:
        _ai_log_entry(action, model, prompt, detail, "error", account_id=job.get("account_id"),
                      account_name=job.get("account_name"))
    except Exception as e:
        _diag(f"[gen] {job_id}: not logged: {e!r}")


def _job_failed(job_id, provider, exc, action, model, prompt, cost_usd=None, account_id=None, account_name=None):
    """Report a local message and record only the classification in the log.

    FUNK-146: a job whose file is already made and stored (_done) keeps its result: what fails
    after that is only its own "ok" log line, and the file is paid and there."""
    msg, code, kind = _provider_error(provider, exc)
    if action == "image" and kind == Failure.PAYMENT:
        msg = aireach.error_text(kind, action)
    if kind == Failure.KEY_INVALID:
        msg = aireach.error_text(kind, action, (account_id or "").startswith("env-"))
    job = gen_jobs[job_id]
    if job.get("_done"):
        _diag(f"[gen] {job_id}: failed after its result, which stays: {kind}")
        return
    job.update({"status": "error", "error": msg, "error_code": code,
                "error_detail": msg, "error_kind": kind, "finished": time.time()})
    try:
        _ai_log_entry(action, model, prompt, msg, "error", error_kind=kind, cost_usd=cost_usd, account_id=account_id, account_name=account_name)
    except Exception as e:
        _diag(f"[gen] {job_id}: failure not logged: {e!r}")


JOB_BROKE_OFF = "Ist abgebrochen. Versuch es gleich nochmal."


def _diag(msg):
    """A diagnostic line, best effort: a closed or full output never stops what it is about (FUNK-146)."""
    try:
        print(msg, flush=True)
    except Exception:
        pass


def _job_run(job_id, worker, *args):
    """A job's thread (FUNK-146): whatever escapes the worker ends the job as failed (unless it
    already has a result), and a job whose end was not handed on yet is handed on once here
    (_job_finished), so no job stays "generating" for good and nothing waits for it forever."""
    try:
        worker(job_id, *args)
    except Exception as e:
        _diag(f"[gen] {job_id}: worker broke off: {type(e).__name__}")
    job = gen_jobs.get(job_id)
    if job is None or job.get("_ended"):     # handed on by the worker (this thread): the loop may be finishing it now
        return
    if not job.get("_done") and job.get("status") not in ("done", "error"):
        job.update({"status": "error", "error": JOB_BROKE_OFF, "error_code": None,        # also one that returned
                    "error_detail": JOB_BROKE_OFF, "finished": time.time()})   # without an end
    try:
        _job_finished(job_id)
    except Exception as e:
        _diag(f"[gen] {job_id}: end not handed on: {e!r}")


def _job_start(job_id, worker, *args):
    """Run a registered job in a thread of its own; without one it has failed, and nothing waits for it (FUNK-130)."""
    try:
        threading.Thread(target=_job_run, args=(job_id, worker, *args), daemon=True).start()
        return True
    except RuntimeError as e:
        gen_jobs[job_id].update({"status": "error", "error": "Konnte nicht starten. Versuch es gleich nochmal.", "error_code": None,
                                 "error_detail": "Konnte nicht starten. Versuch es gleich nochmal.", "finished": time.time()})
        print(f"[gen] {job_id}: no thread: {e}", flush=True)
        sse_broadcast("gen_update", gen_jobs[job_id])
        return False


class _TargetError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status, self.msg = status, msg


def _job_target(raw, kind):
    """Where a job's file goes when it is done (FUNK-72): {set_id, letter, entry_id} → with kind.

    Checked when the job starts (the entry must exist); applied by _apply_job_target only if
    that slot is still empty then. None when the request names no target."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in ("set_id", "letter", "entry_id")):
        raise _TargetError(400, _BAD_REQUEST)       # target: {set_id, letter, entry_id}
    letter = keymap.norm_letter(raw["letter"])
    if _slot_entry(raw["set_id"], letter, raw["entry_id"]) is None:
        raise _TargetError(404, _NO_WORD["error"])
    if letter in NUMBER_KEYS and kind == "IMG":
        kind = "BG"                          # a number's picture job adds a background (FUNK-76)
        bgs = _slot_entry(raw["set_id"], letter, raw["entry_id"]).get("backgrounds")
        if isinstance(bgs, list) and len(bgs) >= NUMBER_BG_MAX:
            raise _TargetError(400, f"Diese Zahl hat schon {NUMBER_BG_MAX} Hintergründe. Entferne zuerst einen.")
    return {"set_id": raw["set_id"], "letter": letter, "entry_id": raw["entry_id"], "kind": kind}


def _slot_entry(set_id, letter, entry_id):
    """The entry a job target names: a letter's entry by id, or a digit's config (id "number")."""
    if letter in NUMBER_KEYS:
        if entry_id != NUMBER_ENTRY_ID:
            return None
        return _number_slot(set_id, letter)[1]
    return _find_entry(_letter_entries(set_id, letter), entry_id)[1]


def _job_finished(job_id):
    """A worker's last word on its job (from its thread). A successful job becomes "done" only on
    the event loop (_finalize_job), where every settings write runs: until then it is still
    "generating" and a parent's explicit choice can detach it (FUNK-72). A failed job is announced."""
    job = gen_jobs.get(job_id)
    if job is not None:
        job["_ended"] = True                # handed on: _job_run does not do it again (FUNK-146)
    if job is not None and (job.get("_done") or job.get("status") == "done"):
        if _loop is not None:
            _loop.call_soon_threadsafe(_finalize_job, job_id)
        else:
            _finalize_job(job_id)
        return
    sse_broadcast("gen_update", job)


def _finalize_job(job_id):
    """On the event loop: mark the job done and, if it still has a target, put its file on that
    entry when the slot is empty; then tell the pages, with applied true/false."""
    job = gen_jobs.get(job_id)
    if job is None:
        return
    job.pop("_done", None)
    job["status"] = "done"
    t, applied = job.get("target"), False       # a detached job has no target any more
    if t and job.get("hold"):
        # FUNK-87: a run's sample waits for the parent's "Klingt gut"; no page offers it for review meanwhile
        job["held_target"], job["target"], t = t, None, None
    if t:
        e = _slot_entry(t["set_id"], t["letter"], t["entry_id"])
        fname, kind = job.get("filename"), t["kind"]
        folder = IMAGES_DIR if kind in ("IMG", "BG") else SOUNDS_DIR
        if e is not None and job.get("batch") and not _batch_slot_wants(e, kind, t, job):
            # FUNK-75: a fill run's voice for a word that changed meanwhile (renamed, new spoken text,
            # switched off or filled): it only goes to the library, and no page offers it for review
            job["target"] = None
        elif e is not None and fname and os.path.isfile(os.path.join(folder, fname)):
            if t["letter"] in NUMBER_KEYS:
                _normalize_number_entry(e)
                if not isinstance(e.get("backgrounds"), list):
                    e["backgrounds"] = []
            else:
                _normalize_letter_entry(e)
            if kind == "BG":                 # a background is added, never replaces one (FUNK-76)
                # already there: done; the digit full: it waits for review ("current vs new")
                current = fname if _bg_index(e, fname) >= 0 else ("full" if len(e["backgrounds"]) >= NUMBER_BG_MAX else "")
            else:
                current = e.get("image") if kind == "IMG" else (e["tracks"].get(kind) or {}).get("file")
            if t.get("replace") and current == t["replace"]:
                current = None                  # FUNK-87: a redo swaps exactly the file it was made for
            if not current:
                before = json.dumps(e)
                if kind == "BG":
                    e["backgrounds"].append({"image": fname, "enabled": True})
                    _bg_token_new(t["set_id"], t["letter"], fname)
                elif kind == "IMG":
                    e["image"] = fname
                else:
                    track = e["tracks"].setdefault(kind, {"file": "", "enabled": True, "prompt": "", "volume": 100})
                    track["file"] = fname
                    if not t.get("replace"):
                        track["enabled"] = True
                try:
                    save_settings()
                    applied = True
                except Exception as ex:
                    e.clear()
                    e.update(json.loads(before))
                    job["save_failed"] = True      # its file waits for review; a fill run stops (FUNK-75)
                    print(f"[gen] {job_id}: could not save the file on its entry: {ex}", flush=True)
                if applied:
                    _note_refs()
                    sse_broadcast("letter", {"set_id": t["set_id"], "letter": t["letter"], "entry_id": t["entry_id"], "origin": "job"})
            elif kind == "BG" and current == fname:
                applied = True               # that background is already on the digit
    if "target" in job:
        job["applied"] = applied
    job["finished"] = job.get("finished") or time.time()
    sse_broadcast("gen_update", job)


_apply_job_target = _finalize_job              # the name the tests and the docs used first


def _batch_slot_wants(e, kind, t, job):
    """A run's word still wants this job's file: the same text, and for a redo the slot still holds the
    file the job replaces (and the track is not switched off); otherwise the slot is still empty."""
    if _fill_text(e, kind) != job.get("text"):
        return False
    if t.get("replace"):
        track = (e.get("tracks") or {}).get(kind) if isinstance(e.get("tracks"), dict) else None
        return _slot_file(e, kind) == t["replace"] and not (isinstance(track, dict) and track.get("enabled") is False)
    return _fill_wanted(e, kind)


def _fill_apply_held(job):
    """Put an approved sample on its word, like _finalize_job would have (FUNK-87). True if it landed;
    False if the word changed meanwhile (the file stays in the library). Raises _SaveFailed."""
    t = job.get("held_target")
    if not t:
        return False
    e = _slot_entry(t["set_id"], t["letter"], t["entry_id"])
    fname, kind = job.get("filename"), t["kind"]
    if e is None or not fname or not os.path.isfile(os.path.join(SOUNDS_DIR, fname)) or not _batch_slot_wants(e, kind, t, job):
        return False
    before = json.dumps(e)
    if t["letter"] in NUMBER_KEYS:
        _normalize_number_entry(e)
    else:
        _normalize_letter_entry(e)
    track = e["tracks"].setdefault(kind, {"file": "", "enabled": True, "prompt": "", "volume": 100})
    track["file"] = fname
    if not t.get("replace"):
        track["enabled"] = True
    try:
        save_settings()
    except Exception as ex:
        e.clear()
        e.update(json.loads(before))
        print(f"[fill] sample {job.get('id')} not saved on its word: {ex}", flush=True)
        raise _SaveFailed() from ex
    _note_refs()
    job["target"], job["applied"] = t, True
    job.pop("held_target", None)
    sse_broadcast("letter", {"set_id": t["set_id"], "letter": t["letter"], "entry_id": t["entry_id"], "origin": "job"})
    sse_broadcast("gen_update", job)
    return True


async def api_get_jobs(request):
    """Every generation job this server process knows; X-FK-Boot names the process (FUNK-72)."""
    resp = web.json_response(list(gen_jobs.values()))
    resp.headers["X-FK-Boot"] = BOOT_ID
    return resp


async def api_job_detach(request):
    """The parent chose something else for the slot (FUNK-72): the running job keeps going, but its
    file only lands in the library. Runs on the event loop like _apply_job_target: never both at once."""
    job = gen_jobs.get(request.match_info["job_id"])
    if job is None:
        return web.json_response({"error": "Den Auftrag gibt es nicht mehr"}, status=404)
    running = job.get("status") in ("queued", "generating")
    had = job.get("target") is not None
    # finished: the parent took or discarded its file ("reviewed"), so no page offers it again
    job["target"] = None
    if had:
        sse_broadcast("gen_update", job)
    if running:
        return web.json_response({"ok": True, "detached": True})
    return web.json_response({"ok": True, "detached": False, "status": job.get("status")})


# ── Sound-effect instructions in English (FUNK-83) ──────────────────────────
# ElevenLabs' sound-effect model only understands English. Every sound instruction goes through one small
# rewrite to short, concrete English right before it is sent ("unchanged if already English"); no guessing
# at the language. Results are cached per text, so regenerating costs nothing extra. Suggestions get their
# descriptions rewritten the same way. The entry keeps its own text; voices (TTS) are never touched.
TRANSLATE_MODEL = "openai/gpt-4.1-mini"
_EN_CACHE_KEEP = 500
_en_cache = {}                 # (what, text) → English


def _to_english(text, what="sound", bound=None):
    """Short, concrete English for a sound or picture description, or None (see _to_english_ex)."""
    result, error = _to_english_ex(text, what, bound)
    if isinstance(error, aiaccounts.AccountUnavailable):
        raise error
    return result


def _to_english_ex(text, what="sound", bound=None, *, needs_voice=False):
    """(English, None) via OpenRouter, unchanged if it already is English; or (None, the exception) so a
    caller can tell the parent why (credit, key, connection). Blocking: call from a worker thread or an
    executor."""
    import urllib.request
    if not isinstance(text, str) or not text.strip():
        return None, _Refused("leere Anweisung")
    key = (what, text.strip())
    cached = _en_cache.get(key)
    if cached is not None and not ai_accounts.contains_secret(cached):
        return cached, None
    bound = bound or ai_accounts.bind(names=True)
    cost = None                                                    # FUNK-52: known once OpenRouter answered
    kind = "a sound effect (for a sound-effect generator)" if what == "sound" else "a picture (for an image generator)"
    prompt = (f"Rewrite this description of {kind} as short, concrete English. If it is already English, "
              f"return it unchanged. Answer with the text only, no quotes, no explanation.\n\n{text.strip()}")
    try:
        payload = json.dumps({"model": TRANSLATE_MODEL, "messages": [{"role": "user", "content": prompt}],
                              "temperature": 0.2, "max_tokens": 200}).encode()
        req = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions", data=payload)
        auth = ai_accounts.openrouter_auth(bound)
        if not auth:
            return None, _Refused(_no_key("OpenRouter"))
        with auth.open(req, timeout=20, prerequisites=bound if needs_voice else None, action="translate") as resp:
            cost, content = _generation(resp)
            _cost_record("openrouter", "translate", usd=cost)      # FUNK-52: paid, whatever comes back
            if content is None:
                raise ValueError
            out = auth.checked(content).strip().strip('"').strip("„“").strip()
    except Exception as e:
        msg, _, failure = _provider_error("openrouter", e)
        _ai_log_entry("translate", TRANSLATE_MODEL, text, msg, "error", cost_usd=cost, error_kind=failure, **_attribution(bound, "openrouter"))
        return None, e
    if not out or len(out) > 400:
        ai_accounts.refused(auth, "translate", Failure.INVALID_RESPONSE)
        return None, _Refused("keine brauchbare Übersetzung erhalten")
    try:
        with ai_accounts.provider_commit(out):
            auth.succeeded("translate")
            if len(_en_cache) >= _EN_CACHE_KEEP:
                _en_cache.pop(next(iter(_en_cache)))
            _en_cache[key] = out
    except aiaccounts.ProtectedData as error:
        return None, error
    if out != text.strip():
        _ai_log_entry("translate", TRANSLATE_MODEL, text, out, "ok", cost_usd=cost, **_attribution(bound, "openrouter"))
    return out, None


def _english_sfx_prompt(prompt, bound):
    """(text to send, exception): English via _to_english_ex. Without an OpenRouter key the text goes as it
    is (nothing to translate with); with a key, a failed rewrite stops the job with OpenRouter's own reason
    (credit, key, connection) instead of paying for a prompt the sound model does not understand."""
    if not bound["openrouter"]:
        return prompt, None
    return _to_english_ex(prompt, "sound", bound, needs_voice=True)


def _gen_sound_worker(job_id, word, prompt, duration, filename, bound=None):
    """Background worker for sound generation."""
    import urllib.request, shutil
    gen_jobs[job_id]["status"] = "generating"
    sse_broadcast("gen_update", gen_jobs[job_id])
    bound = bound or ai_accounts.bind(names=True)
    try:
        os.makedirs(AI_SOUNDS_DIR, exist_ok=True)      # inside: a failure ends the job (FUNK-75)
        ai_accounts.preflight_sound(bound)
        sent, err = _english_sfx_prompt(prompt, bound)         # FUNK-83: the sound model understands English
        if err is not None:                             # the rewrite failed: nothing is paid for, the reason shows
            _job_failed(job_id, "openrouter", err, "translate", TRANSLATE_MODEL, prompt, **_attribution(bound, "openrouter"))
            gen_jobs[job_id]["error"] = "Übersetzung ins Englische: " + gen_jobs[job_id]["error"]
            _job_finished(job_id)
            return
        if sent != prompt:
            with ai_accounts.provider_commit(sent):
                gen_jobs[job_id]["prompt_sent"] = sent
        prompt = sent
        _ai_log_entry("sound", "elevenlabs/sfx", prompt, None, "sending", **_attribution(bound, "elevenlabs"))
        payload = json.dumps({"text": prompt, "duration_seconds": duration, "prompt_influence": 0.6}).encode()
        req = urllib.request.Request("https://api.elevenlabs.io/v1/sound-generation",
            data=payload)
        auth = ai_accounts.elevenlabs_auth(bound)
        if not auth:
            raise _Refused(_no_key("ElevenLabs"))
        with auth.open(req, timeout=30, prerequisites=bound, limit=aiaccounts.AUDIO_LIMIT, action="sfx") as resp:
            # FUNK-52: charged once the answer starts; counted before the body, which may break off
            _cost_record("elevenlabs", "sfx", seconds=duration, units=_el_units(resp, None))
            audio_data = auth.audio(resp)
        auth.succeeded("sfx")
        normed = _store_generated_sound(audio_data, filename)      # FUNK-73: staged, published exclusively
        gen_jobs[job_id].update({"_done": True, "size": len(audio_data), "path": f"/sounds/{filename}",
                                 "normalized": normed, "finished": time.time()})
        _ai_log_entry("sound", "elevenlabs/sfx", prompt,
                      f"OK: {len(audio_data)} bytes → {filename}" + (" (normalized)" if normed else ""),
                      "ok", **_attribution(bound, "elevenlabs"))
    except Exception as e:
        _job_failed(job_id, "elevenlabs", e, "sound", "elevenlabs/sfx", prompt, **_attribution(bound, "elevenlabs"))
    _job_finished(job_id)


async def api_generate_sound(request):
    """Start async sound generation — returns job ID immediately."""
    data = await _json_object(request)
    word = data.get("word", "")
    prompt = data.get("prompt", _get_sound_prompt().format(word=word))
    duration = data.get("duration", 4)
    filename = _claim_generation_name(data.get("filename"), _slugify(word), "sound")
    if not filename:
        return web.json_response({"error": "Bitte wähle einen gültigen Dateinamen mit der Endung .mp3."}, status=400)
    bound = ai_accounts.bind(names=True)
    if not bound["elevenlabs"]:
        return web.json_response({"error": _no_key("ElevenLabs")}, status=500)
    job_id = f"snd_{uuid.uuid4().hex[:8]}"
    _register_job({**_attribution(bound, "elevenlabs"), "id": job_id, "type": "sound", "word": word, "filename": filename, "status": "queued", "started": time.time()})
    sse_broadcast("gen_update", gen_jobs[job_id])
    if not _job_start(job_id, _gen_sound_worker, word, prompt, duration, filename, bound):     # FUNK-146
        return _job_again(job_id)                   # with what went wrong
    return web.json_response({"ok": True, "job_id": job_id, "filename": filename})


def _gen_image_worker(job_id, word, prompt, filename, model=None, bound=None):
    """Background worker for image generation."""
    import urllib.request, base64
    from io import BytesIO
    gen_jobs[job_id]["status"] = "generating"
    sse_broadcast("gen_update", gen_jobs[job_id])
    bound = bound or ai_accounts.bind(names=True)
    try:                                    # FUNK-146: before anything is sent: no call, no cost
        from PIL import Image
        model = model or _ai_prompt("image_model", "google/gemini-3-pro-image-preview")
        os.makedirs(AI_IMAGES_ORIG_DIR, exist_ok=True)
        os.makedirs(AI_IMAGES_RESIZED_DIR, exist_ok=True)
    except Exception as e:
        _job_prep_failed(job_id, e, "image", model or "openrouter/image", prompt)
        _job_finished(job_id)
        return
    _ai_log_entry("image", model, prompt, None, "sending", **_attribution(bound, "openrouter"))
    cost = None                                                    # FUNK-52: known once OpenRouter answered
    try:
        payload = json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": f"Generate a 512x512 image: {prompt}"}],
        }).encode()
        req = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions",
            data=payload)
        auth = ai_accounts.openrouter_auth(bound)
        if not auth:
            raise _Refused(_no_key("OpenRouter"))
        with auth.open(req, timeout=90, limit=aiaccounts.IMAGE_LIMIT, action="image") as resp:
            cost, url = _generation(resp, image=True)
        _cost_record("openrouter", "image", usd=cost)              # FUNK-52: paid even without a picture
        try:
            if not url or "," not in url:
                raise _MissingImage
            img_data = auth.checked(base64.b64decode(url.split(",", 1)[1], validate=True))
            with Image.open(BytesIO(img_data)) as image:
                image.load()
                if image.format != "PNG":
                    encoded = BytesIO()
                    image = image.convert("RGBA")
                    image.save(encoded, format="PNG")
                    img_data = auth.checked(encoded.getvalue())
                thumbnail = image.resize((64, 64), Image.LANCZOS)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            ai_accounts.refused(auth, "image", Failure.INVALID_RESPONSE)
            raise _MissingImage from exc
        auth.succeeded("image")
        # FUNK-73: staged first, then published exclusively (never over a file, never through a link)
        orig, small = _staging("png"), _staging("png")
        try:
            with open(orig, "xb") as f:
                f.write(img_data)
            thumbnail.save(small, format="PNG")
            os.makedirs(IMAGES_DIR, exist_ok=True)
            with ai_accounts.provider_commit(img_data, Path(small).read_bytes()):
                _publish_exact(small, os.path.join(IMAGES_DIR, filename))
                for src, dst in ((orig, AI_IMAGES_ORIG_DIR), (small, AI_IMAGES_RESIZED_DIR)):
                    try:
                        _publish_exact(src, os.path.join(dst, filename))
                    except OSError:
                        pass
        finally:
            _remove_quiet(orig)
            _remove_quiet(small)
        gen_jobs[job_id].update({"_done": True, "size": len(img_data), "path": f"/images/{filename}",
                                 "finished": time.time()})
        _ai_log_entry("image", model, prompt, f"OK: {len(img_data)}b → {filename}", "ok", cost_usd=cost, **_attribution(bound, "openrouter"))
    except Exception as e:
        _job_failed(job_id, "openrouter", e, "image", model, prompt, cost_usd=cost, **_attribution(bound, "openrouter"))
    _job_finished(job_id)


def _job_op(data):
    """The page's own id of this start (FUNK-130) and the id of the job that already has it: (op, job id). A page whose answer got
    lost finds its job by it ("ops"), and a start sent again starts nothing twice: one id, one job, also one that
    failed (the page then shows why, and asks with a new id). Raises ValueError."""
    op = data.get("op")
    if op is None:
        return None, None
    if not isinstance(op, str) or not 6 <= len(op) <= 40:
        raise _BadRequest("op must be an id")
    return op, gen_ops.get(op)


def _job_takes(op, job):
    """This start's id belongs to this job."""
    if op is None:
        return
    job["ops"] = job.get("ops", []) + [op]
    gen_ops[op] = job["id"]
    while len(gen_ops) > GEN_OPS_KEEP:
        gen_ops.pop(next(iter(gen_ops)))


def _job_again(job_id):
    job = gen_jobs.get(job_id)
    if job is None:                         # long ago: no longer in the activity list
        return web.json_response({"error": "Dieser Auftrag ist schon gelaufen. Für einen neuen bitte noch einmal drücken.",
                                  "error_code": "job_gone"}, status=409)
    # as it is now: the page may have missed its end
    return web.json_response({"ok": True, "job_id": job_id, "filename": job.get("filename"), "existing": True, "job": job})


async def api_generate_image(request):
    """Start async image generation — returns job ID immediately."""
    data = await _json_object(request)
    try:
        op, again = _job_op(data)
    except ValueError as e:
        return _refused(e)
    if again is not None:
        return _job_again(again)
    word = data.get("word", "")
    description = data.get("description", word)
    prompt = data.get("prompt", _get_image_prompt().format(description=description))
    filename = _claim_generation_name(data.get("filename"), _slugify(word), "image")
    if not filename:
        return web.json_response({"error": "Bitte wähle einen gültigen Dateinamen mit der Endung .png."}, status=400)
    model = data.get("model")
    try:
        target = _job_target(data.get("target"), "IMG")
    except _TargetError as e:
        return web.json_response({"error": e.msg}, status=e.status)
    bound = ai_accounts.bind(names=True)
    if not bound["openrouter"]:
        return web.json_response({"error": _no_key("OpenRouter")}, status=500)
    job_id = f"img_{uuid.uuid4().hex[:8]}"
    _register_job({**_attribution(bound, "openrouter"), "id": job_id, "type": "image", "kind": "IMG", "word": word, "filename": filename,
                   "status": "queued", "started": time.time(), "target": target})
    _job_takes(op, gen_jobs[job_id])
    sse_broadcast("gen_update", gen_jobs[job_id])
    if not _job_start(job_id, _gen_image_worker, word, prompt, filename, model, bound):
        return _job_again(job_id)                   # with what went wrong
    return web.json_response({"ok": True, "job_id": job_id, "filename": filename})


def _tts_request(text, profile):
    """The ElevenLabs request for one spoken text (FUNK-85): the language's voice and model, and the
    language itself where the model takes it, so a one-word German text is spoken as German."""
    import urllib.request
    body = {"text": text, "model_id": profile["model"],
            "voice_settings": {"stability": 0.5, "similarity_boost": 0.75, "style": 0.0, "use_speaker_boost": True}}
    if profile["model"] in TTS_MODELS_WITH_LANGUAGE and profile.get("lang"):
        body["language_code"] = profile["lang"]
    return urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{profile['voice_id']}",
        data=json.dumps(body).encode(),
        headers={"Accept": "audio/mpeg"},
    )


def _tts_bytes(text, profile, timeout=30, *, bound=None):
    """MP3 bytes for text in the profile's voice (blocking)."""
    aiaccounts.check_tts_input(text, profile["model"])
    req = _tts_request(text, profile)
    auth = ai_accounts.elevenlabs_auth(bound)
    if not auth:
        raise _Refused(_no_key("ElevenLabs"))
    with auth.open(req, timeout=timeout, limit=aiaccounts.AUDIO_LIMIT, action="tts") as resp:
        # FUNK-52: billed by characters once the answer starts (counted before the body, which may break off);
        # ElevenLabs' own figure if it sends one, else Flash models at half price (documented)
        est = len(text) * (0.5 if "flash" in str(profile.get("model", "")) else 1.0)
        charged = _el_units(resp, None)
        _cost_record("elevenlabs", "tts", chars=len(text), units=est if charged is None else charged,
                     estimated=charged is None)
        audio = auth.audio(resp)
    auth.succeeded("tts")
    return audio


# which voice made which file (FUNK-85): filename → {voice_id, voice_name, model, lang, at}
_voice_meta_lock = threading.Lock()
_voice_meta_cache = None


def _voice_meta_path():
    return os.path.join(AI_DIR, "voice_meta.json")


def _voice_meta():
    global _voice_meta_cache
    if _voice_meta_cache is None:
        try:
            with open(_voice_meta_path(), encoding="utf-8") as f:
                data = json.load(f)
            _voice_meta_cache = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _voice_meta_cache = {}
    return _voice_meta_cache


def _voice_meta_record(filename, profile):
    """Remember the voice that made filename. A failed write costs only the record, never the file."""
    with _voice_meta_lock:
        meta = dict(_voice_meta())
        meta[filename] = {"voice_id": profile["voice_id"], "voice_name": profile.get("voice_name", ""),
                          "model": profile["model"], "lang": profile.get("lang", ""), "at": int(time.time())}
        try:
            os.makedirs(AI_DIR, exist_ok=True)
            ai_accounts.save_provider_file(_voice_meta_path(), json.dumps(meta, ensure_ascii=False, indent=1).encode("utf-8"))
        except Exception as e:
            print(f"[voices] record for {filename} not saved: {e}", flush=True)
            return
        global _voice_meta_cache
        _voice_meta_cache = meta


def _gen_tts_worker(job_id, text, voice, filename, bound=None):
    """Background worker for ElevenLabs TTS. voice is a profile (_voice_profile) or, for old callers,
    a bare voice id (then the German profile's model and language)."""
    profile = voice if isinstance(voice, dict) else dict(_voice_profile("de"), voice_id=voice,
                                                            voice_name=KNOWN_VOICE_NAMES.get(voice, ""))
    label = f"elevenlabs/tts/{profile['model']}/{profile.get('lang', '')}/{profile.get('voice_name') or profile['voice_id']}"
    gen_jobs[job_id]["status"] = "generating"
    bound = bound or ai_accounts.bind(names=True)
    gen_jobs[job_id]["voice"] = {k: profile.get(k) for k in ("voice_id", "voice_name", "model", "lang")}
    sse_broadcast("gen_update", gen_jobs[job_id])
    _ai_log_entry("tts", label, text, None, "sending", **_attribution(bound, "elevenlabs"))
    try:
        os.makedirs(AI_SOUNDS_DIR, exist_ok=True)      # inside: a failure ends the job (FUNK-75)
        audio_data = _tts_bytes(text, profile, bound=bound)
        normed = _store_generated_sound(audio_data, filename)      # FUNK-73: staged, published exclusively
        _voice_meta_record(filename, profile)
        gen_jobs[job_id].update({"_done": True, "size": len(audio_data), "path": f"/sounds/{filename}",
                                 "normalized": normed, "finished": time.time()})
        _ai_log_entry("tts", label, text,
                      f"OK: {len(audio_data)}b → {filename}" + (" (normalized)" if normed else ""),
                      "ok", chars=len(text), **_attribution(bound, "elevenlabs"))
    except Exception as e:
        _job_failed(job_id, "elevenlabs", e, "tts", label, text, **_attribution(bound, "elevenlabs"))
    _job_finished(job_id)


async def api_generate_tts(request):
    """Start TTS generation using the German voice profile."""
    data = await _json_object(request)
    text = (data.get("text") or "").strip()
    if not text:
        return _bad_request("text missing")
    profile = _voice_profile("de")                  # FUNK-85: the German voice, not numbers_tts
    try:
        aiaccounts.check_tts_input(text, profile["model"])
    except aiaccounts.TTSInputError as e:
        return _refused(e)
    if data.get("voice_id") and _VOICE_ID_RE.match(str(data["voice_id"])):
        profile = dict(profile, voice_id=data["voice_id"], voice_name=KNOWN_VOICE_NAMES.get(data["voice_id"], ""))
    filename = _claim_generation_name(data.get("filename"), _slugify(text), "sound")
    if not filename:
        return web.json_response({"error": "Bitte wähle einen gültigen Dateinamen mit der Endung .mp3."}, status=400)
    word = data.get("word", text)
    bound = ai_accounts.bind(names=True)
    if not bound["elevenlabs"]:
        return web.json_response({"error": _no_key("ElevenLabs")}, status=500)
    job_id = f"tts_{uuid.uuid4().hex[:8]}"
    _register_job({**_attribution(bound, "elevenlabs"), "id": job_id, "type": "sound", "word": word, "filename": filename, "status": "queued", "started": time.time()})
    sse_broadcast("gen_update", gen_jobs[job_id])
    if not _job_start(job_id, _gen_tts_worker, text, profile, filename, bound):               # FUNK-146
        return _job_again(job_id)                   # with what went wrong
    return web.json_response({"ok": True, "job_id": job_id, "filename": filename})


async def api_generate_track(request):
    """Dispatch generation for a single track based on its `kind`.

    Body:
      kind: "FX" | "DE" | "EN"  — track kind
      word: entry word (used for filename slug + default prompts)
      slug_prefix: optional "a" (letter) or "3" (digit) so files are grouped
      prompt: optional override. For FX → sound description; for TTS → text to speak
      filename: optional explicit filename (else auto-generated)
      duration: optional (FX only)

    Returns {ok, job_id, filename} — generation runs in background, listen to SSE.
    """
    data = await _json_object(request)
    try:
        op, again = _job_op(data)
    except ValueError as e:
        return _refused(e)
    if again is not None:
        return _job_again(again)
    kind = (data.get("kind") or "").upper()
    if kind not in TRACK_KINDS:
        return _bad_request("unknown kind")
    meta = TRACK_KIND_META[kind]
    word = (data.get("word") or "").strip()
    if not word:
        return web.json_response({"error": "Es fehlt das Wort"}, status=400)
    prefix = (data.get("slug_prefix") or "").strip().lower()
    slug = _slugify(word)
    base = f"{prefix}_{slug}_{kind.lower()}" if prefix else f"{slug}_{kind.lower()}"
    try:
        target = _job_target(data.get("target"), kind)
    except _TargetError as e:
        return web.json_response({"error": e.msg}, status=e.status)
    # what the job says (TTS) or describes (FX)
    if meta["generator"] == "sfx":
        want = data.get("prompt") or _get_sound_prompt().format(word=word)
    else:
        want = (data.get("prompt") or word).strip()
    if target:
        # a job already making the same for this slot (a fill run, another page): that one, never a
        # second paid one (FUNK-75). Another text gets its own job: the parent asked for that one.
        running = next((j for j in _slot_jobs(target["set_id"], target["letter"], target["entry_id"], kind)
                        if j.get("text") == want), None)
        if running is not None:
            _job_takes(op, running)
            return _job_again(running["id"])
    if meta["generator"] == "tts":
        # For TTS the `prompt` IS the text to speak. If caller didn't pass one,
        # fall back to the word (works for DE; EN callers should send an English word).
        text = want
        profile = _profile_for_kind(kind)               # FUNK-85: the language's voice, model and code
        try:
            aiaccounts.check_tts_input(text, profile["model"])
        except aiaccounts.TTSInputError as e:
            return _refused(e)

    filename = _claim_generation_name(data.get("filename"), base, "sound")
    if not filename:
        return web.json_response({"error": "Bitte wähle einen gültigen Dateinamen mit der Endung .mp3."}, status=400)

    if meta["generator"] == "sfx":
        bound = ai_accounts.bind(names=True)
        if not bound["elevenlabs"]:
            return web.json_response({"error": _no_key("ElevenLabs")}, status=500)
        prompt = want
        duration = data.get("duration", 4)
        job_id = f"trk_{uuid.uuid4().hex[:8]}"
        _register_job({**_attribution(bound, "elevenlabs"), "id": job_id, "type": "sound", "word": word, "filename": filename, "kind": kind,
                       "status": "queued", "started": time.time(), "target": target, "text": want})
        _job_takes(op, gen_jobs[job_id])
        sse_broadcast("gen_update", gen_jobs[job_id])
        if not _job_start(job_id, _gen_sound_worker, word, prompt, duration, filename, bound):
            return _job_again(job_id)               # with what went wrong
        return web.json_response({"ok": True, "job_id": job_id, "filename": filename})

    if meta["generator"] == "tts":
        bound = ai_accounts.bind(names=True)
        if not bound["elevenlabs"]:
            return web.json_response({"error": _no_key("ElevenLabs")}, status=500)
        if data.get("bulk") and not _voice_approved(profile):
            # FUNK-87: many words at once only in a voice the parent heard and approved (another page may have
            # switched the voice since this page looked)
            return web.json_response({"error": "Diese Stimme ist noch nicht freigegeben: erst ein Wort anhören, dann in "
                                                "Einstellungen › Sprachen & Stimmen freigeben.", "error_code": "voice_unapproved"}, status=409)
        if data.get("voice_id") and _VOICE_ID_RE.match(str(data["voice_id"])):
            profile = dict(profile, voice_id=data["voice_id"], voice_name=KNOWN_VOICE_NAMES.get(data["voice_id"], ""))
        job_id = f"trk_{uuid.uuid4().hex[:8]}"
        _register_job({**_attribution(bound, "elevenlabs"), "id": job_id, "type": "sound", "word": word, "filename": filename, "kind": kind,
                       "status": "queued", "started": time.time(), "target": target, "text": want})
        _job_takes(op, gen_jobs[job_id])
        sse_broadcast("gen_update", gen_jobs[job_id])
        if not _job_start(job_id, _gen_tts_worker, text, profile, filename, bound):
            return _job_again(job_id)               # with what went wrong
        return web.json_response({"ok": True, "job_id": job_id, "filename": filename})

    return web.json_response({"error": f"Generator nicht implementiert: {meta['generator']}"}, status=500)


# ── Voices per language: list, picker, test (FUNK-85) ───────────────────────
VOICE_TEST_TEXT = {"de": "Bär. Eis. Ball. Bagger.", "en": "Bear. Ice. Ball. Digger.", "fr": "Ours. Glace. Balle. Pelleteuse."}
VOICE_LIST_TTL = 600
_voice_list_cache = {}                  # account and query → (time, payload)
_voice_test_inflight = {}               # cache file name → the running generation, shared (one paid call)


def _voice_language_view():
    langs = []
    for code, cfg in (settings.get("voice_languages") or {}).items():
        p = _voice_profile(code)
        langs.append({"code": code, "kind": code.upper(), "label": cfg.get("label") or VOICE_LANGUAGE_LABELS.get(code, code),
                      "voice_id": p["voice_id"], "voice_name": p["voice_name"], "model": p["model"],
                      "model_label": TTS_MODELS.get(p["model"], p["model"]),
                      "sets_language": p["model"] in TTS_MODELS_WITH_LANGUAGE,
                      "approved": _voice_approved(p), "native": _voice_native(code, cfg)})
    return {"languages": langs, "models": [{"id": k, "label": v, "sets_language": k in TTS_MODELS_WITH_LANGUAGE}
                                           for k, v in TTS_MODELS.items()]}


async def api_voice_languages(request):
    return web.json_response(_voice_language_view())


def _voice_name(value):
    name = str(value or "")
    ai_accounts.check_output(name)
    return name[:80]


async def api_patch_voice_language(request):
    """Body {voice_id?, voice_name?, model?}: the voice of one language. Copies go to tts_voices (and
    numbers_tts for German) so an older version after a rollback speaks with the same voice."""
    code = request.match_info["code"].lower()
    try:
        data = await request.json()
    except Exception:
        return _bad_request("body is not a JSON object")
    if not isinstance(data, dict):
        return _bad_request("body is not a JSON object")
    with ai_accounts.transaction():
        return _save_voice_selection(request, code, data)


def _voice_binding(auth):
    return dict(boot_id=ai_accounts.boot_id, account_id=auth.account_id, generation=auth.state.generation)


def _voice_matches(data, auth):
    return (auth is not None and type(data.get("generation")) is int
            and all(data.get(k) == v for k, v in _voice_binding(auth).items()))


def _voice_conflict():
    return web.json_response({"error_code": "voice_binding",
                              "error": "Das Konto hat sich geändert. Bitte wähle die Stimme erneut."}, status=409)


def _save_voice_selection(request, code, data):
    if _overtaken(request, "voice " + code):
        return web.json_response(_OVERTAKEN, status=409)
    vl = settings.get("voice_languages") or {}          # read after the await: another save may have landed
    if code not in vl:
        return web.json_response({"error": "Unbekannte Sprache"}, status=404)
    cfg = dict(vl[code])
    if "voice_id" in data:
        vid = str(data.get("voice_id") or "")
        if not _VOICE_ID_RE.match(vid):
            return web.json_response({"error": "Ungültige Stimmen-ID"}, status=400)
        auth = ai_accounts.elevenlabs_auth()
        if not _voice_matches(data, auth):
            return _voice_conflict()
        cfg["voice_id"] = vid
        cfg["voice_name"] = _voice_name(data.get("voice_name") or KNOWN_VOICE_NAMES.get(vid, ""))
        # FUNK-89: the language the voice itself speaks (from the library or account), if known
        vlang = _voice_lang_code(data.get("voice_language"))
        if vlang:
            cfg["voice_language"] = vlang
        else:
            cfg.pop("voice_language", None)
    if "model" in data:
        if data["model"] not in TTS_MODELS:
            return web.json_response({"error": "Unbekanntes Modell"}, status=400)
        cfg["model"] = data["model"]
    import copy
    before = {k: copy.deepcopy(settings.get(k)) for k in ("voice_languages", "tts_voices", "numbers_tts")}
    settings["voice_languages"] = dict(vl, **{code: cfg})
    settings["tts_voices"] = dict(settings.get("tts_voices") or {}, **{code: cfg["voice_id"]})
    if code == "de":
        settings["numbers_tts"] = {"voice_id": cfg["voice_id"]}
    try:
        save_settings()
    except Exception as e:                  # not saved: the old voice stays the one in use, and the page says so
        for k, v in before.items():
            if v is None:
                settings.pop(k, None)
            else:
                settings[k] = v
        print(f"[voices] {code} not saved: {e}", flush=True)
        return web.json_response({"error": "Nicht gespeichert (Speicher nicht beschreibbar)."}, status=500)
    sse_broadcast("voices", {"code": code})          # FUNK-87: other pages refresh their voice card and redo count
    return web.json_response(_voice_language_view())


def _eleven_get(path, auth, timeout=20):
    import urllib.request
    req = urllib.request.Request("https://api.elevenlabs.io" + path)
    with auth.open(req, timeout=timeout) as resp:
        return _provider_object(json.load(resp))


def _voice_row(v, shared):
    """Keep only the typed picker fields. Never forward a nested provider object."""
    if not isinstance(v, dict) or not isinstance(v.get("voice_id"), str) or not v["voice_id"]:
        return None
    labels = v.get("labels")
    labels = labels if isinstance(labels, dict) else {}

    def text(key, fallback=False):
        value = v.get(key)
        if fallback and not value:
            value = labels.get(key)
        return value if isinstance(value, str) else ""

    return {"voice_id": text("voice_id"), "name": text("name"),
            "description": text("descriptive", True) or text("description"),
            "accent": text("accent", True), "locale": text("locale"),
            "language": text("language", True), "gender": text("gender", True), "age": text("age", True),
            "preview_url": text("preview_url"), "category": text("category"),
            "rate": _num(v.get("rate")), "shared": shared}


def _voice_response(payload, auth):
    # Keep complete fields in the cache. A key learned after fetching might
    # straddle a display limit, making the shortened fragment unrecognizable.
    rows = payload["voices"]
    auth.check_output(*(v for row in rows for v in row.values() if isinstance(v, str)))
    limited = [dict(row, name=row["name"][:80], description=row["description"][:140]) for row in rows]
    return web.json_response(dict(payload, voices=limited, **_voice_binding(auth)), headers={"Cache-Control": "no-store"})


async def api_voice_list(request):
    """Voices for the picker: ?source=library (the shared library, ?lang=, ?gender=, ?age=, ?search=) or
    ?source=mine (the account's own and premade voices). Previews are ElevenLabs' own clips: free."""
    q = request.query
    source = q.get("source", "library")
    lang = (q.get("lang") or "de").lower()[:3]
    auth = ai_accounts.elevenlabs_auth()
    if not auth:
        return web.json_response({"error": _no_key("ElevenLabs")}, status=500)
    if source == "mine":
        path = "/v1/voices"
    else:
        params = {"language": lang, "page_size": 40}
        for k in ("gender", "age"):
            if q.get(k) in ("female", "male", "neutral", "young", "middle_aged", "old"):
                params[k] = q[k]
        if q.get("search"):
            params["search"] = q["search"][:60]
        import urllib.parse
        path = "/v1/shared-voices?" + urllib.parse.urlencode(params)
    cache_key = (auth.account_id, auth.state.generation, path)
    hit = _voice_list_cache.get(cache_key)
    if hit and time.time() - hit[0] < VOICE_LIST_TTL:
        return _voice_response(hit[1], auth)
    try:
        d = await asyncio.get_running_loop().run_in_executor(None, _eleven_get, path, auth)
        voices = d.get("voices")
        if not isinstance(voices, list):
            raise ValueError
        rows = [row for v in voices if (row := _voice_row(v, source != "mine"))]
    except Exception as e:
        msg, code, kind = _provider_error("elevenlabs", e)
        if code in (401, 403) and kind == Failure.PERMISSION:
            msg = "Der ElevenLabs-Schlüssel darf keine Stimmen auflisten (Berechtigung „Voices: Read“ fehlt)."
        return web.json_response({"error": msg, "error_code": code}, status=502)
    if source == "mine":            # own voices first; premade ones are mostly American/British English
        rows.sort(key=lambda r: (r["category"] == "premade", r["name"]))
    payload = {"voices": rows, "source": source, "lang": lang}
    response = _voice_response(payload, auth)
    with ai_accounts.provider_commit(*(v for row in rows for v in row.values() if isinstance(v, str))):
        if (ai_accounts.states.get(auth.account_id) is not auth.state
                or ai_accounts.bind()["elevenlabs"] != auth.account_id):
            return web.json_response({"error": "Das Konto hat sich geändert. Bitte lade die Stimmen neu."}, status=409)
        _voice_list_cache[cache_key] = (time.time(), payload)
    return response


def _voice_test_dir():
    return os.path.join(AI_DIR, "voice-tests")


async def api_voice_test(request):
    """Body {lang, voice_id?, voice_name?, model?}: a few hard words ("Bär. Eis. Ball.") in that voice, so the
    parent hears it before anything is made in bulk. Cached per voice, model and language: free again."""
    try:
        data = await _json_object(request)
    except ValueError as e:
        return _refused(e)                              # never a paid test for a request nobody can read
    lang = str(data.get("lang") or "de").lower()
    if lang not in (settings.get("voice_languages") or {}):
        return web.json_response({"error": "Unbekannte Sprache"}, status=404)
    profile = _voice_profile(lang)
    if data.get("voice_id"):
        if not _VOICE_ID_RE.match(str(data["voice_id"])):
            return web.json_response({"error": "Ungültige Stimmen-ID"}, status=400)
        profile = dict(profile, voice_id=data["voice_id"], voice_name=_voice_name(data.get("voice_name")))
    if data.get("model"):
        if data["model"] not in TTS_MODELS:
            return web.json_response({"error": "Unbekanntes Modell"}, status=400)
        profile = dict(profile, model=data["model"])
    text = VOICE_TEST_TEXT.get(lang) or VOICE_TEST_TEXT["en"]
    import hashlib
    name = hashlib.sha1(f"{profile['voice_id']}|{profile['model']}|{lang}|{text}".encode()).hexdigest()[:20] + ".mp3"
    url = f"/api/voices/test-audio/{name}"
    used = {"voice_id": profile["voice_id"], "model": profile["model"], "lang": lang}   # what was spoken (FUNK-87)
    cached = _safe_file(_voice_test_dir(), name)
    with ai_accounts.transaction():
        if data.get("voice_id") and not _voice_matches(data, ai_accounts.elevenlabs_auth()):
            return _voice_conflict()
        if cached:
            return web.json_response({"ok": True, "url": url, "text": text, "cached": True, **used})
        bound = ai_accounts.bind(names=True)
        if not bound["elevenlabs"]:
            return web.json_response({"error": _no_key("ElevenLabs")}, status=500)
        if data.get("voice_id"):
            bound["_voice_generation"] = data["generation"]
    task = _voice_test_inflight.get(name)
    shared = task is not None
    if task is None:                        # the same test already running (card and picker): wait for that one
        task = asyncio.ensure_future(_voice_test_make(name, text, profile, lang, bound))
        _voice_test_inflight[name] = task
        task.add_done_callback(lambda _t, n=name: _voice_test_inflight.pop(n, None))
    try:
        err = await asyncio.shield(task)
    except aiaccounts.AccountUnavailable:
        return _voice_conflict()
    if err:
        msg, code = err
        return web.json_response({"error": msg, "error_code": code}, status=502)
    return web.json_response({"ok": True, "url": url, "text": text, "cached": shared, **used})


async def _voice_test_make(name, text, profile, lang, bound):
    """Make one test file; None when it is there, else (message, code)."""
    if _safe_file(_voice_test_dir(), name):
        return None
    label = f"elevenlabs/tts/{profile['model']}/{lang}/{profile.get('voice_name') or profile['voice_id']}"
    _ai_log_entry("tts-test", label, text, None, "sending", **_attribution(bound, "elevenlabs"))
    try:
        audio = await asyncio.get_running_loop().run_in_executor(None, functools.partial(_tts_bytes, text, profile, bound=bound))
        os.makedirs(_voice_test_dir(), exist_ok=True)
        await asyncio.to_thread(ai_accounts.save_provider_file, os.path.join(_voice_test_dir(), name), audio)
    except aiaccounts.AccountUnavailable:
        raise
    except Exception as e:
        msg, code, kind = _provider_error("elevenlabs", e)
        _ai_log_entry("tts-test", label, text, msg, "error", error_kind=kind, **_attribution(bound, "elevenlabs"))
        return msg, code
    _ai_log_entry("tts-test", label, text, f"OK: {len(audio)}b", "ok", chars=len(text), **_attribution(bound, "elevenlabs"))
    return None


async def api_voice_test_audio(request):
    path = _safe_media(_voice_test_dir(), request.match_info["name"], "sound")
    if not path:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})


async def api_approve_voice_language(request):
    """Body {voice_id, model}: the parent heard this voice (a test in Einstellungen) and approves it, so bulk
    runs need no first word to confirm (FUNK-87). Only the voice that is set now can be approved."""
    code = request.match_info["code"].lower()
    try:
        data = await request.json()
    except Exception:
        data = {}
    if code not in (settings.get("voice_languages") or {}):
        return web.json_response({"error": "Unbekannte Sprache"}, status=404)
    p = _voice_profile(code)
    if not isinstance(data, dict) or data.get("voice_id") != p["voice_id"] or data.get("model") != p["model"]:
        return web.json_response({"error": "Inzwischen ist eine andere Stimme gewählt.", **_voice_language_view()}, status=409)
    cfg = settings["voice_languages"][code]
    old = cfg.get("approved")
    cfg["approved"] = {"voice_id": p["voice_id"], "model": p["model"]}
    try:
        save_settings()
    except Exception as e:
        if old is None:
            cfg.pop("approved", None)
        else:
            cfg["approved"] = old
        print(f"[voices] approval of {code} not saved: {e}", flush=True)
        return web.json_response({"error": "Nicht gespeichert (Speicher nicht beschreibbar)."}, status=500)
    sse_broadcast("voices", {"code": code})
    return web.json_response(_voice_language_view())


async def api_voice_outdated(request):
    """?set_id=: how many voices of the set an older voice made (FUNK-87): what "Stimmen neu erzeugen" would redo."""
    set_id = request.query.get("set_id") or settings.get("active_set") or ""
    if set_id not in settings.get("sets", {}):
        return web.json_response(_NO_SET, status=404)
    kind = "DE"
    profile = _profile_for_kind(kind)
    items = _fill_items(set_id, kind, "redo", profile)
    by_voice, chars, numbers = {}, 0, 0
    meta = _voice_meta()
    for letter, entry_id in items:
        e = _slot_entry(set_id, letter, entry_id)
        if e is None:
            continue
        chars += len(_fill_text(e, kind))
        numbers += letter in NUMBER_KEYS
        m = meta.get(_slot_file(e, kind)) or {}
        name = m.get("voice_name") or ("" if m else "vor den Stimmen-Einstellungen erzeugt")
        by_voice[name] = by_voice.get(name, 0) + 1
    return web.json_response({"set_id": set_id, "kind": kind, "count": len(items), "numbers": numbers, "chars": chars,
                              "voice_name": profile.get("voice_name") or profile["voice_id"], "approved": _voice_approved(profile),
                              "by_voice": [{"name": k, "count": v} for k, v in sorted(by_voice.items(), key=lambda kv: -kv[1])]})


async def api_voice_meta(request):
    """Which voice made which generated file (FUNK-85)."""
    return web.json_response(_voice_meta())


# ── Fill missing voices (FUNK-75) ───────────────────────────────────────────
# "Fehlende Stimmen erzeugen": one run at a time makes the German voice for every word of a set
# whose DE slot is empty, word by word, on the event loop. Each word is an ordinary generation job
# (a target, filled only while the slot is still empty: FUNK-72 _finalize_job), marked with the
# run's id, so pages neither autoplay it nor toast it. Before each word the run checks again that
# the entry is there, its slot empty and no other job filling it. The run lives in memory like the
# jobs: after a restart it is gone, and starting again only makes what is still missing.
FILL_KINDS = ("DE",)
FILL_MODES = ("missing", "redo")          # FUNK-87: make what is missing / redo what an older voice made
FILL_SAMPLE_WAIT = 1800                   # seconds a run waits for the parent to hear its first word
FILL_STOP_KINDS = {Failure.KEY_INVALID, Failure.PAYMENT, Failure.PERMISSION, Failure.QUOTA, Failure.ACCOUNT_GONE}
FILL_RETRY_429 = (10, 30)                  # seconds before the first and the second retry of a 429
FILL_MAX_FAILS_IN_ROW = 3
FILL_FAILED_WORDS_MAX = 50
FILL_SAVE_FAILED = ("Die Stimme ist erzeugt, konnte aber nicht beim Wort gespeichert werden (ist der Speicher voll?). "
                    "Im Wort kannst du sie prüfen und übernehmen.")
fill_run = None                            # the current or the last run
# one order for every fill state the pages see, across runs and restarts (wall-clock ms, then +1):
# a late answer (a GET sent before a run ended, or before a restart) never replaces a newer state
_fill_seq = int(time.time() * 1000)


def _fill_next_seq():
    global _fill_seq
    _fill_seq = max(_fill_seq + 1, int(time.time() * 1000))
    return _fill_seq


def _fill_public(run):
    return None if run is None else {k: v for k, v in run.items() if not k.startswith("_")}


def _fill_broadcast(run):
    run["seq"] = _fill_next_seq()
    sse_broadcast("fill_update", _fill_public(run))


def _fill_text(e, kind):
    """What a voice of kind says for entry e: its spoken text if set, else its word ("" if neither)."""
    if not isinstance(e, dict):
        return ""
    track = (e.get("tracks") or {}).get(kind) if isinstance(e.get("tracks"), dict) else None
    prompt = track.get("prompt") if isinstance(track, dict) else ""
    prompt = prompt.strip() if isinstance(prompt, str) else ""
    word = e.get("word").strip() if isinstance(e.get("word"), str) else ""
    return prompt or word


def _slot_file(e, kind):
    tracks = e.get("tracks") if isinstance(e.get("tracks"), dict) else {}
    track = tracks.get(kind)
    return track.get("file") if isinstance(track, dict) else ""


def _fill_wanted(e, kind):
    """True if a run should make e's voice: something to say, nothing in the slot, and the parent
    did not switch that track off for this word (a track without a file is on by default)."""
    if not isinstance(e, dict) or not _fill_text(e, kind) or _slot_file(e, kind):
        return False
    track = (e.get("tracks") or {}).get(kind) if isinstance(e.get("tracks"), dict) else None
    return not (isinstance(track, dict) and track.get("enabled") is False)


def _slot_jobs(set_id, letter, entry_id, kind):
    """The jobs still running (or waiting for _finalize_job) that mean to fill this slot."""
    out = []
    for j in gen_jobs.values():
        t = j.get("target")
        if (t and j.get("status") in ("queued", "generating")
                and (t.get("set_id"), t.get("letter"), t.get("entry_id"), t.get("kind")) == (set_id, letter, entry_id, kind)):
            out.append(j)
    return out


def _slot_busy(set_id, letter, entry_id, kind):
    return bool(_slot_jobs(set_id, letter, entry_id, kind))


def _voice_approved(profile, run=None):
    """True if the parent approved this exact voice and model for its language (FUNK-87): from a run's
    first word ("Klingt gut") or a test in Einstellungen. A run also remembers its own approval."""
    if run is not None and run.get("approved_profile") == [profile["voice_id"], profile["model"]]:
        return True
    a = ((settings.get("voice_languages") or {}).get(profile["lang"]) or {}).get("approved") or {}
    return a.get("voice_id") == profile["voice_id"] and a.get("model") == profile["model"]


def _made_by(filename, profile):
    """True if the voice record says this file was made with exactly this voice, model and language."""
    m = _voice_meta().get(filename) or {}
    return (m.get("voice_id") == profile["voice_id"] and m.get("model") == profile["model"]
            and m.get("lang") == profile["lang"])


def _redo_wanted(e, kind, profile):
    """True if a redo run should make e's voice again: something to say, a file in the slot that the
    current voice did not make (no record = made before the records), and the track not switched off."""
    if not isinstance(e, dict) or not _fill_text(e, kind):
        return False
    f = _slot_file(e, kind)
    if not f or _made_by(f, profile):
        return False
    track = (e.get("tracks") or {}).get(kind) if isinstance(e.get("tracks"), dict) else None
    return not (isinstance(track, dict) and track.get("enabled") is False)


def _fill_items(set_id, kind, mode, profile=None):
    """(letter, entry_id) a run of this mode works on: every word of the set by letter, then the digits."""
    s = (settings.get("sets", {}).get(set_id) or {})
    profile = profile or _profile_for_kind(kind)
    want = (lambda e: _fill_wanted(e, kind)) if mode == "missing" else (lambda e: _redo_wanted(e, kind, profile))
    out = []
    letters = s.get("letters")
    if isinstance(letters, dict):
        for letter in sorted(letters):
            cfg = letters[letter]
            if not isinstance(cfg, dict) or not isinstance(cfg.get("entries"), list):
                continue
            for e in cfg["entries"]:
                if isinstance(e, dict) and isinstance(e.get("id"), str) and want(e):
                    out.append((letter, e["id"]))
    if isinstance(s.get("numbers"), dict):              # FUNK-87: the digits' voices take part too
        for d in NUMBER_KEYS:
            e = _slot_entry(set_id, d, NUMBER_ENTRY_ID)
            if e is not None and want(e):
                out.append((d, NUMBER_ENTRY_ID))
    return out


def _fill_missing(set_id, kind):
    """(letter, entry_id) of every entry of the set whose voice of kind a run should make (_fill_wanted)."""
    return _fill_items(set_id, kind, "missing")


def _fill_saved_result(set_id, letter, entry_id, kind, text, replace=None, profile=None):
    """A finished, unreviewed job for this slot and text whose file exists but could not be saved on
    the word (save_failed): a run attaches that file instead of paying for the same voice again."""
    for j in gen_jobs.values():
        t = j.get("target")
        v = j.get("voice") or {}
        if (t and j.get("status") == "done" and j.get("save_failed") and j.get("text") == text and j.get("filename")
                and t.get("replace") == replace
                # made with the voice wanted now (FUNK-87): one made by an earlier voice stays in the library
                and (profile is None or (v.get("voice_id"), v.get("model"), v.get("lang"))
                     == (profile["voice_id"], profile["model"], profile["lang"]))
                and (t.get("set_id"), t.get("letter"), t.get("entry_id"), t.get("kind")) == (set_id, letter, entry_id, kind)
                and os.path.isfile(os.path.join(SOUNDS_DIR, j["filename"]))):
            return j
    return None


def _fill_attach(set_id, letter, entry_id, kind, job):
    """Put a save_failed job's file on its slot while the slot still wants it (still empty, or for a redo
    still holding the file it replaces); a word or a digit (FUNK-87). True if saved, False if the slot
    changed meanwhile (then the file only stays in the library). Raises _SaveFailed if the save fails again."""
    e = _slot_entry(set_id, letter, entry_id)
    t = job.get("target") or {}
    if e is None or not _batch_slot_wants(e, kind, t, job):
        job.pop("save_failed", None)
        job["target"], job["applied"] = None, False
        sse_broadcast("gen_update", job)
        return False
    before = json.dumps(e)
    if letter in NUMBER_KEYS:
        _normalize_number_entry(e)
    else:
        _normalize_letter_entry(e)
    track = e["tracks"].setdefault(kind, {"file": "", "enabled": True, "prompt": "", "volume": 100})
    track["file"] = job["filename"]
    if not t.get("replace"):
        track["enabled"] = True
    try:
        save_settings()
    except Exception as ex:
        e.clear()
        e.update(json.loads(before))
        raise _SaveFailed() from ex
    job.pop("save_failed", None)
    job["target"], job["applied"] = None, True
    sse_broadcast("letter", {"set_id": set_id, "letter": letter, "entry_id": entry_id, "origin": "job"})
    sse_broadcast("gen_update", job)
    return True


def _fill_fatal(job):
    return job.get("error_kind") in FILL_STOP_KINDS


async def _fill_one(run, letter, entry_id, word, text, profile, replace=None, hold=False):
    """One word of a run: an ordinary DE job with a target, run in a worker thread; its end state.
    replace: the file a redo swaps out (only while the slot still holds it). hold: the run's sample,
    made but not put on the word until the parent approves the voice (FUNK-87)."""
    kind = run["kind"]
    filename = _claim_media_name(None, f"{_slugify(letter)}_{_slugify(word)}_{kind.lower()}", "mp3", SOUND_DIRS)
    job_id = f"trk_{uuid.uuid4().hex[:8]}"
    target = {"set_id": run["set_id"], "letter": letter, "entry_id": entry_id, "kind": kind}
    if replace:
        target["replace"] = replace
    _register_job({**_attribution(run.get("_accounts"), "elevenlabs"), "id": job_id, "type": "sound", "word": word, "filename": filename, "kind": kind,
                   "status": "queued", "started": time.time(), "batch": run["id"], "text": text,
                   "target": target, **({"hold": True} if hold else {})})
    sse_broadcast("gen_update", gen_jobs[job_id])
    try:                                    # FUNK-146: through the same net as every other job
        await asyncio.get_running_loop().run_in_executor(
            None, _job_run, job_id, _gen_tts_worker, text, profile, filename, run.get("_accounts"))
    except Exception as ex:                 # not run at all: the job still ends, so its slot is free again
        job = gen_jobs.get(job_id)
        if job is not None and not job.get("_ended"):
            if not job.get("_done") and job.get("status") not in ("done", "error"):
                job.update({"status": "error", "error": JOB_BROKE_OFF, "error_code": None,
                            "error_detail": JOB_BROKE_OFF, "finished": time.time()})
            _job_finished(job_id)           # failed: announced; stored: finalized on the event loop
    # a successful job becomes "done" on the event loop (_finalize_job, scheduled by the worker)
    for _ in range(400):
        job = gen_jobs.get(job_id)
        if job is None or job.get("status") in ("done", "error"):
            break
        await asyncio.sleep(0.05)
    job = gen_jobs.get(job_id)
    if job is None or job.get("status") not in ("done", "error"):
        return {"status": "error", "error": "Der Auftrag ist verloren gegangen.", "error_code": None, "error_detail": ""}
    return job


async def _fill_worker(run, items):
    kind, mode = run["kind"], run.get("mode", "missing")
    fails_in_row, ended_early = 0, False
    try:
        for letter, entry_id in items:
            if run["stopping"]:
                ended_early = True
                break
            waits = list(FILL_RETRY_429)
            held = False
            while True:
                e = _slot_entry(run["set_id"], letter, entry_id)
                profile = _profile_for_kind(kind)        # the voice as it is now (FUNK-85)
                # a redo replaces exactly the file the slot had when the run started: a choice made since stays
                old = (run.get("_replace") or {}).get(f"{letter}\u0000{entry_id}") if mode == "redo" else None
                wanted = (_fill_wanted(e, kind) if mode == "missing"
                          else _redo_wanted(e, kind, profile) and _slot_file(e, kind) == old)
                if e is None or not wanted or _slot_busy(run["set_id"], letter, entry_id, kind):
                    job = None                      # removed, filled or switched off meanwhile, or another job fills it
                    break
                text = _fill_text(e, kind)
                word = e["word"].strip() if isinstance(e.get("word"), str) and e["word"].strip() else text
                made = _fill_saved_result(run["set_id"], letter, entry_id, kind, text, old, profile)
                if made is not None:            # made before, not saved then: attached now, never paid twice
                    try:
                        job = {"status": "done", "applied": _fill_attach(run["set_id"], letter, entry_id, kind, made)}
                    except _SaveFailed:
                        job = {"status": "done", "save_failed": True}
                    break
                # FUNK-87: a voice the parent has not approved yet makes one word, then waits for "Klingt gut"
                held = not _voice_approved(profile, run)
                run["current"], run["current_letter"] = word, letter
                _fill_broadcast(run)
                job = await _fill_one(run, letter, entry_id, word, text, profile, replace=old, hold=held)
                if job.get("status") == "error" and job.get("error_kind") == Failure.RATE_LIMIT and waits and not run["stopping"]:
                    await asyncio.sleep(waits.pop(0))
                    if not run["stopping"]:
                        continue                    # checked again from the top: the slot may be filled now
                break
            if held and job is not None and job.get("status") == "done" and job.get("held_target"):
                decision = "stop" if run["stopping"] else await _fill_wait_sample(run, job, profile, word, letter)
                if decision != "go":
                    run["skipped"] += 1
                    ended_early = True
                    break
                run["approved_profile"] = [profile["voice_id"], profile["model"]]
                _fill_approve(profile)
                reg = gen_jobs.get(job["id"], job)      # the registered job: what a later run finds again
                try:
                    if not _fill_apply_held(reg):
                        reg.pop("held_target", None)
                        reg["applied"] = False
                except _SaveFailed:
                    # the paid sample waits on its slot like any save_failed job: the next run attaches it
                    reg["target"] = reg.pop("held_target", None)
                    reg["save_failed"], reg["applied"] = True, False
                job = reg
            if job is None:
                run["skipped"] += 1
            elif job.get("status") == "done" and job.get("save_failed"):
                # the voice exists but could not be put on its word: every further word would fail the same
                run["failed"] += 1
                if len(run["failed_words"]) < FILL_FAILED_WORDS_MAX:
                    run["failed_words"].append(word)
                run["status"], run["error"] = "error", FILL_SAVE_FAILED
                ended_early = True
                break
            elif job.get("status") == "done":
                fails_in_row = 0
                if job.get("applied"):
                    run["done"] += 1
                else:                               # the slot was filled meanwhile: offered for review
                    run["skipped"] += 1
            else:
                run["failed"] += 1
                fails_in_row += 1
                if len(run["failed_words"]) < FILL_FAILED_WORDS_MAX:
                    run["failed_words"].append(word)
                if _fill_fatal(job) or fails_in_row >= FILL_MAX_FAILS_IN_ROW:
                    run["status"], run["error"] = "error", job.get("error") or "Unbekannter Fehler"
                    ended_early = True
                    break
            run["current"], run["current_letter"] = "", ""
            _fill_broadcast(run)
    except Exception as ex:                         # never a run that says "running" forever
        print(f"[fill] {run['id']}: {type(ex).__name__}: {ex}", flush=True)
        run["status"], run["error"] = "error", JOB_BROKE_OFF
    finally:
        run["phase"], run["sample"] = None, None
        if run["status"] == "running":
            run["status"] = "stopped" if ended_early else "done"
        run["current"], run["current_letter"] = "", ""
        run["finished"] = time.time()
        _fill_broadcast(run)


async def _fill_wait_sample(run, job, profile, word, letter):
    """The run's first word in a not yet approved voice is made: show it and wait for the parent
    (FUNK-87). "go" | "stop" | "changed" (another voice chosen meanwhile) | "timeout"."""
    if run["stopping"]:
        return "stop"
    run["_decide"] = asyncio.get_running_loop().create_future()
    run["phase"] = "sample"
    run["sample"] = {"job_id": job["id"], "file": job.get("filename"), "word": word, "letter": letter,
                     "voice_id": profile["voice_id"], "voice_name": profile.get("voice_name") or profile["voice_id"],
                     "model": profile["model"], "lang": profile["lang"]}
    run["current"], run["current_letter"] = "", ""
    _fill_broadcast(run)
    try:
        decision = await asyncio.wait_for(asyncio.shield(run["_decide"]), FILL_SAMPLE_WAIT)
    except asyncio.TimeoutError:
        decision = "timeout"
    if decision == "go":
        now = _profile_for_kind(run["kind"])
        if [now["voice_id"], now["model"]] != [profile["voice_id"], profile["model"]]:
            decision = "changed"
    if decision != "go":
        run["stopping"] = True
        run["error"] = {"timeout": "Niemand hat das erste Wort bestätigt: angehalten. Das Wort liegt in der Bibliothek.",
                        "changed": "Inzwischen ist eine andere Stimme gewählt: angehalten. Starte neu, um sie zu hören.",
                        }.get(decision, "")
    run["phase"], run["sample"] = None, None
    run.pop("_decide", None)
    _fill_broadcast(run)
    return decision


def _fill_approve(profile):
    """Remember that the parent approved this voice and model for its language. A failed save only costs
    the memory for later runs; this run goes on (it keeps its own approval)."""
    vl = settings.get("voice_languages") or {}
    cfg = vl.get(profile["lang"])
    if not isinstance(cfg, dict):
        return
    old = cfg.get("approved")
    cfg["approved"] = {"voice_id": profile["voice_id"], "model": profile["model"]}
    try:
        save_settings()
    except Exception as e:
        if old is None:
            cfg.pop("approved", None)
        else:
            cfg["approved"] = old
        print(f"[fill] approval of {profile['lang']} not saved: {e}", flush=True)
        return
    sse_broadcast("voices", {"code": profile["lang"]})


async def api_fill_get(request):
    """The current or last fill run, or null; X-FK-Boot names the process (a run does not survive it)."""
    resp = web.json_response({"run": _fill_public(fill_run), "seq": _fill_seq})
    resp.headers["X-FK-Boot"] = BOOT_ID
    return resp


async def api_fill_start(request):
    """Start "Fehlende Stimmen erzeugen" for a set. Body (optional): {kind: "DE"}."""
    global fill_run
    set_id = request.match_info["set_id"]
    try:
        data = await _json_object(request) if request.can_read_body else {}
    except ValueError as e:
        return _refused(e)                              # never a paid run for a request nobody can read
    kind = str(data.get("kind") or "DE").upper()
    if kind not in FILL_KINDS:
        return web.json_response({"error": f"Nur diese Stimmen: {', '.join(FILL_KINDS)}"}, status=400)
    mode = str(data.get("mode") or "missing")
    if mode not in FILL_MODES:
        return web.json_response({"error": "Unbekannte Art"}, status=400)
    sets = settings.get("sets", {})
    if set_id not in sets or not isinstance(sets[set_id], dict):
        return web.json_response(_NO_SET, status=404)
    if fill_run is not None and fill_run["status"] == "running":
        return web.json_response({"error": "Es werden schon Stimmen erzeugt.", "run": _fill_public(fill_run),
                                  "seq": _fill_seq}, status=409)
    bound = ai_accounts.bind(names=True)
    if not bound["elevenlabs"]:
        return web.json_response({"error": _no_key("ElevenLabs")}, status=500)
    profile = _profile_for_kind(kind)
    items = _fill_items(set_id, kind, mode, profile)
    replace = {}
    if mode == "redo":                      # the file each slot holds now: a redo never replaces a later choice
        for letter, entry_id in items:
            replace[f"{letter}\u0000{entry_id}"] = _slot_file(_slot_entry(set_id, letter, entry_id), kind)
    run = {"id": f"fill_{uuid.uuid4().hex[:8]}", "set_id": set_id, "set_name": sets[set_id].get("name") or set_id,
           "kind": kind, "mode": mode, "phase": None, "sample": None, "_replace": replace, "_accounts": bound,
           "voice_name": profile.get("voice_name") or profile["voice_id"], "approved": _voice_approved(profile),
           "status": "running" if items else "done", "stopping": False,
           "total": len(items), "done": 0, "skipped": 0, "failed": 0, "failed_words": [],
           "current": "", "current_letter": "", "error": "", "started": time.time(), "finished": None, "seq": 0}
    fill_run = run
    if items:
        run["_task"] = asyncio.get_running_loop().create_task(_fill_worker(run, items))
    else:
        run["finished"] = time.time()
    _fill_broadcast(run)
    return web.json_response({"ok": True, "run": _fill_public(run), "seq": run["seq"]})


async def api_fill_stop(request):
    """Stop the running fill after the word it is on (that word still lands). A run waiting on its first
    word stops at once; that word stays in the library. Body (optional) {run_id}: only that run, so a request
    that arrives late never stops a later one (FUNK-130)."""
    try:
        data = await request.json()
    except Exception:
        data = None
    only = data.get("run_id") if isinstance(data, dict) else None
    run = fill_run
    if run is not None and run["status"] == "running" and only in (None, run["id"]):
        changed = not run["stopping"]
        run["stopping"] = True
        fut = run.get("_decide")
        if fut is not None and not fut.done():
            fut.set_result("stop")
            changed = True
        if changed:
            _fill_broadcast(run)
    return web.json_response({"ok": True, "run": _fill_public(run), "seq": _fill_seq})


async def api_fill_continue(request):
    """Body {run_id, job_id}: the parent heard this first word and approves its voice: the run goes on (FUNK-87)."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    run = fill_run
    fut = run.get("_decide") if run is not None else None
    if (run is None or run["status"] != "running" or run.get("phase") != "sample" or fut is None or fut.done()
            or not isinstance(data, dict) or data.get("run_id") != run["id"]
            or data.get("job_id") != (run.get("sample") or {}).get("job_id")):   # the sample this page played
        return web.json_response({"error": "Dieser Lauf wartet nicht (mehr) auf dich.", "run": _fill_public(run),
                                  "seq": _fill_seq}, status=409)
    fut.set_result("go")
    return web.json_response({"ok": True, "run": _fill_public(run), "seq": _fill_seq})


_UMLAUT_BASE = {"Ä": "A", "Ö": "O", "Ü": "U"}


_ARTICLE_RE = re.compile(r"^(der|die|das|ein|eine|einen|the|a|an)\s+(?=\S)", re.IGNORECASE)


def _suggested_word(raw):
    """The word as the app stores it: NFC (Ö is one character, not O + ¨), trimmed, without a leading
    article ("die Ölkanne" → "Ölkanne"), FUNK-84."""
    w = unicodedata.normalize("NFC", raw if isinstance(raw, str) else "").strip()
    return _ARTICLE_RE.sub("", w, count=1).strip()


def _fits_letter(word, letter):
    """True if a suggested word belongs to the letter (FUNK-84): it starts with it (Ä is not A),
    or, for ß, contains it (ẞ counts). Letters without a rule (digits, symbols) always fit."""
    w = _suggested_word(word)
    if not w:
        return False
    if letter == "ß":
        return "ß" in w.lower()                     # "ẞ".lower() is "ß"; casefold() would turn ß into ss
    if not (isinstance(letter, str) and len(letter) == 1 and letter.isalpha()):
        return True
    return keymap.norm_letter(w[0]) == letter


def _suggest_tokens(model):
    # /models supported_parameters and reasoning.supported_efforts for the
    # picker. Avoid a catalog lookup on the suggestion's critical path.
    if model in ("openai/gpt-4.1-mini", "openai/gpt-4.1-nano", "google/gemini-2.5-flash-image"):
        return {"max_tokens": 400}
    if model in ("openai/gpt-5", "openai/gpt-5-nano", "openai/gpt-5.4-nano",
                 "anthropic/claude-sonnet-4-6", "anthropic/claude-sonnet-4.6"):
        return {"max_tokens": 400, "reasoning": {"effort": "low"}}
    # Without a known effort control, leave room for both reasoning and JSON.
    return {"max_tokens": 1000}


async def api_suggest_word(request):
    """AI-suggest a fitting German word for a letter, not already used."""
    data = await _json_object(request)
    letter = keymap.norm_letter(data.get("letter") or "A")

    # Collect ALL used words for this letter (from all sets)
    used_words = set()
    for s in settings.get("sets", {}).values():
        for entry in s.get("letters", {}).get(letter, {}).get("entries", []):
            used_words.add(entry.get("word", ""))
    # Also include blacklisted words
    blacklist = _blacklist_words(letter)
    all_excluded = sorted(set(list(used_words) + blacklist))

    bound = ai_accounts.bind(names=True)
    if not bound["openrouter"]:
        return web.json_response({"error": _no_key("OpenRouter")}, status=500)

    excluded_str = ", ".join(all_excluded) if all_excluded else "keine"

    # Build forbidden block — super explicit
    forbidden_lines = "\n".join(f"- NICHT {w}" for w in all_excluded) if all_excluded else "- (keine)"

    model = _ai_prompt("suggest_model", "openai/gpt-4.1-mini")

    # User prompt: from request body > settings.ai_prompts.suggest > hardcoded default.
    # Supports {letter} and {excluded} placeholders.
    default_user_tpl = (
        'Schlage EIN deutsches Wort vor das mit "{letter}" beginnt.\n'
        '- Zielgruppe: Kinder 2-5 Jahre, Deutsch (Österreich)\n'
        '- Konkretes Ding/Tier/Objekt mit erkennbarem Geräusch\n'
        '- Kindgerecht\n'
        '- NICHT: {excluded}\n\n'
        'Antwort NUR als JSON (ein einzelnes englisches Wort bei word_en, '
        'das dem deutschen Wort entspricht — z.B. Ameise → Ant):\n'
        '{{"word": "...", "word_en": "...", '
        '"sound_description": "... (Englisch)", "image_description": "... (Englisch)"}}'
    )
    user_tpl = (
        data.get("user_prompt")
        or _ai_prompt("suggest", default_user_tpl)
    )
    try:
        user_msg = user_tpl.replace("{letter}", letter).replace("{excluded}", excluded_str)
    except Exception:
        user_msg = default_user_tpl.replace("{letter}", letter).replace("{excluded}", excluded_str)
    # FUNK-83: whatever the (editable) prompt says, the descriptions come in English: the sound-effect
    # model only understands English, and English pictures come out best
    user_msg += ("\n\nWICHTIG: \"word_en\" ist das englische Wort. \"sound_description\" und \"image_description\" "
                 "IMMER auf Englisch, kurz und konkret (z.B. \"branch cracking and snapping\", "
                 "\"several branches with small green leaves\"). Nur \"word\" ist Deutsch.")
    rule = "die mit einem bestimmten Buchstaben beginnen"
    if letter == "ß":
        # no German word starts with ß (FUNK-46): ask for one that contains it, whatever the template says
        user_msg += ("\n\nWICHTIG: Kein deutsches Wort beginnt mit ß. Schlage ein Wort vor, "
                     "in dem ein ß vorkommt (z.B. Fuß, Straße, Strauß), und das Kinder kennen.")
        rule = "in denen ein ß vorkommt"
    elif letter in _UMLAUT_BASE:
        # FUNK-84: few German words start with an umlaut, so models drift to A/O/U words
        base = _UMLAUT_BASE[letter]
        user_msg += (f"\n\nWICHTIG: {letter} ist ein eigener Buchstabe (Umlaut). Das Wort MUSS mit {letter} "
                     f"beginnen. Wörter, die mit {base} beginnen, sind FALSCH.")
        rule = f"die mit dem Umlaut {letter} beginnen (nicht mit {base})"

    system_msg = f"""Du bist ein Kinderwort-Generator. Du schlägst deutsche Wörter vor, {rule}.
STRENG VERBOTEN sind diese Wörter — du darfst sie NIEMALS vorschlagen:
{forbidden_lines}

Wenn du eines der verbotenen Wörter vorschlägst, wird deine Antwort verworfen."""

    _ai_log_entry("suggest", model, f"SYSTEM: {system_msg[:200]}...\nUSER: {user_msg}", None, "sending", **_attribution(bound, "openrouter"))

    # Auto-retry up to 3 times if the model returns an excluded word or one for another letter;
    # each retry tells the model what was wrong (FUNK-84)
    import urllib.request, re
    corrections = []
    wrong_letter = 0
    excluded_norm = {_suggested_word(w).lower() for w in all_excluded} - {""}
    for attempt in range(3):
        auth = None
        cost = None                                                # FUNK-52: this attempt's charge, once known
        try:
            payload = json.dumps({
                "model": model,
                "messages": [
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": user_msg + ("\n\n" + "\n".join(corrections) if corrections else "")},
                ],
                **_suggest_tokens(model),
                "temperature": 1.0 + attempt * 0.1,  # increase randomness on retry
            }).encode()
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/chat/completions",
                data=payload,
            )
            def ask(req=req):                                      # off the event loop: everything else goes on (FUNK-130)
                auth = ai_accounts.openrouter_auth(bound)
                with auth.open(req, timeout=15, action="suggest") as resp:
                    return auth, _generation(resp)
            auth, (cost, content) = await asyncio.get_running_loop().run_in_executor(None, ask)
            _cost_record("openrouter", "suggest", usd=cost)        # FUNK-52: every attempt is paid

            if not content or not content.strip():
                raise ValueError
            if "{" not in content:
                ai_accounts.refused(auth, "suggest", Failure.INVALID_RESPONSE)
                _ai_log_entry("suggest", model, user_msg, None, "parse_error", cost_usd=cost, **_attribution(bound, "openrouter"))
                continue

            suggestion, _ = json.JSONDecoder().raw_decode(content, content.index("{"))
            if not isinstance(suggestion, dict) or not isinstance(suggestion.get("word"), str):
                raise ValueError
            suggestion = {k: suggestion[k] for k in ("word", "word_en", "sound_description", "image_description")
                          if isinstance(suggestion.get(k), str)}
            suggested_word = _suggested_word(suggestion.get("word", ""))      # FUNK-84: NFC, no article
            if not suggested_word:
                raise ValueError
            suggestion["word"] = suggested_word
            auth.check_fields(suggestion.values())
            auth.succeeded("suggest")

            if suggested_word.lower() in excluded_norm:     # FUNK-84: stored words compared the same way
                _ai_log_entry("suggest", model, user_msg, f"REJECTED #{attempt+1}: {suggested_word}", "rejected", cost_usd=cost, **_attribution(bound, "openrouter"))
                corrections.append(f"NICHT „{suggested_word}“: das ist verboten. Schlage ein anderes Wort vor.")
                continue  # auto-retry
            if not _fits_letter(suggested_word, letter):
                wrong_letter += 1
                _ai_log_entry("suggest", model, user_msg, f"REJECTED #{attempt+1}: {suggested_word} (Buchstabe {letter})", "rejected", cost_usd=cost, **_attribution(bound, "openrouter"))
                first = (suggested_word.strip()[:1] or "?").upper()
                corrections.append(f"NICHT „{suggested_word}“: es enthält kein ß." if letter == "ß" else
                                   f"NICHT „{suggested_word}“: es beginnt mit {first}, nicht mit {letter}.")
                continue  # auto-retry

            _ai_log_entry("suggest", model, user_msg, f"OK: {suggested_word} (attempt {attempt+1})", "ok", cost_usd=cost, **_attribution(bound, "openrouter"))
            # FUNK-83: both descriptions as short English (unchanged if they already are); kept if that fails
            loop = asyncio.get_running_loop()
            for field, what in (("sound_description", "sound"), ("image_description", "picture")):
                if isinstance(suggestion.get(field), str) and suggestion[field].strip():
                    en = await loop.run_in_executor(None, _to_english, suggestion[field], what, bound)
                    if en:
                        suggestion[field] = en
            auth.check_fields(suggestion.values())
            with ai_accounts.provider_commit(*suggestion.values()):
                return web.json_response(suggestion)

        except Exception as e:
            msg, code, kind = _provider_error("openrouter", e)
            if kind == Failure.INVALID_RESPONSE and auth is not None:
                ai_accounts.refused(auth, "suggest", kind)
            _ai_log_entry("suggest", model, user_msg, msg, "error", error_kind=kind, cost_usd=cost, **_attribution(bound, "openrouter"))
            return web.json_response({"error": msg, "error_code": code, "error_detail": msg, "error_kind": kind}, status=502)

    # All 3 attempts returned excluded words or words for another letter: say so instead of showing one
    _ai_log_entry("suggest", model, user_msg, None, "error", **_attribution(bound, "openrouter"))
    if wrong_letter:
        return web.json_response({
            "error": f"Die KI fand nach 3 Versuchen kein passendes Wort mit {letter}. Nochmal versuchen oder selbst eintippen.",
        })
    return web.json_response({
        "error": f"KI konnte nach 3 Versuchen kein neues Wort für {letter} finden. Evtl. zu viele ausgeschlossene Wörter.",
    })


# FUNK-152. Build all page data under the account lock. Network calls run
# outside it on worker threads, using a single bound credential per check.
def _account_snapshot():
    with ai_accounts.transaction(snapshot=True):
        tracks = _get_active_track_order()
        voices = sum(1 for t in tracks if t["enabled"] and t["kind"] != "FX")
        month = _cost_day()[:7]
        months = {month, _month_before(month)}
        flash = "flash" in _voice_profile("de")["model"]
        with _costs_lock:
            days = [d for date, d in _costs["days"].items() if date[:7] in months]
            items = aireach.unit_costs(days, flash)
        # Keep the pre-projection costs separate from reach fields.
        signature = (voices, tuple((v["unit"], v["sample"], v["basis"]) for v in items.values()))
        if ai_accounts.reach_signature is not None and ai_accounts.reach_signature != signature:
            ai_accounts.changed()
        ai_accounts.reach_signature = signature
        return aireach.snapshot(ai_accounts, items, voices)


def _or_metadata(auth, path):
    import urllib.request
    req = urllib.request.Request("https://openrouter.ai/api/v1/" + path)
    with auth.open(req, timeout=8) as response:
        return _provider_object(_provider_object(json.load(response)).get("data"))


def _subscription(auth):
    data = _eleven_get("/v1/user/subscription", auth, timeout=8)
    used, limit = data.get("character_count"), data.get("character_limit")
    if not all(type(v) is int and 0 <= v < 10**15 for v in (used, limit)):
        raise ValueError
    extension = data.get("max_credit_limit_extension", 0)
    if extension != "unlimited" and (type(extension) is not int or extension < 0):
        raise ValueError
    reset = data.get("next_character_count_reset_unix")
    tier = data.get("tier")
    # Only public plan names, never account identifiers or key previews.
    tiers = ("free", "starter", "creator", "pro", "scale", "business", "enterprise", "growing_business")
    return dict(identity=dict(tier=tier if tier in tiers else None),
                quota=dict(used=used, limit=limit, remaining=max(0, limit - used), overage=extension != 0,
                           resets_at=reset if type(reset) is int and 0 < reset < 10**11 else None))


def _management_matches(management, key):
    """Keep both private identities local. Personal keys have no shared owner ID."""
    org = key.get("organization_id")
    if not isinstance(org, str) or not org.strip():
        return False
    other = _or_metadata(management, "key")
    if other.get("is_management_key") is not True or other.get("organization_id") != org:
        return False
    workspace = key.get("workspace_id")
    if workspace is not None and (not isinstance(workspace, str) or not workspace.strip()):
        return False
    return workspace == other.get("workspace_id")


def _free_check(auth, management, steps, details, *, check=None):
    if auth.provider == "elevenlabs":
        details.update(_subscription(auth))
        steps.append(dict(label="Tarif und Kontingent", state="ok", free=True))
        return
    try:
        key = _or_metadata(auth, "key")
    except aiaccounts.ProviderError as exc:
        if exc.code != 404:
            raise
        key = _or_metadata(auth, "auth/key")
    view = _openrouter_view(key)
    if key.get("is_management_key") is True:
        raise aiaccounts.AccountRefusal(422, "key_rejected", "Bitte verwende hier einen API-Schlüssel für Anfragen.")
    if not any(k in key for k in ("limit", "limit_remaining", "usage", "usage_daily")):
        raise ValueError
    budget = key.get("effective_budget")
    remaining = _cost_num(budget.get("remaining_usd")) if isinstance(budget, dict) else None
    if isinstance(budget, dict) and budget.get("remaining_usd") is not None and remaining is None:
        raise ValueError
    kind = "org" if key.get("organization_id") else "personal" if "organization_id" in key else None
    details["usage"] = {k: view[k] for k in ("credits_total", "today", "week", "month", "credits_used")}
    details.update(identity=dict(kind=kind), limit=dict(state=view["limit_state"], usd=key.get("limit"),
                   remaining=0 if key.get("limit") == 0 else key.get("limit_remaining"),
                   reset=view["limit_reset"], budget=remaining))
    steps.append(dict(label="API-Schlüssel", state="ok", free=True))
    if check is not None:
        with ai_accounts.transaction():
            check.phase = "credits"
            for origin, progress_id in check.progress:
                _test_step(auth.account_id, progress_id, "credits", origin)
        # Keep the private identity local to the owner until all participants
        # have joined. It never enters the future, snapshot or receipt.
        return key
    balance = _balance(auth, management, key)
    if _invalid_inference(balance):
        raise aiaccounts.AccountRefusal(422, "key_rejected", balance["warning"])
    if management and balance.get("warning"):
        raise aiaccounts.AccountRefusal(422, "management", _proposal_error(balance))
    details["balance"] = balance


def _proposal_error(balance, installed=None):
    reason = balance["warning"]
    if balance.get("code") == 403:
        reason = "Guthaben unbekannt. Dem neuen Verwaltungsschlüssel fehlt die Berechtigung für diese Abfrage."
    elif balance.get("code") == 401:
        reason = "Guthaben unbekannt. OpenRouter hat den neuen Verwaltungsschlüssel abgelehnt."
    return (reason + " Der Schlüssel wurde nicht gespeichert."
            + (" Der bisherige bleibt erhalten." if installed else ""))


def _invalid_inference(balance):
    return (balance.get("role") == "inference" and balance.get("code") == 401
            and balance.get("failure") == Failure.KEY_INVALID)


def _balance(auth, management, key):
    role = "management" if management else "inference"
    code, failure = None, Failure.VALIDATION
    warning = "Guthaben unbekannt. Für dieses Konto braucht OpenRouter einen Verwaltungsschlüssel."
    try:
        if management and not _management_matches(management, key):
            warning = "Guthaben unbekannt. Der API-Schlüssel lässt sich diesem Verwaltungsschlüssel nicht eindeutig zuordnen."
        else:
            data = _or_metadata(management or auth, "credits")
            _validate_openrouter_accounting(data)
            purchased, used = data.get("total_credits"), data.get("total_usage")
            if purchased is None or used is None:
                raise ValueError
            grants = Decimal(0)
            if "grant_credits" in data or "grant_usage" in data:
                if "grant_credits" not in data or "grant_usage" not in data:
                    raise ValueError
                grants = Decimal(str(data["grant_credits"])) - Decimal(str(data["grant_usage"]))
            balance = float(Decimal(str(purchased)) - Decimal(str(used)) + grants)
            if not math.isfinite(balance):
                raise ValueError
            return dict(state="ok", usd=max(0, balance), purchased=purchased, used=used, grants=float(grants))
    except Exception as exc:
        _, code, failure = _provider_error(auth.provider, exc)
        if code in (401, 403):
            if management:
                warning = "Guthaben unbekannt. Verwaltungsschlüssel abgelaufen – ersetzen oder entfernen."
        else:
            warning = "Guthaben unbekannt. Der Kontostand konnte nicht abgerufen werden."
    result = dict(state="unknown", usd=None, warning=warning, role=role, code=code, failure=failure)
    if _invalid_inference(result):
        result["warning"] = aireach.error_text(failure, None, auth.account_id.startswith("env-"))
    return result


def _mini_call(auth, kind, profile, step):
    import urllib.request
    if kind == "chat":
        body = {"model": TRANSLATE_MODEL, "max_tokens": 16,
                "messages": [{"role": "user", "content": "Antworte nur mit: ok"}]}
        req = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions", data=json.dumps(body).encode())
        with auth.open(req, timeout=20, action="translate") as response:
            cost, content = _generation(response)
            step["amount"] = cost
            if not content or not content.strip():
                raise ValueError
            auth.checked(content)
        auth.succeeded("translate")
        return
    if kind == "tts":
        req = _tts_request("Hallo.", profile)
    else:
        req = urllib.request.Request("https://api.elevenlabs.io/v1/sound-generation",
                                     data=json.dumps(dict(text="A soft pop", duration_seconds=.5)).encode())
    with auth.open(req, timeout=30, limit=aiaccounts.AUDIO_LIMIT, action=kind) as response:
        step["amount"] = _el_units(response, None)
        auth.audio(response)  # validate and discard, never play or store
    auth.succeeded(kind)


def _test_step(ident, progress_id, step, origin=None):
    sse_broadcast("ai_test_step", {"origin": ai_accounts.origin if origin is None else origin, "id": ident,
                                   "progress_id": progress_id, "step": step})


def _paid_check(auth, details, steps, progress_id):
    router = auth.provider == "openrouter"
    profile = _voice_profile("de")
    calls = [("chat", "Kurze Textantwort")] if router else [("tts", "Deutsche Stimme · Hallo."), ("sfx", "Geräusch · 0,5 s")]
    charges = []
    skip = "error" in details and steps[0].get("failure") != Failure.PERMISSION
    for kind, label in calls:
        if skip:
            steps.append(dict(kind=kind, label=label, state="skip", note="Übersprungen"))
            continue
        _test_step(auth.account_id, progress_id, kind)
        step = dict(kind=kind, label=label, state="ok")
        steps.append(step)
        try:
            _mini_call(auth.next_call(), kind, profile, step)
        except Exception as exc:
            message, code, failure = _provider_error(auth.provider, exc)
            if failure == Failure.KEY_INVALID:
                message = aireach.error_text(failure, kind, auth.account_id.startswith("env-"))
            step.update(state="fail", note=message, failure=failure)
            skip = failure not in (Failure.PERMISSION, Failure.PAYMENT, Failure.VOICE) and code != 404
        if "amount" in step:
            charges.append(step)
    amount = sum(Decimal(str(s["amount"] or 0)) for s in charges)
    for step in charges:
        if isinstance(step["amount"], Decimal):
            step["amount"] = float(step["amount"])
    basis = "provider"
    if any(s["amount"] is None for s in charges):
        if router:
            amount, basis = None, "unknown"
        else:
            # Account counters can include other callers. Estimate only the
            # steps with missing headers, never infer a charge from a delta.
            estimates = {"tts": 3 if "flash" in profile["model"] else 6, "sfx": 10}
            for step in charges:
                if step["amount"] is None:
                    step["estimate"] = estimates[step["kind"]]
                    amount += step["estimate"]
            basis = "estimate"
    if basis == "provider" and any("amount" not in step and step.get("kind") and
                                  step.get("failure") in (Failure.NETWORK, Failure.INVALID_RESPONSE) for step in steps):
        amount, basis = (amount, "minimum") if amount else (None, "unknown")
    return dict(amount=float(amount) if amount is not None else None, unit="USD" if router else "Credits", basis=basis)


def _measure(check):
    auth = check.auth
    steps, details = [], {}
    key = None
    try:
        key = _free_check(auth, check.management, steps, details, check=check)
    except Exception as exc:
        message, code, failure = _provider_error(auth.provider, exc)
        if isinstance(exc, aiaccounts.AccountRefusal):
            message, code, failure = exc.args[0], exc.status, Failure.VALIDATION
        if code == 401 and failure == Failure.KEY_INVALID:
            details["invalid"] = True
            message = aireach.error_text(failure, None, auth.account_id.startswith("env-"))
        details.update(error=message, code=code, failure=failure)
        steps.append(dict(label="Konto prüfen", state="fail", note=message, failure=failure))
        if auth.provider == "openrouter":
            steps.append(dict(label="Kontoguthaben", state="skip", note="Übersprungen"))
    if key is not None:
        with ai_accounts.transaction():
            proposal = check.proposal
        balance = _balance(auth, proposal or check.management, key)
        if proposal and balance.get("warning"):
            # A rejected proposal is not evidence against the installed key.
            check.rejection = _proposal_error(balance, check.management)
            balance = _balance(auth, check.management, key)
        with ai_accounts.transaction():
            if proposal is not None or not check.proposal or _invalid_inference(balance):
                return _commit_check(check, details, steps, balance)
            # A late proposal needs its own /credits check. Membership
            # alone says nothing about permission to read the balance.
            proposal = check.proposal
        proposed = _balance(auth, proposal, key)
        if proposed.get("warning"):
            check.rejection = _proposal_error(proposed, check.management)
        else:
            balance = proposed
    else:
        balance = None
    with ai_accounts.transaction():
        return _commit_check(check, details, steps, balance)


def _commit_check(check, details, steps, balance):
    """The revision pair lets a joiner distinguish this commit from unrelated writes."""
    if balance is not None:
        details["balance"] = balance
        if _invalid_inference(balance):
            details.update(invalid=True, error=balance["warning"], code=401, failure=Failure.KEY_INVALID)
            steps.append(dict(label="Kontoguthaben", state="fail", free=True,
                              failure=Failure.KEY_INVALID, note=balance["warning"]))
        elif balance.get("warning"):
            steps.append(dict(label="Guthaben unbekannt", state="warn", free=True, note=balance["warning"]))
        else:
            steps.append(dict(label="Kontoguthaben", state="ok", free=True))
    details["at"] = int(time.time())
    before = ai_accounts.rev
    ai_accounts.finish_measurement(check, details)
    check.auth.state.checking = check.follow
    return before, ai_accounts.rev, details, steps


def _shared_check(auth, check, owner):
    if owner:
        try:
            if check.previous:
                check.previous.result()
                with ai_accounts.transaction():
                    ai_accounts.start_check(check, auth)
            check.done.set_result(_measure(check))
        except BaseException as exc:
            with ai_accounts.transaction():
                if auth.state.checking is check:
                    auth.state.checking = check.follow
            check.done.set_exception(exc)
    return check.done.result()


def _check_account(ident, paid, rev, *, activating=None, generation=None, force=False, progress_id=None):
    with ai_accounts.transaction(rev, document=not paid and activating is None):
        if generation is not None:
            current = ai_accounts.states.get(ident)
            if not current or current.generation != generation or not current.stale:
                return
        joined = ai_accounts.begin_check(ident, paid, progress_id=progress_id,
                                         force=force or activating is not None or generation is not None)
        if not joined:
            return _account_snapshot()
        account_name = ai_accounts.display_name(ident)
        if paid:
            _test_step(ident, progress_id, "check")
            if joined[1].phase == "credits":
                _test_step(ident, progress_id, "credits")
    auth = joined[0]
    before, after, details, free_steps = _shared_check(*joined)
    with ai_accounts.transaction():
        if activating is not None:
            if rev != before or ai_accounts.rev != after:
                raise aiaccounts.AccountRefusal(409, "stale", "Bitte prüfe den neuen Stand.")
            return _activate_checked(ident, activating)
        if not paid:
            return _account_snapshot()
        if ai_accounts.states.get(ident) is not auth.state:
            raise aiaccounts.AccountUnavailable

    steps = list(free_steps)
    cost = _paid_check(auth, details, steps, progress_id)
    failure = next((s["failure"] for s in steps if s["state"] == "fail"), None)
    ok = failure is None
    receipt = dict(receipt_id=uuid.uuid4().hex, ok=ok, steps=steps, cost=cost, at=int(time.time()))
    _ai_log_entry("test", _PROVIDER_NAMES[auth.provider], "Kontotest", "Test abgeschlossen.",
                  "ok" if ok else "error", cost_usd=cost["amount"] if cost["unit"] == "USD" else None,
                  error_kind=failure, test_cost=cost, account_id=ident, account_name=account_name)
    with ai_accounts.transaction():
        if not ai_accounts.finish_receipt(auth, receipt):
            return dict(error_code="account_gone", error="Das Konto wurde entfernt oder geändert.", receipt=receipt)
        try:
            snapshot = _account_snapshot()
        except OSError:
            # Expiring trash can require a vault write. A subsequent storage
            # failure must never classify an already billed test as unpaid.
            return dict(error_code="snapshot_unavailable", error="Der Kontostand konnte nicht geladen werden.",
                        receipt=receipt)
        return dict(receipt, snapshot=snapshot)


def _save_checked_account(ident, body):
    with ai_accounts.edit_transaction(ident, body):
        rev = ai_accounts.doc_rev  # purge() may have removed expired trash
        auth, management = ai_accounts.candidate(ident, body)
        if ident and "mgmt_key" in body and body["mgmt_key"] is None:
            ai_accounts.save_candidate(ident, body, None)
            return _account_snapshot()
        joined = ai_accounts.begin_check(ident, False, force=True, proposal=management) if ident and management else None
    if joined:
        _, _, details, _ = _shared_check(*joined)
        check = joined[1]
        if "error" in details:
            rejected = details.get("code") in (400, 401, 403, 422)
            raise aiaccounts.AccountRefusal(422 if rejected else 502, "key_rejected" if rejected else "provider",
                                            "Guthaben unbekannt. " + details["error"])
        if check.proposal is not management:
            raise aiaccounts.AccountRefusal(409, "stale", "Bitte prüfe den neuen Stand.")
        if check.rejection:
            raise aiaccounts.AccountRefusal(422, "management", check.rejection)
    else:
        # New API credentials have no installed account to join yet.
        details = {}
        try:
            _free_check(auth, management, [], details)
        except aiaccounts.AccountRefusal:
            raise
        except Exception as exc:
            message, code, _ = _provider_error(auth.provider, exc)
            if management:
                message = "Guthaben unbekannt. " + message
            if code in (400, 401, 403, 422):
                raise aiaccounts.AccountRefusal(422, "key_rejected", message) from None
            raise aiaccounts.AccountRefusal(502, "provider", message) from None
        details["at"] = int(time.time())
    if (aireach.quota_exhausted(details.get("quota", {})) or details.get("balance", {}).get("usd") == 0
            or details.get("limit", {}).get("remaining") == 0 or details.get("limit", {}).get("budget") == 0):
        if body.get("accept_unready") is not True:
            raise aiaccounts.AccountRefusal(409, "needs_confirm",
                                            "Der Schlüssel stimmt, aber das Konto kann gerade nichts bezahlen.")
    with ai_accounts.edit_transaction(ident, dict(body, rev=rev)):
        saved = ai_accounts.save_candidate(ident, body, details)
        return dict(_account_snapshot(), created=saved) if not ident else _account_snapshot()


def _activate_checked(ident, body, *, require_fresh=False):
    """The check, selection, audit and returned snapshot share one transaction."""
    for group in _account_snapshot()["providers"].values():
        for a in group["accounts"]:
            if a["id"] != ident:
                continue
            if not a["available"]:
                raise aiaccounts.AccountUnavailable
            if require_fresh and (ai_accounts.states[ident].checking or not a["measured_at"] or a["stale"] or a["check_error"]
                                  or a["health"]["state"] == "unknown"
                                  or not (a["quota"] or a["balance"].get("usd") is not None)):
                return None
            if group["active"] != ident:
                if a["health"]["tone"] == "err" and body.get("confirm_unready") is not True:
                    raise aiaccounts.AccountRefusal(409, "needs_confirm", a["health"]["text"])
                ai_accounts.activate(ident)
            return dict(_account_snapshot(), was=group["active"])
    raise KeyError


def _change_account(action, ident, body):
    if action in ("add", "replace"):
        return _save_checked_account(ident, body)
    if action in ("refresh", "test"):
        progress_id = body.get("progress_id")
        if action == "test" and (not isinstance(progress_id, str) or not re.fullmatch("[0-9a-f]{20}", progress_id)
                                 or progress_id == body.get("op")):
            progress_id = uuid.uuid4().hex[:20]
        return _check_account(ident, action == "test", body["rev"],
                              progress_id=progress_id if action == "test" else None)
    if action != "activate":
        with ai_accounts.edit_transaction(ident, body):
            ai_accounts.edit(action, ident, body)
            return _account_snapshot()
    with ai_accounts.transaction(body["rev"], write=True):
        activated = _activate_checked(ident, body, require_fresh=True)
        if activated is not None:
            return activated
    return _check_account(ident, False, body["rev"], activating=body)


_RECHECK_DELAY = 5
_RECHECK_INTERVAL = 30


async def _recheck_balances(app):
    """Debounce per account, with no pending callbacks surviving app shutdown."""
    loop = asyncio.get_running_loop()
    store = ai_accounts
    store.boot_id = uuid.uuid4().hex
    timers, last = {}, {}
    running = set()

    async def refresh(ident, generation):
        try:
            await asyncio.to_thread(_check_account, ident, False, None, generation=generation)
        except (aiaccounts.AccountUnavailable, KeyError, PermissionError):
            pass  # removed while waiting

    def fire(ident, generation):
        timers.pop(ident, None)
        last[ident] = loop.time()
        task = asyncio.create_task(refresh(ident, generation))
        running.add(task)
        task.add_done_callback(running.discard)

    def schedule(ident, generation):
        if store.on_paid is not enqueue:
            return
        if ident in timers:
            timers.pop(ident).cancel()
        deadline = max(loop.time() + _RECHECK_DELAY, last.get(ident, -_RECHECK_INTERVAL) + _RECHECK_INTERVAL)
        timers[ident] = loop.call_at(deadline, fire, ident, generation)

    def enqueue(ident, generation):
        loop.call_soon_threadsafe(schedule, ident, generation)

    store.on_paid = enqueue
    yield
    if store.on_paid is enqueue:
        store.on_paid = None
    for handle in timers.values():
        handle.cancel()
    if running:
        await asyncio.gather(*running, return_exceptions=True)


_ACCOUNT_OPS = web.AppKey("ai_account_operations", dict)


def _account_request(action, ident, body, origin):
    with ai_accounts.page(origin):
        return _change_account(action, ident, body)


async def api_accounts(request, action):
    ident = request.match_info.get("account_id")
    try:
        if action == "read":
            payload = await asyncio.to_thread(_account_snapshot)
        elif action == "receipt":
            op = request.match_info["op"]
            cached = request.app[_ACCOUNT_OPS].get(op)
            if not cached or cached[0] != ident:
                raise aiaccounts.AccountRefusal(404, "not_found", "Für diesen Test liegt kein Ergebnis vor.")
            if cached[1] is None:
                raise aiaccounts.AccountRefusal(404, "not_run", "Kein Test gelaufen, nichts berechnet.")
            try:
                original = await asyncio.shield(cached[1])
            except (aiaccounts.AccountUnavailable, aiaccounts.AccountRefusal, KeyError, PermissionError):
                # Before dispatch. Once a paid step starts its errors go into a receipt.
                raise aiaccounts.AccountRefusal(404, "not_run", "Kein Test gelaufen, nichts berechnet.") from None
            payload = {"receipt": original.get("receipt") or {k: v for k, v in original.items() if k != "snapshot"}}
        else:
            body = await _json_object(request) if request.can_read_body else {}
            if type(body.get("rev")) is not int:
                raise _BadRequest("missing revision")
            op = body.get("op")
            if action in ("test", "add", "replace") and not (isinstance(op, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", op)):
                raise _BadRequest("missing operation id")
            if action == "test":
                if body.get("boot_id") != ai_accounts.boot_id:
                    raise aiaccounts.AccountRefusal(409, "boot", "Der Server wurde neu gestartet. Bitte prüfe den Stand.")
                # Retries in this boot share the original transaction even
                # after a disconnect. Never redispatch an uncertain result.
                ops = request.app[_ACCOUNT_OPS]
                if op in ops and ops[op][0] != ident:
                    raise aiaccounts.AccountRefusal(409, "op", "Dieser Test gehört zu einem anderen Konto.")
                if op in ops and body["rev"] not in (ops[op][2], ai_accounts.rev):
                    raise aiaccounts.AccountRefusal(409, "stale", "Bitte prüfe den neuen Stand.")
                if op not in ops:
                    task = asyncio.create_task(asyncio.to_thread(_account_request, action, ident, body, _origin(request)))
                    ops[op] = (ident, task, body["rev"])
                    def settled(done):
                        if done.cancelled():
                            return
                        if isinstance(done.exception(), (aiaccounts.AccountUnavailable, PermissionError)):
                            ops[op] = (ident, None, body["rev"])
                        elif isinstance(done.exception(), (aiaccounts.AccountRefusal, KeyError)):
                            ops.pop(op, None)
                    task.add_done_callback(settled)
                if ops[op][1] is None:
                    raise aiaccounts.AccountRefusal(409, "not_run", "Kein Test gelaufen, nichts berechnet.")
                payload = await asyncio.shield(ops[op][1])
            else:
                payload = await asyncio.to_thread(_account_request, action, ident, body, _origin(request))
        if payload.get("error_code") in ("account_gone", "snapshot_unavailable"):
            status = 409
        else:
            status = 201 if action == "add" else 200
    except aiaccounts.AccountRefusal as exc:
        status, payload = exc.status, dict(error=exc.args[0], error_code=exc.code)
    except _BadRequest:
        status, payload = 400, dict(error=_BAD_REQUEST)
    except (aiaccounts.AccountUnavailable, KeyError):
        status, payload = 409, dict(error="Dieses Konto ist nicht mehr verfügbar.", error_code="account_gone")
    except PermissionError:
        status, payload = 503, dict(error="Der Tresor ist gesperrt. Bitte prüfe die Einrichtung am Host.", error_code="locked")
    except (ValueError, TypeError, RecursionError, LookupError):
        status, payload = 422, dict(error="Bitte prüfe den Kontonamen und das Format des Schlüssels.", error_code="invalid")
    except OSError:
        status, payload = 500, dict(error="Der Tresor konnte nicht sicher gespeichert werden. Bitte lade die Konten neu.")
    return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})


def _account_routes(app):
    app[_ACCOUNT_OPS] = {}
    app.cleanup_ctx.append(_recheck_balances)
    ai_accounts.on_change = lambda rev: sse_broadcast("ai_accounts", {
        "rev": rev, "boot_id": ai_accounts.boot_id, "origin": ai_accounts.origin})
    for method, suffix, action in (
        ("GET", "", "read"), ("POST", "", "add"), ("POST", "/names", "names"),
        ("PATCH", "/{account_id}", "rename"), ("PUT", "/{account_id}/key", "replace"),
        ("DELETE", "/{account_id}", "delete"), ("POST", "/{account_id}/restore", "restore"),
        ("POST", "/{account_id}/activate", "activate"), ("POST", "/{account_id}/refresh", "refresh"),
        ("POST", "/{account_id}/test", "test"),
        ("GET", "/{account_id}/receipts/{op}", "receipt"),
    ):
        app.router.add_route(method, "/api/ai-accounts" + suffix, functools.partial(api_accounts, action=action))


def _integration_view(provider, group):
    a = next((a for a in group["accounts"] if a["id"] == group["active"]), None)
    if not a:
        return {"status": "not_configured", "error": _no_key(_PROVIDER_NAMES[provider])}
    if a["check_error"] and a["check_error"] != a["balance"].get("warning"):
        return {"status": "error", "error": a["check_error"]}
    if a["invalid"]:
        return {"status": "error", "error": a["health"]["text"]}
    if provider == "openrouter" and a["usage"]:
        limit = a["limit"]
        total, remaining = limit.get("usd"), limit.get("remaining")
        low = total and remaining is not None and remaining < total * .1
        return dict(a["usage"], status="warning" if low else "ok", limit_state=limit["state"],
                    credits_limit=total, credits_remaining=remaining, limit_reset=limit.get("reset"))
    if a["quota"]:
        q = a["quota"]
        return dict(status="warning" if q["remaining"] < q["limit"] * .05 else "ok",
                    tier=a["identity"].get("tier") or "unknown", characters_used=q["used"],
                    characters_limit=q["limit"], characters_remaining=q["remaining"], next_reset=q["resets_at"])
    return {"status": "unknown"}


async def api_integrations_status(request):
    """Older pages request a free refresh. Publish only the current active snapshot."""
    async def refresh(ident):
        try:
            await asyncio.to_thread(_check_account, ident, False, None, force=True)
        except (aiaccounts.AccountUnavailable, KeyError, PermissionError):
            pass  # The final snapshot resolves concurrent selection changes.

    await asyncio.gather(*(refresh(ident) for ident in ai_accounts.bind().values() if ident))
    snap = await asyncio.to_thread(_account_snapshot)
    return web.json_response({p: _integration_view(p, group) for p, group in snap["providers"].items()},
                             headers={"Cache-Control": "no-store"})


def _num(v):
    return float(v) if type(v) in (int, float) and math.isfinite(v) else None


def _validate_openrouter_accounting(data):
    # /key and /credits are display data. Leave gaps unknown and never reconcile periods or BYOK.
    _provider_object(data)
    if data.get("limit_reset") not in (None, "daily", "weekly", "monthly"):
        raise ValueError
    for field in ("usage", "usage_daily", "usage_weekly", "usage_monthly",
                  "byok_usage", "byok_usage_daily", "byok_usage_weekly", "byok_usage_monthly",
                  "total_credits", "total_usage", "grant_credits", "grant_usage"):
        if field in data and _cost_num(data[field]) is None:
            raise ValueError
    for field in ("limit", "limit_remaining"):
        if data.get(field) is not None and _cost_num(data[field]) is None:
            raise ValueError
    limit, remaining = data.get("limit"), data.get("limit_remaining")
    if limit is not None and remaining is not None and remaining > limit + .0001:
        raise ValueError


def _openrouter_view(data):
    _validate_openrouter_accounting(data)
    limit, remaining = data.get("limit"), data.get("limit_remaining")
    used = None
    status = "ok"
    if limit is not None and remaining is not None:
        used = max(0, limit - remaining)
        if limit > 0 and remaining / limit < 0.10:
            status = "warning"

    def r4(value):
        return round(value, 4) if value is not None else None

    state = "unknown" if "limit" not in data else "unlimited" if limit is None else "limited"
    return {"status": status, "limit_state": state, "credits_total": r4(data.get("usage")),
            "today": r4(data.get("usage_daily")), "week": r4(data.get("usage_weekly")),
            "month": r4(data.get("usage_monthly")), "limit_reset": data.get("limit_reset"),
            "credits_limit": r4(limit), "credits_remaining": r4(remaining), "credits_used": r4(used)}


BLACKLIST_MAX = 1000         # words of a letter


def _blacklist_words(letter):
    words = (settings.get("blacklist") or {}).get(letter)
    return [w for w in words if isinstance(w, str)] if isinstance(words, list) else []


async def api_get_blacklist(request):
    """Get blacklisted words for a letter."""
    return web.json_response(_blacklist_words(keymap.norm_letter(request.match_info["letter"])))


async def api_put_blacklist(request):
    """Reject a word of a letter ({"add": word}) or allow it again ({"remove": word}); only this word changes, so two
    open pages do not lose each other's (FUNK-124). {"words": [...]}: the whole list (a page from before that)."""
    letter = keymap.norm_letter(request.match_info["letter"])
    try:
        data = await request.json()
    except ValueError:
        data = None
    if letter not in keymap.LETTERS:
        return web.json_response({"error": "Unbekannter Buchstabe"}, status=404)
    if not isinstance(data, dict) or len(data.keys() & {"add", "remove", "words"}) != 1:
        return _bad_request("one of add, remove or words expected")
    if "words" in data:
        ok = isinstance(data["words"], list) and all(isinstance(w, str) for w in data["words"])
    else:
        ok = isinstance(data.get("add", ""), str) and isinstance(data.get("remove", ""), str)
        ok = ok and ("remove" in data or 0 < len(data["add"].strip()) and len(data["add"]) <= setbundle.WORD_MAX)
    op, if_op = data.get("op"), data.get("if_op")
    ok = ok and all(o is None or isinstance(o, str) and 6 <= len(o) <= 40 for o in (op, if_op)) and (if_op is None or "remove" in data)
    if not ok:
        return web.json_response({"error": "Abgelehnte Wörter: kein gültiges Wort"}, status=400)
    with _settings_write_lock:
        have = _blacklist_words(letter)
        if (letter, op) in _blacklist_ops:                  # asked again after a lost answer: not done again
            return web.json_response({"ok": True, "words": have})
        if "words" in data:
            words = data["words"]
        elif "add" in data:
            words = have if data["add"] in have else have + [data["add"]]
        elif if_op is not None and _blacklist_by.get((letter, data["remove"])) != if_op:
            words = have                                    # an undo: not its own rejection (any more)
        else:
            words = [w for w in have if w != data["remove"]]
        if len(words) > max(BLACKLIST_MAX, len(have)):
            return web.json_response({"error": f"Abgelehnte Wörter: höchstens {BLACKLIST_MAX} pro Buchstabe", "words": have}, status=400)

        def done():                 # the change stands, also if its save is uncertain
            for w in set(have) - set(words):
                _blacklist_by.pop((letter, w), None)
            if op is not None and "add" in data and words != have:
                _blacklist_by[letter, data["add"]] = op
            if op is not None:
                _blacklist_ops[letter, op] = True
                while len(_blacklist_ops) > BLACKLIST_OPS_KEEP:
                    _blacklist_ops.pop(next(iter(_blacklist_ops)))
        if words != have:
            with _saving("blacklist", after=done):
                settings["blacklist"] = {**(settings.get("blacklist") or {}), letter: words}
        else:
            done()
    return web.json_response({"ok": True, "words": words})


_blacklist_ops = {}         # (letter, op id) of the last requests that were done (FUNK-138)
BLACKLIST_OPS_KEEP = 200
_blacklist_by = {}          # (letter, word) → the op that rejected it: an undo takes back only its own


class _ArchiveError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status, self.msg = status, msg


def _archive_dir(file_type):
    return os.path.join(DATA_DIR, "archive", f"{file_type}s")


def _archive_one(file_type, filename):
    """Move one library file into the archive; returns the archive path (FUNK-73).

    A plain name only, never a symlink; the file is taken away atomically first, so a set
    import writing the name right after keeps its new file; an archived file is never
    overwritten: an older one of that name steps aside ("x~1.mp3", FUNK-134). So a plain name in the archive
    is the last file that had it in the library: the one a set or a kept state means, if any does
    (a generated or uploaded file never gets a name that one of them refers to). Raises _ArchiveError(status, message).
    """
    import stat
    if not isinstance(filename, str) or not _MEDIA_NAME.fullmatch(filename) or filename.startswith("."):
        raise _ArchiveError(400, "Ungültiger Dateiname")
    archive_dir = _archive_dir(file_type)
    os.makedirs(archive_dir, exist_ok=True)
    src = os.path.join(SOUNDS_DIR if file_type == "sound" else IMAGES_DIR, filename)
    try:
        st = os.lstat(src)
    except (OSError, ValueError):
        st = None
    if st is None or not stat.S_ISREG(st.st_mode):
        raise _ArchiveError(404, f"Datei nicht gefunden: {filename}")
    try:
        held = _staging(filename.rpartition(".")[2] or "bin")
        with _library_names_lock:               # FUNK-145: not between the loudness batch's last look and its replace
            os.rename(src, held)
    except FileNotFoundError:
        raise _ArchiveError(404, f"Datei nicht gefunden: {filename}")
    except OSError:
        raise _ArchiveError(507, "Archivieren fehlgeschlagen")
    stem, dot, ext = filename.rpartition(".")
    dst = None
    try:
        cand, foreign = os.path.join(archive_dir, filename), False
        for n in range(1, 1000):
            try:
                _publish_exact(held, cand)
                dst = cand
                break
            except FileExistsError:
                pass
            older = f"{stem}~{n}.{ext}" if dot and stem else f"{filename}~{n}"
            if os.path.lexists(os.path.join(os.path.dirname(src), older)):
                continue                                    # a library file's name (one that came back): not another file's
            aside = os.path.join(archive_dir, older)
            foreign = foreign or not stat.S_ISREG(os.lstat(cand).st_mode)
            if foreign:                                     # not one of ours has the name: it stays, and so does every other
                cand = aside
                continue
            try:
                _publish_exact(cand, aside)
            except FileExistsError:
                continue
            os.unlink(cand)
    except OSError:
        dst = None
    if dst is None:                                         # put it back where it was, if that name is still free
        try:
            _publish_exact(held, src)
        except OSError:
            raise _ArchiveError(507, "Archivieren fehlgeschlagen; die Datei liegt in /data/.staging")
        _remove_quiet(held)
        raise _ArchiveError(507, "Archivieren fehlgeschlagen")
    _remove_quiet(held)
    return dst


def _unarchive(file_type, filename, dst):
    """Undo _archive_one (best effort): the archived file back under its library name."""
    try:
        _publish_exact(dst, os.path.join(SOUNDS_DIR if file_type == "sound" else IMAGES_DIR, filename))
        os.unlink(dst)
    except OSError as e:
        print(f"[archive] could not restore {filename}: {e}", flush=True)


class _NotNow(_ArchiveError):
    """An undo that has to wait: 503, the page tries again."""


def _bring_back(files):
    """An undo names files as they were: one that was archived since comes back with it (FUNK-137). files: (type, name).
    It has its own name again: no other file was given that meanwhile (see _free_media_name)."""
    for file_type, name in files:
        if not name or os.path.lexists(os.path.join(SOUNDS_DIR if file_type == "sound" else IMAGES_DIR, name)):
            continue
        try:
            _restore_one(file_type, name)
            print(f"[archive] {name} brought back for an undo", flush=True)
        except _ArchiveError as e:
            if e.status not in (400, 404):          # it is there, and cannot come now
                raise _NotNow(503, e.msg) from e


def _patch_files(patch):
    return [("image", patch.get("image"))] + [("sound", t.get("file")) for t in patch.get("tracks", {}).values()]


def _archive_not_now(file_type):
    """Raises _ArchiveError while others write library files by their names."""
    if _committing:         # an import that fails takes the files away that it wrote; one that works needs those it found
        raise _ArchiveError(409, "Gerade wird ein Set importiert. Versuch es gleich nochmal.")
    if file_type == "sound" and _normalize_all_lock.locked():       # it writes over the files it read
        raise _ArchiveError(409, "Die Töne werden gerade angeglichen. Versuch es danach nochmal.")


ARCHIVE_NEW_S = 3600        # a file younger than this may be one that is not saved on a word or a key yet
ARCHIVE_LEFT_S = 600        # one that was in use until now may come back with a page's "Rückgängig"
PLAYING_S = 15
ARCHIVE_MANY_MAX = 1000     # its undo, with the names, stays below the 1 MiB a request may have
ARCHIVE_STEP = 20           # files between two looks at what is used (other requests are answered in between)


def _archive_stays(file_type):
    """Archiving many at once (FUNK-137): a function that says why a file stays ("" if it can go), as things are now.
    "used": a set or a key has it; "left": one, or a job, had it until a moment ago, or it is being played or was heard last;
    "job": a job that runs or waits for review;
    "state": an earlier state of a set that may be brought back; "import": a set that is being imported; "new": just
    added; "gone": not in the library. Raises _ArchiveError if it is not the time, or that cannot be told."""
    _archive_not_now(file_type)
    if _uploading:          # what that set needs is being looked up
        raise _ArchiveError(409, "Gerade wird ein Set importiert. Versuch es gleich nochmal.")
    if time.monotonic() - _pressed_at < PLAYING_S:
        raise _ArchiveError(409, "Gerade wird gespielt. Versuch es gleich nochmal.")
    if quiz_engine.active:  # its question keeps the files it began with
        raise _ArchiveError(409, "Gerade läuft ein Quiz. Versuch es danach nochmal.")
    _note_refs()
    used, jobs, kept = _referenced_names(), _open_job_names(), set_backups.names()
    if kept is None:
        raise _ArchiveError(409, "Die früheren Stände der Sets lassen sich gerade nicht ganz lesen. Einzeln archivieren geht.")
    plays = _referenced_names(list(_heard or ()), list(_sequences.values()))      # what "Nochmal" would play, and what plays
    plays = {os.path.basename(n) for n in plays}
    coming = _referenced_names(*[imp["set"] for imp in set_imports.values()]) if set_imports else set()
    folder, now = SOUNDS_DIR if file_type == "sound" else IMAGES_DIR, time.time()

    def why(name):
        for reason, names in (("used", used), ("left", _refs_left), ("left", plays), ("job", jobs), ("state", kept), ("import", coming)):
            if name in names:
                return reason
        try:
            age = now - os.lstat(os.path.join(folder, name)).st_mtime
        except (OSError, ValueError):
            return "gone"
        return "new" if age < ARCHIVE_NEW_S else ""
    return why


def _restore_name(file_type, filename):
    """The library name for an archived file: its own (as it is in the archive, see _archive_one), or a free one if
    that is taken: by a file, or by a running job."""
    stem, _, ext = filename.rpartition(".")
    folder, folders = (SOUNDS_DIR, SOUND_DIRS) if file_type == "sound" else (IMAGES_DIR, IMAGE_DIRS)
    taken = os.path.lexists(os.path.join(folder, filename)) or any(
        j.get("filename") == filename and j.get("status") in ("queued", "generating") for j in gen_jobs.values())
    if not taken and len(filename) <= MEDIA_NAME_MAX:
        return filename
    return _free_media_name(stem, ext, folders)


def _restore_one(file_type, filename, ino=None):
    """Put an archived file back into the library; returns its name there (FUNK-134). ino: only if it is that one.

    Never over another file and never through a link. It is published first and leaves the archive then: whatever
    fails in between, it is in one of the two places. Raises _ArchiveError(status, message).
    """
    import stat
    if not isinstance(filename, str) or not re.fullmatch(r"[^/\\\x00]{1,255}", filename) or filename.startswith("."):
        raise _ArchiveError(400, "Ungültiger Dateiname")
    if not filename.endswith(tuple("." + e for e in UPLOAD_EXTS[file_type])):
        raise _ArchiveError(400, f"So eine Datei kann nicht in die Bibliothek: {filename}")
    src = os.path.join(_archive_dir(file_type), filename)
    try:
        st = os.lstat(src)
    except (OSError, ValueError):
        st = None
    if st is None or not stat.S_ISREG(st.st_mode) or (ino is not None and str(st.st_ino) != ino):
        raise _ArchiveError(404, f"Im Archiv gibt es diese Datei nicht mehr: {filename}")
    _archive_not_now(file_type)
    folder = SOUNDS_DIR if file_type == "sound" else IMAGES_DIR
    name = None
    try:
        os.makedirs(folder, exist_ok=True)
        while name is None:
            name = _restore_name(file_type, filename)
            try:
                _publish_exact(src, os.path.join(folder, name))
            except FileExistsError:                         # written meanwhile: the next free name
                name = None
    except OSError as e:
        print(f"[archive] {filename} not brought back: {e}", flush=True)
        raise _ArchiveError(507, "Zurückholen fehlgeschlagen; die Datei ist noch im Archiv") from e
    try:
        if name != filename:            # what is remembered by name (thumbnail, AI original) is another file's: this one is newer
            os.utime(os.path.join(folder, name))
        os.unlink(src)
    except OSError as e:
        print(f"[archive] {filename} is back as {name} and still in the archive: {e}", flush=True)
    return name


# ── What uses which file (FUNK-78) ──────────────────────────────────────────
FILE_USES_MAX = 50          # per file: enough to show and to say who uses it


def _file_usage():
    """{"sounds": {name: [use]}, "images": {name: [use]}} from every set and key map. A use is
    {set_id, set, key, entry_id, word, kind} for a letter's entry (IMG, FX, DE, EN) or a digit
    (FX/DE/EN, BG), or {profile, key, kind: "KEY", word} for a key of a key map."""
    sounds, images = {}, {}

    def add(index, name, use):
        if isinstance(name, str) and name:
            uses = index.setdefault(name, [])
            if len(uses) < FILE_USES_MAX:
                uses.append(use)

    def tracks(e, base, legacy_kind):
        ts = e.get("tracks") if isinstance(e.get("tracks"), dict) else {}
        for kind, t in ts.items():
            if isinstance(t, dict):
                add(sounds, t.get("file"), {**base, "kind": kind})
        if e.get("sound") and not (isinstance(ts.get(legacy_kind), dict) and ts[legacy_kind].get("file")):
            add(sounds, e.get("sound"), {**base, "kind": legacy_kind})       # before multi-track

    for sid, s in (settings.get("sets") or {}).items():
        if not isinstance(s, dict):
            continue
        sname = s.get("name") if isinstance(s.get("name"), str) else sid
        for letter, cfg in (s.get("letters") or {}).items():
            for e in (cfg.get("entries") if isinstance(cfg, dict) else None) or []:
                if not isinstance(e, dict):
                    continue
                base = {"set_id": sid, "set": sname, "key": letter, "entry_id": e.get("id") or "",
                        "word": e.get("word") if isinstance(e.get("word"), str) else ""}
                add(images, e.get("image"), {**base, "kind": "IMG"})
                tracks(e, base, "FX")
        for digit, n in (s.get("numbers") or {}).items():
            if not isinstance(n, dict):
                continue
            base = {"set_id": sid, "set": sname, "key": digit, "entry_id": NUMBER_ENTRY_ID,
                    "word": n.get("word") if isinstance(n.get("word"), str) else ""}
            tracks(n, base, "DE")
            for b in n.get("backgrounds") or [] if isinstance(n.get("backgrounds"), list) else []:
                if isinstance(b, dict):
                    add(images, b.get("image"), {**base, "kind": "BG"})
    for pid, km in (settings.get("keymaps") or {}).items():
        for kid, a in (km.items() if isinstance(km, dict) else []):
            if isinstance(a, dict):
                use = {"profile": pid, "key": kid, "kind": "KEY", "word": a.get("word") if isinstance(a.get("word"), str) else ""}
                add(sounds, a.get("file"), use)
                add(images, a.get("image"), use)
    return {"sounds": sounds, "images": images}


async def api_file_usage(request):
    """What uses each sound and picture (FUNK-78): sets (letters, digits) and key maps."""
    return web.json_response(_file_usage())


def _use_label(u):
    kinds = {"IMG": "Bild", "BG": "Hintergrund", "FX": "Geräusch", "DE": "Stimme", "EN": "Englisch"}
    if u.get("kind") == "KEY":
        return f"Taste {u.get('key')}"
    return f"{u.get('key')} · {u.get('word') or '—'} ({kinds.get(u.get('kind'), u.get('kind'))})"


async def api_archive_file(request):
    """Move a sound or image to the archive folder; never one that a set or key map still uses (FUNK-78)."""
    try:
        data = await request.json()
    except ValueError:
        return _bad_request("body is not JSON")
    if not isinstance(data, dict):
        return _bad_request("type and filename expected")
    file_type = data.get("type")  # "sound" or "image"
    filename = data.get("filename", "")
    if not filename or file_type not in ("sound", "image"):
        return _bad_request("type and filename expected")
    if isinstance(filename, str) and filename in _referenced_names():
        # an entry, a digit or a key still points at it: archiving would leave it pointing at nothing
        uses = _file_usage()["sounds" if file_type == "sound" else "images"].get(filename, [])
        who = ", ".join(_use_label(u) for u in uses[:3]) + (" …" if len(uses) > 3 else "")
        return web.json_response({"error": "Wird noch benutzt" + (f": {who}" if who else "") + ". Erst dort entfernen.",
                                  "uses": uses}, status=409)
    try:
        dst = _archive_one(file_type, filename)
    except _ArchiveError as e:
        return web.json_response({"error": e.msg}, status=e.status)
    return web.json_response({"ok": True, "archived": filename, "to": dst})


def _file_type_of(data):
    return data.get("type") if data.get("type") in ("sound", "image") else None


def _archived_as(dst):
    try:
        ino = str(os.lstat(dst).st_ino)
    except OSError:         # gone again: nothing to undo
        ino = ""
    return {"name": os.path.basename(dst), "id": ino}


async def api_archive_many(request):
    """Archive every one of these files that nothing needs (FUNK-137). Body: {"type", "filenames", "dry"?}.

    Each file is looked at again right before it goes (see _archive_stays). Answers {"n": how many went, "archived":
    [{"file", "name", "id"}], "kept": {reason: how many}, "error": why some failed, or ""}; with dry nothing goes,
    n is how many would and "would" their names. name and id: the file in the archive, as /api/archive/restore/many
    takes them.
    """
    try:
        data = await _json_object(request)
    except ValueError as e:
        return _refused(e)
    file_type, names, dry = _file_type_of(data), data.get("filenames"), data.get("dry") is True
    if not file_type or not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        return _bad_request("type and filenames expected")
    names = list(dict.fromkeys(names))
    if len(names) > ARCHIVE_MANY_MAX:
        return web.json_response({"error": f"Höchstens {ARCHIVE_MANY_MAX} Dateien auf einmal"}, status=400)
    await asyncio.get_running_loop().run_in_executor(None, set_backups.names)      # read off the event loop; remembered
    n, archived, would, kept, error = 0, [], [], {}, ""
    for i, name in enumerate(names):
        if i % ARCHIVE_STEP == 0:
            if i:
                await asyncio.sleep(0)
            try:
                why = _archive_stays(file_type)
            except _ArchiveError as e:
                if not n:
                    return web.json_response({"error": e.msg}, status=e.status)
                error = e.msg
                kept["failed"] = kept.get("failed", 0) + len(names) - i
                break
        reason = why(name)
        if not reason and not dry:
            try:
                archived.append({"file": name, **_archived_as(_archive_one(file_type, name))})
            except _ArchiveError as e:
                reason = "gone" if e.status == 404 else "failed"
                if reason == "failed":
                    error = error or e.msg
                if e.status == 507:             # the disk: the others stay where they are
                    kept["failed"] = kept.get("failed", 0) + len(names) - i
                    break
        if reason:
            kept[reason] = kept.get(reason, 0) + 1
        else:
            n += 1
            if dry:
                would.append(name)
    if archived:
        print(f"[archive] {len(archived)} {file_type}s archived, stayed: {kept}", flush=True)
    return web.json_response({"ok": True, "n": n, "archived": archived, "kept": kept, "error": error, **({"would": would} if dry else {})})


async def api_restore_many(request):
    """Undo of api_archive_many: bring exactly these archived files back (FUNK-137).

    Body: {"type", "files": [{"name", "id", "file"?}]}, as that answered. Answers {"n", "renamed": how many have another name now,
    "failed": how many are not back, "error": why, or "", "rest": those of them that can be tried again}."""
    try:
        data = await _json_object(request)
    except ValueError as e:
        return _refused(e)
    file_type, files = _file_type_of(data), data.get("files")
    if (not file_type or not isinstance(files, list) or not files or len(files) > ARCHIVE_MANY_MAX
            or not all(isinstance(f, dict) and isinstance(f.get("name"), str) and isinstance(f.get("id"), str) for f in files)):
        return _bad_request("type and files expected")
    n, renamed, failed, gone, error, rest = 0, 0, 0, 0, "", []
    for i, f in enumerate(files):
        if i and i % ARCHIVE_STEP == 0:
            await asyncio.sleep(0)
        try:
            name = _restore_one(file_type, f["name"], f["id"])
        except _ArchiveError as e:
            error = error or e.msg
            if e.status in (409, 507):          # not now, or the disk: that is so for the others, too
                rest = files[i:]
                failed += len(rest)
                break
            failed += 1
            gone += e.status == 404
            continue
        n += 1
        renamed += name != f.get("file", f["name"])
    if gone == len(files):
        return web.json_response({"error": "Keine davon ist noch im Archiv"}, status=404)
    if not n:
        return web.json_response({"error": error}, status=409)
    print(f"[archive] {n} {file_type}s brought back, not: {failed}", flush=True)
    return web.json_response({"ok": True, "n": n, "renamed": renamed, "failed": failed, "error": error, "rest": rest})


async def api_restore_file(request):
    """Put an archived file back into the library. Body: {"type", "filename"}; answers the name it has there (FUNK-134)."""
    try:
        data = await _json_object(request)
    except ValueError as e:
        return _refused(e)
    file_type, filename = data.get("type"), data.get("filename")
    if file_type not in ("sound", "image") or not isinstance(filename, str):
        return _bad_request("type and filename expected")
    try:
        name = _restore_one(file_type, filename)
    except _ArchiveError as e:
        return web.json_response({"error": e.msg}, status=e.status)
    print(f"[archive] {filename} brought back as {name}", flush=True)
    return web.json_response({"ok": True, "file": name, "renamed": name != filename})


async def api_list_archive(request):
    """The archived files, the newest first, and when each was archived (Unix time)."""
    result = {"at": {}}
    for file_type in ("sound", "image"):
        at = {}
        try:
            with os.scandir(_archive_dir(file_type)) as entries:
                for e in entries:
                    if not e.name.startswith(".") and e.is_file(follow_symlinks=False):
                        at[e.name] = int(e.stat(follow_symlinks=False).st_ctime)      # moved here: its name is new, its content is not
        except FileNotFoundError:
            pass
        result[file_type + "s"] = sorted(at, key=lambda n: (-at[n], n))
        result["at"][file_type + "s"] = at
    return web.json_response(result)


async def serve_archive_file(request):
    """An archived file, to hear or see it before it is brought back (FUNK-134); nothing outside the archive."""
    kind = request.match_info["kind"]
    path = _safe_media(_archive_dir(kind[:-1]), request.match_info["filename"], kind[:-1]) if kind in ("sounds", "images") else None
    if not path:
        return web.Response(status=404)
    return web.FileResponse(path, headers={"Cache-Control": "no-cache"})      # the name may be another file's tomorrow


async def serve_ai_file(request):
    """Only public media below ai-generated. Metadata goes through its API."""
    relative = request.match_info["path"]
    folder, _, name = relative.rpartition("/")
    allowed = {"sounds": "sound", "voice-tests": "sound", "images-original": "image",
               "images-resized": "image", **{f"thumbs/{size}": "image" for size in THUMB_SIZES}}
    if folder not in allowed:
        return web.Response(status=404)
    root = os.path.join(AI_DIR, folder)
    if os.path.realpath(root) != os.path.join(os.path.realpath(AI_DIR), folder):
        return web.Response(status=404)
    path = _safe_media(root, name, allowed[folder])
    if not path:
        return web.Response(status=404)
    return web.FileResponse(path)


def _free_media_name(base, ext, folders):
    """base.ext, or base-2.ext …: a name no file in folders or in the archive has, no job was given
    since start and nothing in the settings refers to.

    A generated file never replaces another one: "Busse" and "Buße" share a slug
    since ß is spelled ss (FUNK-46), and the same word in two sets shares one too.
    Called with no await before the job is registered.
    """
    # a default base comes from a word: never a path, never hidden
    base = re.sub(r"[/\\\x00]+", "-", base).lstrip(".") or "file"
    kept = set_backups.names()                # FUNK-114: nor a set that may be brought back
    if kept is None:                          # not all of them can be read now: a name that none of them has
        kept, base = set(), f"{base[:MEDIA_NAME_MAX // 2]}-{uuid.uuid4().hex[:10]}"
    taken = _issued_media_names | _referenced_names() | kept

    def candidate(n):   # at most MEDIA_NAME_MAX characters, suffix and extension included
        suffix = f"-{n}" if n > 1 else ""
        return f"{base[:MEDIA_NAME_MAX - len(suffix) - len(ext) - 1]}{suffix}.{ext}"

    folders = (*folders, _archive_dir("sound"), _archive_dir("image"))      # it may come back (FUNK-137)
    n = 1
    name = candidate(n)
    while name in taken or any(os.path.lexists(os.path.join(d, name)) for d in folders):   # a dangling link counts (FUNK-73)
        n += 1
        name = candidate(n)
    _issued_media_names.add(name)
    return name


# Every name a job was given since start, whatever became of the job: an entry may already
# reference the name of a job that failed or is still running, so it is never given twice.
_issued_media_names = set()


def _referenced_names(*things):
    """Every string in the sets and key maps (or in these things): any file name an entry, track or key refers to."""
    out = set()
    stack = list(things) or [settings.get("sets"), settings.get("keymaps")]
    while stack:
        v = stack.pop()
        if isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
        elif isinstance(v, str):
            out.add(v)
    return out


MEDIA_NAME_MAX = 200     # what set export/import and key maps accept (setbundle, keymap)
_MEDIA_NAME = re.compile(r"[^/\\\x00]{1,%d}" % MEDIA_NAME_MAX)


def _claim_generation_name(requested, base, kind):
    """Only claim names the library can serve. Uploads have separate conversion rules."""
    if kind == "sound":
        extension, allowed, folders = "mp3", ("mp3",), SOUND_DIRS
    else:
        extension, allowed, folders = "png", UPLOAD_EXTS["image"], IMAGE_DIRS
    if isinstance(requested, str) and "." in requested:
        stem, _, ext = requested.rpartition(".")
        if ext.lower() not in allowed:
            return None
        requested = stem + "." + extension
    return _claim_media_name(requested, base, extension, folders)


def _claim_media_name(requested, base, ext, folders):
    """The file a generation job writes, or None if ``requested`` is not a plain file name.

    The requested name (the UI picks one) when it is free, else a free variant of
    it; without one, base.ext or a free variant (see _free_media_name). A job
    never writes over a file, another job's name or a name the settings refer
    to: two words with one slug ("Busse", "Buße"), the same word generated twice
    at once, or a rerun of a script. Responses carry the name: callers use it.
    """
    if requested:
        if (not isinstance(requested, str) or not _MEDIA_NAME.fullmatch(requested)
                or requested.startswith(".")):
            return None
        stem, dot, req_ext = requested.rpartition(".")
        base, ext = (stem, req_ext) if dot and stem else (requested, ext)
        if not 1 <= len(ext) <= 10:
            return None
    return _free_media_name(base, ext, folders)


def _slugify(text):
    return (text.lower().replace(" ", "-").replace("&", "und")
            .replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss"))[:30]


def _reload_runtime():
    global current_volume
    with _settings_write_lock:              # a volume key comes before or after this, never in between
        current_volume = settings.get("volume", 100)
    if keyboard:
        from keyboard import LAYOUTS
        keyboard.layout = LAYOUTS.get(_language(), {})
        keyboard.debounce_seconds = settings.get("debounce_seconds", 0.8)
        # Switch devices without a container restart. set_device() is
        # non-blocking and latest-wins; the restart it triggers releases the
        # old device's grabs before the new device is grabbed.
        wanted = _keyboard_device_name()
        if wanted != keyboard.device_name:
            print(f"[funkeykid] Keyboard device requested: {keyboard.device_name} → {wanted}", flush=True)
        keyboard.set_device(wanted)
    if display:
        display.reload_settings(settings)
    # battery_low may change with the threshold: tell the UI and MQTT now
    sse_broadcast("status", _keyboard_status())
    _publish_keyboard_status()


def create_app():
    app = web.Application(middlewares=[_protect_response, _check_writes, _note_changes, _save_errors])
    app.cleanup_ctx.append(_sse_pings)
    # Status
    app.router.add_get("/api/events", api_sse)
    app.router.add_get("/api/status", api_get_status)
    app.router.add_get("/api/diagnostics", api_get_diagnostics)
    app.router.add_post("/api/reconnect", api_reconnect_keyboard)
    # Settings
    app.router.add_get("/api/settings", api_get_settings)
    app.router.add_put("/api/settings", api_put_settings)
    # Sets CRUD
    app.router.add_get("/api/sets", api_get_sets)
    app.router.add_post("/api/sets", api_create_set)
    app.router.add_get("/api/sets/{set_id}", api_get_set)
    app.router.add_put("/api/sets/{set_id}", api_update_set)
    app.router.add_delete("/api/sets/{set_id}", api_delete_set)
    app.router.add_post("/api/sets/{set_id}/activate", api_activate_set)
    app.router.add_get("/api/sets/{set_id}/export", api_export_set)
    app.router.add_get("/api/set-backups", api_set_backups)
    app.router.add_post("/api/set-backups/{state_id}/restore", api_set_backup_restore)
    app.router.add_post("/api/sets/import/preview", api_import_set_preview)
    app.router.add_post("/api/sets/import/commit", api_import_set_commit)
    app.router.add_post("/api/sets/import/cancel", api_import_set_cancel)
    # Letter entries within a set
    app.router.add_get("/api/sets/{set_id}/letters/{letter}", api_get_letter)
    app.router.add_put("/api/sets/{set_id}/letters/{letter}", api_put_letter)
    app.router.add_post("/api/sets/{set_id}/letters/{letter}/entries", api_add_entry)
    app.router.add_post("/api/sets/{set_id}/letters/{letter}/entries/{entry_id}/media", api_entry_media)
    app.router.add_patch("/api/sets/{set_id}/letters/{letter}/entries/{entry_id}", api_patch_entry)
    app.router.add_delete("/api/sets/{set_id}/letters/{letter}/entries/id/{entry_id}", api_delete_entry_by_id)
    app.router.add_post("/api/sets/{set_id}/letters/{letter}/entries/{entry_id}/archive", api_archive_entry)
    app.router.add_post("/api/jobs/{job_id}/detach", api_job_detach)
    app.router.add_delete("/api/sets/{set_id}/letters/{letter}/entries/{index}", api_delete_entry)
    # Numbers within a set
    app.router.add_get("/api/sets/{set_id}/numbers", api_get_numbers)
    app.router.add_put("/api/sets/{set_id}/numbers/{digit}", api_put_number)
    app.router.add_get("/api/sets/{set_id}/numbers/{digit}", api_get_number)
    app.router.add_patch("/api/sets/{set_id}/numbers/{digit}/entries/{entry_id}", api_patch_number)
    app.router.add_post("/api/sets/{set_id}/numbers/{digit}/backgrounds", api_number_bg_add)
    app.router.add_patch("/api/sets/{set_id}/numbers/{digit}/backgrounds/{image}", api_number_bg_patch)
    app.router.add_delete("/api/sets/{set_id}/numbers/{digit}/backgrounds/{image}", api_number_bg_delete)
    # Files
    app.router.add_get("/api/sounds", api_get_sounds)
    app.router.add_post("/api/sounds/upload", api_upload_sound)
    app.router.add_post("/api/sounds/normalize-all", api_normalize_all_sounds)
    app.router.add_get("/api/sounds/normalize-all", api_normalize_all_state)
    app.router.add_get("/api/images", api_get_images)
    app.router.add_post("/api/images/upload", api_upload_image)
    # Test
    app.router.add_post("/api/test/{letter}", api_test_key)
    app.router.add_post("/api/stop", api_stop)
    app.router.add_get("/api/layout/{name}", api_get_layout)
    app.router.add_get("/api/keymap", api_get_keymap)
    app.router.add_post("/api/keymap-suggestions", api_apply_suggestions)
    app.router.add_put("/api/keymap/{key_id}", api_put_keymap)
    app.router.add_delete("/api/keymap/{key_id}", api_delete_keymap)
    app.router.add_get("/api/quiz", api_quiz_get)
    app.router.add_put("/api/quiz/config", api_quiz_config)
    app.router.add_post("/api/quiz/start", api_quiz_start)
    app.router.add_post("/api/quiz/stop", api_quiz_stop)
    app.router.add_post("/api/quiz/repeat", api_quiz_repeat)
    app.router.add_get("/api/progress", api_progress_get)
    app.router.add_get("/api/dashboard", api_dashboard_get)
    app.router.add_get("/api/progress/sessions.csv", api_progress_sessions_csv)
    app.router.add_get("/api/progress/letters.csv", api_progress_letters_csv)
    app.router.add_put("/api/progress/config", api_progress_config)
    app.router.add_post("/api/progress/reset", api_progress_reset)
    app.router.add_post("/api/press/{key_id}", api_press)
    app.router.add_get("/api/keyboards", api_get_keyboards)
    app.router.add_post("/api/keyboards/import", api_import_keyboard)
    app.router.add_get("/api/language", api_get_language)
    app.router.add_put("/api/language", api_put_language)
    app.router.add_get("/api/keyboards/{profile_id}", api_get_keyboard)
    app.router.add_put("/api/keyboards/{profile_id}", api_put_keyboard)
    app.router.add_delete("/api/keyboards/{profile_id}", api_delete_keyboard)
    app.router.add_post("/api/keyboards/{profile_id}/activate", api_activate_keyboard)
    app.router.add_post("/api/keyboards/{profile_id}/duplicate", api_duplicate_keyboard)
    app.router.add_put("/api/keyboards/{profile_id}/keys/{slot}", api_put_keyboard_key)
    app.router.add_get("/api/keyboards/{profile_id}/export", api_export_keyboard)
    # Version
    app.router.add_get("/api/version", api_version)
    # AI Generation
    app.router.add_post("/api/generate/sound", api_generate_sound)
    app.router.add_post("/api/generate/image", api_generate_image)
    app.router.add_post("/api/generate/tts", api_generate_tts)
    app.router.add_post("/api/generate/track", api_generate_track)
    app.router.add_get("/api/voice-languages", api_voice_languages)              # FUNK-85
    app.router.add_patch("/api/voice-languages/{code}", api_patch_voice_language)
    app.router.add_get("/api/voices", api_voice_list)
    app.router.add_post("/api/voices/test", api_voice_test)
    app.router.add_get("/api/voices/test-audio/{name}", api_voice_test_audio)
    app.router.add_get("/api/voices/meta", api_voice_meta)
    app.router.add_post("/api/voice-languages/{code}/approve", api_approve_voice_language)   # FUNK-87
    app.router.add_get("/api/voices/outdated", api_voice_outdated)
    app.router.add_get("/api/releases", api_releases)                            # FUNK-88
    app.router.add_get("/api/releases/pending", api_releases_pending)            # before {version}
    app.router.add_get("/api/releases/{version}", api_release)
    app.router.add_post("/api/fill/continue", api_fill_continue)
    app.router.add_get("/api/fill", api_fill_get)
    app.router.add_post("/api/fill/stop", api_fill_stop)
    app.router.add_post("/api/sets/{set_id}/fill-voices", api_fill_start)
    app.router.add_post("/api/suggest-word", api_suggest_word)
    app.router.add_get("/api/blacklist/{letter}", api_get_blacklist)
    app.router.add_put("/api/blacklist/{letter}", api_put_blacklist)
    app.router.add_get("/api/jobs", api_get_jobs)
    app.router.add_get("/api/ai-log", lambda r: web.json_response(ai_log))
    app.router.add_get("/api/ai-costs", api_ai_costs)                            # FUNK-52
    app.router.add_put("/api/ai-costs/config", api_put_ai_costs_config)
    _account_routes(app)
    app.router.add_get("/api/integrations/status", api_integrations_status)
    app.router.add_get("/api/favorites", api_get_favorites)
    app.router.add_put("/api/sets/{set_id}/favorites", api_put_favorite)
    app.router.add_post("/api/archive", api_archive_file)
    app.router.add_get("/api/archive", api_list_archive)
    app.router.add_post("/api/archive/restore", api_restore_file)
    app.router.add_post("/api/archive/many", api_archive_many)
    app.router.add_post("/api/archive/restore/many", api_restore_many)
    app.router.add_get("/archive/{kind}/{filename}", serve_archive_file)
    app.router.add_get("/api/files/usage", api_file_usage)
    app.router.add_get("/ai/{path:.+}", serve_ai_file)
    # File serving
    app.router.add_get("/sounds/{filename}", serve_sound)
    app.router.add_get("/images/{filename}", serve_image)
    app.router.add_get("/thumbs/{size}/{filename}", serve_thumb)
    # SPA
    app.router.add_get("/", serve_index)
    app.router.add_static("/static/", STATIC_DIR)
    return app


def main():
    global settings, keyboard, display

    os.makedirs(SOUNDS_DIR, exist_ok=True)
    os.makedirs(IMAGES_DIR, exist_ok=True)
    _purge_import_dir_at_start()             # FUNK-43: staged uploads and temp files from before a restart
    try:
        _write_quiz_jingles()                # FUNK-39
    except OSError as e:
        print(f"[quiz] jingles not written: {e}", flush=True)
    atomicwrite.purge_temp_files(SETTINGS_PATH)   # FUNK-67: a temp file a crash left before its rename
    atomicwrite.purge_temp_files(AI_LOG_PATH)
    if not os.path.islink(AI_DIR):
        atomicwrite.purge_temp_files(_voice_meta_path(), legacy_uuid_only=True)
        atomicwrite.purge_audio_temps(_voice_test_dir())
    set_backups.purge_temp_files()
    ai_accounts.load()
    _ai_log_load()                           # FUNK-90: the KI page keeps its requests across restarts
    atomicwrite.purge_temp_files(AI_COSTS_PATH)
    _costs_load()                            # FUNK-52: what the AI calls cost, per day
    atexit.register(_costs_persist)          # FUNK-52 (atexit runs in reverse: after the log is drained)
    atexit.register(_ai_log_flush, 2.0)      # normal exits; docker stop (SIGTERM) is handled in start_app
    atomicwrite.purge_temp_files(PLACE_PATH)

    settings = load_settings()
    settings.setdefault("keyboard_seen", {})  # FUNK-123: the key exists from now on (only replaced, never added)
    threading.Thread(target=set_backups.names, daemon=True, name="set-states").start()   # FUNK-114: read once, off the event loop
    _place_load()                            # FUNK-139: before the first key, and before the loop writes it
    atexit.register(_place_keep)             # only now: a start that fails before leaves the file as it is
    _progress_start()                        # FUNK-40
    set_count = len(settings.get("sets", {}))
    active = settings.get("active_set", "?")
    print(f"[funkeykid] Settings loaded: {set_count} set(s), active={active}, {len(_favorites())} favorites", flush=True)

    # Display (MQTT). Every (re)connect re-publishes keyboard-info, which also
    # clears a retained last-will "offline" message.
    display = Display(settings, check_output=ai_accounts.check_output)
    display.on_connected = _publish_keyboard_status
    display.connect()

    # Keyboard — exclusive grab of every node of the configured device (FUNK-59)
    device_name = _keyboard_device_name()
    layout = _language()      # FUNK-64: language, migrated from keyboard_layout
    debounce = settings.get("debounce_seconds", 0.8)
    keyboard = KeyboardListener(device_name, layout=layout, debounce_seconds=debounce, known=_keyboard_known)
    keyboard.on_key(handle_key)

    def _on_keyboard_connection(connected, status):
        status = _keyboard_status()
        sse_broadcast("connection", status)
        if display:
            display.publish_keyboard_status(status)

    def _on_keyboard_status(status):
        status = _keyboard_status()
        sse_broadcast("status", status)
        if display:
            display.publish_keyboard_status(status)

    keyboard.on_connection_change(_on_keyboard_connection)
    keyboard.on_status_change(_on_keyboard_status)
    keyboard.start()
    source = "env FUNKEYKID_KEYBOARD" if _keyboard_env() else "settings"
    print(f"[funkeykid] Keyboard: {device_name} (from {source}, layout={layout}, exclusive grab)", flush=True)

    # Heartbeat: re-publish keyboard-info so subscribers can detect a hung process
    def _keyboard_heartbeat():
        while True:
            time.sleep(HEARTBEAT_SECONDS)
            try:
                _publish_keyboard_status()
            except Exception as e:
                print(f"[funkeykid] keyboard-info heartbeat failed: {e}", flush=True)

    threading.Thread(target=_keyboard_heartbeat, daemon=True, name="kb-heartbeat").start()

    # Web server
    app = create_app()
    print(f"[funkeykid] Web UI: http://0.0.0.0:{PORT}", flush=True)

    # Capture the event loop for thread-safe SSE broadcasts
    async def start_app():
        global _loop
        _loop = asyncio.get_event_loop()
        _watch_sigterm(_loop)                # FUNK-90: write the AI log, then stop (also as container PID 1)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
        asyncio.create_task(_import_janitor())
        print(f"[funkeykid] Server running on http://0.0.0.0:{PORT}", flush=True)
        # Keep running forever
        await asyncio.Event().wait()

    asyncio.run(start_app())


if __name__ == "__main__":
    main()
