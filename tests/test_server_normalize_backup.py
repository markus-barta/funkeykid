"""FUNK-145: "Alle vorhandenen Töne angleichen" only writes over a sound when a complete backup of it is there.

server.py needs aiohttp; its tests run where aiohttp is present (the lab venv) and are skipped elsewhere.
"""
import asyncio
import os
import shutil
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
ORIGINAL = b"ID3-original-" + bytes(range(256)) * 400         # more than one 64 KiB read chunk
FAR = 70000                                                    # a byte in the second chunk


def one_byte_off(data):
    return data[:FAR] + bytes([data[FAR] ^ 1]) + data[FAR + 1:]


@pytest.fixture
def server(monkeypatch):
    pytest.importorskip("aiohttp")
    import server
    return server


class Req:
    match_info, headers = {}, {}

    def __init__(self, body=None):
        self._body = body

    async def json(self):
        return self._body


class WatchedLock:
    """server._library_names_lock that says when a thread starts to wait for it (no timing in the tests)."""

    def __init__(self):
        self._lock, self.waiting = threading.Lock(), threading.Event()

    def acquire(self, *a, **k):
        if not self._lock.acquire(False):
            self.waiting.set()
            return self._lock.acquire(*a, **k)
        return True

    def release(self):
        self._lock.release()

    def locked(self):
        return self._lock.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


@pytest.fixture
def lib(server, monkeypatch, tmp_path):
    """A sound library with one sound, a stub loudness step, and the events of a run."""
    data = tmp_path / "data"
    sounds, ai, staging = data / "sounds", data / "ai-generated" / "sounds", data / ".staging"
    sounds.mkdir(parents=True)
    (sounds / "Ball.mp3").write_bytes(ORIGINAL)
    monkeypatch.setattr(server, "DATA_DIR", str(data))
    monkeypatch.setattr(server, "SOUNDS_DIR", str(sounds))
    monkeypatch.setattr(server, "AI_SOUNDS_DIR", str(ai))
    monkeypatch.setattr(server, "_normalize_enabled", lambda: True)
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: type("P", (), {"returncode": 0})())
    loud = []

    def normalize(src, dst):
        loud.append(os.path.basename(src))
        lib.meanwhile(os.path.basename(src))
        with open(dst, "wb") as f:
            f.write(b"NORMALIZED")
        return True
    monkeypatch.setattr(server, "normalize_mp3", normalize)
    events, ended = [], threading.Event()

    def sse(kind, d):
        if kind == "normalize_progress":
            events.append(dict(d))
            if d.get("status") == "complete":
                ended.set()
    monkeypatch.setattr(server, "sse_broadcast", sse)

    class Lib:
        src, backup = sounds / "Ball.mp3", ai / "Ball_original.mp3"
        marker = ai / "Ball_normalized.marker"
        folder, archive = sounds, data / "archive" / "sounds"

        def meanwhile(self, backup_name):           # what another writer does while ffmpeg runs
            pass

        def run(self):
            events.clear()
            ended.clear()
            res = asyncio.run(server.api_normalize_all_sounds(Req()))
            assert res.status == 200
            assert ended.wait(5)
            return events[-1]

        def errors(self):
            return [e for e in events if e.get("status") == "error"]

        def leftovers(self):                        # half copies, staged files
            left = [p.name for p in ai.iterdir() if p.name.endswith(".part")] if ai.exists() else []
            return sorted(left + (os.listdir(staging) if staging.exists() else []))
    lib = Lib()
    lib.loud = loud
    return lib


def test_a_good_run_backs_up_the_original_and_normalizes(lib):
    end = lib.run()
    assert (end["done"], end["failed"], end["errors"]) == (1, 0, [])
    assert lib.backup.read_bytes() == ORIGINAL and lib.src.read_bytes() == b"NORMALIZED"
    assert lib.marker.exists() and lib.leftovers() == []
    assert lib.run()["skipped"] == 1 and lib.backup.read_bytes() == ORIGINAL         # once only


