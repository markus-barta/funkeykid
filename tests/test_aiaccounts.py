"""Private on disk, safe through restarts, and independent of the web server."""
import base64
import json
import stat
import threading
import time

import pytest

import aiaccounts as ai

MASTER = base64.b64encode(bytes(range(32))).decode()
HOST = {"OPENROUTER_API_KEY": "sk-or-v1-CANARY-host-123", "ELEVENLABS_API_KEY": "sk_CANARY-host-123"}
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
    before, rev = store.path.read_bytes(), read(store)["rev"]
    restarted = start(tmp_path)
    assert restarted.path.read_bytes() == before and read(restarted)["rev"] == rev


@pytest.mark.parametrize("wrong", [None, "bad!", "MTIz", "dev", "x", base64.b64encode(b"x" * 32).decode()])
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
        with pytest.raises(ValueError, match="bereits hinterlegt"):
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
    ident = store.add("elevenlabs", "Test", "sk_CANARY-new-123")
    store.activate(ident)
    assert store.elevenlabs_auth().headers == {"xi-api-key": "sk_CANARY-new-123"}
    store.delete(ident)
    assert store.elevenlabs_auth().key == HOST["ELEVENLABS_API_KEY"]
    with pytest.raises(KeyError):
        store.activate(ident)
    now += ai.RETENTION - 1
    assert read(start(tmp_path))["rev"] == 4 and len(read(store)["accounts"]) == 3
    now += 1
    store = start(tmp_path)
    assert len(read(store)["accounts"]) == 2 and read(store)["rev"] == 5
    store._doc["audit"] = [dict(event="initialize", at=now, id=None)] * 200
    store._doc["rev"] = 200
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


@pytest.mark.parametrize("damage", ["version", "audit", "event", "timestamp", "deleted", "duplicate", "nested",
                                    "source", "kid", "active", "name", "extra", "mgmt", "date"])
def test_invalid_schema_quarantined_before_host_import(tmp_path, damage):
    store = start(tmp_path, host={})
    store.add("elevenlabs", "Voice", "sk_CANARY-new-123")
    doc = read(store)
    a = doc["accounts"][0]
    if damage == "version":
        doc["version"] = True
    elif damage == "audit":
        doc["audit"][0] = None
    elif damage == "event":
        doc["audit"][0]["event"] = "unknown"
    elif damage == "timestamp":
        doc["audit"][0]["at"] = False
    elif damage == "deleted":
        doc["accounts"].append(dict(id="env-elevenlabs", provider="elevenlabs", name="Host", source="env",
                                    env_var="ELEVENLABS_API_KEY", created_at=1, deleted_at=2))
    elif damage == "source":
        a["env_var"] = "ELEVENLABS_API_KEY"
    elif damage == "kid":
        doc["kid"] = "bad-id"
    elif damage == "active":
        doc["active"]["openrouter"] = a["id"]
    elif damage == "name":
        a["name"] = "sk-or-v1-abc...xyz"
    elif damage == "extra":
        doc["extra"] = True
    elif damage == "mgmt":
        a["mgmt_nonce"] = a["nonce"]
    elif damage == "date":
        a["deleted_at"] = 1
    raw = json.dumps(doc)
    if damage == "duplicate":
        raw = raw[:-1] + ', "accounts":[]}'
    elif damage == "nested":
        raw = raw.replace('"name":', '"name":"first", "name":')
    store.path.write_text(raw)
    assert start(tmp_path).locked and not store.path.exists()
    saved, = store.path.parent.glob("*.corrupt-*")
    assert saved.read_bytes() == raw.encode()


def test_add_and_rename_never_store_known_credentials(tmp_path):
    store = start(tmp_path, host={"OPENROUTER_API_KEY": "01234abcdef56789" * 2})
    ident = store.add("openrouter", "Router", "0123456789abcdef" * 2, "fedcba9876543210" * 2)
    before = store.path.read_bytes()
    for secret in ("0123456789abcdef" * 2, "01234abcdef56789" * 2, "fedcba9876543210" * 2, MASTER, "sk_abc…xyz", "sk-or-v1-a...b", "xi-a...x"):
        with pytest.raises(ValueError):
            store.add("openrouter", "My " + secret, SECRET)
        with pytest.raises(ValueError):
            store.rename(ident, "My " + secret)
        assert store.path.read_bytes() == before
    store.rename(ident, "Renamed")
    assert start(tmp_path)._find(ident)["name"] == "Renamed"


def test_duplicate_comparisons_cover_all_credentials(tmp_path, monkeypatch):
    store = start(tmp_path)
    store.add("openrouter", "Router", SECRET, MGMT)
    compare = ai.hmac.compare_digest
    calls = []
    monkeypatch.setattr(ai.hmac, "compare_digest", lambda a, b: calls.append((len(a), len(b))) or compare(a, b))
    for value in (*HOST.values(), SECRET, MGMT):
        calls.clear()
        with pytest.raises(ValueError, match="bereits hinterlegt"):
            store.add("openrouter", "Second", value, "extra")
        assert calls == [(32, 32)] * 9


