"""FUNK-83: sound-effect instructions in English. Every sound instruction is rewritten to short English
before it goes to ElevenLabs (cached; unchanged if already English); suggestions get English descriptions;
a failed rewrite stops the job instead of paying for a German prompt.

server.py needs aiohttp; these tests run where aiohttp is present (the lab venv).
"""
import asyncio
import io
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

pytest.importorskip("aiohttp")
import server  # noqa: E402


class Resp(io.BytesIO):
    headers = {"Content-Type": "audio/mpeg"}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(server, "_ai_log_entry", lambda *a, **k: None)
    monkeypatch.setattr(server, "_en_cache", {})


def openrouter(monkeypatch, answer=None, fail=None):
    calls = []

    def fake(_transfer, req, timeout=None):
        calls.append(json.loads(req.data))
        if fail:
            raise fail
        return Resp(json.dumps({"choices": [{"message": {"content": answer}}]}).encode())
    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-CANARY-test-1234")
    return calls


def test_the_rewrite_is_cached(monkeypatch):
    calls = openrouter(monkeypatch, answer=' "branch cracking" ')
    assert server._to_english("Knacken wenn ein Ast bricht") == "branch cracking"
    assert server._to_english("Knacken wenn ein Ast bricht") == "branch cracking"
    assert len(calls) == 1


def test_a_rewrite_that_fails_for_credit_says_so(monkeypatch, tmp_path):
    import urllib.error
    sent = sound_worker(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_to_english_ex", lambda t, w="sound", bound=None, **kw: (None, urllib.error.HTTPError("u", 402, "x", {}, io.BytesIO(b'{"error":{"message":"Insufficient credits"}}'))))
    server._gen_sound_worker("j1", "Hund", "dog barking", 4, "h_hund_fx.mp3")
    job = server.gen_jobs["j1"]
    assert sent == [] and job["status"] == "error" and job["error_code"] == 402
    assert job["error"].startswith("Übersetzung ins Englische: ") and "Guthaben" in job["error"]


def sound_worker(monkeypatch, tmp_path):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_CANARY-test-1234")
    monkeypatch.setattr(server, "gen_jobs", {"j1": {"id": "j1", "status": "queued"}})
    monkeypatch.setattr(server, "_loop", None)
    monkeypatch.setattr(server, "sse_broadcast", lambda *a: None)
    monkeypatch.setattr(server, "AI_SOUNDS_DIR", str(tmp_path / "ai"))
    monkeypatch.setattr(server, "_store_generated_sound", lambda data, name: False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-CANARY-test-1234")
    sent = []

    def eleven(_transfer, req, timeout=None):
        sent.append(json.loads(req.data))
        return Resp(b"ID3" + b"x" * 1997)
    monkeypatch.setattr("aiaccounts._Transfer._open", eleven)
    return sent


def test_the_sound_worker_sends_english_and_records_it(monkeypatch, tmp_path):
    sent = sound_worker(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_to_english_ex", lambda t, w="sound", bound=None, **kw: ("branch cracking", None))
    server._gen_sound_worker("j1", "Äste", "Knacken wenn ein Ast bricht", 4, "ae_aeste_fx.mp3")
    assert sent[0]["text"] == "branch cracking"
    assert server.gen_jobs["j1"]["prompt_sent"] == "branch cracking" and server.gen_jobs["j1"]["status"] == "done"


def test_voices_are_never_rewritten(monkeypatch, tmp_path):
    sent = sound_worker(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_to_english_ex", lambda *a: pytest.fail("TTS must not be rewritten"))
    server._gen_tts_worker("j1", "Äste", "voice", "ae_aeste_de.mp3")
    assert sent[0]["text"] == "Äste"


class Req:
    def __init__(self, body):
        self._body, self.match_info, self.headers = body, {}, {}

    async def json(self):
        return self._body


def test_a_suggestion_asks_for_english_and_gets_english_descriptions(monkeypatch):
    monkeypatch.setattr(server, "settings", {"sets": {}, "ai_prompts": {"suggest": "Schlage EIN deutsches Wort vor mit {letter}. VERBOTEN: {excluded}"}})
    asked = openrouter(monkeypatch, answer=json.dumps({"word": "Äste", "word_en": "branches", "sound_description": "Knacken wenn ein Ast bricht",
                                                      "image_description": "Mehrere Äste mit Blättern"}))
    rewrites = []
    monkeypatch.setattr(server, "_to_english", lambda t, w="sound", bound=None, **kw: rewrites.append((t, w)) or ("EN " + w))
    d = json.loads(asyncio.run(server.api_suggest_word(Req({"letter": "Ä"}))).body)
    user = asked[0]["messages"][1]["content"]
    assert "IMMER auf Englisch" in user and "word_en" in user
    assert d["sound_description"] == "EN sound" and d["image_description"] == "EN picture" and d["word"] == "Äste"
    assert rewrites == [("Knacken wenn ein Ast bricht", "sound"), ("Mehrere Äste mit Blättern", "picture")]


@pytest.mark.parametrize("fail,answer", [(OSError("down"), None), (None, ""), (None, "x" * 500)])
def test_a_failed_rewrite_gives_none(monkeypatch, fail, answer):
    openrouter(monkeypatch, answer=answer, fail=fail)
    assert server._to_english("Knacken", "sound") is None


def test_a_failed_rewrite_stops_the_job_before_elevenlabs(monkeypatch, tmp_path):
    sent = sound_worker(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_to_english_ex", lambda t, w="sound", bound=None, **kw: (None, OSError("connection reset")))
    server._gen_sound_worker("j1", "Äste", "Knacken wenn ein Ast bricht", 4, "ae_aeste_fx.mp3")
    job = server.gen_jobs["j1"]
    assert sent == [] and job["status"] == "error" and job["error"].startswith("Übersetzung ins Englische: ")
