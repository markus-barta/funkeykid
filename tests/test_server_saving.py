"""A change that cannot be saved changes nothing (FUNK-111): not in memory, not in settings.json.

server.py needs aiohttp; these tests run where aiohttp is present and are skipped elsewhere.
"""
import asyncio
import copy
import json
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

pytest.importorskip("aiohttp")
import profiles  # noqa: E402
import server  # noqa: E402

CUSTOM = profiles.duplicate(profiles.BUILTIN["acme-bk03"], "custom-k", "Meine")
VOL = {"action": "func", "func": "volup"}


class Req:
    can_read_body = True
    headers = {}

    def __init__(self, body=None, query=None, **match):
        self.body, self.query, self.match_info = body, query or {}, match

    async def json(self):
        return json.loads(json.dumps(self.body))


class Keyboard:
    layout, device_name, debounce_seconds = "before", "ACME BK03", 0.8

    def set_device(self, name):
        pass


def entry(i, word):
    return {"id": i, "word": word, "enabled": True, "image": "", "tracks": {}}


@pytest.fixture
def st(monkeypatch, tmp_path):
    st = {
        "volume": 50, "active_set": "b", "mqtt": {"host": "h"}, "ai_prompts": {"sound": "TON"},
        "sets": {
            "a": {"name": "A", "letters": {"A": {"entries": [entry("e1", "Affe"), entry("e2", "Apfel")]}}, "numbers": {}},
            "b": {"name": "B", "letters": {}},
            "c": {"name": "C", "letters": {}, "track_order": [{"kind": "DE", "enabled": True}]},
        },
        "keyboard_profile": "custom-k", "keyboard_profiles": {"custom-k": copy.deepcopy(CUSTOM)},
        "keymaps": {"custom-k": {"MUTE": dict(VOL)}}, "language": "de", "quiz": {}, "blacklist": {"A": ["Aal"]},
    }
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(st))
    monkeypatch.setattr(server, "settings", st)
    monkeypatch.setattr(server, "SETTINGS_PATH", str(path))
    monkeypatch.setattr(server, "_customs_cache", None)
    monkeypatch.setattr(server, "_settings_write_mode", None)
    monkeypatch.setattr(server, "current_volume", 50)
    monkeypatch.setattr(server, "letter_place", {"A": (None, 1)})
    monkeypatch.setattr(server, "_heard", ("word", "A", None, 1))
    monkeypatch.setattr(server, "_place_set", None)
    monkeypatch.setattr(server, "last_letter", "A")
    monkeypatch.setattr(server, "keyboard", Keyboard())
    monkeypatch.setattr(server, "display", None)
    monkeypatch.setattr(server, "events", [], raising=False)
    monkeypatch.setattr(server, "sse_broadcast", lambda name, data: server.events.append((name, data)))
    monkeypatch.setattr(server, "_reload_runtime_real", server._reload_runtime, raising=False)
    monkeypatch.setattr(server, "_reload_runtime", lambda: server.events.append(("reload", None)))
    yield st
    server._customs_cache = None


def call(handler, req):
    r = asyncio.run(server._save_errors(req, handler))      # as the app answers
    return r.status, json.loads(r.body)


def on_disk():
    with open(server.SETTINGS_PATH, encoding="utf-8") as f:
        return json.load(f)


BUNDLE = profiles.export_bundle(profiles.BUILTIN["acme-bk03"], {"MUTE": dict(VOL)})

