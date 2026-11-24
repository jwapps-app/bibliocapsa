"""
Native Bibliocapsa library — books added via iOS scan or manual entry.
Read-write. Backed by PostgreSQL.
"""

from fastapi import APIRouter, HTTPException, Query, UploadFile, File, Request
from fastapi.responses import Response
from pydantic import BaseModel
from typing import Optional
from datetime import datetime, timezone
from ..schemas import NativeReadingStatus
import os
import time
import threading
import logging

logger = logging.getLogger(__name__)

router = APIRouter()

COVER_CACHE_DIR = os.getenv("COVER_CACHE_DIR", "/app/cover_cache")


# Library writes/enrichment are admin-only (members read-only).
from ..auth import require_admin as _require_admin


class NativeBookCreate(BaseModel):
    title: str
    author: Optional[str] = None
    isbn: Optional[str] = None
    isbn13: Optional[str] = None
    cover_url: Optional[str] = None
    description: Optional[str] = None
    page_count: Optional[int] = None
    publisher: Optional[str] = None
    published_date: Optional[str] = None
    categories: Optional[list[str]] = []
    language: str = "en"
    format: str = "physical"
    location: Optional[str] = None
    rating: Optional[int] = None
    owner_id: Optional[int] = None


class NativeBookUpdate(BaseModel):
    """Every editable field. Uses exclude_unset semantics in the handler:
    only fields present in the request body are written (allowing null to clear)."""
    title: Optional[str] = None
    author: Optional[str] = None
    isbn: Optional[str] = None
    isbn13: Optional[str] = None
    cover_url: Optional[str] = None
    description: Optional[str] = None
    page_count: Optional[int] = None
    publisher: Optional[str] = None
    published_date: Optional[str] = None
    categories: Optional[list[str]] = None
    language: Optional[str] = None
    format: Optional[str] = None
    location: Optional[str] = None
    rating: Optional[int] = None
    reading_status: Optional[NativeReadingStatus] = None
    date_read: Optional[str] = None
    owner_id: Optional[int] = None


class NativeBook(BaseModel):
    id: int
    title: str
    author: Optional[str] = None
    isbn: Optional[str] = None
    isbn13: Optional[str] = None
    cover_url: Optional[str] = None
    description: Optional[str] = None
    page_count: Optional[int] = None
    publisher: Optional[str] = None
    published_date: Optional[str] = None
    categories: Optional[list[str]] = []
    language: Optional[str] = None
    format: str
    location: Optional[str] = None
    rating: Optional[int] = None
    community_rating: Optional[float] = None
    reading_status: Optional[str] = None
    date_read: Optional[str] = None
    cover_variant: Optional[int] = None
    cover_rev: Optional[int] = 0   # changes whenever the served cover changes; use as ?v=
    owner_id: Optional[int] = None
    created_at: Optional[datetime] = None


from ..pg_database import get_pg as _pg


@router.get("", response_model=list[NativeBook], summary="List native library books")
def list_native_books(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    search: Optional[str] = Query(None),
    format: Optional[str] = Query(None),
    owner_id: Optional[int] = Query(None),
):
    from .. import access
    try:
        conn = _pg()
        cur = conn.cursor()
        conditions = ["1=1"]
        params = []

        if search:
            conditions.append("(title ILIKE %s OR author ILIKE %s)")
            params += [f"%{search}%", f"%{search}%"]
        if format:
            conditions.append("format = %s")
            params.append(format)
        if owner_id:
            conditions.append("owner_id = %s")
            params.append(owner_id)

        nat_pred, nat_pred_params = access.native_predicate(access.restriction_for_request(request))
        if nat_pred:
            conditions.append(nat_pred)
            params += nat_pred_params

        where = " AND ".join(conditions)
        offset = (page - 1) * page_size

        cur.execute(
            f"SELECT * FROM native_books WHERE {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
            params + [page_size, offset]
        )
        rows = cur.fetchall()
        conn.close()
        return [NativeBook(**dict(r)) for r in rows]
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database unavailable: {e}")


