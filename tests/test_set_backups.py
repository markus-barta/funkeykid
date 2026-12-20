"""Earlier states of the sets: kept by themselves, and a set can be brought back (FUNK-114)."""
import asyncio
import copy
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import setbackup  # noqa: E402

DAY = 86400


def entry(i, word, **more):
    return {"id": i, "word": word, "enabled": True, "image": "", "tracks": {}, **more}


def a_set(name="A", *words):
    return {"name": name, "letters": {"A": {"entries": [entry(f"entry-{w}", w) for w in words]}}, "numbers": {}}


class Clock:
    def __init__(self, t=time.mktime((2026, 11, 2, 12, 0, 0, 0, 0, -1))):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def kept(tmp_path, clock):
    logs = []
    b = setbackup.SetBackups(str(tmp_path / "states"), now=clock, log=lambda *a, **k: logs.append(a[0]))
    b.logs = logs
    return b


def whys(b):
    return [why for _, why, _ in b._files()]


# ── keeping ──

def test_a_state_is_kept_once_until_the_sets_change(kept, clock):
    sets = {"a": a_set("A", "Affe")}
    assert kept.take(sets, "a", "start") and kept.take(sets, "a", "start") is None
    clock.t += 5
    assert kept.take(copy.deepcopy(sets), "a", "day") is None
    sets["a"]["letters"]["A"]["entries"].append(entry("e2", "Aal"))
    assert kept.take(sets, "a", "day")
    assert whys(kept) == ["day", "start"]
    newest = os.path.join(kept.folder, kept._files()[0][2])
    with open(newest) as f:
        assert json.load(f) == {"at": clock.t, "why": "day", "active_set": "a", "sets": sets}
    assert [n for n in os.listdir(kept.folder) if n.endswith(".tmp")] == []


def test_another_process_knows_the_newest_state(kept, clock):
    sets = {"a": a_set("A", "Affe")}
    kept.take(sets, "a", "start")
    again = setbackup.SetBackups(kept.folder, now=clock)
    clock.t += 60
    assert again.take(sets, "a", "start") is None
    with open(os.path.join(kept.folder, kept._files()[0][2]), "w") as f:
        f.write("{")                                    # damaged: no reason not to keep one
    again = setbackup.SetBackups(kept.folder, now=clock)
    assert again.take(sets, "a", "start")


def mode(path):
    return os.stat(path).st_mode & 0o777


def test_the_folder_is_private(kept, clock):
    old = os.umask(0o022)
    try:
        kept.take({"a": a_set("A")}, "a", "start")
    finally:
        os.umask(old)
    assert mode(kept.folder) == 0o700


@pytest.mark.parametrize("before", [0o755, 0o750, 0o500])
def test_a_folder_from_before_is_made_private(kept, clock, monkeypatch, before):
    os.makedirs(kept.folder)
    os.chmod(kept.folder, before)
    kept.take({"a": a_set("A")}, "a", "start")
    assert mode(kept.folder) == 0o700

    def no(*a):
        raise PermissionError(1, "Operation not permitted")
    os.chmod(kept.folder, 0o755)
    monkeypatch.setattr(setbackup.os, "chmod", no)
    clock.t += 1
    assert kept.take({"a": a_set("B")}, "a", "start") and "cannot be made private" in kept.logs[-1]


def test_the_log_says_nothing_of_a_damaged_set(kept, clock):
    kept.take({"a": {"letters": {"A": {"entries": ["Geheim"]}}}}, "a", "start")
    kept._normalize = lambda s: (_ for _ in ()).throw(ValueError("Geheim"))
    kept.states()
    assert len(kept.logs) == 1 and "damaged (ValueError)" in kept.logs[0] and "Geheim" not in kept.logs[0]


def test_before_a_deletion_it_is_always_kept(kept, clock):
    sets = {"a": a_set("A", "Affe"), "b": a_set("B")}
    kept.take(sets, "a", "start")
    assert kept.take(sets, "a", "delete")               # the same moment, the same sets
    assert whys(kept) == ["delete", "start"]


