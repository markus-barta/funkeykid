"""FUNK-152: real account routes, isolated files and a fake provider transport."""
import asyncio
import base64
import io
import json
import threading
import time
import urllib.error
from contextlib import asynccontextmanager

from aiohttp.test_utils import TestClient, TestServer
import pytest

import aiaccounts
import server

BASE = "/api/ai-accounts"
OR = "sk-or-v1-CANARY-account-135"
MGMT = "sk-or-v1-CANARY-mgmt-987"
EL = "sk_CANARY-eleven-5678"
MASTER = base64.b64encode(bytes(range(32))).decode()
HOST = {"OPENROUTER_API_KEY": "sk-or-v1-CANARY-host-567",
        "ELEVENLABS_API_KEY": "sk_CANARY-host-789"}
MASK = "CANARY-masked-preview"


class Provider:
    def __init__(self):
        self.calls = []
        self.errors = {}
        self.balance = 12.6
        self.limit = {"limit": 10, "limit_remaining": 3, "limit_reset": "monthly"}
        self.used = 10
        self.header = True
        self.pause = None

    def open(self, req):
        action = req.full_url.split("/")[-1]
        if "text-to-speech" in req.full_url:
            action = "tts"
        self.calls.append((action, dict(req.header_items()), json.loads(req.data) if req.data else None))
        if self.pause and self.pause[0] == action:
            self.pause[1].set()
            assert self.pause[2].wait(5)
        code = self.errors.get(action)
        if code == "offline":
            raise ConnectionError(OR)
        if code:
            raise urllib.error.HTTPError("", code, OR, {}, io.BytesIO(json.dumps({"error": {"message": OR + EL + MGMT}}).encode()))
        if action in ("tts", "sound-generation"):
            stream = io.BytesIO(b"ID3" + b"x" * 2048)
            stream.headers = {"Content-Type": "audio/mpeg"}
            amount = 3 if action == "tts" else 7
            self.used += amount
            if self.header:
                stream.headers["character-cost"] = str(amount)
            return stream
        result = {
            "key": {"data": dict(self.limit, usage=2, label=MASK, organization_id=OR)},
            "credits": {"data": dict(total_credits=self.balance + 2, total_usage=2, label=MASK)},
            "subscription": dict(character_limit=1000, character_count=self.used, tier="creator", xi_api_key_preview=MASK),
            "completions": {"choices": [{"message": {"content": "ok"}}], "usage": {"cost": .000023}},
        }[action]
        return io.BytesIO(json.dumps(result).encode())


@pytest.fixture
def lab(tmp_path, monkeypatch):
    provider = Provider()
    monkeypatch.setattr("aiaccounts._Transfer._open", lambda _, req, timeout: provider.open(req))
    store = aiaccounts.Accounts(tmp_path, server._settings_write_lock, dict(HOST, FUNKEYKID_VAULT_KEY=MASTER))
    store.load()
    monkeypatch.setattr(server, "ai_accounts", store)
    monkeypatch.setattr(server, "settings", {})
    monkeypatch.setattr(server, "ai_log", [])
    provider.events = []
    monkeypatch.setattr(server, "sse_broadcast", lambda *args: provider.events.append(args))
    return provider


@asynccontextmanager
async def routes():
    async with TestClient(TestServer(server.create_app())) as client:
        async def send(path="", data=None, method="POST", status=200):
            async with client.request(method, BASE + path, json=data) as response:
                payload = await response.text()
                assert response.status == status, (path, response.status, payload)
                assert response.headers["Cache-Control"] == "no-store"
                assert_clean(payload + str(response.headers))
                return json.loads(payload)
        yield send


def assert_clean(text):
    for value in (OR, MGMT, EL, MASK, MASTER, *HOST.values(), "ciphertext", "nonce", "fingerprint",
                  "xi_api_key_preview", '"key":', '"mgmt_key":'):
        assert value not in text


def add(**kw):
    return dict(dict(provider="openrouter", name="Privat", key=OR, op="create"), **kw)


def account(snapshot, provider="openrouter", i=-1):
    return snapshot["providers"][provider]["accounts"][i]


