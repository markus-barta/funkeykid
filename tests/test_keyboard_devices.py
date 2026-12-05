"""FUNK-147: the part of keyboard.py that holds the child's keyboard: opening and grabbing its nodes, a
vanished node, a grab another process holds (and its timed retry), reading key events, a node that fails
while it is read, reconnecting, and stopping while events are being read.

No evdev, no hardware, no real waiting: a fake evdev module, a fake select() and, for _sync_nodes, a
fake clock. Run: python -m pytest tests/
"""
import os
import sys
import threading
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import keyboard  # noqa: E402
from keyboard import KeyboardListener  # noqa: E402

NAME = "ACME BK03"
UNIQ = "test-bt-device-1"           # an opaque stand-in: a real one is a Bluetooth address
CODES = {30: "KEY_A", 44: "KEY_Z", 42: "KEY_LEFTSHIFT", 54: "KEY_RIGHTSHIFT", 2: "KEY_1"}
WAIT = 5                            # seconds a test waits for something that comes at once


def node(path, name=NAME):
    return {"path": path, "name": name, "phys": "", "uniq": UNIQ}


class Event:
    def __init__(self, code, value, type=1):
        self.type, self.code, self.value = type, code, value


class Device:
    """A node: open, grab, read what is queued for it, close."""

    def __init__(self, world, path):
        self.world, self.path = world, path
        self.queue, self.grabbed, self.closed, self.reads, self.failed_read = [], False, False, 0, False
        if path in world.unopenable:
            raise OSError(13, "Permission denied", path)
        world.devices.setdefault(path, []).append(self)

    def grab(self):
        if self.path in self.world.held_elsewhere:
            raise OSError(16, "Device or resource busy")
        self.grabbed = True

    def ungrab(self):
        self.grabbed = False

    def close(self):
        self.closed = True

    def read(self):
        self.reads += 1
        if self.path in self.world.fail_next_read:        # switched off in the middle of this read
            self.world.fail_next_read.discard(self.path)
            self.world.nodes = [n for n in self.world.nodes if n["path"] != self.path]
            self.failed_read = True
            raise OSError(19, "No such device")
        events, self.queue = self.queue, []
        return iter(events)


class World:
    """The fake input system: which nodes exist, which cannot be opened or grabbed, and the clock."""

    def __init__(self):
        self.nodes, self.devices = [], {}
        self.unopenable, self.held_elsewhere, self.fail_next_read = set(), set(), set()
        self.log = []                                     # "scan" / "select failed", in order
        self.now = 1000.0
        self.changed = threading.Condition()

    def device(self, path):
        return self.devices[path][-1]

    def press(self, path, code, value=1):
        with self.changed:
            self.device(path).queue.append(Event(code, value))
            self.changed.notify_all()

    def poke(self):
        with self.changed:
            self.changed.notify_all()

    # what keyboard.py calls
    def scan(self):
        self.log.append("scan")
        return [dict(n) for n in self.nodes]

    def select(self, rlist, wlist, xlist, timeout):
        with self.changed:
            ready = [d for d in rlist if d.queue or d.path in self.fail_next_read]
            if not ready:
                self.changed.wait(timeout)
                ready = [d for d in rlist if d.queue or d.path in self.fail_next_read]
        return ready, [], []


def fake_evdev(world):
    class KeyEvent:
        key_down, key_up = 1, 0

        def __init__(self, event):
            self.keycode = CODES.get(event.code, f"KEY_{event.code}")
            self.keystate = event.value
    return types.SimpleNamespace(
        InputDevice=lambda path: Device(world, path),
        ecodes=types.SimpleNamespace(EV_KEY=1, KEY_LEFTSHIFT=42, KEY_RIGHTSHIFT=54),
        categorize=KeyEvent, KeyEvent=KeyEvent)


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(keyboard, "evdev", fake_evdev(w))
    monkeypatch.setattr(keyboard, "scan_input_nodes", w.scan)
    monkeypatch.setattr(keyboard, "select", types.SimpleNamespace(select=w.select))
    monkeypatch.setattr(keyboard, "RESCAN_SECONDS", 0.0)       # every loop looks again: no waiting for a rescan
    monkeypatch.setattr(keyboard, "IDLE_POLL_SECONDS", 0.005)
    monkeypatch.setattr(keyboard, "SELECT_TIMEOUT_SECONDS", 0.005)
    real = keyboard.time                                       # the battery loop's half-second naps, short
    monkeypatch.setattr(keyboard, "time", types.SimpleNamespace(monotonic=real.monotonic, time=real.time,
                                                                sleep=lambda s: real.sleep(min(s, 0.005))))
    w.battery = [None]                                         # what the next battery reads give (the last one stays)

    def read_battery(self, prim):
        level = w.battery.pop(0) if len(w.battery) > 1 else w.battery[0]
        if isinstance(level, Exception):
            raise level
        return level
    monkeypatch.setattr(KeyboardListener, "_read_battery", read_battery)
    monkeypatch.setattr(keyboard, "BATTERY_REFRESH_SECONDS", 0.0)
    return w


