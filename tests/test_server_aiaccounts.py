"""FUNK-152. Exercise the real HTTP and SSE boundaries with fake providers only."""
import asyncio
import base64
import io
import json
from pathlib import Path
import re
import urllib.error
import urllib.request
import weakref
import zipfile

from aiohttp.test_utils import TestClient, TestServer
import pytest

import aiaccounts
import server

MASTER = base64.b64encode(b"v" * 32).decode()
MASK = "sk-or-v1-abc...xyz"
OR = "sk-or-v1-CANARY-private"
EL = "sk_CANARY-private"
ENV = {"FUNKEYKID_VAULT_KEY": MASTER, "OPENROUTER_API_KEY": OR + "-host", "ELEVENLABS_API_KEY": EL + "-host"}


def test_only_aiaccounts_handles_credentials_in_app_sources():
    root = Path(server.__file__).resolve().parent
    allowed = {"aiaccounts.py", "scripts/generate-missing-sounds.sh"}  # unreferenced standalone shell utility
    assert "aiaccounts.py" in (root / "Dockerfile").read_text()
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if rel.parts[0] == "tests" or "vendor" in rel.parts or any(part.startswith(".") for part in rel.parts):
            continue
        if path.suffix not in (".py", ".sh", ".js", ".html") or str(rel) in allowed:
            continue
        source = path.read_text()
        if path.suffix == ".html":  # static "nicht gesetzt" messages are not executable
            source = re.sub(r"(OPENROUTER|ELEVENLABS)_API_KEY nicht gesetzt", "", source)
        if path.suffix == ".py":
            assert not re.search(r"\bauth\.(?:key|headers)\b|\b(?:ai_accounts|host_accounts)\._(?:decrypted|keys|env)\b", source), rel
        assert not re.search(r"OPENROUTER_API_KEY|ELEVENLABS_API_KEY|FUNKEYKID_VAULT_KEY|xi-api-key|Authorization|Bearer ",
                             source, re.I), rel
    assert "integrations.openrouter.label" not in (root / "static/index.html").read_text()


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    store = aiaccounts.Accounts(tmp_path, server._settings_write_lock, ENV)
    store.load()
    store.activate(store.add("openrouter", "Router", OR, "sk-or-v1-CANARY-management"))
    store.activate(store.add("elevenlabs", "Voice", EL))
    monkeypatch.setattr(server, "ai_accounts", store)
    return store


def response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def mp3_response():
    stream = io.BytesIO(b"ID3" + b"x" * 1997)
    stream.headers = {"Content-Type": "audio/mpeg"}
    return stream


def rejected(code):
    return urllib.error.HTTPError("https://example.invalid", code, OR, {},
                                  response({"error": {"message": f"{EL} {MASK} {OR}"}}))


@pytest.mark.parametrize("code", [200, 404, 401, 402, 500])
def test_status_fallback_only_for_404_and_state_is_ephemeral(accounts, monkeypatch, code):
    calls = []
    before = accounts.path.read_bytes()

    def fake(_transfer, req, timeout):
        headers = dict(req.header_items())
        if "elevenlabs" in req.full_url:
            assert headers["Xi-api-key"] == EL
            return response({"character_count": 4, "character_limit": 50})
        calls.append(req.full_url)
        assert headers["Authorization"] == "Bearer " + OR
        if code != 200 and len(calls) == 1:
            raise rejected(code)
        return response({"data": {"label": MASK, "limit": 10, "limit_remaining": 3, "usage": 7}})

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    result = json.loads(asyncio.run(server.api_integrations_status(None)).body)
    assert calls == ["https://openrouter.ai/api/v1/key"] + (["https://openrouter.ai/api/v1/auth/key"] if code == 404 else [])
    assert "label" not in result["openrouter"]
    state = accounts.openrouter_auth().state
    assert state.attempted_at and accounts.elevenlabs_auth().state.details["quota"]["remaining"] == 46
    if code in (200, 404):
        assert not state.invalid and result["openrouter"]["credits_remaining"] == state.details["limit"]["remaining"] == 3
    else:
        assert state.check_error and state.invalid is (code == 401)
    assert accounts.path.read_bytes() == before


@pytest.mark.parametrize("code", [401, 402])
def test_real_denial_follows_the_request_even_after_a_switch(accounts, monkeypatch, code):
    first = accounts.elevenlabs_auth()

    def fake(_transfer, req, timeout):
        assert req.get_header("Xi-api-key") == EL
        accounts.activate("env-elevenlabs")
        raise rejected(code)

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    with pytest.raises(urllib.error.HTTPError):
        server._tts_bytes("Bär", {"voice_id": "v", "model": "m"})
    assert first.state.last_errors["tts"]["kind"] == aiaccounts.HTTP_KIND[code]
    assert first.state.invalid is (code == 401)
    assert not accounts.elevenlabs_auth().state.last_errors


class Keyboard:
    def get_status(self):
        return {"connected": True, "exclusive": True, "battery_level": 70, "device_name": "Test keyboard"}

    def get_diagnostics(self):
        return {"keyboard": self.get_status(), "logs": ["Test keyboard connected"], "devices": ["event0"]}


def setup_data(folder, monkeypatch):
    for sub in ("sounds", "images", "archive/images", "ai-generated/images-original", "ai-generated/voice-tests"):
        (folder / sub).mkdir(parents=True)
    for name, sub in {"DATA_DIR": ".", "SETTINGS_PATH": "settings.json", "SOUNDS_DIR": "sounds",
                      "IMAGES_DIR": "images", "AI_DIR": "ai-generated", "AI_SOUNDS_DIR": "ai-generated/sounds",
                      "AI_IMAGES_ORIG_DIR": "ai-generated/images-original"}.items():
        monkeypatch.setattr(server, name, str(folder / sub))
    for name, value in {"ai_log": [], "gen_jobs": {}, "_en_cache": {}, "_voice_list_cache": {}, "keyboard": Keyboard(),
                        "display": None, "_voice_meta_cache": None, "sse_clients": weakref.WeakSet()}.items():
        monkeypatch.setattr(server, name, value)
    for file in ("sounds/a.mp3", "images/a.png", "archive/images/a.png", "ai-generated/images-original/a.png",
                 "ai-generated/voice-tests/test.mp3"):
        (folder / file).write_bytes(b"fixture")
    settings = {"active_set": "s", "sets": {"s": {"name": "Test", "letters": {"A": {"entries": [
        {"word": "Apfel", "tracks": {}, "enabled": True, "id": "test0001", "image": "a.png"}]}}, "numbers": {}}}}
    monkeypatch.setattr(server, "settings", settings)
    server._ensure_voice_languages()
    server.save_settings()
    assert server._keep_sets("start")


async def all_gets(client, app, blocked=()):
    parts = dict(account_id="env-openrouter", op="absent", set_id="s", letter="A", digit="1", profile_id="acme-bk03", name="de", version=server.VERSION,
                 filename="a.png", kind="images", size=160, path="images-original/a.png")
    for route in app.router.routes():
        if route.method != "GET":
            continue
        path = route.resource.canonical.format(**parts)
        if path == "/api/events":     # read separately through the final event
            continue
        if path.startswith("/static"):
            path = "/static/index.html"
        elif path.startswith("/sounds/"):
            path = "/sounds/a.mp3"
        elif path.startswith("/api/voices/test-audio/"):
            path = "/api/voices/test-audio/test.mp3"
        async with client.get(path) as result:
            body = await result.read()
            if "/receipts/" in path:
                assert result.status == 404 and json.loads(body)["error_code"] == "not_found"
            elif path in blocked:
                assert result.status == 500 and json.loads(body) == {"error": server._PROTECTED}
            else:
                assert result.status == 200, (path, result.status)
            yield str(result.headers).encode() + body
            if path == "/api/diagnostics":
                assert b"Test keyboard connected" in body
            if result.content_type == "application/zip":
                assert b"Affe" in zipfile.ZipFile(io.BytesIO(body)).read("funkeykid-set.json")
                with zipfile.ZipFile(io.BytesIO(body)) as archive:
                    for member in archive.namelist():
                        yield member.encode() + archive.read(member)