WRITES = {
    "settings": (server.api_put_settings, lambda: Req({"volume": 10, "mqtt": {"host": "x"}, "ai_prompts": {"sound": "NEU", "image": "BILD"}})),
    "set new": (server.api_create_set, lambda: Req({"name": "Neu"})),
    "set copy": (server.api_create_set, lambda: Req({"name": "Kopie", "duplicate_from": "a"})),
    "set rename": (server.api_update_set, lambda: Req({"name": "X", "description": "Y"}, set_id="a")),
    "set order": (server.api_update_set, lambda: Req({"track_order": [{"kind": "EN", "enabled": False}]}, set_id="c")),
    "set delete": (server.api_delete_set, lambda: Req(set_id="a")),
    "active set delete": (server.api_delete_set, lambda: Req(set_id="b")),
    "set brought back": (server.api_set_backup_restore, lambda: Req({"set": "a"}, state_id="1764457200000")),
    "deleted set brought back": (server.api_set_backup_restore, lambda: Req({"set": "gone"}, state_id="1764457200000")),
    "set activate": (server.api_activate_set, lambda: Req(set_id="a")),
    "letter": (server.api_put_letter, lambda: Req({"entries": [{"word": "Ast"}]}, set_id="a", letter="A")),
    "letter of an empty set": (server.api_put_letter, lambda: Req({"entries": [{"word": "Ast"}]}, set_id="b", letter="A")),
    "entry delete": (server.api_delete_entry, lambda: Req(set_id="a", letter="A", index="0")),
    "number": (server.api_put_number, lambda: Req({"word": "eins"}, set_id="b", digit="1")),
    "key": (server.api_put_keymap, lambda: Req({"action": "none"}, key_id="VOLUMEUP")),
    "key changed": (server.api_put_keymap, lambda: Req({"action": "none"}, key_id="MUTE")),
    "key reset": (server.api_delete_keymap, lambda: Req(key_id="MUTE")),
    "suggestions": (server.api_apply_suggestions, lambda: Req(
        {"suggestions": {x["id"]: x["action"] for x in server._keymap_payload()["suggestions"]}}, query={"profile": "custom-k"})),
    "keyboard activate": (server.api_activate_keyboard, lambda: Req(profile_id="pc-de")),
    "keyboard copy": (server.api_duplicate_keyboard, lambda: Req({"name": "Zwei", "activate_if_active": True}, profile_id="custom-k")),
    "keyboard rename": (server.api_put_keyboard, lambda: Req({"name": "Anders"}, profile_id="custom-k")),
    "keyboard key": (server.api_put_keyboard_key, lambda: Req({"label": "M"}, profile_id="custom-k", slot="mute")),
    "keyboard delete": (server.api_delete_keyboard, lambda: Req(profile_id="custom-k")),
    "keyboard import": (server.api_import_keyboard, lambda: Req({"bundle": BUNDLE})),
    "language": (server.api_put_language, lambda: Req({"language": "us", "family": "mac", "numpad": False})),
    "quiz": (server.api_quiz_config, lambda: Req({"letters": ["A", "B"], "rounds": 5})),
    "blacklist": (server.api_put_blacklist, lambda: Req({"words": ["Aal", "Ass"]}, letter="A")),
    "blacklist: one word": (server.api_put_blacklist, lambda: Req({"add": "Ass"}, letter="A")),
    "blacklist: a word again": (server.api_put_blacklist, lambda: Req({"remove": "Aal"}, letter="A")),
    "blacklist of a new letter": (server.api_put_blacklist, lambda: Req({"words": ["Bau"]}, letter="B")),
}


@pytest.fixture(params=list(WRITES))
def write(request, monkeypatch):
    # the kept states are files of their own (FUNK-114, test_set_backups.py): these tests break settings.json
    monkeypatch.setattr(server.set_backups, "take", lambda *a: "1")
    monkeypatch.setattr(server.set_backups, "get", lambda *a: {"name": "A", "letters": {"A": {"entries": [entry("e1", "Aal")]}}, "numbers": {}})
    handler, req = WRITES[request.param]
    return lambda: call(handler, req())


def test_every_write_works_and_is_saved(st, write):
    before = json.dumps(st)
    status, d = write()
    assert status == 200, d
    assert json.dumps(st) != before and on_disk() == st


def full_disk(monkeypatch):
    def no_space(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server.atomicwrite.os, "replace", no_space)


def test_a_write_that_cannot_be_saved_changes_nothing(st, write, monkeypatch):
    before, customs = json.dumps(st), json.dumps(server._custom_profiles())
    full_disk(monkeypatch)
    status, d = write()
    assert (status, d) == (500, server._SAVE_FAILED)
    assert json.dumps(st) == before                  # the order of the sets, too
    assert json.dumps(on_disk()) == before
    assert json.dumps(server._custom_profiles()) == customs
    assert server.events == [] and server.keyboard.layout == "before" and server.current_volume == 50      # nothing is told
    assert server.letter_place == {"A": (None, 1)} and server.last_letter == "A"
    assert os.listdir(os.path.dirname(server.SETTINGS_PATH)) == ["settings.json"]


