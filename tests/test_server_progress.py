"""Progress wiring in server.py (FUNK-40): which presses count, quiz results, saving, the API.

server.py needs aiohttp; CI installs only the pure-helper dependencies, so these
tests run where aiohttp is present (the lab venv) and are skipped elsewhere.
"""
import asyncio
import json
import os
import sys
import threading
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

pytest.importorskip("aiohttp")
import keymap  # noqa: E402
import progress  # noqa: E402
import server  # noqa: E402


@pytest.fixture
def lp(monkeypatch, tmp_path):
    p = progress.Progress(keymap.LETTER_TARGETS, today=lambda: "2026-11-27")
    monkeypatch.setattr(server, "letter_progress", p)
    monkeypatch.setattr(server, "_progress_saved_rev", 0)
    monkeypatch.setattr(server, "settings", {"active_set": "s", "sets": {"s": {"letters": {}}}, "progress": {}})
    monkeypatch.setattr(server, "SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setattr(server, "startup_time", 0)
    monkeypatch.setattr(server, "sse_broadcast", lambda *a, **k: None)
    played = []
    monkeypatch.setattr(server, "_handle_builtin", played.append)
    monkeypatch.setattr(server, "_run_keymap_action", lambda kid, action: played.append(action))
    monkeypatch.setattr(server, "_active_keymap", lambda pid=None: {})
    p.played = played
    return p


def presses(p):
    return {k: v["presses"] for k, v in p.snapshot()["letters"].items()}


def test_real_letter_and_digit_presses_count(lp):
    server.handle_key("A", "A")
    server.handle_key("ß", "MINUS")
    server.handle_key("7", "7")
    for key, raw in [("ENTER", "ENTER"), ("SPACE", "SPACE"), ("SHIFT_3", "3"), ("RIGHT", "RIGHT")]:
        server.handle_key(key, raw)
    assert presses(lp) == {"A": 1, "ß": 1, "7": 1}
    assert lp.played == ["A", "ß", "7", "ENTER", "SPACE", "SHIFT_3", "RIGHT"]    # every key still plays
    (session,) = lp.export()[1]["sessions"]                                       # FUNK-42: every real key plays on
    assert (session["keys"], session["presses"]) == (7, 3)


def test_the_scissors_key_is_no_press_of_x(lp, monkeypatch):
    # FUNK-107: the BK03's scissors, copy and paste keys send META+X/C/V and play that letter's content
    for key in "XCV":
        server.handle_key(key, key, ("LEFTMETA",))
        server.handle_key(key, key, ("LEFTCTRL",))
    assert presses(lp) == {} and lp.played == ["X", "X", "C", "C", "V", "V"]
    (session,) = lp.export()[1]["sessions"]
    assert (session["keys"], session["presses"]) == (6, 0)                        # the child did play
    server.handle_key("X", "X")                                                   # the letter itself
    server.handle_key("B", "B", ("LEFTMETA",))                                    # a combination that is no key's
    assert presses(lp) == {"X": 1, "B": 1}
    # a plain key's entry that stands in for the scissors does not count either …
    monkeypatch.setattr(server, "_active_keymap", lambda pid=None: {"X": {"action": "letter", "letter": "S"}})
    server.handle_key("X", "X", ("LEFTMETA",))
    assert presses(lp) == {"X": 1, "B": 1}
    # … but a letter assigned to the scissors does, also by an entry for exactly this id
    for kid in ("CUT", "META+X"):
        monkeypatch.setattr(server, "_active_keymap", lambda pid=None, kid=kid: {kid: {"action": "letter", "letter": "S"}})
        server.handle_key("X", "X", ("LEFTMETA",))
    assert presses(lp) == {"X": 1, "B": 1, "S": 2}


def test_test_keys_on_the_parent_page_do_not_count(lp):
    server.handle_key("A", "A", virtual=True)
    server.handle_key("ENTER", "ENTER", virtual=True)
    assert presses(lp) == {} and lp.played == ["A", "ENTER"] and lp.export()[1]["sessions"] == []


@pytest.mark.parametrize("action,want", [
    ({"action": "letter", "letter": "B"}, {"B": 1}),
    ({"action": "letter", "letter": "4"}, {"4": 1}),
    ({"action": "func", "func": "volup"}, {}),
    ({"action": "sound", "file": "x.mp3"}, {}),
    ({"action": "none"}, {}),
])
def test_key_map_letters_count_for_the_letter_they_play(lp, monkeypatch, action, want):
    monkeypatch.setattr(server, "_active_keymap", lambda pid=None: {"CUT": action})
    server.handle_key("CUT", "CUT")
    assert presses(lp) == want and lp.played == [action]


def test_quiz_results_count_from_the_real_keyboard_only(lp):
    server._progress_quiz_result("C", True, True, "keyboard")
    server._progress_quiz_result("C", True, True, "test")
    server._progress_quiz_result("C", True, True, None)
    server._progress_quiz_result("C", False, False, "keyboard")
    c = lp.snapshot()["letters"]["C"]
    assert (c["asked"], c["right"], c["first"], c["streak"]) == (2, 1, 1, 0)


def test_a_broken_counter_never_breaks_a_key(lp, monkeypatch):
    def boom(*a):
        raise RuntimeError("boom")
    monkeypatch.setattr(lp, "press", boom)
    monkeypatch.setattr(lp, "quiz_result", boom)
    monkeypatch.setattr(lp, "key", boom)
    server.handle_key("A", "A")
    server._progress_quiz_result("A", True, True, "keyboard")
    assert lp.played == ["A"]


def test_other_saves_never_see_a_half_updated_copy(lp):
    lp.press("A")
    server._progress_save()
    held = server.settings["progress"]
    lp.press("A")
    assert held["letters"]["A"]["presses"] == 1          # the saved copy is never changed in place


def test_the_loop_pushes_changes_and_new_days_and_saves_every_10_s(lp, monkeypatch, tmp_path):
    sent, saves = [], []
    monkeypatch.setattr(server, "sse_broadcast", lambda event, data: sent.append((event, data["rev"])))
    real = server._progress_save
    monkeypatch.setattr(server, "_progress_save", lambda: saves.append(1) or real())
    state = {"sent": lp.rev, "day": "2026-11-27", "saved_at": 100.0}
    server._progress_tick(state, "2026-11-27", 101.0)
    assert sent == [] and saves == []                  # nothing changed
    lp.press("A")
    server._progress_tick(state, "2026-11-27", 102.0)
    assert sent == [("progress", 1)] and saves == []   # pushed at once, saved later
    server._progress_tick(state, "2026-11-27", 110.0)
    assert sent == [("progress", 1)] and saves == [1] and server._progress_saved_rev == 1
    server._progress_tick(state, "2026-11-27", 125.0)
    assert saves == [1]                                # saved already: no write
    server._progress_tick(state, "2026-11-28", 126.0)
    assert sent == [("progress", 1), ("progress", 1)]  # a new day: the page's "heute" starts again


def test_start_loads_the_saved_counters(lp, monkeypatch):
    started = []
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: type("T", (), {"start": lambda s: started.append(kw["name"])})())
    server.settings["progress"] = {"mastery": 2, "letters": {"A": {"presses": 5, "streak": 2}}, "days": {}}
    server._progress_start()
    snap = lp.snapshot()
    assert snap["mastery"] == 2 and snap["letters"]["A"]["presses"] == 5 and snap["letters"]["A"]["learned"]
    assert server.settings["progress"]["letters"]["A"]["presses"] == 5 and started == ["progress"]


