"""FUNK-130: "Alles stoppen" is a request of its own, a word suggestion does not hold up everything else,
and the page's requests all end and say in German how.

server.py needs aiohttp; its tests run where aiohttp is present (the lab venv) and are skipped elsewhere.
"""
import asyncio
import io
import json
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


@pytest.fixture
def server(monkeypatch):
    pytest.importorskip("aiohttp")
    import server
    return server


class Req:
    def __init__(self, body=None, headers=(), **match):
        self._body, self.match_info, self.headers = body, match, dict(headers)

    async def json(self):
        return self._body


class FakeQuiz:
    def __init__(self, active):
        self.active, self.calls = active, []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append(name)


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("started", [0, None])          # long ago, just now
def test_stop_stops_whatever_the_space_bar_does_and_is_no_key(server, monkeypatch, active, started):
    quiz, stopped, events = FakeQuiz(active), [], []
    monkeypatch.setattr(server, "quiz_engine", quiz)
    monkeypatch.setattr(server, "startup_time", time.time() if started is None else started)
    monkeypatch.setattr(server, "stop_all_sounds", lambda: stopped.append(1))
    monkeypatch.setattr(server, "sse_broadcast", lambda *a, **k: events.append(a))
    monkeypatch.setattr(server, "_active_keymap", lambda pid=None: {"SPACE": {"action": "letter", "letter": "A"}})
    monkeypatch.setattr(server, "play_sound_sequence", lambda *a, **k: pytest.fail("played"))
    res = asyncio.run(server.api_stop(Req()))
    assert res.status == 200 and json.loads(res.body) == {"ok": True, "quiz": active}
    assert stopped == [1] and events == [] and quiz.calls == []


def test_the_page_stops_with_it(server):
    with open(os.path.join(ROOT, "server.py"), encoding="utf-8") as f:
        assert 'add_post("/api/stop", api_stop)' in f.read()
    body = page()
    stop = body[body.index("async stopAll()"):body.index("async normalizeAllSounds()")]
    assert "'/api/stop'" in stop and "/api/test/" not in stop


def test_normalizing_everything_runs_once_at_a_time(server, monkeypatch, tmp_path):
    (tmp_path / "a.mp3").write_bytes(b"x")
    monkeypatch.setattr(server, "DATA_DIR", str(tmp_path / "data"))        # FUNK-145: the backup is staged there
    monkeypatch.setattr(server, "SOUNDS_DIR", str(tmp_path))
    monkeypatch.setattr(server, "AI_SOUNDS_DIR", str(tmp_path / "ai"))
    monkeypatch.setattr(server, "_normalize_enabled", lambda: True)
    ends = []
    monkeypatch.setattr(server, "sse_broadcast", lambda kind, d: d.get("status") == "complete" and
                        ends.append((d["failed"], server._normalize_all_lock.locked())))
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: type("P", (), {"returncode": 0})())
    going, go_on, runs = threading.Event(), threading.Event(), []

    def slow(src, dst):
        runs.append(src)
        going.set()
        go_on.wait(5)
        return False
    monkeypatch.setattr(server, "normalize_mp3", slow)

    def press():
        res = asyncio.run(server.api_normalize_all_sounds(Req()))
        return res.status, json.loads(res.body)
    def running():
        return json.loads(asyncio.run(server.api_normalize_all_state(Req())).body)["running"]
    assert not running() and press()[0] == 200 and going.wait(5)
    assert press() == (409, {"error": "Das Angleichen läuft schon"}) and running()
    go_on.set()
    for _ in range(100):
        if not server._normalize_all_lock.locked():
            break
        time.sleep(0.02)
    assert not running() and len(runs) == 1 and press()[0] == 200         # and again when it is done
    for _ in range(100):
        if not server._normalize_all_lock.locked():
            break
        time.sleep(0.02)
    assert len(runs) == 2 and not server._normalize_all_lock.locked()
    # a run that breaks off ends all the same
    monkeypatch.setattr(server.os, "listdir", lambda p: 1 / 0)
    assert press()[0] == 200
    for _ in range(100):
        if len(ends) == 3:
            break
        time.sleep(0.02)
    assert ends == [(1, False)] * 3

    # no thread for it: refused, and the next one can run
    class NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")
    monkeypatch.setattr(server, "threading", type("T", (), {"Thread": NoThread}))
    assert press() == (500, {"error": "Das Angleichen konnte nicht starten"}) and not running()


