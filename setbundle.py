"""Set export / import as ZIP (FUNK-43): backups, siblings, other devices.

A set file is a ZIP with exactly these members:

- ``funkeykid-set.json``: ``{"format": "funkeykid.set.v1", "set_id", "set", "missing"}``.
  The set is ``{name, description, letters, numbers, track_order}``, with every
  track's file, prompt, volume and enabled flag, and the numbers' backgrounds.
- ``sounds/<file>`` and ``images/<file>``: every file the set refers to and
  that existed at export time. Files that were missing are listed in ``missing``.

Import never trusts the file. Only those member paths are read, names must be
plain file names with a known extension, sizes are capped, members are read
one by one (never ``extractall``), and the set JSON is rebuilt from known
fields only. Importing creates a new set. Each file that is new is written,
an identical existing file is reused, and a conflict (same name, other
content) is resolved per file: ``rename`` (the default; references are
rewritten), ``keep`` (use the file already here) or ``overwrite``.

No server state is touched here; server.py owns settings, ids and activation.
Unit-tested in tests/test_setbundle.py.
"""
import copy
import hashlib
import io
import json
import os
import shutil
import struct
import threading
import uuid
import zipfile

import keymap

FORMAT = "funkeykid.set.v1"
MANIFEST = "funkeykid-set.json"
SOUND_EXT = (".mp3", ".wav", ".ogg")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif")
TRACK_KINDS = ("FX", "DE", "EN")
NUMBER_KEYS = tuple("0123456789")
RESOLUTIONS = ("rename", "keep", "overwrite")

MAX_UPLOAD_BYTES = 400 * 1024 * 1024
MAX_MEMBERS = 3000
MAX_FILE_BYTES = 40 * 1024 * 1024
MAX_TOTAL_BYTES = 400 * 1024 * 1024
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_LETTERS = 64
MAX_ENTRIES = 300
MAX_BACKGROUNDS = 100
MAX_TEXT = 10000
WORD_MAX = 500
NAME_MAX = 200

_write_lock = threading.Lock()      # name allocation + writes of concurrent imports


class BundleError(ValueError):
    pass


# ── names and fields ─────────────────────────────────────────────────────────

def _utf8(value):
    """True if the text can be written as UTF-8 (JSON allows lone surrogates like "\\ud800")."""
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _shown(name):
    """A name from the file for a message: short and printable."""
    text = "".join(c if c.isprintable() else "·" for c in str(name)[:81])
    return "„" + (text[:80] + "…" if len(text) > 80 else text) + "“"


def safe_name(name, kind):
    """A plain file name for sounds/ or images/ (no path, no hidden file, known extension)."""
    exts = SOUND_EXT if kind == "sound" else IMAGE_EXT
    if (not isinstance(name, str) or not 1 <= len(name) <= 200 or name in (".", "..") or name.startswith(".")
            or any(c in name for c in "/\\") or any(ord(c) < 32 for c in name) or not _utf8(name)
            or not name.lower().endswith(exts)):
        raise BundleError("Ungültiger Dateiname in der ZIP-Datei: " + _shown(name))
    return name


def _text(value, limit=MAX_TEXT):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or not _utf8(value):
        raise BundleError(f"Ein Text in {MANIFEST} ist zu lang oder unlesbar")
    return value


def _file_ref(value, kind):
    """A file reference: "" (none) or a safe file name."""
    if value in (None, ""):
        return ""
    return safe_name(value, kind)


def _tracks(raw, legacy=None, legacy_kind=None, legacy_desc=""):
    """Tracks like server._normalize_tracks: known kinds, file, enabled, prompt, volume 0–200."""
    out = {}
    if isinstance(raw, dict):
        for kind, t in raw.items():
            if kind not in TRACK_KINDS or not isinstance(t, dict):
                continue
            vol = t.get("volume", 100)
            try:
                vol = int(vol) if not isinstance(vol, bool) else 100
            except (TypeError, ValueError):
                vol = 100
            out[kind] = {"file": _file_ref(t.get("file"), "sound"), "enabled": t.get("enabled", True) is not False,
                         "prompt": _text(t.get("prompt")), "volume": max(0, min(200, vol))}
    if legacy and legacy_kind not in out:              # pre-multi-track entries
        out[legacy_kind] = {"file": _file_ref(legacy, "sound"), "enabled": True,
                            "prompt": _text(legacy_desc), "volume": 100}
    return out


