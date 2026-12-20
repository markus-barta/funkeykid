"""Private AI credentials. Only the encrypted document goes to disk (FUNK-152)."""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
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


def _validate(doc, cipher):
    if (doc["version"] != 1 or type(doc["rev"]) is not int or doc["rev"] < 0
            or not isinstance(doc["accounts"], list) or not isinstance(doc["audit"], list)
            or not isinstance(doc["active"], dict) or set(doc["active"]) != set(HOST)
            or doc["kid"] is not None and not isinstance(doc["kid"], str)):
        raise ValueError
    seen = set()
    for a in doc["accounts"]:
        provider, ident = a["provider"], a["id"]
        if (provider not in HOST or not isinstance(ident, str) or not ident or ident in seen
                or not isinstance(a["name"], str) or type(a["created_at"]) is not int
                or a["deleted_at"] is not None and type(a["deleted_at"]) is not int):
            raise ValueError
        seen.add(ident)
        if a["source"] == "env":
            if a["env_var"] != HOST[provider][0] or ident != "env-" + provider:
                raise ValueError
        elif a["source"] == "vault" and doc["kid"]:
            _unseal(cipher, a)
            if "mgmt_ciphertext" in a or "mgmt_nonce" in a:
                if provider != "openrouter":
                    raise ValueError
                _unseal(cipher, a, "mgmt_")
        else:
            raise ValueError
    for provider, ident in doc["active"].items():
        if ident is not None and not any(a["id"] == ident and a["provider"] == provider
                                         and a["deleted_at"] is None for a in doc["accounts"]):
            raise ValueError


@dataclass
class State:
    health: str = "unknown"
    balance: float | None = None
    last_test: int | None = None
    error_code: int | None = None


@dataclass(frozen=True)
class Auth:
    account_id: str
    key: str = field(repr=False)
    headers: dict = field(repr=False)
    state: State = field(repr=False)

    def open(self, request, timeout):
        """Keep credentials off redirects. Charge failures to the account that made the call."""
        for name, value in self.headers.items():
            request.add_unredirected_header(name, value)
        if request.data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            if error.code in (401, 402):
                self.state.health = "error"
                self.state.error_code = error.code
            raise

    def checked(self, content):
        """Reject a credential echoed in a successful provider response before storing it."""
        if isinstance(content, bytes):
            if self.key.encode() in content:
                raise ValueError
        elif self.key in content or re.search(r"\b(?:sk-or-v1-|sk_)[\w-]{6,}", content):
            raise ValueError
        return content

    def tested(self, health, balance=None, code=None):
        self.state.last_test = int(time.time())
        self.state.health = health
        self.state.error_code = code
        if health != "error":
            self.state.balance = balance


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
            doc = json.loads(self.path.read_bytes())
            if keys and doc["kid"] not in (None, keys[2]):
                keys = None
            _validate(doc, keys[0] if keys else None)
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
            atomicwrite.replace(self.path, payload, mode=0o600)
        except OSError:
            # Directory fsync may have failed after the rename.
            if self.path.read_bytes() == payload:
                self._doc = doc
            raise
        self._doc = doc

    def _key(self, account):
        if account["source"] == "env":
            return self._env.get(HOST[account["provider"]][0])
        if self._keys:
            return _unseal(self._keys[0], account)

    def add(self, provider, name, key, management_key=None):
        with self._lock:
            if self.locked:
                raise PermissionError
            if (provider not in HOST or not isinstance(name, str) or not name.strip()
                    or management_key is not None and provider != "openrouter"):
                raise ValueError
            supplied = [key] if management_key is None else [key, management_key]
            if any(not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value) or value in name
                   for value in supplied):
                raise ValueError

            def fingerprint(value):
                return hmac.digest(self._keys[1], value.encode(), hashlib.sha256)

            # Host keys can change. Compare live fingerprints without storing them.
            wanted = {fingerprint(value) for value in supplied}
            if len(wanted) != len(supplied):
                raise ValueError("duplicate key")
            for a in self._doc["accounts"]:
                existing = [self._key(a)]
                if "mgmt_ciphertext" in a:
                    existing.append(_unseal(self._keys[0], a, "mgmt_"))
                if any(value and fingerprint(value) in wanted for value in existing):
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

    def _auth(self, provider):
        with self._lock:
            ident = self._doc["active"][provider]
            if self.locked or ident is None:
                ident, key = "env-" + provider, self._env.get(HOST[provider][0])
            else:
                key = self._key(self._find(ident))
            if not key:
                return None
            headers = {"Authorization": f"Bearer {key}"} if provider == "openrouter" else {"xi-api-key": key}
            return Auth(ident, key, headers, self.states.setdefault(ident, State()))

    def openrouter_auth(self):
        return self._auth("openrouter")

    def elevenlabs_auth(self):
        return self._auth("elevenlabs")
