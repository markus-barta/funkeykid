"""FUNK-152 threat model.

The app must never publish or persist its provider keys (host, vault and
management), vault master, ciphertexts or nonces outside the vault.
P1 confines key handling and auth headers to this module and the transport.
Exceptions, repr, logs and errors must keep values private. Source tests
enforce the boundary. P2 admits only typed provider metadata and maps failures
to classifications and local German messages. P3 checks generated text and
bytes for exact known values before publication or persistence. P4 checks
API, SSE and MQTT output as best-effort defense in depth.

User input, uploads, imports, memos, request echoes (including parser errors)
and coincidental matches with ordinary content are outside this model.
Protection is prospective. Earlier data, including an AI-log append racing
key registration, is outside scope except for the historical log migration.
"""
import base64
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import Future
from contextlib import contextmanager
from enum import StrEnum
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


def _master(encoded):
    try:
        master = _decode(encoded)
    except (ValueError, TypeError):
        return None
    return master if len(master) == 32 else None


def _derive(encoded):
    master = _master(encoded)
    if master is None:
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


def sensitive(content, secrets):
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    return any(secret in data for secret in secrets)


class ProtectedData(Exception):
    """Publication refused. Never attach the matching value to the exception."""


def check_output(secrets, *parts):
    """Last check of the actual bytes or strings leaving the process."""
    if any(sensitive(part, secrets) for part in parts):
        log.warning("Ausgabe mit geschützten Daten blockiert.")
        raise ProtectedData


@dataclass(frozen=True)
class SecretSnapshot:
    version: int
    _values: tuple = field(repr=False)

    def contains(self, content):
        return sensitive(content, self._values)

    def check(self, *parts):
        check_output(self._values, *parts)


def _usable_key(provider, value):
    # Accept both opaque tokens and provider-prefixed keys. Reject pasted names,
    # previews, placeholders and credentials for the other provider.
    if not isinstance(value, str):
        return None
    prefix = r"sk-or-v1-" if provider == "openrouter" else r"(?:sk_|xi-)"
    match = re.fullmatch(rf"(?:{prefix}([A-Za-z0-9_-]{{12,}})|([A-Za-z0-9]{{32,}}))", value)
    return value if match and len(set(match[1] or match[2])) >= 6 else None


def _check_key(provider, value):
    if not _usable_key(provider, value):
        raise ValueError("Der Schlüssel hat kein gültiges Format für diesen Anbieter.")


def _validate_name(name, secrets):
    if (not isinstance(name, str) or not name.strip() or sensitive(name, secrets)
            or re.search(r"\b(?:sk-or-v1-|sk_|xi-)\S+", name, re.I)):
        raise ValueError("Der Kontoname darf keinen Schlüssel enthalten.")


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
    decrypted = {}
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
            decrypted[ident] = _usable_key(provider, _unseal(cipher, a))
            if provider == "openrouter" and "mgmt_ciphertext" in a:
                fields.update(("mgmt_ciphertext", "mgmt_nonce"))
                decrypted[ident + "-mgmt"] = _usable_key(provider, _unseal(cipher, a, "mgmt_"))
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

    return decrypted


@dataclass
class State:
    health: str = "unknown"
    balance: float | None = None
    last_test: int | None = None
    error_code: int | None = None
    sequence: int = 0
    _view: dict | None = field(default=None, repr=False)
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
            self._view = None

    def current(self):
        with self._lock:
            return self._view, self.error_code

    def tested(self, sequence, health, balance=None, code=None, view=None):
        with self._lock:
            if sequence != self.sequence:
                return
            self.last_test = int(time.time())
            self.health, self.error_code = health, code
            self._view = view
            if health != "error":
                self.balance = balance


class Failure(StrEnum):
    QUOTA = "quota"
    PAYMENT = "payment"
    ACCOUNT_GONE = "account_gone"
    KEY_INVALID = "key_invalid"
    PERMISSION = "permission"
    RATE_LIMIT = "rate_limit"
    VALIDATION = "validation"
    NETWORK = "network"
    INVALID_RESPONSE = "invalid_response"
    OTHER = "other"


HTTP_KIND = {400: Failure.VALIDATION, 401: Failure.KEY_INVALID, 402: Failure.PAYMENT,
              403: Failure.PERMISSION, 422: Failure.VALIDATION, 429: Failure.RATE_LIMIT}