def test_a_failed_set_import_never_undoes_a_progress_save(lp, tmp_path, monkeypatch):
    """A set import whose save fails puts settings.json back as it was. A progress save from
    the keyboard thread meanwhile has to wait for that, or the restore would undo it."""
    lp.press("A")
    server._progress_save()                            # on disk: A pressed once
    real_save, other = server.save_settings, {}

    def save():
        if threading.current_thread() is threading.main_thread() and "t" not in other:
            lp.press("A")                              # the child presses on while the import saves
            other["t"] = threading.Thread(target=server._progress_save)
            other["t"].start()
            other["t"].join(0.3)
            other["waited"] = other["t"].is_alive()
            raise OSError("disk full")                 # the import's save fails
        real_save()

    monkeypatch.setattr(server, "save_settings", save)
    txn = types.SimpleNamespace(rollback=lambda: None, commit=lambda: None)
    monkeypatch.setattr(server.setbundle, "apply", lambda *a: ({"name": "Neu", "letters": {}}, {}, txn))
    monkeypatch.setattr(server.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=10**12))
    monkeypatch.setattr(server, "SOUNDS_DIR", str(tmp_path / "sounds"))
    monkeypatch.setattr(server, "IMAGES_DIR", str(tmp_path / "images"))
    resp = asyncio.run(server._commit_import({"members": {}, "path": "unused", "set": {}}, "", {}, False))
    other["t"].join(2)
    assert resp.status == 500 and other["waited"]
    disk = json.loads((tmp_path / "settings.json").read_text())
    assert disk["progress"]["letters"]["A"]["presses"] == 2 and server._progress_saved_rev == lp.rev
    assert list(disk["sets"]) == ["s"]


