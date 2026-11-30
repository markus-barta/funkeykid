"""PUT /api/settings (FUNK-108): only what is sent changes, all of it or nothing.

server.py needs aiohttp; these tests run where aiohttp is present and are skipped elsewhere.
"""
import asyncio
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

pytest.importorskip("aiohttp")
import server  # noqa: E402

PROMPTS = {"suggest_model": "my/model", "suggest": "WORT {letter}", "sound": "TON {word}", "image": "BILD {description}",
           "image_model": "my/image"}


class Req:
    def __init__(self, body):
        self.body = body

    async def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return json.loads(json.dumps(self.body))


@pytest.fixture
def env(monkeypatch):
    class Env:
        st = {"volume": 80, "battery_low_threshold": 35, "debounce_seconds": 0.8, "ai_prompts": dict(PROMPTS),
              "active_set": "a", "sets": {"a": {}}, "mqtt": {"host": "h"}, "keyboard_layout": "de"}
    Env.calls = []
    monkeypatch.setattr(server, "settings", Env.st)
    monkeypatch.setattr(server, "save_settings", lambda: Env.calls.append("save"))
    monkeypatch.setattr(server, "_reload_runtime", lambda: Env.calls.append("reload"))
    return Env


def put(body):
    r = asyncio.run(server.api_put_settings(Req(body)))
    return r.status, json.loads(r.body)


def test_only_what_is_sent_changes(env):
    assert put({"volume": 35}) == (200, {"ok": True, "settings": {"volume": 35}})
    assert env.st["volume"] == 35 and env.st["ai_prompts"] == PROMPTS and env.st["battery_low_threshold"] == 35
    assert env.calls == ["save", "reload"]


def test_prompts_are_merged_field_by_field(env):
    assert put({"ai_prompts": {"sound": "NEU {word}"}}) == (200, {"ok": True, "settings": {"ai_prompts": {"sound": "NEU {word}"}}})
    assert env.st["ai_prompts"] == {**PROMPTS, "sound": "NEU {word}"}          # image_model, which no page edits, stays too
    put({"ai_prompts": {"nonsense": "x"}})
    assert env.st["ai_prompts"] == {**PROMPTS, "sound": "NEU {word}"}


def test_a_blank_prompt_is_the_default(env):
    status, d = put({"ai_prompts": {"sound": "  "}})
    assert status == 200 and d["settings"] == {"ai_prompts": {"sound": ""}}
    assert "sound" not in env.st["ai_prompts"] and server._get_sound_prompt() == server.FALLBACK_SOUND_PROMPT
    assert server._get_image_prompt() == "BILD {description}"
    env.st["ai_prompts"] = {"suggest": "", "sound": None, "image": " "}        # blanked by an older page
    assert (server._get_suggest_prompt(), server._get_sound_prompt(), server._get_image_prompt()) == (
        server.FALLBACK_SUGGEST_PROMPT, server.FALLBACK_SOUND_PROMPT, server.FALLBACK_IMAGE_PROMPT)
    env.st["ai_prompts"] = None
    assert server._get_image_prompt() == server.FALLBACK_IMAGE_PROMPT


def test_an_older_page_that_never_loaded_cannot_blank_the_prompts(env):
    status, _ = put({"ai_prompts": {"suggest_model": "", "suggest": "", "sound": "", "image": ""}, "volume": 20})
    assert status == 200 and env.st["ai_prompts"] == PROMPTS and env.st["volume"] == 20
    # … nor can one that took an error answer for the settings write its defaults
    before = json.dumps(env.st)
    status, d = put({"error": "startet", "ai_prompts": {"suggest": "x"}, "battery_low_threshold": 20, "volume": 1})
    assert status == 400 and "neu laden" in d["error"] and json.dumps(env.st) == before


