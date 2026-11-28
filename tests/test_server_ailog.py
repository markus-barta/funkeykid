"""FUNK-90: OpenRouter spending by period, and the AI request log kept across restarts."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

pytest.importorskip("aiohttp")
import server  # noqa: E402


def test_a_period_limit_shows_the_period_spend_not_the_all_time_one():
    """The live key showed "$97.51 verbleibend · $622.96 verwendet · von $100.00"."""
    v = server._openrouter_view({"label": "k", "limit": 100, "limit_reset": "monthly", "limit_remaining": 97.51,
                                 "usage": 622.96, "usage_daily": 0.4, "usage_weekly": 1.1, "usage_monthly": 2.49})
    assert (v["credits_used"], v["credits_remaining"], v["credits_limit"]) == (2.49, 97.51, 100)
    assert (v["credits_total"], v["today"], v["week"], v["month"], v["limit_reset"]) == (622.96, 0.4, 1.1, 2.49, "monthly")
    assert v["status"] == "ok"


def test_without_the_period_field_the_spend_comes_from_the_remaining_limit():
    v = server._openrouter_view({"limit": 50, "limit_reset": "weekly", "limit_remaining": 46.0, "usage": 300})
    assert (v["credits_used"], v["credits_remaining"]) == (4.0, 46.0)


def test_a_lifetime_limit_counts_all_time_spend():
    v = server._openrouter_view({"limit": 100, "limit_reset": None, "usage": 95.5})
    assert (v["credits_used"], v["credits_remaining"], v["status"]) == (95.5, 4.5, "warning")


def test_no_limit_and_odd_values():
    v = server._openrouter_view({"limit": None, "usage": 12.3456789, "usage_daily": True, "limit_reset": "hourly"})
    assert v["credits_limit"] is None and v["credits_total"] == 12.3457 and v["today"] is None and v["limit_reset"] is None
    assert server._openrouter_view(None)["credits_total"] == 0.0
    over = server._openrouter_view({"limit": 10, "limit_reset": "daily", "limit_remaining": -2, "usage_daily": 12})
    assert over["credits_remaining"] == 0.0 and over["status"] == "warning"


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "AI_LOG_PATH", str(tmp_path / "ai-log.jsonl"))
    monkeypatch.setattr(server, "sse_broadcast", lambda *a, **k: None)
    monkeypatch.setattr(server, "ai_log", [])
    monkeypatch.setattr(server, "_ai_log_lines", 0)
    monkeypatch.setattr(server, "_ai_log_tail_checked", False)
    monkeypatch.setattr(server, "_ai_log_saved", [])
    return tmp_path / "ai-log.jsonl"


def test_entries_survive_a_restart(log):
    server._ai_log_entry("suggest", "m", "Wort für B?", "OK: Bär", "ok")
    server._ai_log_entry("tts", "Lea", "Bär", None, "sending")
    server._ai_log_flush()
    server.ai_log.clear()                                     # the restart
    server._ai_log_load()
    assert [(e["action"], e["response"], e["status"]) for e in server.ai_log] == [("suggest", "OK: Bär", "ok"), ("tts", "", "sending")]
    assert "Bär" in log.read_text(encoding="utf-8")            # readable UTF-8, one JSON object per line


def test_broken_lines_are_skipped(log):
    log.write_text('{"timestamp": 2, "action": "image", "status": "ok"}\nnot json\n{"timestamp": "x"}\n[1]\n'
                   '{"timestamp": 1, "action": "tts", "model": 5, "prompt": null}\n', encoding="utf-8")
    server._ai_log_load()
    assert [(e["timestamp"], e["action"], e["model"], e["prompt"]) for e in server.ai_log] == [(2.0, "image", "", ""), (1.0, "tts", "5", "")]


def test_the_file_is_trimmed_to_the_newest_entries(log, monkeypatch):
    monkeypatch.setattr(server, "AI_LOG_MAX", 3)
    for i in range(10):
        server._ai_log_entry("suggest", "m", f"p{i}", f"r{i}")
    server._ai_log_flush()
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 6 and json.loads(lines[-1])["prompt"] == "p9"
    assert [e["prompt"] for e in server.ai_log] == ["p7", "p8", "p9"]
    server.ai_log.clear()
    server._ai_log_load()
    assert [e["prompt"] for e in server.ai_log] == ["p7", "p8", "p9"]


def test_a_write_failure_never_breaks_the_request(log, monkeypatch):
    monkeypatch.setattr(server, "AI_LOG_PATH", str(log.parent / "missing-dir" / "ai-log.jsonl"))
    server._ai_log_entry("image", "m", "p", "r")              # no exception
    server._ai_log_flush()
    assert server.ai_log[-1]["prompt"] == "p"


def test_invalid_unicode_never_breaks_a_worker(log):
    """Round 1: a lone surrogate raised UnicodeEncodeError in the worker's log call."""
    server._ai_log_entry("tts", "m", "B\ud800r", "x\udfff")
    server._ai_log_flush()
    assert server.ai_log[-1]["prompt"] == "B?r"
    server.ai_log.clear()
    server._ai_log_load()
    assert server.ai_log[-1]["response"] == "x?"


