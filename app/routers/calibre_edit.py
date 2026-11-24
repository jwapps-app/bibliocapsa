"""
Calibre edit overlay endpoints.

Edits to Calibre books are stored in PostgreSQL and merged over Calibre on read
(see app/calibre_overlay.py). They accumulate as "pending" until a deliberate
Sync to Calibre (POST /sync below). Admin only — these affect the shared library.
"""

from fastapi import APIRouter, HTTPException, Request, UploadFile, File, Query
from .. import schemas as S
from pydantic import BaseModel
from typing import Optional
import os
import uuid

from .. import calibre_overlay as overlay
from .. import calibre_sync

router = APIRouter()

ALLOWED_UPLOAD_EXT = {"epub", "pdf", "mobi", "azw3", "azw", "fb2", "txt", "cbz", "cbr", "docx", "rtf"}
MAX_UPLOAD_BYTES = 300 * 1024 * 1024  # 300 MB


from ..auth import require_admin as _require_admin


class CalibreEdit(BaseModel):
    title: Optional[str] = None
    authors: Optional[list[str]] = None
    comment: Optional[str] = None
    series: Optional[str] = None
    series_index: Optional[float] = None
    tags: Optional[list[str]] = None
    publisher: Optional[str] = None
    pubdate: Optional[str] = None
    rating: Optional[int] = None
    isbn: Optional[str] = None
    custom: Optional[dict] = None  # {column_label: value} for Calibre custom columns


@router.put("/books/{book_id}", summary="Save pending Calibre metadata edits (admin)")
def edit_book(book_id: int, body: CalibreEdit, request: Request):
    _require_admin(request)
    # Only fields explicitly provided are recorded (so callers can patch one field).
    fields = body.model_dump(exclude_unset=True)
    custom = fields.pop("custom", None) or {}
    for label, value in custom.items():
        fields[f"custom:{label}"] = value
    if not fields:
        raise HTTPException(status_code=400, detail="No fields to edit")
    if "rating" in fields and fields["rating"] is not None and not (0 <= fields["rating"] <= 5):
        raise HTTPException(status_code=400, detail="Rating must be 0–5")
    overlay.set_edits(book_id, fields)
    calibre_sync.queue_auto_sync(book_id)  # no-op unless auto-sync is enabled
    return {"ok": True, "book_id": book_id, "fields": list(fields)}


_MISSING_WHERE = {
    "description": "NOT EXISTS (SELECT 1 FROM comments c WHERE c.book = b.id)",
    "pubdate": "(b.pubdate IS NULL OR b.pubdate LIKE '0101%')",
    "series": "NOT EXISTS (SELECT 1 FROM books_series_link l WHERE l.book = b.id)",
    "publisher": "NOT EXISTS (SELECT 1 FROM books_publishers_link l WHERE l.book = b.id)",
    "isbn": "NOT EXISTS (SELECT 1 FROM identifiers i WHERE i.book = b.id AND i.type='isbn')",
    "tags": "NOT EXISTS (SELECT 1 FROM books_tags_link l WHERE l.book = b.id)",
}


@router.get("/missing", response_model=S.MissingBooks, response_model_exclude_unset=True, summary="Digital books missing a metadata field (admin)")
def missing_books(request: Request, field: str = "description",
                  page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200)):
    _require_admin(request)
    where = _MISSING_WHERE.get(field)
    if not where:
        raise HTTPException(status_code=400, detail=f"Unknown field '{field}'")
    from ..database import get_conn
    offset = (page - 1) * page_size
    with get_conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM books b WHERE {where}").fetchone()[0]
        rows = conn.execute(
            f"SELECT b.id, b.title, b.author_sort FROM books b WHERE {where} "
            f"ORDER BY b.timestamp DESC LIMIT ? OFFSET ?",
            (page_size, offset),
        ).fetchall()
    return {"total": total, "field": field, "page": page, "page_size": page_size,
            "items": [{"id": r["id"], "title": r["title"], "author": r["author_sort"]} for r in rows]}


class ReadStatus(BaseModel):
    status: Optional[str] = None     # 'read' | 'reading' | None (unread)
    date_read: Optional[str] = None  # 'YYYY-MM-DD'


@router.get("/read-status/{book_id}", response_model=S.ReadStatusOut, response_model_exclude_unset=True, summary="Get a Calibre book's read/unread status")
def get_read_status(book_id: int, request: Request):
    from .. import calibre_read, access
    from ..database import get_conn
    with get_conn() as conn:
        if not access.is_calibre_book_allowed(conn, book_id, access.restriction_for_request(request)):
            raise HTTPException(status_code=404, detail="Not found")
    return calibre_read.get_status(book_id)


