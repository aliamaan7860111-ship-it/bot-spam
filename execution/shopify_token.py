"""shopify_token.py — Shopify Admin API token helper with automatic expiring-token refresh.

Legacy custom apps issue non-expiring offline tokens (`SHOPIFY_TOKEN_<SUFFIX>`).
Apps created after Shopify's late-2026 expiring-token mandate issue short-lived
offline access tokens (`expires_in: 3600`) paired with a rotating `refresh_token`
(90-day lifetime).

This module is a drop-in accessor for both:
- If `SHOPIFY_REFRESH_TOKEN_<SUFFIX>` is NOT configured: returns
  `SHOPIFY_TOKEN_<SUFFIX>` directly (zero behavior change for legacy stores).
- If `SHOPIFY_REFRESH_TOKEN_<SUFFIX>` IS configured: persists the latest
  `(access_token, refresh_token, expires_at)` atomically in a JSON store
  (`SHOPIFY_TOKEN_STORE`, default `<repo>/.tmp/shopify_tokens.json`, mode 0600),
  proactively refreshes 5 minutes before expiry, and supports reactive
  `force_refresh=True` on HTTP 401/403.

Thread-safe and process-safe (fcntl lock on POSIX) so concurrent callers never
double-rotate a refresh token.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

import httpx

try:
    import fcntl
except ImportError:  # Windows (local unit tests)
    fcntl = None

log = logging.getLogger("shopify_token")

_DEFAULT_STORE = str(Path(__file__).resolve().parents[1] / ".tmp" / "shopify_tokens.json")
_REFRESH_BUFFER_SECONDS = 300
_mem_lock = threading.Lock()


def _store_path() -> Path:
    return Path(os.getenv("SHOPIFY_TOKEN_STORE", _DEFAULT_STORE))


def _read_store(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning(f"Could not read token store {path}: {e}")
        return {}


def _write_store(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _refresh_via_shopify(domain: str, client_id: str, client_secret: str, refresh_token: str) -> dict:
    resp = httpx.post(
        f"https://{domain}/admin/oauth/access_token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        timeout=15.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    if not payload.get("access_token"):
        raise RuntimeError(f"Shopify refresh response missing access_token: {payload}")
    return payload


def get_token(env_suffix: str, *, force_refresh: bool = False) -> str:
    """Return a valid Admin API access token for `env_suffix` (e.g. 'ELARA')."""
    suffix = env_suffix.strip().upper()
    env_token = os.getenv(f"SHOPIFY_TOKEN_{suffix}", "").strip()
    env_refresh = os.getenv(f"SHOPIFY_REFRESH_TOKEN_{suffix}", "").strip()

    # Legacy static token: untouched fast path.
    if not env_refresh:
        return env_token

    domain = os.getenv(f"SHOPIFY_DOMAIN_{suffix}", "").strip()
    client_id = os.getenv(f"SHOPIFY_CLIENT_ID_{suffix}", "").strip()
    client_secret = (
        os.getenv(f"SHOPIFY_CLIENT_SECRET_{suffix}", "").strip()
        or os.getenv(f"SHOPIFY_API_SECRET_{suffix}", "").strip()
    )
    try:
        env_expires_at = int(os.getenv(f"SHOPIFY_TOKEN_EXPIRES_AT_{suffix}", "0").strip() or "0")
    except ValueError:
        env_expires_at = 0

    path = _store_path()
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with _mem_lock:
        lock_file = None
        try:
            if fcntl is not None:
                lock_file = open(lock_path, "a+")
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)

            store = _read_store(path)
            entry = store.get(suffix) or {}

            # Seed from .env on first run or if .env was manually re-seeded with a newer token.
            if not entry.get("refresh_token") or (
                env_expires_at > int(entry.get("expires_at") or 0)
                and entry.get("domain") == domain
                and env_token != entry.get("access_token")
            ) or (domain and entry.get("domain") and entry.get("domain") != domain):
                entry = {
                    "domain": domain,
                    "access_token": env_token,
                    "refresh_token": env_refresh,
                    "expires_at": env_expires_at,
                }
                store[suffix] = entry
                _write_store(path, store)

            now = int(time.time())
            expires_at = int(entry.get("expires_at") or 0)
            access_token = (entry.get("access_token") or "").strip()
            refresh_token = (entry.get("refresh_token") or "").strip()

            needs_refresh = force_refresh or not access_token or now >= (expires_at - _REFRESH_BUFFER_SECONDS)
            if not needs_refresh:
                return access_token

            if not (domain and client_id and client_secret and refresh_token):
                log.error(
                    f"Cannot refresh Shopify token for {suffix}: missing domain/client_id/client_secret/refresh_token"
                )
                return access_token

            log.info(f"Refreshing expiring Shopify token for {suffix} ({domain})...")
            tok = _refresh_via_shopify(domain, client_id, client_secret, refresh_token)
            new_access = tok["access_token"].strip()
            new_refresh = (tok.get("refresh_token") or refresh_token).strip()
            expires_in = int(tok.get("expires_in") or 3600)
            new_expires_at = int(time.time()) + expires_in

            entry = {
                "domain": domain,
                "access_token": new_access,
                "refresh_token": new_refresh,
                "expires_at": new_expires_at,
                "updated_at": int(time.time()),
            }
            store[suffix] = entry
            _write_store(path, store)

            os.environ[f"SHOPIFY_TOKEN_{suffix}"] = new_access
            os.environ[f"SHOPIFY_REFRESH_TOKEN_{suffix}"] = new_refresh
            os.environ[f"SHOPIFY_TOKEN_EXPIRES_AT_{suffix}"] = str(new_expires_at)
            log.info(f"Refreshed Shopify token for {suffix} (valid {expires_in}s)")
            return new_access
        except Exception as e:
            log.error(f"Shopify token refresh failed for {suffix}: {e}")
            return (entry.get("access_token") if "entry" in locals() and isinstance(entry, dict) else env_token) or env_token
        finally:
            if lock_file is not None:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_file.close()