def test_bad_timestamps_are_skipped_at_start(log):
    log.write_text('{"timestamp": ' + "9" * 401 + '}\n{"timestamp": 1e999}\n{"timestamp": NaN}\n{"timestamp": 3, "action": "image"}\n',
                   encoding="utf-8")
    server._ai_log_load()                                     # no OverflowError, no infinity
    assert [e["timestamp"] for e in server.ai_log] == [3.0]


def test_the_request_path_does_not_wait_for_the_disk(log, monkeypatch):
    import time
    real = server._ai_log_persist
    monkeypatch.setattr(server, "_ai_log_persist", lambda e: (time.sleep(0.4), real(e)))
    t = time.monotonic()
    server._ai_log_entry("suggest", "m", "slow disk", "r")
    assert time.monotonic() - t < 0.1 and server.ai_log[-1]["prompt"] == "slow disk"
    server._ai_log_flush()
    assert "slow disk" in log.read_text(encoding="utf-8")



def test_compaction_never_duplicates_entries_still_queued(log, monkeypatch):
    """Round 1 fix: a rewrite while later entries wait in the queue wrote them twice."""
    import threading
    monkeypatch.setattr(server, "AI_LOG_MAX", 3)
    gate = threading.Event()
    real = server._ai_log_persist
    monkeypatch.setattr(server, "_ai_log_persist", lambda e: (gate.wait(5), real(e)))
    for i in range(12):                                       # all queued while the writer waits
        server._ai_log_entry("suggest", "m", f"p{i}", "r")
    gate.set()
    server._ai_log_flush()
    prompts = [json.loads(l)["prompt"] for l in log.read_text(encoding="utf-8").splitlines()]
    assert len(prompts) == len(set(prompts)) and prompts[-1] == "p11"
    server.ai_log.clear()
    server._ai_log_load()
    assert [e["prompt"] for e in server.ai_log] == ["p9", "p10", "p11"]



@pytest.mark.parametrize("tail", ['{"timestamp": 5, "action": "image", "status": "ok"}', '{"timestamp": 6, "act'])
def test_an_unfinished_last_line_never_swallows_the_next_entry(log, tail):
    """Round 2: a crash can leave the last line without its newline."""
    log.write_text('{"timestamp": 1, "action": "tts"}\n' + tail, encoding="utf-8")
    server._ai_log_load()
    server._ai_log_entry("suggest", "m", "after the crash", "r")
    server._ai_log_flush()
    server.ai_log.clear()
    server._ai_log_load()
    prompts = [e["prompt"] for e in server.ai_log]
    assert prompts[-1] == "after the crash" and len(server.ai_log) == (3 if tail.endswith("}") else 2)


