"""FUNK-52: what funkeykid's own AI calls cost, per UTC day, for this month and the last."""
import asyncio
import calendar
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

pytest.importorskip("aiohttp")
import server  # noqa: E402


def ts(day, hour=12):
    """A UTC timestamp for "YYYY-MM-DD"."""
    y, m, d = (int(x) for x in day.split("-"))
    return calendar.timegm((y, m, d, hour, 0, 0))


class Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_CANARY-test-1234")
    monkeypatch.setattr(server, "AI_COSTS_PATH", str(tmp_path / "ai-costs.json"))
    monkeypatch.setattr(server, "AI_LOG_PATH", str(tmp_path / "ai-log.jsonl"))
    monkeypatch.setattr(server, "_costs", {"days": {}, "since": None})
    monkeypatch.setattr(server, "sse_broadcast", lambda *a, **k: None)
    monkeypatch.setattr(server, "ai_log", [])
    monkeypatch.setattr(server, "_ai_log_lines", 0)
    monkeypatch.setattr(server, "_ai_log_saved", [])
    monkeypatch.setattr(server, "settings", {})
    monkeypatch.setattr(server, "save_settings", lambda: None)
    yield tmp_path / "ai-costs.json"
    server._ai_log_flush(5)                  # queued writes finish before the real paths come back


@pytest.mark.parametrize("d,want", [({"usage": {"cost": 0.0012}}, 0.0012), ({"usage": {"cost": 0}}, 0),
                                    ({"usage": {"cost": True}}, None), ({"usage": {"cost": -1}}, None),
                                    ({"usage": {"cost": "0.1"}}, None), ({"usage": None}, None), ({}, None), (None, None)])
def test_openrouters_own_cost_is_read_strictly(d, want):
    assert server._or_cost(d) == want


def test_calls_add_up_per_day_month_and_purpose(ledger, monkeypatch):
    now = ts("2026-11-28")
    monkeypatch.setattr(server.time, "time", lambda: now)
    server._cost_record("openrouter", "image", usd=0.04, ts=ts("2026-11-28"))
    server._cost_record("openrouter", "suggest", usd=0.0005, ts=ts("2026-11-28"))
    server._cost_record("openrouter", "suggest", usd=None, ts=ts("2026-11-28"))       # a call without a stated cost still counts
    server._cost_record("openrouter", "translate", usd=0.0001, ts=ts("2026-11-02"))
    server._cost_record("elevenlabs", "tts", chars=120, ts=ts("2026-11-28"))
    server._cost_record("elevenlabs", "sfx", seconds=4, ts=ts("2026-10-15"))
    server._cost_record("openrouter", "image", usd=1.0, ts=ts("2026-09-30"))           # before last month: pruned
    server._cost_record("openrouter", "nonsense", usd=9.0)                            # unknown purpose: ignored
    s = server._costs_summary(now)
    assert (s["today_label"], s["month_label"], s["prev_label"]) == ("2026-11-28", "2026-11", "2026-10")
    assert s["today"]["openrouter"]["usd"] == 0.0405 and s["today"]["openrouter"]["n"] == 3
    assert s["today"]["openrouter"]["by"]["suggest"] == {"usd": 0.0005, "n": 2}
    assert s["month"]["openrouter"]["usd"] == 0.0406 and s["month"]["elevenlabs"]["chars"] == 120
    assert s["prev_month"]["elevenlabs"]["sfx_n"] == 1 and s["prev_month"]["elevenlabs"]["sfx_seconds"] == 4.0
    assert min(server._costs["days"]) == "2026-10-15" and "2026-09-30" not in server._costs["days"]      # pruned
    assert s["over_cap"] is False and s["month"]["elevenlabs"]["est_usd"] is None


def test_the_ledger_is_saved_by_the_writer_and_read_back(ledger):
    server._cost_record("openrouter", "image", usd=0.04)
    server._cost_record("elevenlabs", "tts", chars=33)
    assert server._ai_log_flush(5)
    saved = json.loads(ledger.read_text(encoding="utf-8"))
    day = server._cost_day()
    assert saved["days"][day]["openrouter"]["image"] == {"n": 1, "usd": 0.04, "measured_n": 1, "measured": "0.04"}
    server._costs["days"] = {}
    server._costs_load()
    assert server._costs["days"][day]["elevenlabs"]["tts"] == {"n": 1, "chars": 33}