@pytest.mark.parametrize("echo", ["host", "account", "management", "master", "nonce", "ciphertext", "mgmt_nonce", "mgmt_ciphertext"])
def test_no_credentials_in_http_stream_logs_settings_backups_or_export(accounts, echo, tmp_path, monkeypatch, capsys, caplog):
    setup_data(tmp_path, monkeypatch)
    opaque, management = "ab153def" * 4, "391dfe02" * 4
    ident = accounts.add("openrouter", "Other", opaque, management)
    if echo == "host":
        for provider in aiaccounts.HOST:
            accounts.activate("env-" + provider)
    canary = {"account": opaque, "management": management, "master": MASTER,
              "host": ENV["ELEVENLABS_API_KEY"], **accounts._find(ident)}[echo]
    limits = []

    def fake(_transfer, req, timeout):
        if req.full_url.endswith("/key"):
            return response({"data": {"label": MASK, "usage": 3}})
        if req.full_url.endswith("/subscription"):
            return response({"character_count": 5, "character_limit": 50, "xi_api_key_preview": "sk_a ... xyz"})
        if "voices?" in req.full_url:
            return response({"voices": [{"voice_id": "v", "name": "Lea", "xi_api_key_preview": "xi-a … xyz"}]})
        if "text-to-speech" in req.full_url:
            raise rejected(401)
        limit = json.loads(req.data)["max_tokens"]
        limits.append(limit)
        if len(limits) == 4:
            raise rejected(402)
        content = "barking"
        if limit == 1000:
            content = json.dumps({"word": "Affe", "sound_description": "Rufen", "label": MASK, "extra": {"secret": EL}})
        elif len(limits) == 3:
            content = "echo " + canary
        return response({"usage": {"cost": 0.001, "label": MASK},
                         "choices": [{"message": {"content": content, "label": MASK}}]})

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    outputs = []

    async def exercise():
        app = server.create_app()
        monkeypatch.setattr(server, "_loop", asyncio.get_running_loop())
        async with TestClient(TestServer(app)) as client, client.get("/api/events") as stream:
            assert server._to_english("bellen") == "barking"
            for status in (200, 502):
                result = await client.post("/api/suggest-word", json={"letter": "A"})
                outputs.append(await result.read())
                assert result.status == status
                if status == 200:
                    suggestion = json.loads(outputs[-1])
                    assert suggestion["sound_description"] == "Rufen"  # unsafe translation discarded
                    accepted = await client.post("/api/sets/s/letters/A/entries", json={
                        "word": suggestion["word"], "tracks": {"FX": {"prompt": suggestion["sound_description"]}}})
                    outputs.append(await accepted.read())
                    assert accepted.status == 200 and server._keep_sets("day")
            server.gen_jobs["j"] = {"id": "j", "status": "queued"}
            server._gen_tts_worker("j", "Apfel", "voice", "a.mp3")
            assert server.gen_jobs["j"]["error_code"] == 401
            outputs.extend([data async for data in all_gets(client, app)])
            server.sse_broadcast("finished", {})
            stream_data = await asyncio.wait_for(stream.content.readuntil(b"event: finished\n"), 5)
            assert all(name in stream_data for name in (b"ai_log", b"ai_costs", b"gen_update"))
            outputs.append(stream_data)

    asyncio.run(exercise())
    assert limits == [200, 1000, 200, 1000]
    server._ai_log_flush(5)
    files = [Path(server.AI_LOG_PATH), Path(server.AI_COSTS_PATH), Path(server.SETTINGS_PATH)]
    backups = list(Path(server.set_backups.folder).glob("*.json"))
    assert any(b"Affe" in path.read_bytes() for path in backups)
    assert b"Affe" in Path(server.SETTINGS_PATH).read_bytes()
    outputs.extend(path.read_bytes() for path in files + backups)
    outputs.extend([s.encode() for s in (*capsys.readouterr(), caplog.text)])
    private = accounts.path.read_bytes()
    assert b"CANARY" not in private and MASTER.encode() not in private
    forbidden = [b"CANARY", MASK.encode(), MASTER.encode(), opaque.encode(), management.encode(),
                 b"xi_api_key_preview", b"sk_a ... xyz", "xi-a … xyz".encode()]
    for row in json.loads(private)["accounts"]:
        forbidden.extend(v.encode() for k, v in row.items() if k.endswith(("ciphertext", "nonce", "fingerprint")))
    assert all(secret not in data for data in outputs for secret in forbidden)


