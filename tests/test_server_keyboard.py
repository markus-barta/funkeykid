"""The numbered keyboard snapshots of the server (FUNK-101)."""
import asyncio
import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server  # noqa: E402
from keyboard import KeyboardListener  # noqa: E402


def test_every_snapshot_has_its_own_rising_number(monkeypatch):
    monkeypatch.setattr(server, "keyboard", KeyboardListener("ACME BK03"))
    got = []

    def read():
        for _ in range(200):
            got.append(server._keyboard_status()["seq"])

    threads = [threading.Thread(target=read) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(got)) == 800
    assert server._keyboard_status()["seq"] > max(got)


def test_a_higher_number_is_the_newer_state(monkeypatch):
    """Snapshots of different threads, sorted by seq, never go back to an older state."""
    kl = KeyboardListener("ACME BK03")
    monkeypatch.setattr(server, "keyboard", kl)
    got, stop = [], threading.Event()

    def read():
        while not stop.is_set():
            s = server._keyboard_status()
            got.append((s["seq"], s["gen"]))

    threads = [threading.Thread(target=read) for _ in range(3)]
    for t in threads:
        t.start()
    for _ in range(300):
        kl._halt()
    stop.set()
    for t in threads:
        t.join()
    gens = [g for _, g in sorted(got)]
    assert gens == sorted(gens)


def test_the_status_carries_boot_threshold_and_listener_state(monkeypatch):
    monkeypatch.setattr(server, "keyboard", KeyboardListener("ACME BK03"))
    monkeypatch.setitem(server.settings, "battery_low_threshold", 33)
    s = server._keyboard_status()
    assert s["boot"] == server.BOOT_ID and s["battery_low_threshold"] == 33
    assert s["settling"] is False and s["searching"] is False and s["last_seen_at"] is None
    monkeypatch.setattr(server, "keyboard", None)
    s = server._keyboard_status()
    assert s["connected"] is False and s["searching"] is False and s["settling"] is False and s["seq"] > 0


def test_reconnect_answers_with_the_snapshot_after_the_restart(monkeypatch):
    kl = KeyboardListener("ACME BK03")
    kl.start = lambda: None
    monkeypatch.setattr(server, "keyboard", kl)
    before = server._keyboard_status()
    r = asyncio.run(server.api_reconnect_keyboard(None))
    d = json.loads(r.text)
    assert r.status == 200 and d["ok"] is True
    assert d["status"]["gen"] > before["gen"] and d["status"]["seq"] > before["seq"]
    assert d["status"]["boot"] == server.BOOT_ID
    monkeypatch.setattr(server, "keyboard", None)
    r = asyncio.run(server.api_reconnect_keyboard(None))
    assert r.status == 500 and json.loads(r.text)["error"] == "Kein Tastatur-Dienst"


# ── FUNK-123: what is known about the keyboard survives a restart ────────────

NOW = 1_795_973_647


class FakeKeyboard:
    def __init__(self, connected=False, seen=None, battery=None, name="ACME BK03"):
        self.connected, self.seen, self.battery, self.name = connected, seen, battery, name

    def observed(self):
        known = self.connected or self.seen is not None
        return (self.name, self.connected, self.seen, self.battery) if known else None


@pytest.fixture
def seen(monkeypatch):
    """(keyboard, settings, saves): what is saved is recorded, not written."""
    kb, conf, saves = FakeKeyboard(), {"keyboard_seen": {}}, []
    monkeypatch.setattr(server, "keyboard", kb)
    monkeypatch.setattr(server, "settings", conf)
    monkeypatch.setattr(server, "save_settings", lambda: saves.append(json.loads(json.dumps(conf["keyboard_seen"]))))
    return kb, conf, saves


def test_a_disconnect_and_a_new_level_are_kept_once(seen):
    kb, conf, saves = seen
    state = {}
    server._keyboard_seen_tick(state, 0, NOW)                    # never seen: nothing to keep
    assert saves == []
    kb.connected = True
    server._keyboard_seen_tick(state, 1, NOW)
    assert saves == [{"device": "ACME BK03", "at": NOW, "battery": None}]
    kb.battery = 9                                               # read a moment later: within the pause
    server._keyboard_seen_tick(state, 2, NOW + 1)
    assert len(saves) == 1
    server._keyboard_seen_tick(state, 62, NOW + 61)
    assert saves[1] == {"device": "ACME BK03", "at": NOW + 61, "battery": 9}
    for i in range(63, 800, 10):                                 # connected, nothing new
        server._keyboard_seen_tick(state, i, NOW + i)
    assert len(saves) == 2
    server._keyboard_seen_tick(state, 1000, NOW + 61 + server.KB_SEEN_EVERY)
    assert len(saves) == 3
    kb.connected, kb.seen = False, NOW + 2000.7
    server._keyboard_seen_tick(state, 3000, NOW + 2001)
    assert saves[3] == {"device": "ACME BK03", "at": NOW + 2000, "battery": 9}
    for i in range(3100, 9000, 100):                             # asleep: nothing is written
        server._keyboard_seen_tick(state, i, NOW + i)
    assert len(saves) == 4