def _track_order(order):
    seen, out = set(), []
    for cfg in order if isinstance(order, list) else []:
        if isinstance(cfg, dict) and cfg.get("kind") in TRACK_KINDS and cfg["kind"] not in seen:
            seen.add(cfg["kind"])
            out.append({"kind": cfg["kind"], "enabled": cfg.get("enabled", True) is not False})
    for kind, enabled in (("FX", True), ("DE", True), ("EN", False)):
        if kind not in seen:
            out.append({"kind": kind, "enabled": enabled})
    return out


def clean_set(raw):
    """A set rebuilt from known fields only; raises BundleError for anything malformed."""
    if not isinstance(raw, dict):
        raise BundleError(f"In {MANIFEST} ist kein Set")
    name = _text(raw.get("name"), NAME_MAX).strip()
    if not name:
        raise BundleError(f"Das Set in {MANIFEST} hat keinen Namen")
    letters_in = raw.get("letters") or {}
    if not isinstance(letters_in, dict) or len(letters_in) > MAX_LETTERS:
        raise BundleError(f"Die Buchstaben in {MANIFEST} sind unlesbar oder zu viele (höchstens {MAX_LETTERS})")
    letters = {}
    for raw_letter, cfg in letters_in.items():
        # stored like the server stores them (upper case; ß stays ß), letters only
        letter = keymap.norm_letter(raw_letter)
        if (not isinstance(letter, str) or not 1 <= len(letter) <= 2 or not letter.isalpha()
                or not isinstance(cfg, dict)):
            raise BundleError(f"In {MANIFEST} ist ein unbekannter Buchstabe: {_shown(raw_letter)}")
        if letter in letters:
            raise BundleError(f"Der Buchstabe {letter} kommt in {MANIFEST} doppelt vor")
        entries = cfg.get("entries") or []
        if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
            raise BundleError(f"Buchstabe {letter}: höchstens {MAX_ENTRIES} Wörter")
        out = []
        for e in entries:
            if not isinstance(e, dict):
                raise BundleError(f"Buchstabe {letter}: ein Wort in {MANIFEST} ist unlesbar")
            entry = {"word": _text(e.get("word"), WORD_MAX), "image": _file_ref(e.get("image"), "image"),
                     "enabled": e.get("enabled", True) is not False,
                     "tracks": _tracks(e.get("tracks"), e.get("sound"), "FX", e.get("_soundDesc"))}
            if e.get("_imageDesc"):
                entry["_imageDesc"] = _text(e["_imageDesc"])
            out.append(entry)
        letters[letter] = {"entries": out}
    numbers_in = raw.get("numbers") or {}
    if not isinstance(numbers_in, dict):
        raise BundleError(f"Die Zahlen in {MANIFEST} sind unlesbar")
    numbers = {}
    for digit, n in numbers_in.items():
        if digit not in NUMBER_KEYS or not isinstance(n, dict):
            raise BundleError(f"In {MANIFEST} ist eine unbekannte Zahl: {_shown(digit)}")
        bgs = n.get("backgrounds") or []
        if not isinstance(bgs, list) or len(bgs) > MAX_BACKGROUNDS:
            raise BundleError(f"Zahl {digit}: höchstens {MAX_BACKGROUNDS} Hintergründe")
        numbers[digit] = {
            "word": _text(n.get("word"), WORD_MAX), "image_subject": _text(n.get("image_subject")),
            "tracks": _tracks(n.get("tracks"), n.get("sound"), "DE", n.get("_soundDesc")),
            "backgrounds": [{"image": _file_ref(b.get("image"), "image"), "enabled": b.get("enabled", True) is not False}
                            for b in bgs if isinstance(b, dict)],
        }
    return {"name": name, "description": _text(raw.get("description"), 500),
            "letters": letters, "numbers": numbers, "track_order": _track_order(raw.get("track_order"))}


def referenced_files(set_data, unusable=None):
    """({sound names}, {image names}) a set refers to.

    With ``unusable`` (a list), names that are not plain file names are left out
    and recorded there instead of raising: export never fails on stored data.
    """
    sounds, images = set(), set()

    def add(target, name, kind):
        if not name:
            return
        if unusable is None:
            target.add(name)
            return
        try:
            target.add(safe_name(name, kind))
        except BundleError:
            unusable.append(f"{'sounds' if kind == 'sound' else 'images'}/{name}")

    for cfg in (set_data.get("letters") or {}).values():
        for e in (cfg or {}).get("entries") or []:
            add(images, e.get("image"), "image")
            for t in (e.get("tracks") or {}).values():
                add(sounds, (t or {}).get("file"), "sound")
    for n in (set_data.get("numbers") or {}).values():
        for t in ((n or {}).get("tracks") or {}).values():
            add(sounds, (t or {}).get("file"), "sound")
        for b in (n or {}).get("backgrounds") or []:
            add(images, (b or {}).get("image"), "image")
    return sounds, images


