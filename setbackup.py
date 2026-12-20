"""Earlier states of the sets, so a set can be brought back (FUNK-114).

A state is one file in a folder of its own: every set and the active set's id, as they were at one
moment. It is never changed afterwards. server.py says when to keep one (at start, on a new day,
before a set is deleted); this module writes, drops, reads and compares them. It knows nothing
about settings.json: the caller passes the sets and holds whatever lock they need.
"""
from collections import Counter
import hashlib
import json
import os
import re
import stat
import threading
import time

import atomicwrite

KEEP_NEWEST = 10      # always
KEEP_DAYS = 30        # and the first state of each of these days, and every one kept before a deletion
KEEP_MAX = 100        # files in all
WHYS = ("start", "day", "delete")
_FILE = re.compile(r"sets-(\d{13,16})-(%s)\.json" % "|".join(WHYS))


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()


def summary(s):
    """What a set holds, small enough to keep for every state: equal "sig" means equal sets. An entry's id
    is no content: a set from before ids (FUNK-72) equals the same set with them."""
    words, rest = {}, {k: v for k, v in s.items() if k not in ("letters", "numbers")}
    letters = {}
    for letter, cfg in (s.get("letters") or {}).items():
        order = []
        for i, e in enumerate(cfg.get("entries") or []):
            digest = _digest({k: v for k, v in e.items() if k != "id"})[:16]
            key = (letter, e.get("id") or i)
            words[key if key not in words else (letter, i)] = digest
            order.append(digest)
        letters[letter] = [order, {k: v for k, v in cfg.items() if k != "entries"}]
    numbers = {d: _digest(n)[:16] for d, n in (s.get("numbers") or {}).items()}
    files = set()
    stack = [s.get("letters"), s.get("numbers")]
    while stack:
        v = stack.pop()
        if isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
        elif isinstance(v, str):
            files.add(v)
    return {"name": s.get("name") if isinstance(s.get("name"), str) else "", "letters": len(letters),
            "words": words, "numbers": numbers, "sig": _digest([rest, letters, numbers]), "strings": files}


def changes(old, now):
    """What differs between a kept set and the set now: {"gone", "changed", "added", "numbers", "other"}.
    gone: words of the old set that the set does not have now; added: the other way round."""
    a, b = old["words"], now["words"]
    both = a.keys() & b.keys()
    # what only one side has by its id may be the same word all the same (an entry from before ids)
    gone = Counter((k[0], a[k]) for k in a.keys() - b.keys())
    added = Counter((k[0], b[k]) for k in b.keys() - a.keys())
    out = {"gone": sum((gone - added).values()), "added": sum((added - gone).values()),
           "changed": sum(1 for k in both if a[k] != b[k]),
           "numbers": sum(1 for d in old["numbers"].keys() | now["numbers"].keys()
                          if old["numbers"].get(d) != now["numbers"].get(d))}
    out["other"] = not any(out.values())        # name, description, order: said only when nothing else differs
    return out


def rows(states, now):
    """The sets of these states (newest first) that differ from ``now`` ({id: summary}), each state of a set once."""
    out, seen = [], {}
    for st in states:
        for sid, s in st["sets"].items():
            have = now.get(sid)
            listed = seen.setdefault(sid, {have["sig"]} if have else set())
            if s["sig"] in listed:
                continue
            listed.add(s["sig"])
            out.append({"id": st["id"], "at": st["at"], "why": st["why"], "set": sid, "name": s["name"] or sid,
                        "letters": s["letters"], "words": len(s["words"]), "deleted": have is None,
                        "changes": changes(s, have) if have else None})
    return out