def test_busy_vault_never_truncates_even_if_next_write_fails(tmp_path, monkeypatch):
    import errno
    store = start(tmp_path)
    before = store.path.read_bytes()
    original = ai.os.replace

    def busy(*args):
        raise OSError(errno.EBUSY, "busy")

    def full(*args):
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(ai.os, "replace", busy)
    with pytest.raises(OSError) as exc:
        store.add("openrouter", "Router", SECRET)
    assert exc.value.errno == errno.EBUSY
    monkeypatch.setattr(ai.os, "replace", original)
    monkeypatch.setattr(ai.os, "fsync", full)
    with pytest.raises(OSError) as exc:
        store.add("openrouter", "Router", SECRET)
    assert exc.value.errno == errno.ENOSPC
    assert store.path.read_bytes() == before and store._doc == read(store)


def test_reverse_name_collision_and_backwards_clock(tmp_path, monkeypatch):
    store = start(tmp_path)
    future = "abc123ef" * 4
    ident = store.add("openrouter", "Router " + future, SECRET)
    before, rev = store.path.read_bytes(), store._doc["rev"]
    for key in (future, "ElevenLabs", "a" * 32, "sk_" + "a" * 32, "sk-or-v1-CANARY-wrong"):
        with pytest.raises(ValueError, match="Schlüssel"):
            store.add("elevenlabs", "Voice", key)
        assert (store.path.read_bytes(), store._doc["rev"]) == (before, rev)
    with pytest.raises(ValueError, match="Kontoname"):
        store.add("openrouter", "Router", MGMT, future)
    assert (store.path.read_bytes(), store._doc["rev"]) == (before, rev)
    monkeypatch.setattr(ai.time, "time", lambda: 5)
    store.delete(ident)
    deleted = read(store)["accounts"][-1]
    assert deleted["created_at"] == deleted["deleted_at"]
    before = store.path.read_bytes()
    assert not start(tmp_path).locked and store.path.read_bytes() == before


def test_output_checks_snapshot_all_secrets_without_decrypting(tmp_path, monkeypatch):
    store = start(tmp_path)
    store.add("openrouter", "Router", SECRET, MGMT)
    auth = store.elevenlabs_auth()
    row = read(store)["accounts"][-1]
    monkeypatch.setattr(ai, "_unseal", lambda *args: pytest.fail("decryption during publication"))
    for value in (SECRET, MGMT, MASTER, *HOST.values(), row["nonce"], row["mgmt_nonce"],
                  row["ciphertext"], row["mgmt_ciphertext"]):
        for content in ("words " + value, b"\xff" + value.encode()):
            with pytest.raises(ValueError):
                auth.checked(content)
    with pytest.raises(ValueError):
        auth.checked(b"\xff" + base64.b64decode(MASTER))
    store._env.pop("ELEVENLABS_API_KEY")
    with pytest.raises(ValueError):
        auth.checked(HOST["ELEVENLABS_API_KEY"])


def test_changed_host_configuration_cannot_quarantine_a_valid_document(tmp_path):
    store = start(tmp_path)
    future = "deadbeef12345678" * 2
    store.rename("env-openrouter", "Router " + future)
    before = store.path.read_bytes()
    conflict = start(tmp_path, host={"OPENROUTER_API_KEY": future})
    assert conflict.locked and conflict.path.read_bytes() == before
    assert not list(store.path.parent.glob("*.corrupt-*"))
    assert not start(tmp_path).locked


def test_snapshot_is_reused_until_credentials_change(tmp_path):
    store = start(tmp_path)
    first, version = store.snapshot(), store.secret_version
    store.rename("env-openrouter", "Renamed")
    assert store.snapshot() is first and store.secret_version == version
    ident = store.add("openrouter", "Router", SECRET)
    second = store.snapshot()
    assert second.contains(SECRET) and store.secret_version == version + 1
    store.activate(ident)
    assert store.snapshot() is second


@pytest.mark.parametrize("bad", ["x", "a", "dev", " ", "placeholder"])
def test_implausible_host_keys_are_unconfigured(tmp_path, bad):
    store = start(tmp_path, host=dict.fromkeys(HOST, bad))
    assert not store.openrouter_auth() and not store.elevenlabs_auth()
    assert not read(store)["accounts"]
    assert not store.contains_secret("Taxi-Hupe... Maxi-Cosi… dev placeholder")


@pytest.mark.parametrize("field", ["", "mgmt_"])
def test_legacy_short_key_is_ignored_without_rewriting_vault(tmp_path, field):
    store = start(tmp_path)
    ident = store.add("openrouter", "Router", SECRET, MGMT)
    store.activate(ident)
    doc = read(store)
    row = doc["accounts"][-1]
    row.update(ai._seal(ai._derive(MASTER)[0], row, "x", field))
    original = json.dumps(doc).encode()
    store.path.write_bytes(original)
    restored = start(tmp_path)
    assert not restored.locked and restored.path.read_bytes() == original
    assert not restored.contains_secret("Taxi-Hupe...")
    assert restored.contains_secret(row[field + "nonce"])
    assert restored.contains_secret(row[field + "ciphertext"])
    if field:
        assert restored.openrouter_auth().key == SECRET
    else:
        assert restored.openrouter_auth() is None and restored.bind()["openrouter"] is None
        assert restored.contains_secret(MGMT)
    assert "CANARY" not in repr(restored.snapshot())
