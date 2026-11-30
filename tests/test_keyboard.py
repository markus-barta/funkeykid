"""Unit tests for the pure keyboard/payload helpers (FUNK-59, FUNK-58).

Run: python -m pytest tests/ (no evdev or hardware needed).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import time  # noqa: E402

from keyboard import KeyboardListener, select_keyboard_nodes  # noqa: E402

# Opaque stand-ins: real values are Bluetooth addresses, which never go into the repo.
BT_UNIQ = "test-bt-device-1"
OTHER_UNIQ = "test-bt-device-2"
ADAPTER = "test-bt-adapter"        # Bluetooth phys = the host adapter, shared by all BT devices


def node(path, name, phys="", uniq=""):
    return {"path": path, "name": name, "phys": phys, "uniq": uniq}


def paths(nodes):
    return [n["path"] for n in nodes]


def test_matches_all_suffix_nodes_of_bluetooth_keyboard():
    nodes = [
        node("/dev/input/event3", "Power Button"),
        node("/dev/input/event12", "ACME BK03", ADAPTER, BT_UNIQ),
        node("/dev/input/event13", "ACME BK03 Consumer Control", ADAPTER, BT_UNIQ),
        node("/dev/input/event14", "ACME BK03 System Control", ADAPTER, BT_UNIQ),
        node("/dev/input/event6", "Apple, Inc Apple Keyboard", "usb-0000:00:14.0-2/input0"),
    ]
    assert paths(select_keyboard_nodes(nodes, "ACME BK03")) == [
        "/dev/input/event12", "/dev/input/event13", "/dev/input/event14"]


def test_groups_differently_named_node_by_bluetooth_address():
    nodes = [
        node("/dev/input/event12", "ACME BK03", ADAPTER, BT_UNIQ),
        node("/dev/input/event15", "Vendor HID Extra", ADAPTER, BT_UNIQ),
    ]
    assert paths(select_keyboard_nodes(nodes, "ACME BK03")) == [
        "/dev/input/event12", "/dev/input/event15"]


def test_shared_bluetooth_adapter_phys_never_groups_other_devices():
    nodes = [
        node("/dev/input/event12", "ACME BK03", ADAPTER, BT_UNIQ),
        node("/dev/input/event20", "Some BT Mouse", ADAPTER, OTHER_UNIQ),
        node("/dev/input/event21", "Other BT Thing", ADAPTER, ""),
    ]
    assert paths(select_keyboard_nodes(nodes, "ACME BK03")) == ["/dev/input/event12"]


def test_groups_usb_interfaces_of_same_device_by_phys_parent():
    nodes = [
        node("/dev/input/event7", "Kids Board", "usb-0000:00:14.0-1/input0"),
        node("/dev/input/event8", "Kids Board Vendor Keys", "usb-0000:00:14.0-1/input1"),
        node("/dev/input/event9", "Unrelated", "usb-0000:00:14.0-1/input2"),
        node("/dev/input/event10", "Unrelated", "usb-0000:00:14.0-2/input0"),
    ]
    # event9 shares the USB parent, so it is the same physical device
    assert paths(select_keyboard_nodes(nodes, "Kids Board")) == [
        "/dev/input/event7", "/dev/input/event8", "/dev/input/event9"]


def _listener_with_recorded_restarts(name):
    kl = KeyboardListener(name)
    restarts = []

    def fake_restart(device_name=None):
        device_name = device_name or kl._desired_device
        restarts.append(device_name)
        kl.device_name = device_name

    kl.restart = fake_restart
    return kl, restarts


def _settle(seconds=0.3):
    time.sleep(seconds)


def test_set_device_switches_and_is_idempotent():
    kl, restarts = _listener_with_recorded_restarts("ACME BK03")
    kl.set_device("Other Kid Board")
    _settle()
    assert restarts == ["Other Kid Board"] and kl.device_name == "Other Kid Board"
    kl.set_device("Other Kid Board")
    _settle()
    assert restarts == ["Other Kid Board"]


def test_prefix_requires_space_separator_and_empty_name_matches_nothing():
    nodes = [
        node("/dev/input/event12", "ACME BK03", ADAPTER, BT_UNIQ),
        node("/dev/input/event30", "ACME BK030", ADAPTER, OTHER_UNIQ),
    ]
    assert paths(select_keyboard_nodes(nodes, "ACME BK03")) == ["/dev/input/event12"]
    assert select_keyboard_nodes(nodes, "") == []
    assert select_keyboard_nodes(nodes, None) == []


def test_set_device_latest_request_wins_while_restart_in_progress():
    """Round-2 finding 1: B then A again while a restart holds the lifecycle
    lock must end on A, not on the superseded B."""
    kl, restarts = _listener_with_recorded_restarts("ACME BK03")
    with kl._lifecycle:                 # a reconnect restart is in progress
        kl.set_device("Other Kid Board")
        kl.set_device("ACME BK03")
        _settle(0.1)
        assert restarts == []           # appliers are waiting for the lock
    _settle()
    assert kl.device_name == "ACME BK03"
    assert restarts == []               # the superseded switch never ran


def _connected_listener(events=None):
    kl = KeyboardListener("ACME BK03")
    kl._running = True
    if events is not None:
        kl.on_connection_change(lambda connected, status: events.append((connected, status)))
    wanted = {"/dev/input/event12": node("/dev/input/event12", "ACME BK03", ADAPTER, BT_UNIQ)}
    kl._set_status(kl._gen, {"/dev/input/event12": object()}, {"/dev/input/event12"}, wanted)
    return kl


def test_last_seen_and_battery_survive_a_disconnect():
    """FUNK-101: a sleeping keyboard keeps when it was last connected and its last battery level."""
    events = []
    kl = _connected_listener(events)
    assert kl.get_status()["last_seen_at"] is None and kl.get_status()["last_battery_level"] is None
    kl._set_battery(kl._gen, 12)
    before = time.time()
    kl._set_status(kl._gen, {}, set(), {})
    st = kl.get_status()
    assert st["connected"] is False and st["searching"] is True and st["battery_level"] is None
    assert before <= st["last_seen_at"] <= time.time() and st["last_battery_level"] == 12
    assert events[-1][0] is False and events[-1][1]["last_seen_at"] == st["last_seen_at"]
    seen = st["last_seen_at"]
    time.sleep(0.01)
    kl._set_status(kl._gen, {}, set(), {})           # still asleep: the time stays
    assert kl.get_status()["last_seen_at"] == seen


def test_an_unknown_battery_level_keeps_the_last_known_one():
    kl = _connected_listener()
    kl._set_battery(kl._gen, 40)
    kl._set_battery(kl._gen, None)
    assert kl.battery_level is None and kl.last_battery_level == 40


def test_stop_records_last_seen_only_for_a_connected_keyboard():
    kl = KeyboardListener("ACME BK03")
    kl.stop()
    assert kl.last_seen_at is None
    kl = _connected_listener()
    kl.stop()
    assert kl.last_seen_at is not None


def test_another_device_forgets_what_was_known_about_the_old_one():
    """FUNK-101: the same device keeps it over "Neu verbinden"; another device starts empty."""
    events = []
    kl = _connected_listener(events)
    kl.start = lambda: None
    kl._set_battery(kl._gen, 12)
    kl.restart()                                     # "Neu verbinden"
    assert kl.last_seen_at is not None and kl.last_battery_level == 12
    kl = _connected_listener(events)
    kl.start = lambda: None
    kl._set_battery(kl._gen, 12)
    events.clear()
    kl.restart("Other Kid Board")
    assert kl.last_seen_at is None and kl.last_battery_level is None
    assert events[-1][1]["last_seen_at"] is None and events[-1][1]["device_name"] == "Other Kid Board"


def test_the_mqtt_payload_carries_neither_field():
    from display import keyboard_info_payload
    kl = _connected_listener()
    kl._set_battery(kl._gen, 12)
    kl.stop()
    assert not {"last_seen_at", "last_battery_level"} & set(keyboard_info_payload(kl.get_status()))


def test_every_snapshot_is_consistent_while_the_device_changes():
    """FUNK-101 review: a reader must never see keyboard B with the history of keyboard A."""
    import threading
    kl = _connected_listener()
    kl.start = lambda: None
    kl._set_battery(kl._gen, 12)
    kl._set_status(kl._gen, {}, set(), {})
    seen, stop = [], threading.Event()

    def read():
        while not stop.is_set():
            seen.append(kl.get_status())

    reader = threading.Thread(target=read)
    reader.start()
    try:
        time.sleep(0.02)
        kl.restart("Other Kid Board")
        time.sleep(0.02)
    finally:
        stop.set()
        reader.join()
    for st in seen:
        assert (st["device_name"] == "ACME BK03") == (st["last_battery_level"] == 12) == (st["last_seen_at"] is not None)
    assert {st["device_name"] for st in seen} == {"ACME BK03", "Other Kid Board"}


def test_the_name_and_the_history_change_under_one_lock():
    kl = _connected_listener()
    kl.start = lambda: None
    with kl._lock:
        import threading
        t = threading.Thread(target=kl.restart, args=("Other Kid Board",))
        t.start()
        time.sleep(0.05)
        assert kl.device_name == "ACME BK03"         # not renamed before the lock
    t.join(5)
    assert kl.device_name == "Other Kid Board" and kl.last_seen_at is None


def test_gen_tells_the_listener_run():
    kl = _connected_listener()
    kl.start = lambda: None
    before = kl.get_status()["gen"]
    kl.restart()
    assert kl.get_status()["gen"] > before


def test_settling_ends_with_the_first_look_and_is_always_reported():
    """FUNK-101: the page ignores "not connected" while a restarted listener has not looked yet."""
    events, statuses = [], []
    kl = _connected_listener(events)
    kl.on_status_change(statuses.append)
    started = []

    def fake_start():
        started.append(1)
        with kl._lock:
            kl._gen += 1
            kl._running = True
            kl._settling = True
            kl._settle_by = time.monotonic() + 5

    kl.start = fake_start
    kl.restart()
    assert events[-1][0] is False and events[-1][1]["settling"] is True
    assert kl.get_status()["settling"] is True
    kl._set_status(kl._gen, {}, set(), {})           # first look: not there, same as before
    assert statuses and statuses[-1]["settling"] is False and statuses[-1]["connected"] is False
    n = len(statuses)
    kl._set_status(kl._gen, {}, set(), {})
    assert len(statuses) == n                        # only once
    kl.stop()
    assert kl.get_status()["settling"] is False


def test_a_first_look_that_hangs_ends_settling_with_a_callback():
    statuses = []
    kl = _connected_listener()
    kl.on_status_change(statuses.append)
    kl._settling, kl._settle_by = True, time.monotonic() + 60
    kl._settle_timeout(kl._gen)
    assert statuses == [] and kl.get_status()["settling"] is True
    kl._settle_by = time.monotonic() - 1
    kl._settle_timeout(kl._gen - 1)                  # an older run
    assert statuses == [] and kl.get_status()["settling"] is True
    kl._settle_timeout(kl._gen)
    assert statuses[-1]["settling"] is False
    kl._settle_timeout(kl._gen)
    assert len(statuses) == 1


def test_a_real_start_settles():
    kl = KeyboardListener("No Such Keyboard (FUNK-101 test)")
    statuses = []
    kl.on_status_change(statuses.append)
    kl.start()
    try:
        deadline = time.monotonic() + 5
        while kl.get_status()["settling"] and time.monotonic() < deadline:
            time.sleep(0.02)
        st = kl.get_status()
        assert st["settling"] is False and st["searching"] is True and st["connected"] is False
    finally:
        kl.stop()


def test_what_is_known_from_before_a_restart_is_taken_over_per_device():
    """FUNK-123: at the start and on a change of the device; a device nothing is known about starts empty."""
    kept = {"ACME BK03": (1_795_973_647, 9)}
    kl = KeyboardListener("ACME BK03", known=lambda name: kept.get(name, (None, None)))
    kl.start = lambda: None
    st = kl.get_status()
    assert (st["last_seen_at"], st["last_battery_level"]) == (1_795_973_647, 9)
    assert st["connected"] is False and st["battery_level"] is None
    kl.restart("Other Kid Board")
    assert kl.last_seen_at is None and kl.last_battery_level is None
    kl.restart("ACME BK03")
    assert (kl.last_seen_at, kl.last_battery_level) == (1_795_973_647, 9)
    kl.restart()                                     # "Neu verbinden" keeps what this run knows
    kl.last_battery_level = 8
    kl.restart()
    assert kl.last_battery_level == 8


def test_only_a_device_that_was_connected_here_is_observed():
    """FUNK-123: what was taken over from before a restart is no news; after a connection it is, also while asleep."""
    kl = KeyboardListener("ACME BK03", known=lambda name: (1_795_973_647, 9))
    kl.start = lambda: None
    assert kl.observed() is None
    kl.restart()
    assert kl.observed() is None
    wanted = {"/dev/input/event12": node("/dev/input/event12", "ACME BK03", ADAPTER, BT_UNIQ)}
    kl._set_status(kl._gen, {"/dev/input/event12": object()}, {"/dev/input/event12"}, wanted)
    assert kl.observed() == ("ACME BK03", True, 1_795_973_647, 9)
    kl._set_battery(kl._gen, 8)
    kl._set_status(kl._gen, {}, set(), {})
    name, connected, at, level = kl.observed()
    assert (name, connected, level) == ("ACME BK03", False, 8) and at > 1_795_973_647
    kl.restart()                                     # "Neu verbinden"
    assert kl.observed()[3] == 8
    kl.restart("Other Kid Board")
    assert kl.observed() is None