def test_a_save_that_fails_after_the_rename_is_taken_back(st, write, monkeypatch):
    before = json.dumps(st)

    def no_dir_fsync(folder):
        raise OSError(5, "fsync of the directory failed")
    monkeypatch.setattr(server.atomicwrite, "_fsync_dir", no_dir_fsync)
    assert write() == (500, server._SAVE_FAILED)
    assert json.dumps(st) == before == json.dumps(on_disk())


def test_a_change_that_cannot_be_taken_back_counts(st, write, monkeypatch):
    before = json.dumps(st)

    def no_dir_fsync(folder):
        raise OSError(5, "fsync of the directory failed")
    monkeypatch.setattr(server.atomicwrite, "_fsync_dir", no_dir_fsync)
    monkeypatch.setattr(server, "_restore_settings_file", lambda before: False)
    assert write() == (500, server._SAVE_UNCERTAIN)
    assert json.dumps(st) != before and on_disk() == st      # as after a restart


def test_what_stands_is_told_even_if_the_save_reported_an_error(st, monkeypatch):
    def no_dir_fsync(folder):
        raise OSError(5, "fsync of the directory failed")
    monkeypatch.setattr(server.atomicwrite, "_fsync_dir", no_dir_fsync)
    monkeypatch.setattr(server, "_restore_settings_file", lambda before: False)
    assert call(server.api_activate_set, Req(set_id="a"))[0] == 500
    assert server.events == [("active_set", {"active_set": "a", "name": "A"})] and server.letter_place == {}
    assert call(server.api_put_language, Req({"language": "us"}))[0] == 500
    assert server.keyboard.layout != "before"


# ── FUNK-126: the other pages learn of it, only when it stands ───────────────

TOLD = {
    "set new": ("sets", "neu"), "set copy": ("sets", "kopie"), "set rename": ("sets", "a"), "set order": ("sets", "c"),
    "set delete": ("sets", "a"), "active set delete": ("sets", "b"), "set brought back": ("sets", None),
    "deleted set brought back": ("sets", "gone"), "quiz": ("quiz_config", None),
    **{w: ("keyboards", None) for w in ("key", "key changed", "key reset", "suggestions", "keyboard copy", "keyboard rename",
                                        "keyboard key", "keyboard delete", "keyboard import")},      # FUNK-128
}


def told(name, monkeypatch):
    monkeypatch.setattr(server.set_backups, "take", lambda *a: "1")
    monkeypatch.setattr(server.set_backups, "get", lambda *a: {"name": "A", "letters": {}, "numbers": {}})
    handler, make = WRITES[name]
    req = make()
    req.headers = {"X-FK-Client": "seite1"}
    status, body = call(handler, req)
    return status, body, [(ev, d) for ev, d in server.events if ev in ("sets", "quiz_config", "keyboards")]


@pytest.mark.parametrize("name", list(TOLD))
def test_a_changed_set_or_quiz_setting_is_told_once_with_the_page_that_did_it(st, name, monkeypatch):
    status, body, events = told(name, monkeypatch)
    ev, sid = TOLD[name]
    assert status == 200 and len(events) == 1 and events[0][0] == ev and events[0][1]["origin"] == "seite1"
    if ev == "sets":
        assert events[0][1]["set_id"] == (sid or body["id"])


@pytest.mark.parametrize("name", list(TOLD))
def test_what_could_not_be_saved_is_not_told(st, name, monkeypatch):
    def full():
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server, "save_settings", full)
    status, _, events = told(name, monkeypatch)
    assert status == 500 and events == []


@pytest.mark.parametrize("name", list(TOLD))
def test_what_stands_after_a_failed_undo_is_told(st, name, monkeypatch):
    def no_dir_fsync(folder):
        raise OSError(5, "fsync of the directory failed")
    monkeypatch.setattr(server.atomicwrite, "_fsync_dir", no_dir_fsync)
    monkeypatch.setattr(server, "_restore_settings_file", lambda before: False)
    status, _, events = told(name, monkeypatch)
    assert status == 500 and len(events) == 1