# ── API ──────────────────────────────────────────────────────────────────────

class Req:
    def __init__(self, body=None, raw=None):
        self._body, self._raw = body, raw

    async def json(self):
        if self._raw is not None:
            return json.loads(self._raw)
        return self._body


def call(handler, req=None):
    resp = asyncio.run(handler(req or Req()))
    return resp.status, json.loads(resp.body)


def test_api_get(lp):
    lp.press("A")
    status, body = call(server.api_progress_get)
    assert status == 200 and body["letters"]["A"]["presses"] == 1 and body["mastery"] == 3
    assert body["boot"] == lp.boot and body["rev"] == lp.rev


def test_api_config_saves_at_once(lp, tmp_path):
    status, body = call(server.api_progress_config, Req({"mastery": 5}))
    assert status == 200 and body["mastery"] == 5
    assert json.loads((tmp_path / "settings.json").read_text())["progress"]["mastery"] == 5


@pytest.mark.parametrize("req", [Req({"mastery": 0}), Req({"mastery": "5"}), Req({}), Req([5]),
                                 Req(raw="{nope")])
def test_api_config_rejects_bad_input(lp, tmp_path, req):
    status, body = call(server.api_progress_config, req)
    assert status == 400 and body["error"] and lp.mastery == 3
    assert not (tmp_path / "settings.json").exists()


def test_api_reset_clears_and_saves_at_once(lp, tmp_path):
    lp.press("A")
    lp.set_mastery(4)
    status, body = call(server.api_progress_reset)
    assert status == 200 and body["letters"] == {} and body["mastery"] == 4
    saved = json.loads((tmp_path / "settings.json").read_text())["progress"]
    assert saved["letters"] == {} and saved["mastery"] == 4


def test_api_dashboard(lp):
    server.handle_key("A", "A")
    status, body = call(server.api_dashboard_get)
    assert status == 200 and body["boot"] == lp.boot and body["rev"] == lp.rev
    assert body["ranges"]["1"]["presses"] == 1 and body["ranges"]["1"]["keys"] == 1
    assert body["days"][-1]["day"] == "2026-11-27" and len(body["recent"]) == 1


@pytest.mark.parametrize("handler,name,head", [
    (server.api_progress_sessions_csv, "sitzungen", "beginn;ende;minuten;"),
    (server.api_progress_letters_csv, "tasten", "taste;gedrueckt;"),
])
def test_csv_downloads(lp, handler, name, head):
    server.handle_key("Ü", "Ü")
    resp = asyncio.run(handler(Req()))
    assert resp.status == 200 and resp.content_type == "text/csv" and resp.charset == "utf-8"
    disposition = resp.headers["Content-Disposition"]
    assert disposition.startswith(f'attachment; filename="funkeykid-{name}-') and disposition.endswith('.csv"')
    assert resp.headers["Cache-Control"] == "no-store"
    text = resp.body.decode("utf-8")
    assert text.startswith("\ufeff" + head) and text.endswith("\r\n")
    assert len(text.split("\r\n")) == (3 if name == "sitzungen" else len(keymap.LETTER_TARGETS) + 2)