def test_no_sets_no_state(kept):
    assert kept.take(None, None, "start") is None and kept.take({}, None, "start") is None
    assert kept.states() == []


def test_a_clock_that_goes_back_keeps_the_order(kept, clock):
    kept.take({"a": a_set("A", "Affe")}, "a", "start")
    clock.t = 1000.0                                    # no real-time clock yet
    assert kept.take({"a": a_set("A", "Aal")}, "a", "start")
    words = [list(s["sets"]["a"]["words"]) for s in kept.states()]
    assert words == [[("A", "entry-Aal")], [("A", "entry-Affe")]]
    kept.take({"b": a_set("B")}, "b", "delete")
    assert len(kept._files()) == 3


def test_what_is_dropped(kept, clock):
    start = clock.t
    for day in range(45):
        for hour in (8, 12, 16):
            clock.t = start + day * DAY + hour * 60
            kept.take({"a": a_set(f"{day}-{hour}")}, "a", "start")
    files = kept._files()
    names = [list(s["sets"].values())[0]["name"] for s in kept.states()]
    assert names[:10] == ["44-16", "44-12", "44-8", "43-16", "43-12", "43-8", "42-16", "42-12", "42-8", "41-16"]
    assert names[10:] == [f"{d}-8" for d in range(41, 14, -1)]      # the first of every day, 30 days back
    assert len(files) == len(names)


def test_a_state_before_a_deletion_stays_thirty_days(kept, clock):
    kept.take({"a": a_set("first of the day")}, "a", "start")
    clock.t += 60
    kept.take({"a": a_set("A"), "b": a_set("B")}, "a", "delete")
    for n in range(40):
        clock.t += 60
        kept.take({"a": a_set(f"{n}")}, "a", "start")
    assert whys(kept).count("delete") == 1
    clock.t += 29 * DAY
    kept.take({"a": a_set("later")}, "a", "day")
    assert whys(kept).count("delete") == 1
    for n in range(12):
        clock.t += DAY
        kept.take({"a": a_set(f"much later {n}")}, "a", "day")
    assert whys(kept).count("delete") == 0


def test_never_more_than_the_limit(kept, clock):
    for n in range(setbackup.KEEP_MAX + 15):
        clock.t += 1
        kept.take({"a": a_set(f"{n}")}, "a", "delete")
    assert len(kept._files()) == setbackup.KEEP_MAX
    assert kept.states()[0]["sets"]["a"]["name"] == f"{setbackup.KEEP_MAX + 14}"


def test_a_state_that_cannot_be_dropped_is_still_kept(kept, clock, monkeypatch):
    def no(path):
        raise PermissionError(13, "no")
    for n in range(12):
        clock.t += 1
        if n == 11:
            monkeypatch.setattr(setbackup.os, "remove", no)
        assert kept.take({"a": a_set(f"{n}")}, "a", "start")
    assert len(kept.logs) == 1 and "not dropped" in kept.logs[0]


def test_other_files_are_left_alone(kept, clock):
    os.makedirs(kept.folder)
    current_tmp = setbackup.atomicwrite.tmp_prefix("sets-1764457200000-day.json") + "0" * 16 + ".tmp"
    for n in ("sets-1.json", "notes.txt", ".sets-1764457200000-day.json.abc.tmp", current_tmp):
        with open(os.path.join(kept.folder, n), "w") as f:
            f.write("x")
    for n in range(setbackup.KEEP_MAX + 3):
        clock.t += 1
        kept.take({"a": a_set(f"{n}")}, "a", "start")
    kept.purge_temp_files()
    assert sorted(n for n in os.listdir(kept.folder) if not setbackup._FILE.fullmatch(n)) == ["notes.txt", "sets-1.json"]


# ── reading ──