@pytest.mark.parametrize("body", [
    None, [], "x", 7, ValueError("no json"),
    {"volume": "50"}, {"volume": True}, {"volume": -1}, {"volume": 101}, {"volume": None},
    {"debounce_seconds": ""}, {"debounce_seconds": 11}, {"battery_low_threshold": "20"},
    {"random_sounds_enabled": "ja"}, {"audio_normalize": 1}, {"audio_normalize_lufs": 3},
    {"keyboard_device": 5}, {"keyboard_device": "x" * 201}, {"pixoo_ip": {}}, {"display_mode": []}, {"mqtt": "h"},
    {"ai_prompts": "x"}, {"ai_prompts": {"sound": 5}}, {"ai_prompts": {"sound": "x" * 8001}},
])
def test_a_wrong_body_changes_nothing(env, body):
    before = json.dumps(env.st)
    bad = {**body, "battery_low_threshold": body.get("battery_low_threshold", 50)} if isinstance(body, dict) else body
    status, d = put(bad)
    assert status == 400 and d["error"] and json.dumps(env.st) == before and env.calls == []


def test_what_has_its_own_endpoint_is_never_written(env):
    put({"active_set": "b", "sets": {}, "keyboard_layout": "en", "numbers_tts": {"voice_id": "x"}, "keymaps": {}, "volume": 10.0})
    assert env.st["active_set"] == "a" and env.st["sets"] == {"a": {}} and env.st["keyboard_layout"] == "de"
    assert "numbers_tts" not in env.st and "keymaps" not in env.st and env.st["volume"] == 10 and isinstance(env.st["volume"], int)


def test_empty_texts_and_objects_are_allowed(env):
    assert put({"keyboard_device": None, "pixoo_ip": "", "mqtt": {"host": "neu"}, "random_sounds_enabled": False,
                "audio_normalize_lufs": -16.5, "debounce_seconds": 1})[0] == 200
    assert env.st["keyboard_device"] == "" and env.st["mqtt"] == {"host": "neu"} and env.st["audio_normalize_lufs"] == -16.5


def _page():
    with open(os.path.join(os.path.dirname(__file__), "..", "static", "index.html"), encoding="utf-8") as f:
        return f.read()


FEEDS = {"_suggestPrompt": "ai_prompts.suggest"}        # the editor's own copy, put into the settings when it is saved


def _page_inputs():
    """[(tag name, attributes, the setting it edits, its options)] of the page's inputs that edit a setting."""
    html, out = _page(), []
    for m in re.finditer(r'<(input|textarea|select)\b((?:[^<>"]|"[^"]*")*)>', html):
        attrs = dict(re.findall(r'([\w:.@-]+)="([^"]*)"', m[2]))
        bound = [FEEDS.get(v, v[9:]) for k, v in attrs.items() if k.startswith("x-model") and (v in FEEDS or v.startswith("settings."))]
        if bound:
            options = re.findall(r'<option value="([^"]*)"', html[m.end():html.index("</select>", m.end())]) if m[1] == "select" else []
            out.append((m[1], attrs, bound[0], options))
    return out


def test_no_input_of_the_page_gives_a_value_that_is_refused(env):
    """A refused value stays an unsaved edit of the page and holds up every later one (FUNK-127)."""
    inputs = _page_inputs()
    paths = {path for _, _, path, _ in inputs}
    assert {"volume", "debounce_seconds", "battery_low_threshold", "audio_normalize_lufs", "keyboard_device", "pixoo_ip", "display_mode",
            "ai_prompts.sound", "ai_prompts.image", "ai_prompts.suggest", "ai_prompts.suggest_model"} <= paths
    # nothing else on the page writes a setting: whatever does needs its own limit here
    assert re.findall(r"\bsettings\.([\w.]+) = ", _page()) == list(FEEDS.values())
    assert sum(path == "ai_prompts.suggest" for _, _, path, _ in inputs) == 2
    for tag, attrs, path, options in inputs:
        kind = attrs.get("type", tag)
        if kind == "range":             # always a number from min to max
            values = [float(attrs["min"]), float(attrs["max"])]
            assert "x-model.number" in attrs, path
        elif kind == "checkbox":
            values = [True, False]
        elif kind == "select":
            values = options
            assert options, path
        else:                           # a field one types into: no number (it can be empty), and text has its end
            assert kind in ("text", "textarea"), path
            values = ["", "x" * int(attrs["maxlength"])]
        for v in values:
            body = {"ai_prompts": {path[11:]: v}} if path.startswith("ai_prompts.") else {path: v}
            assert put(body)[0] == 200, (path, v if len(str(v)) < 40 else len(v))