def test_what_changes_no_keyboard_is_not_told(st):
    assert call(server.api_delete_keymap, Req(key_id="VOLUMEUP"))[0] == 200                        # had no function of its own
    assert call(server.api_apply_suggestions, Req({"suggestions": {"MUTE": {"action": "none"}}}, query={"profile": "custom-k"}))[0] == 200
    assert call(server.api_put_keyboard, Req({"name": "X"}, profile_id="pc-de"))[0] == 400
    assert call(server.api_put_keymap, Req({"action": "letter", "letter": "?"}, key_id="MUTE"))[0] == 400
    assert call(server.api_duplicate_keyboard, Req({"name": "X"}, profile_id="nope"))[0] == 404
    assert [ev for ev, _ in server.events if ev == "keyboards"] == []


@pytest.mark.parametrize("handler,body", [(server.api_put_keymap, {"action": "none"}), (server.api_delete_keymap, None)])
def test_a_key_relabelled_since_the_click_is_not_assigned(st, handler, body):
    def send(**query):
        return call(handler, Req(body, query={"profile": "custom-k", **query}, key_id="MUTE"))
    before = on_disk()["keymaps"]
    for query in ({"slot": "mute", "code": "F13"}, {"slot": "mute"}, {"slot": "nope", "code": "MUTE"}):
        status, d = send(**query)
        assert status == 409 and d["key"] == query["slot"] and "anderen Seite" in d["error"]
    assert call(server.api_put_keyboard_key, Req({"code": "F13"}, profile_id="custom-k", slot="mute"))[0] == 200
    assert send(slot="mute", code="MUTE")[0] == 409 and on_disk()["keymaps"] == before
    assert send(slot="mute", code="F13")[0] == 409                  # MUTE is not its id any more
    assert send()[0] == 200                                          # the id alone (the list, an older page)
    # an id the key sends in another mode is its own, until it is another key's code
    also = lambda: call(handler, Req(body, query={"profile": "custom-k", "slot": "cut", "code": "CUT"}, key_id="META+X"))[0]      # noqa: E731
    assert also() == 200
    assert call(server.api_put_keyboard_key, Req({"code": "META+X"}, profile_id="custom-k", slot="mute"))[0] == 200
    assert also() == 409
    status, d = call(handler, Req(body, query={"profile": "pc-de", "slot": "mute", "code": "F13"}, key_id="MUTE"))
    assert status == 409 and "key" not in d                          # switched: that comes first


def test_the_active_keyboard_s_own_event_stays(st):
    """Copied and followed, renamed, deleted: told first, with its name; a page of release 63 knows only this one."""
    for name, active in (("keyboard copy", "custom-zwei"), ("keyboard rename", "custom-k"), ("keyboard delete", "acme-bk03")):
        server.events.clear()
        st["keyboard_profile"], handler = "custom-k", WRITES[name][0]
        assert call(handler, WRITES[name][1]())[0] == 200
        assert [ev for ev, _ in server.events] == ["keyboard_profile", "keyboards"] and server.events[0][1]["profile"] == active, name
    server.events.clear()
    assert call(server.api_put_keyboard, Req({"name": "Drei"}, profile_id="custom-zwei"))[0] == 200     # not the active one
    assert [ev for ev, _ in server.events] == ["keyboards"]


