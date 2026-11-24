"""
Reading progress — tracks position per book per user per device.
Works with KOSync for cross-device sync.
"""

from fastapi import APIRouter, HTTPException, Request
from .. import schemas as S
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from ..schemas import BookSource

router = APIRouter()


class ProgressUpdate(BaseModel):
    device: Optional[str] = None
    book_source: BookSource = "calibre"
    progress: Optional[float] = None   # 0.0 to 1.0
    current_page: Optional[int] = None
    total_pages: Optional[int] = None
    cfi: Optional[str] = None          # EPUB CFI position string
    percentage: Optional[float] = None


class ReadingProgress(BaseModel):
    id: int
    book_id: int
    book_source: str
    user_id: Optional[int] = None
    device: Optional[str] = None
    progress: Optional[float] = None
    current_page: Optional[int] = None
    total_pages: Optional[int] = None
    cfi: Optional[str] = None
    percentage: Optional[float] = None
    last_read_at: Optional[datetime] = None


import logging

from .. import access, book_cards, calibre_read
from ..database import get_conn
from ..deps import base_url, current_user, optional_user
from ..pg_database import pg

logger = logging.getLogger(__name__)


@router.get("/current", response_model=list[S.CurrentlyReading], response_model_exclude_unset=True, summary="Books the current user is reading (from KOReader sync)")
def current_reading(request: Request):
    """Join the user's KOSync progress → document_map → Calibre book."""
    user = optional_user(request)
    username = user.get("username") if user else None
    if not username:
        return []
    with pg() as cur:
        cur.execute(
            """
            SELECT dm.book_id, dm.book_source, kp.percentage, kp.progress, kp.device,
                   EXTRACT(EPOCH FROM kp.updated_at)::bigint AS updated_at
            FROM kosync_progress kp
            JOIN document_map dm ON dm.document = kp.document
            WHERE kp.username = %s AND dm.book_source = 'calibre'
            ORDER BY kp.updated_at DESC
            """,
            (username,),
        )
        rows = cur.fetchall()

    allowed = access.restriction_for_request(request)
    # A book THIS USER finished leaves Currently Reading on its own, keeping its
    # progress/stats. Personal on purpose: someone else marking the same book
    # read must not remove it from this list (see calibre_read.finished_for).
    latest: dict = {}
    for r in rows:
        latest[r["book_id"]] = max(latest.get(r["book_id"]) or 0, r["updated_at"] or 0)
    finished = calibre_read.finished_for(user.get("id"), latest)

    # One batched lookup; books the genre allow-list hides are simply absent.
    ids = list(dict.fromkeys(r["book_id"] for r in rows if r["book_id"] not in finished))
    with get_conn() as cal:
        meta = book_cards.calibre_briefs(cal, ids, allowed)

    url = base_url(request)
    out, emitted = [], set()
    for r in rows:  # preserve most-recent-first order, one entry per book
        bid = r["book_id"]
        if bid in emitted or bid not in meta:
            continue
        emitted.add(bid)
        has_cover = bool(meta[bid]["has_cover"])
        out.append({
            "book_id": bid,
            "book_source": "calibre",
            "title": meta[bid]["title"],
            "has_cover": has_cover,
            "cover_url": book_cards.calibre_cover_url(url, bid) if has_cover else None,
            "percentage": r["percentage"],
            "device": r["device"],
            "updated_at": r["updated_at"],
        })
    return out


class WebProgress(BaseModel):
    percentage: float
    cfi: Optional[str] = None          # exact browser position (epub.js CFI, or PDF page)
    ko_progress: Optional[str] = None  # KOReader value: crengine xpointer (epub) or page (pdf)
    format: Optional[str] = "epub"     # which format is being read (epub | pdf)


def _doc_for_book(cur, book_id: int, fmt: Optional[str] = None) -> Optional[str]:
    """Document hash for a book, preferring the given format (else EPUB)."""
    prefer = (fmt or "epub").lower()
    cur.execute(
        """SELECT document FROM document_map
           WHERE book_id = %s AND book_source = 'calibre'
           ORDER BY (format = %s) DESC, updated_at DESC LIMIT 1""",
        (book_id, prefer),
    )
    r = cur.fetchone()
    return r["document"] if r else None


