"""
Bibliocapsa — Self-hosted personal library system
- Calibre mirror (read-only views; edits queue in an overlay until a deliberate Sync)
- Native library for physical/scanned books
- Lending, family libraries, reading progress
- Full-text search inside book content
"""

from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import os
import logging

from .database import init_db, close_db
from .routers import books, authors, series, tags, covers, sync, opds, health, publishers
from .routers import search, files, native_books, lending, reading, shelves, goodreads, settings, kosync
from .routers import auth as auth_router
from .routers import calibre_edit, webdav, stats, wishlist, views
from . import auth as auth_lib
from .version import __version__

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _warn_insecure_config():
    """Loud warnings for unsafe defaults — important once exposed beyond localhost."""
    if os.getenv("POSTGRES_PASSWORD", "bibliocapsa") == "bibliocapsa":
        logger.warning("⚠ SECURITY: POSTGRES_PASSWORD is the default 'bibliocapsa'. "
                       "Set a strong POSTGRES_PASSWORD before exposing this instance.")
    if os.getenv("COOKIE_SECURE", "auto").strip().lower() in ("0", "false", "no"):
        logger.warning("⚠ COOKIE_SECURE is forced off — session cookies won't be marked Secure even "
                       "over HTTPS. The default 'auto' detects HTTPS via X-Forwarded-Proto or "
                       "Cloudflare's CF-Visitor; set COOKIE_SECURE=true if your proxy sends neither.")
    if not os.getenv("SECRET_KEY"):
        logger.warning("⚠ SECRET_KEY is unset — KOReader sync keys are wrapped with a secret derived "
                       "from POSTGRES_PASSWORD. Set a dedicated SECRET_KEY so rotating the DB password "
                       "doesn't invalidate KOReader logins, and to avoid the insecure built-in default.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting Bibliocapsa...")
    _warn_insecure_config()
    init_db()
    # PostgreSQL init (gracefully skipped if not configured)
    try:
        from .pg_database import init_postgres
        init_postgres()
    except Exception as e:
        logger.warning(f"PostgreSQL not initialized: {e}")
    # Local time zone comes from the container's TZ (docker-compose). Decides
    # where a "day" begins for stats, read dates and logs — see timezone.py.
    from . import timezone as tzmod
    logger.info("Time zone: %s%s", tzmod.current(),
                "" if tzmod.is_configured() else " (TZ not set; defaulting to UTC)")
    # Auto-sync's queue is in-memory: pick up anything left pending at shutdown.
    try:
        from . import calibre_sync
        calibre_sync.requeue_pending()
    except Exception as e:
        logger.warning(f"auto-sync requeue skipped: {e}")
    # Bring the BM25 search index in sync with Calibre, in the background so it
    # never delays startup or pegs the CPU (incremental: only changed books).
    try:
        from . import search_index
        search_index.start_background()
    except Exception as e:
        logger.warning(f"Search index sync not started: {e}")
    yield
    close_db()
    logger.info("Bibliocapsa stopped.")


# Interactive API docs (Swagger/ReDoc/OpenAPI) are useful in dev but needless
# attack surface on a public instance — enable them only when DEBUG is on.
_DOCS_ENABLED = os.getenv("DEBUG", "false").lower() in ("1", "true", "yes")

app = FastAPI(
    title="Bibliocapsa",
    description="Your complete personal library — Calibre ebooks, physical books, lending, and more.",
    version=__version__,
    docs_url="/api/docs" if _DOCS_ENABLED else None,
    redoc_url="/api/redoc" if _DOCS_ENABLED else None,
    openapi_url="/api/openapi.json" if _DOCS_ENABLED else None,
    lifespan=lifespan,
)

# Same-origin by default (the web app proxies /api through Next rewrites, and
# OPDS/KOSync are native clients that don't use browser CORS). Only enable
# cross-origin if ALLOWED_ORIGINS is explicitly set — never "*" with credentials.
_cors_origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["*"],
    )

DEBUG = os.getenv("DEBUG", "false").lower() in ("1", "true", "yes")

# ── Authentication gate ─────────────────────────────────────────────────────
# Protect all data routes (/api/*, /opds/*). Exempt: the auth endpoints, the
# health check (used by Docker), CORS preflight, and the KOSync paths (which
# carry KOReader's own x-auth credentials).
from fastapi.responses import JSONResponse  # noqa: E402
from starlette.exceptions import HTTPException as _StarletteHTTPException  # noqa: E402


@app.exception_handler(_StarletteHTTPException)
async def _http_exc_handler(request, exc):
    # Pass through intentional client (4xx) messages, but scrub server-error
    # (5xx) details — those often interpolate DB/path internals (`detail=str(e)`).
    detail = exc.detail
    if exc.status_code >= 500 and not DEBUG:
        logger.warning("HTTP %s on %s: %s", exc.status_code, request.url.path, exc.detail)
        detail = "Internal server error"
    return JSONResponse(status_code=exc.status_code, content={"detail": detail},
                        headers=getattr(exc, "headers", None))


import psycopg2  # noqa: E402
from .pg_database import DatabaseBusy  # noqa: E402


