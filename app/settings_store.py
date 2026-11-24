"""
App settings: key/value config stored in PostgreSQL (`app_settings`).

This is the one place settings are read and written. It sits below the routers
so that core modules (read status, mail, sync, statistics) can use it without
importing from `app/routers/`.

Call it through the module (`settings_store.get_setting(...)`), not through a
`from ... import get_setting` binding, so tests can substitute it in one place.
"""

import logging
import time
from typing import Optional

from .pg_database import pg

logger = logging.getLogger(__name__)

HARDCOVER_TOKEN_KEY = "hardcover_token"
AUTO_ENRICH_KEY = "auto_enrich_metadata"
# Which Calibre custom columns mirror reading state (Settings -> Reading columns).
READING_COL_READ = "reading_col_read"
READING_COL_PROGRESS = "reading_col_progress"
READING_COL_DATE = "reading_col_date"
READING_OWNER_USER_ID = "reading_owner_user_id"
GOODREADS_PHYSICAL_SHELVES = "goodreads_physical_shelves"

# Settings change only when an admin edits them, but hot paths (read-status
# merge, reading-column filters) read the same keys several times per request —
# each read used to be its own DB query. Short TTL cache; set_setting updates it
# immediately so admin edits apply without waiting out the TTL (single worker).
_settings_cache: dict = {}
_SETTINGS_TTL = 30.0

_settings_err_logged: dict = {}


def get_setting(key: str) -> Optional[str]:
    """Read a raw setting value. Returns None if unset.

    If Postgres is unavailable, the last known value is served (stale) and the
    failure is logged once per key per minute. It used to return None with no
    log at all -- during a database blip auto-sync silently switched off,
    the reading columns were silently ignored and email reported itself as
    "not configured", with nothing in the log to say why."""
    hit = _settings_cache.get(key)
    if hit is not None and (time.monotonic() - hit[1]) < _SETTINGS_TTL:
        return hit[0]
    try:
        with pg() as cur:
            cur.execute("SELECT value FROM app_settings WHERE key = %s", (key,))
            row = cur.fetchone()
        val = row["value"] if row else None
        _settings_cache[key] = (val, time.monotonic())
        return val
    except Exception as e:
        now = time.monotonic()
        if now - _settings_err_logged.get(key, 0) > 60:
            _settings_err_logged[key] = now
            logger.warning("setting %r unavailable (%s)%s", key, e,
                           " -- serving the last known value" if hit is not None else "")
        return hit[0] if hit is not None else None


def settings_readable(key: str) -> bool:
    """True if `key` can be answered from a fresh cache entry or the database
    right now. Lets a WRITE path refuse to act on a guess (see calibre_sync)."""
    hit = _settings_cache.get(key)
    if hit is not None and (time.monotonic() - hit[1]) < _SETTINGS_TTL:
        return True
    try:
        with pg() as cur:
            cur.execute("SELECT 1")
        return True
    except Exception:
        return False


def set_setting(key: str, value: Optional[str]) -> None:
    with pg() as cur:
        cur.execute(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (%s, %s, NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (key, value),
        )
    _settings_cache[key] = (value, time.monotonic())


def int_setting(key: str) -> int:
    try:
        return max(0, int(get_setting(key) or 0))
    except (TypeError, ValueError):
        return 0


def auto_enrich_enabled() -> bool:
    """Whether new/imported books should auto-fetch covers & metadata. Default on."""
    return (get_setting(AUTO_ENRICH_KEY) or "true").strip().lower() in ("1", "true", "yes")