def _web_device(fmt: Optional[str]) -> str:
    # Per-format browser device so EPUB and PDF progress don't collide.
    return f"bibliocapsa-web-{(fmt or 'epub').lower()}"


@router.get("/book/{book_id}", response_model=S.BookProgress, response_model_exclude_unset=True, summary="Reading progress for one book (browser + synced)")
def get_book_progress(book_id: int, request: Request, format: Optional[str] = "epub"):
    """Returns the browser's exact position and the latest synced position for
    the given format. The reader opens at whichever is newer."""
    user = optional_user(request)
    if not user:
        return {"browser": None, "synced": None}
    fmt = (format or "epub").lower()
    with pg() as cur:
        cur.execute(
            """SELECT cfi, percentage, EXTRACT(EPOCH FROM last_read_at)::bigint AS ts
               FROM reading_progress
               WHERE book_id = %s AND book_source = 'calibre' AND user_id = %s
                 AND device = %s""",
            (book_id, user["id"], _web_device(fmt)),
        )
        br = cur.fetchone()
        # Latest sync for this format's document (falls back to any if no
        # format-specific document hash is mapped yet).
        cur.execute(
            """SELECT kp.percentage, kp.progress, kp.device, EXTRACT(EPOCH FROM kp.updated_at)::bigint AS ts
               FROM kosync_progress kp JOIN document_map dm ON dm.document = kp.document
               WHERE dm.book_id = %s AND dm.book_source = 'calibre' AND kp.username = %s
               ORDER BY (dm.format = %s) DESC, kp.updated_at DESC LIMIT 1""",
            (book_id, user.get("username"), fmt),
        )
        sy = cur.fetchone()
    return {"browser": dict(br) if br else None, "synced": dict(sy) if sy else None}


@router.post("/book/{book_id}", summary="Save browser reading progress for one book")
def save_book_progress(book_id: int, body: WebProgress, request: Request):
    user = current_user(request)
    with pg() as cur:
        # Exact browser position (CFI) for same-device resume.
        cur.execute(
            """INSERT INTO reading_progress
                   (book_id, book_source, user_id, device, cfi, percentage, last_read_at)
               VALUES (%s, 'calibre', %s, %s, %s, %s, NOW())
               ON CONFLICT (book_id, book_source, user_id, device) DO UPDATE SET
                   cfi = EXCLUDED.cfi, percentage = EXCLUDED.percentage, last_read_at = NOW()""",
            (book_id, user["id"], _web_device(body.format), body.cfi, body.percentage),
        )
        # Mirror into KOSync so it shows in Currently Reading and syncs to
        # KOReader. KOReader applies `progress` per format: a crengine xpointer
        # for EPUB (chapter-level `/body/DocFragment[N]/body`) or a page number
        # for PDF — never an epub.js CFI. The client supplies the right value.
        doc = _doc_for_book(cur, book_id, body.format)
        if doc and user.get("username"):
            cur.execute(
                """INSERT INTO kosync_progress
                       (username, document, progress, percentage, device, device_id, updated_at)
                   VALUES (%s, %s, %s, %s, 'bibliocapsa-web', 'web', NOW())
                   ON CONFLICT (username, document) DO UPDATE SET
                       progress = EXCLUDED.progress, percentage = EXCLUDED.percentage,
                       device = EXCLUDED.device, updated_at = NOW()""",
                (user["username"], doc, body.ko_progress or "", body.percentage),
            )
    return {"ok": True}