@router.put("/read-status/{book_id}", summary="Set a Calibre book's read/unread status (admin)")
def set_read_status(book_id: int, body: ReadStatus, request: Request):
    _require_admin(request)
    from .. import calibre_read, read_history, auth
    from datetime import date as _date
    # Default the finish date to today when marking Read without one, so the date
    # is also queued into Calibre's mapped "date read" column (parity with the
    # KOReader 99% path, which always supplies a date).
    date_read = body.date_read
    if body.status == "read" and not date_read:
        date_read = _date.today().isoformat()
    result = calibre_read.set_status(book_id, body.status, date_read)
    # Marking Read logs a finish date in the running read history (deduped per
    # day, so toggling doesn't spam). Adjust/add/remove dates via /reading/history.
    if result["status"] == "read":
        user = auth.authenticate_request(request)
        if user:
            read_history.add(book_id, "calibre", user["id"],
                             result["date_read"] or _date.today().isoformat(),
                             source="toggle", dedupe=True)
    return result


class CommunityRating(BaseModel):
    rating: Optional[float] = None


@router.post("/community-rating/{book_id}", summary="Store a Calibre book's community rating (admin)")
def set_community_rating(book_id: int, body: CommunityRating, request: Request):
    _require_admin(request)
    from .. import community
    community.set_calibre_rating(book_id, body.rating)
    return {"ok": True}


@router.get("/lookup", summary="Search external sources for metadata candidates")
def lookup(request: Request, title: str, author: Optional[str] = None):
    # Any signed-in user: it is a read-only title search, and the personal
    # Want-to-Read page depends on it -- as an admin-only route, members got a
    # bare failure there. Still rate-limited per user below; APPLYING a result
    # to a library book remains admin-only (PUT /books/{id}).
    from .. import metadata, ratelimit
    ratelimit.check(ratelimit.client_key(request, "lookup"), limit=20, window=60)
    from .. import settings_store
    from ..settings_store import HARDCOVER_TOKEN_KEY
    token = settings_store.get_setting(HARDCOVER_TOKEN_KEY)
    return metadata.search_candidates(title, author, token)


@router.post("/enrich", summary="Start bulk metadata lookup → overlay (admin)")
def start_enrich(request: Request, force: bool = False):
    _require_admin(request)
    from .. import calibre_enrich
    from .. import settings_store
    from ..settings_store import HARDCOVER_TOKEN_KEY
    token = settings_store.get_setting(HARDCOVER_TOKEN_KEY)
    if not calibre_enrich.start(token, force):
        raise HTTPException(status_code=409, detail="Enrichment already running")
    return {"status": "started", "hardcover": bool(token)}


@router.get("/enrich/status", summary="Bulk enrichment status (admin)")
def enrich_status(request: Request):
    _require_admin(request)
    from .. import calibre_enrich
    return calibre_enrich.status()


@router.post("/enrich/cancel", summary="Cancel bulk enrichment (admin)")
def enrich_cancel(request: Request):
    _require_admin(request)
    from .. import calibre_enrich
    calibre_enrich.cancel()
    return {"status": "cancelling"}


class ReadingMap(BaseModel):
    read: Optional[str] = None
    progress: Optional[str] = None
    date: Optional[str] = None


@router.get("/reading-map", response_model=S.ReadingColumnMap, response_model_exclude_unset=True, summary="Reading→column mapping")
def get_reading_map(request: Request):
    # Read-only config (which columns hold read/progress/date) — any signed-in
    # user may read it (the sort menu uses it to de-dupe the Date Read option).
    from .. import settings_store
    return {"read": settings_store.get_setting("reading_col_read"),
            "progress": settings_store.get_setting("reading_col_progress"),
            "date": settings_store.get_setting("reading_col_date")}


@router.put("/reading-map", summary="Save reading→column mapping (admin)")
def set_reading_map(body: ReadingMap, request: Request):
    _require_admin(request)
    from .. import settings_store
    settings_store.set_setting("reading_col_read", body.read or None)
    settings_store.set_setting("reading_col_progress", body.progress or None)
    settings_store.set_setting("reading_col_date", body.date or None)
    return {"ok": True}


