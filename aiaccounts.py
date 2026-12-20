"""Private AI credentials. Only the encrypted document goes to disk (FUNK-152)."""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

import atomicwrite

HOST = {
    "openrouter": ("OPENROUTER_API_KEY", "OpenRouter Augmentoring (agm-dev-mba)"),
    "elevenlabs": ("ELEVENLABS_API_KEY", "ElevenLabs Augmentoring (dev-hsb1)"),
}
RETENTION = 7 * 86400
log = logging.getLogger(__name__)


def _decode(value):
    return base64.b64decode(value, validate=True)


def _derive(encoded):
    try:
        master = _decode(encoded)
    except (ValueError, TypeError):
        return None
    if len(master) != 32:
        return None

    def derive(purpose):
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                    info=b"funkeykid/ai-accounts/v1/" + purpose).derive(master)

    return AESGCM(derive(b"seal")), derive(b"fingerprint"), derive(b"kid")[:16].hex()


def _aad(account, field):
    return f"{account['provider']}|{account['id']}|{field}".encode()


def _seal(cipher, account, key, prefix=""):
    nonce = os.urandom(12)
    encrypted = cipher.encrypt(nonce, key.encode(), _aad(account, prefix + "ciphertext"))
    return {prefix + "ciphertext": base64.b64encode(encrypted).decode(),
            prefix + "nonce": base64.b64encode(nonce).decode()}


def _unseal(cipher, account, prefix=""):
    nonce = _decode(account[prefix + "nonce"])
    encrypted = _decode(account[prefix + "ciphertext"])
    if len(nonce) != 12 or len(encrypted) <= 16:
        raise ValueError
    if cipher is not None:
        return cipher.decrypt(nonce, encrypted, _aad(account, prefix + "ciphertext")).decode()


def _empty():
    return {"version": 1, "rev": 0, "kid": None, "active": dict.fromkeys(HOST), "accounts": [], "audit": []}


# Drop the entire field, including any suffix following a masked prefix. The same
# prefixes cover full keys, short previews and either spelling of the ellipsis.
_CREDENTIAL = re.compile(
    r"sk-or-v1-|xi_api_key_preview|\bBearer\s+\S+|(?:sk_|xi-)\S*(?:…|\.\.\.)"
    r"|\b(?:sk_|xi-)[a-z0-9_-]{3,}", re.I)


def sensitive(text, secrets=()):
    return bool(_CREDENTIAL.search(text)) or any(key and key in text for key in secrets)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _timestamp(value):
    return type(value) is int and value >= 0


def _id(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value)


def _validate(doc, cipher):
    if (not isinstance(doc, dict) or doc.keys() != _empty().keys()
            or type(doc["version"]) is not int or doc["version"] != 1
            or type(doc["rev"]) is not int or doc["rev"] < 0
            or not isinstance(doc["accounts"], list) or not isinstance(doc["audit"], list)
            or len(doc["audit"]) != min(doc["rev"], 200)
            or not isinstance(doc["active"], dict) or set(doc["active"]) != set(HOST)
            or doc["kid"] is not None and not _id(doc["kid"])):
        raise ValueError
    seen = {}
    common = {"provider", "id", "source", "name", "created_at", "deleted_at"}
    for a in doc["accounts"]:
        provider, ident, deleted = a["provider"], a["id"], a["deleted_at"]
        if (provider not in HOST or ident in seen or not isinstance(a["name"], str)
                or not a["name"].strip() or not _timestamp(a["created_at"])
                or deleted is not None and (not _timestamp(deleted) or deleted < a["created_at"])):
            raise ValueError
        seen[ident] = a
        if a["source"] == "env":
            if (set(a) != common | {"env_var"} or a["env_var"] != HOST[provider][0]
                    or ident != "env-" + provider or deleted is not None):
                raise ValueError
        elif a["source"] == "vault" and doc["kid"] and _id(ident):
            fields = common | {"ciphertext", "nonce"}
            _unseal(cipher, a)
            if provider == "openrouter" and "mgmt_ciphertext" in a:
                fields.update(("mgmt_ciphertext", "mgmt_nonce"))
                _unseal(cipher, a, "mgmt_")
            if set(a) != fields:
                raise ValueError
        else:
            raise ValueError
    for provider, ident in doc["active"].items():
        if ident is not None and (seen[ident]["provider"] != provider or seen[ident]["deleted_at"] is not None):
            raise ValueError
    for row in doc["audit"]:
        if (not isinstance(row, dict) or set(row) != {"event", "id", "at"} or not _timestamp(row["at"])):
            raise ValueError
        event, ident = row["event"], row["id"]
        # A purged account can still have events in the last 200 changes.
        if event in ("initialize", "purge"):
            if ident is not None:
                raise ValueError
        elif event in ("add", "delete", "activate", "rename"):
            if not _id(ident) and not (event in ("activate", "rename") and ident in seen):
                raise ValueError
        else:
            raise ValueError