@pytest.fixture
def clock(world, monkeypatch):
    """time.monotonic() of keyboard.py under the test's hand (for _sync_nodes, which runs in the test's thread)."""
    fake = types.SimpleNamespace(monotonic=lambda: world.now, time=lambda: world.now, sleep=lambda s: None)
    monkeypatch.setattr(keyboard, "time", fake)
    return world


# ── _sync_nodes: one look, in the test's own thread ──────────────────────────

def test_every_node_of_the_keyboard_is_opened_and_grabbed(clock):
    clock.nodes = [node("/dev/input/event12"), node("/dev/input/event13", NAME + " Consumer Control"),
                   node("/dev/input/event3", "Power Button") | {"uniq": ""}]
    kl, open_devs, grabbed = KeyboardListener(NAME), {}, set()
    wanted = kl._sync_nodes(open_devs, grabbed)
    assert sorted(wanted) == ["/dev/input/event12", "/dev/input/event13"]
    assert sorted(open_devs) == sorted(grabbed) == sorted(wanted)
    assert all(clock.device(p).grabbed for p in wanted) and "/dev/input/event3" not in clock.devices


def test_a_vanished_node_is_released_and_forgotten(clock):
    clock.nodes = [node("/dev/input/event12"), node("/dev/input/event13", NAME + " Consumer Control")]
    kl, open_devs, grabbed = KeyboardListener(NAME), {}, set()
    kl._sync_nodes(open_devs, grabbed)
    kl._shift_held["/dev/input/event13"] = {42}
    kl._mods_held["/dev/input/event13"] = {"LEFTCTRL"}
    gone = clock.device("/dev/input/event13")
    clock.nodes = clock.nodes[:1]
    kl._sync_nodes(open_devs, grabbed)
    assert list(open_devs) == ["/dev/input/event12"] and grabbed == {"/dev/input/event12"}
    assert gone.closed and not gone.grabbed
    assert "/dev/input/event13" not in kl._shift_held and "/dev/input/event13" not in kl._mods_held


def test_a_node_another_process_holds_is_tried_again_after_the_wait(clock):
    path = "/dev/input/event12"
    clock.nodes, clock.held_elsewhere = [node(path)], {path}
    kl, open_devs, grabbed = KeyboardListener(NAME), {}, set()
    kl._sync_nodes(open_devs, grabbed)
    assert path in open_devs and path not in grabbed and kl._grab_failed_at[path] == clock.now
    clock.held_elsewhere = set()                       # free now, but the wait is not over
    clock.now += keyboard.GRAB_RETRY_SECONDS - 0.1
    kl._sync_nodes(open_devs, grabbed)
    assert path not in grabbed
    clock.now += 0.2
    kl._sync_nodes(open_devs, grabbed)
    assert path in grabbed and path not in kl._grab_failed_at and clock.device(path).grabbed
    assert len(clock.devices[path]) == 1                # the open node was kept, not opened again


def test_a_node_that_cannot_be_opened_does_not_stop_the_others(clock):
    clock.nodes = [node("/dev/input/event12"), node("/dev/input/event13", NAME + " Consumer Control")]
    clock.unopenable = {"/dev/input/event13"}
    kl, open_devs, grabbed = KeyboardListener(NAME), {}, set()
    wanted = kl._sync_nodes(open_devs, grabbed)
    assert sorted(wanted) == ["/dev/input/event12", "/dev/input/event13"]
    assert list(open_devs) == ["/dev/input/event12"] == list(grabbed)