def test_only_typed_voice_and_subscription_metadata_is_published(accounts, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(server, "_voice_list_cache", {})
    nested = {"xi_api_key_preview": MASK, "key": EL}

    def fake(_transfer, req, timeout):
        if req.full_url.endswith("/key"):
            return response({"data": {"label": MASK, "usage": 0, "unknown": nested, "description": EL}})
        if req.full_url.endswith("/subscription"):
            return response({"tier": nested, "character_count": 3, "character_limit": 10, "extra": EL})
        return response({"voices": [None, {"voice_id": nested}, {"voice_id": "v", "name": "Lea",
                         "labels": {"accent": nested}, "rate": True, "description": nested, "extra": EL}]})

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    status = json.loads(asyncio.run(server.api_integrations_status(None)).body)
    voices = json.loads(asyncio.run(server.api_voice_list(SimpleNamespace(query={}))).body)
    assert status["elevenlabs"]["tier"] == "unknown" and status["elevenlabs"]["characters_remaining"] == 7
    assert status["openrouter"]["credits_total"] == 0 and status["openrouter"]["limit_reset"] is None
    row, = voices["voices"]
    assert row["name"] == "Lea" and row["rate"] is None and not row["accent"] and not row["description"]
    assert not any(v in str((voices, status, server._voice_list_cache)) for v in (MASK, EL, "xi_api_key_preview"))


@pytest.mark.parametrize("locked", [True, False])
def test_historical_errors_scrubbed_before_read_and_compaction(accounts, monkeypatch, locked):
    if locked:
        store = aiaccounts.Accounts(accounts.path.parent.parent, server._settings_write_lock, {})
        store.load()
        assert store.locked
        monkeypatch.setattr(server, "ai_accounts", store)
    monkeypatch.setattr(server, "ai_log", [])
    path = Path(server.AI_LOG_PATH)
    retired = "a18bf920" * 4
    nonce = next(a["nonce"] for a in accounts._doc["accounts"] if "nonce" in a)
    old = [{"timestamp": 1, "action": "tts", "status": "error", "response": "401 " + retired,
            "model": "m", "cost_usd": 0.02, "chars": 17, "error_detail": MASK},
           {"timestamp": 2, "action": "image", "prompt": "keep", "response": nonce},
           {"timestamp": 3, "action": "suggest", "status": "parse_error", "response": MASK},
           {"timestamp": 4, "status": "ok", "prompt": "Taxi-Hupe...", "response": "flag bearer"}]
    path.write_text("".join(json.dumps(e) + "\n" for e in old))
    path.chmod(0o640)
    original = path.stat()
    server._ai_log_load()
    assert original.st_ino != path.stat().st_ino and path.stat().st_mode == original.st_mode
    first, second, third, fourth = server.ai_log
    assert (first["timestamp"], first["action"], first["model"], first["cost_usd"], first["chars"]) == (1, "tts", "m", .02, 17)
    assert first["error_kind"] == "key_invalid" and third["error_kind"] == "invalid_response"
    assert second["prompt"] == "keep" and second["response"] == ""
    assert fourth["prompt"] == "Taxi-Hupe..." and fourth["response"] == "flag bearer"
    assert all(value not in path.read_text() for value in (retired, nonce, MASK))
    clean = path.stat()
    server._ai_log_load()
    assert path.stat().st_ino == clean.st_ino

    async def check():
        async with TestClient(TestServer(server.create_app())) as client:
            result = await client.get("/api/ai-log")
            assert await result.json() == server._ai_log_saved == server.ai_log
            assert retired not in await result.text()
    asyncio.run(check())


def test_large_log_uses_one_snapshot_and_bounded_history(accounts, monkeypatch):
    path = Path(server.AI_LOG_PATH)
    with path.open("w") as f:
        f.write(json.dumps({"timestamp": 0, "status": "error", "response": MASK}) + "\n")
        for i in range(1, 20001):
            f.write(json.dumps({"timestamp": i, "prompt": "Taxi-Hupe..."}) + "\n")
    path.chmod(0o600)
    monkeypatch.setattr(server, "ai_log", [])
    monkeypatch.setattr(aiaccounts, "_unseal", lambda *a: pytest.fail("decryption while scanning"))
    snapshot = accounts.snapshot
    calls = []
    monkeypatch.setattr(accounts, "snapshot", lambda: calls.append(1) or snapshot())
    server._ai_log_load()
    assert calls == [1]
    assert len(server.ai_log) == len(path.read_text().splitlines()) == 200
    assert server.ai_log[0]["timestamp"] == 19801 and server.ai_log[-1]["timestamp"] == 20000
    assert path.stat().st_mode & 0o777 == 0o600 and MASK not in path.read_text()


def test_log_mode_failure_aborts_before_rename(accounts, monkeypatch):
    path = Path(server.AI_LOG_PATH)
    path.write_text(json.dumps({"timestamp": 0, "status": "error", "response": MASK}))
    path.chmod(0o600)
    before = path.stat().st_ino, path.read_bytes()
    monkeypatch.setattr(server, "ai_log", [])

    def fail(*args):
        raise PermissionError

    with monkeypatch.context() as m:
        m.setattr(server.os, "fchmod", fail)
        server._ai_log_load()
    assert (path.stat().st_ino, path.read_bytes()) == before and path.stat().st_mode & 0o777 == 0o600
    assert MASK not in str(server._ai_log_saved) and MASK not in str(server.ai_log)
    server._ai_log_load()
    assert MASK not in path.read_text()


@pytest.mark.parametrize("code", [400, 422])
def test_only_structured_error_fields_are_used(accounts, code):
    for message in ("quota", "account_unavailable", "quota exceeded", MASK, "Bad voice " * 50, OR):
        body = {"error": {"code": "invalid_input", "message": message}, "quota": {"remaining": 300}}
        exc = urllib.error.HTTPError("u", code, "", {}, response(body))
        msg, status, kind = server._provider_error("elevenlabs", aiaccounts.classify_http_error(exc))
        assert msg == "ElevenLabs hat die Anfrage abgelehnt." and status == code
        assert kind == server.Failure.VALIDATION
        assert not server._fill_fatal({"error_kind": kind, "error_detail": message})
    exc = urllib.error.HTTPError("u", code, "", {}, response({"error": {"code": "quota_exceeded"}}))
    assert server._provider_error("elevenlabs", aiaccounts.classify_http_error(exc))[2] == server.Failure.QUOTA


def test_standalone_player_keeps_secrets_out_of_mqtt(tmp_path, monkeypatch):
    import runpy
    import sys
    from types import SimpleNamespace
    monkeypatch.setitem(sys.modules, "evdev", SimpleNamespace())
    calls = []

    def post(_transfer, req, timeout):
        calls.append(req)
        raise rejected(401)

    monkeypatch.setattr("aiaccounts._Transfer._open", post)
    monkeypatch.setenv("ELEVENLABS_API_KEY", EL)
    player = runpy.run_path(str(Path(server.__file__).with_name("funkeykid.py")))
    logs = []
    monkeypatch.setitem(player["tts_speak"].__globals__, "mqtt_log", lambda msg, *args: logs.append(msg))
    player["tts_speak"]("Apfel", {"tts": {"cache_dir": str(tmp_path)}})
    assert calls[0].get_header("Xi-api-key") == EL and "Xi-api-key" not in calls[0].headers
    assert logs == ["ElevenLabs hat die Sprachausgabe abgelehnt (Fehler 401)."]


@pytest.mark.parametrize("code", [401, 402])
def test_slow_subscription_cannot_erase_newer_paid_denial(accounts, monkeypatch, code):
    import threading
    started, release = threading.Event(), threading.Event()

    def fake(_transfer, req, timeout):
        if req.full_url.endswith("/subscription"):
            started.set()
            assert release.wait(5)
            return response({"character_count": 1, "character_limit": 10})
        if req.full_url.endswith("/key"):
            return response({"data": {}})
        raise rejected(code)

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    state = accounts.elevenlabs_auth().state

    async def run():
        task = asyncio.create_task(server.api_integrations_status(None))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            with pytest.raises(urllib.error.HTTPError):
                server._tts_bytes("Test", {"voice_id": "v", "model": "m"})
            assert state.last_errors["tts"]["kind"] == aiaccounts.HTTP_KIND[code]
        finally:
            release.set()
            await task
    asyncio.run(run())
    assert state.invalid is (code == 401)
    assert state.details["quota"]["remaining"] == 9
    # A later successful check supersedes the earlier paid 401.
    ident = accounts.bind()["elevenlabs"]
    monkeypatch.setattr(server, "_subscription", lambda auth: dict(quota=dict(remaining=50, limit=50)))
    server._check_account(ident, False, None, force=True)
    assert not state.invalid and state.details["quota"]["remaining"] == 50


@pytest.mark.parametrize("delete", [False, True])
def test_account_change_while_translation_and_other_jobs_wait(accounts, delete, tmp_path, monkeypatch):
    """Hold translation in flight and the other workers in their queue. No paid call may move to the host."""
    import threading
    setup_data(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "fill_run", None)
    monkeypatch.setattr(server, "_issued_media_names", set())
    monkeypatch.setattr(server, "AI_IMAGES_RESIZED_DIR", str(tmp_path / "small"))
    monkeypatch.setattr(server, "SOUND_DIRS", (server.SOUNDS_DIR,))
    monkeypatch.setattr(server, "IMAGE_DIRS", (server.IMAGES_DIR,))
    translating, release = threading.Event(), threading.Event()
    real_run = server._job_run
    requests = []

    def delayed(job_id, worker, *args):
        if worker != server._gen_sound_worker:
            assert release.wait(5)
        real_run(job_id, worker, *args)

    def fake(_transfer, req, timeout):
        data = json.loads(req.data)
        if data.get("max_tokens") == 200:
            assert req.get_header("Authorization") == "Bearer " + OR
            translating.set()
            assert release.wait(5)
            return response({"choices": [{"message": {"content": "animal call"}}]})
        if "openrouter" in req.full_url:
            requests.append(("image", req.get_header("Authorization")))
        else:
            requests.append((data["text"], req.get_header("Xi-api-key")))
        raise rejected(402)

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    monkeypatch.setattr(server, "_job_run", delayed)

    async def exercise():
        monkeypatch.setattr(server, "_loop", asyncio.get_running_loop())
        async with TestClient(TestServer(server.create_app())) as client:
            try:
                for route, data in [("generate/sound", {"word": "Hund", "prompt": "Rufen"}),
                                    ("generate/image", {"word": "Hund"}),
                                    ("generate/tts", {"text": "Hund"}),
                                    ("sets/s/fill-voices", {})]:
                    result = await client.post("/api/" + route, json=data)
                    assert result.status == 200
                    assert "_accounts" not in await result.text()
                assert await asyncio.to_thread(translating.wait, 5)
                for provider, ident in accounts.bind().items():
                    if delete:
                        accounts.delete(ident)
                    else:
                        accounts.activate("env-" + provider)
            finally:
                release.set()
            await asyncio.wait_for(server.fill_run["_task"], 5)
            async with asyncio.timeout(5):
                while any(not job.get("_ended") for job in server.gen_jobs.values()):
                    await asyncio.sleep(.01)
    asyncio.run(exercise())
    assert len(server.gen_jobs) == 4 and server.fill_run["status"] == "error"
    if delete:
        assert requests == []
        assert all("entfernt" in job["error"] for job in server.gen_jobs.values())
        assert "entfernt" in server.fill_run["error"]
    else:
        assert sorted(requests) == sorted([("image", "Bearer " + OR), ("animal call", EL), ("Hund", EL), ("Apfel", EL)])


@pytest.mark.parametrize("delete", [True, False])
def test_suggestion_rechecks_original_account_on_retry(accounts, tmp_path, monkeypatch, delete):
    setup_data(tmp_path, monkeypatch)
    sent = []

    def fake(_transfer, req, timeout):
        sent.append(req.get_header("Authorization"))
        if len(sent) == 1:
            if delete:
                accounts.delete(accounts.openrouter_auth().account_id)
            else:
                accounts.activate("env-openrouter")
        content = '{"word":"Apfel"}' if len(sent) == 1 else '{"word":"Affe"}'
        return response({"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            result = await client.post("/api/suggest-word", json={"letter": "A"})
            body = await result.json()
            if delete:
                assert result.status == 502 and "entfernt" in body["error"]
            else:
                assert result.status == 200 and body["word"] == "Affe"
    asyncio.run(run())
    assert sent == ["Bearer " + OR] * (1 if delete else 2)


@pytest.mark.parametrize("text", ["Taxi-Hupe...", "Maxi-Cosi…", "Ein Taxi-Fahrer...", "Xi-Gong", "Taxi-Fahrt...",
                                  "a little flag bearer carrying a red flag"])
def test_childrens_words_survive_suggestion_and_log_restart(accounts, tmp_path, monkeypatch, text):
    setup_data(tmp_path, monkeypatch)

    def fake(_transfer, req, timeout):
        suggesting = json.loads(req.data)["messages"][0]["role"] == "system"
        content = json.dumps({"word": "Affe", "sound_description": text}) if suggesting else text
        return response({"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            result = await client.post("/api/suggest-word", json={"letter": "A"})
            assert result.status == 200 and (await result.json())["sound_description"] == text
    asyncio.run(run())
    server._ai_log_entry("translate", "m", text, text)
    server._ai_log_flush(5)
    server._ai_log_load()
    assert server.ai_log[-1]["prompt"] == server.ai_log[-1]["response"] == text


def test_deleted_queued_voice_prevents_translation(accounts, tmp_path, monkeypatch):
    setup_data(tmp_path, monkeypatch)
    bound = accounts.bind()
    accounts.delete(bound["elevenlabs"])
    server.gen_jobs["queued"] = {"id": "queued"}
    monkeypatch.setattr(server, "_loop", None)
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda *a, **kw: pytest.fail("paid dispatch"))
    server._gen_sound_worker("queued", "Hund", "Bellen", 4, "hund.mp3", bound)
    assert "entfernt" in server.gen_jobs["queued"]["error"]


@pytest.mark.parametrize("after_reservation", [True, False])
def test_voice_deletion_at_dispatch_boundary(accounts, monkeypatch, after_reservation):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    paused, resume = threading.Event(), threading.Event()
    real = aiaccounts.Auth.open
    bound = accounts.bind()
    ident = bound["elevenlabs"]

    def wait():
        paused.set()
        assert resume.wait(5)

    def delayed(auth, *args, **kwargs):
        if not after_reservation:
            wait()
        return real(auth, *args, **kwargs)

    def dispatch(*args, **kwargs):
        if not after_reservation:
            pytest.fail("deleted between auth and dispatch")
        wait()
        return mp3_response()

    monkeypatch.setattr(aiaccounts.Auth, "open", delayed)
    monkeypatch.setattr("aiaccounts._Transfer._open", dispatch)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(server._tts_bytes, "Hund", {"voice_id": "v", "model": "m"}, bound=bound)
        try:
            assert paused.wait(5)
            assert accounts._inflight.get(ident, 0) == int(after_reservation)
            accounts.delete(ident)
        finally:
            resume.set()
        if after_reservation:
            assert len(future.result()) == 2000
        else:
            with pytest.raises(aiaccounts.AccountUnavailable):
                future.result()
        assert not accounts._inflight


@pytest.mark.parametrize("newer", ["paid", "test", "success"])
def test_slow_status_http_returns_current_view(accounts, monkeypatch, newer):
    import threading
    started, release, joined = threading.Event(), threading.Event(), threading.Event()
    begin = accounts.begin_check

    def observe(*args, **kwargs):
        result = begin(*args, **kwargs)
        if result and result[0].provider == "elevenlabs" and not result[2]:
            joined.set()
        return result

    monkeypatch.setattr(accounts, "begin_check", observe)

    def fake(_transfer, req, timeout):
        if req.full_url.endswith("/key"):
            return response({"data": {}})
        if req.full_url.endswith("/subscription"):
            if not started.is_set():
                started.set()
                assert release.wait(5)
                return response({"character_count": 1, "character_limit": 10})
            if newer == "success":
                return response({"character_count": 3, "character_limit": 40})
            raise rejected(401)
        raise rejected(402)

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            path = "/api/integrations/status"
            slow = asyncio.ensure_future(client.get(path))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                if newer == "paid":
                    with pytest.raises(urllib.error.HTTPError):
                        server._tts_bytes("Test", {"voice_id": "v", "model": "m"})
                else:
                    other = asyncio.ensure_future(client.get(path))
                    assert await asyncio.to_thread(joined.wait, 3)
            finally:
                release.set()
            result = (await (await slow).json())["elevenlabs"]
            assert result["characters_remaining"] == 9
            if newer != "paid":
                assert result == (await (await other).json())["elevenlabs"]
                later = (await (await client.get(path)).json())["elevenlabs"]
                if newer == "success":
                    assert later["characters_remaining"] == 37
                else:
                    assert later["status"] == "error" and "characters_remaining" not in later
    asyncio.run(run())


def test_response_in_flight_defers_purge_and_keeps_original_key(accounts, monkeypatch):
    auth = accounts.openrouter_auth()
    ident = auth.account_id
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda *a, **kw: io.BytesIO(OR.encode()))
    with auth.open(urllib.request.Request("https://example.invalid", data=b"{}"), timeout=1) as stream:
        accounts.delete(ident)
        future = aiaccounts.time.time() + aiaccounts.RETENTION + 1
        monkeypatch.setattr(aiaccounts.time, "time", lambda: future)
        accounts.purge()
        assert accounts.snapshot().contains(OR)
        body = stream.read()
    accounts.purge()
    assert not accounts.snapshot().contains(OR)
    with pytest.raises(ValueError):
        auth.checked(body)


@pytest.mark.parametrize("bad", ["dev", "x", "MTIz", "bad!"])
def test_bad_master_preserves_history_and_unlocks_on_restart(accounts, tmp_path, monkeypatch, bad):
    before = accounts.path.read_bytes()
    locked = aiaccounts.Accounts(tmp_path, server._settings_write_lock, dict(ENV, FUNKEYKID_VAULT_KEY=bad))
    locked.load()
    assert locked.locked and locked.path.read_bytes() == before
    monkeypatch.setattr(server, "ai_accounts", locked)
    monkeypatch.setattr(server, "ai_log", [])
    path = Path(server.AI_LOG_PATH)
    entry = {"timestamp": 1, "status": "ok", "prompt": "Taxi-Hupe...", "response": "Maxi-Cosi…"}
    path.write_text(json.dumps(entry) + "\n")
    original = path.read_bytes()
    server._ai_log_load()
    assert path.read_bytes() == original and server.ai_log[0]["prompt"] == entry["prompt"]
    assert server.ai_log[0]["response"] == entry["response"]
    restored = aiaccounts.Accounts(tmp_path, server._settings_write_lock, ENV)
    restored.load()
    assert not restored.locked and restored.openrouter_auth().key == OR
    assert restored.path.read_bytes() == before


@pytest.mark.parametrize("delete", [False, True])
def test_status_publishes_new_selection_during_check(accounts, monkeypatch, delete):
    import threading
    started, release = threading.Event(), threading.Event()
    first = accounts.elevenlabs_auth()

    def fake(_transfer, req, timeout):
        if req.full_url.endswith("/key"):
            return response({"data": {}})
        if req.get_header("Xi-api-key") != EL:
            raise rejected(401)
        started.set()
        assert release.wait(5)
        return response({"character_count": 10, "character_limit": 100000})

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            path = "/api/integrations/status"
            slow = asyncio.ensure_future(client.get(path))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                if delete:
                    accounts.delete(first.account_id)
                else:
                    accounts.activate("env-elevenlabs")
                newer = (await (await client.get(path)).json())["elevenlabs"]
                assert newer["status"] == "error"
            finally:
                release.set()
            assert (await (await slow).json())["elevenlabs"] == newer
    asyncio.run(run())
    assert accounts.elevenlabs_auth().state.invalid and not first.state.invalid


@pytest.mark.parametrize("when", ["cached", "translating", "no-router"])
def test_sound_rechecks_translator_at_both_boundaries(accounts, tmp_path, monkeypatch, when):
    setup_data(tmp_path, monkeypatch)
    bound = accounts.bind()
    calls = []
    if when == "cached":
        server._en_cache["sound", "Bellen"] = "barking"
        accounts.delete(bound["openrouter"])
    elif when == "no-router":
        bound["openrouter"] = None

    def fake(_transfer, req, timeout):
        if "openrouter" in req.full_url:
            calls.append("translate")
            accounts.delete(bound["openrouter"])
            return response({"choices": [{"message": {"content": "barking"}}]})
        calls.append(json.loads(req.data)["text"])
        return mp3_response()

    monkeypatch.setattr(server, "_loop", None)
    monkeypatch.setattr(server, "_store_generated_sound", lambda *a: False)
    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    job = server.gen_jobs["j"] = {"id": "j"}
    server._gen_sound_worker("j", "Hund", "Bellen", 4, "hund.mp3", bound)
    if when == "no-router":
        assert calls == ["Bellen"] and job["status"] == "done"
    else:
        assert calls == (["translate"] if when == "translating" else [])
        assert job["error_kind"] == "account_gone"


@pytest.mark.parametrize("field,limit", [("name", 80), ("description", 140)])
def test_voice_limit_cannot_publish_or_store_partial_key(accounts, tmp_path, monkeypatch, field, limit):
    setup_data(tmp_path, monkeypatch)
    secret = "sk_" + "0123456789abcdef" * 3
    accounts.add("elevenlabs", "Other", secret)
    before = Path(server.SETTINGS_PATH).read_bytes()
    text = "a" * (limit - len(secret) + 1) + secret
    row = {"voice_id": "voice1234", field: text}
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda *a, **k: response({"voices": [row]}))

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            voices = await client.get("/api/voices")
            assert voices.status == 500 and (await voices.json()) == {"error": server._PROTECTED}
            selected = await client.patch("/api/voice-languages/de", json={"voice_id": "voice1234", "voice_name": text, **server._voice_binding(accounts.elevenlabs_auth())})
            assert selected.status == 500 and (await selected.json()) == {"error": server._PROTECTED}
    asyncio.run(run())
    assert Path(server.SETTINGS_PATH).read_bytes() == before and not server._voice_list_cache


def test_persistence_and_mqtt_reject_known_secrets(accounts, tmp_path, monkeypatch, caplog, capsys):
    from types import SimpleNamespace
    setup_data(tmp_path, monkeypatch)
    original = Path(server.SETTINGS_PATH).read_bytes()
    folder = Path(server.set_backups.folder)
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    server.settings["sets"]["s"]["name"] = EL
    with pytest.raises(aiaccounts.ProtectedData):
        server.save_settings()
    assert not server._keep_sets("day")
    assert original == Path(server.SETTINGS_PATH).read_bytes()
    assert before == {p.name: p.read_bytes() for p in folder.iterdir()}

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            for path in ("/api/settings", "/api/sets/s/export"):
                result = await client.get(path)
                assert result.status == 500 and (await result.json()) == {"error": server._PROTECTED}
    asyncio.run(run())

    calls = []
    display = server.Display({}, check_output=accounts.check_output)
    display._prefix = "test"
    display._mqtt_client = SimpleNamespace(publish=lambda *a, **k: calls.append(a))
    display._mqtt_connected = True
    display._mqtt_publish("display", {"word": OR})
    assert not calls and OR not in caplog.text and EL not in caplog.text
    assert all(OR not in data and EL not in data for data in capsys.readouterr())


def test_new_secret_blocks_cached_routes_sse_and_history(accounts, tmp_path, monkeypatch, caplog, capsys):
    setup_data(tmp_path, monkeypatch)
    secret = "1bcda876" * 4
    voice_calls = []

    def fake(_transfer, req, timeout):
        if req.full_url.endswith("/key"):
            return response({"data": {"usage": 3}})
        if req.full_url.endswith("/subscription"):
            return response({"character_count": 5, "character_limit": 50})
        assert "voices?" in req.full_url
        voice_calls.append(req.full_url)
        return response({"voices": [{"voice_id": "voice1234", "name": secret}]})

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    outputs = []

    async def run():
        app = server.create_app()
        monkeypatch.setattr(server, "_loop", asyncio.get_running_loop())
        async with TestClient(TestServer(app)) as client:
            # Populate both caches before the value is a credential.
            assert secret in await (await client.get("/api/voices")).text()
            server._ai_log_entry("translate", "m", "ok", secret)
            assert server._ai_log_flush(5)
            assert secret in Path(server.AI_LOG_PATH).read_text()
            server.settings["sets"]["s"]["letters"]["A"]["entries"][0]["word"] = "Affe"
            server.gen_jobs["cached"] = {"id": "cached", "status": "done", "word": secret}
            async with client.get("/api/events") as stream:
                # The event enters the queue before the secret is registered.
                server._sse_put("event: cached\ndata: " + json.dumps({"value": secret}) + "\n\n")
                accounts.add("elevenlabs", "New", secret)
                assert server.ai_log[-1]["response"] == ""
                assert server._ai_log_flush(5)
                outputs.extend([data async for data in all_gets(client, app, ("/api/jobs", "/api/voices"))])
                server.sse_broadcast("finished", {})
                data = await asyncio.wait_for(stream.content.readuntil(b"event: finished\n"), 5)
                assert b"event: error" in data and b'"status": 500' in data
                outputs.append(data)
    asyncio.run(run())
    assert len(voice_calls) == 1
    outputs.extend([Path(server.AI_LOG_PATH).read_bytes(), json.dumps(server._ai_log_saved).encode()])
    outputs.extend(data.encode() for data in (*capsys.readouterr(), caplog.text))
    assert all(secret.encode() not in data for data in outputs)


def test_log_writer_rechecks_stale_queue_item(accounts, monkeypatch):
    path = Path(server.AI_LOG_PATH)
    path.write_bytes(b'{"timestamp":1}\n')
    monkeypatch.setattr(server, "ai_log", [])
    server._ai_log_load()
    before = path.read_bytes()
    server._ai_log_persist({"timestamp": 2, "response": OR})
    assert path.read_bytes() == before and OR not in str(server._ai_log_saved)


@pytest.mark.parametrize("data", [
    {"choices": [{"message": {"content": '{"word":'}}]},
    {"choices": [{"message": {"content": '{"word":"   "}'}}]},
    {"choices": [{"message": {"content": ""}}]},
    {"choices": [{"message": {"content": "   \t\n"}}]},
    {"error": {"message": EL}}, {"choices": []}, {"choices": [None]},
    {"choices": [{"message": None}]}, {"choices": [{"message": {"content": None}}]},
    {"choices": [{"error": {"message": OR}, "message": {"content": "text"}}]},
    {"error": {"code": 402}, "choices": [{"message": {"content": "text"}}]},
])
def test_bad_generation_envelope_is_charged_once_and_never_retried(accounts, tmp_path, monkeypatch, data):
    setup_data(tmp_path, monkeypatch)
    calls, charges = [], []
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout: calls.append(req) or
                        response({**data, "usage": {"cost": .012}}))
    monkeypatch.setattr(server, "_cost_record", lambda *a, **k: charges.append((a, k)))

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            result = await client.post("/api/suggest-word", json={"letter": "A"})
            assert result.status == 502 and (await result.json())["error_kind"] == "invalid_response"
            assert EL not in await result.text() and OR not in await result.text()
            snap = await (await client.get("/api/ai-accounts")).json()
            error = snap["ready"]["suggest"]["last_error"]
            assert error["kind"] == "invalid_response" and error["at"] > 0
    asyncio.run(run())
    assert len(calls) == 1 and charges == [(("openrouter", "suggest"), {"usd": .012})]
    assert server.ai_log[-1]["cost_usd"] == .012 and server.ai_log[-1]["error_kind"] == "invalid_response"


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("unlimited", [False, True])
def test_openrouter_week_crosses_month_boundary(accounts, monkeypatch, legacy, unlimited):
    # Tue 2026-12-01 includes Monday's spend in this week alone.
    data = {"usage": 10, "usage_daily": 1, "usage_weekly": 3, "usage_monthly": 1,
            "byok_usage_weekly": 4, "byok_usage_monthly": 0,
            "limit": None if unlimited else 100, "limit_reset": None if unlimited else "monthly",
            "limit_remaining": None if unlimited else 99}
    paths = []

    def fake(_transfer, req, timeout):
        if not req.full_url.endswith("/key"):
            return response({"character_count": 1, "character_limit": 5})
        paths.append(req.selector)
        if legacy and len(paths) == 1:
            raise rejected(404)
        return response({"data": data})

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    result = json.loads(asyncio.run(server.api_integrations_status(None)).body)["openrouter"]
    assert paths == ["/api/v1/key"] + (["/api/v1/auth/key"] if legacy else [])
    assert result["status"] == "ok" and (result["week"], result["month"]) == (3, 1)
    assert result["credits_remaining"] == data["limit_remaining"]
    assert result["credits_used"] == (None if unlimited else 1)


def test_openrouter_displays_reported_balance_even_when_byok_disagrees(accounts, monkeypatch):
    state = accounts.openrouter_auth().state
    accounts.refused(accounts.openrouter_auth(), "image", aiaccounts.Failure.PAYMENT, 402)
    data = {"usage": 100, "usage_monthly": 10, "byok_usage": 150, "byok_usage_monthly": 90,
            "include_byok_in_limit": True, "limit": 100, "limit_reset": "monthly", "limit_remaining": 99}
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout:
                        response({"data": data} if req.full_url.endswith("/key") else
                                 {"character_count": 1, "character_limit": 5}))
    result = json.loads(asyncio.run(server.api_integrations_status(None)).body)["openrouter"]
    assert not state.invalid and result["status"] == "ok"
    assert result["credits_used"] == 1 and state.details["limit"]["remaining"] == result["credits_remaining"] == 99