def test_a_damaged_state_or_set_hides_no_other(kept, clock):
    kept.take({"a": a_set("A", "Affe")}, "a", "start")
    clock.t += 1
    kept.take({"a": a_set("A", "Aal"), "broken": {"letters": [1]}, "broken2": "x"}, "a", "start")
    clock.t += 1
    kept.take({"a": a_set("A", "Ast")}, "a", "start")
    with open(os.path.join(kept.folder, kept._files()[0][2]), "w") as f:
        f.write('{"sets": [')
    states = kept.states()
    assert [list(s["sets"]) for s in states] == [[], ["a"], ["a"]]
    assert [s["damaged"] for s in states] == [True, True, False]
    n = len(kept.logs)
    assert n == 3 and kept.states() == states and len(kept.logs) == n       # said once


def test_a_state_that_cannot_be_read_now_is_read_later(kept, clock, monkeypatch):
    kept.take({"a": a_set("A", "Affe")}, "a", "start")
    real = kept._load
    monkeypatch.setattr(kept, "_load", lambda name: (_ for _ in ()).throw(OSError(5, "I/O error")))
    assert kept.read() == ([], 1) and kept.names() is None
    monkeypatch.setattr(kept, "_load", real)
    assert len(kept.states()) == 1 and kept.read()[1] == 0 and kept.names() is not None


def test_a_folder_that_cannot_be_read_is_not_an_empty_one(kept, clock, monkeypatch):
    assert kept.read() == ([], 0) and kept.names() == set()         # none kept yet
    kept.take({"a": a_set("A", "Affe")}, "a", "start")

    def no(path):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(setbackup.os, "listdir", no)
    assert kept.names() is None
    for reading in (kept.read, lambda: kept.get("1", "a"), lambda: kept.take({"a": a_set("A")}, "a", "delete")):
        with pytest.raises(OSError):
            reading()


def test_old_states_go_also_while_nothing_changes(kept, clock):
    sets = {"a": a_set("A", "Affe")}
    for n in range(20):
        clock.t += 1
        kept.take(sets, "a", "delete")
    clock.t += 31 * DAY
    assert kept.take(sets, "a", "day") is None
    assert len(kept._files()) == setbackup.KEEP_NEWEST


def test_a_state_dropped_while_it_is_read_is_not_remembered(kept, clock, monkeypatch):
    kept.take({"a": a_set("A", "Affe")}, "a", "start")
    real = kept._load

    def slow(name):
        data = real(name)
        os.remove(os.path.join(kept.folder, name))
        return data
    monkeypatch.setattr(kept, "_load", slow)
    assert len(kept.states()) == 1 and kept._read == {}


def test_one_set_of_a_state(kept, clock):
    kept.take({"a": a_set("A", "Affe")}, "a", "start")
    sid = kept.states()[0]["id"]
    assert kept.get(sid, "a") == a_set("A", "Affe")
    assert kept.get(sid, "b") is None and kept.get("1", "a") is None and kept.get("../x", "a") is None


def test_names_a_state_refers_to(kept, clock):
    s = a_set("A")
    s["letters"]["A"]["entries"] = [entry("e1", "Affe", image="affe.png", tracks={"DE": {"file": "affe.mp3"}})]
    s["numbers"] = {"1": {"word": "eins", "backgrounds": [{"image": "eins.png"}]}}
    kept.take({"a": s}, "a", "start")
    clock.t += 1
    kept.take({"a": a_set("A")}, "a", "start")
    assert {"affe.png", "affe.mp3", "eins.png"} <= kept.names()


# ── comparing ──

def differ(old, now):
    states = [{"id": "1", "at": 1.0, "why": "day", "sets": {k: setbackup.summary(s) for k, s in old.items()}}]
    return setbackup.rows(states, {k: setbackup.summary(s) for k, s in now.items()})