def test_a_word_suggestion_does_not_hold_up_everything_else(server, monkeypatch):
    import urllib.request
    monkeypatch.setattr(server, "settings", {"sets": {}, "ai_prompts": {}})
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-CANARY-test-1234")
    monkeypatch.setattr(server, "_ai_log_entry", lambda *a, **k: None)
    answered = threading.Event()

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def model(req, timeout=None):                       # answers only after something else was answered
        assert answered.wait(5), "the event loop is held up"
        return Resp(json.dumps({"choices": [{"message": {"content": '{"word": "Affe"}'}}]}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", model)

    async def both():
        first = asyncio.ensure_future(server.api_suggest_word(Req({"letter": "A"})))
        await asyncio.sleep(0.05)
        answered.set()                                  # another request's turn
        return await first
    assert json.loads(asyncio.run(both()).body)["word"] == "Affe"


def page_write(page, seq):
    return {"X-FK-Client": page, "X-FK-Seq": str(seq)}


def test_a_write_that_arrives_late_does_not_undo_a_later_one(server, monkeypatch):
    monkeypatch.setattr(server, "_page_writes", {})
    over = lambda page, seq, what="x": server._overtaken(Req(headers=page_write(page, seq)), what)
    assert [over("p", 1), over("p", 3), over("p", 2), over("p", 1), over("p", 4)] == [False, False, True, True, False]
    assert not over("other page", 1) and not over("p", 1, "y")
    assert not over("p", "") and not over("p", "-1") and not over("", 1) and not server._overtaken(None, "x")
    monkeypatch.setattr(server, "PAGE_WRITES_KEEP", 2)
    assert not over("p", 9, "z") and len(server._page_writes) == 2


def test_the_voice_and_the_goal_keep_the_later_choice(server, monkeypatch):
    import progress
    import keymap
    monkeypatch.setattr(server, "_page_writes", {})
    monkeypatch.setattr(server, "settings", {"sets": {}, "voice_languages": {"de": {"voice_id": "v" * 20, "model": "eleven_flash_v2_5"}}})
    monkeypatch.setattr(server, "save_settings", lambda: None)
    monkeypatch.setattr(server, "sse_broadcast", lambda *a, **k: None)
    monkeypatch.setattr(server, "letter_progress", progress.Progress(keymap.LETTER_TARGETS))

    def voice(model, seq):
        return asyncio.run(server.api_patch_voice_language(Req({"model": model}, page_write("p", seq), code="de"))).status
    a, b = list(server.TTS_MODELS)[:2]
    assert (voice(a, 1), voice(b, 3), voice(a, 2)) == (200, 200, 409)
    assert server.settings["voice_languages"]["de"]["model"] == b

    async def saved():
        return server.web.json_response({})
    monkeypatch.setattr(server, "_progress_saved_snapshot", saved)

    def goal(n, seq):
        return asyncio.run(server.api_progress_config(Req({"mastery": n}, page_write("p", seq)))).status
    assert (goal(3, 1), goal(7, 3), goal(5, 2)) == (200, 200, 409)
    assert letter_goal(server) == 7
    resets = []
    monkeypatch.setattr(server.letter_progress, "reset", lambda: resets.append(1))
    assert [asyncio.run(server.api_progress_reset(Req(headers=page_write("p", n)))).status for n in (4, 6, 5)] == [200, 200, 409]
    assert len(resets) == 2


def letter_goal(server):
    return server.letter_progress.export()[1]["mastery"]


def test_a_late_stop_does_not_stop_a_later_run(server, monkeypatch):
    run = {"id": "new", "status": "running", "stopping": False}
    monkeypatch.setattr(server, "fill_run", run)
    monkeypatch.setattr(server, "_fill_broadcast", lambda r: None)
    monkeypatch.setattr(server, "_fill_public", lambda r: {"id": r["id"]})
    for body, stops in ({"run_id": "old"}, False), ({"run_id": "new"}, True), (None, True), ({}, True):
        run["stopping"] = False
        assert asyncio.run(server.api_fill_stop(Req(body))).status == 200
        assert run["stopping"] is stops


@pytest.fixture
def jobs(server, monkeypatch, tmp_path):
    started = []
    for d in ("SOUNDS_DIR", "IMAGES_DIR"):
        monkeypatch.setattr(server, d, str(tmp_path))
    monkeypatch.setattr(server, "gen_jobs", {})
    monkeypatch.setattr(server, "gen_ops", {})
    monkeypatch.setattr(server, "settings", {"sets": {}, "ai_prompts": {}})
    monkeypatch.setattr(server, "sse_broadcast", lambda *a, **k: None)
    monkeypatch.setattr(server, "_job_target", lambda t, kind: t)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-CANARY-test-1234")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_CANARY-test-1234")
    running, threads = threading.Event(), []    # FUNK-146: a worker that returns without an end has failed;
    for w in ("_gen_image_worker", "_gen_sound_worker", "_gen_tts_worker"):    # these are still at work
        monkeypatch.setattr(server, w, lambda job_id, *a: (started.append(job_id), running.wait(10)))
    real_start = server._job_start

    def job_start(job_id, worker, *args):   # FUNK-150: each job's thread, recorded as it is started
        before = set(threading.enumerate())
        ok = real_start(job_id, worker, *args)
        threads.extend(t for t in threading.enumerate() if t not in before and "_job_run" in t.name)
        return ok
    monkeypatch.setattr(server, "_job_start", job_start)
    yield started
    running.set()
    for t in threads:                       # FUNK-150: ended before the patches are undone
        t.join(5)
    assert not [t for t in threads if t.is_alive()]


TARGET = {"set_id": "s", "letter": "A", "entry_id": "e12345", "kind": "FX"}


@pytest.mark.parametrize("handler,body", [
    ("api_generate_image", {"word": "Affe", "description": "ape"}),
    ("api_generate_track", {"word": "Affe", "kind": "FX"}),
    ("api_generate_track", {"word": "Affe", "kind": "DE"}),
])
def test_a_start_sent_again_starts_nothing_twice(server, jobs, monkeypatch, handler, body):
    def send(op):
        res = asyncio.run(getattr(server, handler)(Req(dict(body, **({"op": op} if op else {})))))
        return res.status, json.loads(res.body)
    status, first = send("a" * 10)
    assert status == 200 and "existing" not in first
    assert server.gen_jobs[first["job_id"]]["ops"] == ["a" * 10]     # what the page finds it by
    for state in ("queued", "generating", "done", "error"):          # one id, one job
        server.gen_jobs[first["job_id"]]["status"] = state
        status, again = send("a" * 10)
        assert status == 200 and again["job_id"] == first["job_id"] and again["existing"] is True
        assert again["job"]["status"] == state                       # the page may have missed its end
    assert send("b" * 10)[1]["job_id"] != first["job_id"] and "existing" not in send(None)[1]
    del server.gen_jobs[first["job_id"]]                             # long ago: still not a second time
    assert send("a" * 10) == (409, {"error": "Dieser Auftrag ist schon gelaufen. Für einen neuen bitte noch einmal drücken.",
                                    "error_code": "job_gone"})
    monkeypatch.setattr(server, "GEN_OPS_KEEP", 2)
    send("c" * 10)
    assert list(server.gen_ops) == ["b" * 10, "c" * 10]
    for bad in ("short", 7, "x" * 41, ["a"]):
        assert send(bad)[0] == 400
    for _ in range(100):
        if len(jobs) == 4:
            break
        time.sleep(0.02)
    assert len(jobs) == 4


@pytest.mark.parametrize("handler,body", [
    ("api_generate_image", {"word": "Affe"}), ("api_generate_track", {"word": "Affe", "kind": "FX"}),
    ("api_generate_track", {"word": "Affe", "kind": "DE"}),
])
def test_a_job_without_a_thread_has_failed(server, jobs, monkeypatch, handler, body):
    class NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")
    told = []
    monkeypatch.setattr(server, "sse_broadcast", lambda kind, d: told.append((kind, d["status"])))
    monkeypatch.setattr(server.threading, "Thread", NoThread)
    res = asyncio.run(getattr(server, handler)(Req(dict(body, op="a" * 10))))
    d = json.loads(res.body)
    assert res.status == 200 and d["job"]["status"] == "error" and "Konnte nicht starten" in d["job"]["error"]
    assert [t[0] for t in told] == ["gen_update"] * 2 and told[-1] == ("gen_update", "error")
    assert json.loads(asyncio.run(getattr(server, handler)(Req(dict(body, op="a" * 10)))).body)["job"]["status"] == "error"


def test_a_job_that_is_already_made_for_the_slot_is_found_by_the_new_id_too(server, jobs):
    def send(op):
        return json.loads(asyncio.run(server.api_generate_track(Req({"word": "Affe", "kind": "FX", "target": TARGET, "op": op}))).body)
    first = send("a" * 10)
    other = send("b" * 10)
    assert other["job_id"] == first["job_id"] and other["existing"] is True
    assert server.gen_jobs[first["job_id"]]["ops"] == ["a" * 10, "b" * 10]


# ── the page ─────────────────────────────────────────────────────────────────

def page():
    with open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8") as f:
        return f.read()


def calls(text, name):
    """The argument text of every call of ``name``, with its line number."""
    out = []
    for m in re.finditer(r"(?<![\w.$])%s\(|\.%s\(" % (name, name), text):
        depth, i = 1, m.end()
        while depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        out.append((text.count("\n", 0, m.start()) + 1, text[m.end():i - 1]))
    return out


# the editor's writes, one after another: no limit (a write given up and sent again could arrive after a later one),
# but "Keine Antwort vom Gerät …" after 15 seconds
UNLIMITED = ("url, { method, json: body }",
             "'/api/blacklist/' + encodeURIComponent(L), { method: 'PUT', json: { ...change, op: step.op } }",
             "this._edUrl(setId, L, '/entries/' + encodeURIComponent(id) + '/archive'), { method: 'POST', json: { op } }")


def test_every_request_of_the_page_ends():
    text = page()
    found = calls(text, "fetch")
    assert len(found) > 10
    for line, args in found:
        if args.startswith("url, Object.assign({}, opts"):
            continue                                    # _api itself: its callers below
        assert "signal" in args, f"index.html:{line}: no time limit: fetch({args[:90]})"
    without = [(line, args) for line, args in calls(text, "_api")
               if "signal" not in args and not args.startswith("url, opts = {}")]
    assert sorted(a for _, a in without) == sorted(UNLIMITED), without
    assert "this.edSlow = true; }, 15000)" in text
    assert text.count("ms: 0") == 1 and "start = (url, json) => this._call(" in text     # the same queue: a generation's start


def test_no_raw_error_text_is_shown():
    text = page()
    for m in re.finditer(r"\b(?:e|err|error)\??\.message\b", text):
        line = text[text.rfind("\n", 0, m.start()) + 1:text.find("\n", m.start())]
        assert "_netErr(err) {" in line or line.strip().startswith("console."), line.strip()[:160]
    assert "'HTTP ' +" not in text