def test_two_pages_change_different_quiz_settings(st):
    full = {"mode": "word", "questions": 10, "letters": [], "hint_image": True, "hint_letter": True, "remind_seconds": 0}
    assert call(server.api_quiz_config, Req({**full, "hint_image": False, "change": ["hint_image"]}))[0] == 200
    assert call(server.api_quiz_config, Req({**full, "questions": 20, "change": ["questions"]}))[0] == 200     # has not seen it
    assert call(server.api_quiz_config, Req({**full, "letters": ["B", "A"], "change": ["letters"]}))[0] == 200
    cfg = on_disk()["quiz"]
    assert (cfg["hint_image"], cfg["questions"], sorted(cfg["letters"]), cfg["mode"]) == (False, 20, ["A", "B"], "word")
    assert set(cfg) == set(full)                                                 # "change" is no setting
    assert call(server.api_quiz_config, Req({**full, "questions": 3, "change": ["questions"]}))[0] == 400
    assert call(server.api_quiz_config, Req({**full, "questions": 3, "change": ["mode"]}))[0] == 200     # not what is changed
    for body in ({}, {"change": []}, {"change": ["no"]}, {**full, "change": []}):
        assert call(server.api_quiz_config, Req(body))[0] == 200 and on_disk()["quiz"] == cfg
    assert call(server.api_quiz_config, Req({"questions": 5}))[0] == 200         # without "change": what is sent
    assert on_disk()["quiz"] == {**cfg, "questions": 5}
    for change in (None, "mode", 3, {"mode": 1}):                                # a page from before, all settings
        assert call(server.api_quiz_config, Req({**full, "mode": "sound", "change": change}))[0] == 200
        assert on_disk()["quiz"] == {**full, "mode": "sound"}


def test_a_server_from_before_takes_the_page_s_whole_config(st):
    """It validated the body alone: what is missing in it was reset. So the page sends all, and "change" is ignored there."""
    sent = {"mode": "sound", "questions": 20, "letters": ["A"], "hint_image": False, "hint_letter": True, "remind_seconds": 10,
            "change": ["questions"]}
    assert server.quiz.validate_config(sent, server.keymap.LETTERS) == {k: v for k, v in sent.items() if k != "change"}


@pytest.mark.parametrize("handler, req", [
    (server.api_create_set, Req({"name": "X", "id": "a"})), (server.api_create_set, Req({"name": "X", "id": "A B"})),
    (server.api_update_set, Req({"name": "X"}, set_id="weg")), (server.api_delete_set, Req(set_id="weg")),
    (server.api_quiz_config, Req({"mode": "nein"})),
])
def test_what_was_refused_is_not_told(st, handler, req):
    assert call(handler, req)[0] >= 400
    assert [ev for ev, _ in server.events if ev in ("sets", "quiz_config")] == []


@pytest.mark.parametrize("activate", [False, True])
def test_an_imported_set_is_told_after_the_switch_to_it(st, monkeypatch, tmp_path, activate):
    monkeypatch.setattr(server, "SOUNDS_DIR", str(tmp_path / "sounds"))
    monkeypatch.setattr(server, "IMAGES_DIR", str(tmp_path / "images"))
    class Txn:
        def commit(self):
            server.events.append(("files", None))

        def rollback(self):
            server.events.append(("rollback", None))
    summary = {k: [] for k in ("written", "renamed", "reused", "missing")}
    monkeypatch.setattr(server.setbundle, "apply", lambda *a: ({"name": "Neu", "letters": {}, "numbers": {}}, summary, Txn()))
    monkeypatch.setattr(server.shutil, "disk_usage", lambda p: type("U", (), {"free": 10 ** 12})())
    run = lambda: asyncio.run(server._commit_import({"members": {}, "path": "unused", "set": {}}, "", {}, activate,
                                                    lambda sid: server.events.append(("sets", sid))))
    assert run().status == 200
    assert [ev for ev, _ in server.events] == ["files"] + ["active_set"] * activate + ["sets"] and server.events[-1][1] == "neu"
    server.events.clear()

    def full():
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server, "save_settings", full)
    assert run().status == 500 and "sets" not in [ev for ev, _ in server.events]


def test_a_file_cut_off_by_a_full_disk_is_put_back(st, monkeypatch):
    """A single-file mount is rewritten in place (FUNK-67): a full disk can cut it off there."""
    before = json.dumps(st)
    real, calls = server.atomicwrite.replace, []

    def cut_off(path, payload, in_place=False):
        calls.append(1)
        if len(calls) == 1:
            with open(path, "wb") as f:
                f.write(payload[:20])
            raise OSError(28, "No space left on device")
        return real(path, payload, in_place=True)
    monkeypatch.setattr(server.atomicwrite, "replace", cut_off)
    assert call(server.api_put_settings, Req({"volume": 10})) == (500, server._SAVE_FAILED)
    assert json.dumps(st) == before == json.dumps(on_disk())