def test_only_what_differs_is_listed():
    a = a_set("A", "Affe", "Aal")
    assert differ({"a": a}, {"a": copy.deepcopy(a)}) == []
    now = a_set("A", "Affe", "Ast")
    now["letters"]["A"]["entries"][0]["image"] = "neu.png"
    now["numbers"] = {"1": {"word": "eins"}}
    row = differ({"a": a}, {"a": now})[0]
    assert (row["set"], row["name"], row["letters"], row["words"], row["deleted"]) == ("a", "A", 1, 2, False)
    assert row["changes"] == {"gone": 1, "added": 1, "changed": 1, "numbers": 1, "other": False}


@pytest.mark.parametrize("change", [
    lambda s: s.update(name="B"), lambda s: s.update(description="x"), lambda s: s.update(track_order=[]),
    lambda s: s["letters"]["A"]["entries"].reverse(), lambda s: s["letters"].update(B={"entries": []}),
    lambda s: s["letters"]["A"].update(color="red"),
])
def test_the_rest_of_a_set_counts_too(change):
    now = a_set("A", "Affe", "Aal")
    change(now)
    assert differ({"a": a_set("A", "Affe", "Aal")}, {"a": now})[0]["changes"] == \
        {"gone": 0, "added": 0, "changed": 0, "numbers": 0, "other": True}


def test_an_entry_id_is_no_difference():
    """Entries got their ids at a start (FUNK-72); a state kept before has none."""
    a = a_set("A", "Affe", "Aal", "Aal")
    for e in a["letters"]["A"]["entries"]:
        e.pop("id")
    now = a_set("A", "Affe", "Aal")
    now["letters"]["A"]["entries"].append(entry("another", "Aal"))
    assert differ({"a": a}, {"a": now}) == [] and differ({"a": now}, {"a": a}) == []
    now["letters"]["A"]["entries"].append(entry("entry-Ast", "Ast"))
    now["letters"]["A"]["entries"].pop(1)
    assert differ({"a": a}, {"a": now})[0]["changes"] == {"gone": 1, "added": 1, "changed": 0, "numbers": 0, "other": False}


def test_each_state_of_a_set_is_listed_once():
    def st(i, **sets):
        return {"id": i, "at": float(i), "why": "day", "sets": {k: setbackup.summary(s) for k, s in sets.items()}}
    old, other, now = a_set("A", "Affe"), a_set("B", "Bär"), a_set("A", "Aal")
    states = [st("4", a=now, b=other), st("3", a=old, b=other), st("2", a=old, b=other), st("1", a=now, b=a_set("B"))]
    rows = setbackup.rows(states, {"a": setbackup.summary(now)})
    assert [(r["id"], r["set"], r["deleted"]) for r in rows] == [("4", "b", True), ("3", "a", False), ("1", "b", True)]
    assert rows[0]["changes"] is None


# ── the server ──

aiohttp = pytest.importorskip("aiohttp")
import server  # noqa: E402


class Req:
    can_read_body = True
    headers = {}

    def __init__(self, body=None, **match):
        self.body, self.match_info, self.query = body, match, {}

    async def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return json.loads(json.dumps(self.body))


@pytest.fixture
def st(monkeypatch, tmp_path):
    st = {"volume": 50, "active_set": "b", "sets": {"a": a_set("A", "Affe", "Aal"), "b": a_set("B", "Aal"), "c": a_set("C")}}
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(st))
    for name, value in {"settings": st, "SETTINGS_PATH": str(path), "_settings_write_mode": None, "current_volume": 50,
                        "letter_place": {"A": (None, 1)}, "last_letter": "A", "_heard": None, "_place_set": None, "keyboard": None, "display": None,
                        "SOUNDS_DIR": str(tmp_path / "sounds"), "IMAGES_DIR": str(tmp_path / "images")}.items():
        monkeypatch.setattr(server, name, value)
    monkeypatch.setattr(server, "_issued_media_names", set())
    monkeypatch.setattr(server, "events", [], raising=False)
    monkeypatch.setattr(server, "sse_broadcast", lambda name, data: server.events.append((name, data)))
    return st


