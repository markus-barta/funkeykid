"""Key map (FUNK-62): ids, validation, resolution, built-in labels, modifier tracking.

Run: python -m pytest tests/ (no evdev or hardware needed).
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import keyboard as kb  # noqa: E402
import keymap as km  # noqa: E402


# ── ids ──────────────────────────────────────────────────────────────────────


def test_resolve_override_wins_and_falls_back_to_plain_key():
    m = {"CTRL+X": {"action": "func", "func": "volup"}, "X": {"action": "none"}, "CUT": {"action": "none"}}
    assert km.resolve(m, "X", ("LEFTCTRL",)) == ("CTRL+X", m["CTRL+X"])
    assert km.resolve(m, "X", ("LEFTALT",)) == ("X", m["X"])         # ALT+X unmapped → plain X
    assert km.resolve(m, "CUT") == ("CUT", m["CUT"])
    assert km.resolve(m, "A") == (None, None)                       # built-in behaviour
    assert km.resolve({}, "A") == (None, None) and km.resolve(None, "A") == (None, None)


def test_resolve_finds_the_key_a_combination_belongs_to():
    none, vol = {"action": "none"}, {"action": "func", "func": "volup"}
    al = {"META+X": "CUT"}
    # the key's own entry fires, before the plain letter's
    assert km.resolve({"CUT": vol, "X": none}, "X", ("LEFTMETA",), al) == ("CUT", vol)
    # an entry for exactly this combination still wins
    assert km.resolve({"CUT": vol, "META+X": none}, "X", ("LEFTMETA",), al) == ("META+X", none)
    # without one, the plain letter answers as before
    assert km.resolve({"X": none}, "X", ("LEFTMETA",), al) == ("X", none)
    assert km.resolve({}, "X", ("LEFTMETA",), al) == (None, None)
    # other presses are untouched
    assert km.resolve({"CUT": vol}, "X", (), al) == (None, None)
    assert km.resolve({"CUT": vol}, "X", ("LEFTMETA", "LEFTALT"), al) == (None, None)
    assert km.lookup_chain("X", ("LEFTMETA",), al) == ["META+X", "CUT", "X"]
    assert km.lookup_chain("X", ("LEFTMETA",)) == ["META+X", "X"]


# ── actions ──────────────────────────────────────────────────────────────────

def test_validate_normalizes_every_action_kind():
    assert km.validate({"action": "none", "junk": 1}) == {"action": "none"}
    assert km.validate({"action": "letter", "letter": "a"}) == {"action": "letter", "letter": "A"}
    assert km.validate({"action": "letter", "letter": "ä"}) == {"action": "letter", "letter": "Ä"}
    assert km.validate({"action": "letter", "letter": "ß"}) == {"action": "letter", "letter": "ß"}
    assert km.validate({"action": "letter", "letter": "7"}) == {"action": "letter", "letter": "7"}
    assert km.validate({"action": "func", "func": "nextset"}) == {"action": "func", "func": "nextset"}
    assert km.validate({"action": "sound", "file": "schere.mp3"}) == {"action": "sound", "file": "schere.mp3", "volume": 100}
    assert km.validate({"action": "imgsound", "file": "s.mp3", "image": "s.png", "word": " schere ", "volume": 150}) == {
        "action": "imgsound", "file": "s.mp3", "volume": 150, "image": "s.png", "word": "schere"}


@pytest.mark.parametrize("bad", [
    None, {"action": "explode"},
    {"action": "sound", "file": "../settings.json"}, {"action": "sound", "file": ".hidden.mp3"},
    {"action": "sound", "file": "x.mp3", "volume": 201}, {"action": "sound", "file": "x.mp3", "volume": True},
])
def test_validate_rejects(bad):
    with pytest.raises(km.KeymapError):
        km.validate(bad)


# ── built-in behaviour (the default map = today's behaviour) ─────────────────


# ── keyboard.py passes held modifiers to the callback ────────────────────────

class _FakeEvdev:
    class KeyEvent:
        key_up, key_down, key_hold = 0, 1, 2

    ecodes = SimpleNamespace(EV_KEY=1, KEY_LEFTSHIFT=42, KEY_RIGHTSHIFT=54)

    @staticmethod
    def categorize(event):
        return SimpleNamespace(keycode="KEY_" + event.name, keystate=event.value)


def _ev(name, value, code=0):
    return SimpleNamespace(type=1, code=code, value=value, name=name)


def test_listener_passes_held_modifiers(monkeypatch):
    monkeypatch.setattr(kb, "evdev", _FakeEvdev)
    listener = kb.KeyboardListener("ACME BK03", layout="de", debounce_seconds=0)
    got = []
    listener.on_key(lambda *args: got.append(args))
    dev = SimpleNamespace(path="/dev/input/event7")
    for ev in (_ev("LEFTCTRL", 1), _ev("X", 1), _ev("X", 0), _ev("LEFTCTRL", 0), _ev("X", 1), _ev("Y", 1), _ev("CUT", 1)):
        listener._handle_event(dev, ev)
    assert got == [
        ("LEFTCTRL", "LEFTCTRL", ()),
        ("X", "X", ("LEFTCTRL",)),
        ("X", "X", ()),
        ("Z", "Y", ()),             # German layout: physical Z sends Y
        ("CUT", "CUT", ()),
    ]
    assert km.key_id(got[1][1], got[1][2]) == "CTRL+X"


# ── review round 1 ───────────────────────────────────────────────────────────


def test_chords_and_shift_digit_survive_the_default_debounce(monkeypatch):
    """Ctrl then X (or Shift then 1) within the 0.8 s any-key debounce: the
    modified key must still reach the callback; two plain keys stay debounced."""
    monkeypatch.setattr(kb, "evdev", _FakeEvdev)
    listener = kb.KeyboardListener("ACME BK03", layout="de")          # default debounce 0.8 s
    assert listener.debounce_seconds == 0.8
    got = []
    listener.on_key(lambda *args: got.append(args))
    dev = SimpleNamespace(path="/dev/input/event7")
    for ev in (_ev("LEFTCTRL", 1), _ev("X", 1), _ev("X", 0), _ev("LEFTCTRL", 0)):
        listener._handle_event(dev, ev)
    assert got == [("LEFTCTRL", "LEFTCTRL", ()), ("X", "X", ("LEFTCTRL",))]

    listener2 = kb.KeyboardListener("ACME BK03", layout="de")
    got2 = []
    listener2.on_key(lambda *args: got2.append(args))
    for ev in (_ev("LEFTSHIFT", 1, code=42), _ev("1", 1), _ev("1", 0), _ev("LEFTSHIFT", 0, code=42), _ev("A", 1), _ev("B", 1)):
        listener2._handle_event(dev, ev)
    assert [g[0] for g in got2] == ["LEFTSHIFT", "SHIFT_1"]          # A within 0.8 s of SHIFT_1 → debounced, as before


def test_modifier_on_main_node_counts_for_media_key_on_sibling_node(monkeypatch):
    """Review round 3: Ctrl on the keyboard node + VolumeUp on its Consumer Control node."""
    monkeypatch.setattr(kb, "evdev", _FakeEvdev)
    listener = kb.KeyboardListener("ACME BK03", layout="de")
    got = []
    listener.on_key(lambda *args: got.append(args))
    main, consumer = SimpleNamespace(path="/dev/input/event12"), SimpleNamespace(path="/dev/input/event13")
    listener._handle_event(main, _ev("LEFTCTRL", 1))
    listener._handle_event(consumer, _ev("VOLUMEUP", 1))
    listener._handle_event(main, _ev("LEFTCTRL", 0))
    listener._handle_event(consumer, _ev("VOLUMEUP", 0))
    assert got == [("LEFTCTRL", "LEFTCTRL", ()), ("VOLUMEUP", "VOLUMEUP", ("LEFTCTRL",))]
    # after the release on the main node, a later media key carries no modifier
    quick = kb.KeyboardListener("ACME BK03", layout="de", debounce_seconds=0)
    got2 = []
    quick.on_key(lambda *args: got2.append(args))
    for dev, ev in ((main, _ev("LEFTCTRL", 1)), (consumer, _ev("VOLUMEUP", 1)), (main, _ev("LEFTCTRL", 0)), (consumer, _ev("MUTE", 1))):
        quick._handle_event(dev, ev)
    assert got2[-2:] == [("VOLUMEUP", "VOLUMEUP", ("LEFTCTRL",)), ("MUTE", "MUTE", ())]
