"""Key map wiring in server.py (FUNK-106): a press in another keyboard mode finds its key.

server.py needs aiohttp; these tests run where aiohttp is present and are skipped elsewhere.
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

pytest.importorskip("aiohttp")
import keymap  # noqa: E402
import profiles  # noqa: E402
import progress  # noqa: E402
import server  # noqa: E402

VOL = {"action": "func", "func": "volup"}
NONE = {"action": "none"}


@pytest.fixture
def sv(monkeypatch):
    st = {"keyboard_profile": "acme-bk03", "keymaps": {"acme-bk03": {}}, "keyboard_profiles": {},
          "active_set": "s", "sets": {"s": {"letters": {}}}}
    monkeypatch.setattr(server, "settings", st)
    monkeypatch.setattr(server, "startup_time", 0)
    monkeypatch.setattr(server, "keymap_seen_unassigned", {})
    monkeypatch.setattr(server, "keyboard_seen", {})
    monkeypatch.setattr(server, "_progress_press", lambda *a, **k: None)
    monkeypatch.setattr(server, "letter_progress", progress.Progress(keymap.LETTER_TARGETS))
    # the map as the server has it now: a write replaces it (FUNK-111)
    sv = type("S", (), {"map": property(lambda self: st["keymaps"]["acme-bk03"])})()
    sv.st, sv.played, sv.events = st, [], []
    monkeypatch.setattr(server, "sse_broadcast", lambda name, data: sv.events.append((name, data)))
    monkeypatch.setattr(server, "_handle_builtin", sv.played.append)
    monkeypatch.setattr(server, "_run_keymap_action", lambda kid, action: sv.played.append((kid, action)))
    return sv


def press(sv, key, mods=(), **kw):
    server.handle_key(key, key, mods, **kw)
    (name, data) = sv.events[-1]
    assert name == "rawkey"
    return data


def seen():
    return [u["id"] for u in server._keymap_payload()["seen_unassigned"]]


def test_an_assignment_on_the_scissors_fires_for_what_the_keyboard_sends(sv):
    sv.map["CUT"] = VOL
    for mods, want in [((), "CUT"), (("LEFTMETA",), "CUT")]:
        d = press(sv, "CUT" if not mods else "X", mods)
        assert sv.played[-1] == (want, VOL) and d["matched"] == "CUT" and d["stand_in"] is False
    d = press(sv, "X", ("LEFTCTRL",))
    assert sv.played[-1] == ("CUT", VOL) and (d["id"], d["code"], d["matched"]) == ("CTRL+X", "CUT", "CUT")
    press(sv, "X")                       # the letter itself is not the scissors
    assert sv.played[-1] == "X" and seen() == []


def test_an_entry_for_the_combination_wins(sv):
    sv.map.update({"CUT": VOL, "META+X": NONE})
    d = press(sv, "X", ("LEFTMETA",))
    assert sv.played[-1] == ("META+X", NONE) and d["matched"] == "META+X" and d["stand_in"] is False


def test_without_an_entry_the_letter_answers_and_the_key_is_listed(sv):
    d = press(sv, "X", ("LEFTMETA",))
    assert sv.played == ["X"]            # as before FUNK-106
    assert (d["code"], d["stand_in"], d["unassigned"]) == ("CUT", True, False)
    press(sv, "X", ("LEFTCTRL",))
    press(sv, "BACKSLASH")
    assert seen() == ["CUT", "BACKSLASH"]          # under the key, once, the most pressed first
    assert server.keyboard_seen.keys() == {"META+X", "CTRL+X", "BACKSLASH"}
    # a plain letter's own entry stands in as well: the scissors still have none
    sv.map["X"] = NONE
    assert press(sv, "X", ("LEFTMETA",))["stand_in"] is True


def test_another_mode_without_an_entry_stays_listed(sv):
    sv.map["META+X"] = VOL               # only for one mode
    press(sv, "X", ("LEFTMETA",))
    assert seen() == []
    assert press(sv, "X", ("LEFTCTRL",))["stand_in"] is True
    assert seen() == ["CUT"]             # Ctrl+X still plays the letter
    sv.map["CUT"] = VOL
    assert seen() == []


def test_the_list_belongs_to_the_active_profile(sv):
    press(sv, "X", ("LEFTMETA",))
    press(sv, "BACKSLASH")
    sv.st["keyboard_profile"] = "pc-de"
    assert seen() == ["BACKSLASH"]       # there META+X is no scissors key, it just plays X
    sv.st["keyboard_profile"] = "acme-bk03"
    assert sorted(seen()) == ["BACKSLASH", "CUT"]


def counted():
    return {u["id"]: u["n"] for u in server._keymap_payload()["seen_unassigned"]}


def test_real_presses_without_effect_are_counted_and_outlive_a_restart(sv, monkeypatch):
    for _ in range(3):
        press(sv, "BACKSLASH")
    press(sv, "X", ("LEFTMETA",))
    press(sv, "X", ("LEFTCTRL",))            # the same key in another mode
    press(sv, "X")                           # the letter has an effect
    assert counted() == {"BACKSLASH": 3, "CUT": 2} and seen() == ["BACKSLASH", "CUT"]
    again = progress.Progress(keymap.LETTER_TARGETS)
    again.load(json.loads(json.dumps(server.letter_progress.export()[1])))
    monkeypatch.setattr(server, "letter_progress", again)
    monkeypatch.setattr(server, "keymap_seen_unassigned", {})
    assert counted() == {"BACKSLASH": 3, "CUT": 2}
    sv.map["BACKSLASH"] = VOL
    press(sv, "BACKSLASH")
    assert counted() == {"CUT": 2}           # it has a function now: neither listed nor counted
    del sv.map["BACKSLASH"]
    assert counted() == {"BACKSLASH": 3, "CUT": 2}
    server.letter_progress.reset()
    assert counted() == {}


def test_a_key_that_was_pressed_is_no_guess_after_a_restart(sv, monkeypatch):
    """FUNK-136: before, only the presses of this run confirmed a guessed code."""
    times = iter(range(1_796_000_000, 1_796_000_100))
    monkeypatch.setattr(server.letter_progress, "_now", lambda: next(times))
    press(sv, "BACKSLASH")
    press(sv, "X", ("LEFTMETA",))
    press(sv, "B")                                              # a letter: confirmed in this run only
    assert server._keymap_payload()["seen_codes"] == ["BACKSLASH", "META+X", "B"]
    monkeypatch.setattr(server, "keyboard_seen", {})            # a restart
    assert server._keymap_payload()["seen_codes"] == ["BACKSLASH", "META+X"]
    press(sv, "BACKSLASH")
    assert server._keymap_payload()["seen_codes"] == ["META+X", "BACKSLASH"]      # the newest last, each once
    press(sv, "BACKSLASH", virtual=True)
    server.letter_progress.reset()
    assert server._keymap_payload()["seen_codes"] == ["BACKSLASH"]


def test_virtual_presses_are_listed_but_never_counted(sv):
    press(sv, "BACKSLASH", virtual=True)
    assert counted() == {"BACKSLASH": 0} and server.letter_progress.silent_keys() == {}
    press(sv, "BACKSLASH")
    assert counted() == {"BACKSLASH": 1}


def test_the_count_is_there_when_the_page_hears_of_the_press(sv, monkeypatch):
    counts = []
    monkeypatch.setattr(server, "sse_broadcast", lambda name, data: counts.append((name, counted())))
    server.handle_key("BACKSLASH", "BACKSLASH")
    assert counts == [("rawkey", {"BACKSLASH": 1})]


def test_an_entry_for_the_plain_key_is_an_effect_for_ordinary_combinations(sv):
    press(sv, "BACKSLASH", ("LEFTMETA",))
    assert seen() == ["META+BACKSLASH"]
    sv.map["BACKSLASH"] = VOL
    assert seen() == []


def dry(kid, **q):
    class R:
        match_info = {"key_id": kid}
        query = {"dry": "1", **q}
    return json.loads(asyncio.run(server.api_press(R())).body)


def test_dry_press_tells_what_is_left_without_an_entry(sv):
    sv.map.update({"CUT": VOL, "X": NONE})
    assert dry("META+X")["matched"] == "CUT"
    left = dry("META+X", without="CUT")
    assert (left["matched"], left["describe"]) == ("X", "Nichts")      # resetting the scissors leaves X's entry
    del sv.map["X"]
    left = dry("META+X", without="CUT")
    assert (left["matched"], left["default"]) == (None, "Buchstabe X (Set-Inhalt)")
    assert sv.played == [] and sv.events == []


@pytest.mark.parametrize("kid", ["CUT", "META+X"])
def test_the_list_forgets_a_key_once_it_is_assigned(sv, kid):
    press(sv, "X", ("LEFTMETA",))
    assert seen() == ["CUT"]
    sv.map[kid] = VOL
    assert seen() == []


def test_a_combination_outside_the_profile_is_what_it_was(sv):
    sv.st["keyboard_profile"] = next(p for p in profiles.BUILTIN if p != "acme-bk03")
    d = press(sv, "X", ("LEFTMETA",))
    assert (d["code"], d["stand_in"]) == (None, False) and sv.played == ["X"] and seen() == []
    assert d["profile"] == sv.st["keyboard_profile"]         # learn mode binds a press to it
    sv.st["keyboard_profile"] = "acme-bk03"
    d = press(sv, "B", ("LEFTMETA",))
    assert d["code"] is None and sv.played[-1] == "B"


def test_a_press_belongs_to_the_keyboard_it_was_made_on(sv, monkeypatch):
    real = server.keymap.resolve

    def switch_meanwhile(*a, **k):                       # another browser switches while the press is handled
        out = real(*a, **k)
        sv.st["keyboard_profile"] = "pc-de"
        return out
    monkeypatch.setattr(server.keymap, "resolve", switch_meanwhile)
    sv.map["CUT"] = VOL
    d = press(sv, "X", ("LEFTMETA",))
    assert (d["profile"], d["code"], d["matched"], d["stand_in"]) == ("acme-bk03", "CUT", "CUT", False)
    monkeypatch.setattr(server.keymap, "resolve", real)
    d = press(sv, "X", ("LEFTMETA",))
    assert (d["profile"], d["code"], d["matched"]) == ("pc-de", None, None)


def test_a_vanished_profile_is_no_error(sv):
    assert server._key_aliases("custom-gone") == {} and server._active_keymap("custom-gone") == {}


class Post:
    def __init__(self, body, **query):
        self.body, self.query = body, query

    async def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def apply(body, **query):
    req = Post(body, **(query or {"profile": "acme-bk03"}))
    r = asyncio.run(server._save_errors(req, server.api_apply_suggestions))      # as the app answers
    return r.status, json.loads(r.body)


def shown(*ids, **more):
    prof = profiles.get(server._keymap_profile(), server._custom_profiles())
    acts = {k["code"]: k["suggest"] for k in profiles.iter_keys(prof) if k.get("suggest")}
    return {"suggestions": {**{i: dict(acts[i]) for i in ids}, **more}}


def offered():
    return [s["id"] for s in server._keymap_payload()["suggestions"]]


BK03 = ["PREVIOUSSONG", "PLAYPAUSE", "NEXTSONG", "MUTE", "VOLUMEDOWN", "VOLUMEUP"]


@pytest.fixture
def saves(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "save_settings", lambda: calls.append(1))
    return calls


def test_open_suggestions_are_offered_and_nothing_is_assigned_by_itself(sv):
    (first, *_) = server._keymap_payload()["suggestions"]
    assert offered() == BK03 and sv.map == {} and first["name"] == "Zurückspulen" and first["describe"] == "Voriger Ton"
    sv.map["MUTE"] = NONE                                   # assigned, whatever to
    sv.map["VOLUMEUP"] = VOL
    assert offered() == ["PREVIOUSSONG", "PLAYPAUSE", "NEXTSONG", "VOLUMEDOWN"]
    sv.st["keyboard_profile"] = "pc-de"
    assert "MUTE" not in offered()                          # another keyboard has its own


def test_an_entry_for_another_id_of_the_key_counts(sv):
    prof = profiles.duplicate(profiles.BUILTIN["acme-bk03"], "custom-k", "K")
    key = next(k for k in profiles.iter_keys(prof) if k["slot"] == "mute")
    key["also"] = ["META+M"]
    key_next = next(k for k in profiles.iter_keys(prof) if k["slot"] == "next")
    key_next["also"] = ["CTRL+SPACE"]                      # built in: stop
    key_vol = next(k for k in profiles.iter_keys(prof) if k["slot"] == "vold")
    key_vol["code"] = "EQUAL"                               # built in: louder
    open_ = [k["code"] for k, _ in server._open_suggestions(prof, {"META+M": NONE})]
    assert "MUTE" not in open_ and "EQUAL" not in open_ and "NEXTSONG" not in open_ and "VOLUMEUP" in open_


def test_a_plain_keys_entry_counts_for_a_combination(sv, saves):
    prof = profiles.duplicate(profiles.BUILTIN["acme-bk03"], "custom-k", "K")
    prof = profiles.edit_key(prof, "mute", {"code": "CTRL+VOLUMEUP"})
    sv.st["keyboard_profiles"] = {"custom-k": prof}
    sv.st["keyboard_profile"] = "custom-k"
    sv.st["keymaps"]["custom-k"] = {}
    server._customs_cache = None
    try:
        assert "CTRL+VOLUMEUP" in offered()
        page = shown("CTRL+VOLUMEUP", "VOLUMEDOWN")
        sv.st["keymaps"]["custom-k"]["VOLUMEUP"] = VOL       # meanwhile: Ctrl+VOLUMEUP now plays it, too
        assert "CTRL+VOLUMEUP" not in offered()
        assert apply(page, profile="custom-k")[1]["applied"] == ["VOLUMEDOWN"]
    finally:
        server._customs_cache = None


def test_apply_assigns_what_is_still_open_in_one_write(sv, saves):
    sv.map["MUTE"] = NONE                                   # assigned elsewhere after the page was loaded
    status, d = apply(shown(*BK03, CUT=VOL, nonsense=VOL))
    assert status == 200 and d["applied"] == sorted(set(BK03) - {"MUTE"}) and saves == [1]
    assert sv.map["MUTE"] == NONE and sv.map["VOLUMEUP"] == {"action": "func", "func": "volup"} and "CUT" not in sv.map
    assert d["suggestions"] == [] and offered() == []
    assert apply(shown(*BK03))[1]["applied"] == [] and saves == [1]      # nothing open: nothing written
    del sv.map["VOLUMEUP"]                                  # reset: offered again
    assert offered() == ["VOLUMEUP"]
    built_in = next(k for k in profiles.iter_keys(profiles.BUILTIN["acme-bk03"]) if k["slot"] == "vold")["suggest"]
    assert sv.map["VOLUMEDOWN"] == built_in and sv.map["VOLUMEDOWN"] is not built_in      # a copy


def test_apply_only_what_the_page_showed(sv, saves):
    assert apply(shown("MUTE"))[1]["applied"] == ["MUTE"] and list(sv.map) == ["MUTE"]


def test_apply_only_what_the_page_showed_for_that_key(sv, saves):
    # a custom keyboard was edited meanwhile: MUTE is now another key with another suggestion
    status, d = apply({"suggestions": {"MUTE": {"action": "func", "func": "volup"}, "VOLUMEUP": {"action": "func", "func": "volup"}}})
    assert status == 200 and d["applied"] == ["VOLUMEUP"] and list(sv.map) == ["VOLUMEUP"]


@pytest.fixture
def disk(sv, monkeypatch, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(sv.st))
    monkeypatch.setattr(server, "SETTINGS_PATH", str(path))
    return lambda: json.loads(path.read_text())["keymaps"]["acme-bk03"]


def test_a_failed_save_leaves_nothing_assigned(sv, disk, monkeypatch):
    def full():
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server, "save_settings", full)
    status, d = apply(shown(*BK03))
    assert status == 500 and "nichts wurde geändert" in d["error"]
    assert sv.map == {} == disk() and offered() == BK03


def test_a_save_that_fails_after_the_rename_is_taken_back_on_disk_too(sv, disk, monkeypatch):
    def no_dir_fsync(folder):
        raise OSError(5, "fsync of the directory failed")
    monkeypatch.setattr(server.atomicwrite, "_fsync_dir", no_dir_fsync)      # the restore's own one fails as well: the file is back
    status, d = apply(shown(*BK03))
    assert status == 500 and "nichts wurde geändert" in d["error"] and sv.map == {} == disk()
    # … and if that is impossible, memory says what the file says
    monkeypatch.setattr(server, "_restore_settings_file", lambda before: False)
    status, d = apply(shown("MUTE"))
    assert status == 500 and "gilt jetzt" in d["error"] and list(sv.map) == ["MUTE"] == list(disk())


def test_apply_refuses_another_keyboard_and_wrong_bodies(sv, saves):
    assert apply(shown("MUTE"), profile="pc-de")[0] == 409
    assert apply(shown("MUTE"), other="x")[0] == 400
    for bad in (None, [], {}, {"suggestions": {}}, {"suggestions": ["MUTE"]}, {"suggestions": {"MUTE": 1}}, ValueError("no json")):
        assert apply(bad)[0] == 400
    assert sv.map == {} and saves == []


def test_the_diagnosis_names_the_key(sv, monkeypatch):
    class Kb:
        def get_diagnostics(self):
            return {"logs": []}
    monkeypatch.setattr(server, "keyboard", Kb())
    press(sv, "C", ("LEFTMETA",))
    body = json.loads(asyncio.run(server.api_get_diagnostics(None)).body)
    assert body["keymap_unassigned_seen"] == ["COPY"] and body["logs"] == ["Gedrückt ohne eigene Wirkung: COPY"]