def test_an_error_in_the_change_itself_is_no_half_change(st):
    before = json.dumps(st)
    with pytest.raises(KeyError):
        with server._saving("volume", (st["sets"]["a"], "name"), "new"):
            st["volume"] = 1
            st["sets"]["a"]["name"] = "X"
            st["new"] = 1
            raise KeyError("x")
    assert json.dumps(st) == before == json.dumps(on_disk())


# ── keys ─────────────────────────────────────────────────────────────────────

def test_keys_work_and_are_remembered_by_the_next_save(st, monkeypatch):
    st["sets"]["c"]["letters"] = {"A": {"entries": [entry("e3", "Ameise")]}}
    monkeypatch.setattr(server, "_play_entry", lambda *a: None)
    with monkeypatch.context() as m:
        full_disk(m)
        server.change_volume(-10)
        assert server.current_volume == 40 and ("volume", {"volume": 40}) in server.events
        server._activate_next_set()
        assert st["active_set"] == "c" and ("active_set", {"active_set": "c", "name": "C"}) in server.events
        server._handle_builtin("A")
        server._toggle_favorite()
        assert st["favorites"] == [{"set": "c", "letter": "A", "id": "e3", "entry_index": 0}]
        assert ("favorites", server._fav_snapshot()) in server.events and len(server._fav_snapshot()["favorites"]) == 1
        assert on_disk()["volume"] == 50 and on_disk()["active_set"] == "b"
        # a page's failed write takes nothing of that back
        assert call(server.api_put_keymap, Req({"action": "none"}, key_id="VOLUMEUP"))[0] == 500
        assert st["volume"] == 40 and st["active_set"] == "c" and len(st["favorites"]) == 1
    assert call(server.api_put_keymap, Req({"action": "none"}, key_id="VOLUMEUP"))[0] == 200
    assert on_disk() == st and on_disk()["volume"] == 40 and on_disk()["active_set"] == "c"


def test_a_key_press_during_a_failing_activation_is_not_taken_back(st, monkeypatch):
    other = {}
    real = server.save_settings

    def save():
        if threading.current_thread() is threading.main_thread():
            other["t"] = threading.Thread(target=server._activate_next_set)       # the child presses "Nächstes Set"
            other["t"].start()
            other["t"].join(0.3)
            other["waited"] = other["t"].is_alive()
            raise OSError("disk full")
        real()
    monkeypatch.setattr(server, "save_settings", save)
    assert call(server.api_activate_set, Req(set_id="a"))[0] == 500
    other["t"].join(2)
    assert other["waited"] and st["active_set"] == on_disk()["active_set"] and st["active_set"] != "b"


def test_a_volume_key_during_a_settings_write_is_not_lost(st, monkeypatch):
    other = {}
    real = server.save_settings
    monkeypatch.setattr(server, "_reload_runtime", server._reload_runtime_real)
    for f in ("_keyboard_status", "_publish_keyboard_status"):
        monkeypatch.setattr(server, f, lambda: {})

    def save():
        if threading.current_thread() is not threading.main_thread():
            raise OSError("disk full")                 # the key's own save
        if "t" not in other:
            other["t"] = threading.Thread(target=server.change_volume, args=(-10,))
            other["t"].start()
            other["t"].join(0.3)
            other["waited"] = other["t"].is_alive()
        real()
    monkeypatch.setattr(server, "save_settings", save)
    assert call(server.api_put_settings, Req({"battery_low_threshold": 7}))[0] == 200
    other["t"].join(2)
    assert other["waited"] and server.current_volume == 40 == st["volume"]
    assert [d for n, d in server.events if n == "volume"] == [{"volume": 40}]
    # the volume itself is set by the page meanwhile: the key counts from there
    other.clear()
    assert call(server.api_put_settings, Req({"volume": 80}))[0] == 200
    other["t"].join(2)
    assert server.current_volume == st["volume"] == 70