# ── was the spoken word heard (FUNK-141) ─────────────────────────────────────

class Paplay:
    """Plays until it ends by itself (end) or is stopped (terminate). Like the real one it answers 0 to both."""
    def __init__(self, path, code=0):
        self.path, self.code, self.over = path, code, threading.Event()

    def wait(self):
        assert self.over.wait(5)
        return self.code

    def poll(self):
        return self.code if self.over.is_set() else None

    def end(self):
        self.over.set()

    terminate = end


@pytest.fixture
def play(lp, monkeypatch, tmp_path):
    """The real playback up to paplay: ``play.until(n)`` waits until n sounds were started."""
    monkeypatch.undo()                                  # lp's stand-ins for what plays
    sounds = tmp_path / "sounds"
    sounds.mkdir()
    tracks = lambda *kinds: {k: {"file": f"{k}.mp3", "enabled": True, "volume": 100} for k in kinds}
    for k in ("FX", "DE", "EN"):
        (sounds / f"{k}.mp3").write_bytes(b"x")
    entry = lambda word, *kinds: {"id": word, "word": word, "image": "", "enabled": True, "tracks": tracks(*kinds)}
    cfg = {"name": "S", "track_order": [{"kind": "FX", "enabled": True}, {"kind": "DE", "enabled": True},
                                        {"kind": "EN", "enabled": True}],
           "letters": {"A": {"entries": [entry("Affe", "FX", "DE", "EN")]}, "B": {"entries": [entry("Bach", "FX")]},
                       "X": {"entries": [entry("Xylophon", "FX", "DE")]}},
           "numbers": {"1": {"word": "Eins", "backgrounds": [], "tracks": tracks("DE")}}}
    p = progress.Progress(keymap.LETTER_TARGETS, today=lambda: "2026-11-27")
    for name, value in {"letter_progress": p, "settings": {"active_set": "s", "sets": {"s": cfg}, "favorites": []},
                        "SETTINGS_PATH": str(tmp_path / "settings.json"), "startup_time": 0, "SOUNDS_DIR": str(sounds),
                        "current_volume": 50, "display": None, "active_processes": [], "letter_place": {},
                        "last_letter": None, "last_number": None, "number_cycle_index": {}, "_place_set": None,
                        "_heard": None, "_progress_saved_rev": 0, "sse_broadcast": lambda *a, **k: None,
                        "_active_keymap": lambda pid=None: {}}.items():
        monkeypatch.setattr(server, name, value)
    procs = []

    def popen(cmd, **kw):
        procs.append(Paplay(os.path.basename(cmd[-1]), getattr(play, "code", 0)))
        return procs[-1]
    play = types.SimpleNamespace(procs=procs, p=p, cfg=cfg)

    def until(n):
        for _ in range(500):
            if len(procs) >= n:
                return procs[n - 1]
            time.sleep(0.01)
        raise AssertionError([x.path for x in procs])

    def counted(n, h):
        for _ in range(300):
            row = p.export_heard()["days"].get("2026-11-27", {"n": 0, "h": 0})
            if (row["n"], row["h"]) == (n, h):
                break
            time.sleep(0.01)
        time.sleep(0.05)                                # and no more
        row = p.export_heard()["days"].get("2026-11-27", {"n": 0, "h": 0})
        assert (row["n"], row["h"]) == (n, h)
    play.until, play.counted = until, counted
    monkeypatch.setattr(server.subprocess, "Popen", popen)
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: None)
    yield play
    server.stop_all_sounds()
    for x in procs:
        x.end()


def test_a_word_is_heard_once_its_spoken_track_ended(play):
    server.handle_key("A", "A")
    play.until(1).end()                                 # the noise
    play.counted(0, 0)                                  # not known yet
    assert play.until(2).path == "DE.mp3"
    play.until(2).end()
    play.counted(1, 1)
    play.until(3).end()                                 # the second voice changes nothing
    play.counted(1, 1)


