"""FUNK-84: a suggestion must belong to its letter. Ä/Ö/Ü words start with the umlaut (not A/O/U),
ß words contain ß; a wrong word is retried with a correction and never shown.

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
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class Req:
    def __init__(self, body):
        self._body, self.match_info, self.headers = body, {}, {}

    async def json(self):
        return self._body


def suggest(monkeypatch, letter, answers, model=""):
    monkeypatch.setattr(server, "settings", {"sets": {}, "ai_prompts": {"suggest_model": model}})
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-CANARY-test-1234")
    monkeypatch.setattr(server, "_ai_log_entry", lambda *a, **k: None)
    monkeypatch.setattr(server, "_to_english", lambda t, w="sound", bound=None: t)
    asked, queue = [], list(answers)

    def fake(_transfer, req, timeout=None):
        assert 0 < timeout <= 15
        asked.append(json.loads(req.data))
        word = queue.pop(0)
        return Resp(json.dumps({"choices": [{"message": {"content": json.dumps(
            {"word": word, "sound_description": "a sound", "image_description": "a picture"})}}]}).encode())
    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    d = json.loads(asyncio.run(server.api_suggest_word(Req({"letter": letter}))).body)
    return d, asked


@pytest.mark.parametrize("model,cap,effort", [
    ("openai/gpt-4.1-mini", 400, None), ("openai/gpt-5-nano", 400, "low"),
    ("anthropic/claude-sonnet-4-6", 400, "low"), ("google/gemini-3-pro-image-preview", 1000, None),
    ("nvidia/nemotron-3-nano-30b-a3b:free", 1000, None),
])
def test_suggestion_token_budget_on_every_attempt(monkeypatch, model, cap, effort):
    result, asked = suggest(monkeypatch, "A", ["Ball", "Apfel"], model)
    assert result["word"] == "Apfel" and len(asked) == 2
    for payload in asked:
        assert payload["model"] == model and payload["max_tokens"] == cap
        assert payload.get("reasoning") == ({"effort": effort} if effort else None)


def test_an_umlaut_letter_retries_a_plain_vowel_word_with_a_correction(monkeypatch):
    d, asked = suggest(monkeypatch, "Ü", ["Uhr", "Überraschung"])
    assert d["word"] == "Überraschung" and len(asked) == 2
    first, second = asked[0]["messages"][1]["content"], asked[1]["messages"][1]["content"]
    assert "eigener Buchstabe" in first and "mit U beginnen, sind FALSCH" in first
    assert "NICHT „Uhr“: es beginnt mit U, nicht mit Ü." in second
    assert "Umlaut Ü" in asked[0]["messages"][0]["content"]


def test_three_wrong_letters_give_an_honest_error_not_a_word(monkeypatch):
    d, asked = suggest(monkeypatch, "Ö", ["Ofen", "Ohr", "Obst"])
    assert "word" not in d and "kein passendes Wort mit Ö" in d["error"] and len(asked) == 3


def test_sz_needs_a_word_with_sz(monkeypatch):
    d, asked = suggest(monkeypatch, "ß", ["Fuss", "Fuß"])
    assert d["word"] == "Fuß" and "kein ß" in asked[1]["messages"][1]["content"]


def test_the_returned_word_has_no_article_and_is_nfc(monkeypatch):
    d, asked = suggest(monkeypatch, "Ö", ["die O\u0308lkanne"])
    assert d["word"] == "Ölkanne" and len(d["word"]) == 7 and len(asked) == 1


@pytest.mark.parametrize("stored,answer", [("die Ölkanne", "Ölkanne"), ("O\u0308lkanne", "Ölkanne"), ("Ölkanne", "die O\u0308lkanne")])
def test_stored_exclusions_are_compared_normalized(monkeypatch, stored, answer):
    monkeypatch.setattr(server, "settings", {"sets": {}, "blacklist": {"Ö": [stored]}, "ai_prompts": {}})
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-CANARY-test-1234")
    monkeypatch.setattr(server, "_ai_log_entry", lambda *a, **k: None)
    monkeypatch.setattr(server, "_to_english", lambda t, w="sound", bound=None: t)
    queue = [answer, "Öl"]
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout=None: Resp(json.dumps({"choices": [{"message": {"content": json.dumps({"word": queue.pop(0)})}}]}).encode()))
    d = json.loads(asyncio.run(server.api_suggest_word(Req({"letter": "Ö"}))).body)
    assert d["word"] == "Öl" and queue == []


# ── FUNK-124: one word at a time, so two pages do not lose each other's ──────

class Put:
    def __init__(self, body, letter="A"):
        self.body, self.match_info = body, {"letter": letter}

    async def json(self):
        if isinstance(self.body, bytes):
            return json.loads(self.body)
        return json.loads(json.dumps(self.body))


@pytest.fixture
def black(monkeypatch):
    st, saves = {"blacklist": {"A": ["Aal"], "B": ["Bau"]}}, []
    monkeypatch.setattr(server, "settings", st)
    monkeypatch.setattr(server, "save_settings", lambda: saves.append(json.loads(json.dumps(st["blacklist"]))))
    return st, saves


def put(body, letter="A"):
    res = asyncio.run(server.api_put_blacklist(Put(body, letter)))
    return res.status, json.loads(res.text)


def test_a_rejected_word_does_not_lose_the_words_of_another_page(black):
    st, saves = black
    assert put({"add": "Ass"}) == (200, {"ok": True, "words": ["Aal", "Ass"]})
    assert put({"add": "Affe"})[1]["words"] == ["Aal", "Ass", "Affe"]      # a page that has not seen "Ass"
    assert put({"remove": "Aal"})[1]["words"] == ["Ass", "Affe"]
    assert st["blacklist"] == {"A": ["Ass", "Affe"], "B": ["Bau"]} and len(saves) == 3


def test_a_repeated_request_changes_and_saves_nothing_more(black):
    st, saves = black
    put({"add": "Ass"})
    assert put({"add": "Ass"}) == (200, {"ok": True, "words": ["Aal", "Ass"]})
    put({"remove": "Ass"})
    assert put({"remove": "Ass"}) == (200, {"ok": True, "words": ["Aal"]})
    assert len(saves) == 2


def test_the_whole_list_of_an_older_page_is_still_accepted(black):
    st, saves = black
    assert put({"words": ["Ahorn", "Aal"]}) == (200, {"ok": True, "words": ["Ahorn", "Aal"]})
    assert put({"words": []}, "B")[0] == 200 and st["blacklist"] == {"A": ["Ahorn", "Aal"], "B": []}


@pytest.mark.parametrize("body", [
    None, [], "x", 3, b"{", {}, {"add": ""}, {"add": "  "}, {"add": 3}, {"add": None}, {"add": ["Ass"]}, {"add": "x" * 501},
    {"remove": 3}, {"remove": None}, {"words": "Ass"}, {"words": None}, {"words": ["Ass", 3]}, {"words": {"a": 1}},
    {"add": "Ass", "remove": "Aal"}, {"add": "Ass", "words": []}, {"words": ["w%d" % i for i in range(1001)]},
])
def test_a_malformed_request_is_refused_and_changes_nothing(black, body):
    st, saves = black
    status, data = put(body)
    assert status == 400 and data["error"]
    assert st["blacklist"] == {"A": ["Aal"], "B": ["Bau"]} and saves == []


@pytest.mark.parametrize("letter", ["AB", "1", "", "SPACE", "?"])
def test_only_a_letter_has_rejected_words(black, letter):
    st, saves = black
    assert put({"add": "Ass"}, letter)[0] == 404
    assert saves == [] and set(st["blacklist"]) == {"A", "B"}


def test_a_full_list_says_so_and_can_be_emptied(black):
    st, _ = black
    st["blacklist"]["A"] = [f"w{i}" for i in range(1000)]
    assert put({"add": "Ass"})[0] == 400
    assert put({"remove": "w3"})[0] == 200 and put({"add": "Ass"})[0] == 200


@pytest.mark.parametrize("stored, words", [(None, []), ("x", []), ({"a": 1}, []), ([1, "Aal", None], ["Aal"])])
def test_what_is_stored_wrongly_is_no_error(black, stored, words):
    st, _ = black
    st["blacklist"]["A"] = stored
    res = asyncio.run(server.api_get_blacklist(Put(None)))
    assert json.loads(res.text) == words
    assert put({"add": "Ass"})[1]["words"] == words + ["Ass"]


def test_without_any_rejected_word_yet(black):
    st, _ = black
    st.pop("blacklist")
    assert put({"add": "Ass"}) == (200, {"ok": True, "words": ["Ass"]})
    assert st["blacklist"] == {"A": ["Ass"]}


def test_both_spellings_of_a_letter_are_one(black):
    st, _ = black
    put({"add": "Ass"}, "a")
    assert st["blacklist"]["A"] == ["Aal", "Ass"]