@dataclass
class State:
    health: str = "unknown"
    balance: float | None = None
    last_test: int | None = None
    error_code: int | None = None
    sequence: int = 0
    _lock: object = field(default_factory=threading.Lock, repr=False)

    def start_test(self):
        with self._lock:
            self.sequence += 1
            return self.sequence

    def denied(self, code):
        # A paid denial has priority at receipt, even over checks started while it was in flight.
        with self._lock:
            self.sequence += 1
            self.health, self.error_code = "error", code

    def tested(self, sequence, health, balance=None, code=None):
        with self._lock:
            if sequence != self.sequence:
                return
            self.last_test = int(time.time())
            self.health, self.error_code = health, code
            if health != "error":
                self.balance = balance


@dataclass(frozen=True)
class Auth:
    account_id: str
    key: str = field(repr=False)
    headers: dict = field(repr=False)
    state: State = field(repr=False)
    test_sequence: int | None = None

    def open(self, request, timeout):
        """Keep credentials off redirects. Charge failures to the account that made the call."""
        for name, value in self.headers.items():
            request.add_unredirected_header(name, value)
        if request.data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            if error.code in (401, 402) and self.test_sequence is None:
                self.state.denied(error.code)
            raise

    def checked(self, content):
        """Reject a credential echoed in a successful provider response before storing it."""
        text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
        if sensitive(text, (self.key,)):
            raise ValueError
        return content

    def tested(self, health, balance=None, code=None):
        self.state.tested(self.test_sequence, health, balance, code)


class AccountUnavailable(Exception):
    """The selected credential disappeared before a paid dispatch."""