@router.delete("/book/{book_id}", summary="Clear reading progress (remove from Currently Reading / mark unread)")
def reset_book_progress(book_id: int, request: Request):
    user = current_user(request)
    # All document hashes that map to this book: those recorded in document_map,
    # plus the partial-MD5 of the actual Calibre file(s) (covers un-mapped books).
    docs = set()
    try:
        from .. import koreader_stats as ks
        with get_conn() as cal:
            docs.update(ks.calibre_md5s(cal, book_id))
    except Exception as e:
        # Optional: a missing or unreadable file only means fewer hashes to clear.
        logger.info("no file hash for book %s (%s); clearing mapped documents only", book_id, e)
    with pg() as cur:
        cur.execute("SELECT document FROM document_map WHERE book_id = %s AND book_source='calibre'", (book_id,))
        docs.update(r["document"] for r in cur.fetchall())
        cleared_sync = 0
        if docs and user.get("username"):
            cur.execute("DELETE FROM kosync_progress WHERE username = %s AND document = ANY(%s)",
                        (user["username"], list(docs)))
            cleared_sync = cur.rowcount
        cur.execute("DELETE FROM reading_progress WHERE book_id = %s AND book_source='calibre' AND user_id = %s",
                    (book_id, user["id"]))
        cleared_browser = cur.rowcount
    return {"ok": True, "cleared_sync": cleared_sync, "cleared_browser": cleared_browser}


# ── Read history (running list of finish dates, per user) ────────────────────
class ReadDate(BaseModel):
    date_read: Optional[str] = None  # 'YYYY-MM-DD'


@router.get("/history/{book_source}/{book_id}", response_model=list[S.ReadHistoryEntry], response_model_exclude_unset=True, summary="A user's read dates for a book")
def get_read_history(book_source: BookSource, book_id: int, request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        return []
    from .. import read_history
    return read_history.list_for(book_id, book_source, user["id"])


@router.post("/history/{book_source}/{book_id}", summary="Add a read date (manual)")
def add_read_date(book_source: BookSource, book_id: int, body: ReadDate, request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    from .. import read_history
    from datetime import date as _date
    d = body.date_read or _date.today().isoformat()
    return read_history.add(book_id, book_source, user["id"], d, source="manual", dedupe=False)


@router.put("/history/entry/{entry_id}", summary="Adjust a read date")
def edit_read_date(entry_id: int, body: ReadDate, request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    from .. import read_history
    if not read_history.update(entry_id, user["id"], body.date_read):
        raise HTTPException(status_code=404, detail="Entry not found")
    return {"ok": True}


@router.delete("/history/entry/{entry_id}", summary="Delete a read date")
def delete_read_date(entry_id: int, request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    from .. import read_history
    if not read_history.delete(entry_id, user["id"]):
        raise HTTPException(status_code=404, detail="Entry not found")
    return {"ok": True}


@router.get("/{book_id}", response_model=list[ReadingProgress], summary="Get reading progress for a book")
def get_progress(book_id: int, request: Request, book_source: BookSource = "calibre"):
    user = current_user(request)
    with pg() as cur:
        # Scoped to the caller — never expose other users' progress.
        cur.execute(
            "SELECT * FROM reading_progress WHERE book_id = %s AND book_source = %s AND user_id = %s "
            "ORDER BY last_read_at DESC",
            (book_id, book_source, user["id"])
        )
        return [ReadingProgress(**dict(r)) for r in cur.fetchall()]


@router.post("/{book_id}", response_model=ReadingProgress, summary="Update reading progress")
def update_progress(book_id: int, progress: ProgressUpdate, request: Request):
    user = current_user(request)
    with pg() as cur:
        cur.execute(
            """
            INSERT INTO reading_progress
                (book_id, book_source, user_id, device, progress, current_page,
                 total_pages, cfi, percentage, last_read_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
            ON CONFLICT (book_id, book_source, user_id, device)
            DO UPDATE SET
                progress      = EXCLUDED.progress,
                current_page  = EXCLUDED.current_page,
                total_pages   = EXCLUDED.total_pages,
                cfi           = EXCLUDED.cfi,
                percentage    = EXCLUDED.percentage,
                last_read_at  = NOW()
            RETURNING *
            """,
            (book_id, progress.book_source, user["id"], progress.device,
             progress.progress, progress.current_page, progress.total_pages,
             progress.cfi, progress.percentage)
        )
        return ReadingProgress(**dict(cur.fetchone()))
