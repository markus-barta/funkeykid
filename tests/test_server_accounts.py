"""FUNK-152: real account routes, isolated files and a fake provider transport."""
import asyncio
import base64
import io
import json
import threading
import time
import urllib.error
from contextlib import asynccontextmanager
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer
import pytest

import aiaccounts
import server

BASE = "/api/ai-accounts"
OR = "sk-or-v1-CANARY-account-135"
MGMT = "sk-or-v1-CANARY-mgmt-987"
REPLACEMENT = "sk-or-v1-CANARY-proposed-456"
EL = "sk_CANARY-eleven-5678"
MASTER = base64.b64encode(bytes(range(32))).decode()
HOST = {"OPENROUTER_API_KEY": "sk-or-v1-CANARY-host-567",
        "ELEVENLABS_API_KEY": "sk_CANARY-host-789"}
MASK = "CANARY-masked-preview"


class Provider:
    def __init__(self):
        self.calls = []
        self.errors = {}
        self.grants = {}
        self.subscription = {}
        self.balance = 12.6
        self.charge = .000023
        self.limit = {"limit": 10, "limit_remaining": 3, "limit_reset": "monthly"}
        self.used = 10
        self.header = True
        self.pause = None
        self.identity = dict(label=MASK, organization_id="CANARY-private-id", is_management_key=False,
                             workspace_id="0df9e665-d932-5740-b2c7-b52af166bc11")
        self.management = dict(self.identity, is_management_key=True)
        self.status = {}

    def open(self, req):
        action = req.full_url.split("?")[0].split("/")[-1]
        if "text-to-speech" in req.full_url:
            action = "tts"
        self.calls.append((action, dict(req.header_items()), json.loads(req.data) if req.data else None))
        managed = req.get_header("Authorization") in ("Bearer " + MGMT, "Bearer " + REPLACEMENT)
        phase = "management" if managed and action == "key" else action
        if self.pause and self.pause[0] == phase:
            self.pause[1].set()
            assert self.pause[2].wait(5)
        code = self.errors.get((action, req.get_header("Authorization")), self.errors.get(action))
        if code == "offline":
            raise ConnectionError(OR)
        if code:
            raise urllib.error.HTTPError("", code, OR, {}, io.BytesIO(json.dumps({"detail": {"status": self.status.get(action)}, "error": {"message": OR + EL + MGMT}}).encode()))
        if action in ("tts", "sound-generation"):
            stream = io.BytesIO(b"ID3" + b"x" * 2048)
            stream.headers = {"Content-Type": "audio/mpeg"}
            amount = 3 if action == "tts" else 7
            self.used += amount
            if self.header:
                stream.headers["character-cost"] = str(amount)
            return stream
        result = {
            "key": {"data": dict(self.limit, usage=2, **(self.management if managed else self.identity))},
            "credits": {"data": dict(total_credits=self.balance + 2, total_usage=2, label=MASK, **self.grants)},
            "subscription": dict(character_limit=1000, character_count=self.used, tier="creator", xi_api_key_preview=MASK, **self.subscription),
            "completions": {"choices": [{"message": {"content": "ok"}}], "usage": {"cost": self.charge}},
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
async def routes(origin=None):
    async with TestClient(TestServer(server.create_app())) as client:
        async def send(path="", data=None, method="POST", status=200, *, raw=False, page=origin):
            if not raw and method != "GET":
                snap = await send(method="GET")
                rows = [a for g in snap["providers"].values() for a in g["accounts"]] + snap["trash"]
                target = next((a for a in rows if path.split("/")[1:2] == [a["id"]]), {})
                rev = snap["rev" if path.endswith(("/activate", "/test")) else "doc_rev"]
                data = {"rev": rev, "boot_id": snap["boot_id"], "generation": target.get("generation"), **(data or {})}
            async with client.request(method, BASE + path, json=data, headers={"X-FK-Client": page} if page else {}) as response:
                payload = await response.text()
                assert response.status == status, (path, response.status, payload)
                assert response.headers["Cache-Control"] == "no-store"
                assert_clean(payload + str(response.headers))
                return json.loads(payload)
        yield send


def assert_clean(text):
    for value in (OR, MGMT, REPLACEMENT, EL, MASK, MASTER, "CANARY-private-id", "0df9e665-d932-5740-b2c7-b52af166bc11", *HOST.values(), "ciphertext", "nonce", "fingerprint",
                  "xi_api_key_preview", '"key":', '"mgmt_key":'):
        assert value not in text


def add(**kw):
    return dict(dict(provider="openrouter", name="Privat", key=OR, op="create"), **kw)


def account(snapshot, provider="openrouter", i=-1):
    return snapshot["providers"][provider]["accounts"][i]


def test_lifecycle_canaries_and_revisions(lab, capsys, caplog):
    page = "ac1234567890"

    async def run():
        async with routes(page) as send:
            initial = await send(method="GET")
            assert initial["import_pending"] and not lab.calls
            names = dict(names={"env-openrouter": "Firma", "env-elevenlabs": "Stimmen"})
            assert not (await send("/names", names))["import_pending"]
            await send("/names", names, status=409)
            saved = await send(data=add(mgmt_key=MGMT), status=201)
            ident = saved["created"]
            path = "/" + ident
            assert MGMT.encode() not in server.ai_accounts.path.read_bytes()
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
            assert result["ok"] is False and account(result["snapshot"])["ready"]["image"]["ok"] is False
    asyncio.run(run())
    server._ai_log_flush(5)
    assert any(event == "ai_accounts" for event, _ in lab.events)
    captured = capsys.readouterr()
    assert_clean(json.dumps(lab.events) + str(captured) + caplog.text + open(server.AI_LOG_PATH).read())
    store = server.ai_accounts
    for secret in (OR, MGMT, EL, MASTER, MASK, *HOST.values()):
        assert secret not in store.path.read_text()
    store.load()
    assert not store.locked and not server._account_snapshot()["import_pending"]
    assert store.switches()[0]["old"] == "Familie" and store.switches()[0]["origin"] == page
    assert [line for line in captured.out.splitlines() if line.startswith("[ai-accounts]")] == [
        "[ai-accounts] Firma → Familie", "[ai-accounts] Familie → Firma"]
    audit = {row["event"]: row for row in store._doc["audit"]}
    assert set(audit["names"]["names"]) == {"Firma", "Stimmen"}
    assert audit["rename"]["old_name"] == audit["add"]["name"] == "Privat"
    assert all(audit[k]["name"] == "Familie" for k in ("rename", "delete", "restore", "replace"))
    assert all(row.get("origin") == page for kind, row in lab.events if kind in ("ai_accounts", "ai_test_step"))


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


def test_tiny_test_charge_survives_log_reload(lab):
    lab.charge = .00000045

    async def run():
        async with routes() as send:
            result = await send("/env-openrouter/test", {"op": "tiny"})
            assert result["cost"]["amount"] == lab.charge
            assert server.ai_log[-1]["cost_usd"] == lab.charge

    asyncio.run(run())
    assert server._ai_log_flush(5)
    server.ai_log.clear()
    server._ai_log_load()
    assert server.ai_log[-1]["cost_usd"] == lab.charge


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


@pytest.mark.parametrize("extension,used,blocked", [
    pytest.param(..., 1000, True, id="absent"),
    (None, 1000, True), ("garbage", 1000, True), (True, 1000, True),
    (-1, 1000, True), (0, 1000, True), (100, 1000, False),
    (100, 1099, False), (100, 1100, True), (100, 1101, True),
    ("unlimited", 1000000, False),
])
def test_elevenlabs_exhausted_quota_and_usage_billing(lab, extension, used, blocked):
    lab.used = used
    if extension is not ...:
        lab.subscription["max_credit_limit_extension"] = extension

    async def run():
        async with routes() as send:
            snapshot = await send("/env-elevenlabs/refresh")
            quota = account(snapshot, "elevenlabs")["quota"]
            assert quota["used"] == used and quota["remaining"] == 0
            assert quota["overage"] is (not blocked)
            for kind in ("tts", "sfx"):
                assert (snapshot["ready"][kind]["ok"] is False) is blocked
            result = await send(data=add(provider="elevenlabs", key=EL), status=409 if blocked else 201)
            if blocked:
                assert result["error_code"] == "needs_confirm"
            else:
                assert account(result, "elevenlabs")["quota"]["remaining"] == 0
    asyncio.run(run())


@pytest.mark.parametrize("usage,expected", [(.2, 1), (.3, .9), (1.2, 0), (False, None), ("bad", None)])
def test_grant_balance_affects_image_minimum_and_readiness(lab, usage, expected):
    lab.balance = 0
    lab.grants = dict(grant_credits=1.2, grant_usage=usage)

    async def run():
        async with routes() as send:
            snapshot = await send("/env-openrouter/refresh")
            assert account(snapshot)["balance"]["usd"] == expected
            if expected is None:
                assert snapshot["ready"]["image"]["ok"] is None
            else:
                assert snapshot["ready"]["image"]["ok"] is (expected >= 1)
                assert snapshot["ready"]["suggest"]["ok"] is (expected > 0)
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
            lab.balance = 12
            lab.errors["completions"] = 402
            result = await send(path + "/test", {"op": "once"})
            assert not result["ok"] and result["steps"][-1]["failure"] == "payment"
            assert result["snapshot"]["ready"]["translate"]["ok"] is True
            assert result["snapshot"]["ready"]["translate"]["last_error"]["kind"] == "payment"
            assert result["snapshot"]["ready"]["image"]["ok"] is True
    asyncio.run(run())


@pytest.mark.parametrize("limit,state", [({}, "unknown"), ({"limit": None}, "unlimited"),
                                          ({"limit": 0}, "limited"), ({"limit": 10, "limit_remaining": 3}, "limited")])
def test_limits_unknown_balance_and_op_replay(lab, limit, state):
    lab.limit = limit
    lab.errors["credits"] = 403
    assert server._openrouter_view(limit)["limit_state"] == state
    async def run():
        async with routes() as send:
            def check(a):
                assert a["limit"]["state"] == state and a["balance"]["usd"] is None
                assert a["upper"] and a["spendable_usd"] is None
                assert all(d["upper"] and d["ok"] is None for d in a["ready"].values())
                ceiling = limit.get("limit_remaining", limit.get("limit"))
                assert a["ceiling_usd"] == ceiling
                assert a["ready"]["image"]["reach"] == (None if ceiling is None else int(ceiling / .134))
            free = account(await send("/env-openrouter/refresh"))
            assert not free["stale"]
            check(free)
            lab.calls.clear()

            async def test():
                return await send("/env-openrouter/test", {"op": "one"})
            first, second = await asyncio.gather(test(), test())
            assert first == second == await test()
            assert first["ok"] and first["cost"]["amount"] == .000023
            check(account(first["snapshot"]))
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
            estimate = 13 if "flash" in server._voice_profile("de")["model"] else 16
            assert result["ok"] and result["cost"]["amount"] == (10 if header else estimate)
            assert result["cost"]["basis"] == ("provider" if header else "estimate")
            assert server.ai_log[-1]["estimated"] is (not header)
            assert server.ai_log[-1]["test_credits"] == result["cost"]["amount"]
            assert [c[0] for c in lab.calls].count("subscription") == 1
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
            conflict = await task
            assert conflict["error_code"] == "account_gone" and conflict["receipt"]["cost"]["amount"] == 3
            assert (await send(path + "/receipts/audio", method="GET"))["receipt"] == conflict["receipt"]
            await send(path + "/restore")
            await send(path + "/test", {"op": "audio"}, status=409)
            assert [c[0] for c in lab.calls].count("tts") == 1
    asyncio.run(run())
    assert "sound-generation" not in [c[0] for c in lab.calls]


@pytest.mark.parametrize("balance,images", [(0.99, 0), (1, 1), (1.138, 2), (1.14, 2), (25, 21)])
def test_ledger_sample_and_word_limit(lab, balance, images):
    lab.balance = balance
    server._costs["days"][server._cost_day()] = {
        "openrouter": {"image": dict(n=21, usd=2.886448, measured_n=21, measured=2.886448), "suggest": dict(n=3, usd=.005709, measured_n=3, measured=.005709),
                       "translate": dict(n=28, usd=.001206, measured_n=28, measured=.001206)},
        "elevenlabs": {"tts": dict(n=125, units=356, units_n=125, measured_n=125, measured=356), "sfx": dict(n=22, units=968, units_n=22, measured_n=22, measured=968)}}
    lab.used = 900
    async def run():
        async with routes() as send:
            await send("/env-openrouter/refresh")
            snap = await send("/env-elevenlabs/refresh")
            assert snap["ready"]["image"]["reach"] == images
            assert snap["reach"]["items"][0]["sample"] == 21
            speech = snap["reach"]["items"][3]
            assert (speech["basis"], speech["sample"], speech["unit"]) == ("ledger", 125, 356 / 125)
            assert snap["reach"]["bundle"]["n"] == (1 if balance == 1.138 else min(images, 2))
    asyncio.run(run())


def test_voice_plan_denial_still_checks_sound_and_charges_only_sound(lab):
    lab.errors["tts"] = 402
    async def run():
        async with routes() as send:
            result = await send("/env-elevenlabs/test", {"op": "partial"})
            assert not result["ok"] and result["cost"]["amount"] == 7
            a = account(result["snapshot"], "elevenlabs")
            assert a["ready"]["tts"]["ok"] is None and a["ready"]["sfx"]["ok"] is None
            assert a["ready"]["tts"]["last_error"]["kind"] == "payment"
            assert a["quota"]["remaining"] == 990 and a["stale"]
            assert server.ai_log[-1]["account_id"] == a["id"]
    asyncio.run(run())


def test_paid_cost_can_cross_picture_threshold(lab):
    lab.balance = 1
    async def run():
        async with routes() as send:
            result = await send("/env-openrouter/test", {"op": "last"})
            assert result["ok"]
            snap = result["snapshot"]
            assert snap["ready"]["image"]["ok"] is None and snap["ready"]["suggest"]["ok"] is None
            assert snap["reach"]["items"][0]["basis"] == "list"
            assert snap["reach"]["items"][0]["sample"] == 0
            assert server.ai_log[-1]["account_id"] == "env-openrouter"
    asyncio.run(run())


@pytest.mark.parametrize("action", ["add", "replace", "management", "rename", "delete", "restore", "names"])
def test_edit_during_unrelated_spend_and_debounced_refresh(lab, monkeypatch, action):
    monkeypatch.setattr(server, "_RECHECK_DELAY", .01)

    async def run():
        async with routes() as send:
            saved = await send(data=add(), status=201)
            path = "/" + saved["created"]
            if action == "restore":
                saved = await send(path, method="DELETE")
            store = server.ai_accounts
            args = {
                "add": ("", add(name="Zweitkonto", key=OR+"extra"), "POST", 201),
                "replace": (path+"/key", dict(op="r", key=OR+"new"), "PUT", 200),
                "management": (path+"/key", dict(op="m", mgmt_key=MGMT), "PUT", 200),
                "rename": (path, dict(name="Neu"), "PATCH", 200),
                "delete": (path, {}, "DELETE", 200),
                "restore": (path+"/restore", {}, "POST", 200),
                "names": ("/names", dict(names={"env-openrouter": "Firma", "env-elevenlabs": "Ton"}), "POST", 200),
            }[action]
            args[1]["rev"] = saved["doc_rev"]
            pending = None
            if action in ("add", "replace", "management"):
                lab.pause = ("key", threading.Event(), threading.Event())
                pending = asyncio.create_task(send(*args))
                assert await asyncio.to_thread(lab.pause[1].wait, 3)
            try:
                auth = store.elevenlabs_auth()
                store.possible_spend(auth)
                async with asyncio.timeout(3):
                    while auth.state.stale:
                        await asyncio.sleep(.01)
                fresh = await send(method="GET")
                assert account(fresh, "elevenlabs")["measured_at"]
                assert fresh["rev"] > saved["rev"] and fresh["doc_rev"] == saved["doc_rev"]
            finally:
                if pending:
                    lab.pause[2].set()
            updated = await (pending or send(*args))
            assert updated["doc_rev"] == saved["doc_rev"] + 1
    asyncio.run(run())


def test_replace_conflicts_with_same_account_edit_and_wrong_generation(lab):
    async def run():
        async with routes() as send:
            saved = await send(data=add(), status=201)
            path = "/" + saved["created"]
            await send(path, dict(name="Alt", generation=0), "PATCH", 409)
            await send(path, dict(name="Alt", boot_id="older"), "PATCH", 409)
            lab.pause = ("key", threading.Event(), threading.Event())
            slow = asyncio.create_task(send(path+"/key", dict(key="sk-or-v1-CANARY-race-123", op="slow"), "PUT", 409))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            await send(path, dict(name="Neu"), "PATCH")
            lab.pause[2].set()
            assert (await slow)["error_code"] == "stale"
            assert account(await send(method="GET"))["name"] == "Neu"
            assert not server.ai_accounts.contains_secret("sk-or-v1-CANARY-race-123")
    asyncio.run(run())


def test_slow_save_cannot_win_over_two_switches(lab):
    async def run():
        async with routes() as send:
            snap = await send(data=add(), status=201)
            lab.pause = ("credits", threading.Event(), threading.Event())
            slow = asyncio.create_task(send(data=add(name="Andere", key=OR+"extra", op="slow", rev=snap["doc_rev"]), status=409))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            await send("/" + snap["created"] + "/activate")
            final = await send("/env-openrouter/activate")
            lab.pause[2].set()
            assert (await slow)["error_code"] == "stale"
            assert (await send(method="GET"))["rev"] == final["rev"]
            assert len(final["providers"]["openrouter"]["accounts"]) == 2
            assert len(final["audit"]) == 2
    asyncio.run(run())


def test_legacy_log_ignored_and_set_voice_count(lab):
    server.ai_log.append(dict(action="image", cost_usd=.23))
    server.settings.update(active_set="s", sets={"s": {"track_order": [
        {"kind": "DE", "enabled": True}, {"kind": "EN", "enabled": True}]}})
    snap = server._account_snapshot()
    item = snap["reach"]["items"][0]
    assert (item["basis"], item["unit"], item["sample"]) == ("list", .134, 0)
    assert snap["reach"]["bundle"]["voices"] == 2
    assert snap["reach"]["bundle"]["credits"] == 92


def test_vault_upgrades_v1_on_next_write(lab):
    store = server.ai_accounts
    # Written by cfaa0b0 Accounts.load/add/rename/activate using the canaries above.
    fixture = Path(__file__).parent / "fixtures/funk152-pr1/.vault/ai-accounts.json"
    store.path.write_bytes(fixture.read_bytes())
    original = json.loads(store.path.read_bytes())
    assert original["version"] == 1
    assert [r["event"] for r in original["audit"]] == ["initialize", "add", "rename", "activate"]
    ident = original["active"]["openrouter"]
    for name in ("Familie", "Neu"):
        store.load()
        assert not store.locked and store.display_name(ident) == name
        assert store.contains_secret(OR) and store.contains_secret(MGMT)
        if name == "Familie":
            store.rename(ident, "Neu")
            updated = json.loads(store.path.read_bytes())
            assert updated["version"] == 2 and updated["audit"][:-1] == original["audit"]


@pytest.mark.parametrize("problem", ["other", "personal", "unavailable", "unverified", "ordinary", "invalid"])
def test_management_binding_must_be_proven(lab, problem):
    if problem == "other":
        lab.management["organization_id"] = "different"
    elif problem == "unavailable":
        lab.errors["key", "Bearer " + MGMT] = 403
    elif problem == "personal":
        lab.identity["organization_id"] = lab.management["organization_id"] = None
    elif problem == "unverified":
        lab.identity.pop("organization_id")
    elif problem == "ordinary":
        lab.management["is_management_key"] = False
    else:
        lab.identity["organization_id"] = lab.management["organization_id"] = 1

    async def run():
        async with routes() as send:
            saved = await send(data=add(), status=201)
            before = server.ai_accounts.path.read_bytes()
            out = await send("/" + saved["created"] + "/key", dict(mgmt_key=MGMT, op="m"), "PUT", 422)
            assert "Guthaben unbekannt" in out["error"]
            assert server.ai_accounts.path.read_bytes() == before
    asyncio.run(run())


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("installed", [False, True])
def test_rejected_management_proposal_explains_what_was_kept(lab, status, installed):
    async def run():
        async with routes() as send:
            saved = await send(data=add(mgmt_key=MGMT) if installed else add(), status=201)
            lab.errors["credits", "Bearer " + REPLACEMENT] = status
            result = await send("/" + saved["created"] + "/key", dict(mgmt_key=REPLACEMENT, op="attach"), "PUT", 422)
            message = result["error"]
            assert "nicht gespeichert" in message and "entfernen" not in message
            assert ("bisherige bleibt erhalten" in message) is installed
            current = account(await send(method="GET"))
            assert current["identity"]["management_key"] is installed
            assert current["balance"]["usd"] == 12.6
    asyncio.run(run())


@pytest.mark.parametrize("status", [401, 403])
def test_bad_management_does_not_disable_inference_or_recovery(lab, status):
    async def run():
        async with routes() as send:
            saved = await send(data=add(mgmt_key=MGMT), status=201)
            path = "/" + saved["created"]
            lab.errors["credits"] = status
            result = await send(path + "/test", dict(op="still-works"))
            a = account(result["snapshot"])
            assert result["ok"] and a["ready"]["suggest"]["ok"] is None
            assert "ersetzen oder entfernen" in a["balance"]["warning"]
            lab.errors["key"] = 401
            calls = len(lab.calls)
            cleared = await send(path + "/key", dict(mgmt_key=None, op="drop"), "PUT")
            assert len(lab.calls) == calls and not account(cleared)["identity"]["management_key"]
            lab.errors.clear()
            await send(path + "/key", dict(mgmt_key=MGMT, op="back"), "PUT")
            lab.balance = 0
            lab.calls.clear()
            changed = await send(path + "/key", dict(key=OR+"new", op="next", accept_unready=True), "PUT")
            assert account(changed)["balance"]["usd"] == 0
            assert not account(changed)["identity"]["management_key"]
            assert [c[0] for c in lab.calls] == ["key", "credits"]
            await send(path + "/test", dict(op="too-soon"), status=429)
    asyncio.run(run())


def test_required_rev_boot_and_restart_replay(lab):
    async def run():
        async with routes() as send:
            for path, method in [("", "POST"), ("/names", "POST"), ("/id", "PATCH"), ("/id", "DELETE"),
                                 ("/id/key", "PUT"), *(("/id/" + action, "POST")
                                                      for action in ("restore", "activate", "refresh", "test"))]:
                for data in ({}, {"rev": None}):
                    await send(path, data, method, 400, raw=True)
            snap = await send(method="GET")
            body = dict(op="same", rev=snap["rev"])
            path = "/env-openrouter/test"
            await send(path, body, status=409, raw=True)
            body["boot_id"] = snap["boot_id"]
            await send(path, dict(body, rev=0), status=409)
            assert not lab.calls
            receipt = await send(path, body)
            assert await send(path, body) == receipt
        async with routes() as send:
            current = await send(method="GET")
            assert current["boot_id"] != body["boot_id"]
            before = len(lab.calls)
            refusal = await send(path, dict(body, rev=current["rev"]), status=409)
            assert refusal["error_code"] == "boot" and len(lab.calls) == before
    asyncio.run(run())


def test_older_paid_receipt_survives_refresh_and_legacy_check(lab):
    lab.pause = ("tts", threading.Event(), threading.Event())
    async def run():
        async with routes() as send:
            path = "/env-elevenlabs"
            paid = asyncio.create_task(send(path + "/test", dict(op="first")))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            server.ai_accounts.states[path[1:]].refreshed -= 15
            refreshed = await send(path + "/refresh")
            await server.api_integrations_status(None)
            lab.pause[2].set()
            receipt = await paid
            snap = receipt["snapshot"]
            a = account(snap, "elevenlabs")
            assert a["test"]["cost"]["amount"] == 10 and a["stale"]
            assert snap["rev"] > refreshed["rev"]
            assert a["quota"]["used"] == 10
    asyncio.run(run())


def test_restored_empty_needs_confirmation_and_expires(lab, monkeypatch):
    lab.balance = 0
    async def run():
        async with routes() as send:
            path = "/" + (await send(data=add(accept_unready=True), status=201))["created"]
            await send(path, method="DELETE")
            await send(path + "/restore")
            lab.calls.clear()
            assert (await send(path + "/activate", status=409))["error_code"] == "needs_confirm"
            assert [c[0] for c in lab.calls] == ["key", "credits"]
            deleted = await send(path, method="DELETE")
            cutoff = deleted["trash"][0]["expires"]
            monkeypatch.setattr(time, "time", lambda: cutoff)
            await send(path + "/restore", status=409)
            assert (await send(method="GET"))["trash"] == []
    asyncio.run(run())


def test_first_account_selected_and_activation_snapshot_atomic(lab, tmp_path, monkeypatch):
    store = aiaccounts.Accounts(tmp_path / "empty", server._settings_write_lock, dict(FUNKEYKID_VAULT_KEY=MASTER))
    store.load()
    monkeypatch.setattr(server, "ai_accounts", store)
    async def run():
        async with routes() as send:
            a = await send(data=add(), status=201)
            assert a["providers"]["openrouter"]["active"] == a["created"]
            b = await send(data=add(name="Andere", key=OR+"b"), status=201)
            original = server._change_account
            entered, release = threading.Event(), threading.Event()
            def pause(action, ident, body):
                result = original(action, ident, body)
                if ident == b["created"]:
                    entered.set()
                    assert release.wait(5)
                return result
            monkeypatch.setattr(server, "_change_account", pause)
            first = asyncio.create_task(send("/" + b["created"] + "/activate"))
            assert await asyncio.to_thread(entered.wait, 3)
            second = await send("/" + a["created"] + "/activate")
            release.set()
            late = await first
            assert late["rev"] < second["rev"] and late["providers"]["openrouter"]["active"] == b["created"]
            await send("/" + b["created"] + "/activate", dict(rev=late["rev"]), status=409)
    asyncio.run(run())


@pytest.mark.parametrize("reason", ["missing_permissions", "invalid_api_key", "quota_exceeded"])
def test_scoped_structured_401_and_failed_free_check(lab, reason):
    lab.errors["tts"] = 401
    lab.status["tts"] = reason
    async def run():
        async with routes() as send:
            result = await send("/env-elevenlabs/test", dict(op="specific"))
            ready = result["snapshot"]["ready"]
            assert ready["tts"]["last_error"]["at"]
            expected = {"invalid_api_key": False, "quota_exceeded": True, "missing_permissions": None}[reason]
            assert ready["tts"]["ok"] is ready["sfx"]["ok"] is expected
            assert result["steps"][-1]["state"] == ("ok" if reason == "missing_permissions" else "skip")
            lab.errors["subscription"] = "offline"
            server.ai_accounts.states["env-elevenlabs"].refreshed -= 15
            failed = await send("/env-elevenlabs/refresh")
            assert failed["ready"]["tts"]["ok"] is (False if reason == "invalid_api_key" else None)
    asyncio.run(run())


@pytest.mark.parametrize("code,status", [(402, None), (403, "voice_access_denied"), (404, "voice_not_found")])
def test_scoped_ordinary_image_and_voice_refusals(lab, code, status):
    import urllib.request
    async def run():
        async with routes() as send:
            await send("/env-openrouter/refresh")
            await send("/env-elevenlabs/refresh")
            auth = server.ai_accounts.openrouter_auth()
            req = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions", data=b"{}")
            lab.errors["completions"] = 402
            with pytest.raises(aiaccounts.ProviderError), auth.open(req, timeout=1, action="image"):
                pass
            ready = (await send(method="GET"))["ready"]
            assert [ready[k]["ok"] for k in ("image", "suggest", "translate")] == [True, True, True]
            assert "1 USD" in ready["image"]["last_error"]["text"]
            lab.errors.clear()
            lab.balance = 50
            auth.state.refreshed -= 15
            refreshed = await send("/env-openrouter/refresh")
            assert refreshed["ready"]["image"]["ok"] is True
            assert refreshed["ready"]["image"]["last_error"]["kind"] == "payment"
            lab.errors["tts"] = code
            lab.status["tts"] = status
            old = server._voice_profile("de")
            with pytest.raises(aiaccounts.ProviderError):
                server._tts_bytes("Hallo", old)
            ready = (await send(method="GET"))["ready"]
            assert ready["tts"]["ok"] is True and ready["sfx"]["ok"] is True
            assert ready["tts"]["last_error"] and ready["sfx"]["last_error"] is None
            server.settings["voice_languages"] = {"de": {"voice_id": "new-voice"}}
            assert (await send(method="GET"))["ready"]["tts"]["ok"] is True
            lab.errors.clear()
            server._tts_bytes("Hallo", old)
            server.settings.clear()
            final = account(await send(method="GET"), "elevenlabs")
            assert "speech" not in final and final["ready"]["tts"]["ok"] is None
            assert final["ready"]["tts"]["last_error"] is None
    asyncio.run(run())


def test_ordinary_debounced_refresh_and_stale_thresholds(lab, monkeypatch):
    monkeypatch.setattr(server, "_RECHECK_DELAY", .12)
    monkeypatch.setattr(server, "_RECHECK_INTERVAL", .5)
    lab.used = 994
    lab.balance = 1.00001
    async def run():
        async with routes() as send:
            await send("/env-openrouter/refresh")
            await send("/env-elevenlabs/refresh")
            server._tts_bytes("Hi", server._voice_profile("de"))
            server._tts_bytes("Hi", server._voice_profile("de"))
            server._to_english("Test neu", "sound")
            snap = await send(method="GET")
            assert snap["ready"]["image"]["ok"] is None and snap["ready"]["tts"]["ok"] is None
            assert account(snap)["balance"]["usd"] == 1.00001
            assert account(snap, "elevenlabs")["quota"]["remaining"] == 6
            lab.balance = .999987
            for _ in range(50):
                await asyncio.sleep(.02)
                snap = await send(method="GET")
                if not snap["reach"]["bundle"]["stale"]:
                    break
            assert snap["ready"]["image"]["ok"] is False and snap["ready"]["tts"]["ok"] is False
            assert [c[0] for c in lab.calls].count("subscription") == 2
            assert [c[0] for c in lab.calls].count("credits") == 2
    asyncio.run(run())


def test_partial_charges_and_stale(lab):
    lab.errors["sound-generation"] = "offline"
    async def run():
        async with routes() as send:
            out = await send("/env-elevenlabs/test", dict(op="partial"))
            assert out["cost"] == {"amount": 3, "unit": "Credits", "basis": "minimum"}
            assert server.ai_log[-1]["minimum"] is True and server.ai_log[-1]["test_credits"] == 3
            assert account(out["snapshot"], "elevenlabs")["stale"]
    asyncio.run(run())


def test_sample_window_unknown_charges_and_ceiling(lab):
    lab.limit = {"limit": .05}
    lab.used = 999
    for _ in range(3):
        server._cost_record("openrouter", "image", usd=.2)
        server._cost_record("elevenlabs", "tts", units=6)
    server._cost_record("openrouter", "image")
    server._cost_record("elevenlabs", "tts", units=55, estimated=True)
    server._costs["days"]["2000-01-01"] = {"openrouter": {"image": dict(n=1, measured_n=1, measured=1000)}}
    async def run():
        async with routes() as send:
            await send("/env-openrouter/refresh")
            snap = await send("/env-elevenlabs/refresh")
            image, _, _, voice, sound = snap["reach"]["items"]
            assert (image["unit"], image["sample"], image["n"]) == (pytest.approx(.2), 3, 0)
            assert (voice["unit"], voice["sample"], voice["n"]) == (6, 3, 0)
            assert sound["unit"] == 80
            for k in ("tts", "image", "sfx"):
                assert snap["ready"][k]["ok"] is None
    asyncio.run(run())


def test_voice_cache_replacement_discards_inflight(lab, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []
    def voices(path, auth, timeout=20):
        if path != "/v1/voices":
            return {"character_count": 1, "character_limit": 20}
        calls.append(auth.state.generation)
        if len(calls) == 2:
            entered.set()
            assert release.wait(5)
        return {"voices": [{"voice_id": str(auth.state.generation)}]}
    monkeypatch.setattr(server, "_eleven_get", voices)
    async def run():
        async with routes() as send, TestClient(TestServer(server.create_app())) as client:
            saved = await send(data=add(provider="elevenlabs", key=EL), status=201)
            path = "/" + saved["created"]
            await send(path + "/activate")
            url = "/api/voices?source=mine"
            a = await (await client.get(url)).json()
            await send(path + "/key", dict(key=EL+"b", op="next"), "PUT")
            late = asyncio.ensure_future(client.get(url))
            assert await asyncio.to_thread(entered.wait, 3)
            await send(path + "/key", dict(key=EL+"c", op="final"), "PUT")
            release.set()
            assert (await late).status == 409
            c = await (await client.get(url)).json()
            assert a["voices"] != c["voices"] and len(set(calls)) == 3
    asyncio.run(run())


def test_management_edit_during_paid_receipt_preserves_generation(lab):
    async def run():
        async with routes() as send:
            saved = await send(data=add(), status=201)
            path = "/" + saved["created"]
            lab.pause = ("completions", threading.Event(), threading.Event())
            paid = asyncio.create_task(send(path + "/test", dict(op="original")))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            await send(path + "/key", dict(mgmt_key=MGMT, op="edit"), "PUT")
            lab.pause[2].set()
            receipt = await paid
            a = account(receipt["snapshot"])
            assert a["identity"]["management_key"] and a["test"]["cost"]["amount"] == .000023
            await send(path + "/test", dict(op="new"), status=429)
            assert [c[0] for c in lab.calls].count("completions") == 1
    asyncio.run(run())


@pytest.mark.parametrize("invalid", [False, True])
def test_activation_rechecks_rev_after_free_probe(lab, invalid):
    async def run():
        async with routes() as send:
            saved = await send(data=add(), status=201)
            path = "/" + saved["created"]
            await send(path, method="DELETE")
            await send(path + "/restore")
            lab.balance = 0
            if invalid:
                lab.errors["key"] = 401
            lab.pause = ("key" if invalid else "credits", threading.Event(), threading.Event())
            switch = asyncio.create_task(send(path + "/activate", status=409))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            if invalid:
                await send("/env-elevenlabs/refresh")
            else:
                await send(path, {"name": "Inzwischen geändert"}, "PATCH")
            lab.pause[2].set()
            assert (await switch)["error_code"] == "stale"
            snapshot = await send(method="GET")
            assert snapshot["providers"]["openrouter"]["active"] == "env-openrouter"
            a = account(snapshot)
            assert a["invalid"] is invalid
            assert a["health"]["state"] == ("key_rejected" if invalid else "no_balance")
            lab.errors["key"] = "offline"
            assert (await send(path + "/activate", status=409))["error_code"] == "needs_confirm"
    asyncio.run(run())


def test_subscription_permission_does_not_forbid_paid_endpoints(lab):
    lab.errors["subscription"] = 401
    lab.status["subscription"] = "missing_permissions"
    async def run():
        async with routes() as send:
            result = await send("/env-elevenlabs/test", dict(op="only-audio"))
            assert [step["state"] for step in result["steps"]] == ["fail", "ok", "ok"]
            assert result["cost"]["amount"] == 10
            assert result["snapshot"]["ready"]["tts"]["ok"] is None
            assert [data["step"] for event, data in lab.events if event == "ai_test_step"] == ["check", "tts", "sfx"]
    asyncio.run(run())


def test_threshold_and_missing_limit_with_remaining(lab):
    lab.balance = .99999999999
    lab.limit = {"limit_remaining": 2}
    async def run():
        async with routes() as send:
            snap = await send("/env-openrouter/refresh")
            a = account(snap)
            assert a["limit"]["state"] == "unknown" and a["limit"]["remaining"] == 2
            assert a["balance"]["usd"] < 1 and a["ready"]["image"]["ok"] is False
            assert a["ready"]["suggest"]["ok"] is True
    asyncio.run(run())


@pytest.mark.parametrize("context", [True, False])
def test_private_label_is_never_identity(lab, context):
    lab.identity["organization_id"] = lab.management["organization_id"] = None
    if not context:
        lab.management.pop("workspace_id")
    async def run():
        async with routes() as send:
            original = server.ai_accounts.path.read_bytes()
            error = await send(data=add(mgmt_key=MGMT), status=422)
            assert "Guthaben unbekannt" in error["error"]
            assert server.ai_accounts.path.read_bytes() == original
            assert "credits" not in [c[0] for c in lab.calls]
    asyncio.run(run())


def test_rotated_credential_detaches_receipt_and_read_only_lookup(lab):
    lab.pause = ("tts", threading.Event(), threading.Event())

    async def run():
        async with routes() as send:
            saved = await send(data=add(provider="elevenlabs", key=EL), status=201)
            path = "/" + saved["created"]
            task = asyncio.create_task(send(path + "/test", {"op": "rotate"}, status=409))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            await send(path + "/key", dict(op="replace", key=EL+"b"), "PUT")
            lab.pause[2].set()
            receipt = (await task)["receipt"]
            assert receipt["cost"]["amount"] == 3 and receipt["receipt_id"]
            assert "sound-generation" not in [c[0] for c in lab.calls]
            before = len(lab.calls)
            assert (await send(path + "/receipts/rotate", method="GET"))["receipt"] == receipt
            assert (await send(path + "/test", {"op": "rotate"}, status=409))["receipt"] == receipt
            for missing in (path + "/receipts/absent", "/env-elevenlabs/receipts/rotate"):
                assert (await send(missing, method="GET", status=404))["error_code"] == "not_found"
            assert account(await send(method="GET"), "elevenlabs")["test"] is None
            assert len(lab.calls) == before
    asyncio.run(run())


def test_failed_measurement_then_paid_success_after_replenishment(lab):
    lab.used = 1000

    async def run():
        async with routes() as send:
            first = await send("/env-elevenlabs/refresh")
            assert first["ready"]["tts"]["ok"] is False
            state = server.ai_accounts.states["env-elevenlabs"]
            state.measured_at -= 60
            lab.used = 20
            lab.errors["subscription"] = 401
            lab.status["subscription"] = "missing_permissions"
            result = await send("/env-elevenlabs/test", dict(op="replenished"))
            a = account(result["snapshot"], "elevenlabs")
            assert a["stale"] and a["attempted_at"] > a["measured_at"]
            assert all(d["ok"] is None for d in a["ready"].values())
            lab.errors.clear()
            state.refreshed -= 15
            fresh = await send("/env-elevenlabs/refresh")
            assert fresh["ready"]["tts"]["ok"] is fresh["ready"]["sfx"]["ok"] is True
    asyncio.run(run())


@pytest.mark.parametrize("recovery", ["paid", "free"])
def test_invalid_key_survives_malformed_200_until_validated(lab, monkeypatch, recovery):
    lab.errors["completions"] = 401

    async def run():
        async with routes() as send:
            result = await send("/env-openrouter/test", dict(op="invalid"))
            a = account(result["snapshot"])
            assert a["invalid"] and "Host" in a["health"]["text"]
            lab.errors.clear()
            with monkeypatch.context() as patch:
                patch.setattr(lab, "open", lambda req: io.BytesIO(b'{"choices": []}'))
                assert server._to_english_ex("kaputte Antwort")[1]
            a = account(await send(method="GET"))
            assert a["invalid"] and a["stale"] and a["ready"]["translate"]["ok"] is False
            assert a["ready"]["translate"]["last_error"]["kind"] == "invalid_response"
            if recovery == "free":
                server.ai_accounts.states["env-openrouter"].refreshed -= 15
                await send("/env-openrouter/refresh")
            else:
                assert server._to_english_ex("ganze Antwort") == ("ok", None)
            assert not account(await send(method="GET"))["invalid"]
    asyncio.run(run())


def test_failed_balance_read_keeps_fresh_minimum_and_unknown_spendable(lab):
    lab.balance = .8

    async def run():
        async with routes() as send:
            await send("/env-openrouter/refresh")
            lab.errors["credits"] = 403
            server.ai_accounts.states["env-openrouter"].refreshed -= 15
            a = account(await send("/env-openrouter/refresh"))
            assert a["ready"]["image"]["ok"] is False
            assert a["ready"]["translate"]["ok"] is None
            lab.errors["completions"] = 401
            a = account((await send("/env-openrouter/test", dict(op="bad")))["snapshot"])
            assert a["invalid"] and a["upper"] and a["spendable_usd"] is None
            assert a["ceiling_usd"] == 3 and a["balance"]["usd"] is None
            assert all(d["upper"] for d in a["ready"].values())
    asyncio.run(run())


@pytest.mark.parametrize("partial", [False, True])
def test_concurrent_usage_never_enters_estimated_receipt(lab, partial):
    lab.header = False
    lab.pause = ("tts", threading.Event(), threading.Event())
    if partial:
        lab.errors["sound-generation"] = "offline"

    async def run():
        async with routes() as send:
            paid = asyncio.create_task(send("/env-elevenlabs/test", dict(op="concurrent")))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            lab.used += 123
            lab.pause[2].set()
            result = await paid
            voice = 3 if "flash" in server._voice_profile("de")["model"] else 6
            expected = voice + (0 if partial else 10)
            assert result["steps"][1]["estimate"] == voice
            assert result["cost"] == dict(unit="Credits", basis="estimate", amount=expected)
            assert server.ai_log[-1]["estimated"] and server.ai_log[-1]["test_credits"] == expected
            assert [c[0] for c in lab.calls].count("subscription") == 1
    asyncio.run(run())


def test_legacy_rows_never_count_towards_three_measured_samples(lab):
    server._costs["days"][server._cost_day()] = {
        "openrouter": {"image": dict(n=2, usd=.14)},
        "elevenlabs": {"tts": dict(n=50, units_n=50, units=550)}}

    async def run():
        async with routes() as send:
            for n in range(4):
                if n:
                    server._cost_record("openrouter", "image", usd=.14)
                    server._cost_record("elevenlabs", "tts", units=7)
                items = (await send(method="GET"))["reach"]["items"]
                for item, price in ((items[0], .14), (items[3], 7)):
                    assert item["basis"] == ("list" if n < 3 else "ledger")
                    assert item["sample"] == n
                    if n == 3:
                        assert item["unit"] == pytest.approx(price)
    asyncio.run(run())


def test_job_and_log_keep_enqueue_name_after_rename(lab, monkeypatch):
    queued = []
    monkeypatch.setattr(server, "_job_start", lambda *args: queued.append(args) or True)
    lab.errors["tts"] = 403

    async def run():
        async with routes() as send, TestClient(TestServer(server.create_app())) as client:
            path = "/env-elevenlabs"
            await send(path, {"name": "Vorher"}, "PATCH")
            response = await client.post("/api/generate/tts", json={"text": "Hallo"})
            assert response.status == 200
            await send(path, {"name": "Nachher"}, "PATCH")
            job_id, worker, *args = queued[0]
            await asyncio.to_thread(worker, job_id, *args)
            jobs = await (await client.get("/api/jobs")).json()
            job = next(j for j in jobs if j["id"] == job_id)
            assert len(server.ai_log) >= 2
            for row in [job, *server.ai_log]:
                assert row["account_id"] == path[1:] and row["account_name"] == "Vorher"
            assert_clean(json.dumps([job, *server.ai_log]))
    asyncio.run(run())


def test_legacy_status_rejects_empty_key_after_paid_401_and_updates_quota(lab, monkeypatch):
    lab.errors["completions"] = 401
    lab.used = 1000

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            async def snapshot():
                return await (await client.get(BASE)).json()
            snap = await snapshot()
            result = await client.post(BASE + "/env-openrouter/test",
                                       json=dict(op="invalid", rev=snap["rev"], boot_id=snap["boot_id"]))
            assert account((await result.json())["snapshot"])["invalid"]
            await client.post(BASE + "/env-elevenlabs/refresh", json=dict(rev=(await snapshot())["doc_rev"]))
            assert (await snapshot())["ready"]["tts"]["ok"] is False
            lab.used = 100
            original = lab.open
            monkeypatch.setattr(lab, "open", lambda req: io.BytesIO(b'{"data":{}}')
                                if req.full_url.endswith("/key") else original(req))
            view = await (await client.get("/api/integrations/status")).json()
            assert view["openrouter"]["status"] == "error"
            assert view["elevenlabs"]["characters_remaining"] == 900
            current = await snapshot()
            assert account(current)["invalid"] and current["ready"]["image"]["ok"] is False
            assert account(current, "elevenlabs")["quota"]["remaining"] == 900
            assert current["ready"]["tts"]["ok"] is current["ready"]["sfx"]["ok"] is True
    asyncio.run(run())


@pytest.mark.parametrize("invalid", [True, False])
def test_payment_error_cannot_supersede_concurrent_free_authentication(lab, invalid):
    async def run():
        async with routes() as send:
            if not invalid:
                lab.errors["key"] = 401
                assert account(await send("/env-openrouter/refresh"))["invalid"]
                server.ai_accounts.states["env-openrouter"].refreshed -= 15
                lab.errors.clear()
            else:
                lab.errors["key"] = 401
            lab.pause = ("key", threading.Event(), threading.Event())
            checking = asyncio.create_task(send("/env-openrouter/refresh"))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            lab.errors["completions"] = 402
            assert server._to_english_ex("Ein Versuch mit wenig Guthaben")[1]
            lab.pause[2].set()
            a = account(await checking)
            assert a["invalid"] is invalid
            assert a["ready"]["translate"]["last_error"]["kind"] == "payment"
            assert a["ready"]["image"]["ok"] is (not invalid)
    asyncio.run(run())


def test_management_removal_preserves_image_minimum_until_new_measurement(lab):
    lab.balance = .8

    async def run():
        async with routes() as send:
            saved = await send(data=add(mgmt_key=MGMT), status=201)
            path = "/" + saved["created"]
            before = account(saved)
            removed = account(await send(path + "/key", dict(op="remove", mgmt_key=None), "PUT"))
            assert not removed["identity"]["management_key"] and removed["balance"]["usd"] is None
            assert removed["measured_at"] == before["measured_at"] > 0
            assert removed["ready"]["image"]["why"] == "minimum"
            assert removed["ready"]["suggest"]["ok"] is None
            lab.balance = 12
            assert account(await send(path + "/refresh"))["ready"]["image"]["ok"] is True
    asyncio.run(run())


def test_deleted_during_free_test_phase_has_terminal_unpaid_lookup(lab):
    async def run():
        async with routes() as send:
            saved = await send(data=add(provider="elevenlabs", key=EL), status=201)
            path = "/" + saved["created"]
            lab.pause = ("subscription", threading.Event(), threading.Event())
            paid = asyncio.create_task(send(path + "/test", dict(op="interrupted"), status=409))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            await send(path, method="DELETE")
            lab.pause[2].set()
            await paid  # ignore the lost response
            await send(path + "/restore")
            result = await send(path + "/receipts/interrupted", method="GET", status=404)
            assert result == dict(error_code="not_run", error="Kein Test gelaufen, nichts berechnet.")
            assert all(call[0] == "subscription" for call in lab.calls)
    asyncio.run(run())


@pytest.mark.parametrize("read_first", [False, True])
def test_expiry_revisions_allow_immediate_key_reuse(lab, monkeypatch, read_first):
    async def run():
        async with routes() as send:
            saved = await send(data=add(), status=201)
            deleted = await send("/" + saved["created"], method="DELETE")
            monkeypatch.setattr(time, "time", lambda: deleted["trash"][0]["expires"] + 60)
            if read_first:
                fresh = await send(method="GET")
                assert not fresh["trash"] and fresh["rev"] > deleted["rev"]
                assert (await send(method="GET"))["rev"] == fresh["rev"]
            else:
                fresh = deleted
            added = await send(data=add(rev=fresh["doc_rev"], boot_id=fresh["boot_id"]), raw=True, status=201)
            assert not added["trash"] and added["created"] != saved["created"]
    asyncio.run(run())


def test_measured_decimal_unit_at_exact_key_ceiling(lab):
    lab.balance = 5
    lab.limit = {"limit": 1, "limit_remaining": .12}
    for _ in range(30):
        server._cost_record("openrouter", "image", usd=.12)

    async def run():
        async with routes() as send:
            snap = await send("/env-openrouter/refresh")
            assert snap["reach"]["items"][0]["unit"] == .12
            assert snap["ready"]["image"]["reach"] == 1
            lab.limit["limit_remaining"] = .12208
            server.ai_accounts.states["env-openrouter"].refreshed -= 15
            assert account(await send("/env-openrouter/refresh"))["words"] == 1
    asyncio.run(run())


def test_voice_list_and_cached_binding_checked_at_selection(lab, monkeypatch):
    server._ensure_voice_languages()
    monkeypatch.setattr(server, "save_settings", lambda: None)
    monkeypatch.setattr(server, "_voice_list_cache", {})
    calls = []

    def voices(path, auth, timeout=20):
        if path.endswith("subscription"):
            return dict(character_limit=100, character_count=1)
        calls.append(auth.account_id)
        return {"voices": [dict(voice_id="VoiceID1234567890", name="Lea")]}
    monkeypatch.setattr(server, "_eleven_get", voices)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            snap = await (await client.get(BASE)).json()

            async def change(path, **body):
                nonlocal snap
                rev = snap["rev" if path else "doc_rev"]
                response = await client.post(BASE + path, json=dict(rev=rev, boot_id=snap["boot_id"], **body))
                assert response.status in (200, 201)
                snap = await response.json()

            await change("", **add(provider="elevenlabs", key=EL))
            other = snap["created"]
            await change("/" + other + "/activate")
            url = "/api/voices?source=mine"
            first = await (await client.get(url)).json()
            cached = await (await client.get(url)).json()
            assert first == cached and calls == [other]
            binding = dict(boot_id=snap["boot_id"], account_id=other, generation=account(snap, "elevenlabs")["generation"])
            assert binding.items() <= first.items()
            await change("/env-elevenlabs/activate")
            target = "/api/voice-languages/de"
            voice = dict(voice_id=first["voices"][0]["voice_id"])
            before = server._voice_profile("de")
            current = server._voice_binding(server.ai_accounts.elevenlabs_auth())
            for wrong in (binding, {}, dict(current, boot_id="older"), dict(current, generation=0)):
                response = await client.patch(target, json={**voice, **wrong})
                assert response.status == 409 and (await response.json())["error_code"] == "voice_binding"
                assert server._voice_profile("de") == before
                response = await client.post("/api/voices/test", json=dict(voice, lang="de", **wrong))
                assert response.status == 409 and (await response.json())["error_code"] == "voice_binding"
                assert not lab.calls and not server.ai_log
            assert (await client.patch(target, json={**voice, **current})).status == 200
    asyncio.run(run())


def test_receipt_survives_storage_failure_after_dispatch(lab, monkeypatch):
    async def run():
        async with routes() as send:
            initial = await send(method="GET")
            def unavailable():
                raise PermissionError
            monkeypatch.setattr(server, "_account_snapshot", unavailable)
            body = dict(rev=initial["rev"], boot_id=initial["boot_id"], op="storage")
            result = await send("/env-elevenlabs/test", body, status=409, raw=True)
            assert result["error_code"] == "snapshot_unavailable"
            assert result["receipt"]["cost"]["amount"] == 10
            lookup = await send("/env-elevenlabs/receipts/storage", method="GET")
            assert lookup["receipt"] == result["receipt"]
    asyncio.run(run())


def observe_join(monkeypatch, ident, count=2):
    """Wait for actual check reservations, never sleeps or network timing."""
    original = server.ai_accounts.begin_check
    reached = threading.Event()
    joins = []

    def observe(account_id, *args, **kwargs):
        result = original(account_id, *args, **kwargs)
        if account_id == ident and result:
            joins.append(result[1])
            if len(joins) == count:
                reached.set()
        return result

    monkeypatch.setattr(server.ai_accounts, "begin_check", observe)
    return reached, joins


@pytest.mark.parametrize("legacy_first", [False, True])
def test_refresh_tabs_and_legacy_share_one_openrouter_measurement(lab, monkeypatch, tmp_path, legacy_first):
    store = aiaccounts.Accounts(tmp_path / "router-only", server._settings_write_lock,
                                {"OPENROUTER_API_KEY": HOST["OPENROUTER_API_KEY"], "FUNKEYKID_VAULT_KEY": MASTER})
    store.load()
    monkeypatch.setattr(server, "ai_accounts", store)
    ident = "env-openrouter"
    reached, joins = observe_join(monkeypatch, ident, 3)
    clock = [int(time.time())]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    async def run():
        async with routes() as send:
            lab.pause = ("credits", threading.Event(), threading.Event())
            path = "/" + ident + "/refresh"
            async with asyncio.TaskGroup() as group:
                try:
                    group.create_task(server.api_integrations_status(None) if legacy_first else send(path, page="a"*12))
                    assert await asyncio.to_thread(lab.pause[1].wait, 3)
                    lab.limit["limit_remaining"] = .01
                    group.create_task(send(path, page="a"*12) if legacy_first else server.api_integrations_status(None))
                    group.create_task(send(path, page="b"*12))
                    assert await asyncio.to_thread(reached.wait, 3)
                    assert joins[0] is joins[1] is joins[2]
                    assert [c[0] for c in lab.calls] == ["key", "credits"]
                    clock[0] += 5
                finally:
                    lab.pause[2].set()
            a = account(await send(method="GET"))
            assert a["limit"]["remaining"] == a["spendable_usd"] == 3
            assert not a["check_error"] and a["attempted_at"] == a["measured_at"] == clock[0]
            clock[0] += 30
            lab.errors["credits"] = 403
            await server.api_integrations_status(None)
            partial = account(await send(method="GET"))
            assert partial["limit"]["remaining"] == .01 and partial["spendable_usd"] is None
            assert partial["upper"] and partial["check_error"] and partial["ready"]["image"]["reach"] == 0
            assert partial["ready"]["image"]["ok"] is None
            assert partial["attempted_at"] == clock[0] and partial["measured_at"] == clock[0] - 30
    asyncio.run(run())


@pytest.mark.parametrize("balance", [0, 5])
def test_activation_joins_refresh_and_uses_its_committed_revision(lab, monkeypatch, balance):
    async def run():
        async with routes() as send:
            ident = (await send(data=add(), status=201))["created"]
            path = "/" + ident
            await send(path, method="DELETE")
            await send(path + "/restore")
            reached, joins = observe_join(monkeypatch, ident)
            lab.balance = balance
            lab.calls.clear()
            lab.pause = ("key", threading.Event(), threading.Event())
            refresh = asyncio.create_task(send(path + "/refresh"))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            switch = asyncio.create_task(send(path + "/activate", status=200 if balance else 409))
            assert await asyncio.to_thread(reached.wait, 3)
            lab.pause[2].set()
            result, _ = await asyncio.gather(switch, refresh)
            assert joins[0] is joins[1] and [c[0] for c in lab.calls] == ["key", "credits"]
            if balance:
                assert result["providers"]["openrouter"]["active"] == ident
            else:
                assert result["error_code"] == "needs_confirm"
    asyncio.run(run())


@pytest.mark.parametrize("phase", ["key", "credits", "management"])
@pytest.mark.parametrize("denied", [False, True])
def test_management_attachment_joins_free_check_and_proves_membership(lab, monkeypatch, phase, denied):
    async def run():
        async with routes() as send:
            ident = (await send(data=add(mgmt_key=MGMT), status=201))["created"]
            path = "/" + ident
            store = server.ai_accounts
            store.states[ident].refreshed -= 15
            reached, joins = observe_join(monkeypatch, ident)
            proposed = "Bearer " + REPLACEMENT
            if denied:
                lab.errors["credits", proposed] = 403
            lab.calls.clear()
            lab.pause = (phase, threading.Event(), threading.Event())

            async def attach():
                result = await send(path + "/key", dict(op="attach", mgmt_key=REPLACEMENT),
                                    "PUT", 422 if denied else 200)
                if denied:
                    assert result["error_code"] == "management"

            async with asyncio.TaskGroup() as group:
                try:
                    group.create_task(attach() if phase == "management" else send(path + "/refresh"))
                    assert await asyncio.to_thread(lab.pause[1].wait, 3)
                    group.create_task(send(path + "/refresh") if phase == "management" else attach())
                    assert await asyncio.to_thread(reached.wait, 3)
                finally:
                    lab.pause[2].set()
            assert joins[0] is joins[1]
            for endpoint in ("key", "credits"):
                assert any(action == endpoint and h["Authorization"] == proposed for action, h, _ in lab.calls)
            assert store.contains_secret(MGMT) is denied
            assert store.contains_secret(REPLACEMENT) is not denied
            assert account(await send(method="GET"))["balance"]["usd"] == 12.6
    asyncio.run(run())


def test_spending_during_check_reserves_only_one_followup(lab, monkeypatch):
    ident = "env-elevenlabs"
    reached, joins = observe_join(monkeypatch, ident, 4)
    state = server.ai_accounts.elevenlabs_auth().state
    original = lab.open
    waiting, resume = threading.Event(), threading.Event()

    def delayed(req):
        result = original(req)
        if req.full_url.endswith("/subscription") and not waiting.is_set():
            waiting.set()
            assert resume.wait(5)
        return result
    monkeypatch.setattr(lab, "open", delayed)

    async def run():
        async with routes() as send:
            path = "/" + ident + "/refresh"
            first = asyncio.create_task(send(path))
            assert await asyncio.to_thread(waiting.wait, 3)
            server._tts_bytes("Test", {"voice_id": "v", "model": "m"})
            later = [asyncio.create_task(send(path)) for _ in range(2)]
            later.append(asyncio.create_task(asyncio.to_thread(server._check_account, ident, False, None,
                                                             generation=state.generation)))
            assert await asyncio.to_thread(reached.wait, 3)
            assert joins[0] is not joins[1] and joins[1] is joins[2] is joins[3]
            assert [c[0] for c in lab.calls] == ["subscription", "tts"]
            resume.set()
            await asyncio.gather(first, *later)
            assert [c[0] for c in lab.calls] == ["subscription", "tts", "subscription"]
            assert not state.stale and state.details["quota"]["remaining"] == 987
    asyncio.run(run())


def test_paid_401_during_shared_check_wins_over_free_success(lab, monkeypatch):
    ident = "env-openrouter"
    reached, _ = observe_join(monkeypatch, ident)

    async def run():
        async with routes() as send:
            lab.pause = ("credits", threading.Event(), threading.Event())
            first = asyncio.create_task(send("/env-openrouter/refresh"))
            assert await asyncio.to_thread(lab.pause[1].wait, 3)
            second = asyncio.create_task(send("/env-openrouter/refresh"))
            assert await asyncio.to_thread(reached.wait, 3)
            lab.errors["completions"] = 401
            assert server._to_english_ex("Ein neuer Versuch während der Prüfung")[1]
            lab.pause[2].set()
            for result in await asyncio.gather(first, second):
                assert account(result)["invalid"] and result["ready"]["image"]["ok"] is False
    asyncio.run(run())


@pytest.mark.parametrize("workspace", ["different", "missing", "both_null"])
def test_same_org_can_attach_after_credits_denied_regardless_of_workspace(lab, workspace):
    if workspace == "different":
        lab.management["workspace_id"] = "c1b86d85-6043-4f20-b932-6e075f51ae35"
    elif workspace == "missing":
        lab.management.pop("workspace_id")
    else:
        lab.identity["workspace_id"] = lab.management["workspace_id"] = None
    lab.errors["credits", "Bearer " + OR] = 403

    async def run():
        async with routes() as send:
            saved = await send(data=add(), status=201)
            assert account(saved)["balance"]["code"] == 403
            lab.calls.clear()
            result = await send("/" + saved["created"] + "/key", dict(op="attach", mgmt_key=MGMT), "PUT")
            assert account(result)["balance"]["usd"] == 12.6
            assert [(action, h["Authorization"]) for action, h, _ in lab.calls] == [
                ("key", "Bearer " + OR), ("key", "Bearer " + MGMT), ("credits", "Bearer " + MGMT)]
    asyncio.run(run())


def test_failed_management_attach_applies_only_api_evidence(lab):
    async def run():
        async with routes() as send:
            saved = await send(data=add(), status=201)
            path = "/" + saved["created"] + "/key"
            for errors, invalid in [({"key": 401}, True), ({("key", "Bearer " + MGMT): 403}, False)]:
                lab.errors = errors
                await send(path, dict(op="attach", mgmt_key=MGMT), "PUT", 422)
                a = account(await send(method="GET"))
                assert a["invalid"] is invalid and a["ready"]["image"]["ok"] is (not invalid)
                assert a["balance"] == account(saved)["balance"]
                assert not a["identity"]["management_key"]
    asyncio.run(run())


def test_management_save_does_not_reorder_api_auth(lab):
    async def run():
        async with routes() as send:
            saved = await send(data=add(), status=201)
            path = "/" + saved["created"]
            await send(path + "/activate")
            lab.pause = binding = ("management", threading.Event(), threading.Event())
            save = asyncio.create_task(send(path + "/key", dict(op="attach", mgmt_key=MGMT), "PUT"))
            assert await asyncio.to_thread(binding[1].wait, 3)
            lab.pause = paid = ("completions", threading.Event(), threading.Event())
            lab.errors["completions"] = 401
            translating = asyncio.create_task(asyncio.to_thread(server._to_english_ex, "Während der Verwaltung"))
            assert await asyncio.to_thread(paid[1].wait, 3)
            binding[2].set()
            assert account(await save)["identity"]["management_key"]
            paid[2].set()
            assert (await translating)[1]
            a = account(await send(method="GET"))
            assert a["invalid"] and a["ready"]["image"]["ok"] is False
            assert a["ready"]["translate"]["last_error"]["kind"] == "key_invalid"
    asyncio.run(run())


def test_activation_measures_unknown_after_management_removal(lab):
    async def run():
        async with routes() as send:
            saved = await send(data=add(mgmt_key=MGMT), status=201)
            path = "/" + saved["created"]
            removed = account(await send(path + "/key", dict(op="remove", mgmt_key=None), "PUT"))
            assert removed["measured_at"] and removed["health"]["state"] == "unknown"
            lab.balance = 0
            lab.calls.clear()
            assert (await send(path + "/activate", status=409))["error_code"] == "needs_confirm"
            assert [c[0] for c in lab.calls] == ["key", "credits"]
            snap = await send(method="GET")
            assert snap["providers"]["openrouter"]["active"] == "env-openrouter"
            assert account(snap)["health"]["state"] == "no_balance"
    asyncio.run(run())


def test_paid_auth_success_removes_obsolete_key_repair_instruction(lab):
    async def run():
        async with routes() as send:
            lab.errors["key"] = 401
            assert account(await send("/env-openrouter/refresh"))["invalid"]
            lab.errors.clear()
            assert not server._to_english_ex("Ein neuer Übersetzungsversuch")[1]
            snap = await send(method="GET")
            a = account(snap)
            assert not a["invalid"] and not a["check_error"] and a["stale"]
            assert "veraltet" in a["health"]["text"] and "veraltet" in a["ready"]["image"]["text"]
            assert "error" not in server._integration_view("openrouter", snap["providers"]["openrouter"])
    asyncio.run(run())


def test_repeating_average_at_exact_ceiling_after_ledger_reload(lab):
    lab.balance = 5
    lab.limit = {"limit": 1, "limit_remaining": .32}
    for charge in (.1, .1, .12):
        server._cost_record("openrouter", "image", usd=charge)
    server._costs_persist()
    server._costs_load()
    assert server._costs["days"][server._cost_day()]["openrouter"]["image"]["measured"] == "0.32"

    async def run():
        async with routes() as send:
            snap = await send("/env-openrouter/refresh")
            assert snap["ready"]["image"]["reach"] == 3
    asyncio.run(run())


def test_untrusted_page_header_is_discarded(lab):
    async def run():
        async with routes(OR) as send:
            await send(data=add(), status=201)
            assert "origin" not in server.ai_accounts._doc["audit"][-1]
            assert lab.events[-1][1]["origin"] == ""
    asyncio.run(run())


def test_progress_distinguishes_two_paid_tests_on_same_account(lab):
    async def run():
        async with routes("ac1234567890") as send:
            path = "/env-openrouter/test"
            lab.pause = paused = ("completions", threading.Event(), threading.Event())
            first = asyncio.create_task(send(path, dict(op="private-first", progress_id="a"*20)))
            assert await asyncio.to_thread(paused[1].wait, 3)
            server.ai_accounts.cooldowns["env-openrouter"] -= 15
            lab.pause = None
            second = await send(path, dict(op="private-second", progress_id="b"*20))
            paused[2].set()
            assert (await first)["receipt_id"] != second["receipt_id"]
            progress = [data for event, data in lab.events if event == "ai_test_step"]
            assert [(e["progress_id"], e["step"]) for e in progress] == [
                (p*20, step) for p in ("a", "b") for step in ("check", "credits", "chat")]
            assert "private-" not in str(lab.events)
    asyncio.run(run())


def test_fractional_audio_receipt_and_log(lab, monkeypatch):
    original = lab.open

    def fractional(req):
        result = original(req)
        if hasattr(result, "headers"):
            result.headers["character-cost"] = "3.5" if "text-to-speech" in req.full_url else "6.5"
        return result

    monkeypatch.setattr(lab, "open", fractional)

    async def run():
        async with routes() as send:
            result = await send("/env-elevenlabs/test", dict(op="decimal", progress_id=OR))
            assert result["cost"] == {"amount": 10, "basis": "provider", "unit": "Credits"}
            assert [step["amount"] for step in result["steps"][1:]] == [3.5, 6.5]
            assert server.ai_log[-1]["test_credits"] == 10 and not server.ai_log[-1]["estimated"]
            assert_clean(str(lab.events))
    asyncio.run(run())


def test_management_confirmation_survives_unrelated_refresh(lab):
    async def run():
        async with routes() as send:
            saved = await send(data=add(), status=201)
            path = "/" + saved["created"] + "/key"
            lab.balance = 0
            key = dict(op="attach", mgmt_key=MGMT)
            asked = await send(path, key, "PUT", 409)
            assert asked["error_code"] == "needs_confirm"
            snapshot = await send(method="GET")
            assert snapshot["doc_rev"] == saved["doc_rev"] and snapshot["rev"] > saved["rev"]
            assert not account(snapshot)["identity"]["management_key"]
            await send("/env-elevenlabs/refresh")
            confirmed = await send(path, dict(key, rev=saved["doc_rev"], accept_unready=True), "PUT")
            assert account(confirmed)["identity"]["management_key"]
    asyncio.run(run())


CREDIT_FAILURES = [(False, 401, "invalid_api_key"), (True, 401, "invalid_api_key"),
                   (False, 403, "missing_permissions"), (False, "offline", None)]


@pytest.mark.parametrize("managed,code,status", CREDIT_FAILURES)
def test_credit_failure_role_controls_readiness_and_paid_dispatch(lab, managed, code, status):
    async def run():
        async with routes() as send:
            saved = await send(data=add(mgmt_key=MGMT) if managed else add(), status=201)
            path = "/" + saved["created"]
            lab.errors["credits"] = code
            lab.status["credits"] = status
            lab.calls.clear()
            invalid = not managed and code == 401
            result = await send(path + "/test", dict(op="check"))
            assert [step["state"] for step in result["steps"]] == (
                ["ok", "fail", "skip"] if invalid else ["ok", "warn", "ok"])
            assert ("completions" in [c[0] for c in lab.calls]) is not invalid
            a = account(result["snapshot"])
            assert a["invalid"] is invalid
            assert a["ready"]["image"]["ok"] is (False if invalid else None)
            if invalid:
                assert result["steps"][1]["failure"] == "key_invalid"
                assert (await send(path + "/activate", status=409))["error_code"] == "needs_confirm"
            else:
                assert a["balance"]["role"] == ("management" if managed else "inference")
                assert a["balance"]["failure"] == {401:"key_invalid",403:"permission","offline":"network"}[code]
    asyncio.run(run())


def test_credits_revocation_rejects_candidate_and_cannot_clear_paid_denial(lab):
    async def run():
        async with routes() as send:
            lab.errors["completions"] = 401
            assert server._to_english_ex("Widerruf vor der Guthabenprüfung")[1]
            lab.errors["credits"] = 401
            lab.status["credits"] = "invalid_api_key"
            result = await send("/env-openrouter/refresh")
            assert account(result)["invalid"] and result["ready"]["image"]["ok"] is False
            before = server.ai_accounts.path.read_bytes()
            assert (await send(data=add(), status=422))["error_code"] == "key_rejected"
            assert before == server.ai_accounts.path.read_bytes()
    asyncio.run(run())


@pytest.mark.parametrize("managed,code,status", CREDIT_FAILURES)
@pytest.mark.parametrize("paid_invalid", [False, True])
def test_newer_paid_evidence_during_credits_wins(lab, monkeypatch, managed, code, status, paid_invalid):
    monkeypatch.setattr(server, "_en_cache", {})

    async def run():
        async with routes() as send:
            saved = await send(data=add(mgmt_key=MGMT) if managed else add(), status=201)
            ident = saved["created"]
            await send("/" + ident + "/activate")
            server.ai_accounts.states[ident].refreshed -= 15
            lab.errors["credits"] = code
            lab.status["credits"] = status
            lab.pause = ("credits", threading.Event(), threading.Event())
            async with asyncio.TaskGroup() as group:
                refresh = group.create_task(send("/" + ident + "/refresh"))
                try:
                    assert await asyncio.to_thread(lab.pause[1].wait, 3)
                    if paid_invalid:
                        lab.errors["completions"] = 401
                    assert bool(server._to_english_ex("Neuere Auskunft beim Guthabenabruf")[1]) is paid_invalid
                finally:
                    lab.pause[2].set()
            a = account(refresh.result())
            assert a["invalid"] is paid_invalid
            assert a["ready"]["image"]["ok"] is (False if paid_invalid else None)
    asyncio.run(run())


def test_paid_joiner_receives_current_credits_phase_before_dispatch(lab, monkeypatch):
    reached, _ = observe_join(monkeypatch, "env-openrouter")
    lab.pause = ("credits", threading.Event(), threading.Event())

    async def run():
        async with routes() as send:
            async with asyncio.TaskGroup() as group:
                group.create_task(send("/env-openrouter/refresh"))
                try:
                    assert await asyncio.to_thread(lab.pause[1].wait, 3)
                    group.create_task(send("/env-openrouter/test", dict(op="joined", progress_id="a"*20)))
                    assert await asyncio.to_thread(reached.wait, 3)
                    with server.ai_accounts.transaction():
                        events = [d for e, d in lab.events if e == "ai_test_step"]
                        assert [d["step"] for d in events] == ["check", "credits"]
                finally:
                    lab.pause[2].set()
            assert [d["step"] for e,d in lab.events if e == "ai_test_step" and d["progress_id"] == "a"*20] == [
                "check", "credits", "chat"]
    asyncio.run(run())