def _rewrite(set_data, sound_map, image_map):
    """Rename file references in a cleaned set (in place)."""
    for cfg in set_data.get("letters", {}).values():
        for e in cfg.get("entries", []):
            e["image"] = image_map.get(e.get("image"), e.get("image"))
            for t in e.get("tracks", {}).values():
                t["file"] = sound_map.get(t.get("file"), t.get("file"))
    for n in set_data.get("numbers", {}).values():
        for t in n.get("tracks", {}).values():
            t["file"] = sound_map.get(t.get("file"), t.get("file"))
        for b in n.get("backgrounds", []):
            b["image"] = image_map.get(b.get("image"), b.get("image"))
    return set_data


# ── export ───────────────────────────────────────────────────────────────────

def _inside(base, path):
    """True if path, with every symlink resolved, is inside base."""
    try:
        b, p = os.path.realpath(base), os.path.realpath(path)
    except (OSError, ValueError):
        return False
    return p != b and os.path.commonpath([b, p]) == b


def build_zip(set_id, set_data, sounds_dir, images_dir, version="", check_output=None):
    """The ZIP bytes for a set: manifest plus every referenced file that exists.

    The set is written as stored (the server passes a normalized copy); export
    never fails on it. Import is where the file is checked strictly.
    """
    missing = []
    sounds, images = referenced_files(set_data, unusable=missing)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for folder, names, base in (("sounds", sounds, sounds_dir), ("images", images, images_dir)):
            for name in sorted(names):
                path = os.path.join(base, name)
                # a regular file inside its folder only: a symlink there could point anywhere (FUNK-73)
                if os.path.isfile(path) and not os.path.islink(path) and _inside(base, path):
                    z.write(path, f"{folder}/{name}", compress_type=zipfile.ZIP_STORED)   # already compressed media
                else:
                    missing.append(f"{folder}/{name}")
        manifest = {"format": FORMAT, "set_id": set_id, "funkeykid": version, "set": set_data, "missing": missing}
        document = json.dumps(manifest, ensure_ascii=False, indent=1)
        z.writestr(MANIFEST, document, compress_type=zipfile.ZIP_DEFLATED)
    body = buf.getvalue()
    if check_output:
        # Media and filenames are stored verbatim. Check the manifest before
        # compression as well, since its plaintext is absent from the ZIP.
        check_output(document, body)
    return body


# ── import ───────────────────────────────────────────────────────────────────

def _max_entries():
    """Entries in the whole ZIP: the set's files, plus folders and what macOS adds (about one per file, FUNK-143)."""
    return 3 * MAX_MEMBERS + 16


def _max_cd_bytes():
    return _max_entries() * 600       # central directory: ~46 bytes per entry + name + extras


def _check_central_directory(path):
    """Refuse a ZIP whose central directory is too large *before* zipfile reads it.

    zipfile allocates every entry of the central directory when it opens a
    file, and a small upload can declare a huge one. This reads only the end
    record, with zipfile's own reader (_EndRecData, ZIP64 included). The check
    therefore sees exactly the entry count and directory size that zipfile
    will use (FUNK-43 review).
    """
    try:
        with open(path, "rb") as f:
            endrec = zipfile._EndRecData(f)
    except (OSError, zipfile.BadZipFile, struct.error):
        raise BundleError("Das ist keine ZIP-Datei, oder sie ist nicht vollständig") from None
    if not endrec:
        raise BundleError("Das ist keine ZIP-Datei, oder sie ist nicht vollständig")
    entries, cd_size = endrec[zipfile._ECD_ENTRIES_TOTAL], endrec[zipfile._ECD_SIZE]
    if entries > _max_entries() or cd_size > _max_cd_bytes():
        raise BundleError(f"Zu viele Dateien in der ZIP-Datei (höchstens {MAX_MEMBERS})")