def test_a_denied_backup_leaves_the_sound_untouched(lib, monkeypatch):
    def denied(src, dst, **k):
        raise PermissionError("read-only")
    monkeypatch.setattr(shutil, "copy2", denied)
    end = lib.run()
    assert (end["done"], end["failed"]) == (0, 1)
    assert end["errors"] == ["Ball.mp3: Keine Sicherung möglich, Ton unverändert"]
    assert lib.errors()[0]["error"] == "Keine Sicherung möglich, Ton unverändert"
    assert lib.src.read_bytes() == ORIGINAL and not lib.backup.exists() and not lib.marker.exists()
    assert lib.loud == [] and lib.leftovers() == []


@pytest.mark.parametrize("breaks", [True, False])         # the copy raises half way, or stops short without a word
def test_a_broken_off_backup_never_counts_as_one(lib, monkeypatch, breaks):
    def half(src, dst, **k):
        with open(src, "rb") as f, open(dst, "wb") as g:
            g.write(f.read()[: len(ORIGINAL) // 2])
        if breaks:
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(shutil, "copy2", half)
    end = lib.run()
    assert end["failed"] == 1 and lib.src.read_bytes() == ORIGINAL
    assert not lib.backup.exists() and lib.leftovers() == [] and lib.loud == []


def test_a_partial_backup_from_before_is_left_alone(lib):
    lib.backup.parent.mkdir(parents=True)
    lib.backup.write_bytes(ORIGINAL[:100])                  # what copy2 left behind before FUNK-145
    end = lib.run()
    assert end["errors"] == ["Ball.mp3: Die Sicherung passt nicht zum Ton, Ton unverändert"]
    assert lib.src.read_bytes() == ORIGINAL and lib.backup.read_bytes() == ORIGINAL[:100]
    assert not lib.marker.exists() and lib.loud == []


def test_a_same_length_backup_with_one_byte_off_is_left_alone(lib):
    lib.backup.parent.mkdir(parents=True)
    lib.backup.write_bytes(one_byte_off(ORIGINAL))
    end = lib.run()
    assert end["errors"] == ["Ball.mp3: Die Sicherung passt nicht zum Ton, Ton unverändert"]
    assert lib.src.read_bytes() == ORIGINAL and lib.backup.read_bytes() == one_byte_off(ORIGINAL) and lib.loud == []


def test_a_same_length_copy_with_one_byte_off_never_becomes_the_backup(lib, monkeypatch):
    def flipped(src, dst, **k):
        with open(src, "rb") as f, open(dst, "wb") as g:
            g.write(one_byte_off(f.read()))
    monkeypatch.setattr(shutil, "copy2", flipped)
    end = lib.run()
    assert end["errors"] == ["Ball.mp3: Keine Sicherung möglich, Ton unverändert"]
    assert lib.src.read_bytes() == ORIGINAL and not lib.backup.exists() and lib.leftovers() == [] and lib.loud == []


def test_a_good_backup_from_before_is_kept_and_used(lib, monkeypatch):
    lib.backup.parent.mkdir(parents=True)
    lib.backup.write_bytes(ORIGINAL)                        # an earlier run backed it up, then ffmpeg failed
    monkeypatch.setattr(shutil, "copy2", lambda *a, **k: pytest.fail("copied again"))
    end = lib.run()
    assert end["done"] == 1 and lib.backup.read_bytes() == ORIGINAL and lib.src.read_bytes() == b"NORMALIZED"


def test_after_a_failed_backup_the_next_run_does_it(lib, monkeypatch):
    real = shutil.copy2
    monkeypatch.setattr(shutil, "copy2", lambda *a, **k: (_ for _ in ()).throw(PermissionError("full")))
    assert lib.run()["failed"] == 1
    monkeypatch.setattr(shutil, "copy2", real)
    end = lib.run()
    assert (end["done"], end["failed"]) == (1, 0)
    assert lib.backup.read_bytes() == ORIGINAL and lib.src.read_bytes() == b"NORMALIZED" and lib.leftovers() == []


def test_a_failed_loudness_step_says_so_and_keeps_the_sound(lib, server, monkeypatch):
    monkeypatch.setattr(server, "normalize_mp3", lambda src, dst: False)
    end = lib.run()
    assert end["errors"] == ["Ball.mp3: Angleichen fehlgeschlagen, Ton unverändert"]
    assert lib.src.read_bytes() == ORIGINAL and lib.backup.read_bytes() == ORIGINAL


def test_only_the_first_three_reasons_travel(lib, monkeypatch):
    for n in "CDEF":
        (lib.src.parent / f"{n}.mp3").write_bytes(ORIGINAL)
    monkeypatch.setattr(shutil, "copy2", lambda *a, **k: (_ for _ in ()).throw(PermissionError("x")))
    end = lib.run()
    assert end["failed"] == 5 and len(end["errors"]) == 3 and len(lib.errors()) == 5


def test_the_page_names_the_first_reason():
    with open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8") as f:
        body = f.read()
    handler = body[body.index("es.addEventListener('normalize_progress'"):body.index("es.addEventListener('favorites'")]
    assert "d.errors" in handler and "${why}" in handler


def test_no_set_import_while_the_sounds_are_normalized(server, monkeypatch):
    """An import with "overwrite" writes over sounds by name, and one that fails takes its files away again."""
    monkeypatch.setattr(server, "set_imports", {"t": {"path": "/nowhere"}})
    assert server._normalize_all_lock.acquire(blocking=False)
    try:
        res = asyncio.run(server.api_import_set_commit(Req({"token": "t"})))
    finally:
        server._normalize_all_lock.release()
    assert res.status == 409 and "angeglichen" in res.text
    assert "t" in server.set_imports                          # the preview stays for a second try


def test_no_normalizing_while_a_set_import_commits(lib, server, monkeypatch):
    monkeypatch.setattr(server, "_committing", {"t": "/staged.zip"})
    res = asyncio.run(server.api_normalize_all_sounds(Req()))
    assert res.status == 409 and "importiert" in res.text
    assert not server._normalize_all_lock.locked() and lib.loud == [] and lib.src.read_bytes() == ORIGINAL


def test_a_sound_archived_while_it_is_normalized_does_not_come_back(lib, server):
    lib.meanwhile = lambda b: server._archive_one("sound", "Ball.mp3")
    end = lib.run()
    assert end["errors"] == ["Ball.mp3: Der Ton ist inzwischen weg"]
    assert not lib.src.exists() and (lib.archive / "Ball.mp3").read_bytes() == ORIGINAL
    assert not lib.backup.exists() and not lib.marker.exists() and lib.leftovers() == []     # this run's backup went


def test_a_sound_written_over_meanwhile_keeps_the_new_one(lib, tmp_path):
    newer = tmp_path / "newer.mp3"
    newer.write_bytes(b"NEWER" * 1000)
    lib.meanwhile = lambda b: os.replace(newer, lib.src)         # a writer that does not wait for anyone
    end = lib.run()
    assert end["errors"] == ["Ball.mp3: Der Ton hat sich inzwischen geändert, Ton unverändert"]
    assert lib.src.read_bytes() == b"NEWER" * 1000 and not lib.backup.exists() and lib.leftovers() == []


def test_a_backup_made_before_that_still_fits_stays_when_the_sound_changes(lib, tmp_path):
    lib.backup.parent.mkdir(parents=True)
    lib.backup.write_bytes(ORIGINAL)                        # not this run's: it is kept
    newer = tmp_path / "newer.mp3"
    newer.write_bytes(b"NEWER")
    lib.meanwhile = lambda b: os.replace(newer, lib.src)
    assert lib.run()["failed"] == 1 and lib.backup.read_bytes() == ORIGINAL


def test_a_sound_still_being_copied_is_backed_up_whole(lib, server, monkeypatch):
    """The fallback copy of _publish_exact writes under the visible name (FUNK-145 gate round 2)."""
    new = bytes(range(256)) * 512
    half, go, real_link, real_copy = threading.Event(), threading.Event(), os.link, shutil.copyfileobj

    def link(src, dst, **k):
        if str(dst).endswith("Ahorn.mp3"):
            raise OSError(18, "Invalid cross-device link")      # EXDEV: the copy is taken
        return real_link(src, dst, **k)

    def copy(fi, fo, *a, **k):
        if not fo.name.endswith("Ahorn.mp3"):
            return real_copy(fi, fo, *a, **k)
        data = fi.read()
        fo.write(data[: len(data) // 2])
        fo.flush()
        half.set()
        go.wait(5)
        fo.write(data[len(data) // 2:])
    monkeypatch.setattr(server.os, "link", link)
    monkeypatch.setattr(server.shutil, "copyfileobj", copy)
    lock = WatchedLock()
    monkeypatch.setattr(server, "_library_names_lock", lock)
    staged = lib.folder.parent / "ahorn-staged.mp3"
    staged.write_bytes(new)
    t = threading.Thread(target=server._publish_exact, args=(str(staged), str(lib.folder / "Ahorn.mp3")))
    t.start()
    assert half.wait(5) and lock.locked()
    threading.Thread(target=lambda: lock.waiting.wait(5) and go.set()).start()    # once the batch waits
    end = lib.run()
    assert lock.waiting.is_set()
    t.join(5)
    assert (end["done"], end["failed"]) == (2, 0)
    assert (lib.backup.parent / "Ahorn_original.mp3").read_bytes() == new          # the whole file, not half of it
    assert (lib.folder / "Ahorn.mp3").read_bytes() == b"NORMALIZED" and lib.leftovers() == []


def test_the_replace_and_taking_a_name_away_wait_for_each_other(lib, server, monkeypatch):
    seen, real_replace = [], os.replace

    def replace(a, b, **k):
        if str(b) == str(lib.src):
            seen.append(server._library_names_lock.locked())
        return real_replace(a, b, **k)
    monkeypatch.setattr(server.os, "replace", replace)
    assert lib.run()["done"] == 1 and seen == [True]          # written over only under the lock
    other = lib.folder / "Hund.mp3"
    other.write_bytes(b"dog")
    lock = WatchedLock()
    monkeypatch.setattr(server, "_library_names_lock", lock)
    with lock:
        t = threading.Thread(target=server._archive_one, args=("sound", "Hund.mp3"))
        t.start()
        assert lock.waiting.wait(5) and other.exists()        # it waits
    t.join(5)
    assert not other.exists() and (lib.archive / "Hund.mp3").read_bytes() == b"dog"


def test_a_backup_that_is_a_link_to_the_sound_is_no_backup(lib):
    lib.backup.parent.mkdir(parents=True)
    os.symlink(lib.src, lib.backup)                         # the same bytes, but the replace would take them
    end = lib.run()
    assert end["errors"] == ["Ball.mp3: Die Sicherung ist keine normale Datei, Ton unverändert"]
    assert lib.src.read_bytes() == ORIGINAL and os.path.islink(lib.backup) and lib.loud == []


def test_where_links_do_not_work_there_is_no_backup_and_the_sound_stays(lib, server, monkeypatch):
    real_link = os.link

    def link(src, dst, **k):
        if str(dst).endswith("_original.mp3"):
            raise OSError(18, "Invalid cross-device link")
        return real_link(src, dst, **k)
    monkeypatch.setattr(server.os, "link", link)
    end = lib.run()
    assert end["errors"] == ["Ball.mp3: Keine Sicherung möglich, Ton unverändert"]
    assert lib.src.read_bytes() == ORIGINAL and not lib.backup.exists() and lib.leftovers() == [] and lib.loud == []


def test_a_backup_that_changed_before_the_replace_stops_it(lib):
    def meanwhile(b):
        lib.backup.unlink()
        os.symlink(lib.src, lib.backup)
    lib.meanwhile = meanwhile
    end = lib.run()
    assert end["errors"] == ["Ball.mp3: Die Sicherung passt nicht mehr zum Ton, Ton unverändert"]
    assert lib.src.read_bytes() == ORIGINAL


# ── FUNK-150: _library_names_lock is held only for moments (request handlers wait for it on the event loop) ──

def test_the_bytes_are_compared_outside_the_lock(lib, server, monkeypatch):
    held, real = [], server._same_bytes

    def same(a, b):
        held.append(server._library_names_lock.locked())
        return real(a, b)
    monkeypatch.setattr(server, "_same_bytes", same)
    assert lib.run()["done"] == 1 and held and not any(held)


def test_a_backup_swapped_for_an_equal_copy_after_the_compare_stops_the_replace(lib, server, monkeypatch, tmp_path):
    """Same bytes, another file: what was compared is not there any more, so nothing is written over."""
    calls, real = [], server._same_bytes

    def same(a, b):
        calls.append(b)
        ok = real(a, b)
        if len(calls) == 2:                               # the swap's compare (the first is the backup's own check)
            twin = tmp_path / "twin.mp3"
            twin.write_bytes(lib.backup.read_bytes())
            os.replace(twin, lib.backup)
        return ok
    monkeypatch.setattr(server, "_same_bytes", same)
    end = lib.run()
    assert end["errors"] == ["Ball.mp3: Die Sicherung passt nicht mehr zum Ton, Ton unverändert"]
    assert lib.src.read_bytes() == ORIGINAL


def test_a_copy_where_links_fail_is_made_outside_the_lock_and_linked_in(server, monkeypatch, tmp_path):
    src, folder = tmp_path / "staged.mp3", tmp_path / "lib"
    folder.mkdir()
    src.write_bytes(b"sound" * 1000)
    real_link, real_copy, held = os.link, shutil.copyfileobj, []

    def link(a, b, **k):
        if not str(a).endswith(".part"):
            raise OSError(18, "Invalid cross-device link")          # staging on another file system
        return real_link(a, b, **k)

    def copy(fi, fo, *a, **k):
        held.append(server._library_names_lock.locked())
        return real_copy(fi, fo, *a, **k)
    monkeypatch.setattr(server.os, "link", link)
    monkeypatch.setattr(server.shutil, "copyfileobj", copy)
    server._publish_exact(str(src), str(folder / "Ball.mp3"))
    assert (folder / "Ball.mp3").read_bytes() == src.read_bytes() and held == [False]
    assert sorted(os.listdir(folder)) == ["Ball.mp3"]                 # the hidden copy is gone
    with pytest.raises(FileExistsError):
        server._publish_exact(str(src), str(folder / "Ball.mp3"))
    assert sorted(os.listdir(folder)) == ["Ball.mp3"]


def test_where_no_link_works_at_all_the_copy_is_made_under_the_lock(server, monkeypatch, tmp_path):
    src, folder = tmp_path / "staged.mp3", tmp_path / "lib"
    folder.mkdir()
    src.write_bytes(b"sound")
    held, real_copy = [], shutil.copyfileobj
    monkeypatch.setattr(server.os, "link", lambda a, b, **k: (_ for _ in ()).throw(OSError(1, "Operation not permitted")))

    def copy(fi, fo, *a, **k):
        held.append(server._library_names_lock.locked())
        return real_copy(fi, fo, *a, **k)
    monkeypatch.setattr(server.shutil, "copyfileobj", copy)
    server._publish_exact(str(src), str(folder / "Ball.mp3"))
    assert (folder / "Ball.mp3").read_bytes() == b"sound" and held == [False, True]
    assert sorted(os.listdir(folder)) == ["Ball.mp3"]