@pytest.mark.parametrize("data", [
    {"usage": "bad", "limit": 100}, {"usage": -1}, {"usage": False}, {"usage": None},
    {"limit_remaining": -1}, {"limit": 10, "limit_remaining": 10.001}, {"limit": -2},
    {"usage_weekly": True}, {"limit_reset": "hourly"}, {"byok_usage": float("inf")},
    {"total_credits": "bad"}, {"total_usage": float("nan")},
])
def test_bad_accounting_never_restores_health(accounts, monkeypatch, data):
    state = accounts.openrouter_auth().state
    accounts.refused(accounts.openrouter_auth(), "image", aiaccounts.Failure.KEY_INVALID, 401)
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout:
                        response({"data": data} if req.full_url.endswith("/key") else
                                 {"character_count": 1, "character_limit": 5}))
    result = json.loads(asyncio.run(server.api_integrations_status(None)).body)["openrouter"]
    assert state.invalid and result["status"] == "error"
    assert "unlesbare" in result["error"] and state.measured_at is None


@pytest.mark.parametrize("router,voice", [
    ({"data": None}, {"error": {"message": EL}}), ({"data": []}, {}),
    ({"error": {}, "data": {"usage": 3}}, {"error": {}, "character_count": 1, "character_limit": 3}),
    ({"data": {"error": {}, "usage": 3}}, {"character_count": 10}),
])
def test_invalid_health_envelopes_cannot_revive_denied_accounts(accounts, monkeypatch, router, voice):
    auths = (accounts.openrouter_auth(), accounts.elevenlabs_auth())
    for auth in auths:
        accounts.refused(auth, "tts" if auth.provider == "elevenlabs" else "image", aiaccounts.Failure.KEY_INVALID, 401)
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout:
                        response(router if req.full_url.endswith("/key") else voice))
    result = json.loads(asyncio.run(server.api_integrations_status(None)).body)
    assert all(v["status"] == "error" and "unlesbare" in v["error"] for v in result.values())
    assert all(auth.state.invalid for auth in auths)