def test_a_broken_ledger_is_kept_aside_and_bad_parts_are_dropped(ledger):
    ledger.write_text("{not json", encoding="utf-8")
    server._costs_load()
    assert server._costs["days"] == {} and (ledger.parent / "ai-costs.json.broken").exists()
    day = server._cost_day()
    ledger.write_text(json.dumps({"days": {day: {"openrouter": {"image": {"n": 2, "usd": 0.1}, "bogus": {"n": 1}},
                                                  "other": {"x": {"n": 1}},
                                                  "elevenlabs": {"tts": {"n": True, "chars": 5}, "sfx": {"n": 1, "seconds": "x"}}},
                                            "yesterday": {}}}), encoding="utf-8")
    server._costs_load()
    assert server._costs["days"] == {day: {"openrouter": {"image": {"n": 2, "usd": 0.1}}, "elevenlabs": {"sfx": {"n": 1}}}}


def test_the_daily_limit_warns_and_the_rate_estimates(ledger):
    r = asyncio.run(server.api_put_ai_costs_config(Req({"daily_cap_usd": 0.05, "elevenlabs_usd_per_1k_chars": 0.3})))
    assert r.status == 200 and server.settings["ai_costs"] == {"daily_cap_usd": 0.05, "elevenlabs_usd_per_1k_chars": 0.3}
    server._cost_record("openrouter", "image", usd=0.06)
    server._cost_record("elevenlabs", "tts", chars=2000)
    s = server._costs_summary()
    assert s["over_cap"] is True and s["today"]["elevenlabs"]["est_usd"] == 0.6
    r = asyncio.run(server.api_put_ai_costs_config(Req({"daily_cap_usd": None})))
    assert r.status == 200 and "daily_cap_usd" not in server.settings["ai_costs"] and server._costs_summary()["over_cap"] is False


@pytest.mark.parametrize("body", [{"daily_cap_usd": -1}, {"daily_cap_usd": 0}, {"daily_cap_usd": "5"}, {"daily_cap_usd": True},
                                  {"daily_cap_usd": 1e9}, {"other": 1}, [], ValueError("no json")])
def test_bad_config_changes_nothing(ledger, body):
    server.settings["ai_costs"] = {"daily_cap_usd": 2.0}
    r = asyncio.run(server.api_put_ai_costs_config(Req(body)))
    assert r.status == 400 and server.settings["ai_costs"] == {"daily_cap_usd": 2.0}


@pytest.mark.parametrize("key,name", [("daily_cap_usd", "Tageslimit OpenRouter"), ("elevenlabs_usd_per_1k_chars", "ElevenLabs-Preis")])
def test_a_refused_number_is_named_as_on_the_page(ledger, key, name):
    r = asyncio.run(server.api_put_ai_costs_config(Req({key: 20000})))
    error = json.loads(r.body)["error"]
    assert r.status == 400 and error.startswith(name + ":") and "10000" in error and key not in error


def test_a_failed_save_keeps_the_old_config(ledger, monkeypatch):
    def boom():
        raise OSError("disk full")
    monkeypatch.setattr(server, "save_settings", boom)
    r = asyncio.run(server.api_put_ai_costs_config(Req({"daily_cap_usd": 3})))
    assert r.status == 500 and "ai_costs" not in server.settings
    server.settings["ai_costs"] = {"daily_cap_usd": 2.0}
    asyncio.run(server.api_put_ai_costs_config(Req({"daily_cap_usd": 3})))
    assert server.settings["ai_costs"] == {"daily_cap_usd": 2.0}


class FakeResp:
    headers = {"Content-Type": "audio/mpeg"}

    def __init__(self, body):
        self._b = body if isinstance(body, bytes) else json.dumps(body).encode()

    def read(self, size):
        data, self._b = self._b[:size], self._b[size:]
        return data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_a_voice_counts_its_characters(ledger, monkeypatch):
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout=None: FakeResp(b"ID3" + b"\x00" * 1997))
    server._tts_bytes("Bär. Eis.", {"voice_id": "v1", "model": "eleven_v4", "lang": "de"})
    day = server._cost_day()
    assert server._costs["days"][day]["elevenlabs"]["tts"] == {"n": 1, "chars": 9, "units": 9.0, "units_n": 1}