class Accounts:
    def __init__(self, data_dir, lock, environ=None):
        self.path = Path(data_dir) / ".vault" / "ai-accounts.json"
        self._lock = lock
        self._env = os.environ if environ is None else environ
        self._doc = _empty()
        self._keys = None
        self.states = {}

    @property
    def locked(self):
        return self._keys is None

    def load(self):
        """Called once at startup. Never initialize over unreadable data, even on restart."""
        with self._lock:
            try:
                self._load()
            except (ValueError, TypeError, KeyError, InvalidTag, RecursionError):
                self._keys = None
                self._doc = _empty()
                log.warning("AI vault corrupt, locked. Using host credentials only.")
                try:
                    self.path.rename(self.path.with_name(f"{self.path.name}.corrupt-{time.time_ns()}"))
                except OSError:
                    log.warning("Could not move corrupt AI vault aside.")
            except OSError:
                self._keys = None
                log.warning("AI vault unavailable, locked. Using host credentials only.")

    def _load(self):
        folder = self.path.parent
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink() or self.path.is_symlink():
            raise OSError
        folder.chmod(0o700)
        atomicwrite.purge_temp_files(self.path)
        keys = _derive(self._env.get("FUNKEYKID_VAULT_KEY"))
        if self.path.exists():
            self.path.chmod(0o600)
            doc = json.loads(self.path.read_bytes(), object_pairs_hook=_unique_object)
            if keys and doc["kid"] not in (None, keys[2]):
                keys = None
            _validate(doc, keys[0] if keys else None)
            credentials = self._credentials(doc, keys)
            for account in doc["accounts"]:
                self._validate_name(account["name"], credentials)
        elif any(folder.glob(self.path.name + ".corrupt-*")):
            log.warning("AI vault awaiting recovery, locked.")
            return
        else:
            doc = _empty()
        self._doc, self._keys = doc, keys
        if doc["kid"] and not keys:
            return
        accounts, active = list(doc["accounts"]), dict(doc["active"])
        now = int(time.time())
        for provider, (var, name) in HOST.items():
            ident = "env-" + provider
            if self._env.get(var) and not any(a["id"] == ident for a in accounts):
                accounts.append(dict(id=ident, provider=provider, name=name, source="env",
                                     env_var=var, created_at=now, deleted_at=None))
                active[provider] = active[provider] or ident
        if accounts != doc["accounts"] or (keys and not doc["kid"]):
            self._save(accounts, active, "initialize")
        self.purge()

    def _save(self, accounts, active, event, ident=None):
        """The caller holds the settings RLock. Publish a new snapshot only after replacement."""
        audit = self._doc["audit"] + [dict(at=int(time.time()), event=event, id=ident)]
        doc = dict(self._doc, rev=self._doc["rev"] + 1, accounts=accounts, active=active,
                   kid=self._keys[2] if self._keys else None, audit=audit[-200:])
        payload = json.dumps(doc, ensure_ascii=False).encode()
        try:
            atomicwrite.replace(self.path, payload, mode=0o600, require_atomic=True)
        except OSError:
            # Directory fsync may have failed after the rename.
            if self.path.exists() and self.path.read_bytes() == payload:
                self._doc = doc
            raise
        self._doc = doc

    def _key(self, account):
        if account["source"] == "env":
            return self._env.get(HOST[account["provider"]][0])
        if self._keys:
            return _unseal(self._keys[0], account)

    def _credentials(self, doc, keys):
        values = [self._env.get(var) for var, _ in HOST.values()]
        if keys:
            for a in doc["accounts"]:
                if a["source"] == "vault":
                    values.append(_unseal(keys[0], a))
                    if "mgmt_ciphertext" in a:
                        values.append(_unseal(keys[0], a, "mgmt_"))
        return [v for v in values if v]

    def contains_secret(self, text):
        with self._lock:
            credentials = self._credentials(self._doc, self._keys)
            credentials.append(self._env.get("FUNKEYKID_VAULT_KEY"))
        return sensitive(text, credentials)

    def _validate_name(self, name, credentials):
        if (not isinstance(name, str) or not name.strip() or sensitive(name, credentials)
                or self._env.get("FUNKEYKID_VAULT_KEY") and self._env["FUNKEYKID_VAULT_KEY"] in name):
            raise ValueError
        name.encode("utf-8")

    def rename(self, ident, name):
        with self._lock:
            if self.locked:
                raise PermissionError
            target = self._find(ident)
            self._validate_name(name, self._credentials(self._doc, self._keys))
            accounts = [dict(a, name=name) if a is target else a for a in self._doc["accounts"]]
            self._save(accounts, self._doc["active"], "rename", ident)

    def add(self, provider, name, key, management_key=None):
        with self._lock:
            if self.locked:
                raise PermissionError
            if (provider not in HOST
                    or management_key is not None and provider != "openrouter"):
                raise ValueError
            supplied = [key] if management_key is None else [key, management_key]
            if any(not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value)
                   for value in supplied):
                raise ValueError

            def fingerprint(value):
                return hmac.digest(self._keys[1], value.encode(), hashlib.sha256)

            # Host keys can change. Compare live fingerprints without storing them.
            existing = self._credentials(self._doc, self._keys)
            self._validate_name(name, existing + supplied)
            fingerprints = [fingerprint(value) for value in existing]
            duplicate = False
            for value in supplied:
                wanted = fingerprint(value)
                for other in fingerprints:
                    duplicate |= hmac.compare_digest(wanted, other)
                fingerprints.append(wanted)
            if duplicate:
                raise ValueError("duplicate key")
            account = dict(id=uuid.uuid4().hex, provider=provider, name=name, source="vault",
                           created_at=int(time.time()), deleted_at=None)
            account.update(_seal(self._keys[0], account, key))
            if management_key:
                account.update(_seal(self._keys[0], account, management_key, "mgmt_"))
            self._save(self._doc["accounts"] + [account], self._doc["active"], "add", account["id"])
            return account["id"]

    def _find(self, ident):
        for a in self._doc["accounts"]:
            if a["id"] == ident and a["deleted_at"] is None:
                return a
        raise KeyError

    def activate(self, ident):
        with self._lock:
            if self.locked:
                raise PermissionError
            a = self._find(ident)
            active = {**self._doc["active"], a["provider"]: ident}
            self._save(self._doc["accounts"], active, "activate", ident)

    def delete(self, ident):
        with self._lock:
            target = self._find(ident)
            if self.locked or target["source"] != "vault":
                raise PermissionError
            accounts = [dict(a, deleted_at=int(time.time())) if a["id"] == ident else a for a in self._doc["accounts"]]
            active = dict(self._doc["active"])
            provider = target["provider"]
            if active[provider] == ident:
                active[provider] = next((a["id"] for a in accounts if a["provider"] == provider and a["source"] == "env"), None)
            self._save(accounts, active, "delete", ident)
            self.states.pop(ident, None)

    def purge(self):
        with self._lock:
            if self.locked:
                return
            cutoff = time.time() - RETENTION
            keep = [a for a in self._doc["accounts"] if a["deleted_at"] is None or a["deleted_at"] > cutoff]
            if len(keep) != len(self._doc["accounts"]):
                self._save(keep, self._doc["active"], "purge")

    def _selected(self, provider):
        ident = self._doc["active"][provider]
        if self.locked or ident is None or ident == "env-" + provider:
            return "env-" + provider if self._env.get(HOST[provider][0]) else None
        return ident

    def bind(self):
        """Bind provider IDs at enqueue, including optional translation and all bulk retries.
        A switch affects future jobs only. Resolve each credential just before dispatch,
        without holding the write lock over the network or falling back after deletion.
        """
        with self._lock:
            return {provider: self._selected(provider) for provider in HOST}

    def _auth(self, provider, bound, test):
        with self._lock:
            ident = self._selected(provider) if bound is None else bound[provider]
            if ident is None:
                return None
            if ident == "env-" + provider:
                key = self._env.get(HOST[provider][0])
            else:
                try:
                    account = self._find(ident)
                except KeyError:
                    raise AccountUnavailable from None
                if account["provider"] != provider:
                    raise AccountUnavailable
                key = self._key(account)
            if not key:
                raise AccountUnavailable
            headers = {"Authorization": f"Bearer {key}"} if provider == "openrouter" else {"xi-api-key": key}
            state = self.states.setdefault(ident, State())
            return Auth(ident, key, headers, state, state.start_test() if test else None)

    def openrouter_auth(self, bound=None, *, test=False):
        return self._auth("openrouter", bound, test)

    def elevenlabs_auth(self, bound=None, *, test=False):
        return self._auth("elevenlabs", bound, test)