@pytest.mark.parametrize("route,body", [
    ("/api/voices", None), ("/api/voices/test", {"lang": "de"}), ("/api/suggest-word", {"letter": "A"}),
])
def test_error_body_is_read_and_closed_off_loop_during_reservation(accounts, tmp_path, monkeypatch, route, body):
    import threading
    setup_data(tmp_path, monkeypatch)
    events = []
    loop_thread = threading.get_ident()

    class ErrorStream(io.BytesIO):
        def read(self, n=-1):
            events.append(("read", threading.get_ident() != loop_thread, bool(accounts._inflight), n))
            return super().read(n)

        def close(self):
            if not self.closed:
                events.append(("close", threading.get_ident() != loop_thread, bool(accounts._inflight)))
            super().close()

    def fake(_transfer, req, timeout):
        data = {"detail": {"status": "missing_permissions", "message": EL}}
        raise urllib.error.HTTPError("u", 401, OR, {}, ErrorStream(json.dumps(data).encode()))

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            result = await (client.get(route) if body is None else client.post(route, json=body))
            assert result.status == 502 and (await result.json())["error_code"] == 401
            assert EL not in await result.text() and OR not in await result.text()
            if body is None:
                assert "Voices: Read" in await result.text()
    asyncio.run(run())
    assert events == [("read", True, True, 4096), ("close", True, True)] and not accounts._inflight