_PROVIDER_KIND = {
    "quota_exceeded": Failure.QUOTA, "insufficient_quota": Failure.QUOTA, "quota_exhausted": Failure.QUOTA,
    "missing_permissions": Failure.PERMISSION, "voices_read": Failure.PERMISSION,
    "invalid_api_key": Failure.KEY_INVALID, "rate_limit_exceeded": Failure.RATE_LIMIT,
}


ERROR_LIMIT = 4096
JSON_LIMIT = 2 * 1024 * 1024
AUDIO_LIMIT = 16 * 1024 * 1024
IMAGE_LIMIT = 32 * 1024 * 1024  # includes the base64 envelope
_transfers = threading.BoundedSemaphore(32)


# At 128 kbit/s the 16 MiB response budget fits about 17 minutes.
# Aim for <= 8 minutes at ~1,000 characters/min, leaving room for slow
# voices. Duration varies, so the byte limit still applies independently.
TTS_CHAR_LIMIT = {"eleven_v4": 8000, "eleven_flash_v2_5": 8000, "eleven_multilingual_v2": 4000}


class TTSInputError(ValueError):
    """Local validation, safe to show to the parent."""


def check_tts_input(text, model):
    limit = TTS_CHAR_LIMIT.get(model, 4000)
    if len(text) > limit:
        raise TTSInputError(f"Der Text für die Sprachausgabe ist zu lang. Bitte kürze ihn auf höchstens {limit} Zeichen.")


class InvalidAudio(ValueError):
    """The provider returned an unusable recording."""


class ProviderError(urllib.error.HTTPError):
    """Only these local values cross from the transport to the application."""

    def __init__(self, code, kind):
        super().__init__("", code, "", {}, None)
        self.kind = kind


def classify_http_error(error):
    """Consume and close the original stream before releasing the reservation."""
    kind = HTTP_KIND.get(error.code, Failure.OTHER)
    try:
        body = json.loads(error.read(ERROR_LIMIT))
        for obj, field in (("detail", "status"), ("error", "code")):
            item = body.get(obj)
            value = item.get(field) if isinstance(item, dict) else None
            if isinstance(value, str) and value.lower() in _PROVIDER_KIND:
                kind = _PROVIDER_KIND[value.lower()]
                break
    except Exception:
        pass
    finally:
        error.close()
    return ProviderError(error.code, kind)


def _read_body(stream, limit):
    """Bound both declared and streaming responses. A sized HTTPResponse.read
    can return short data without raising IncompleteRead.
    """
    headers = getattr(stream, "headers", None)
    length = headers.get("Content-Length") if headers is not None else None
    if length is not None:
        if not str(length).isascii() or not str(length).isdigit() or int(length) > limit:
            raise ValueError
        length = int(length)
    data = bytearray()
    try:
        while chunk := stream.read(min(65536, limit + 1 - len(data))):
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError
    except http.client.IncompleteRead:
        raise ValueError from None
    if length is not None and len(data) != length:
        raise ValueError
    return bytes(data)


class _ProviderConnection(http.client.HTTPSConnection):
    """One direct HTTPS exchange. No redirects, retries or implicit reconnect."""
    auto_open = 0

    def send(self, data):
        # http.client sends headers and body separately. Check both writes.
        self.before_send()
        super().send(data)