@pytest.mark.parametrize("ended", [0, 1])
def test_the_next_key_or_a_stop_cuts_a_word_off(play, ended):
    server.handle_key("A", "A")
    if ended:
        play.until(1).end()
    play.until(1 + ended)
    server.handle_key("A", "A")                         # in the noise, or in the spoken word
    play.counted(1, 0)
    play.until(2 + ended).end()
    play.until(3 + ended)
    server.handle_key("SPACE", "SPACE")
    play.counted(2, 0)


def test_a_cut_after_the_spoken_track_counts_as_heard(play):
    server.handle_key("A", "A")
    for n in (1, 2):
        play.until(n).end()
    play.until(3)                                       # the second voice plays
    server.handle_key("SPACE", "SPACE")
    play.counted(1, 1)


def test_numbers_and_again_count_like_letters(play):
    server.handle_key("1", "1")
    play.until(1).end()
    play.counted(1, 1)
    server.handle_key("ENTER", "ENTER")
    play.until(2)
    server.handle_key("ENTER", "ENTER")
    play.counted(2, 1)
    play.until(3).end()
    play.counted(3, 2)


def test_what_says_nothing_about_the_child_is_not_counted(play, monkeypatch):
    server.handle_key("A", "A", virtual=True)           # a test key
    play.until(1)
    server.handle_key("X", "X", ("LEFTMETA",))          # the scissors play X's word
    play.until(2)
    server.handle_key("B", "B")                         # a noise without a word, cuts those two
    play.until(3)
    server.play_sound_sequence([("jingle", 100)])
    play.until(4)
    play.counted(0, 0)
    monkeypatch.setattr(server, "current_volume", 0)    # muted: cut in the noise, or through to the end
    server.handle_key("A", "A")
    play.until(5)
    server.handle_key("A", "A")
    for n in (6, 7, 8):
        play.until(n).end()
    play.counted(0, 0)
    monkeypatch.setattr(server, "current_volume", 50)
    play.cfg["letters"]["A"]["entries"][0]["tracks"]["DE"]["volume"] = 0
    server.handle_key("A", "A")
    play.until(9)
    server.handle_key("SPACE", "SPACE")
    play.counted(0, 0)


def test_a_sound_that_failed_is_not_counted(play, monkeypatch, capsys):
    play.code = 1                                       # paplay found no device
    server.handle_key("A", "A")
    for n in (1, 2, 3):
        play.until(n).end()
    play.counted(0, 0)
    assert [l for l in capsys.readouterr().out.splitlines() if "paplay" in l] == [
        f"[sound] {k}.mp3: paplay ended with 1" for k in ("FX", "DE", "EN")]
    server.handle_key("B", "B")
    play.until(4)
    play.counted(0, 0)

    def none(*a, **k):
        raise FileNotFoundError("paplay")
    monkeypatch.setattr(server.subprocess, "Popen", none)
    server.handle_key("A", "A")
    play.counted(0, 0)


def test_a_noise_that_failed_does_not_matter(play):
    play.code = 1
    server.handle_key("A", "A")
    play.until(1)                                       # the noise fails
    play.code = 0
    play.until(1).end()
    play.until(2).end()
    play.counted(1, 1)


def test_the_volume_a_spoken_track_was_started_with_decides(play, monkeypatch):
    server.handle_key("1", "1")
    play.until(1)                                       # heard: turned down in the middle, then cut off
    monkeypatch.setattr(server, "current_volume", 0)
    server.handle_key("SPACE", "SPACE")
    play.counted(1, 0)
    server.handle_key("1", "1")
    play.until(2)                                       # muted: turned up in the middle, it stays so
    monkeypatch.setattr(server, "current_volume", 50)
    server.handle_key("SPACE", "SPACE")
    play.counted(1, 0)
    monkeypatch.setattr(server, "current_volume", 0)
    server.handle_key("1", "1")
    play.until(3)
    monkeypatch.setattr(server, "current_volume", 50)
    play.until(3).end()                                 # … also to its end
    play.counted(1, 0)
    server.handle_key("1", "1")
    play.until(4)
    monkeypatch.setattr(server, "current_volume", 0)
    play.until(4).end()
    play.counted(2, 1)