@pytest.mark.parametrize("phase", ["connect", "body", "error"])
def test_total_deadline_releases_reservation_even_for_stalled_transport(accounts, monkeypatch, phase):
    import threading
    import time
    started, release, closed = threading.Event(), threading.Event(), threading.Event()

    def stall():
        started.set()
        release.wait(5)

    class Stream(io.BytesIO):
        def read(self, n=-1):
            if phase != "connect":
                stall()
            return super().read(n)

        def close(self):
            super().close()
            closed.set()

    def fake(_transfer, req, timeout):
        if phase == "connect":
            stall()
        if phase == "error":
            raise urllib.error.HTTPError("u", 400, "", {}, Stream(b"{}"))
        return Stream(b"reply")

    monkeypatch.setattr("aiaccounts._Transfer._open", fake)
    auth = accounts.elevenlabs_auth()
    start = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            with auth.open(urllib.request.Request("https://example.invalid"), timeout=.15) as stream:
                stream.read()
        assert started.is_set() and not accounts._inflight and time.monotonic() - start < 2
    finally:
        release.set()
    assert closed.wait(2)


def test_provider_read_limit_is_enforced_before_output(accounts, monkeypatch):
    sizes = []

    class TooLarge(io.BytesIO):
        def read(self, size=-1):
            sizes.append(size)
            return super().read(size)

    reply = TooLarge(b"a" * 10000)
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout: reply)
    with pytest.raises(ValueError):
        with accounts.openrouter_auth().open(urllib.request.Request("https://example.invalid"), timeout=2, limit=100) as stream:
            stream.read()
    assert sizes == [101] and reply.closed and not accounts._inflight


def test_secret_learned_during_export_blocks_compressed_manifest(accounts, tmp_path, monkeypatch):
    setup_data(tmp_path, monkeypatch)
    secret = "fe435cda" * 4
    server.settings["sets"]["s"]["name"] = secret
    build = server.setbundle.build_zip
    completed = []

    def learn_after_check(*args):
        body = build(*args)
        if not completed:
            assert secret.encode() not in body
            accounts.add("elevenlabs", "Other", secret)
            completed.append(True)
        return body

    monkeypatch.setattr(server.setbundle, "build_zip", learn_after_check)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            result = await client.get("/api/sets/s/export")
            assert result.status == 500 and await result.json() == {"error": server._PROTECTED}
    asyncio.run(run())
    assert completed


def test_http_200_audio_error_is_never_saved(accounts, tmp_path, monkeypatch):
    setup_data(tmp_path, monkeypatch)
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda *a, **k: response({"error": {"message": "x" * 2000}}))
    with pytest.raises(ValueError) as failed:
        server._tts_bytes("Test", {"voice_id": "voice1234", "model": "m"})
    assert server._provider_error("elevenlabs", failed.value)[2] == server.Failure.INVALID_RESPONSE


def test_version_response_does_not_wait_for_settings_io(accounts):
    import threading
    held, release = threading.Event(), threading.Event()

    def hold():
        with server._settings_write_lock:
            held.set()
            release.wait(5)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            thread = threading.Thread(target=hold)
            thread.start()
            try:
                assert held.wait(2)
                result = await client.get("/api/version")
                assert result.status == 200 and thread.is_alive()
            finally:
                release.set()
                thread.join()
    asyncio.run(run())


def test_voice_metadata_checked_before_replacement(accounts, tmp_path, monkeypatch):
    setup_data(tmp_path, monkeypatch)
    meta = Path(server._voice_meta_path())
    profile = {"model": "m", "voice_id": "voice1234"}
    server._voice_meta_record("one.mp3", profile)
    before = meta.read_bytes()
    server._voice_meta_record("two.mp3", dict(profile, voice_id=EL))
    assert meta.read_bytes() == before and "two.mp3" not in server._voice_meta()


def test_voice_test_rechecks_output_after_worker_returns(accounts, tmp_path, monkeypatch):
    setup_data(tmp_path, monkeypatch)
    secret = "43defbac" * 4
    audio = b"a" * 2000 + secret.encode()

    def make(*a, **k):
        accounts.check_output(audio)
        accounts.add("elevenlabs", "Other", secret)
        return audio

    monkeypatch.setattr(server, "_tts_bytes", make)
    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            response = await client.post("/api/voices/test", json={"lang": "de"})
            assert response.status >= 500 and secret not in await response.text()
    asyncio.run(run())
    assert [p.name for p in Path(server._voice_test_dir()).iterdir()] == ["test.mp3"]


def test_changed_snapshot_between_check_and_commit(accounts, tmp_path, monkeypatch):
    secret = "43defbac" * 4
    path = tmp_path / "voice.mp3"
    path.write_bytes(b"old")
    check = aiaccounts.SecretSnapshot.check

    def add_after_check(snapshot, *parts):
        check(snapshot, *parts)
        accounts.add("elevenlabs", "Other", secret)

    monkeypatch.setattr(aiaccounts.SecretSnapshot, "check", add_after_check)
    with pytest.raises(aiaccounts.ProtectedData):
        accounts.save_provider_file(path, b"x" * 2000 + secret.encode())
    assert path.read_bytes() == b"old"


def test_initial_sse_rechecked_after_prepare(accounts, monkeypatch):
    secret = "43defbac" * 4
    monkeypatch.setattr(server, "_keyboard_status", lambda: {"device_name": secret})
    prepare = server.web.StreamResponse.prepare

    async def register_during_prepare(stream, request):
        result = await prepare(stream, request)
        if stream.content_type == "text/event-stream" and not accounts.contains_secret(secret):
            accounts.add("elevenlabs", "Other", secret)
        return result

    monkeypatch.setattr(server.web.StreamResponse, "prepare", register_during_prepare)
    async def run():
        async with TestClient(TestServer(server.create_app())) as client, client.get("/api/events") as stream:
            first = await asyncio.wait_for(stream.content.readuntil(b"\n\n"), 3)
            assert b"event: error" in first and secret.encode() not in first
    asyncio.run(run())


class FakeSocket:
    """Exercise http.client request framing and HTTPResponse with no network."""

    def __init__(self, reply):
        import threading
        self.reply = io.BytesIO(reply)
        self.sent = []
        self.closed = threading.Event()

    def sendall(self, data):
        self.sent.append(data)

    def makefile(self, mode):
        return self.reply

    def close(self):
        self.closed.set()


def offline_connection(monkeypatch, response_bytes):
    sockets = []

    def connect(connection):
        connection.sock = FakeSocket(response_bytes)
        sockets.append(connection.sock)

    monkeypatch.setattr(aiaccounts._ProviderConnection, "connect", connect)
    return sockets


def audio_reply(data, media="audio/mpeg", declared=None):
    length = len(data) if declared is None else declared
    return f"HTTP/1.1 200 OK\r\nContent-Type: {media}\r\nContent-Length: {length}\r\n\r\n".encode() + data