def test_an_old_level_is_never_announced_after_a_newer_one(st, monkeypatch):
    """The key's thread pauses when it tells its level; a page sets the volume meanwhile."""
    monkeypatch.setattr(server, "_reload_runtime", server._reload_runtime_real)
    for f in ("_keyboard_status", "_publish_keyboard_status"):
        monkeypatch.setattr(server, f, lambda: {})
    telling, shown = threading.Event(), []

    def tell(name, data):
        if name == "volume":
            telling.set()
            threading.Event().wait(0.3)                # the page's write comes now
        server.events.append((name, data))
    monkeypatch.setattr(server, "sse_broadcast", tell)
    monkeypatch.setattr(server, "display", type("D", (), {"publish_volume": staticmethod(shown.append), "reload_settings": staticmethod(lambda s: None)})())
    key = threading.Thread(target=server.change_volume, args=(-10,))
    key.start()
    assert telling.wait(2)
    assert call(server.api_put_settings, Req({"volume": 80}))[0] == 200
    server.events.append(("answer", 80))               # what the page gets after its write
    key.join(2)
    assert [e for e in server.events if e[0] in ("volume", "answer")] == [("volume", {"volume": 40}), ("answer", 80)]
    assert server.current_volume == 80 == st["volume"] == on_disk()["volume"] and len(shown) == 1


def test_mute_goes_to_zero_and_back(st, monkeypatch):
    monkeypatch.setattr(server, "_muted_from", None)
    monkeypatch.setattr(server, "stop_all_sounds", lambda: None)
    server._toggle_mute()
    assert server.current_volume == 0 == on_disk()["volume"]
    server._toggle_mute()
    assert server.current_volume == 50 == on_disk()["volume"]
    server.change_volume(-60)
    server._toggle_mute()
    assert server.current_volume == 50                 # nothing muted: a volume that can be heard


# ── the limit for the keys (FUNK-118) ────────────────────────────────────────

def plus(n=1):
    for _ in range(n):
        server.change_volume(10)
    return server.current_volume


def test_no_key_makes_it_louder_than_the_limit(st, monkeypatch):
    st["volume_key_max"] = 70
    assert [plus() for _ in range(4)] == [60, 70, 70, 70]
    assert server.current_volume == st["volume"] == on_disk()["volume"] == 70
    server.change_volume(-30)
    assert server.current_volume == 40
    server._KEYMAP_FUNCS["volup"]()
    assert server.current_volume == 50
    st["volume_key_max"] = 55
    assert plus() == 55 and plus() == 55


def test_without_a_limit_a_key_goes_up_to_100(st):
    assert plus(7) == 100 == on_disk()["volume"]


@pytest.mark.parametrize("stored", [None, "70", 70.0, True, 0, -5, 9, 101, [], {}])
def test_a_damaged_limit_is_none(st, stored):
    st["volume_key_max"] = stored
    assert plus(7) == 100
    d = call(server.api_get_settings, Req())[1]         # and the page shows none
    assert d["volume_key_max"] == 100 and d["volume"] == 100 and st["volume_key_max"] == stored


def test_the_page_is_given_the_limit_that_counts(st):
    assert call(server.api_get_settings, Req())[1]["volume_key_max"] == 100 and "volume_key_max" not in st
    st["volume_key_max"] = 70
    assert call(server.api_get_settings, Req())[1] == {**st, "volume_key_max": 70}


def test_a_volume_above_the_limit_stays_until_a_key_lowers_it(st):
    st["volume_key_max"] = 60
    assert call(server.api_put_settings, Req({"volume": 90}))[0] == 200
    server.current_volume = 90                          # (_reload_runtime is stubbed here)
    assert plus(3) == 90
    server.change_volume(-10)
    assert server.current_volume == 80 and plus() == 80
    server.change_volume(-30)
    assert server.current_volume == 50 and plus(3) == 60


def test_mute_comes_back_no_louder_than_the_limit(st, monkeypatch):
    monkeypatch.setattr(server, "_muted_from", None)
    monkeypatch.setattr(server, "stop_all_sounds", lambda: None)
    st["volume"] = server.current_volume = 80
    server._toggle_mute()
    st["volume_key_max"] = 60                           # set while it is muted
    server._toggle_mute()
    assert server.current_volume == 60 == on_disk()["volume"]
    st["volume_key_max"] = 30
    server.change_volume(-100)
    server._toggle_mute()                               # nothing muted: else 50
    assert server.current_volume == 30


