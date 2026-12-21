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
import itertools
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
from contextvars import ContextVar
from enum import StrEnum
from dataclasses import dataclass, field, replace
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
_page = ContextVar("account_page", default="")
_PAGE_ID = re.compile(r"[0-9a-f]{12}")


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


# Migration: v1 and v2 share the sealing format. Upgrade on the next atomic
# write. A PR-1-only downgrade is unsupported (its strict reader quarantines
# v2). The rollback target is release 84, which ignores .vault/.
def _empty():
    return {"version": 2, "rev": 0, "kid": None, "active": dict.fromkeys(HOST), "accounts": [], "audit": []}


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
            or type(doc["version"]) is not int or doc["version"] not in (1, 2)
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
            fields = common | {"env_var"}
            if "named" in a and a["named"] is True:
                fields.add("named")
            if (set(a) != fields or a["env_var"] != HOST[provider][0]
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
        if not isinstance(row, dict) or not _timestamp(row.get("at")):
            raise ValueError
        fields = {"event", "id", "at"}
        if row.get("event") == "activate" and "to_name" in row:
            fields.update(("from_name", "to_name", "provider"))
            if row["provider"] not in HOST:
                raise ValueError
        # Earlier vaults have no attribution or names on ordinary edits.
        if "origin" in row:
            if not isinstance(row["origin"], str) or not _PAGE_ID.fullmatch(row["origin"]):
                raise ValueError
            fields.add("origin")
        if "names" in row:
            if not isinstance(row["names"], list):
                raise ValueError
            fields.add("names")
        fields.update(k for k in ("name", "old_name") if k in row)
        if set(row) != fields:
            raise ValueError
        event, ident = row["event"], row["id"]
        # A purged account can still have events in the last 200 changes.
        if event in ("initialize", "purge", "names"):
            if ident is not None:
                raise ValueError
        elif event in ("add", "delete", "activate", "rename", "restore", "replace"):
            if not _id(ident) and not (event in ("activate", "rename") and ident in seen):
                raise ValueError
        else:
            raise ValueError

    return decrypted


_generations = itertools.count(1)
_auth_orders = itertools.count(1)


@dataclass(eq=False, repr=False)
class FreeCheck:
    """One shared provider read. Only its owner does I/O, always outside the vault lock."""
    done: Future = field(default_factory=Future)
    previous: Future | None = None
    follow: "FreeCheck | None" = None
    auth: "Auth | None" = None
    management: "Auth | None" = None
    proposal: "Auth | None" = None
    rejection: str | None = None
    detached: bool = False
    phase: str = "check"
    progress: list = field(default_factory=list)


@dataclass
class State:
    generation: int = field(default_factory=_generations.__next__)
    invalid: bool = False
    last_errors: dict = field(default_factory=dict)
    attempted_at: int | None = None
    measured_at: int | None = None
    checking: FreeCheck | None = field(default=None, repr=False)
    check_failure: str | None = None
    measured_usd: float | None = None
    check_error: str | None = None
    stale: bool = False
    usage_epoch: int = 0
    receipt: int = 0
    last_receipt: int = 0
    auth_order: int = 0
    details: dict = field(default_factory=dict)
    test: dict | None = None
    refreshed: float = float("-inf")

    def authenticate(self, order, *, invalid):
        # Only validated credentials and definitive invalid-key responses
        # participate. Counters and receipts have independent orderings.
        if order > self.auth_order:
            self.auth_order = order
            self.invalid = invalid
            if not invalid and self.check_failure == Failure.KEY_INVALID:
                self.check_error = self.check_failure = None
            return True
        return False


class Failure(StrEnum):
    VOICE = "voice"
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
    "voice_not_found": Failure.VOICE, "voice_not_allowed": Failure.VOICE, "voice_access_denied": Failure.VOICE,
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
    role: str = "normal"
    usage_epoch: int = 0
    receipt: int = 0
    order: int = field(default_factory=_auth_orders.__next__)

    def next_call(self):
        return replace(self, order=next(_auth_orders))

    @contextmanager
    def open(self, request, timeout, *, prerequisites=None, limit=JSON_LIMIT, action=None):
        """Keep credentials off redirects. Charge failures to the account that made the call."""
        if self.role in ("candidate", "management") and request.get_method() != "GET":
            raise AccountUnavailable
        # Do not mutate the caller's request with transport-only credentials.
        request = urllib.request.Request(request.full_url, data=request.data,
                                         headers=dict(request.header_items()), method=request.get_method())
        for name, value in self.headers.items():
            request.add_unredirected_header(name, value)
        if request.data is not None:
            request.add_header("Content-Type", "application/json")
        with self.store.reserve(self, prerequisites):
            try:
                transfer = _Transfer(self, request, timeout, limit, prerequisites)
            except ProviderError as error:
                if action:
                    self.store.refused(self, action, error.kind, error.code)
                raise
            except (ConnectionError, TimeoutError, ValueError):
                if action:
                    self.store.refused(self, action, Failure.NETWORK)
                raise
            if action:
                self.store.possible_spend(self)
            try:
                yield transfer
            except (ValueError, ConnectionError, TimeoutError) as exc:
                if action:
                    kind = Failure.INVALID_RESPONSE if isinstance(exc, ValueError) else Failure.NETWORK
                    self.store.refused(self, action, kind)
                raise
            finally:
                # A caller may stop after inspecting only the headers.
                if not transfer._body.done():
                    transfer.read()

    def succeeded(self, action):
        """Called only after validating the complete paid response."""
        with self.store._lock:
            if self.store.states.get(self.account_id) is self.state:
                self.state.authenticate(self.order, invalid=False)
                self.state.last_errors.pop(action, None)
                self.store.changed()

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


class AccountUnavailable(Exception):
    """The selected credential disappeared before a paid dispatch."""


class DuplicateKey(ValueError):
    pass


class AccountRefusal(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


class Accounts:
    def __init__(self, data_dir, lock, environ=None):
        self.path = Path(data_dir) / ".vault" / "ai-accounts.json"
        self._lock = lock
        self._env = os.environ if environ is None else environ
        self._doc = _empty()
        self._keys = None
        self.states = {}
        self._inflight = {}
        self._expired = set()
        self._decrypted = {}
        self._stored = ()
        self._snapshot_lock = threading.Lock()
        self._snapshot = SecretSnapshot(0, ())
        self._snapshot_inputs = None
        self.on_secrets_changed = None
        self.on_change = None
        self.reach_signature = None
        self.boot_id = uuid.uuid4().hex
        self.on_paid = None
        self.cooldowns = {}
        # Public revisions include volatile health and survive a normal restart
        # without writing balances or test results to the vault.
        self.rev = time.time_ns() // 1000

    @contextmanager
    def page(self, value):
        token = _page.set(value if _PAGE_ID.fullmatch(value) and not self.contains_secret(value) else "")
        try:
            yield
        finally:
            _page.reset(token)

    @property
    def origin(self):
        return _page.get()

    def changed(self):
        self.rev += 1
        if self.on_change:
            self.on_change(self.rev)

    def refused(self, auth, action, kind, code=None):
        with self._lock:
            state = auth.state
            if self.states.get(auth.account_id) is not state:
                return
            if code == 401 and kind == Failure.KEY_INVALID:
                state.authenticate(auth.order, invalid=True)
            if action == "tts" and code == 404:
                kind = Failure.VOICE
            state.last_errors[action] = dict(at=int(time.time()), kind=kind)
            self.changed()

    def possible_spend(self, auth):
        # Headers establish possible billing, never successful authentication.
        with self._lock:
            state = auth.state
            if self.states.get(auth.account_id) is not state:
                return
            state.stale = True
            state.usage_epoch += 1
            if self.on_paid:
                self.on_paid(auth.account_id, state.generation)
            self.changed()

    @property
    def doc_rev(self):
        return self._doc["rev"]

    @contextmanager
    def transaction(self, rev=None, *, write=False, snapshot=False, document=False):
        with self._lock:
            if write and self.locked:
                raise PermissionError
            expected = self.doc_rev if document else self.rev
            if rev is not None and (type(rev) is not int or rev != expected):
                raise AccountRefusal(409, "stale", "Die Konten haben sich geändert. Bitte prüfe den neuen Stand.")
            if write or snapshot:
                self.purge()
            yield

    @contextmanager
    def edit_transaction(self, ident, body):
        # A measurement changes the public revision, never the vault document.
        with self.transaction(body["rev"], write=True, document=True):
            if body.get("boot_id") != self.boot_id:
                raise AccountRefusal(409, "boot", "Der Server wurde neu gestartet. Bitte prüfe den Stand.")
            if ident:
                state = self.states.get(ident)
                generation = body.get("generation")
                if not state or type(generation) is not int or generation != state.generation:
                    raise AccountRefusal(409, "stale", "Dieses Konto hat sich geändert. Bitte prüfe den neuen Stand.")
            yield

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
        entry = dict(at=int(time.time()), event=event, id=ident)
        if self.origin:
            entry["origin"] = self.origin
        if event == "activate":
            target = self._find(ident)
            provider = target["provider"]
            previous = self._selected(provider)
            entry.update(provider=provider, from_name=self._find(previous)["name"] if previous else None,
                         to_name=target["name"])
        elif ident:
            entry["name"] = next(a["name"] for a in accounts if a["id"] == ident)
            if event == "rename":
                entry["old_name"] = self._find(ident)["name"]
        else:
            before, after = self._doc["accounts"], accounts
            if event == "purge":
                before, after = after, before
            entry["names"] = [a["name"] for a in after if a not in before]
        audit = self._doc["audit"] + [entry]
        doc = dict(self._doc, version=2, rev=self._doc["rev"] + 1, accounts=accounts, active=active,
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
        last = doc["audit"][-1]
        ident = last["id"]
        # Also invalidate on directory fsync errors after a successful rename.
        if last["event"] == "delete" or (last["event"] == "replace" and
                                          self._decrypted.get(ident) != decrypted.get(ident)):
            self.states.pop(ident, None)
        elif last["event"] == "replace" and ident + "-mgmt" not in decrypted:
            state = self.states.setdefault(ident, State())
            if state.checking:
                state.checking.detached = True
            state.details = dict(state.details, balance={"state": "unknown", "usd": None})
            state.check_error = state.check_failure = None
            state.refreshed = float("-inf")
        self._doc, self._decrypted, self._stored = doc, decrypted, stored
        self.snapshot()
        if last["event"] == "activate":
            # Like server.py, write to the service's stdout. A closed log
            # stream must not turn a committed switch into a failed request.
            try:
                print(f"[ai-accounts] {last['from_name'] or '–'} → {last['to_name']}", flush=True)
            except (OSError, UnicodeError):
                pass
        self.changed()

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
        for row in doc["audit"]:
            for name in row.get("names", []) + [row[k] for k in ("name", "old_name") if k in row]:
                _validate_name(name, secrets)
            if "to_name" in row:
                _validate_name(row["to_name"], secrets)
                if row["from_name"] is not None:
                    _validate_name(row["from_name"], secrets)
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

    def _check_new(self, provider, supplied):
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
            raise DuplicateKey("Dieser Schlüssel ist bereits hinterlegt.")
        for value in supplied:
            _check_key(provider, value)

    def add(self, provider, name, key, management_key=None, *, select_first=False):
        with self._lock:
            if self.locked:
                raise PermissionError
            if (provider not in HOST
                    or management_key is not None and provider != "openrouter"):
                raise ValueError
            self.purge()
            self._check_new(provider, [key] if management_key is None else [key, management_key])
            account = dict(id=uuid.uuid4().hex, provider=provider, name=name, source="vault",
                           created_at=int(time.time()), deleted_at=None)
            account.update(_seal(self._keys[0], account, key))
            if management_key:
                account.update(_seal(self._keys[0], account, management_key, "mgmt_"))
            active = dict(self._doc["active"])
            if select_first and not self._selected(provider):
                active[provider] = account["id"]
            self._save(self._doc["accounts"] + [account], active, "add", account["id"])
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
            cutoff = time.time() - RETENTION
            expired = {a["id"] for a in self._doc["accounts"]
                       if a["deleted_at"] is not None and a["deleted_at"] <= cutoff}
            removable = set() if self.locked else expired.difference(self._inflight)
            if removable:
                keep = [a for a in self._doc["accounts"] if a["id"] not in removable]
                self._save(keep, self._doc["active"], "purge")
                for ident in removable:
                    self.states.pop(ident, None)
                    self.cooldowns.pop(ident, None)
            elif self._expired != expired:
                # A locked vault or an in-flight call can delay physical deletion.
                self.changed()
            self._expired = expired - removable

    def _selected(self, provider):
        ident = self._doc["active"][provider]
        if self.locked or ident is None or ident == "env-" + provider:
            return "env-" + provider if self._host_key(provider) else None
        return ident if self._decrypted.get(ident) else None

    def display_name(self, ident):
        for a in self._doc["accounts"]:
            if a["id"] == ident:
                return a["name"]
        return next((name for p, (_, name) in HOST.items() if ident == "env-" + p), None)

    def bind(self, *, names=False):
        """Bind provider IDs at enqueue, including optional translation and all bulk retries.
        A switch affects future jobs only. Resolve each credential just before dispatch,
        without holding the write lock over the network or falling back after deletion.
        """
        with self._lock:
            bound = {provider: self._selected(provider) for provider in HOST}
            if names:
                bound["_names"] = {p: self.display_name(ident) for p, ident in bound.items()}
            return bound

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
            if auth.role == "candidate":
                # Only used by the free validation calls, before a key is stored.
                if self.locked:
                    raise AccountUnavailable
                return
            if self.states.get(auth.account_id) is not auth.state:
                raise AccountUnavailable
            if auth.role == "management":
                self._resolve(auth.provider, auth.account_id)
                if self._decrypted.get(auth.account_id + "-mgmt") != auth.key:
                    raise AccountUnavailable
            elif self._resolve(auth.provider, auth.account_id) != auth.key:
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

    def _auth(self, provider, bound):
        with self._lock:
            ident = self._selected(provider) if bound is None else bound[provider]
            if ident is None:
                return None
            key = self._resolve(provider, ident)
            state = self.states.setdefault(ident, State())
            if bound and provider == "elevenlabs" and bound.get("_voice_generation", state.generation) != state.generation:
                raise AccountUnavailable
            return self._make_auth(provider, ident, key, state)

    def _make_auth(self, provider, ident, key, state, role="normal"):
        headers = {"Authorization": f"Bearer {key}"} if provider == "openrouter" else {"xi-api-key": key}
        return Auth(ident, key, headers, state, provider, self, role,
                    state.usage_epoch, state.receipt)

    def openrouter_auth(self, bound=None):
        return self._auth("openrouter", bound)

    def elevenlabs_auth(self, bound=None):
        return self._auth("elevenlabs", bound)

    # The following operations are called inside transaction(). The caller
    # drops it for provider I/O and checks the revision again before saving.
    def _measurements(self, ident):
        state = self.states.setdefault(ident, State())
        return dict(generation=state.generation, stale=state.stale, invalid=state.invalid,
                    last_errors=dict(state.last_errors), attempted_at=state.attempted_at,
                    measured_at=state.measured_at, measured_usd=state.measured_usd, check_error=state.check_error,
                    details=state.details, test=state.test)

    def rows(self):
        rows = []
        for a in self._doc["accounts"]:
            ident, provider = a["id"], a["provider"]
            deleted = a["deleted_at"]
            if ident in self._expired:
                continue
            host = a["source"] == "env"
            available = bool(self._host_key(provider) if host else not self.locked and self._decrypted.get(ident))
            rows.append(dict(id=ident, provider=provider, name=a["name"], source=a["source"],
                             pending=host and not a.get("named"), available=available,
                             removable=not host and self._doc["active"][provider] != ident,
                             management_key="mgmt_ciphertext" in a,
                             expires=deleted + RETENTION if deleted is not None else None,
                             **self._measurements(ident)))
        # A corrupt or locked document may never have imported a working host.
        for provider, (_, name) in HOST.items():
            ident = "env-" + provider
            if self._host_key(provider) and not any(a["id"] == ident for a in rows):
                rows.append(dict(id=ident, provider=provider, name=name, source="env", pending=False,
                                 available=True, removable=False, management_key=False, expires=None,
                                 **self._measurements(ident)))
        return rows

    def switches(self):
        return [dict(rev=self._doc["rev"] - i, at=r["at"], provider=r["provider"],
                     old=r["from_name"], new=r["to_name"], origin=r.get("origin", ""))
                for i, r in enumerate(reversed(self._doc["audit"])) if "to_name" in r][:20]

    def _name(self, provider, name, ident=None):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60 or not name.strip().isprintable():
            raise AccountRefusal(422, "name", "Bitte gib einen Kontonamen mit 1 bis 60 Zeichen ein.")
        name = name.strip()
        _validate_name(name, self.snapshot()._values)
        if any(a["provider"] == provider and a["id"] != ident and a["deleted_at"] is None
               and a["name"].casefold() == name.casefold() for a in self._doc["accounts"]):
            raise AccountRefusal(409, "name_taken", "Diesen Kontonamen gibt es schon.")
        return name

    def edit(self, action, ident, body):
        accounts = self._doc["accounts"]
        if action == "names":
            names = body.get("names")
            pending = {a["id"] for a in accounts if a["source"] == "env" and not a.get("named")}
            if not pending or not isinstance(names, dict) or set(names) != pending:
                raise AccountRefusal(409, "names", "Bitte lade die Konten neu. Die Liste hat sich geändert.")
            accounts = [dict(a, named=True, name=self._name(a["provider"], names[a["id"]], a["id"]))
                        if a["id"] in pending else a for a in accounts]
        elif action == "restore":
            target = next((a for a in accounts if a["id"] == ident and a["deleted_at"] is not None
                           and a["deleted_at"] + RETENTION > time.time()), None)
            if not target:
                raise KeyError
            self._name(target["provider"], target["name"], ident)
            accounts = [dict(a, deleted_at=None) if a is target else a for a in accounts]
        elif action == "rename":
            target = self._find(ident)
            return self.rename(ident, self._name(target["provider"], body.get("name"), ident))
        elif action == "delete":
            target = self._find(ident)
            if target["source"] == "env" or ident in self._doc["active"].values():
                raise AccountRefusal(409, "protected", "Host-Konten und aktive Konten bleiben erhalten.")
            return self.delete(ident)
        else:
            raise ValueError
        self._save(accounts, self._doc["active"], action, ident)

    def candidate(self, ident, body):
        """Validate locally before sending anything. Keep credentials inside Auth."""
        if ident:
            target = self._find(ident)
            if target["source"] != "vault":
                raise AccountRefusal(409, "host", "Diesen Schlüssel kannst du nur am Host ändern.")
            provider = target["provider"]
            if ("key" in body) == ("mgmt_key" in body):
                raise ValueError
        else:
            provider = body.get("provider")
            if provider not in HOST or "key" not in body:
                raise ValueError
        if "mgmt_key" in body and provider != "openrouter":
            raise ValueError
        supplied = [body[k] for k in ("key", "mgmt_key") if k in body and not (k == "mgmt_key" and body[k] is None)]
        try:
            self._check_new(provider, supplied)
        except DuplicateKey:
            raise AccountRefusal(409, "duplicate", "Dieser Schlüssel ist bereits hinterlegt. Prüfe auch den Papierkorb.") from None
        if not ident:
            name = self._name(provider, body.get("name"))
            _validate_name(name, tuple(v.encode() for v in supplied))
        management = body.get("mgmt_key")
        def provisional(value):
            return self._make_auth(provider, uuid.uuid4().hex, value, State(), "candidate")
        auth = provisional(body["key"]) if "key" in body else None
        return auth, provisional(management) if management else None

    def save_candidate(self, ident, body, details):
        if not ident:
            ident = self.add(body["provider"], body["name"].strip(), body["key"], body.get("mgmt_key"), select_first=True)
        else:
            target = self._find(ident)
            updated = dict(target)
            updated.pop("mgmt_ciphertext", None)
            updated.pop("mgmt_nonce", None)
            if "key" in body:
                updated.update(_seal(self._keys[0], target, body["key"]))
            elif body["mgmt_key"]:
                updated.update(_seal(self._keys[0], target, body["mgmt_key"], "mgmt_"))
            accounts = [updated if a is target else a for a in self._doc["accounts"]]
            self._save(accounts, self._doc["active"], "replace", ident)
        if "key" in body:
            self.states[ident] = State(refreshed=time.monotonic())
            self._measured(self.states[ident], details)
        return ident

    def begin_check(self, ident, paid, *, force=False, proposal=None, progress_id=None):
        """Reserve the caller's receipt separately from the shared free phase."""
        row = next((a for a in self.rows() if a["id"] == ident and not a["expires"]), None)
        if not row:
            raise KeyError
        if not row["available"]:
            if self.locked and row["source"] == "vault":
                raise PermissionError
            raise AccountUnavailable
        state = self.states.setdefault(ident, State())
        now = time.monotonic()
        if paid and now - self.cooldowns.get(ident, float("-inf")) < 10:
            raise AccountRefusal(429, "cooldown", "Bitte warte zehn Sekunden bis zum nächsten Test.")
        if not state.checking and not paid and not force and now - state.refreshed < 10:
            return None
        if paid:
            self.cooldowns[ident] = now
            state.receipt += 1
        auth = self._auth(row["provider"], {row["provider"]: ident})
        check = state.checking
        owner = check is None
        if owner:
            state.checking = check = FreeCheck()
            self.start_check(check, auth)
        elif check.auth and (check.auth.usage_epoch != state.usage_epoch or check.detached):
            # Reserve exactly one successor, even if a waiter wakes after it finishes.
            owner = check.follow is None
            if owner:
                check.follow = FreeCheck(previous=check.done)
            check = check.follow
        if proposal and not check.proposal:
            check.proposal = proposal
        if progress_id:
            check.progress.append((self.origin, progress_id))
        return auth, check, owner

    def start_check(self, check, auth):
        ident, state = auth.account_id, auth.state
        if self.states.get(ident) is not state:
            raise AccountUnavailable
        state.refreshed = time.monotonic()
        check.auth = self._auth(auth.provider, {auth.provider: ident}) if check.previous else auth
        management = self._decrypted.get(ident + "-mgmt")
        if management:
            check.management = self._make_auth(auth.provider, ident, management, state, "management")

    @staticmethod
    def _measured(state, details):
        # Commit the attempt, validated metadata and balance together. Missing
        # credits make spendable unknown without undoing a known minimum refusal.
        state.attempted_at = details["at"]
        state.check_failure = details.get("failure")
        state.check_error = details.get("error") or details.get("balance", {}).get("warning")
        if state.check_failure == Failure.KEY_INVALID and not state.invalid:
            state.check_error = state.check_failure = None
        if "error" not in details:
            state.details = details
            if "quota" in details or details.get("balance", {}).get("usd") is not None:
                state.measured_usd = details.get("balance", {}).get("usd")
                state.measured_at = details["at"]
                state.stale = False

    def finish_measurement(self, check, details):
        auth = check.auth
        state = auth.state
        if self.states.get(auth.account_id) is not state:
            raise AccountUnavailable
        previous = state.invalid, state.check_error
        if details.get("invalid") or "error" not in details:
            state.authenticate(auth.order, invalid=bool(details.get("invalid")))
        if auth.usage_epoch == state.usage_epoch and not check.detached:
            self._measured(state, details)
        elif previous == (state.invalid, state.check_error):
            return  # Superseded counters alone must not invalidate a waiting selection.
        self.changed()

    def finish_receipt(self, auth, result):
        state = auth.state
        if self.states.get(auth.account_id) is not state:
            return False
        if auth.receipt > state.last_receipt:
            state.last_receipt = auth.receipt
            state.test = result
            self.changed()
        return True