def test_a_translation_counts_openrouters_cost_and_logs_it(ledger, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-CANARY-test-1234")
    monkeypatch.setattr(server, "_en_cache", {})
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout=None: FakeResp(
        {"choices": [{"message": {"content": "barking dog"}}], "usage": {"cost": 0.00021}}))
    out, err = server._to_english_ex("bellender Hund", "sound")
    assert (out, err) == ("barking dog", None)
    day = server._cost_day()
    assert server._costs["days"][day]["openrouter"]["translate"] == {"n": 1, "usd": 0.00021, "measured_n": 1, "measured": "0.00021"}
    assert server.ai_log[-1]["cost_usd"] == 0.00021 and server.ai_log[-1]["action"] == "translate"



def test_a_dropped_save_marker_still_reaches_the_disk(ledger, monkeypatch):
    """Round 1: with a full queue the marker was dropped and nothing saved the ledger."""
    import queue as q
    class Full(q.Queue):
        def put_nowait(self, x):
            raise q.Full
    monkeypatch.setattr(server, "_ai_log_queue", Full())
    monkeypatch.setattr(server, "_ai_log_writer", object())           # no writer thread for the fake queue
    server._cost_record("openrouter", "image", usd=0.3)
    assert not ledger.exists()
    server._costs_persist()                                             # what the writer does after any item, and SIGTERM/exit
    assert json.loads(ledger.read_text())["days"][server._cost_day()]["openrouter"]["image"]["usd"] == 0.3
    mtime = ledger.stat().st_mtime_ns
    server._costs_persist()                                             # nothing new: not rewritten
    assert ledger.stat().st_mtime_ns == mtime


def test_a_save_that_fails_after_the_file_was_replaced_leaves_memory_as_on_disk(ledger, monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(server, "SETTINGS_PATH", str(settings_file))
    server.settings["ai_costs"] = {"daily_cap_usd": 2.0}
    def replaced_then_failed():
        settings_file.write_text(json.dumps(server.settings))            # the new file is in place …
        raise OSError("fsync of the directory failed")                  # … but the save reports an error
    monkeypatch.setattr(server, "save_settings", replaced_then_failed)
    r = asyncio.run(server.api_put_ai_costs_config(Req({"daily_cap_usd": None})))
    assert r.status == 500 and "daily_cap_usd" not in server.settings["ai_costs"]      # memory follows the file
    def failed_before():
        raise OSError("disk full")
    settings_file.write_text(json.dumps({"ai_costs": {"daily_cap_usd": 5.0}}))
    server.settings["ai_costs"] = {"daily_cap_usd": 5.0}
    monkeypatch.setattr(server, "save_settings", failed_before)
    r = asyncio.run(server.api_put_ai_costs_config(Req({"daily_cap_usd": 1})))
    assert r.status == 500 and server.settings["ai_costs"] == {"daily_cap_usd": 5.0}


def test_flash_characters_count_half_for_the_estimate(ledger, monkeypatch):
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout=None: FakeResp(b"ID3" + b"\x00" * 1997))
    server.settings["ai_costs"] = {"elevenlabs_usd_per_1k_chars": 0.3}
    server._tts_bytes("x" * 1000, {"voice_id": "v1", "model": "eleven_v4", "lang": "de"})
    server._tts_bytes("y" * 1000, {"voice_id": "v1", "model": "eleven_flash_v2_5", "lang": "de"})
    t = server._costs_summary()["today"]["elevenlabs"]
    assert (t["chars"], t["units"], t["est_usd"]) == (2000, 1500.0, 0.45)


def test_every_record_tells_open_pages(ledger, monkeypatch):
    sent = []
    monkeypatch.setattr(server, "sse_broadcast", lambda ev, data: sent.append(ev))
    server._cost_record("openrouter", "translate", usd=0.00002)
    assert sent == ["ai_costs"]