def _member_kind(name, shown=None):
    """("sound"|"image", file name) for an allowed member path, else raise (naming the entry as shown)."""
    folder, _, fname = name.partition("/")
    if folder in ("sounds", "images"):
        kind = folder[:-1]
        try:
            return kind, safe_name(fname, kind)
        except BundleError:
            if shown and shown != name:             # inside the Mac's folder: named as it is in the file
                raise BundleError("Ungültiger Dateiname in der ZIP-Datei: " + _shown(shown)) from None
            raise
    raise BundleError(f"Das gehört nicht in eine Set-Datei: {_shown(shown or name)}. Bitte die ZIP-Datei so nehmen, wie sie exportiert wurde.")


def _mac_extra(name):
    """What macOS adds when it packs a folder (Finder "Komprimieren", ditto): never part of a set (FUNK-143)."""
    base = name.rstrip("/").rsplit("/", 1)[-1]
    return name.startswith("__MACOSX/") or base == ".DS_Store" or base.startswith("._")


def _utf8_name(info):
    """The member's name. A ZIP from macOS has UTF-8 names without the UTF-8 flag, which zipfile then reads as
    CP437 ("ü" becomes "├╝"); a name that is valid UTF-8 is meant as UTF-8 (FUNK-143)."""
    name = info.filename
    if info.flag_bits & 0x800 or name.isascii():
        return name
    try:
        return name.encode("cp437").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name


def _entries(z):
    """(manifest ZipInfo or None, {member path as in an export: ZipInfo}) after every check of the members.

    A set packed again on a Mac is the same set: what macOS adds is left out, and one folder around everything
    is the set's root if funkeykid-set.json is directly in it. Every other entry must be what an export holds.
    """
    infos = z.infolist()
    if len(infos) > _max_entries():
        raise BundleError(f"Zu viele Dateien in der ZIP-Datei (höchstens {MAX_MEMBERS})")
    files = []
    for info in infos:
        if info.is_dir():
            continue
        if info.flag_bits & 0x1:
            raise BundleError("Die ZIP-Datei hat ein Passwort. Bitte eine ohne Passwort nehmen.")
        name = _utf8_name(info)
        if not _mac_extra(name):
            files.append((name, info))
    if len(files) > MAX_MEMBERS + 1:
        raise BundleError(f"Zu viele Dateien in der ZIP-Datei (höchstens {MAX_MEMBERS})")
    root = ""
    names = [n for n, _ in files]
    if MANIFEST not in names and names:
        top = names[0].split("/", 1)[0]
        if all(n.startswith(top + "/") for n in names) and top + "/" + MANIFEST in names:
            root = top + "/"
    manifest, members = None, {}
    for name, info in files:
        member = name[len(root):]
        if member == MANIFEST:
            if manifest is not None:
                raise BundleError(f"{MANIFEST} kommt in der ZIP-Datei doppelt vor")
            manifest = info
            continue
        _member_kind(member, name)
        if member in members:
            raise BundleError(f"{_shown(name)} kommt in der ZIP-Datei doppelt vor")
        members[member] = info
    return manifest, members


def _open_zip(path):
    _check_central_directory(path)
    try:
        return zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError):
        raise BundleError("Das ist keine ZIP-Datei, oder sie ist nicht vollständig") from None


