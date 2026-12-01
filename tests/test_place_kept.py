"""The place in the words, and what "Nochmal" plays again, across a restart (FUNK-139)."""
import io
import json
import os
import subprocess
import sys
import threading

import pytest

import atomicwrite
import server
from test_place import entry, number, press, st, words_of          # noqa: F401  (st is the fixture)

FRESH = {"letter_place": {}, "last_letter": None, "number_cycle_index": {}, "last_number": None, "_heard": None,
         "_place_set": None, "_place_saved": None}


@pytest.fixture(autouse=True)
def kept(st, monkeypatch, tmp_path):
    path = tmp_path / "place.json"
    monkeypatch.setattr(server, "PLACE_PATH", str(path))
    for name, value in FRESH.items():
        monkeypatch.setattr(server, name, value if not isinstance(value, dict) else {})
    server._place_load()
    return path


def restart(kept=True):
    """The process ends (its place written, unless it crashed) and starts again."""
    if kept:
        server._place_save()
    for name, value in FRESH.items():
        setattr(server, name, value if not isinstance(value, dict) else {})
    server._place_load()


def key_sound(**extra):
    action = {"action": "imgsound", "file": "hupe.mp3", "volume": 120, "image": "hupe.png", "word": "Hupe", **extra}
    server._run_keymap_action("F1", action)
    return action


# ── what was heard last ──────────────────────────────────────────────────────

@pytest.mark.parametrize("keys, word", [(["A"], "Affe"), (["A", "A"], "Apfel"), (["B", "RIGHT"], "Baum"), (["Ö"], "Öl"),
                                        (["5"], "fünf/5a.png"), (["5", "5"], "fünf/5b.png"), (["6"], "sechs"),
                                        (["A", "5", "A"], "Apfel"), (["A", "SPACE"], "Affe"), (["A", "EQUAL"], "Affe")])
def test_enter_repeats_what_was_heard_before_the_restart(st, keys, word):
    press(*keys)
    restart()
    assert press("ENTER", "ENTER") == [word, word]
    restart()
    assert press("ENTER") == [word]


def test_enter_repeats_a_keys_own_sound(st):
    key_sound()
    restart()
    server.sounds.clear()
    assert press("ENTER") == ["Hupe/hupe.png"]
    assert server.sounds == [[(os.path.join(server.SOUNDS_DIR, "hupe.mp3"), 120)]]


def test_enter_repeats_a_random_sound(st):
    words_of(st, "A")[0]["tracks"] = {"FX": {"file": "klick.mp3", "enabled": True}}
    server._play_random_sound()
    before = list(server.sounds)
    restart()
    server.sounds.clear()
    press("ENTER")
    assert server.sounds == before == [[os.path.join(server.SOUNDS_DIR, "klick.mp3")]]


def test_a_random_sound_that_is_gone_is_not_repeated(st):
    words_of(st, "A")[0]["tracks"] = {"FX": {"file": "klick.mp3", "enabled": True}}
    server._play_random_sound()
    server._place_save()
    os.rename(os.path.join(server.SOUNDS_DIR, "klick.mp3"), os.path.join(server.SOUNDS_DIR, "anders.mp3"))
    restart(kept=False)
    server.sounds.clear()
    assert press("ENTER") == [] and server.sounds == []


def test_a_favorite_is_what_was_heard(st):
    st["favorites"] = [{"set": "eins", "letter": "A", "id": "id-Auto", "entry_index": 2}]
    assert press("SHIFT_1") == ["Auto"]
    restart()
    assert press("ENTER", "A") == ["Auto", "Affe"]


def test_with_nothing_heard_enter_says_so_in_the_log(st, capsys):
    assert press("ENTER") == []
    assert "[key] nothing to play again" in capsys.readouterr().out
    assert press("A", "ENTER") == ["Affe", "Affe"]
    assert "nothing to play again" not in capsys.readouterr().out


def test_tab_marks_the_word_heard_before_the_restart(st):
    press("B", "RIGHT")
    restart()
    press("TAB")
    assert [f["id"] for f in st["favorites"]] == ["id-Baum"]