def call(handler, req):
    r = asyncio.run(server._save_errors(req, handler))
    return r.status, json.loads(r.body)


def on_disk():
    with open(server.SETTINGS_PATH, encoding="utf-8") as f:
        return json.load(f)


def rows():
    status, d = call(server.api_set_backups, Req())
    assert status == 200, d
    return d["rows"]


def test_start_keeps_the_sets_as_read(st, monkeypatch):
    old = {"a": {"name": "A", "letters": {"A": {"entries": [{"word": "Affe", "sound": "affe.mp3"}]}}}}    # before tracks and ids
    with open(server.SETTINGS_PATH, "w") as f:
        json.dump({"active_set": "a", "sets": old}, f)
    server.load_settings()
    name = server.set_backups._files()[0][2]
    with open(os.path.join(server.set_backups.folder, name)) as f:
        assert json.load(f)["sets"] == old
    now = server.settings["sets"]["a"]["letters"]["A"]["entries"][0]
    assert now["tracks"]["FX"]["file"] == "affe.mp3" and now["id"] and rows() == []     # migrated is no difference
    server.load_settings()                              # the next start: as migrated
    server.load_settings()
    assert len(server.set_backups._files()) == 2


def test_a_start_works_when_nothing_can_be_kept(st, monkeypatch, capsys):
    def no(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server.set_backups, "take", no)
    assert server.load_settings()["active_set"] == "b"
    assert "state not kept (start): [Errno 28]" in capsys.readouterr().out


def test_a_new_day_keeps_the_sets(st):
    state = {}
    server._sets_day_tick(state, "2026-11-29", 1.0)     # the start kept them already
    assert server.set_backups._files() == []
    server._sets_day_tick(state, "2026-11-30", 2.0)
    server._sets_day_tick(state, "2026-11-30", 3.0)
    assert whys(server.set_backups) == ["day"]
    st["sets"]["a"]["name"] = "Neu"
    server._sets_day_tick(state, "2026-11-30", 4.0)
    assert whys(server.set_backups) == ["day"]
    server._sets_day_tick(state, "2026-12-01", 5.0)
    assert whys(server.set_backups) == ["day", "day"]


def test_a_new_day_that_cannot_be_kept_is_tried_again(st, monkeypatch):
    real, calls = server.set_backups.take, []

    def no(*a):
        calls.append(1)
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server.set_backups, "take", no)
    state = {}
    for now in (0.0, 1.0):
        server._sets_day_tick(state, "2026-11-29", now)
    for now in (2.0, 3.0, 4.0):
        server._sets_day_tick(state, "2026-11-30", now)
    assert len(calls) == 1
    monkeypatch.setattr(server.set_backups, "take", real)
    server._sets_day_tick(state, "2026-11-30", 2.0 + server.SETS_KEEP_RETRY_SECONDS)
    assert whys(server.set_backups) == ["day"]