def read_zip(path):
    """(cleaned set, {member path: size}) from an uploaded set ZIP. Raises BundleError."""
    with _open_zip(path) as z:
        found, infos = _entries(z)
        if len(infos) + (found is not None) > MAX_MEMBERS:
            raise BundleError(f"Zu viele Dateien in der ZIP-Datei (höchstens {MAX_MEMBERS})")
        members, total, manifest = {}, 0, None
        if found is not None:
            if found.file_size > MAX_MANIFEST_BYTES:
                raise BundleError(f"{MANIFEST} ist zu groß (höchstens {MAX_MANIFEST_BYTES >> 20} MB)")
            manifest = _read_member(z, found, MAX_MANIFEST_BYTES)
        for member, info in infos.items():
            if info.file_size > MAX_FILE_BYTES:
                raise BundleError(f"{_shown(_utf8_name(info))} ist zu groß (höchstens {MAX_FILE_BYTES >> 20} MB)")
            total += info.file_size
            if total > MAX_TOTAL_BYTES:
                raise BundleError(f"Die ZIP-Datei ist ausgepackt zu groß (höchstens {MAX_TOTAL_BYTES >> 20} MB)")
            members[member] = info.file_size
    if manifest is None:
        raise BundleError(f"Das ist keine Set-Datei von funkeykid ({MANIFEST} fehlt)")
    try:
        data = json.loads(manifest.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BundleError(f"{MANIFEST} ist unlesbar") from None
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise BundleError(f"Das ist keine Set-Datei, die dieses funkeykid lesen kann (Format {FORMAT})")
    return clean_set(data.get("set")), members


def _read_member(z, info, limit):
    """A member's bytes, never more than limit (the declared size can lie)."""
    try:
        with z.open(info) as f:
            data = f.read(limit + 1)
    except Exception as e:                  # bad CRC, broken deflate stream …
        raise BundleError(f"{_shown(_utf8_name(info))} ist beschädigt. Bitte die ZIP-Datei nochmal exportieren oder kopieren.") from e
    if len(data) > limit:
        raise BundleError(f"{_shown(_utf8_name(info))} ist zu groß (höchstens {limit >> 20} MB)")
    return data


def _hash_member(z, info):
    """sha256 of a member (its ZipInfo), read completely: this also checks its CRC and its real size."""
    h = hashlib.sha256()
    for chunk in _member_chunks(z, info):
        h.update(chunk)
    return h.hexdigest()


def _member_chunks(z, info):
    """A member's bytes (by its ZipInfo), piece by piece. Raises BundleError if it cannot be read or is too large."""
    n, name = 0, _utf8_name(info)
    try:
        with z.open(info) as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                n += len(chunk)
                if n > MAX_FILE_BYTES:
                    raise BundleError(f"{_shown(name)} ist zu groß (höchstens {MAX_FILE_BYTES >> 20} MB)")
                yield chunk
    except BundleError:
        raise
    except Exception as e:                  # bad CRC, broken deflate stream …
        raise BundleError(f"{_shown(name)} ist beschädigt. Bitte die ZIP-Datei nochmal exportieren oder kopieren.") from e


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def plan(path, set_data, members, sounds_dir, images_dir):
    """Per referenced file: what importing would do, and what is missing.

    Status: "new" (not here yet), "same" (identical file here, reused),
    "conflict" (same name, different content: needs a resolution),
    "local" (not in the ZIP but already here), "missing" (nowhere).
    Every member is read completely, so a damaged ZIP fails here, at preview.
    """
    sounds, images = referenced_files(set_data)
    files = []
    with _open_zip(path) as z:
        where = _entries(z)[1]
        for kind, names, base, folder in (("sound", sounds, sounds_dir, "sounds"), ("image", images, images_dir, "images")):
            for name in sorted(names):
                member = f"{folder}/{name}"
                here = os.path.join(base, name)
                if member not in members:
                    files.append({"path": member, "kind": kind, "name": name,
                                  "status": "local" if os.path.isfile(here) else "missing", "size": 0})
                    continue
                digest = _hash_member(z, where[member])
                status = "new"
                if os.path.isfile(here):
                    status = "same" if digest == _sha256_file(here) else "conflict"
                files.append({"path": member, "kind": kind, "name": name, "status": status, "size": members[member]})
    return files


def _free_name(base, name, taken, kind):
    """name-2.ext, name-3.ext …: not taken, not on disk, and still a valid name (stem shortened if needed)."""
    stem, ext = os.path.splitext(name)
    n = 2
    while True:
        suffix = f"-{n}"
        candidate = safe_name(stem[:200 - len(suffix) - len(ext)] + suffix + ext, kind)
        if candidate not in taken and not os.path.exists(os.path.join(base, candidate)):
            return candidate
        n += 1


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


class Transaction:
    """What an import published, so it can be undone if the set cannot be saved.

    ``commit()`` once the set is saved (drops the backups of overwritten files);
    ``rollback()`` removes created files and puts overwritten ones back.
    """

    def __init__(self):
        self.created = []           # files that did not exist before
        self.replaced = []          # (file, backup) for overwritten files

    def rollback(self):
        for path in reversed(self.created):
            _remove(path)
        for final, backup in reversed(self.replaced):
            try:
                os.replace(backup, final)
            except OSError:
                pass
        self.created, self.replaced = [], []

    def commit(self):
        for _, backup in self.replaced:
            _remove(backup)
        self.created, self.replaced = [], []


def _stage(z, info, base):
    """Copy a member completely into a hidden temp file beside its target (CRC and size checked)."""
    tmp = os.path.join(base, f".import-{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "wb") as dst:
            for chunk in _member_chunks(z, info):
                dst.write(chunk)
    except BundleError:
        _remove(tmp)
        raise
    except OSError as e:
        _remove(tmp)
        raise BundleError("Eine Datei des Sets konnte nicht gespeichert werden (Speicher voll?)") from e
    return tmp


def _create_exclusive(tmp, final):
    """Publish tmp as final only if final does not exist (raises FileExistsError): never overwrites."""
    try:
        os.link(tmp, final)
        return
    except FileExistsError:
        raise
    except OSError:
        pass                                # no hard links on this file system: copy instead
    fd = os.open(final, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as dst, open(tmp, "rb") as src:
            shutil.copyfileobj(src, dst)
    except BaseException:
        _remove(final)
        raise


def _backup(final):
    backup = os.path.join(os.path.dirname(final), f".import-backup-{uuid.uuid4().hex}.bak")
    try:
        os.link(final, backup)
    except OSError:
        shutil.copy2(final, backup)
    return backup


def apply(path, set_data, members, sounds_dir, images_dir, resolutions=None):
    """Write the set's files; return (set with rewritten names, summary, Transaction).

    Two phases, so a failure changes nothing: every needed member is first read
    completely into hidden temp files (CRC and size checked); only then are the
    files published. New and renamed files are created exclusively and never
    overwrite a file that appeared meanwhile (an identical one is reused,
    another gets the next free name). "overwrite" keeps a backup until the
    caller commits the transaction. Statuses are computed again here.
    """
    resolutions = resolutions or {}
    for res in resolutions.values():
        if res not in RESOLUTIONS:
            raise BundleError("Diese Wahl für eine Datei gibt es nicht. Bitte die Seite neu laden.")
    data = copy.deepcopy(set_data)
    summary = {"written": [], "reused": [], "renamed": {}, "overwritten": [], "kept": [], "missing": []}
    maps = {"sound": {}, "image": {}}
    txn = Transaction()
    staged = []
    with _write_lock:
        try:
            items = plan(path, data, members, sounds_dir, images_dir)
            with _open_zip(path) as z:
                where = _entries(z)[1]
                for item in items:
                    status = item["status"]
                    if status == "missing":
                        summary["missing"].append(item["path"])
                        continue
                    if status in ("local", "same"):
                        summary["reused"].append(item["path"])
                        continue
                    action = "new" if status == "new" else resolutions.get(item["path"], "rename")
                    if action == "keep":
                        summary["kept"].append(item["path"])
                        continue
                    base = sounds_dir if item["kind"] == "sound" else images_dir
                    os.makedirs(base, exist_ok=True)
                    staged.append((item, action, _stage(z, where[item["path"]], base), base))
            # every name the set refers to is reserved, even a missing one: a renamed file
            # must never take a name another reference already means (FUNK-43 review)
            ref_sounds, ref_images = referenced_files(data)
            taken = {"sound": set(ref_sounds), "image": set(ref_images)}
            for item, action, tmp, base in staged:
                name = item["name"]
                if action == "overwrite":
                    final = os.path.join(base, name)
                    backup = _backup(final) if os.path.exists(final) else None
                    os.replace(tmp, final)
                    if backup:
                        txn.replaced.append((final, backup))
                    else:
                        txn.created.append(final)
                    summary["overwritten"].append(item["path"])
                    continue
                kind = item["kind"]
                target = name if action == "new" else _free_name(base, name, taken[kind], kind)
                while True:
                    final = os.path.join(base, target)
                    try:
                        _create_exclusive(tmp, final)
                    except FileExistsError:
                        if target == name and _sha256_file(tmp) == _sha256_file(final):
                            target = None           # the very same file appeared meanwhile: reuse it
                            break
                        target = _free_name(base, name, taken[kind], kind)
                        continue
                    txn.created.append(final)
                    taken[kind].add(target)
                    break
                if target is None:
                    summary["reused"].append(item["path"])
                elif target == name:
                    summary["written"].append(item["path"])
                else:
                    maps[item["kind"]][name] = target
                    summary["renamed"][item["path"]] = target
        except BaseException:
            txn.rollback()
            raise
        finally:
            for _, _, tmp, _ in staged:
                _remove(tmp)
    _rewrite(data, maps["sound"], maps["image"])
    return data, summary, txn


def purge_temp_files(*dirs):
    """Remove temp files a crashed import left behind (call at startup, when no import runs)."""
    for base in dirs:
        try:
            for name in os.listdir(base):
                if name.startswith(".import-") and name.endswith(".tmp"):
                    _remove(os.path.join(base, name))
        except OSError:
            pass
