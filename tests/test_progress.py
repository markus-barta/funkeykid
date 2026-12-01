"""Per-letter progress counters (FUNK-40): pure, no server needed."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import keymap  # noqa: E402
import progress  # noqa: E402


class Clock:
    def __init__(self, day="2026-11-27"):
        self.day = day

    def __call__(self):
        return self.day


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def p(clock):
    return progress.Progress(keymap.LETTER_TARGETS, today=clock)


def test_quiz_results_and_the_learned_streak(p):
    assert p.snapshot()["mastery"] == progress.DEFAULT_MASTERY == 3
    for right, first in [(True, True), (True, True), (True, False), (True, True), (True, True)]:
        p.quiz_result("B", right, first)
    b = p.snapshot()["letters"]["B"]
    assert (b["asked"], b["right"], b["first"], b["streak"], b["learned"]) == (5, 5, 4, 2, False)
    p.quiz_result("B", True, True)
    assert p.snapshot()["letters"]["B"]["learned"] is True
    p.quiz_result("B", False, False)               # revealed: the badge goes until it is earned again
    b = p.snapshot()["letters"]["B"]
    assert (b["asked"], b["right"], b["streak"], b["learned"]) == (7, 6, 0, False)
    assert b["presses"] == 0 and b["today"] == {"presses": 0, "asked": 7, "right": 6, "first": 5}


def test_export_load_round_trip_through_json(p, clock):
    p.set_mastery(4)
    p.press("Ü")
    p.quiz_result("Ü", True, True)
    rev, data = p.export()
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock)
    q.load(json.loads(json.dumps(data)))
    assert q.export()[1] == data and q.snapshot()["letters"] == p.snapshot()["letters"]


@pytest.mark.parametrize("raw", [
    None, {"letters": []},
    {"letters": {"A": {"presses": -1, "asked": True, "right": "2", "last": "yesterday"}}},
    {"letters": {"SS": {"presses": 3}, "A": "x"}},
    {"days": {"2026-13-40": {"A": {"p": 1}}, "2026-11-27": {"A": {"p": -2, "x": 1}, "??": {"p": 1}}}},
])
def test_load_drops_anything_malformed(clock, raw):
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock)
    q.load(raw)
    _, data = q.export()
    assert data == {"version": 1, "since": "2026-11-27", "mastery": 3, "letters": {}, "days": {}, "sessions": [],
                    "key_days": {}, "silent": {}}


def test_load_keeps_valid_parts(clock):
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock)
    q.load({"since": "2026-10-01", "mastery": 7,
            "letters": {"A": {"presses": 4, "asked": 2, "right": 1, "first": 1, "streak": 1, "last": "2026-11-20"},
                        "Q": {"presses": "many"}},
            "days": {"2026-11-20": {"A": {"p": 4, "a": 2, "r": 1, "f": 1}},
                     "2026-01-01": {"A": {"p": 9}},           # older than DAYS_KEPT: dropped
                     "2027-01-01": {"A": {"p": 9}}}})         # in the future: dropped
    _, data = q.export()
    assert data["since"] == "2026-10-01" and data["mastery"] == 7
    assert data["letters"] == {"A": {"presses": 4, "asked": 2, "right": 1, "first": 1, "streak": 1,
                                     "last": "2026-11-20"}}
    assert data["days"] == {"2026-11-20": {"A": {"p": 4, "a": 2, "r": 1, "f": 1}}}


# ── Play sessions and the dashboard (FUNK-42) ─────────────────────────────────

T0 = 1795770000          # 2026-11-27 09:00 UTC


class Now:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def now():
    return Now()


@pytest.fixture
def ps(clock, now):
    return progress.Progress(keymap.LETTER_TARGETS, today=clock, now=now)


def test_a_session_runs_until_five_minutes_without_a_key(ps, now):
    ps.key()
    ps.press("A")
    now.t += 120
    ps.key()
    ps.quiz_result("A", True, True)
    now.t += progress.SESSION_GAP           # exactly the gap: still the same session
    ps.key()
    now.t += progress.SESSION_GAP + 1       # one second more: a new one
    ps.key()
    s1, s2 = ps.export()[1]["sessions"]
    assert s1 == {"day": "2026-11-27", "start": T0, "end": T0 + 120 + progress.SESSION_GAP,
                  "keys": 3, "presses": 1, "asked": 1, "right": 1, "first": 1}
    assert (s2["start"], s2["end"], s2["keys"], s2["presses"]) == (s1["end"] + progress.SESSION_GAP + 1,) * 2 + (1, 0)


def test_a_reload_after_the_clock_went_back_extends_the_running_session(ps, clock, now):
    """Codex review: sessions keep the order they happened in, so after a restart the running
    session is still the last one, even if the clock had gone back."""
    ps.key()                                 # 09:00
    now.t += 60
    ps.key()                                 # 09:01
    now.t = T0 - 60
    ps.key()                                 # the clock goes back to 08:59: a new session
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock, now=now)
    q.load(json.loads(json.dumps(ps.export()[1])))
    now.t += 10
    q.key()                                  # 08:59:10 extends the 08:59 session
    assert [(x["start"], x["end"], x["keys"]) for x in q.export()[1]["sessions"]] == [
        (T0, T0 + 60, 2), (T0 - 60, T0 - 50, 2)]


def test_a_new_day_prunes_and_bumps_rev_also_while_nobody_plays(ps, clock, now):
    ps.key()
    ps.press("A")
    rev = ps.rev
    assert ps.roll_day() is False and ps.rev == rev
    clock.day = "2027-02-25"                 # 90 days later, nobody played meanwhile
    assert ps.roll_day() is True and ps.rev == rev + 1
    _, data = ps.export()
    assert data["sessions"] == [] and data["days"] == {} and ps.dashboard()["recent"] == []
    assert data["letters"]["A"]["presses"] == 1          # totals stay
    clock.day = "2027-02-24"                 # the date corrected back: a new rev too, so pages take it
    assert ps.roll_day() is True and ps.rev == rev + 2 and ps.dashboard()["today"] == "2027-02-24"


def test_keys_over_midnight_count_for_both_days(ps, clock, now):
    """Codex review: a session from 23:59 to 00:01 with keys that are not letters still makes
    today a day played; its play time stays on the day it started."""
    clock.day, now.t = "2026-11-26", T0 - 9 * 3600 - 60      # 23:59 the day before
    ps.key()
    clock.day, now.t = "2026-11-27", T0 - 9 * 3600 + 60      # 00:01
    ps.key()
    d = ps.dashboard()
    assert (d["ranges"]["1"]["keys"], d["ranges"]["1"]["active_days"], d["ranges"]["1"]["sessions"]) == (1, 1, 0)
    assert (d["ranges"]["7"]["active_days"], d["ranges"]["7"]["seconds"], d["ranges"]["7"]["keys"]) == (2, 120, 2)
    assert ps.export()[1]["key_days"] == {"2026-11-26": 1, "2026-11-27": 1}


@pytest.mark.parametrize("bad", [
    "x", {"day": "2026-11-27", "start": T0 + 10, "end": T0},
    {"day": "2026-11-27", "start": 10**30, "end": 10**30 + 60},      # cannot be formatted as a time
    {"day": "2026-11-28", "start": T0, "end": T0},                    # in the future
])
def test_load_drops_malformed_sessions(clock, bad):
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock)
    q.load({"sessions": [bad]})
    assert q.export()[1]["sessions"] == []


# ── keys without an effect of their own (FUNK-113) ────────────────────────────

def test_silent_keys_are_counted_kept_and_forgotten_after_30_days(ps, clock, now):
    for kid in ("BACKSLASH", "META+X", "BACKSLASH"):
        ps.key(kid)
        now.t += 1
    ps.key()
    assert ps.silent_keys() == {"BACKSLASH": (2, T0 + 2), "META+X": (1, T0 + 1)}
    assert ps.sessions[-1]["keys"] == 4                     # they are keys like any other
    rev, data = ps.export()
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock, now=now)
    q.load(json.loads(json.dumps(data)))
    assert q.silent_keys() == ps.silent_keys() and q.export()[1]["silent"] == data["silent"]
    now.t, clock.day = T0 + 2 + 30 * 86400, "2026-12-27"
    assert q.roll_day() and q.silent_keys() == {"BACKSLASH": (2, T0 + 2)}        # META+X: pressed a second earlier
    now.t, clock.day = now.t + 86400, "2026-12-28"
    assert q.roll_day() and q.silent_keys() == {}
    ps.reset()
    assert ps.silent_keys() == {}


def test_silent_keys_are_bounded_and_the_longest_unused_goes_first(ps, now):
    for i in range(progress.SILENT_MAX):
        ps.key(f"K{i}")
        now.t += 1
    ps.key("K0")                                            # used again: not the longest unused any more
    ps.key("NEW")
    ps.key("X" * 61)                                        # not an id
    ids = ps.silent_keys()
    assert len(ids) == progress.SILENT_MAX and "K0" in ids and "NEW" in ids and "K1" not in ids
    assert ids["K0"][0] == 2


def test_load_keeps_the_latest_silent_keys(clock, now):
    stored = {f"K{i}": {"n": 1, "at": T0 - i} for i in range(progress.SILENT_MAX + 1)}      # the oldest is the last one
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock, now=now)
    q.load({"silent": stored})
    assert len(q.silent_keys()) == len(q.export()[1]["silent"]) == progress.SILENT_MAX
    assert "K0" in q.silent_keys() and f"K{progress.SILENT_MAX}" not in q.silent_keys()
    q.key("NEW")                                            # the longest unused one makes room
    assert f"K{progress.SILENT_MAX - 1}" not in q.silent_keys() and "K0" in q.silent_keys()


@pytest.mark.parametrize("raw", [
    [], "x", {"A": 3}, {"A": {"n": 0, "at": T0}}, {"A": {"n": -2, "at": T0}}, {"A": {"n": True, "at": T0}},
    {"A": {"n": 2}}, {"A": {"n": 2, "at": 10**30}}, {"A": {"n": 2, "at": "now"}}, {"": {"n": 2, "at": T0}},
    {"A" * 61: {"n": 2, "at": T0}}, {"A": {"n": 2, "at": T0 - 31 * 86400}},
])
def test_load_drops_malformed_silent_keys(clock, now, raw):
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock, now=now)
    q.load({"silent": raw})
    assert q.silent_keys() == {}


def test_a_clock_set_back_keeps_the_silent_keys(ps, clock, now):
    ps.key("BACKSLASH")
    now.t, clock.day = 946684800 + 86400, "2000-01-02"       # started without the time yet
    assert ps.roll_day() and ps.silent_keys() == {"BACKSLASH": (1, T0)}


# ── was the spoken word heard (FUNK-141) ─────────────────────────────────────

def test_heard_words_are_counted_kept_and_forgotten_after_30_days(ps, clock, now):
    assert ps.export_heard() == {"version": 1, "since": None, "days": {}}
    rev = ps.rev
    for heard in (True, False, False):
        ps.word(heard)
    assert ps.rev == rev + 3 and ps.sessions == []              # what plays is no key
    clock.day = "2026-11-28"
    ps.word(True)
    d = ps.dashboard()
    assert [(x["words"], x["heard"]) for x in d["days"][-2:]] == [(3, 1), (1, 1)]
    assert [(d["ranges"][n]["words"], d["ranges"][n]["heard"]) for n in ("1", "7", "30")] == [(1, 1), (4, 2), (4, 2)]
    assert d["heard_since"] == "2026-11-27" and d["ranges"]["7"]["active_days"] == 0
    data = ps.export_heard()
    assert data == {"version": 1, "since": "2026-11-27", "days": {"2026-11-27": {"n": 3, "h": 1}, "2026-11-28": {"n": 1, "h": 1}}}
    assert "heard" not in ps.export()[1]                        # a key of its own: an older version drops others in there
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock, now=now)
    q.load(None, json.loads(json.dumps(data)))                  # also without any progress
    assert q.export_heard() == data
    data["days"]["2026-11-27"]["n"] = 99
    assert ps.export_heard()["days"]["2026-11-27"]["n"] == 3    # a copy
    clock.day = "2026-12-27"
    assert q.roll_day() and list(q.export_heard()["days"]) == ["2026-11-28"]
    clock.day = "2027-03-01"
    q.word(False)
    assert q.export_heard() == {"version": 1, "since": "2026-11-27", "days": {"2027-03-01": {"n": 1, "h": 0}}}


def test_a_reset_forgets_the_heard_words(ps, clock):
    ps.word(True)
    ps.reset()
    assert ps.export_heard() == {"version": 1, "since": None, "days": {}}
    clock.day = "2026-11-29"
    ps.word(False)
    assert ps.export_heard()["since"] == "2026-11-29"


@pytest.mark.parametrize("raw", [
    None, [], "x", {"days": []}, {"days": {"x": {"n": 1, "h": 1}}}, {"days": {"2026-11-27": 3}},
    {"days": {"2026-11-27": {"n": 0, "h": 0}}}, {"days": {"2026-11-27": {"n": 1, "h": 2}}},
    {"days": {"2026-11-27": {"n": True, "h": 0}}}, {"days": {"2026-11-27": {"h": 1}}},
    {"days": {"2026-11-27": {"n": "4", "h": 1}}}, {"days": {"2026-10-01": {"n": 4, "h": 1}}},
    {"days": {"2026-11-28": {"n": 4, "h": 1}}},                 # after today: the clock was set back
])
def test_load_drops_malformed_heard_words(clock, now, raw):
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock, now=now)
    q.load({"since": "2026-11-20", "letters": {"A": {"presses": 2}}}, raw)
    assert q.export_heard()["days"] == {} and q.letters["A"]["presses"] == 2


def test_load_keeps_the_good_heard_days_and_finds_their_start(clock, now):
    q = progress.Progress(keymap.LETTER_TARGETS, today=clock, now=now)
    q.load({}, {"since": "gestern", "days": {"2026-11-26": {"n": 4}, "2026-11-25": {"n": 3, "h": 2}, "2026-11-27": None}})
    assert q.export_heard() == {"version": 1, "since": "2026-11-25",
                                "days": {"2026-11-25": {"n": 3, "h": 2}, "2026-11-26": {"n": 4, "h": 0}}}
