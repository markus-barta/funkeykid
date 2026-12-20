"""Private on disk, safe through restarts, and independent of the web server."""
import base64
import json
import stat
import threading
import time

import pytest

import aiaccounts as ai

MASTER = base64.b64encode(bytes(range(32))).decode()
HOST = {"OPENROUTER_API_KEY": "sk-or-v1-CANARY-host", "ELEVENLABS_API_KEY": "sk_CANARY-host"}
SECRET = "sk-or-v1-CANARY-saved"
MGMT = "sk-or-v1-CANARY-management"


def start(folder, master=MASTER, host=HOST):
    store = ai.Accounts(folder, threading.RLock(), {**host, "FUNKEYKID_VAULT_KEY": master})
    store.load()
    return store


def read(store):
    return json.loads(store.path.read_bytes())


def test_host_only_then_unlock(tmp_path):
    store = start(tmp_path, None, {})
    assert store.locked and not store.path.exists()
    assert store.openrouter_auth() is None and store.elevenlabs_auth() is None
    store = start(tmp_path, None)
    doc = read(store)
    assert doc["rev"] == 1 and doc["kid"] is None
    assert [a["name"] for a in doc["accounts"]] == [
        "OpenRouter Augmentoring (agm-dev-mba)", "ElevenLabs Augmentoring (dev-hsb1)"]
    for a in doc["accounts"]:
        assert a["source"] == "env" and a["env_var"] in HOST and "ciphertext" not in a
        assert doc["active"][a["provider"]] == a["id"]
    assert store.openrouter_auth().key == HOST["OPENROUTER_API_KEY"]
    assert store.elevenlabs_auth().key == HOST["ELEVENLABS_API_KEY"]
    assert b"CANARY" not in store.path.read_bytes()
    store.path.chmod(0o644)
    store.path.parent.chmod(0o755)
    store = start(tmp_path)
    assert read(store)["rev"] == 2 and read(store)["kid"] and not store.locked
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    assert read(start(tmp_path)) == read(store)


@pytest.mark.parametrize("wrong", [None, "bad!", "MTIz", base64.b64encode(b"x" * 32).decode()])
def test_wrong_or_missing_master_never_rekeys_or_changes_selection(tmp_path, wrong):
    store = start(tmp_path)
    ident = store.add("openrouter", "Test", SECRET, MGMT)
    store.activate(ident)
    original = store.path.read_bytes()
    assert b"CANARY" not in original and MASTER.encode() not in original
    locked = start(tmp_path, wrong)
    assert locked.locked and locked.openrouter_auth().key == HOST["OPENROUTER_API_KEY"]
    assert start(tmp_path, wrong, {}).openrouter_auth() is None
    with pytest.raises(PermissionError):
        locked.add("elevenlabs", "Test", "sk_CANARY")
    assert locked.path.read_bytes() == original
    auth = start(tmp_path).openrouter_auth()
    assert auth.account_id == ident and auth.headers == {"Authorization": f"Bearer {SECRET}"}
    assert "CANARY" not in repr(auth)


def test_separate_fields_and_duplicate_detection(tmp_path):
    store = start(tmp_path)
    store.add("openrouter", "Test", SECRET, MGMT)
    a = read(store)["accounts"][-1]
    assert len(ai._decode(a["nonce"])) == 12 and a["nonce"] != a["mgmt_nonce"]
    assert ai._unseal(ai._derive(MASTER)[0], a, "mgmt_") == MGMT
    for secret in (*HOST.values(), SECRET, MGMT):
        with pytest.raises(ValueError, match="duplicate"):
            store.add("openrouter", "Test", secret)
    with pytest.raises(ValueError):
        store.add("elevenlabs", "Test", "other", MGMT)


@pytest.mark.parametrize("damage", ["field", "id", "provider", "env", "truncated", "structure"])
def test_corrupt_locked_quarantined_and_never_replaced(tmp_path, damage, caplog):
    store = start(tmp_path)
    store.add("openrouter", "Test", SECRET, MGMT)
    doc = read(store)
    a = doc["accounts"][-1]
    if damage == "field":
        a.update(nonce=a["mgmt_nonce"], ciphertext=a["mgmt_ciphertext"])
    elif damage == "id":
        a["id"] = "other"
    elif damage == "provider":
        a["provider"] = "elevenlabs"
        del a["mgmt_ciphertext"], a["mgmt_nonce"]
    elif damage == "env":
        doc["accounts"][0]["env_var"] = "FUNKEYKID_VAULT_KEY"
    elif damage == "structure":
        doc = {"version": 1}
    bad = b'{"CANARY":' if damage == "truncated" else json.dumps(doc).encode()
    store.path.write_bytes(bad)
    for _ in range(2):
        locked = start(tmp_path)
        assert locked.locked and locked.openrouter_auth().key == HOST["OPENROUTER_API_KEY"]
        assert not store.path.exists()
        saved, = store.path.parent.glob("ai-accounts.json.corrupt-*")
        assert saved.read_bytes() == bad
    assert "corrupt" in caplog.text and "CANARY" not in caplog.text


def test_delete_purge_audit_and_revisions(tmp_path, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    store = start(tmp_path)
    ident = store.add("elevenlabs", "Test", "sk_CANARY-new")
    store.activate(ident)
    assert store.elevenlabs_auth().headers == {"xi-api-key": "sk_CANARY-new"}
    store.delete(ident)
    assert store.elevenlabs_auth().key == HOST["ELEVENLABS_API_KEY"]
    with pytest.raises(KeyError):
        store.activate(ident)
    now += ai.RETENTION - 1
    assert read(start(tmp_path))["rev"] == 4 and len(read(store)["accounts"]) == 3
    now += 1
    store = start(tmp_path)
    assert len(read(store)["accounts"]) == 2 and read(store)["rev"] == 5
    store._doc["audit"] = [{"event": "old"}] * 200
    store.add("openrouter", "Test", SECRET)
    doc = read(store)
    assert len(doc["audit"]) == 200 and doc["audit"][-1]["event"] == "add"
    assert b"CANARY" not in store.path.read_bytes()


def test_write_failure_before_and_after_replace(tmp_path, monkeypatch):
    store = start(tmp_path)
    replace = ai.atomicwrite.replace
    for after in (False, True):
        def fail(*args, **kwargs):
            assert store._lock._is_owned()
            if after:
                replace(*args, **kwargs)
            raise OSError
        monkeypatch.setattr(ai.atomicwrite, "replace", fail)
        with pytest.raises(OSError):
            store.add("openrouter", "Test", SECRET)
        assert store._doc == read(store)