def test_lifecycle_canaries_and_revisions(lab, capsys, caplog):
    async def run():
        async with routes() as send:
            initial = await send(method="GET")
            assert initial["import_pending"] and not lab.calls
            names = dict(names={"env-openrouter": "Firma", "env-elevenlabs": "Stimmen"})
            assert not (await send("/names", names))["import_pending"]
            await send("/names", names, status=409)
            saved = await send(data=add(mgmt_key=MGMT), status=201)
            ident = saved["created"]
            path = "/" + ident
            assert lab.calls[1][1]["Authorization"] == "Bearer " + MGMT
            assert account(saved)["spendable_usd"] == 3
            assert account(saved)["balance"]["usd"] == 12.6
            assert (await send(data=add(), status=409))["error_code"] == "duplicate"
            await send(path, {"name": OR}, "PATCH", 422)
            await send(path, {"name": "firma"}, "PATCH", 409)
            await send(path, {"name": "Familie"}, "PATCH")
            await send(path + "/activate", {"rev": saved["rev"]}, status=409)
            switched = await send(path + "/activate")
            assert switched["was"] == "env-openrouter"
            await send(path, method="DELETE", status=409)
            await send("/env-openrouter", method="DELETE", status=409)
            await send(path + "/key", dict(mgmt_key=None, op="remove"), "PUT")
            changed = await send(path + "/key", dict(key=OR+"new", op="new"), "PUT")
            assert not account(changed)["identity"]["management_key"]
            await send("/env-openrouter/activate")
            trash = await send(path, method="DELETE")
            assert trash["trash"][0]["expires"] > time.time() + 6 * 86400
            restored = await send(path + "/restore")
            assert not restored["trash"] and account(restored)["name"] == "Familie"
            assert restored["audit"][0]["old"] == "Familie" and restored["audit"][0]["new"] == "Firma"
            await send(path + "/refresh")
            count = len(lab.calls)
            await send(path + "/refresh")
            assert len(lab.calls) == count
            assert all(c[2] is None for c in lab.calls)
            lab.errors["completions"] = 401
            result = await send(path + "/test", dict(op="denied"))
            assert not result["ok"] and not account(result["snapshot"])["ready"]["image"]["ok"]
    asyncio.run(run())
    server._ai_log_flush(5)
    assert_clean(str(lab.events) + str(capsys.readouterr()) + caplog.text + open(server.AI_LOG_PATH).read())
    store = server.ai_accounts
    for secret in (OR, MGMT, EL, MASTER, MASK, *HOST.values()):
        assert secret not in store.path.read_text()
    store.load()
    assert not store.locked and not server._account_snapshot()["import_pending"]
    assert store.switches()[0]["old"] == "Familie"


@pytest.mark.parametrize("error,status,kind", [(401, 422, "key_rejected"), (403, 422, "key_rejected"),
                                                (429, 502, "provider"), (503, 502, "provider"), ("offline", 502, "provider")])
def test_validation_never_saves_errors(lab, error, status, kind):
    lab.errors["key"] = error
    before = server.ai_accounts.path.read_bytes()
    async def run():
        async with routes() as send:
            assert (await send(data=add(), status=status))["error_code"] == kind
    asyncio.run(run())
    assert server.ai_accounts.path.read_bytes() == before


def test_locked_vault_host_works(lab, tmp_path, monkeypatch):
    store = aiaccounts.Accounts(tmp_path, server._settings_write_lock, HOST)
    store.load()
    monkeypatch.setattr(server, "ai_accounts", store)
    async def run():
        async with routes() as send:
            await send(data=add(), status=503)
            assert not lab.calls
            assert (await send("/env-openrouter/refresh"))["vault"]["state"] == "locked"
    asyncio.run(run())


def test_no_balance_confirmation_and_402(lab):
    lab.balance = 0
    async def run():
        async with routes() as send:
            assert (await send(data=add(), status=409))["error_code"] == "needs_confirm"
            saved = await send(data=add(accept_unready=True), status=201)
            path = "/" + saved["created"]
            assert (await send(path + "/activate", status=409))["error_code"] == "needs_confirm"
            await send(path + "/activate", {"confirm_unready": True})
            lab.errors["completions"] = 402
            result = await send(path + "/test", {"op": "once"})
            assert not result["ok"] and result["steps"][-1]["failure"] == "payment"
            assert result["snapshot"]["ready"]["image"]["ok"] is False
    asyncio.run(run())


@pytest.mark.parametrize("limit,state", [({}, "unknown"), ({"limit": None}, "unlimited"),
                                          ({"limit": 0}, "limited"), ({"limit": 10, "limit_remaining": 3}, "limited")])
def test_limits_unknown_balance_and_op_replay(lab, limit, state):
    lab.limit = limit
    lab.errors["credits"] = 403
    assert server._openrouter_view(limit)["limit_state"] == state
    async def run():
        async with routes() as send:
            async def test():
                return await send("/env-openrouter/test", {"op": "one"})
            first, second = await asyncio.gather(test(), test())
            assert first == second == await test()
            assert first["ok"] and first["cost"]["amount"] == .000023
            a = account(first["snapshot"])
            assert a["limit"]["state"] == state and a["balance"]["usd"] is None
            if limit.get("limit_remaining"):
                assert a["ready"]["image"]["upper"] and a["ready"]["image"]["ok"] is None
            await send("/env-openrouter/test", {"op": "two"}, status=429)
    asyncio.run(run())
    assert [c[0] for c in lab.calls] == ["key", "credits", "completions"]
    assert lab.calls[-1][2]["max_tokens"] == 16 and lab.calls[-1][2]["model"] == server.TRANSLATE_MODEL
    assert not server._costs["days"]