def test_after_a_restart_the_listener_knows_it_and_nothing_is_written(seen, monkeypatch):
    _, conf, saves = seen
    conf["keyboard_seen"] = {"device": "ACME BK03", "at": NOW, "battery": 9}
    monkeypatch.setattr(server, "keyboard", KeyboardListener("ACME BK03", known=server._keyboard_known))
    s = server._keyboard_status()
    assert (s["last_seen_at"], s["last_battery_level"], s["battery_level"]) == (NOW, 9, None)
    server._keyboard_seen_tick({}, 100, NOW + 50_000)
    assert saves == []


def test_a_switch_back_during_a_save_does_not_bring_the_old_keyboard_back(seen, monkeypatch):
    """FUNK-123 review: A is kept, B is connected, the device goes back to A (asleep) while B is being kept."""
    _, conf, saves = seen
    conf["keyboard_seen"] = {"device": "Keyboard A", "at": NOW - 900, "battery": 12}
    kl = KeyboardListener("Keyboard B", known=server._keyboard_known)
    kl.start = lambda: None
    kl._set_status(kl._gen, {"/dev/input/event1": object()}, {"/dev/input/event1"},
                   {"/dev/input/event1": {"path": "/dev/input/event1", "name": "Keyboard B", "phys": "", "uniq": ""}})
    real = kl.observed

    def switched_after():
        got = real()
        kl.restart("Keyboard A")
        return got

    monkeypatch.setattr(kl, "observed", switched_after)
    monkeypatch.setattr(server, "keyboard", kl)
    state = {}
    server._keyboard_seen_tick(state, 0, NOW)
    assert saves[-1] == {"device": "Keyboard B", "at": NOW, "battery": None}
    monkeypatch.setattr(kl, "observed", real)
    assert kl.last_seen_at == NOW - 900                          # the page still says it about A
    for i in range(60, 600, 60):
        server._keyboard_seen_tick(state, i, NOW + i)
    assert len(saves) == 1                                       # B stays the keyboard seen last


@pytest.mark.parametrize("kept", [
    None, [], "x", {}, {"device": "Other Kid Board", "at": NOW, "battery": 9}, {"at": NOW, "battery": 9},
    {"device": "ACME BK03", "at": "gestern", "battery": "voll"}, {"device": "ACME BK03", "at": True, "battery": False},
    {"device": "ACME BK03", "at": 5, "battery": 101}, {"device": "ACME BK03", "at": 1e300, "battery": -1},
    {"device": "ACME BK03", "at": float("nan"), "battery": 9.5},
])
def test_what_makes_no_sense_is_unknown_and_replaced(seen, kept):
    kb, conf, saves = seen
    conf["keyboard_seen"] = kept
    assert server._keyboard_known("ACME BK03") == (None, None)
    kb.connected, kb.battery = True, 50
    server._keyboard_seen_tick({}, 0, NOW)
    assert conf["keyboard_seen"] == {"device": "ACME BK03", "at": NOW, "battery": 50}


def test_a_level_alone_is_taken_over_when_the_time_is_wrong(seen):
    _, conf, _ = seen
    conf["keyboard_seen"] = {"device": "ACME BK03", "at": "x", "battery": 9}
    assert server._keyboard_known("ACME BK03") == (None, 9)


@pytest.mark.parametrize("level", [101, -1, 9.5, True])
def test_a_strange_level_is_not_kept_and_not_written_over_and_over(seen, level):
    kb, _, saves = seen
    kb.connected, kb.battery = True, level
    state = {}
    for i in range(0, 600, 30):
        server._keyboard_seen_tick(state, i, NOW + i)
    assert saves == [{"device": "ACME BK03", "at": NOW, "battery": None}]


def test_without_a_set_clock_what_is_kept_stays(seen):
    kb, conf, saves = seen
    conf["keyboard_seen"] = {"device": "ACME BK03", "at": NOW, "battery": 9}
    kb.connected, kb.battery = True, 8
    server._keyboard_seen_tick({}, 0, 3.0)                       # 1970
    assert saves == [] and conf["keyboard_seen"]["battery"] == 9


def test_a_failed_save_changes_nothing_and_is_tried_again(seen, monkeypatch):
    kb, conf, saves = seen
    kb.connected, kb.battery, state = True, 9, {}
    before = conf["keyboard_seen"]

    def full():
        raise OSError("disk full")

    ok = server.save_settings
    monkeypatch.setattr(server, "save_settings", full)
    with pytest.raises(server._SaveFailed):
        server._keyboard_seen_tick(state, 0, NOW)
    assert conf["keyboard_seen"] is before
    server._keyboard_seen_tick(state, 30, NOW + 30)              # not every second
    monkeypatch.setattr(server, "save_settings", ok)
    server._keyboard_seen_tick(state, 60, NOW + 60)
    assert saves == [{"device": "ACME BK03", "at": NOW + 60, "battery": 9}]


def test_a_change_of_the_level_waits_for_no_disk(monkeypatch):
    """The thread that reads the keys never saves: the listener's callbacks only tell the pages and MQTT."""
    import inspect
    src = inspect.getsource(server.main)
    body = src[src.index("def _on_keyboard_connection"):src.index("keyboard.on_connection_change")]
    assert "sav" not in body and "seen" not in body


def test_it_is_not_sent_over_mqtt_and_holds_no_address(seen):
    kb, conf, _ = seen
    kb.connected, kb.battery = True, 9
    server._keyboard_seen_tick({}, 0, NOW)
    assert set(conf["keyboard_seen"]) == {"device", "at", "battery"}