def _queue_reading_updates(username, user_id) -> dict:
    """Fold a user's KOReader progress into the pending Calibre queue: books at
    >=99% become 'read' (logging a finish date), and the mapped read / progress /
    date columns are queued for the next Sync. Also mirrors status into
    Bibliocapsa's own store so KOReader-read books show in the Read/Unread filter.
    Returns {queued, books_with_progress}; a graceful no-op when no reading
    columns are mapped or there's no progress."""
    from .. import calibre_custom, calibre_read, read_history
    from .. import settings_store
    from ..database import get_conn
    from datetime import datetime

    col_read = settings_store.get_setting("reading_col_read")
    col_prog = settings_store.get_setting("reading_col_progress")
    col_date = settings_store.get_setting("reading_col_date")
    if not (col_read or col_prog or col_date) or not username:
        return {"queued": 0, "books_with_progress": 0}

    conn = overlay._pg()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT dm.book_id AS book_id, kp.percentage AS pct, "
            "EXTRACT(EPOCH FROM kp.updated_at)::bigint AS ts "
            "FROM kosync_progress kp JOIN document_map dm ON dm.document = kp.document "
            "WHERE kp.username = %s AND dm.book_source = 'calibre'",
            (username,),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    best: dict = {}  # book_id -> (pct, ts), keeping furthest progress
    for r in rows:
        bid, pct = r["book_id"], (r["pct"] or 0)
        if bid not in best or pct > best[bid][0]:
            best[bid] = (pct, r["ts"])

    queued = 0
    with get_conn() as cal:
        # Only books still in Calibre — an orphaned document_map (from a deleted
        # book) would otherwise queue a progress edit that can never sync and
        # reappears as a permanent failure on every Sync.
        existing = set()
        if best:
            ph = ",".join("?" * len(best))
            existing = {r["id"] for r in cal.execute(
                f"SELECT id FROM books WHERE id IN ({ph})", list(best)).fetchall()}
        for bid, (pct, ts) in best.items():
            if bid not in existing:
                continue
            frac = pct if pct <= 1 else pct / 100.0
            pct100 = max(0, min(100, round(frac * 100)))
            read = frac >= 0.99
            # Local date, so a book finished at 8 pm lands on TODAY in the
            # configured zone (Settings > Reading statistics), matching the
            # device and the stats — not on tomorrow's UTC date.
            date_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            # Mirror into Bibliocapsa's own read-status store so KOReader-read
            # books show in the unified Read/Unread filter (read or in-progress).
            cur_status = calibre_read.get_status(bid).get("status")
            if read and cur_status != "read":
                calibre_read.set_status(bid, "read", date_str)
                if user_id:
                    read_history.add(bid, "calibre", user_id, date_str, source="koreader", dedupe=True)
            elif not read and frac > 0.01 and not cur_status:
                calibre_read.set_status(bid, "reading", None)
            cur_custom = {c["label"]: c["value"] for c in calibre_custom.fetch_for_book(cal, bid)}
            edits: dict = {}
            if col_prog and cur_custom.get(col_prog) != pct100:
                edits[f"custom:{col_prog}"] = pct100
            if col_read and read and not bool(cur_custom.get(col_read)):
                edits[f"custom:{col_read}"] = True
            if col_date and read and not cur_custom.get(col_date):
                edits[f"custom:{col_date}"] = date_str
            if edits:
                overlay.set_edits(bid, edits)
                calibre_sync.queue_auto_sync(bid)
                queued += 1
    return {"queued": queued, "books_with_progress": len(best)}


@router.post("/reading-sync", summary="Queue Calibre column updates from KOReader reading (admin)")
def reading_sync(request: Request):
    _require_admin(request)
    from .. import auth
    from .. import settings_store
    if not (settings_store.get_setting("reading_col_read") or settings_store.get_setting("reading_col_progress")
            or settings_store.get_setting("reading_col_date")):
        raise HTTPException(status_code=400, detail="Configure reading columns first")
    u = auth.authenticate_request(request) or {}
    return _queue_reading_updates(u.get("username"), u.get("id"))


@router.get("/custom-columns", response_model=list[S.CustomColumnDef], response_model_exclude_unset=True, summary="Calibre custom-column definitions")
def custom_columns():
    from ..database import get_conn
    from .. import calibre_custom
    with get_conn() as conn:
        return calibre_custom.list_columns(conn)


@router.get("/pending", response_model=S.PendingChanges, response_model_exclude_unset=True, summary="Pending Calibre edits + uploads (admin)")
def get_pending(request: Request):
    _require_admin(request)
    items = overlay.pending()
    uploads = overlay.list_uploads()
    return {
        "count": sum(len(i["fields"]) for i in items) + len(uploads),
        "books": len(items),
        "items": items,
        "uploads": uploads,
    }


