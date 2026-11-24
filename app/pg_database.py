"""
PostgreSQL access for everything Bibliocapsa owns: users, native books, shelves,
lending, reading progress, and the overlays on Calibre books. Completely
separate from Calibre's SQLite database.

This module is the connection pool and `pg()`, the one way to run queries. The
schema itself is defined in app/migrations.py.
"""

import os
import logging
from contextlib import contextmanager

logger = logging.getLogger(__name__)

_DATABASE_URL: str | None = None


from urllib.parse import quote as _q


def get_database_url() -> str:
    url = (
        os.getenv("DATABASE_URL")
        # Percent-encode: a password containing @ ? # / % otherwise re-parses as a
        # different host or path (p@ss?word -> host "ss").
        or f"postgresql://{_q(os.getenv('POSTGRES_USER', 'bibliocapsa'), safe='')}:"
           f"{_q(os.getenv('POSTGRES_PASSWORD', 'bibliocapsa'), safe='')}@"
           f"{os.getenv('POSTGRES_HOST', 'db')}:"
           f"{os.getenv('POSTGRES_PORT', '5432')}/"
           f"{os.getenv('POSTGRES_DB', 'bibliocapsa')}"
    )
    # libpq's defaults are an UNBOUNDED connect and no keepalives, so a hung or
    # paused Postgres held every request that needed a connection forever.
    # Bound the handshake and detect dead sockets; leave any explicit values
    # in DATABASE_URL alone.
    if "connect_timeout=" not in url:
        url += ("&" if "?" in url else "?") + "connect_timeout=5"
    if "keepalives=" not in url:
        url += "&keepalives=1&keepalives_idle=30&keepalives_interval=10&keepalives_count=3"
    return url


# ── Connection pool ───────────────────────────────────────────────────────────
# Every request used to open (and tear down) several fresh psycopg2 connections —
# auth, access checks, overlay merges, ratings, read status each made their own.
# One shared pool removes that fixed cost. The wrapper below lets every
# existing `conn = _pg(); …; conn.close()` call site work unchanged: close()
# rolls back any open transaction and returns the connection to the pool.

_pool = None
import threading as _threading
_pool_lock = _threading.Lock()


class _PooledConn:
    """Delegates everything to the real connection; close() returns it to the
    pool exactly once (double-close safe)."""
    __slots__ = ("_conn", "_returned")

    def __init__(self, conn):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_returned", False)

    def close(self):
        if self._returned:
            return
        object.__setattr__(self, "_returned", True)
        conn = self._conn
        try:
            conn.rollback()  # never return a connection mid-transaction
        except Exception:
            try:
                _pool.putconn(conn, close=True)
                return
            except Exception:
                return
        try:
            _pool.putconn(conn)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __del__(self):  # safety net if a caller forgets close()
        try:
            self.close()
        except Exception:
            pass


_overflow = _threading.BoundedSemaphore(int(os.getenv("PG_OVERFLOW_MAX", "10")))


class _OverflowConn:
    """A direct connection that returns its overflow slot when closed."""
    __slots__ = ("_conn", "_closed")

    def __init__(self, conn):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_closed", False)

    def close(self):
        if self._closed:
            return
        object.__setattr__(self, "_closed", True)
        try:
            self._conn.close()
        finally:
            _overflow.release()

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class DatabaseBusy(RuntimeError):
    """No connection could be had within the pool and overflow budget."""


@contextmanager
def pg():
    """THE way to run queries:

        with pg() as cur:
            cur.execute(...)
            rows = cur.fetchall()

    One connection for the block. Commits when the block finishes, rolls back if
    it raises, and returns the connection to the pool either way -- so a query
    site can neither leak a connection nor leave a transaction open. Errors
    propagate: main.py turns a database failure into a 503 in one place, and a
    caller for whom the read is genuinely optional says so with its own
    try/except and a log line."""
    conn = get_pg()
    try:
        cur = conn.cursor()
        yield cur
        conn.commit()
    finally:
        conn.close()  # rolls back anything uncommitted, then returns to the pool


def get_pg():
    """Pooled PostgreSQL connection (RealDictCursor). Falls back to a plain
    direct connection if the pool is exhausted or unavailable, so bursts (e.g.
    a page of cover requests) degrade gracefully instead of erroring."""
    global _pool
    import psycopg2
    from psycopg2.extras import RealDictCursor

    if _pool is None:
        with _pool_lock:
            if _pool is None:
                from psycopg2 import pool as _pgpool
                maxconn = int(os.getenv("PG_POOL_MAX", "15"))
                # psycopg2 keeps a returned connection only while the idle set
                # is smaller than minconn -- past that it CLOSES it. With the
                # old minconn=1 every concurrent checkout beyond one (a page of
                # 48 cover requests, say) was a fresh TCP + SCRAM handshake torn
                # down on return. Keep a real working set idle.
                minconn = max(1, min(maxconn, int(os.getenv("PG_POOL_MIN", "8"))))
                _pool = _pgpool.ThreadedConnectionPool(
                    minconn, maxconn, get_database_url(), cursor_factory=RealDictCursor
                )
                logger.info("PostgreSQL connection pool ready (min=%d, max=%d)", minconn, maxconn)
    try:
        conn = _pool.getconn()
        if conn.closed:  # server restarted / stale — discard and take a fresh one
            _pool.putconn(conn, close=True)
            conn = _pool.getconn()
        return _PooledConn(conn)
    except Exception:
        # Pool exhausted or broken: a plain overflow connection whose close()
        # really closes -- but from a FINITE budget. Unbounded, a burst opened
        # new connections exactly when the database was already saturated.
        if not _overflow.acquire(timeout=5):
            raise DatabaseBusy("database busy: connection pool and overflow budget exhausted")
        try:
            return _OverflowConn(psycopg2.connect(get_database_url(), cursor_factory=RealDictCursor))
        except Exception:
            _overflow.release()
            raise


def init_postgres():
    """Bring the schema up to date (app/migrations.py), then do the per-start
    housekeeping. Called once at startup."""
    conn = None
    try:
        import psycopg2
        from . import migrations

        conn = psycopg2.connect(get_database_url())
        # Each migration commits on its own, so the best-effort statements below
        # can never roll one back. (They used to share its transaction: when
        # ALTER DATABASE failed on a managed Postgres, the final commit became a
        # silent rollback of every migration and the log still said "initialized".)
        version = migrations.run(conn)
        logger.info("PostgreSQL schema ready (version %d)", version)

        cur = conn.cursor()
        # Hardening: bound every query so a runaway/expensive request can't pin the
        # DB indefinitely. Applies to new sessions (the app's), not this init one.
        conn.autocommit = True
        try:
            dbname = os.getenv("POSTGRES_DB", "bibliocapsa").replace('"', '')
            cur.execute(f"ALTER DATABASE \"{dbname}\" SET statement_timeout = '30s'")
        except Exception as _e:
            logger.warning("Could not set statement_timeout (needs database ownership): %s", _e)

        # Housekeeping: expired sessions were only removed on explicit logout, so
        # the table grew without bound. Purge at every startup.
        try:
            cur.execute("DELETE FROM sessions WHERE expires_at < NOW()")
            if cur.rowcount:
                logger.info("Purged %d expired session(s)", cur.rowcount)
        except Exception as _e:
            logger.warning("Session purge skipped: %s", _e)
    except Exception as e:
        logger.error(f"PostgreSQL initialization FAILED: {e}. Native library features disabled.")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
