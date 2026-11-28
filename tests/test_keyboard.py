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
