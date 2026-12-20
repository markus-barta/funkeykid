"""Crash-safe settings.json writes (FUNK-67).

Run: python -m pytest tests/ (no Docker needed; the real single-file bind mount
was checked in a Linux container, see the ticket).
"""
import errno
import os
import stat
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import atomicwrite as aw  # noqa: E402


@pytest.fixture
def target(tmp_path):
    path = tmp_path / "settings.json"
    path.write_bytes(b'{"old": true}\n')
    os.chmod(path, 0o640)
    return str(path)


def _leftovers(path):
    folder = os.path.dirname(path)
    return [n for n in os.listdir(folder) if n.startswith(aw.tmp_prefix(path))]


def test_rename_replaces_the_file_atomically(target):
    before = os.stat(target)
    mode, why = aw.replace(target, b'{"new": true}\n')
    after = os.stat(target)
    assert (mode, why) == (aw.RENAME, None)
    assert open(target, "rb").read() == b'{"new": true}\n'
    assert after.st_ino != before.st_ino                 # a new file took its place: never half-written
    assert stat.S_IMODE(after.st_mode) == 0o640           # mode kept (and owner, where allowed)
    assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)
    assert _leftovers(target) == []


@pytest.mark.parametrize("code", [errno.EBUSY, errno.EXDEV])
def test_a_single_file_mount_falls_back_to_writing_in_place(target, monkeypatch, code):
    """Linux refuses to rename over a bind-mounted file with EBUSY (EXDEV elsewhere)."""
    def refuse(src, dst):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(aw.os, "replace", refuse)
    ino = os.stat(target).st_ino
    mode, why = aw.replace(target, b'{"new": true}\n')
    assert mode == aw.IN_PLACE and why.errno == code
    assert open(target, "rb").read() == b'{"new": true}\n'
    assert os.stat(target).st_ino == ino                  # the same file, as a mount needs it
    assert _leftovers(target) == []


def test_any_other_failure_leaves_the_old_file_intact(target, monkeypatch):
    real_fsync = os.fsync

    def disk_full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(aw.os, "fsync", disk_full)
    with pytest.raises(OSError) as e:
        aw.replace(target, b'{"new": true}\n')
    monkeypatch.setattr(aw.os, "fsync", real_fsync)
    assert e.value.errno == errno.ENOSPC
    assert open(target, "rb").read() == b'{"old": true}\n'
    assert _leftovers(target) == []


def test_purge_removes_only_its_own_temp_files(target):
    folder = os.path.dirname(target)
    for name in (".settings.json.abc.tmp", ".settings.json.def.tmp", ".other.tmp", "settings.json.tmp", ".import-x.tmp"):
        open(os.path.join(folder, name), "wb").close()
    own = aw.tmp_prefix(target) + "0" * 16 + ".tmp"
    other = aw.tmp_prefix("another.json") + "1" * 16 + ".tmp"
    for name in (own, other):
        open(os.path.join(folder, name), "wb").close()
    assert aw.purge_temp_files(target) == 3
    assert os.path.isfile(os.path.join(folder, other))
    os.remove(os.path.join(folder, other))
    assert sorted(os.listdir(folder)) == [".import-x.tmp", ".other.tmp", "settings.json", "settings.json.tmp"]


# ── review round 1: a rename is only reported once it is durable ─────────────

def test_a_failing_directory_fsync_is_reported(target, monkeypatch):
    real_fsync = os.fsync
    calls = []

    def fsync(fd):
        calls.append(fd)
        if len(calls) == 2:                                  # 1: the temp file, 2: the directory
            raise OSError(errno.EIO, "Input/output error")
        return real_fsync(fd)

    monkeypatch.setattr(aw.os, "fsync", fsync)
    with pytest.raises(OSError) as e:
        aw.replace(target, b'{"new": true}\n')
    assert e.value.errno == errno.EIO
    assert _leftovers(target) == []


def test_a_directory_that_cannot_be_opened_is_reported(target, monkeypatch):
    real_open = os.open

    def open_(path, flags, *a):
        if os.path.isdir(path):
            raise OSError(errno.EMFILE, "Too many open files")
        return real_open(path, flags, *a)

    monkeypatch.setattr(aw.os, "open", open_)
    with pytest.raises(OSError) as e:
        aw.replace(target, b"x")
    assert e.value.errno == errno.EMFILE


def test_private_mode_applies_from_creation_even_over_a_public_file(target, monkeypatch):
    original = os.open
    created = []

    def observe(path, flags, *args):
        fd = original(path, flags, *args)
        if flags & os.O_CREAT:
            created.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return fd

    monkeypatch.setattr(aw.os, "open", observe)
    for in_place in (False, True):
        if in_place:
            os.unlink(target)     # exercise creation, not the mode of a pre-existing inode
        else:
            os.chmod(target, 0o644)
        aw.replace(target, b"private", in_place, mode=0o600)
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert created == [0o600, 0o600]


def test_required_rename_does_not_attempt_failing_fallback(target, monkeypatch):
    before = open(target, "rb").read()
    attempts = []

    def busy(*args):
        raise OSError(errno.EBUSY, "busy")

    def failing_open(*args, **kwargs):
        attempts.append(args)
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(aw.os, "replace", busy)
    monkeypatch.setattr(aw, "open", failing_open, raising=False)
    with pytest.raises(OSError) as exc:
        aw.replace(target, b"private", require_atomic=True, mode=0o600)
    assert exc.value.errno == errno.EBUSY and not attempts
    with pytest.raises(OSError) as exc:
        aw.replace(target, b"settings")
    assert exc.value.errno == errno.ENOSPC and len(attempts) == 1
    assert open(target, "rb").read() == before and not _leftovers(target)


@pytest.mark.parametrize("size", [213, 214, 250, 251])
def test_temporary_name_fits_even_for_long_media_names(tmp_path, monkeypatch, size):
    target = tmp_path / ("a" * size + ".mp3")
    rename = os.replace

    def observe(src, dst):
        assert os.path.dirname(src) == str(tmp_path)
        assert len(os.fsencode(os.path.basename(src))) < 64
        rename(src, dst)

    monkeypatch.setattr(aw.os, "replace", observe)
    aw.replace(target, b"sound", require_atomic=True)
    assert target.read_bytes() == b"sound" and list(tmp_path.iterdir()) == [target]