def standalone_player(monkeypatch):
    import runpy
    import sys
    from types import SimpleNamespace
    monkeypatch.setitem(sys.modules, "evdev", SimpleNamespace())
    monkeypatch.setenv("ELEVENLABS_API_KEY", EL)
    player = runpy.run_path(str(Path(server.__file__).with_name("funkeykid.py")))
    speak = player["tts_speak"]
    played = []
    monkeypatch.setitem(speak.__globals__, "play_sound", played.append)
    return speak, played


@pytest.mark.parametrize("declared,delivered", [(8192, 2048), (0, 0), (999, 999), (2048, 2048)])
def test_complete_audio_required_by_server_and_player(accounts, tmp_path, monkeypatch, declared, delivered):
    wire = audio_reply((b"ID3" + b"x" * delivered)[:delivered], declared=declared)
    sockets = offline_connection(monkeypatch, wire)
    good = delivered == declared and delivered >= 1000
    profile = {"voice_id": "voice1234", "model": "eleven_v4"}
    if good:
        assert len(server._tts_bytes("Test", profile)) == delivered
    else:
        with pytest.raises(ValueError) as failed:
            server._tts_bytes("Test", profile)
        assert server._provider_error("elevenlabs", failed.value)[2] == server.Failure.INVALID_RESPONSE
    speak, played = standalone_player(monkeypatch)
    cache = tmp_path / "cache"
    speak("Test", {"tts": {"cache_dir": str(cache)}})
    assert bool(played) == (cache / "Test.mp3").exists() == good
    assert len(sockets) == 2 and all(b"POST " in s.sent[0] for s in sockets)
    if good:
        speak("Test", {"tts": {"cache_dir": str(cache)}})
        assert len(played) == 2 and len(sockets) == 2
        messages = []
        monkeypatch.setitem(speak.__globals__, "mqtt_log", lambda msg, level="": messages.append(msg))
        speak("a" * 4001, {"tts": {"cache_dir": str(cache)}})
        assert "höchstens 4000 Zeichen" in messages[-1] and len(sockets) == 2
        speak("a" * 4000, {"tts": {"cache_dir": str(cache)}})
        assert len(played) == 3 and len(sockets) == 3 and Path(played[-1]).is_file()


@pytest.mark.parametrize("redirect", [301, 302, 303, 307, 308])
def test_redirect_is_invalid_and_never_followed(accounts, monkeypatch, redirect):
    wire = (f"HTTP/1.1 {redirect} Redirect\r\nLocation: https://example.invalid/next\r\n"
            "Content-Length: 8192\r\n\r\n").encode() + b"x" * 8192
    sockets = offline_connection(monkeypatch, wire)
    with pytest.raises(ValueError) as error:
        with accounts.openrouter_auth().open(urllib.request.Request("https://example.invalid"), timeout=2, limit=100):
            pytest.fail("redirect reached application")
    assert server._provider_error("openrouter", error.value)[2] == server.Failure.INVALID_RESPONSE
    assert len(sockets) == 1 and sockets[0].reply.closed


@pytest.mark.parametrize("finish", ["timeout-then-delete", "delete", "timeout"])
def test_slow_connect_cannot_send_after_timeout_or_deletion(accounts, monkeypatch, finish):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    started, release = threading.Event(), threading.Event()
    sock = FakeSocket(b"")
    auth = accounts.elevenlabs_auth()

    def connect(connection):
        started.set()
        assert release.wait(5)
        connection.sock = sock

    monkeypatch.setattr(aiaccounts._ProviderConnection, "connect", connect)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(server._tts_bytes, "Hund", {"voice_id": "v", "model": "m"},
                             timeout=3 if finish == "delete" else .25)
        try:
            assert started.wait(2)
            if finish != "delete":
                with pytest.raises(TimeoutError):
                    future.result(2)
                assert not accounts._inflight
            if finish != "timeout":
                accounts.delete(auth.account_id)
        finally:
            release.set()
        if finish == "delete":
            with pytest.raises(aiaccounts.AccountUnavailable):
                future.result(2)
        assert sock.closed.wait(2) and sock.sent == [] and not accounts._inflight


@pytest.mark.parametrize("size", [65537, 65538])
def test_chunked_response_obeys_limit(accounts, monkeypatch, size):
    wire = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" +
            f"{size:x}\r\n".encode() + b"x" * size + b"\r\n0\r\n\r\n")
    offline_connection(monkeypatch, wire)
    with accounts.elevenlabs_auth().open(urllib.request.Request("https://example.invalid"), timeout=2, limit=65537) as body:
        if size == 65537:
            assert len(body.read()) == size
        else:
            with pytest.raises(ValueError):
                body.read()


@pytest.mark.parametrize("model", server.TTS_MODELS)
def test_tts_budget_before_dispatch(accounts, model, monkeypatch):
    cap = aiaccounts.TTS_CHAR_LIMIT[model]
    profile = {"model": model, "voice_id": "voice1234"}
    charges = []
    monkeypatch.setattr(server, "_cost_record", lambda *args, **kw: charges.append(kw))
    sockets = offline_connection(monkeypatch, audio_reply(b"ID3" + b"x" * 1021))
    with pytest.raises(aiaccounts.TTSInputError) as failed:
        server._tts_bytes("ä" * (cap + 1), profile)
    assert server._provider_error("elevenlabs", failed.value)[2] == server.Failure.VALIDATION
    assert not sockets and not charges
    assert len(server._tts_bytes("ä" * cap, profile)) == 1024
    assert len(sockets) == len(charges) == 1


def test_long_flash_request_never_starts_a_job(accounts, tmp_path, monkeypatch):
    setup_data(tmp_path, monkeypatch)
    server.settings["voice_languages"]["de"]["model"] = "eleven_flash_v2_5"
    text = "a" * 21599
    sockets = offline_connection(monkeypatch, b"")
    charges = []
    monkeypatch.setattr(server, "_cost_record", lambda *args, **kw: charges.append(kw))

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            for route, data in [("tts", {"text": text}), ("track", {"word": "Apfel", "kind": "DE", "prompt": text})]:
                async with client.post("/api/generate/" + route, json=data) as result:
                    assert result.status == 400
                    assert "höchstens 8000 Zeichen" in (await result.json())["error"]

    asyncio.run(run())
    assert not server.gen_jobs and not sockets and not charges


@pytest.mark.parametrize("media,signature,valid", [
    ("audio/mpeg", b"ID3", True), ("audio/mpeg; charset=binary", b"\xff\xfb", True),
    ("audio/ogg", b"OggS", True), ("audio/wav", b"RIFF1234WAVE", True),
    ("application/octet-stream", b"\xff\xe3", True), ("application/octet-stream", b"<html>", False),
    ("audio/mpeg", b"<html>", False), ("audio/wav", b"RIFF1234AVI ", False),
    ("audio/mpeg", b"\xff\x00", False), ("text/html", b"ID3", False), ("", b"ID3", False),
])
def test_audio_requires_supported_header_and_signature(accounts, monkeypatch, media, signature, valid):
    data = signature + b"x" * 2000
    offline_connection(monkeypatch, audio_reply(data, media))
    profile = {"voice_id": "v", "model": "eleven_v4"}
    if valid:
        assert server._tts_bytes("Test", profile) == data
    else:
        with pytest.raises(aiaccounts.InvalidAudio):
            server._tts_bytes("Test", profile)


HTML_PAGE = audio_reply(b"<html>" + b"maintenance " * 200 + b"</html>", "text/html")


def test_html_never_becomes_a_voice_sample_or_player_cache(accounts, tmp_path, monkeypatch):
    setup_data(tmp_path, monkeypatch)
    sockets = offline_connection(monkeypatch, HTML_PAGE)
    speak, played = standalone_player(monkeypatch)
    cache = tmp_path / "cache"

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            for _ in range(2):
                result = await client.post("/api/voices/test", json={"lang": "de"})
                assert result.status == 502 and "Audiodatei" in (await result.json())["error"]
                speak("Test", {"tts": {"cache_dir": str(cache)}})

    asyncio.run(run())
    assert len(sockets) == 4 and not played and not list(cache.iterdir())
    assert [p.name for p in Path(server._voice_test_dir()).iterdir()] == ["test.mp3"]