@pytest.mark.parametrize("header", [True, False])
def test_elevenlabs_voice_and_sound(lab, header):
    lab.header = header
    async def run():
        async with routes() as send:
            result = await send("/env-elevenlabs/test", {"op": "audio"})
            assert result["ok"] and result["cost"]["amount"] == 10
            assert result["cost"]["basis"] == ("provider" if header else "counter")
    asyncio.run(run())
    assert lab.calls[1][2]["text"] == "Hallo." and lab.calls[2][2]["duration_seconds"] == .5
    assert not server._costs["days"]


def test_deleted_during_test_stops_before_sound(lab):
    lab.pause = ("tts", threading.Event(), threading.Event())
    async def run():
        async with routes() as send:
            saved = await send(data=add(provider="elevenlabs", key=EL), status=201)
            path = "/" + saved["created"]
            task = asyncio.create_task(send(path + "/test", {"op": "audio"}, status=409))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            await send(path, method="DELETE")
            lab.pause[2].set()
            assert (await task)["error_code"] == "account_gone"
            await send(path + "/restore")
            await send(path + "/test", {"op": "audio"}, status=409)
            assert [c[0] for c in lab.calls].count("tts") == 1
    asyncio.run(run())
    assert "sound-generation" not in [c[0] for c in lab.calls]


@pytest.mark.parametrize("balance,images", [(0.99, 0), (1, 1), (1.14, 2), (25, 21)])
def test_ledger_sample_and_word_limit(lab, balance, images):
    lab.balance = balance
    server._costs["days"][server._cost_day()] = {
        "openrouter": {"image": dict(n=21, usd=2.886448), "suggest": dict(n=3, usd=.005709),
                       "translate": dict(n=28, usd=.001206)},
        "elevenlabs": {"tts": dict(n=125, units=356), "sfx": dict(n=22, units=968, units_n=22)}}
    lab.used = 900
    async def run():
        async with routes() as send:
            await send("/env-openrouter/refresh")
            snap = await send("/env-elevenlabs/refresh")
            assert snap["ready"]["image"]["reach"] == images
            assert snap["reach"]["items"][0]["sample"] == 21
            assert snap["reach"]["bundle"]["n"] == min(images, 2)
    asyncio.run(run())


def test_voice_plan_denial_still_checks_sound_and_charges_only_sound(lab):
    lab.errors["tts"] = 402
    async def run():
        async with routes() as send:
            result = await send("/env-elevenlabs/test", {"op": "partial"})
            assert not result["ok"] and result["cost"]["amount"] == 7
            a = account(result["snapshot"], "elevenlabs")
            assert a["ready"]["tts"]["ok"] is False and a["ready"]["sfx"]["ok"] is True
            assert a["quota"]["remaining"] == 983
            assert server.ai_log[-1]["account_id"] == a["id"]
    asyncio.run(run())


def test_paid_cost_can_cross_picture_threshold(lab):
    lab.balance = 1
    async def run():
        async with routes() as send:
            result = await send("/env-openrouter/test", {"op": "last"})
            assert result["ok"]
            snap = result["snapshot"]
            assert snap["ready"]["image"]["ok"] is False and snap["ready"]["suggest"]["ok"] is True
            assert snap["reach"]["items"][0]["basis"] == "list"
            assert snap["reach"]["items"][0]["sample"] == 0
            assert server.ai_log[-1]["account_id"] == "env-openrouter"
    asyncio.run(run())


def test_slow_save_cannot_win_over_two_switches(lab):
    async def run():
        async with routes() as send:
            snap = await send(data=add(), status=201)
            lab.pause = ("credits", threading.Event(), threading.Event())
            slow = asyncio.create_task(send(data=add(name="Andere", key=OR+"extra", op="slow", rev=snap["rev"]), status=409))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            await send("/" + snap["created"] + "/activate")
            final = await send("/env-openrouter/activate")
            lab.pause[2].set()
            assert (await slow)["error_code"] == "stale"
            assert (await send(method="GET"))["rev"] == final["rev"]
            assert len(final["providers"]["openrouter"]["accounts"]) == 2
            assert len(final["audit"]) == 2
    asyncio.run(run())


def test_legacy_log_fallback_and_set_voice_count(lab):
    server.ai_log.append(dict(action="image", cost_usd=.23))
    server.settings.update(active_set="s", sets={"s": {"track_order": [
        {"kind": "DE", "enabled": True}, {"kind": "EN", "enabled": True}]}})
    snap = server._account_snapshot()
    item = snap["reach"]["items"][0]
    assert (item["basis"], item["unit"], item["sample"]) == ("log", .23, 1)
    assert snap["reach"]["bundle"]["voices"] == 2
    assert snap["reach"]["bundle"]["credits"] == 72
