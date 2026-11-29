"""The numbered keyboard snapshots of the server (FUNK-101)."""
import asyncio
import json
import os
import sys
import threading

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