@router.post("", response_model=NativeBook, status_code=201, summary="Add a book to native library")
def create_native_book(book: NativeBookCreate, request: Request):
    _require_admin(request)
    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO native_books
                (title, author, isbn, isbn13, cover_url, description, page_count,
                 publisher, published_date, categories, language, format, location, rating, owner_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING *
            """,
            (book.title, book.author, book.isbn, book.isbn13, book.cover_url,
             book.description, book.page_count, book.publisher, book.published_date,
             book.categories, book.language, book.format, book.location, book.rating, book.owner_id)
        )
        row = cur.fetchone()
        conn.commit()
        conn.close()
        # Auto-fetch cover & metadata for the new book (background), unless disabled.
        try:
            from .. import settings_store
            if not row.get("cover_url") and settings_store.auto_enrich_enabled():
                _enrich_book_async(row["id"])
        except Exception:
            pass
        return NativeBook(**dict(row))
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database error: {e}")


@router.get("/{book_id}", response_model=NativeBook, summary="Get a native book")
def get_native_book(book_id: int, request: Request):
    from .. import access
    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute("SELECT * FROM native_books WHERE id = %s", (book_id,))
        row = cur.fetchone()
        conn.close()
        if not row:
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
        if not access.is_native_allowed(row.get("categories"), access.restriction_for_request(request)):
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
        return NativeBook(**dict(row))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database error: {e}")


# Text fields where an empty/whitespace string should be stored as NULL.
_NULLABLE_TEXT = {
    "author", "isbn", "isbn13", "cover_url", "description", "publisher",
    "published_date", "language", "location",
}


@router.put("/{book_id}", response_model=NativeBook, summary="Update a native book")
def update_native_book(book_id: int, updates: NativeBookUpdate, request: Request):
    _require_admin(request)
    # Only fields the client explicitly sent are written — sending null clears a
    # field, omitting it leaves the stored value untouched.
    fields = updates.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(status_code=400, detail="No fields to update")

    # Validation / normalization.
    if "title" in fields:
        title = (fields["title"] or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="Title cannot be empty")
        fields["title"] = title
    if "rating" in fields and fields["rating"] is not None:
        r = fields["rating"]
        if not isinstance(r, int) or r < 1 or r > 5:
            raise HTTPException(status_code=400, detail="Rating must be 1–5 or null")
    for k in list(fields):
        if k in _NULLABLE_TEXT and isinstance(fields[k], str):
            fields[k] = fields[k].strip() or None

    try:
        conn = _pg()
        cur = conn.cursor()

        # Only when the cover URL actually CHANGES. Clients re-send the whole
        # record on save (the iOS app always includes cover_url), and treating
        # an unchanged value as "changing" deleted the cached image -- which for
        # an uploaded cover (`manual:` marker) is the only copy there is.
        cover_changed = False
        if "cover_url" in fields:
            cur.execute("SELECT cover_url FROM native_books WHERE id = %s", (book_id,))
            before = cur.fetchone()
            cover_changed = bool(before) and (before["cover_url"] or None) != fields["cover_url"]
            if not cover_changed:
                fields.pop("cover_url")
            elif (fields["cover_url"] or "").startswith("manual:"):
                # The marker is set by the upload route only; a client can't
                # conjure an uploaded cover by naming one.
                raise HTTPException(status_code=400, detail="Upload a cover image instead")
        if not fields:
            cur.execute("SELECT * FROM native_books WHERE id = %s", (book_id,))
            row = cur.fetchone()
            conn.close()
            if not row:
                raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
            return NativeBook(**dict(row))

        set_clause = ", ".join(f"{k} = %s" for k in fields)
        if cover_changed:
            set_clause += ", cover_rev = COALESCE(cover_rev, 0) + 1"
        values = list(fields.values()) + [book_id]

        cur.execute(
            f"UPDATE native_books SET {set_clause}, updated_at = NOW() WHERE id = %s RETURNING *",
            values
        )
        row = cur.fetchone()
        conn.commit()
        conn.close()
        if not row:
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
        if cover_changed:  # after the commit: the new URL is re-fetched on next request
            for ext in ("", ".type"):
                try:
                    os.remove(_cover_path(book_id) + ext)
                except OSError:
                    pass
        # Marking a physical book Read logs a finish date in the per-user read
        # history (deduped per day). Dates are managed via /reading/history.
        if fields.get("reading_status") == "read":
            try:
                from .. import auth, read_history
                from datetime import date as _date
                user = auth.authenticate_request(request)
                if user:
                    read_history.add(book_id, "native", user["id"],
                                     fields.get("date_read") or row.get("date_read") or _date.today().isoformat(),
                                     source="toggle", dedupe=True)
            except Exception:
                pass
        return NativeBook(**dict(row))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database error: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# Metadata enrichment (Hardcover + Open Library) and cover serving
# ══════════════════════════════════════════════════════════════════════════════

_enrich_lock = threading.Lock()
_enrich_job = {
    "running": False,
    "total": 0,
    "processed": 0,
    "succeeded": 0,
    "no_match": 0,
    "errors": 0,
    "current": None,
    "started_at": None,
    "finished_at": None,
    "cancel": False,
}


def _cover_path(book_id: int) -> str:
    return os.path.join(COVER_CACHE_DIR, str(book_id))


def _cache_cover(book_id: int, blob: bytes, content_type: str) -> None:
    try:
        os.makedirs(COVER_CACHE_DIR, exist_ok=True)
        with open(_cover_path(book_id), "wb") as f:
            f.write(blob)
        with open(_cover_path(book_id) + ".type", "w") as f:
            f.write(content_type)
    except Exception as e:
        logger.warning("Failed to cache cover for book %s: %s", book_id, e)


def _enrich_one(cur, book: dict, token: Optional[str]) -> str:
    """Enrich a single native_books row in place. Returns the enrich_status set.

    `cur` is a live cursor; the caller commits.
    """
    from .. import metadata

    md = metadata.fetch_metadata(book.get("isbn"), book.get("isbn13"), token)

    cover_url = None
    # The UPDATE below keeps an existing cover_url (COALESCE), but the BYTES were
    # written to the cache first and unconditionally -- so a manually uploaded
    # cover was overwritten on disk while its `manual:` marker said it was kept.
    # Re-read the row: only fetch a cover when the book has none right now.
    cur.execute("SELECT cover_url FROM native_books WHERE id=%s", (book["id"],))
    _row = cur.fetchone()
    has_cover = bool(_row and _row.get("cover_url"))
    if md and md.cover_url and not has_cover:
        downloaded = metadata.download_cover(md.cover_url)
        if downloaded:
            blob, content_type = downloaded
            _cache_cover(book["id"], blob, content_type)
            cover_url = md.cover_url

    if not md or not (cover_url or md.description):
        # A provider outage or rate limit is not "no match". Record it as
        # 'error' so the next bulk run retries it; 'no_match' rows are skipped
        # forever and used to swallow an entire batch when Hardcover was down.
        status = "error" if metadata.transient_failure() else "no_match"
        cur.execute(
            "UPDATE native_books SET enrich_status=%s, enriched_at=NOW() WHERE id=%s",
            (status, book["id"]),
        )
        return status

    # Only fill fields that are currently empty (never overwrite user-entered data).
    cur.execute(
        """
        UPDATE native_books SET
            cover_rev        = COALESCE(cover_rev, 0) + CASE WHEN cover_url IS NULL AND %s::text IS NOT NULL THEN 1 ELSE 0 END,
            cover_url        = COALESCE(cover_url, %s),
            description      = COALESCE(description, %s),
            page_count       = COALESCE(page_count, %s),
            publisher        = COALESCE(publisher, %s),
            published_date   = COALESCE(published_date, %s),
            community_rating = COALESCE(%s, community_rating),
            metadata_source  = %s,
            enrich_status    = 'ok',
            enriched_at      = NOW(),
            updated_at       = NOW()
        WHERE id = %s
        """,
        (
            cover_url, cover_url, md.description, md.page_count, md.publisher,
            md.published_date, md.rating, md.source, book["id"],
        ),
    )
    return "ok"


def _run_bulk_enrich(force: bool, token: Optional[str]):
    """Background worker: enrich all native books lacking metadata."""
    conn = None
    try:
        # Acquired INSIDE the try: a failed connection used to skip the finally
        # below, leaving `running` set forever (every later start -> 409).
        conn = _pg()
        cur = conn.cursor()
        if force:
            cur.execute("SELECT id, title, isbn, isbn13 FROM native_books ORDER BY id")
        else:
            cur.execute(
                """
                SELECT id, title, isbn, isbn13 FROM native_books
                WHERE cover_url IS NULL
                  AND (enrich_status IS NULL OR enrich_status = 'error')
                ORDER BY id
                """
            )
        books = cur.fetchall()

        with _enrich_lock:
            _enrich_job.update(total=len(books), processed=0, succeeded=0,
                               no_match=0, errors=0)

        # Hardcover allows ~60 req/min; pace ~1 book/sec to stay safe.
        delay = 1.0 if token else 0.34

        for book in books:
            with _enrich_lock:
                if _enrich_job["cancel"]:
                    break
                _enrich_job["current"] = book["title"]

            status = "error"
            try:
                status = _enrich_one(cur, dict(book), token)
                conn.commit()
            except Exception as e:
                conn.rollback()
                logger.warning("Enrich failed for book %s: %s", book["id"], e)
                try:
                    cur.execute(
                        "UPDATE native_books SET enrich_status='error', enriched_at=NOW() WHERE id=%s",
                        (book["id"],),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()

            with _enrich_lock:
                _enrich_job["processed"] += 1
                if status == "ok":
                    _enrich_job["succeeded"] += 1
                elif status == "no_match":
                    _enrich_job["no_match"] += 1
                else:
                    _enrich_job["errors"] += 1

            time.sleep(delay)
    except Exception as e:
        logger.exception("Native enrichment aborted")
        with _enrich_lock:
            _enrich_job["error"] = str(e)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        with _enrich_lock:
            _enrich_job["running"] = False
            _enrich_job["current"] = None
            _enrich_job["finished_at"] = datetime.now(timezone.utc).isoformat()


@router.get("/enrich/status", summary="Metadata enrichment job status")
def enrich_status(request: Request):
    _require_admin(request)  # exposes the title being processed + library-wide counts
    with _enrich_lock:
        job = dict(_enrich_job)
    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) AS total, COUNT(cover_url) AS with_cover, "
            "COUNT(*) FILTER (WHERE enrich_status='no_match') AS no_match "
            "FROM native_books"
        )
        row = cur.fetchone()
        conn.close()
        job["library"] = {
            "total": row["total"],
            "with_cover": row["with_cover"],
            "no_match": row["no_match"],
        }
    except Exception:
        job["library"] = None
    return job


def start_enrich_job(force: bool = False) -> bool:
    """Kick off the background bulk enrichment. Returns False if one's running.
    Callable from endpoints AND from auto-triggers (import / manual add)."""
    from .. import settings_store
    from ..settings_store import HARDCOVER_TOKEN_KEY
    with _enrich_lock:
        if _enrich_job["running"]:
            return False
        _enrich_job.update(
            running=True, cancel=False, processed=0, total=0,
            succeeded=0, no_match=0, errors=0, current=None,
            started_at=datetime.now(timezone.utc).isoformat(), finished_at=None,
        )
    token = settings_store.get_setting(HARDCOVER_TOKEN_KEY)
    threading.Thread(target=_run_bulk_enrich, args=(force, token), daemon=True).start()
    return True


# One worker, one queue: adding a book used to spawn an unbounded thread each,
# so a barcode-scanning session of 300 books meant 300 concurrent threads
# hitting Hardcover at once (429s, every book stamped no_match) and 300
# Postgres connections held at the same time.
import queue as _queue
_enrich_q: "_queue.Queue[int]" = _queue.Queue()
_enrich_worker: Optional[threading.Thread] = None
_enrich_worker_lock = threading.Lock()


def _enrich_book_async(book_id: int) -> None:
    """Queue a single new book for background enrichment (used on manual add)."""
    global _enrich_worker
    _enrich_q.put(int(book_id))
    with _enrich_worker_lock:
        if _enrich_worker is None or not _enrich_worker.is_alive():
            _enrich_worker = threading.Thread(target=_enrich_loop, name="native-enrich", daemon=True)
            _enrich_worker.start()


def _enrich_loop() -> None:
    from .. import settings_store
    from ..settings_store import HARDCOVER_TOKEN_KEY
    while True:
        book_id = _enrich_q.get()
        try:
            token = settings_store.get_setting(HARDCOVER_TOKEN_KEY)
            conn = _pg()
            try:
                cur = conn.cursor()
                cur.execute("SELECT id, title, isbn, isbn13 FROM native_books WHERE id=%s", (book_id,))
                b = cur.fetchone()
                if b:
                    _enrich_one(cur, dict(b), token)
                    conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.warning("Auto-enrich for book %s failed: %s", book_id, e)
        finally:
            _enrich_q.task_done()
        time.sleep(1.0 if token else 0.34)   # same pacing as the bulk job


@router.post("/enrich", summary="Start bulk metadata enrichment (background)")
def start_bulk_enrich(request: Request, force: bool = Query(False, description="Re-process every book, even those already matched")):
    _require_admin(request)
    from .. import settings_store
    from ..settings_store import HARDCOVER_TOKEN_KEY
    if not start_enrich_job(force):
        raise HTTPException(status_code=409, detail="Enrichment already running")
    return {"status": "started", "hardcover": bool(settings_store.get_setting(HARDCOVER_TOKEN_KEY))}


@router.post("/enrich/cancel", summary="Cancel a running enrichment job")
def cancel_bulk_enrich(request: Request):
    _require_admin(request)
    with _enrich_lock:
        if not _enrich_job["running"]:
            return {"status": "not_running"}
        _enrich_job["cancel"] = True
    return {"status": "cancelling"}


@router.post("/{book_id}/enrich", response_model=NativeBook, summary="Enrich one book (synchronous)")
def enrich_one_book(book_id: int, request: Request):
    _require_admin(request)
    from .. import settings_store
    from ..settings_store import HARDCOVER_TOKEN_KEY

    token = settings_store.get_setting(HARDCOVER_TOKEN_KEY)
    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute("SELECT id, title, isbn, isbn13 FROM native_books WHERE id=%s", (book_id,))
        book = cur.fetchone()
        if not book:
            conn.close()
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
        _enrich_one(cur, dict(book), token)
        conn.commit()
        cur.execute("SELECT * FROM native_books WHERE id=%s", (book_id,))
        row = cur.fetchone()
        conn.close()
        return NativeBook(**dict(row))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Enrichment error: {e}")


@router.get("/{book_id}/cover", summary="Serve a native book cover (proxied + cached)")
def get_native_cover(book_id: int, request: Request):
    from .. import access
    allowed = access.restriction_for_request(request)
    if allowed is not None:
        try:
            c = _pg(); cc = c.cursor()
            cc.execute("SELECT categories FROM native_books WHERE id=%s", (book_id,))
            r = cc.fetchone(); c.close()
        except Exception:
            r = None
        if not r or not access.is_native_allowed(r.get("categories"), allowed):
            raise HTTPException(status_code=404, detail="No cover")

    # Serve from disk cache if present.
    path = _cover_path(book_id)
    if os.path.exists(path):
        try:
            with open(path, "rb") as f:
                blob = f.read()
            content_type = "image/jpeg"
            tpath = path + ".type"
            if os.path.exists(tpath):
                with open(tpath) as tf:
                    content_type = tf.read().strip() or "image/jpeg"
            content_type = _safe_image_ct(content_type)
            return _cover_response(request, blob, content_type)
        except Exception:
            pass

    # Cache miss — fetch the stored external URL, cache, and serve.
    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute("SELECT cover_url, title, author, cover_variant FROM native_books WHERE id=%s", (book_id,))
        row = cur.fetchone()
        conn.close()
    except Exception:
        row = None

    if not row:
        raise HTTPException(status_code=404, detail="No cover")

    url = row.get("cover_url")
    if url and url.startswith(("http://", "https://")):
        from .. import metadata
        downloaded = metadata.download_cover(url)
        if downloaded:
            blob, content_type = downloaded
            _cache_cover(book_id, blob, content_type)
            return _cover_response(request, blob, _safe_image_ct(content_type))
        # fall through to a generated cover if the external fetch fails

    # No real cover — serve a Calibre-style generated cover (title + author).
    return _generated_cover(row.get("title"), row.get("author"), row.get("cover_variant"), request)


def _cover_response(request, blob: bytes, content_type: str) -> Response:
    """Serve cover bytes with a validator, and cache by how the URL was asked for:
      * `?v=<cover_rev>` (what our serializers hand out): the URL itself changes
        when the cover does, so it may be kept for a month.
      * bare URL (clients that build it themselves -- iOS, a few web pages):
        must revalidate. The ETag makes that a 304 with no body, and a replaced
        cover shows up at once instead of up to 30 days later."""
    import hashlib
    etag = '"' + hashlib.sha1(blob).hexdigest()[:20] + '"'
    versioned = request is not None and "v" in request.query_params
    headers = {"ETag": etag,
               "Cache-Control": "private, max-age=2592000" if versioned else "private, no-cache"}
    if request is not None and request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=blob, media_type=content_type, headers=headers)


# A proxied/remote cover URL is admin-set; never re-serve it with an
# attacker-influenced Content-Type. Clamp to a raster allowlist so a scripted
# SVG (or text/html) opened as a top-level navigation can't execute in-origin.
# (Our own generated cover below is trusted, html-escaped SVG — not clamped.)
_SAFE_IMAGE_CT = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}


def _safe_image_ct(ct: str) -> str:
    return ct if (ct or "").split(";")[0].strip().lower() in _SAFE_IMAGE_CT else "image/jpeg"


def _generated_cover(title, author, variant, request=None) -> Response:
    """Drawn from the title and author, so it changes when THEY do -- which
    `cover_rev` doesn't track. Always revalidated (it's a tiny SVG and the ETag
    turns that into a 304), never cached blind."""
    from .. import cover_gen
    import hashlib
    svg = cover_gen.generate_svg(title or "Untitled", author or "", variant).encode("utf-8")
    etag = '"' + hashlib.sha1(svg).hexdigest()[:20] + '"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if request is not None and request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=svg, media_type="image/svg+xml", headers=headers)


@router.post("/{book_id}/cover/generate", response_model=NativeBook, summary="Cycle the generated cover style")
def regenerate_native_cover(book_id: int, request: Request):
    """Pick the next generated-cover palette for a book with no uploaded cover."""
    _require_admin(request)
    from .. import cover_gen
    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute("SELECT title, author, cover_variant FROM native_books WHERE id=%s", (book_id,))
        row = cur.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
        current = (row["cover_variant"] if row["cover_variant"] is not None
                   else cover_gen.variant_index(row["title"], row["author"], None))
        nxt = (current + 1) % cover_gen.NUM_PALETTES
        cur.execute(
            "UPDATE native_books SET cover_variant=%s, cover_rev=COALESCE(cover_rev,0)+1, updated_at=NOW() WHERE id=%s RETURNING *",
            (nxt, book_id),
        )
        updated = cur.fetchone()
        conn.commit()
        conn.close()
        return NativeBook(**dict(updated))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database error: {e}")


_MAX_COVER_BYTES = 10 * 1024 * 1024  # 10 MB


@router.post("/{book_id}/cover", response_model=NativeBook, summary="Upload a cover image for a native book")
def upload_native_cover(book_id: int, request: Request, file: UploadFile = File(...)):
    # Plain `def`: file + Postgres I/O belongs in the threadpool, not on the loop.
    _require_admin(request)
    content_type = file.content_type or "image/jpeg"
    if not content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="File must be an image")
    if file.size is not None and file.size > _MAX_COVER_BYTES:
        raise HTTPException(status_code=413, detail="Image too large (max 10 MB)")
    blob = file.file.read(_MAX_COVER_BYTES + 1)   # bounded read, never the whole body
    if not blob:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(blob) > _MAX_COVER_BYTES:
        raise HTTPException(status_code=413, detail="Image too large (max 10 MB)")

    try:
        conn = _pg()
        cur = conn.cursor()
        # Sentinel cover_url marks a manually-uploaded cover served from cache.
        cur.execute(
            """
            UPDATE native_books
               SET cover_url = %s, cover_rev = COALESCE(cover_rev,0)+1, metadata_source = 'manual',
                   enrich_status = 'manual', enriched_at = NOW(), updated_at = NOW()
             WHERE id = %s
            RETURNING *
            """,
            (f"manual:{book_id}", book_id),
        )
        row = cur.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
        _cache_cover(book_id, blob, content_type)
        conn.commit()
        conn.close()
        return NativeBook(**dict(row))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database error: {e}")


@router.delete("/{book_id}/cover", response_model=NativeBook, summary="Remove a native book's cover")
def delete_native_cover(book_id: int, request: Request):
    _require_admin(request)
    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute(
            "UPDATE native_books SET cover_url = NULL, cover_rev = COALESCE(cover_rev,0)+1, updated_at = NOW() WHERE id = %s RETURNING *",
            (book_id,),
        )
        row = cur.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
        conn.commit()
        conn.close()
        for ext in ("", ".type"):
            try:
                os.remove(_cover_path(book_id) + ext)
            except OSError:
                pass
        return NativeBook(**dict(row))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database error: {e}")


# Every table that references a native book by (book_id, book_source='native').
# None of them is a real FK, so whoever deletes a native book clears these first
# -- one list, shared with the Goodreads undo, so the two can't drift apart.
NATIVE_REFERENCE_TABLES = ("shelf_books", "book_ownership", "lending", "reading_progress",
                           "document_map", "read_log", "wishlist", "book_ratings")


@router.delete("/{book_id}", status_code=204, summary="Delete a native (physical/digital) book (admin)")
def delete_native_book(book_id: int, request: Request):
    _require_admin(request)
    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute("SELECT id FROM native_books WHERE id = %s", (book_id,))
        if not cur.fetchone():
            conn.close()
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
        # book_id is a plain integer in these tables (not an FK to native_books),
        # so nothing cascades — clear every 'native' reference explicitly, then the
        # book row, in one transaction. Table names are hardcoded literals.
        for tbl in NATIVE_REFERENCE_TABLES:
            cur.execute(
                f"DELETE FROM {tbl} WHERE book_id = %s AND book_source = 'native'",
                (book_id,),
            )
        cur.execute("DELETE FROM native_books WHERE id = %s", (book_id,))
        conn.commit()
        conn.close()
        # Best-effort: drop any cached/uploaded cover files for this book.
        for ext in ("", ".type"):
            try:
                os.remove(_cover_path(book_id) + ext)
            except OSError:
                pass
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database error: {e}")