def test_a_scan_that_fails_releases_everything(clock, monkeypatch):
    clock.nodes = [node("/dev/input/event12")]
    kl, open_devs, grabbed = KeyboardListener(NAME), {}, set()
    kl._sync_nodes(open_devs, grabbed)
    held = clock.device("/dev/input/event12")

    def broken():
        raise OSError("sysfs gone")
    monkeypatch.setattr(keyboard, "scan_input_nodes", broken)
    assert kl._sync_nodes(open_devs, grabbed) == {}
    assert open_devs == {} and grabbed == set() and held.closed and not held.grabbed


# ── _run: the listener's own thread ─────────────────────────────────────────

class Recorder:
    """What the listener tells: keys, connection changes, status; each one can be waited for."""

    def __init__(self, kl):
        self.keys, self.connections, self.cond = [], [], threading.Condition()
        kl.on_key(self.key)
        kl.on_connection_change(self.connection)
        kl.on_status_change(lambda status: self.tell())
        self.on_key = None

    def tell(self):
        with self.cond:
            self.cond.notify_all()

    def key(self, key, raw, mods):
        self.keys.append((key, raw, mods))
        if self.on_key:
            self.on_key(key)
        self.tell()

    def connection(self, connected, status):
        self.connections.append((connected, status["exclusive"]))
        self.tell()

    def until(self, check):
        with self.cond:
            assert self.cond.wait_for(check, WAIT), "did not happen"


@pytest.fixture
def listener(world):
    before = set(threading.enumerate())
    kl = KeyboardListener(NAME, layout="de", debounce_seconds=0)
    rec = Recorder(kl)
    yield kl, rec
    kl.stop()
    world.poke()
    ours = [t for t in threading.enumerate() if t not in before and t.name.startswith("keyboard")]
    for t in ours:                                      # the listener and the battery threads of every start
        t.join(WAIT)
    assert not [t.name for t in ours if t.is_alive()]   # before the patches are undone


def test_a_keyboard_that_appears_is_grabbed_and_its_keys_arrive(world, listener):
    kl, rec = listener
    world.nodes = [node("/dev/input/event12")]
    kl.start()
    rec.until(lambda: rec.connections == [(True, True)])
    assert kl.get_status()["exclusive"] and world.device("/dev/input/event12").grabbed
    world.press("/dev/input/event12", 42)               # Shift held …
    world.press("/dev/input/event12", 2)                # … and 1: a favorite
    world.press("/dev/input/event12", 30)
    rec.until(lambda: len(rec.keys) == 3)
    assert [k for k, raw, mods in rec.keys] == ["LEFTSHIFT", "SHIFT_1", "A"] and kl.last_key == "A"


def test_a_node_that_fails_while_read_is_dropped_and_the_keyboard_comes_back(world, listener):
    kl, rec = listener
    path = "/dev/input/event12"
    world.nodes = [node(path)]
    kl.start()
    rec.until(lambda: rec.connections == [(True, True)])
    first = world.device(path)
    with world.changed:                                 # the next read of the node fails and the node is gone
        world.fail_next_read.add(path)
        world.changed.notify_all()
    rec.until(lambda: rec.connections and rec.connections[-1] == (False, False))
    assert first.failed_read and first.closed and not first.grabbed and not kl.get_status()["connected"]
    assert kl.last_seen_at is not None
    world.nodes = [node(path)]                          # switched on again
    world.poke()
    rec.until(lambda: rec.connections and rec.connections[-1] == (True, True))
    again = world.device(path)
    assert again is not first and again.grabbed
    world.press(path, 30)
    rec.until(lambda: rec.keys)
    assert rec.keys[0][0] == "A"