class BreakingResp(FakeResp):
    """A charged answer whose body breaks off while downloading."""
    def __init__(self, headers=None):
        super().__init__(b"")
        self.headers = headers or {}

    def read(self, *a):
        import http.client
        raise http.client.IncompleteRead(b"partial")


def test_a_voice_whose_download_breaks_off_is_still_counted(ledger, monkeypatch):
    """Round 2: the charge was recorded only after the whole body had arrived."""
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout=None: BreakingResp())
    with pytest.raises(Exception):
        server._tts_bytes("Bär", {"voice_id": "v1", "model": "eleven_v4", "lang": "de"})
    assert server._costs["days"][server._cost_day()]["elevenlabs"]["tts"] == {"n": 1, "chars": 3, "units": 3.0, "units_n": 1}


def test_elevenlabs_own_figure_is_used_when_it_sends_one(ledger, monkeypatch):
    class WithHeader(FakeResp):
        def __init__(self):
            super().__init__(b"ID3" + b"\x00" * 1997)
            self.headers = {**self.headers, "character-cost": "7"}
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout=None: WithHeader())
    server._tts_bytes("Bär. Eis.", {"voice_id": "v1", "model": "eleven_flash_v2_5", "lang": "de"})
    assert server._costs["days"][server._cost_day()]["elevenlabs"]["tts"] == {"n": 1, "chars": 9, "units": 7.0, "units_n": 1, "measured_n": 1, "measured": "7"}
    assert server._el_units(type("R", (), {"headers": {"character-cost": "x"}})(), 4.5) == 4.5


def test_a_rejected_request_is_not_counted(ledger, monkeypatch):
    import urllib.error
    def refuse(_transfer, req, timeout=None):
        raise urllib.error.HTTPError("https://api.elevenlabs.io", 402, "Payment Required", {}, None)
    monkeypatch.setattr("aiaccounts._Transfer._open", refuse)
    with pytest.raises(urllib.error.HTTPError):
        server._tts_bytes("Bär", {"voice_id": "v1", "model": "eleven_v4", "lang": "de"})
    assert server._costs["days"] == {}



def test_a_sound_estimate_needs_every_sounds_figure(ledger):
    """Round 4: one sound with ElevenLabs' figure and one without must not show as "2× ≈ $0.06"."""
    server.settings["ai_costs"] = {"elevenlabs_usd_per_1k_chars": 0.3}
    server._cost_record("elevenlabs", "sfx", seconds=4, units=200)
    assert server._costs_summary()["today"]["elevenlabs"]["sfx_est_usd"] == 0.06
    server._cost_record("elevenlabs", "sfx", seconds=4, units=None)
    el = server._costs_summary()["today"]["elevenlabs"]
    assert (el["sfx_n"], el["sfx_units_n"], el["sfx_est_usd"]) == (2, 1, None)



# ── FUNK-97: periods before counting began are "nicht erfasst", never $0 ─────

def test_the_first_start_stores_when_counting_began_and_a_restart_keeps_it(ledger, monkeypatch):
    monkeypatch.setattr(server.time, "time", lambda: ts("2026-11-29", 0) + 60)
    server._costs_load()
    saved = json.loads(ledger.read_text())
    assert saved["tracking_since"] == ts("2026-11-29", 0) + 60 and saved["days"] == {}
    mtime = ledger.stat().st_mtime_ns
    monkeypatch.setattr(server.time, "time", lambda: ts("2026-12-03"))
    server._costs_load()                                         # a restart days later
    assert server._costs["since"] == ts("2026-11-29", 0) + 60 and ledger.stat().st_mtime_ns == mtime


@pytest.mark.parametrize("stored", [None, "x", -5, True, 1e12])
def test_a_funk52_file_without_a_start_counts_from_its_first_day(ledger, monkeypatch, stored):
    monkeypatch.setattr(server.time, "time", lambda: ts("2026-11-30"))
    body = {"version": 1, "days": {"2026-11-28": {"openrouter": {"image": {"n": 1, "usd": 0.04}}}}}
    if stored is not None:
        body["tracking_since"] = stored
    ledger.write_text(json.dumps(body))
    server._costs_load()
    assert server._costs["since"] == ts("2026-11-28", 0)
    assert json.loads(ledger.read_text())["tracking_since"] == ts("2026-11-28", 0)