@app.exception_handler(psycopg2.Error)
@app.exception_handler(DatabaseBusy)
async def _database_exc_handler(request, exc):
    # THE place a database failure becomes a response. Routes don't wrap their
    # bodies in try/except to do this themselves: they let the error propagate
    # (app/pg_database.py `pg()` has already rolled back and returned the
    # connection), and the client gets a 503 it can retry.
    logger.warning("Database error on %s: %s", request.url.path, exc)
    return JSONResponse(status_code=503,
                        content={"detail": str(exc) if DEBUG else "Internal server error"})


@app.exception_handler(Exception)
async def _unhandled_exc_handler(request, exc):
    logger.exception("Unhandled error on %s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


# Exempt ONLY the exact KOSync/auth/health paths — not broad /users/ or /syncs/
# wildcards (a future route living under those would otherwise be silently
# unauthenticated). KOSync routes: /users/auth, /users/create, /syncs/progress
# (PUT) and /syncs/progress/{document} (GET); they carry KOReader's own x-auth.
_AUTH_EXEMPT_EXACT = {"/api/health", "/healthcheck", "/users/auth", "/users/create", "/syncs/progress"}
_AUTH_EXEMPT_PREFIXES = ("/api/auth/", "/syncs/progress/")


def _auth_exempt(path: str, method: str) -> bool:
    if method == "OPTIONS":
        return True
    if path in _AUTH_EXEMPT_EXACT or path.startswith(_AUTH_EXEMPT_PREFIXES):
        return True
    # Only the data routes are guarded; KOSync root paths fall through here.
    return not (path.startswith("/api/") or path.startswith("/opds"))


from starlette.concurrency import run_in_threadpool  # noqa: E402


@app.middleware("http")
async def require_auth(request, call_next):
    # scope["path"] is what the router dispatches on. request.url.path is rebuilt
    # from the Host header, so a Host like "x/api/health?" made the gate see an
    # exempt path while the router served a protected one.
    if not _auth_exempt(request.scope.get("path", ""), request.method):
        # authenticate_request does blocking work -- a Postgres round trip on a
        # session-cache miss, and for HTTP Basic a 200k-iteration PBKDF2 on a
        # failed attempt. Run it in the threadpool: on the event loop it would
        # stall EVERY in-flight request for its duration (including the
        # healthcheck), so a Postgres pause or a credential-spraying client
        # could freeze the whole single-worker server.
        user = await run_in_threadpool(auth_lib.authenticate_request, request)
        if not user:
            return JSONResponse(status_code=401, content={"detail": "Authentication required"})
        request.state.user = user
    return await call_next(request)

# The OpenAPI schema describes the JSON API under /api, which the web and iOS
# clients are generated from. OPDS (Atom XML), KOSync and WebDAV are other
# protocols with their own clients, so they are served but not described.

# ── Calibre mirror (reads; writes queue via the calibre_edits overlay) ──────
app.include_router(health.router,       prefix="/api",               tags=["Health"])
app.include_router(books.router,        prefix="/api/books",         tags=["Books"])
app.include_router(authors.router,      prefix="/api/authors",       tags=["Authors"])
app.include_router(series.router,       prefix="/api/series",        tags=["Series"])
app.include_router(tags.router,         prefix="/api/tags",          tags=["Tags"])
app.include_router(publishers.router,   prefix="/api/publishers",    tags=["Publishers"])
app.include_router(covers.router,       prefix="/api/covers",        tags=["Covers"])
app.include_router(files.router,        prefix="/api/books",         tags=["Files"])
app.include_router(sync.router,         prefix="/api/sync",          tags=["Sync"])
app.include_router(search.router,       prefix="/api/search",        tags=["Full-Text Search"])
app.include_router(opds.router,         prefix="/opds",              tags=["OPDS"], include_in_schema=False)

# ── Native library (read-write, PostgreSQL) ─────────────────────────────────
app.include_router(native_books.router, prefix="/api/native/books",  tags=["Native Library"])
app.include_router(lending.router,      prefix="/api/lending",       tags=["Lending"])
app.include_router(reading.router,      prefix="/api/reading",       tags=["Reading Progress"])
app.include_router(shelves.router,      prefix="/api/shelves",       tags=["Shelves"])
app.include_router(goodreads.router,    prefix="/api/goodreads",     tags=["Goodreads"])
app.include_router(settings.router,     prefix="/api/settings",      tags=["Settings"])
app.include_router(auth_router.router,   prefix="/api/auth",          tags=["Auth"])
app.include_router(calibre_edit.router,  prefix="/api/calibre",       tags=["Calibre Edits"])
app.include_router(stats.router,         prefix="/api/stats",         tags=["Reading Statistics"])
app.include_router(wishlist.router,      prefix="/api/wishlist",      tags=["Want to Read"])
app.include_router(views.router,         prefix="/api/views",         tags=["Saved Views"])

# ── KOReader sync server (KOSync protocol) ──────────────────────────────────
# Mounted at ROOT (no prefix) so devices can use the same base URL as the app.
# The Next.js front-end rewrites /healthcheck, /users/* and /syncs/* here too.
app.include_router(kosync.router,                                     tags=["KOSync"], include_in_schema=False)

# WebDAV for KOReader statistics cloud-sync (auth-exempt at the middleware level;
# the router does its own HTTP Basic auth). Reachable at <base>/dav.
app.include_router(webdav.router,        prefix="/dav",               tags=["WebDAV"], include_in_schema=False)

# Web UI is served by the Next.js standalone container on port 3001