def test_stopping_while_events_are_read_releases_the_keyboard_and_delivers_no_more(world, listener):
    kl, rec = listener
    path = "/dev/input/event12"
    world.nodes = [node(path)]
    kl.start()
    rec.until(lambda: rec.connections == [(True, True)])
    rec.on_key = lambda key: kl.stop()                  # the first key of a burst stops the listener
    dev, thread = world.device(path), kl._thread
    with world.changed:                                  # one read with three keys
        dev.queue += [Event(30, 1), Event(44, 1), Event(2, 1)]
        world.changed.notify_all()
    thread.join(WAIT)
    assert not thread.is_alive()
    assert [k for k, raw, mods in rec.keys] == ["A"]     # the rest of that read was not delivered
    assert dev.closed and not dev.grabbed
    status = kl.get_status()
    assert not status["connected"] and not status["exclusive"] and status["nodes"] == []
    world.press(path, 30)                                # nothing listens any more
    assert [k for k, raw, mods in rec.keys] == ["A"]


def test_a_restart_hands_the_keyboard_to_the_new_listener_only(world, listener):
    kl, rec = listener
    path = "/dev/input/event12"
    world.nodes = [node(path)]
    kl.start()
    rec.until(lambda: rec.connections == [(True, True)])
    old_dev, old_thread = world.device(path), kl._thread
    kl.restart()
    assert not old_thread.is_alive() and old_dev.closed and not old_dev.grabbed
    rec.until(lambda: kl.get_status()["exclusive"])
    new_dev = world.device(path)
    assert new_dev is not old_dev and new_dev.grabbed
    old_dev.queue.append(Event(44, 1))                  # the released node: nobody reads it
    world.press(path, 30)
    rec.until(lambda: rec.keys)
    assert [k for k, raw, mods in rec.keys] == ["A"] and old_dev.queue      # the old node's key was never read


def test_the_battery_is_read_while_connected_and_the_last_level_is_kept(world, listener):
    kl, rec = listener
    world.battery = [42, OSError("bluetoothctl hangs"), 17]
    world.nodes = [node("/dev/input/event12")]
    kl.start()
    rec.until(lambda: rec.connections == [(True, True)])
    rec.until(lambda: kl.get_status().get("battery_level") == 17)
    assert kl.last_battery_level == 17
    world.nodes = []                                    # switched off: no level now, the last one is kept
    world.poke()
    rec.until(lambda: rec.connections and rec.connections[-1] == (False, False))
    status = kl.get_status()
    assert status["battery_level"] is None and status["last_battery_level"] == 17


def test_a_read_that_would_block_keeps_the_node(world, listener, monkeypatch):
    kl, rec = listener
    path = "/dev/input/event12"
    world.nodes = [node(path)]
    kl.start()
    rec.until(lambda: rec.connections == [(True, True)])
    dev, blocked = world.device(path), threading.Event()
    real_read = Device.read

    def read_once_blocking(self):
        if not blocked.is_set():
            blocked.set()
            raise BlockingIOError(11, "Resource temporarily unavailable")
        return real_read(self)
    monkeypatch.setattr(Device, "read", read_once_blocking)
    world.press(path, 44)                               # ready, but its first read would block
    rec.until(lambda: rec.keys)
    assert blocked.is_set() and rec.keys[0][0] == "Y" and not dev.closed and rec.connections == [(True, True)]


def test_a_select_that_fails_looks_for_the_nodes_again(world, listener, monkeypatch):
    kl, rec = listener
    path = "/dev/input/event12"
    world.nodes = [node(path)]
    short = keyboard.time                               # the world fixture's: real time, short naps
    monkeypatch.setattr(keyboard, "time", types.SimpleNamespace(       # time stands still: no rescan comes by itself
        monotonic=lambda: 1000.0, time=short.time, sleep=short.sleep))
    monkeypatch.setattr(keyboard, "RESCAN_SECONDS", 10.0)
    failed, real_select = threading.Event(), world.select

    def select(rlist, wlist, xlist, timeout):
        if not failed.is_set():
            world.log.append("select failed")
            failed.set()
            raise ValueError("file descriptor cannot be a negative integer")
        return real_select(rlist, wlist, xlist, timeout)
    monkeypatch.setattr(keyboard, "select", types.SimpleNamespace(select=select))
    kl.start()
    assert failed.wait(WAIT)
    rec.until(lambda: rec.connections == [(True, True)])
    world.press(path, 30)
    rec.until(lambda: rec.keys)
    assert world.log == ["scan", "select failed", "scan"]           # the failure, and only it, made the second look
    assert rec.keys[0][0] == "A" and len(world.devices[path]) == 1      # the node was kept, not opened again
