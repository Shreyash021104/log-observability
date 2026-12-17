"""API keys: who may send logs, and who may read them.

There are two kinds (scopes) of key:

* ``ingest`` keys can only POST to the ingest API. Give one to each agent or
  service, so a leaked key can be revoked without touching the others.
* ``read`` keys can only call the dashboard's read endpoints (search, stats,
  rules, storage). Give one to a script or a teammate who should see logs but
  not change alert rules or retention.

The admin token (``LOGSCOPE_ADMIN_TOKEN``) can do everything a read key can,
plus every change, plus manage keys.

How a key is stored: the full key is shown exactly once, when it is created.
Postgres keeps only its SHA-256 hash and a short prefix for display. Keys are
32 random bytes, so a fast hash is enough (a slow password hash like bcrypt is
for guessable human passwords, not for random tokens), and a stolen database
does not reveal any working key.

Locking is gradual, so nothing breaks on upgrade: while there are no active
keys of a scope, that side stays open (the local-dev default). Creating the
first ingest key locks ingest; creating the first read key locks reads. Set
``REQUIRE_INGEST_KEY=true`` to keep ingest locked even with zero keys.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Callable, Optional

SCOPES = ("ingest", "read")
KEY_PREFIX = "lsk_"
# Characters of the key shown in the UI so people can tell keys apart.
DISPLAY_CHARS = 12


def generate() -> str:
    """A new random key, for example ``lsk_3f9a...`` (47 characters)."""
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def display_prefix(key: str) -> str:
    return key[:DISPLAY_CHARS]


def extract(authorization: str = "", x_api_key: str = "") -> str:
    """Pull a key out of ``Authorization: Bearer <key>`` or ``X-API-Key``.
    Agents like Vector and Fluent Bit can set either header."""
    if x_api_key:
        return x_api_key.strip()
    scheme, _, value = (authorization or "").partition(" ")
    if scheme.lower() == "bearer":
        return value.strip()
    return ""


def matches_admin(key: str, admin_token: str) -> bool:
    return bool(admin_token) and bool(key) and hmac.compare_digest(
        key.encode("utf-8"), admin_token.encode("utf-8"))


class KeyCache:
    """In-memory view of active key hashes, refreshed from Postgres.

    The ingest API checks every request against this cache, so the hot path
    never waits on the database. ``loader`` returns a dict of
    ``{scope: {hash: key_id}}``. If a refresh fails the last good snapshot is
    kept; if no snapshot was ever loaded, ``ready`` is False and callers should
    answer 503 (the agent retries 503, so no log is lost while Postgres is down).

    Key ids seen in ``check`` are collected and handed to ``on_used`` on the
    next refresh, so "last used" stays fresh without a write per request.
    """

    def __init__(self, loader: Callable[[], dict], ttl_seconds: float = 5.0,
                 on_used: Optional[Callable[[set], None]] = None,
                 clock: Callable[[], float] = time.monotonic):
        self._loader = loader
        self._ttl = ttl_seconds
        self._on_used = on_used
        self._clock = clock
        self._lock = threading.Lock()
        self._snapshot: Optional[dict] = None
        self._loaded_at = 0.0
        self._used: set = set()

    @property
    def ready(self) -> bool:
        return self._snapshot is not None

    def refresh(self, force: bool = False) -> None:
        now = self._clock()
        with self._lock:
            if not force and self._snapshot is not None and now - self._loaded_at < self._ttl:
                return
            used, self._used = self._used, set()
        try:
            snap = self._loader()
            if used and self._on_used:
                self._on_used(used)
        except Exception as e:  # noqa: BLE001 - keep serving the last snapshot
            with self._lock:
                self._used |= used
                self._loaded_at = now  # do not hammer a down database
            print(f"api keys: refresh failed, using last known keys ({type(e).__name__})", flush=True)
            return
        with self._lock:
            self._snapshot = snap
            self._loaded_at = now

    def has_keys(self, scope: str) -> bool:
        self.refresh()
        return bool((self._snapshot or {}).get(scope))

    def check(self, scope: str, key: str) -> bool:
        return self.lookup(scope, key) is not None

    def lookup(self, scope: str, key: str) -> Optional[int]:
        """The id of the active key of this scope, or None. Marks it used."""
        if not key:
            return None
        self.refresh()
        key_id = (self._snapshot or {}).get(scope, {}).get(hash_key(key))
        if key_id is None:
            return None
        with self._lock:
            self._used.add(key_id)
        return key_id

    def limits_for(self, key_id: int) -> tuple[int, int]:
        """(rate_limit, daily_quota) of a key from the last snapshot; 0 means
        no limit. Limit changes apply within the cache TTL, like revocation."""
        return tuple((self._snapshot or {}).get("limits", {}).get(key_id, (0, 0)))  # type: ignore[return-value]