# ── the place ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("before, after", [
    (["A"], ["A", "A", "A"]), (["A", "A", "B"], ["A", "A", "B"]), (["A", "A"], ["RIGHT", "RIGHT", "LEFT"]),
    (["B", "RIGHT"], ["RIGHT", "RIGHT"]), (["B"], ["DOWN", "UP", "UP"]), (["5"], ["5", "5", "5"]),
    (["5", "5", "6"], ["5", "5"]), (["6", "A", "5"], ["6", "A", "5"]), ([], ["RIGHT", "A"]), ([], ["LEFT", "5"])])
def test_a_restart_makes_no_difference(st, before, after):
    press(*before)
    expected = press(*after)
    for name, value in FRESH.items():
        setattr(server, name, value if not isinstance(value, dict) else {})
    press(*before)
    restart()
    assert press(*after) == expected


def test_the_word_is_found_again_after_an_edit(st):
    press("A", "A")
    server._place_save()
    words_of(st, "A").insert(0, entry("Aal"))
    restart(kept=False)
    assert press("ENTER", "A") == ["Apfel", "Auto"]


def test_a_word_that_is_gone_is_not_repeated_and_its_place_stays(st):
    press("A", "A")
    server._place_save()
    words_of(st, "A").pop(1)
    restart(kept=False)
    assert press("ENTER", "A") == ["Auto"]


# ── it belongs to one set ────────────────────────────────────────────────────

def test_after_a_set_switch_everything_begins_anew_also_after_a_restart(st):
    press("A", "A", "5", "5")
    server._activate_next_set()
    restart()
    assert press("ENTER", "A", "5") == ["ant", "five/x.png"]


def test_a_place_of_another_set_is_not_taken_over(st, kept, capsys):
    press("A", "A")
    server._place_save()
    st["active_set"] = "zwei"
    restart(kept=False)
    assert "of another set" in capsys.readouterr().out
    assert press("ENTER", "A") == ["ant"]
    restart()
    assert press("ENTER") == ["ant"]


def test_back_in_the_old_set_begins_anew_too(st):
    press("A", "A")
    restart()
    server._activate_next_set()
    server._activate_next_set()
    assert st["active_set"] == "eins"
    restart()
    assert press("ENTER", "A") == ["Affe"]


# ── when it is written ───────────────────────────────────────────────────────

def writes(monkeypatch):
    out = []
    real = atomicwrite.replace

    def replace(path, payload, **kw):
        if path == server.PLACE_PATH:
            assert not server._place_lock.locked()          # a key press never waits for the disk
            out.append(json.loads(payload))
        return real(path, payload, **kw)
    monkeypatch.setattr(atomicwrite, "replace", replace)
    return out


def test_the_loop_writes_at_once_and_then_every_ten_seconds(st, monkeypatch):
    out, state = writes(monkeypatch), {}
    server._place_tick(state, 100)
    assert out == []                                # nothing was pressed
    press("A")
    server._place_tick(state, 101)
    press("A")
    for now in (102, 105, 110.9):
        server._place_tick(state, now)
    assert len(out) == 1 and out[0]["heard"] == ["word", "A", "id-Affe", 0]
    server._place_tick(state, 111)
    for now in (112, 121, 131, 200):
        server._place_tick(state, now)
    assert len(out) == 2 and out[1]["heard"] == ["word", "A", "id-Apfel", 1]
    press("ENTER", "SPACE")
    server._place_tick(state, 300)
    assert len(out) == 2                            # nothing has moved


def test_a_start_writes_nothing(st, monkeypatch, kept):
    press("A")
    restart()
    out = writes(monkeypatch)
    server._place_tick({}, 100)
    assert out == []
    st["active_set"] = "zwei"
    restart(kept=False)
    server._place_tick({}, 100)
    assert out == []


def test_a_write_that_fails_is_tried_again(st, monkeypatch, kept):
    def full(path, payload, **kw):
        raise OSError(28, "No space left on device")
    press("A")
    state = {}
    with monkeypatch.context() as m:
        m.setattr(atomicwrite, "replace", full)
        with pytest.raises(OSError):
            server._place_tick(state, 100)
        server._place_tick(state, 101)              # not on every round
    server._place_tick(state, 110)
    assert json.loads(kept.read_bytes())["letter"] == "A"