def test_until_the_spoken_track_starts_the_volume_at_the_press_counts(play, monkeypatch):
    server.handle_key("A", "A")
    play.until(1)                                       # cut off in the noise, whatever the volume is by then
    monkeypatch.setattr(server, "current_volume", 0)
    server.handle_key("SPACE", "SPACE")
    play.counted(1, 0)
    server.handle_key("A", "A")
    play.until(2)                                       # pressed while muted, turned up, cut off in the noise
    monkeypatch.setattr(server, "current_volume", 50)
    server.handle_key("SPACE", "SPACE")
    play.counted(1, 0)
    monkeypatch.setattr(server, "current_volume", 0)
    server.handle_key("A", "A")
    play.until(3)                                       # turned up in the noise: the word is heard
    monkeypatch.setattr(server, "current_volume", 50)
    for n in (3, 4, 5):
        play.until(n).end()
    play.counted(2, 1)


def test_a_player_that_cannot_start_counts_nothing_whatever_comes_next(play, monkeypatch):
    real = server._sequences.pop

    class Sequences(dict):                              # a stop comes while the failed sequence ends
        def pop(self, *a):
            server.stop_all_sounds()
            return real(*a)
    monkeypatch.setattr(server, "_sequences", Sequences())

    def none(*a, **k):
        raise FileNotFoundError("paplay")
    monkeypatch.setattr(server.subprocess, "Popen", none)
    server.handle_key("A", "A")
    play.counted(0, 0)


def test_a_test_key_after_a_real_one_is_not_taken_for_one(play, monkeypatch):
    def boom(key):
        raise RuntimeError("boom")
    with monkeypatch.context() as m:
        m.setattr(server, "_handle_builtin", boom)
        with pytest.raises(RuntimeError):
            server.handle_key("A", "A")
    assert server._word_counter() is None               # also after a press that failed
    server.handle_key("A", "A")
    play.until(1)
    assert server._word_counter() is None
    server.handle_key("A", "A", virtual=True)
    play.counted(1, 0)
    for n in (2, 3, 4):
        play.until(n).end()
    play.counted(1, 0)


def test_a_counter_that_fails_stops_no_sound(play, monkeypatch):
    def boom(heard):
        raise RuntimeError("boom")
    monkeypatch.setattr(play.p, "word", boom)
    server.handle_key("A", "A")
    for n in (1, 2, 3):
        play.until(n).end()
    monkeypatch.setattr(server, "_progress_word", boom)
    server.handle_key("A", "A")
    for n in (4, 5, 6):
        play.until(n).end()


def test_heard_words_are_saved_loaded_and_reset_with_the_progress(play, tmp_path, monkeypatch):
    play.p.word(True)
    assert server._progress_save()
    want = {"version": 1, "since": "2026-11-27", "days": {"2026-11-27": {"n": 1, "h": 1}}}
    assert json.loads((tmp_path / "settings.json").read_text())["heard"] == want
    play.p.word(False)
    assert server.settings["heard"] == want             # the saved copy is never changed in place
    server._progress_save()
    started = []
    q = progress.Progress(keymap.LETTER_TARGETS, today=lambda: "2026-11-27")
    monkeypatch.setattr(server, "letter_progress", q)
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: type("T", (), {"start": lambda s: started.append(1)})())
    server._progress_start()
    assert q.export_heard()["days"] == {"2026-11-27": {"n": 2, "h": 1}} and started == [1]
    monkeypatch.undo()


def test_the_heard_words_exist_from_the_start(lp, monkeypatch):
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: type("T", (), {"start": lambda s: None})())
    server._progress_start()
    assert server.settings["heard"] == {"version": 1, "since": None, "days": {}}


def test_a_reset_by_the_page_clears_the_heard_words(lp):
    lp.word(True)
    server._progress_save()
    status, _ = call(server.api_progress_reset)
    assert status == 200 and server.settings["heard"] == {"version": 1, "since": None, "days": {}}