class _Transfer:
    """One absolute deadline for connection, headers, body and close.

    The socket timeout alone resets on each successful socket read. Use a
    bounded number of daemon workers so even a stuck resolver cannot hold
    an account reservation forever. Never wait for a worker on the web loop.
    """
    def __init__(self, auth, request, timeout, limit, prerequisites):
        self.deadline = time.monotonic() + timeout
        self._headers = Future()
        self._body = Future()
        self._stream = None
        self._connection = None
        self._cancelled = threading.Event()
        self._auth = auth
        self._prerequisites = prerequisites
        if not _transfers.acquire(blocking=False):
            raise TimeoutError
        try:
            threading.Thread(target=self._run, args=(auth, request, limit),
                             name="ai-provider", daemon=True).start()
        except BaseException:
            _transfers.release()
            raise
        self.headers = self._wait(self._headers)

    def _remaining(self):
        left = self.deadline - time.monotonic()
        if self._cancelled.is_set() or left <= 0:
            raise TimeoutError
        return left

    def _wait(self, future):
        try:
            return future.result(timeout=self._remaining())
        except TimeoutError:
            self._cancelled.set()
            # Wake a real HTTPResponse blocked in read. A resolver or custom
            # transport without a socket still counts toward the worker cap.
            raw = getattr(getattr(self._stream, "fp", None), "raw", None)
            sock = getattr(self._connection, "sock", None) or getattr(raw, "_sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            raise

    def _before_send(self):
        self._remaining()
        self._auth.store.check_dispatch(self._auth, self._prerequisites)
        self._remaining()  # the account lock may itself have taken time

    def _open(self, request, timeout):
        if request.type != "https":
            raise ValueError
        conn = self._connection = _ProviderConnection(request.host, timeout=timeout)
        conn.before_send = self._before_send
        conn.connect()
        self._before_send()
        conn.request(request.get_method(), request.selector, request.data, dict(request.header_items()))
        return conn.getresponse()

    def _run(self, auth, request, limit):
        try:
            try:
                response = self._open(request, timeout=self._remaining())
                status = getattr(response, "status", 200)
                if status >= 400:
                    raise urllib.error.HTTPError("", status, "", {}, response)
                if status != 200:  # includes redirects, partial content and no content
                    response.close()
                    raise ValueError
            except urllib.error.HTTPError as error:
                if error.code in (401, 402) and auth.test_sequence is None:
                    auth.state.denied(error.code)
                self._stream = error.fp
                self._headers.set_exception(classify_http_error(error))
                return
            with response as stream:
                self._stream = stream
                self._remaining()
                # Signal billing as soon as the answer starts, even if the
                # subsequent body read fails or exceeds the deadline.
                self._headers.set_result(getattr(stream, "headers", None))
                data = _read_body(stream, limit)
            self._body.set_result(data)
        except BaseException as exc:
            target = self._body if self._headers.done() else self._headers
            # HTTP parser exceptions can carry an untrusted status line.
            if isinstance(exc, http.client.HTTPException):
                exc = ValueError()
            elif isinstance(exc, OSError) and not isinstance(exc, TimeoutError):
                exc = ConnectionError()
            target.set_exception(exc)
        finally:
            self._stream = None
            try:
                if self._connection:
                    self._connection.close()
            finally:
                _transfers.release()

    def read(self):
        return self._wait(self._body)


@dataclass(frozen=True)
class Auth:
    account_id: str
    key: str = field(repr=False)
    headers: dict = field(repr=False)
    state: State = field(repr=False)
    provider: str
    store: "Accounts" = field(repr=False)
    test_sequence: int | None = None

    @contextmanager
    def open(self, request, timeout, *, prerequisites=None, limit=JSON_LIMIT):
        """Keep credentials off redirects. Charge failures to the account that made the call."""
        # Do not mutate the caller's request with transport-only credentials.
        request = urllib.request.Request(request.full_url, data=request.data,
                                         headers=dict(request.header_items()), method=request.get_method())
        for name, value in self.headers.items():
            request.add_unredirected_header(name, value)
        if request.data is not None:
            request.add_header("Content-Type", "application/json")
        with self.store.reserve(self, prerequisites):
            transfer = _Transfer(self, request, timeout, limit, prerequisites)
            try:
                yield transfer
            finally:
                # A caller may stop after inspecting only the headers.
                if not transfer._body.done():
                    transfer.read()

    def check_output(self, *parts):
        check_output(self.store.snapshot()._values + (self.key.encode(),), *parts)

    def check_fields(self, values):
        """One snapshot covers every selected field, including the original request key."""
        secrets = self.store.snapshot()._values + (self.key.encode(),)
        if any(sensitive(value, secrets) for value in values):
            raise ValueError

    def audio(self, response):
        data = response.read()
        media = (response.headers or {}).get("Content-Type", "").partition(";")[0].strip().lower()
        if len(data) < 1000 or not (media == "application/octet-stream" or re.fullmatch(r"audio/[a-z0-9.+_-]+", media)):
            raise InvalidAudio
        if not (data.startswith((b"ID3", b"OggS"))
                or data[0] == 0xff and data[1] & 0xe0 == 0xe0
                or data.startswith(b"RIFF") and data[8:12] == b"WAVE"):
            raise InvalidAudio
        return self.checked(data)

    def checked(self, content):
        self.check_fields((content,))
        return content

    def tested(self, health, balance=None, code=None, view=None):
        with self.store._lock:
            if self.store._selected(self.provider) == self.account_id:
                self.state.tested(self.test_sequence, health, balance, code, view)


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
        self._inflight = {}
        self._decrypted = {}
        self._stored = ()
        self._snapshot_lock = threading.Lock()
        self._snapshot = SecretSnapshot(0, ())
        self._snapshot_inputs = None
        self.on_secrets_changed = None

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
            self._decrypted, self._stored = self._validate_document(doc, keys, loading=True)
            # A host key may have changed since a valid document was saved.
            # Configuration conflicts must never move that document aside.
            host = self._host_secrets()
            if any(sensitive(a["name"], host) for a in doc["accounts"]):
                log.warning("AI vault configuration conflict, locked.")
                self._doc, self._keys = doc, None
                return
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
            if self._host_key(provider) and not any(a["id"] == ident for a in accounts):
                accounts.append(dict(id=ident, provider=provider, name=name, source="env",
                                     env_var=var, created_at=now, deleted_at=None))
                active[provider] = active[provider] or ident
        if accounts != doc["accounts"] or (keys and not doc["kid"]):
            try:
                self._save(accounts, active, "initialize")
            except ValueError:
                # A conflict with a proposed host import is not corruption of the file.
                log.warning("AI vault host import refused.")
        self.purge()

    def _save(self, accounts, active, event, ident=None):
        """The caller holds the settings RLock. Publish a new snapshot only after replacement."""
        audit = self._doc["audit"] + [dict(at=int(time.time()), event=event, id=ident)]
        doc = dict(self._doc, rev=self._doc["rev"] + 1, accounts=accounts, active=active,
                   kid=self._keys[2] if self._keys else None, audit=audit[-200:])
        decrypted, stored = self._validate_document(doc, self._keys)
        payload = json.dumps(doc, ensure_ascii=False).encode()
        try:
            atomicwrite.replace(self.path, payload, mode=0o600, require_atomic=True)
        except OSError:
            # Directory fsync may have failed after the rename.
            if self.path.exists() and self.path.read_bytes() == payload:
                self._publish(doc, decrypted, stored)
            raise
        self._publish(doc, decrypted, stored)

    def _publish(self, doc, decrypted, stored):
        self._doc, self._decrypted, self._stored = doc, decrypted, stored
        self.snapshot()

    def _host_key(self, provider):
        return _usable_key(provider, self._env.get(HOST[provider][0]))

    def _credentials(self):
        values = [self._host_key(provider) for provider in HOST]
        values.extend(self._decrypted.values())
        return [v for v in values if v]

    def _host_inputs(self):
        return tuple(self._env.get(var) for var, _ in HOST.values()) + (self._env.get("FUNKEYKID_VAULT_KEY"),)

    def _host_secrets(self, inputs=None):
        *providers, encoded = inputs or self._host_inputs()
        values = tuple(v.encode() for p, v in zip(HOST, providers) if _usable_key(p, v))
        raw = _master(encoded)
        return values + (encoded.encode(), raw) if raw is not None else values

    def _validate_document(self, doc, keys, *, loading=False):
        # Decrypt once per revision. Check relationships in BOTH directions:
        # a new key could already occur in an older account's name.
        decrypted = _validate(doc, keys[0] if keys else None)
        stored = [v.encode() for v in decrypted.values() if v]
        for account in doc["accounts"]:
            for field in ("ciphertext", "nonce", "mgmt_ciphertext", "mgmt_nonce"):
                if field in account:
                    stored.append(account[field].encode())
        secrets = tuple(stored) if loading else self._host_secrets() + tuple(stored)
        for account in doc["accounts"]:
            _validate_name(account["name"], secrets)
        return decrypted, tuple(stored)

    @property
    def secret_version(self):
        return self._snapshot.version

    def snapshot(self):
        """Readers never take the settings lock or wait for filesystem work."""
        changed = False
        with self._snapshot_lock:
            inputs = self._host_inputs()
            stored = self._stored
            sources = (inputs, stored)
            if self._snapshot_inputs != sources:
                updated = self._host_secrets(inputs) + stored
                self._snapshot_inputs = sources
                if updated != self._snapshot._values:
                    self._snapshot = SecretSnapshot(self.secret_version + 1, updated)
                    changed = True
            snapshot = self._snapshot
        if changed and self.on_secrets_changed:
            self.on_secrets_changed(snapshot)
        return snapshot

    def check_output(self, *parts):
        self.snapshot().check(*parts)

    @contextmanager
    def provider_commit(self, *parts):
        """Check immutable output off-lock. Account changes and the final
        commit are ordered by the same lock. Never do network I/O here.
        """
        while True:
            checked = self.snapshot()
            checked.check(*parts)
            with self._lock:
                if checked.version != self.snapshot().version:
                    continue
                yield
                return

    def save_provider_file(self, path, payload):
        with self.provider_commit(payload):
            atomicwrite.replace(path, payload, require_atomic=True)

    def contains_secret(self, text):
        return self.snapshot().contains(text)

    def rename(self, ident, name):
        with self._lock:
            if self.locked:
                raise PermissionError
            target = self._find(ident)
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
                raise ValueError("Der Schlüssel hat kein gültiges Format.")

            def fingerprint(value):
                return hmac.digest(self._keys[1], value.encode(), hashlib.sha256)

            # Host keys can change. Compare live fingerprints without storing them.
            existing = self._credentials()
            fingerprints = [fingerprint(value) for value in existing]
            duplicate = False
            for value in supplied:
                wanted = fingerprint(value)
                for other in fingerprints:
                    duplicate |= hmac.compare_digest(wanted, other)
                fingerprints.append(wanted)
            if duplicate:
                raise ValueError("Dieser Schlüssel ist bereits hinterlegt.")
            for value in supplied:
                _check_key(provider, value)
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
            deleted = max(target["created_at"], int(time.time()))
            accounts = [dict(a, deleted_at=deleted) if a["id"] == ident else a for a in self._doc["accounts"]]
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
            keep = [a for a in self._doc["accounts"]
                    if a["deleted_at"] is None or a["deleted_at"] > cutoff or a["id"] in self._inflight]
            if len(keep) != len(self._doc["accounts"]):
                self._save(keep, self._doc["active"], "purge")

    def _selected(self, provider):
        ident = self._doc["active"][provider]
        if self.locked or ident is None or ident == "env-" + provider:
            return "env-" + provider if self._host_key(provider) else None
        return ident if self._decrypted.get(ident) else None

    def bind(self):
        """Bind provider IDs at enqueue, including optional translation and all bulk retries.
        A switch affects future jobs only. Resolve each credential just before dispatch,
        without holding the write lock over the network or falling back after deletion.
        """
        with self._lock:
            return {provider: self._selected(provider) for provider in HOST}

    def _resolve(self, provider, ident):
        if ident == "env-" + provider:
            key = self._host_key(provider)
        else:
            try:
                account = self._find(ident)
            except KeyError:
                raise AccountUnavailable from None
            if account["provider"] != provider:
                raise AccountUnavailable
            key = self._decrypted.get(ident) if self._keys else None
        if not key:
            raise AccountUnavailable
        return key

    def current_status(self):
        """Take both active selections and their latest health views together."""
        with self._lock:
            result = {}
            for provider in HOST:
                ident = self._selected(provider)
                result[provider] = self.states.setdefault(ident, State()).current() if ident else None
            return result

    def preflight_sound(self, bound):
        """Both accounts stay prerequisites even when translation is cached.
        Only jobs bound without OpenRouter may skip it.
        """
        with self._lock:
            self._resolve("elevenlabs", bound["elevenlabs"])
            if bound["openrouter"] is not None:
                self._resolve("openrouter", bound["openrouter"])

    def check_dispatch(self, auth, prerequisites):
        with self._lock:
            if self._resolve(auth.provider, auth.account_id) != auth.key:
                raise AccountUnavailable
            if prerequisites is not None:
                self.preflight_sound(prerequisites)

    @contextmanager
    def reserve(self, auth, prerequisites=None):
        """Deletion blocks new reservations and unsent writes. A response
        already in flight may finish. Never hold the settings lock over I/O.
        """
        ident = auth.account_id
        with self._lock:
            self.check_dispatch(auth, prerequisites)
            self._inflight[ident] = self._inflight.get(ident, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                self._inflight[ident] -= 1
                if not self._inflight[ident]:
                    del self._inflight[ident]

    def _auth(self, provider, bound, test):
        with self._lock:
            ident = self._selected(provider) if bound is None else bound[provider]
            if ident is None:
                return None
            key = self._resolve(provider, ident)
            headers = {"Authorization": f"Bearer {key}"} if provider == "openrouter" else {"xi-api-key": key}
            state = self.states.setdefault(ident, State())
            return Auth(ident, key, headers, state, provider, self, state.start_test() if test else None)

    def openrouter_auth(self, bound=None, *, test=False):
        return self._auth("openrouter", bound, test)

    def elevenlabs_auth(self, bound=None, *, test=False):
        return self._auth("elevenlabs", bound, test)