def test_a_failed_write_never_ends_the_stop(st, monkeypatch, capsys):
    press("A")

    def full(path, payload, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(atomicwrite, "replace", full)
    server._place_keep()
    assert "[place] not saved" in capsys.readouterr().out


def test_sigterm_writes_the_place(st, monkeypatch, kept):
    class Gone(BaseException):
        pass

    def gone(code):
        raise Gone()
    monkeypatch.setattr(server.os, "_exit", gone)
    monkeypatch.setattr(server, "_ai_log_flush", lambda t: True)
    monkeypatch.setattr(server, "_costs_persist", lambda: None)
    press("B", "B")
    with pytest.raises(Gone):
        server._on_sigterm()
    assert json.loads(kept.read_bytes())["heard"] == ["word", "B", "id-Baum", 1]


def test_the_stop_waits_only_a_moment_for_a_write_under_way(st, monkeypatch):
    press("A")
    real = server._place_save
    monkeypatch.setattr(server, "_place_save", lambda timeout=-1: real(timeout=min(timeout, 0.05) if timeout >= 0 else timeout))
    with server._place_write_lock:
        server._place_keep()                        # comes back
    assert server._place_save() is True


def test_a_press_while_it_is_written_is_heard_and_written_later(st, monkeypatch, kept):
    real, inside, go = atomicwrite.replace, threading.Event(), threading.Event()

    def slow(path, payload, **kw):
        inside.set()
        assert go.wait(5)
        return real(path, payload, **kw)
    monkeypatch.setattr(atomicwrite, "replace", slow)
    press("A")
    t = threading.Thread(target=server._place_save)
    t.start()
    assert inside.wait(5)
    assert press("A", "B") == ["Apfel", "Ball"]
    go.set()
    t.join(5)
    assert json.loads(kept.read_bytes())["letter"] == "A"
    assert server._place_save() is True and json.loads(kept.read_bytes())["letter"] == "B"


# ── what the file may hold ───────────────────────────────────────────────────

GOOD = {"version": 1, "set": "eins", "heard": ["word", "A", "id-Apfel", 1], "letter": "A",
        "place": {"A": ["id-Apfel", 1]}, "digit": "5", "pictures": {"5": 1}}
EVERY_KEY = ["ENTER", "TAB", "RIGHT", "LEFT", "UP", "DOWN", "A", "B", "Ö", "5", "6", "SHIFT_1", "SPACE"]


def test_a_good_file_is_taken_over(st, kept):
    kept.write_text(json.dumps(GOOD))
    restart(kept=False)
    assert press("ENTER", "5", "A", "A") == ["Apfel", "fünf/5c.png", "Auto", "Affe"]


BAD_FILES = [b"", b"{", b"null", b"[]", b"42", b'"x"', b"\xff\xfe\x00", b"[" * 100_000, b'{"version": 2}', b'{"version": true}',
             b'{"version": 1}', b" " * (server.PLACE_BYTES_MAX + 10), json.dumps({**GOOD, "version": 2}).encode(),
             json.dumps({**GOOD, "set": None}).encode(), json.dumps({**GOOD, "set": ["eins"]}).encode(),
             json.dumps({**GOOD, "set": "gibtsnicht"}).encode()]


@pytest.mark.parametrize("raw", BAD_FILES, ids=range(len(BAD_FILES)))
def test_a_file_that_is_no_place_is_ignored(st, kept, raw):
    kept.write_bytes(raw)
    restart(kept=False)
    assert press("ENTER") == [] and press("A") == ["Affe"]
    restart()
    assert press("ENTER") == ["Affe"]


ODD = [None, True, False, -1, 0, 1.5, 10 ** 400, 1e308, "", "A", "x" * 5000, [], [[]], {}, {"A": 1}, {"A": ["id", -1]},
       {"A": ["id", True]}, {"A": [["id"], 1]}, {"A": ["id", 10 ** 400]}, {"A": [None, 1.0]}, {"A": ["id", 1, 2]}, {"": ["id", 1]},
       ["word"], ["word", "A"], ["word", "A", None, None], ["word", ["A"], "id", 1], ["word", "A", "id", 10 ** 400],
       ["number"], ["number", "x", "a"], ["number", ["5"], "a"], ["number", "5", None], ["key"], ["key", "F1", None],
       ["key", "F1", {"action": "func", "func": "quiz"}], ["key", "F1", {"action": "letter", "letter": "A"}],
       ["key", "F1", {"action": "sound", "file": "../settings.json"}], ["key", "F1", {"action": "sound", "file": "/etc/passwd"}],
       ["key", "", {"action": "sound", "file": "hupe.mp3"}], ["key", 5, {"action": "sound", "file": "hupe.mp3"}],
       ["random"], ["random", None], ["random", ["hupe.mp3"]], ["random", "../settings.json"], ["random", "/etc/passwd"],
       ["random", "gibtsnicht.mp3"], ["random", "."], ["random", "a\x00b"], ["random", "./hupe.mp3"], ["quatsch", "A"]]


@pytest.mark.parametrize("field", ["heard", "letter", "place", "digit", "pictures"])
@pytest.mark.parametrize("value", ODD, ids=range(len(ODD)))
def test_no_odd_value_breaks_a_key_or_leaves_the_sounds(st, kept, field, value):
    kept.write_text(json.dumps({**GOOD, field: value}))
    restart(kept=False)
    if field == "heard":
        assert server._heard is None
    server.sounds.clear()
    press(*EVERY_KEY)
    press(*reversed(EVERY_KEY))
    for files in server.sounds:
        for f in files:
            assert os.path.dirname(f[0] if isinstance(f, tuple) else f) == server.SOUNDS_DIR
    restart()


HALF = [["word", "\ud800", None, 0], ["word", "A", "\udfff", 0], ["number", "5", "\ud800"], ["key", "\ud800", {"action": "sound", "file": "hupe.mp3"}],
        ["key", "F1", {"action": "sound", "file": "\ud800.mp3"}],
        ["key", "F1", {"action": "imgsound", "file": "hupe.mp3", "image": "\ud800.png", "word": "\ud800"}], ["random", "\ud800.mp3"]]


@pytest.mark.parametrize("field, value", [("heard", h) for h in HALF] + [
    ("place", {"\ud800": ["id", 1]}), ("letter", "\ud800"), ("set", "\ud800"), ("digit", "\ud800")], ids=range(len(HALF) + 4))
def test_half_characters_break_neither_the_start_nor_a_key(st, kept, monkeypatch, field, value):
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding="utf-8"))     # as in the container
    kept.write_text(json.dumps({**GOOD, field: value}))
    restart(kept=False)
    press(*EVERY_KEY)
    press("ENTER")
    restart()