def test_plus_at_the_limit_writes_nothing_and_is_shown(st, monkeypatch):
    shown, saved = [], []

    class Display:
        def publish_volume(self, v):
            shown.append(v)
    monkeypatch.setattr(server, "display", Display())
    st["volume_key_max"] = 50
    monkeypatch.setattr(server, "save_settings", lambda: saved.append(1))
    server.events.clear()
    assert plus(3) == 50 and saved == [] and shown == [50] * 3 and server.events == [("volume", {"volume": 50})] * 3
    server.change_volume(-10)
    assert saved == [1]


def test_a_limit_below_the_volume_lowers_it(st):
    st["volume"] = 80
    assert call(server.api_put_settings, Req({"volume_key_max": 60})) == (200, {"ok": True, "settings": {"volume_key_max": 60, "volume": 60}})
    assert on_disk()["volume"] == 60 and on_disk()["volume_key_max"] == 60
    assert server.events == [("reload", None), ("settings", {"origin": ""}), ("volume", {"volume": 60})]
    server.events.clear()
    assert call(server.api_put_settings, Req({"volume_key_max": 70}))[1]["settings"] == {"volume_key_max": 70}
    assert st["volume"] == 60 and server.events == [("reload", None), ("settings", {"origin": ""})]
    assert call(server.api_put_settings, Req({"volume_key_max": 40, "volume": 90}))[1]["settings"] == {"volume_key_max": 40, "volume": 90}


@pytest.mark.parametrize("body", [{"volume": 30}, {"volume_key_max": 100}, {"debounce_seconds": 1}, {"random_sounds_enabled": True},
                                  {"ai_prompts": {"sound": "Neu"}}, {"pixoo_ip": "10.0.0.1", "battery_low_threshold": 5}])
def test_the_other_pages_are_told(st, monkeypatch, body):
    """Only the page itself saw its change (FUNK-120)."""
    req = Req(body)
    req.headers = {"X-FK-Client": "page-1"}
    assert call(server.api_put_settings, req)[0] == 200
    assert [e for e in server.events if e[0] == "settings"] == [("settings", {"origin": "page-1"})]
    server.events.clear()
    assert call(server.api_put_settings, Req({"volume": "x"}))[0] == 400 and server.events == []
    full_disk(monkeypatch)
    assert call(server.api_put_settings, Req(body))[0] == 500 and server.events == []


def test_a_limit_that_cannot_be_saved_lowers_nothing(st, monkeypatch):
    before = json.dumps(st)
    full_disk(monkeypatch)
    assert call(server.api_put_settings, Req({"volume_key_max": 20}))[0] == 500
    assert json.dumps(st) == before and server.events == []


@pytest.mark.parametrize("volume", ["80", None, {}])
def test_a_limit_with_a_damaged_volume(st, volume):
    st["volume"] = volume
    assert call(server.api_put_settings, Req({"volume_key_max": 60}))[0] == 200 and st["volume_key_max"] == 60


@pytest.mark.parametrize("limit", [0, 9, 101, -1, "60", True, None, [], {}])
def test_a_limit_that_is_none_is_refused(st, limit):
    status, d = call(server.api_put_settings, Req({"volume_key_max": limit}))
    assert status == 400 and "Lauter-Taste" in d["error"] and "volume_key_max" not in st


# ── reading ──────────────────────────────────────────────────────────────────

def test_a_set_and_a_letter_open_while_nothing_can_be_saved(st, monkeypatch):
    for e in st["sets"]["a"]["letters"]["A"]["entries"]:
        del e["id"]
    full_disk(monkeypatch)
    status, d = call(server.api_get_set, Req(set_id="a"))
    ids = [e["id"] for e in d["letters"]["A"]["entries"]]
    assert status == 200 and len(set(ids)) == 2
    status, d = call(server.api_get_letter, Req(set_id="a", letter="A"))
    assert status == 200 and [e["id"] for e in d["entries"]] == ids      # the same ones from now on


def test_the_app_answers_with_the_reason(st):
    assert server._save_errors in server.create_app().middlewares