@pytest.mark.parametrize("ffmpeg_rejects", [False, True])
def test_invalid_audio_is_billed_but_never_published_or_applied(accounts, tmp_path, monkeypatch, ffmpeg_rejects):
    setup_data(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "fill_run", None)
    monkeypatch.setattr(server, "_issued_media_names", set())
    monkeypatch.setattr(server, "SOUND_DIRS", (server.SOUNDS_DIR,))
    monkeypatch.setattr(server, "_run_ffmpeg", lambda *a, **k: (1, b"invalid frame") if ffmpeg_rejects
                        else pytest.fail("HTML reached FFmpeg"))
    charges = []
    monkeypatch.setattr(server, "_cost_record", lambda *a, **k: charges.append(a))
    sockets = offline_connection(monkeypatch, audio_reply(b"ID3" + b"x" * 2000) if ffmpeg_rejects else HTML_PAGE)
    server.settings["voice_languages"]["de"]["approved"] = server._voice_profile("de")
    entries = server.settings["sets"]["s"]["letters"]["A"]["entries"]
    entries[:] = [dict(entries[0], id=f"test000{i}", word=word, tracks={"DE": {"file": "a.mp3"}})
                  for i, word in enumerate(("Apfel", "Affe", "Ampel", "Auto"))]
    before = server._fill_items("s", "DE", "redo")
    assert len(before) == 4

    async def run():
        monkeypatch.setattr(server, "_loop", asyncio.get_running_loop())
        async with TestClient(TestServer(server.create_app())) as client:
            result = await client.post("/api/generate/tts", json={"text": "Test"})
            job = server.gen_jobs[(await result.json())["job_id"]]
            async with asyncio.timeout(5):
                while job["status"] in ("queued", "generating"):
                    await asyncio.sleep(.01)
            assert job["status"] == "error"
            result = await client.post("/api/sets/s/fill-voices", json={"mode": "redo"})
            assert result.status == 200
            await asyncio.wait_for(server.fill_run["_task"], 5)

    asyncio.run(run())
    assert server.fill_run["done"] == 0 and server.fill_run["failed"] == server.FILL_MAX_FAILS_IN_ROW
    assert len(charges) == len(sockets) == len(server.gen_jobs) == 1 + server.fill_run["failed"]
    assert all(j["error_kind"] == "invalid_response" and "Audiodatei" in j["error"] for j in server.gen_jobs.values())
    assert server._fill_items("s", "DE", "redo") == before and not server._voice_meta()
    assert all(e["tracks"]["DE"]["file"] == "a.mp3" for e in entries)
    assert [p.name for p in Path(server.SOUNDS_DIR).iterdir()] == ["a.mp3"]
    assert not list(Path(server.AI_SOUNDS_DIR).iterdir()) and not list((tmp_path / ".staging").glob("*"))


def test_unsupported_generation_names_are_refused_before_dispatch(accounts, tmp_path, monkeypatch):
    setup_data(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "_issued_media_names", set())
    monkeypatch.setattr(server, "_job_start", lambda *args: pytest.fail("unexpected job"))

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            for route, data in [
                ("tts", {"text": "Anna", "filename": "anna.m4a"}),
                ("sound", {"word": "Hund", "filename": "hund.ogg"}),
                ("track", {"word": "Hund", "kind": "FX", "filename": "hund.wav"}),
                ("track", {"word": "Anna", "kind": "DE", "filename": "anna.aac"}),
                ("image", {"word": "Affe", "filename": "affe.webp"}),
            ]:
                result = await client.post("/api/generate/" + route, json=data)
                assert result.status == 400 and "Dateinamen" in (await result.json())["error"]

    asyncio.run(run())
    assert not server.gen_jobs and not server._issued_media_names
    assert server._claim_generation_name("Wort", "x", "sound") == "Wort.mp3"


@pytest.mark.parametrize("model", server.TTS_MODELS)
def test_over_budget_track_keeps_requested_name_free(accounts, tmp_path, monkeypatch, model):
    setup_data(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "_issued_media_names", set())
    monkeypatch.setattr(server, "_job_start", lambda *args: True)
    server.settings["voice_languages"]["de"]["model"] = model
    data = {"word": "Anna", "kind": "DE", "filename": "anna.mp3"}

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            path = "/api/generate/track"
            result = await client.post(path, json=dict(data, prompt="a" * (aiaccounts.TTS_CHAR_LIMIT[model] + 1)))
            assert result.status == 400 and not server.gen_jobs and not server._issued_media_names
            result = await client.post(path, json=data)
            assert result.status == 200 and (await result.json())["filename"] == "anna.mp3"

    asyncio.run(run())


@pytest.mark.parametrize("size", [213, 214, 250, 251])
def test_long_standalone_names_are_cached_once(size, tmp_path, monkeypatch):
    speak, played = standalone_player(monkeypatch)
    sockets = offline_connection(monkeypatch, audio_reply(b"ID3" + b"x" * 2000))
    text = "a" * size
    for _ in range(2):
        speak(text, {"tts": {"cache_dir": str(tmp_path)}})
    assert len(sockets) == 1 and len(played) == 2 and played[0] == played[1]
    assert list(tmp_path.iterdir()) == [Path(played[0])]


class StartupStopped(Exception):
    pass


def stop_startup(*args):
    raise StartupStopped


def seed_voice_temps(folder, target):
    import atomicwrite
    folder.mkdir(parents=True, exist_ok=True)
    keep = {target, "other.tmp", ".notes.mp3.save.tmp", ".fk-incomplete.tmp", ".other.json." + "a" * 32 + ".tmp"}
    if target == "voice_meta.json":
        keep.update({".voice_meta.json.bak.tmp", ".voice_meta.json.work-in-progress.tmp"})
        keep.add(atomicwrite.tmp_prefix("other.json") + "b" * 16 + ".tmp")
    for name in keep | {"." + target + "." + "a" * 32 + ".tmp", atomicwrite.tmp_prefix(target) + "b" * 16 + ".tmp"}:
        (folder / name).write_bytes(b"fixture")
    return keep


def test_server_cleans_only_voice_temps_before_startup(accounts, tmp_path, monkeypatch):
    folder = tmp_path / "ai-generated"
    samples = folder / "voice-tests"
    keep = seed_voice_temps(folder, "voice_meta.json")
    keep_samples = seed_voice_temps(samples, "a" * 20 + ".mp3")
    for name in ("AI_DIR", "SOUNDS_DIR", "IMAGES_DIR", "SETTINGS_PATH"):
        monkeypatch.setattr(server, name, str(folder if name == "AI_DIR" else tmp_path / name))
    monkeypatch.setattr(server, "_purge_import_dir_at_start", lambda: None)
    monkeypatch.setattr(server, "_write_quiz_jingles", lambda: None)
    monkeypatch.setattr(accounts, "load", stop_startup)
    with pytest.raises(StartupStopped):
        server.main()
    assert {p.name for p in folder.iterdir()} == keep | {"voice-tests"}
    assert {p.name for p in samples.iterdir()} == keep_samples


@pytest.mark.parametrize("enabled", [False, True])
def test_standalone_cleans_only_cache_temps_before_workers(tmp_path, monkeypatch, enabled):
    speak, _ = standalone_player(monkeypatch)
    cache = tmp_path / "tts"
    keep = seed_voice_temps(cache, "Bär.mp3")
    if not enabled:
        keep = {p.name for p in cache.iterdir()}
    player = speak.__globals__
    monkeypatch.setitem(player, "load_config", lambda *a: {"modes": {"speak": enabled}, "tts": {"cache_dir": str(cache)}})
    monkeypatch.setitem(player, "load_language_pack", stop_startup)
    with pytest.raises(StartupStopped):
        player["main"]()
    assert {p.name for p in cache.iterdir()} == keep


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("tts", [None, False, {"cache_dir": None}])
def test_standalone_starts_without_usable_tts_cache(monkeypatch, enabled, tts):
    speak, _ = standalone_player(monkeypatch)
    player = speak.__globals__
    monkeypatch.setitem(player, "load_config", lambda *a: {"modes": {"speak": enabled}, "tts": tts})
    monkeypatch.setattr(player["atomicwrite"], "purge_audio_temps", lambda folder: pytest.fail("unexpected cleanup"))
    monkeypatch.setitem(player, "load_language_pack", stop_startup)
    with pytest.raises(StartupStopped):
        player["main"]()


@pytest.mark.parametrize("data", ["!!invalid!!", "bm90IGFuIGltYWdl"])
def test_malformed_image_is_action_error(accounts, tmp_path, monkeypatch, data):
    setup_data(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "AI_IMAGES_RESIZED_DIR", str(tmp_path / "small"))
    image = {"image_url": {"url": "data:image/png;base64," + data}}
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _transfer, req, timeout: response(
        {"choices": [{"message": {"images": [image]}}], "usage": {"cost": .10}}))
    jobs = []
    monkeypatch.setattr(server, "_job_start", lambda *args: jobs.append(args) or True)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            start = await client.post("/api/generate/image", json={"word": "Apfel"})
            assert start.status == 200
            job_id, worker, *args = jobs[0]
            await asyncio.to_thread(worker, job_id, *args)
            snap = await (await client.get("/api/ai-accounts")).json()
            error = snap["ready"]["image"]["last_error"]
            assert error["kind"] == "invalid_response" and error["at"] > 0
            assert snap["ready"]["image"]["ok"] is None
            assert snap["ready"]["suggest"]["last_error"] is None
    asyncio.run(run())