def test_a_start_that_fails_leaves_the_place_as_it_is(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "settings.json").write_text("{")
    (data / "place.json").write_text(json.dumps(GOOD))
    run = subprocess.run([sys.executable, "-c", "import server; server.main()"], cwd=os.path.dirname(os.path.abspath(server.__file__)),
                         env={**os.environ, "FUNKEYKID_DATA": str(data), "FUNKEYKID_PORT": "0"}, capture_output=True, timeout=60)
    assert run.returncode == 1 and b"JSONDecodeError" in run.stderr
    assert json.loads((data / "place.json").read_bytes()) == GOOD


def test_a_letter_without_its_place_is_left_out(st, kept):
    kept.write_text(json.dumps({**GOOD, "letter": "B"}))
    restart(kept=False)
    assert server.last_letter is None and press("RIGHT") == ["Affe"]


def test_the_file_holds_no_path_and_is_ascii(st, kept):
    words_of(st, "Ö")[0]["id"] = "öl \ud800"
    press("Ö")
    server._place_save()
    kept.read_bytes().decode("ascii")
    server._heard = ("random", "/somewhere/else.mp3")
    server._place_save()
    assert json.loads(kept.read_bytes())["heard"] is None
    restart()
    assert press("RIGHT") == ["Affe"]


def test_a_sound_held_by_enter_stays_held_after_a_restart(st):
    key_sound()
    restart()
    assert "hupe.mp3" in server._referenced_names(list(server._heard or ()))