def test_concurrent_writers_never_lose_or_duplicate_entries(log, monkeypatch):
    """Round 2: list order and queue order are one order, so compaction keeps exactly the newest."""
    import threading
    import time
    monkeypatch.setattr(server, "AI_LOG_MAX", 5)
    real = server._ai_log_persist
    monkeypatch.setattr(server, "_ai_log_persist", lambda e: (time.sleep(0.0005), real(e)))

    def worker(n):
        for i in range(40):
            server._ai_log_entry("tts", "m", f"w{n}-{i}", "r")
    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    server._ai_log_flush()
    lines = [json.loads(l)["prompt"] for l in log.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == len(set(lines))
    newest = [e["prompt"] for e in server.ai_log]
    assert lines[-5:] == newest
    server.ai_log.clear()
    server._ai_log_load()
    assert [e["prompt"] for e in server.ai_log] == newest


def test_sigterm_writes_the_queued_entries_then_ends(tmp_path):
    """Round 2/3: docker stop (SIGTERM) lost queued entries; a handler inside an interrupted frame could deadlock
    on the queue's lock. The handler is a loop callback: the loop keeps logging while the signal arrives."""
    import signal
    import subprocess
    import time
    root = os.path.join(os.path.dirname(__file__), "..")
    code = f"""
import asyncio, os, signal, sys, threading, time
sys.path.insert(0, {root!r})
import server
server.sse_broadcast = lambda *a, **k: None
real = server._ai_log_persist
server._ai_log_persist = lambda e: (time.sleep(0.2), real(e))
async def main():
    server._watch_sigterm(asyncio.get_running_loop())
    for i in range(3):
        server._ai_log_entry("suggest", "m", "p%d" % i, "r")
    threading.Timer(0.05, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
    t = time.monotonic()
    while time.monotonic() - t < 15:               # busy logging when the signal comes
        server._ai_log_entry("tts", "m", "spam", "r")
        await asyncio.sleep(0)
    print("not ended")
asyncio.run(main())
"""
    env = dict(os.environ, FUNKEYKID_DATA=str(tmp_path))
    t = time.monotonic()
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    took = time.monotonic() - t
    assert r.returncode == 128 + signal.SIGTERM and "not ended" not in r.stdout, r.stderr[-500:]
    assert took < 8                                             # the 2 s drain bound held
    prompts = [json.loads(l)["prompt"] for l in (tmp_path / "ai-log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert prompts[:3] == ["p0", "p1", "p2"]


def test_compaction_keeps_the_file_even_when_the_queue_is_long(log, monkeypatch):
    """Round 3: with more queued entries than the page keeps, compaction wrote an empty file."""
    monkeypatch.setattr(server, "AI_LOG_MAX", 3)
    log.write_text("".join(json.dumps({"timestamp": i, "prompt": f"old{i}"}) + "\n" for i in range(6)), encoding="utf-8")
    server._ai_log_load()
    assert server._ai_log_lines == 6
    queued = [server._ai_log_clean({"timestamp": 100 + i, "prompt": f"new{i}"}) for i in range(10)]
    server.ai_log[:] = queued[-3:]                              # the page already moved on
    server._ai_log_persist(queued[0])                           # compaction for the oldest queued entry
    assert [json.loads(l)["prompt"] for l in log.read_text(encoding="utf-8").splitlines()] == ["old4", "old5", "new0"]
    for e in queued[1:]:
        server._ai_log_persist(e)
    server.ai_log.clear()
    server._ai_log_load()
    assert [e["prompt"] for e in server.ai_log] == ["new7", "new8", "new9"]



def test_byok_spend_counts_when_the_limit_includes_it():
    """Round 4: a $100 monthly limit with $90 BYOK counted in it is 95 % used, not 5 %."""
    base = {"limit": 100, "limit_reset": "monthly", "usage_monthly": 5, "byok_usage_monthly": 90, "include_byok_in_limit": True, "usage": 500}
    v = server._openrouter_view(dict(base, limit_remaining=5))
    assert (v["credits_used"], v["credits_remaining"], v["status"]) == (95.0, 5.0, "warning")
    v = server._openrouter_view(base)                         # without limit_remaining: BYOK added because it counts
    assert (v["credits_used"], v["credits_remaining"]) == (95.0, 5.0)
    v = server._openrouter_view(dict(base, include_byok_in_limit=False))
    assert (v["credits_used"], v["credits_remaining"]) == (5.0, 95.0)


def test_a_reload_keeps_the_write_order_even_if_the_clock_went_back(log, monkeypatch):
    """Round 4 (P3): sorting by time on reload brought back an entry the page had already dropped."""
    monkeypatch.setattr(server, "AI_LOG_MAX", 3)
    log.write_text("".join(json.dumps({"timestamp": t, "prompt": str(t)}) + "\n" for t in (1000, 901, 902, 903)), encoding="utf-8")
    server._ai_log_load()
    assert [e["prompt"] for e in server.ai_log] == ["901", "902", "903"]