class SetBackups:
    """The kept states in one folder. Thread-safe. ``normalize``: a set as stored → as compared."""

    def __init__(self, folder, normalize=lambda s: s, now=time.time, log=print, check_output=None):
        self._check_output = check_output
        self.folder, self._normalize, self._now, self._log = folder, normalize, now, log
        self._lock = threading.RLock()
        self._newest = None             # (file name, digest of its sets); None: not read yet
        self._read = {}                 # file name → what states() says about it (files never change)

    def _files(self):
        """[(ms, why, name)], newest first. Raises if the folder cannot be read."""
        try:
            names = os.listdir(self.folder)
        except FileNotFoundError:
            return []
        found = ((m, n) for n in names for m in [_FILE.fullmatch(n)] if m)
        return sorted(((int(m[1]), m[2], n) for m, n in found), reverse=True)

    def _load(self, name):
        with open(os.path.join(self.folder, name), encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("sets"), dict):
            raise ValueError("no sets")
        return data

    def take(self, sets, active, why):
        """Keep the sets as they are now. Not when they are as in the newest state, except before a
        deletion: that state is kept for longer. Returns the state's id, or None. Raises if it cannot be kept."""
        if not isinstance(sets, dict) or not sets:
            return None
        sets = json.loads(json.dumps(sets))     # one moment, as it will be read: what is compared is what is written
        with self._lock:
            digest = _digest(sets)
            files = self._files()
            if why != "delete" and files and self._newest_digest(files) == digest:
                self._prune()
                return None
            ms = max(int(self._now() * 1000), files[0][0] + 1 if files else 0)     # the newest, whatever the clock did
            name = f"sets-{ms:013d}-{why}.json"
            self._private()
            payload = json.dumps({"at": ms / 1000, "why": why, "active_set": active, "sets": sets}, ensure_ascii=True)
            if self._check_output:
                self._check_output(payload)
            atomicwrite.replace(os.path.join(self.folder, name), payload.encode("ascii"))
            self._newest = (name, digest)
            self._prune()
            return str(ms)

    def _private(self):
        """The folder is there, for this user only (FUNK-115)."""
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        try:
            if stat.S_IMODE(os.stat(self.folder).st_mode) != 0o700:
                os.chmod(self.folder, 0o700)
        except OSError as e:
            self._log(f"[sets] {self.folder} cannot be made private: {e}", flush=True)

    def _newest_digest(self, files):
        name = files[0][2]
        if self._newest is None or self._newest[0] != name:
            try:
                digest = _digest(self._load(name)["sets"])
            except (OSError, ValueError):
                digest = ""             # unreadable: it is no reason not to keep this one
            self._newest = (name, digest)
        return self._newest[1]

    def _prune(self):
        """Drop what is too old. A failure is said and tried again next time."""
        try:
            self._drop_old()
        except OSError as e:
            self._log(f"[sets] old states not dropped: {e}", flush=True)

    def _drop_old(self):
        files = self._files()
        since = (self._now() - KEEP_DAYS * 86400) * 1000
        keep = {f[2] for f in files[:KEEP_NEWEST]}
        first = {}
        for ms, why, name in files:
            if ms < since:
                continue
            first[time.strftime("%Y-%m-%d", time.localtime(ms / 1000))] = name      # the day's oldest is the last one seen
            if why == "delete":
                keep.add(name)
        keep |= set(first.values())
        kept = 0
        for _, _, name in files:
            if name in keep and kept < KEEP_MAX:
                kept += 1
                continue
            os.remove(os.path.join(self.folder, name))
            self._read.pop(name, None)

    def purge_temp_files(self):
        """Remove what a crash left between write and rename (call when nothing writes)."""
        try:
            names = os.listdir(self.folder)
        except OSError:
            return
        for name in names:
            if atomicwrite.TEMP_NAME.fullmatch(name) or (name.startswith(".sets-") and name.endswith(".tmp")):
                try:
                    os.remove(os.path.join(self.folder, name))
                except OSError:
                    pass

    def states(self):
        return self.read()[0]

    def read(self):
        """(every state, newest first: {"id", "at", "why", "sets": {set id: summary}, "damaged"}, how many cannot be
        read now). Raises if the folder cannot be read. What is damaged (a file, or sets in it) cannot be brought back."""
        out, unread = [], 0
        for ms, why, name in self._files():
            with self._lock:
                st = self._read.get(name)
            if st is None:
                try:
                    data = self._load(name)
                except FileNotFoundError:
                    continue            # dropped meanwhile
                except OSError as e:
                    self._log(f"[sets] kept state {name} cannot be read now: {e}", flush=True)
                    unread += 1
                    continue
                except ValueError as e:
                    self._log(f"[sets] kept state {name} is damaged: {e}", flush=True)
                    data = None
                sums, damaged = {}, data is None
                for sid, s in (data or {"sets": {}})["sets"].items():
                    try:
                        sums[sid] = summary(self._normalize(s))
                    except Exception as e:      # a set the page could not show either
                        self._log(f"[sets] kept state {name}: set {sid} is damaged ({type(e).__name__})", flush=True)
                        damaged = True
                st = {"id": str(ms), "at": ms / 1000, "why": why, "sets": sums, "damaged": damaged}
                with self._lock:
                    if os.path.exists(os.path.join(self.folder, name)):     # not dropped meanwhile
                        self._read[name] = st
            out.append(st)
        return out, unread

    def names(self):
        """Every file name a kept state may refer to: such a name is not given to another file.
        None if not every state can be read whole."""
        try:
            states, unread = self.read()
        except OSError as e:
            self._log(f"[sets] kept states cannot be read now: {e}", flush=True)
            return None
        if unread or any(st["damaged"] for st in states):
            return None
        out = set()
        for st in states:
            for s in st["sets"].values():
                out |= s["strings"]
        return out

    def get(self, state_id, set_id):
        """One kept set, normalized, or None if there is none. Raises if it cannot be read."""
        for ms, _, name in self._files():
            if str(ms) == state_id:
                try:
                    s = self._load(name)["sets"].get(set_id)
                except FileNotFoundError:
                    return None
                return None if s is None else self._normalize(s)
        return None