@router.get("/pending/count", response_model=S.Count, response_model_exclude_unset=True, summary="Pending edit + upload count (admin)")
def pending_count(request: Request):
    _require_admin(request)
    return {"count": overlay.pending_count() + overlay.uploads_count()}


@router.post("/upload", summary="Upload a new book to queue for Calibre (admin)")
def upload_book(
    request: Request,
    file: UploadFile = File(...),
    apply: bool = Query(False, description="Add the file to Calibre now instead of queueing it, and "
                                           "return the Calibre book it became as `book_id`."),
):
    # A plain `def` on purpose: this runs `ebook-meta` (a Calibre process that
    # can take many seconds on a large PDF), writes up to 300 MB to disk and
    # talks to Postgres. As an `async def` all of that ran ON the event loop and
    # froze every other request for the duration of each upload.
    _require_admin(request)
    from .. import calibre_sync
    ext = os.path.splitext(file.filename or "")[1].lower().lstrip(".")
    if ext not in ALLOWED_UPLOAD_EXT:
        raise HTTPException(status_code=400, detail=f"Unsupported file type .{ext}")
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 300 MB)")

    os.makedirs(overlay.UPLOADS_DIR, exist_ok=True)
    stored = f"{uuid.uuid4().hex}.{ext}"
    path = os.path.join(overlay.UPLOADS_DIR, stored)
    # Stream from the spooled upload to disk with a running cap, instead of
    # materialising the whole file as one bytes object first.
    size = 0
    try:
        with open(path, "wb") as out:
            while True:
                chunk = file.file.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="File too large (max 300 MB)")
                out.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="Empty file")
    except Exception:
        try:
            os.remove(path)
        except OSError:
            pass
        raise

    title, authors = calibre_sync.extract_book_metadata(path)
    # ebook-meta echoes the on-disk (uuid) name when a file has no embedded title;
    # fall back to the original upload name in that case.
    if not title or title == os.path.splitext(stored)[0]:
        title = os.path.splitext(file.filename or "Untitled")[0]
    rec = overlay.add_upload(stored, file.filename, title, authors, ext, size)
    if not apply:
        return rec
    # apply=true: straight into Calibre, all or nothing. Whether it worked or
    # not the file leaves the queue -- on success it is in the library; on
    # failure the client still holds its own copy and retries, and a stray
    # queued duplicate would be added a second time by the next Sync.
    try:
        result = calibre_sync.add_upload_now(rec)
    except calibre_sync.UploadNotAdded as e:
        # 424, not 5xx: the app scrubs every 5xx detail to "Internal server
        # error", and the admin doing the import needs Calibre's actual reason
        # ("Forbidden" = content server not started with writes enabled, ...) --
        # the same text the Sync page already shows them.
        status = 409 if e.kind in ("busy", "duplicate") else 424
        raise HTTPException(status_code=status, detail=e.detail)
    finally:
        overlay.discard_upload(rec["id"])
    return {**rec, "applied": True, **result}


@router.get("/uploads", summary="Pending uploads (admin)")
def get_uploads(request: Request):
    _require_admin(request)
    return overlay.list_uploads()


@router.delete("/uploads/{upload_id}", summary="Discard a pending upload (admin)")
def discard_upload(upload_id: int, request: Request):
    _require_admin(request)
    overlay.discard_upload(upload_id)
    return {"ok": True}


@router.delete("/books/{book_id}", summary="Discard pending edits for a book (admin)")
def discard_book(book_id: int, request: Request, field: Optional[str] = None):
    _require_admin(request)
    overlay.discard(book_id, field)
    return {"ok": True}


class SyncRequest(BaseModel):
    confirm: bool = False


@router.post("/sync", summary="Push pending edits to Calibre via calibredb (admin)")
def sync_to_calibre(body: SyncRequest, request: Request):
    _require_admin(request)
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Confirmation required")
    from .. import calibre_sync, auth
    # Fold the signed-in user's latest KOReader reading (read status / % / finish
    # date) into the pending queue first — so finishing a book at >=99% and then
    # hitting Sync pushes its status + date to Calibre in one step, no separate
    # "Queue reading updates". Best-effort: never let it block the actual push.
    try:
        u = auth.authenticate_request(request) or {}
        _queue_reading_updates(u.get("username"), u.get("id"))
    except Exception:
        import logging
        logging.getLogger(__name__).warning("reading updates could not be queued before sync", exc_info=True)
    try:
        return calibre_sync.run_sync()
    except calibre_sync.SyncBusy:
        raise HTTPException(status_code=409, detail="A sync to Calibre is already running — wait for it to finish.")