@pytest.mark.parametrize("since,now,want", [
    (ts("2026-11-28", 23), ts("2026-11-29"), {"today": "full", "month": "partial", "prev_month": "none"}),
    (ts("2026-11-29", 0) + 60, ts("2026-11-29"), {"today": "partial", "month": "partial", "prev_month": "none"}),
    (ts("2026-11-01", 0), ts("2026-11-29"), {"today": "full", "month": "full", "prev_month": "none"}),
    (ts("2026-10-15"), ts("2026-11-29"), {"today": "full", "month": "full", "prev_month": "partial"}),
    (ts("2026-12-31", 6), ts("2026-12-31", 12), {"today": "partial", "month": "partial", "prev_month": "none"}),
    (ts("2026-12-02"), ts("2027-01-01"), {"today": "full", "month": "full", "prev_month": "partial"}),
    (None, ts("2026-11-29"), {"today": "none", "month": "none", "prev_month": "none"}),
])
def test_each_column_says_whether_it_was_counted(ledger, since, now, want):
    server._costs["since"] = since
    s = server._costs_summary(now)
    assert s["coverage"] == want
    assert s["since_ts"] == since and s["since"] == (server._cost_day(since) if since else None)



def test_a_date_that_is_no_date_is_dropped_not_a_crash(ledger, monkeypatch):
    """Review: "2026-00-01" matches the pattern; the start derived from it crashed the server's start."""
    monkeypatch.setattr(server.time, "time", lambda: ts("2026-11-30"))
    ledger.write_text(json.dumps({"days": {"2026-00-01": {"openrouter": {"image": {"n": 1}}},
                                           "2026-02-30": {"openrouter": {"image": {"n": 1}}},
                                           "2026-11-29": {"openrouter": {"image": {"n": 1, "usd": 0.04}}}}}))
    server._costs_load()
    assert list(server._costs["days"]) == ["2026-11-29"] and server._costs["since"] == ts("2026-11-29", 0)


def test_a_stored_start_is_kept_exactly_even_if_the_clock_is_behind(ledger, monkeypatch):
    start = ts("2026-12-01", 0) + 10
    ledger.write_text(json.dumps({"version": 1, "tracking_since": start, "days": {}}))
    mtime = ledger.stat().st_mtime_ns
    monkeypatch.setattr(server.time, "time", lambda: start - 20)      # a restart while the clock is 20 s behind
    server._costs_load()
    assert server._costs["since"] == start and ledger.stat().st_mtime_ns == mtime


def test_recorded_spending_is_shown_even_after_a_clock_correction(ledger, monkeypatch):
    server._costs["since"] = ts("2026-12-01", 0) + 10
    server._cost_record("openrouter", "image", usd=0.04, ts=ts("2026-11-30", 23) + 3590)   # the clock went back
    s = server._costs_summary(ts("2026-11-30", 23) + 3595)
    assert s["today"]["openrouter"]["usd"] == 0.04 and s["coverage"]["today"] == "partial"
    assert s["coverage"]["month"] == "partial"


@pytest.mark.parametrize("header", ["", "NaN", "inf", "1e2", "1,5", "1.2.3", "-0.1", "1000000000000", "1"*50])
def test_bad_character_cost_uses_estimate(header):
    assert server._el_units(type("R", (), {"headers": {"character-cost": header}})(), 4.5) == 4.5


@pytest.mark.parametrize("header, expected", [("0.0", 0), (" 3.5 ", 3.5), ("6.125", 6.125)])
def test_fractional_voice_charge_survives_ledger_reload(ledger, monkeypatch, header, expected):
    def charged(*args, **kwargs):
        resp = FakeResp(b"ID3" + b"0"*1997)
        resp.headers = {**resp.headers, "character-cost": header}
        return resp
    monkeypatch.setattr("aiaccounts._Transfer._open", charged)
    server._tts_bytes("Test", {"voice_id": "v1", "model": "eleven_v4"})
    server._costs_persist()
    server._costs_load()
    row = server._costs["days"][server._cost_day()]["elevenlabs"]["tts"]
    assert row["measured"] == str(expected) and row["units"] == expected
    assert server._costs_summary()["today"]["elevenlabs"]["units"] == expected