def test_the_progress_loop_asks_every_round(st, monkeypatch):
    seen = []

    def stop(seconds):
        if seen:
            raise KeyboardInterrupt
    monkeypatch.setattr(server.time, "sleep", stop)

    def broken(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(server, "_progress_tick", broken)           # progress that cannot be saved does not stop it
    monkeypatch.setattr(server, "_sets_day_tick", lambda state, day, now: seen.append(day))
    with pytest.raises(KeyboardInterrupt):
        server._progress_loop()
    assert seen == [time.strftime("%Y-%m-%d")]


def test_a_deleted_set_comes_back_as_it_was(st):
    before = copy.deepcopy(st["sets"]["a"])
    assert call(server.api_delete_set, Req(set_id="a"))[0] == 200
    told = ("sets", {"set_id": "a", "origin": ""})
    assert list(st["sets"]) == ["b", "c"] and server.events == [told] and server.last_letter == "A"      # no switch is told
    row = rows()[0]
    assert (row["set"], row["name"], row["why"], row["words"], row["deleted"]) == ("a", "A", "delete", 2, True)
    status, d = call(server.api_set_backup_restore, Req({"set": "a"}, state_id=row["id"]))
    assert (status, d) == (200, {"ok": True, "id": "a", "name": "A", "missing": 0})
    back = server.settings["sets"]["a"]
    assert back["letters"] == before["letters"] and back["name"] == "A" and on_disk() == st
    assert st["active_set"] == "b" and server.events == [told, told] and rows() == []


def test_the_active_set_deleted_tells_the_pages(st):
    """Before FUNK-114 no page learned which set is active now, and its words went on from the old set's place."""
    assert call(server.api_delete_set, Req(set_id="b"))[0] == 200
    assert st["active_set"] == "a" == on_disk()["active_set"]
    assert server.events == [("active_set", {"active_set": "a", "name": "A"}), ("sets", {"set_id": "b", "origin": ""})]
    assert server.letter_place == {} and server.last_letter is None


def press(letter):
    server._handle_builtin(letter)


@pytest.fixture
def played(st, monkeypatch):
    played = []
    monkeypatch.setattr(server, "_place_set", "b", raising=False)
    monkeypatch.setattr(server, "_play_entry", lambda letter, e, idx, order: played.append(e["word"]))
    return played


SWITCHES = {
    "delete": lambda: call(server.api_delete_set, Req(set_id="b")),
    "activate": lambda: call(server.api_activate_set, Req(set_id="a")),
    "key": lambda: server._activate_next_set(),
}


@pytest.mark.parametrize("how", list(SWITCHES))
def test_a_press_during_a_switch_leaves_no_place_behind(st, played, monkeypatch, how):
    """A key that read the old set's words just before the switch moved the place after it: the next
    press then played the new set's second word."""
    real, threads = server._entries, []

    def slow(*a):
        out = real(*a)
        if not threads:
            threads.append(threading.Thread(target=SWITCHES[how]))
            threads[0].start()
            threads[0].join(0.4)                        # the switch, as far as it gets
        return out
    st["sets"] = {"b": st["sets"]["b"], "a": st["sets"]["a"], "c": st["sets"]["c"]}
    monkeypatch.setattr(server, "_entries", slow)
    press("A")
    threads[0].join(5)
    assert st["active_set"] == "a" and server.last_letter is None and server.letter_place == {}
    press("A")
    press("A")
    assert played == ["Aal", "Affe", "Aal"]


@pytest.mark.parametrize("key, word", [("A", "Affe"), ("DOWN", "Affe")])
def test_a_press_before_the_switch_is_told(st, played, key, word):
    server.settings["active_set"] = "a"                 # switched, _new_place comes next
    press(key)
    assert played == [word] and server._place_set == "a" and server.last_letter == "A"


def test_nothing_is_deleted_when_its_state_cannot_be_kept(st, monkeypatch):
    before = copy.deepcopy(st)

    def no(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(setbackup.atomicwrite, "replace", no)
    status, d = call(server.api_delete_set, Req(set_id="b"))
    assert status == 500 and "nichts wurde gelöscht" in d["error"]
    assert st == before and server.events == [] and server.last_letter == "A"


def test_refused_deletions_keep_nothing(st):
    assert call(server.api_delete_set, Req(set_id="x"))[0] == 404
    server.settings["sets"] = {"a": a_set("A")}
    assert call(server.api_delete_set, Req(set_id="a"))[0] == 400
    assert server.set_backups._files() == []


def test_an_earlier_state_comes_back_beside_the_set(st):
    server._keep_sets("start")
    now = server.settings["sets"]["a"]["letters"]["A"]["entries"]
    now[0]["word"] = "Andere"
    del now[1]
    row = rows()[0]
    assert row["changes"] == {"gone": 1, "added": 0, "changed": 1, "numbers": 0, "other": False} and not row["deleted"]
    mine = copy.deepcopy(server.settings["sets"]["a"])
    status, d = call(server.api_set_backup_restore, Req({"set": "a"}, state_id=row["id"]))
    stamp = time.strftime("%d.%m.", time.localtime(row["at"]))
    assert status == 200 and d["name"] == f"A (Stand {stamp})" and d["id"] not in ("a", "b", "c")
    assert server.settings["sets"]["a"] == mine and list(st["sets"])[:3] == ["a", "b", "c"]
    assert [e["word"] for e in st["sets"][d["id"]]["letters"]["A"]["entries"]] == ["Affe", "Aal"]
    assert call(server.api_set_backup_restore, Req({"set": "a"}, state_id=row["id"]))[1]["id"] not in ("a", "b", "c", d["id"])
    assert on_disk() == st and st["active_set"] == "b"


def test_a_long_name_keeps_room_for_the_date(st):
    st["sets"]["a"]["name"] = "x" * 60
    server._keep_sets("start")
    st["sets"]["a"]["name"] = "kurz"
    d = call(server.api_set_backup_restore, Req({"set": "a"}, state_id=rows()[0]["id"]))[1]
    assert len(d["name"]) == server.SET_NAME_MAX and d["name"].endswith(".)")


def test_missing_files_are_counted(st, tmp_path):
    os.makedirs(tmp_path / "sounds")
    os.makedirs(tmp_path / "images")
    (tmp_path / "sounds" / "da.mp3").write_bytes(b"x")
    st["sets"]["a"]["letters"]["A"]["entries"][0].update(
        image="weg.png", tracks={"DE": {"file": "da.mp3"}, "FX": {"file": "weg.mp3"}, "EN": {"file": ""}})
    st["sets"]["a"]["numbers"] = {"1": {"word": "eins", "backgrounds": [{"image": "weg.png"}, {"image": "weg2.png"}]}}
    call(server.api_delete_set, Req(set_id="a"))
    assert call(server.api_set_backup_restore, Req({"set": "a"}, state_id=rows()[0]["id"]))[1]["missing"] == 3


def test_digits_seeded_at_the_next_start_are_no_difference(st):
    st["sets"]["a"].pop("numbers")                      # a set made today has none yet
    server._keep_sets("start")
    server._ensure_numbers_defaults()
    assert len(st["sets"]["a"]["numbers"]) == 10 and rows() == []


@pytest.mark.parametrize("body, state, status", [
    ({"set": "a"}, "1", 404), ({"set": "a"}, "../../settings", 404), ({"set": "x"}, None, 404),
    ({}, None, 400), ({"set": 5}, None, 400), ([], None, 400), (ValueError("no"), None, 400),
])
def test_what_cannot_be_brought_back(st, body, state, status):
    server._keep_sets("start")
    before = copy.deepcopy(st)
    sid = state or server.set_backups.states()[0]["id"]
    assert call(server.api_set_backup_restore, Req(body, state_id=sid))[0] == status
    assert st == before


def test_a_damaged_state_changes_nothing(st):
    server._keep_sets("start")
    name = server.set_backups._files()[0][2]
    sid = server.set_backups.states()[0]["id"]
    with open(os.path.join(server.set_backups.folder, name), "w") as f:
        f.write("{")
    before = copy.deepcopy(st)
    assert call(server.api_set_backup_restore, Req({"set": "a"}, state_id=sid))[0] == 500
    assert st == before


def test_a_damaged_state_is_said(st):
    server._keep_sets("start")
    with open(os.path.join(server.set_backups.folder, server.set_backups._files()[0][2]), "w") as f:
        f.write("{")
    for _ in range(2):
        assert call(server.api_set_backups, Req()) == (200, {"rows": [], "kept": 1, "unread": 0, "damaged": 1})


@pytest.mark.parametrize("broken", [{"letters": {"B": [1]}}, None])
def test_while_a_state_is_damaged_names_are_new(st, tmp_path, broken):
    st["sets"]["a"]["letters"]["A"]["entries"][0]["image"] = "affe.png"
    if broken:
        st["sets"]["a"]["letters"].update(broken["letters"])
    server._keep_sets("start")
    if not broken:
        with open(os.path.join(server.set_backups.folder, server.set_backups._files()[0][2]), "w") as f:
            f.write("{")
    st["sets"]["a"] = a_set("A")
    for _ in range(2):
        assert server._free_media_name("affe", "png", [str(tmp_path / "images")]) not in ("affe.png", "affe-2.png")


def test_a_set_without_digits_from_before_comes_back(st):
    with open(server.SETTINGS_PATH, "w") as f:
        json.dump({"active_set": "a", "sets": {"a": {**a_set("A", "Affe"), "numbers": None}, "b": a_set("B")}}, f)
    server.load_settings()
    assert rows() == []                                 # migrated is no difference
    server.settings["sets"].pop("a")
    d = call(server.api_set_backup_restore, Req({"set": "a"}, state_id=rows()[0]["id"]))[1]
    back = server.settings["sets"][d["id"]]
    assert back["letters"]["A"]["entries"][0]["word"] == "Affe" and len(back["numbers"]) == 10


def test_sz_words_from_before_come_back_under_sz(st):
    old = a_set("A")
    old["letters"] = {"ß": {"entries": [entry("sz-eins", "Straße")]}, "SS": {"entries": [entry("sz-zwei", "Fuß")]}}
    with open(server.SETTINGS_PATH, "w") as f:
        json.dump({"active_set": "a", "sets": {"a": old}}, f)
    server.load_settings()
    assert rows() == []                                 # migrated is no difference
    server.settings["sets"]["a"]["letters"]["ß"]["entries"].pop()
    d = call(server.api_set_backup_restore, Req({"set": "a"}, state_id=rows()[0]["id"]))[1]
    server.settings["active_set"] = d["id"]
    assert [e["word"] for e in server.get_enabled_entries("ß")] == ["Straße", "Fuß"]


def test_a_name_in_a_kept_state_is_not_given_away(st, tmp_path):
    st["sets"]["a"]["letters"]["A"]["entries"][0]["image"] = "affe.png"
    server._keep_sets("start")
    st["sets"]["a"]["letters"]["A"]["entries"][0]["image"] = ""        # and archived since: the file is gone
    assert server._free_media_name("affe", "png", [str(tmp_path / "images")]) == "affe-2.png"


def test_while_a_state_cannot_be_read_names_are_new(st, tmp_path, monkeypatch):
    st["sets"]["a"]["letters"]["A"]["entries"][0]["image"] = "affe.png"
    server._keep_sets("start")
    st["sets"]["a"]["letters"]["A"]["entries"][0]["image"] = ""
    real = server.set_backups._load
    monkeypatch.setattr(server.set_backups, "_load", lambda name: (_ for _ in ()).throw(OSError(5, "I/O error")))
    for base in ("affe", "x" * 190):
        name = server._free_media_name(base, "png", [str(tmp_path / "images")])
        assert name not in ("affe.png", "affe-2.png") and len(name) <= server.MEDIA_NAME_MAX
        assert name.startswith(base[:100] + "-") and name.endswith(".png")
    assert call(server.api_set_backups, Req()) == (200, {"rows": [], "kept": 0, "unread": 1, "damaged": 0})
    monkeypatch.setattr(server.set_backups, "_load", real)
    assert len(rows()) == 1
    monkeypatch.setattr(setbackup.os, "listdir", lambda p: (_ for _ in ()).throw(OSError(5, "I/O error")))
    assert call(server.api_set_backups, Req())[0] == 500
    assert server._free_media_name("affe", "png", [str(tmp_path / "images")]) != "affe.png"


def test_the_routes():
    paths = {(r.method, r.resource.canonical) for r in server.create_app().router.routes()}
    assert ("GET", "/api/set-backups") in paths and ("POST", "/api/set-backups/{state_id}/restore") in paths
