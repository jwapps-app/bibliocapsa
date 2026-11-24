"""
Book cards: the one place a book becomes an API model.

Every list, shelf, feed and detail page shows the same book, so every one of
them builds it here. A field added to a card is added in this file once.

Two stores feed it:
  * Calibre's read-only SQLite library (`conn` arguments are SQLite connections)
  * `native_books` in PostgreSQL (physical books, and books added in-app)

Three shapes come out:
  * `BookSummary` / `BookDetail`  the library, search, sync and detail pages
  * `ShelfBook`                   the compact card shelves return

All queries are SELECT-only and batched: one query per related table for a whole
page, chunked under SQLite's parameter limit, never one per book.
"""

import sqlite3
from datetime import datetime, timezone
from typing import Iterable, Optional

from . import access
from . import calibre_overlay as overlay
from .pg_database import pg
from .schemas import Author, SeriesRef, TagRef, FormatRef, BookSummary, BookDetail, ShelfBook

# The columns of Calibre's `books` table a card is built from (alias `b`).
CALIBRE_BOOK_COLUMNS = ("b.id, b.title, b.sort, b.pubdate, b.last_modified, "
                        "b.has_cover, b.uuid, b.path, b.series_index, b.author_sort")

_NO_OWNERSHIP = {"has_digital": True, "has_physical": False, "physical_location": None}

_CHUNK = 500


def _chunks(ids):
    ids = list(ids)
    for i in range(0, len(ids), _CHUNK):
        yield ids[i:i + _CHUNK]


# ── Values ────────────────────────────────────────────────────────────────────

def parse_dt(val) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f%z",
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            dt = datetime.strptime(str(val), fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            continue
    return None


def parse_pubdate(val) -> Optional[datetime]:
    """A book's publication date, or None when Calibre has none. Calibre can't
    store "no date": it writes 0101-01-01 instead, and passing that through
    showed "Published: 101" (or 100, west of Greenwich) on every undated book."""
    dt = parse_dt(val)
    return None if dt is not None and dt.year <= 101 else dt


def calibre_epoch(ts) -> float:
    """A Calibre timestamp string as epoch seconds (0.0 when absent or unreadable)."""
    if not ts:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(ts))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def calibre_cover_url(base_url: str, book_id: int) -> str:
    """THE cover URL for a Calibre book. Only meaningful when it has a cover."""
    return f"{base_url}/api/covers/{book_id}"


def native_cover_url(base_url: str, nb: dict) -> str:
    """THE cover URL for a native book -- every serializer (library, shelves,
    search, detail) uses this one. Always our own endpoint (it serves uploaded,
    downloaded and generated covers alike; the raw `cover_url` column can be a
    `manual:` marker or a third-party URL, neither of which a client can load),
    and versioned by the persisted `cover_rev`, which changes whenever the image
    a client would see changes -- so covers can be cached hard and still update
    the moment they are replaced."""
    return f"{base_url}/api/native/books/{nb['id']}/cover?v={nb.get('cover_rev') or 0}"


# ── Ownership (PostgreSQL overlay on Calibre books) ───────────────────────────

def fetch_ownership_map(book_ids) -> dict:
    """{book_id: {has_digital, has_physical, physical_location}} for the Calibre
    books that have an ownership row. Raises if PostgreSQL is unavailable: a
    caller that showed defaults instead would report every book as digital-only."""
    ids = list(book_ids)
    if not ids:
        return {}
    with pg() as cur:
        cur.execute(
            "SELECT book_id, has_digital, has_physical, physical_location "
            "FROM book_ownership WHERE book_id = ANY(%s) AND book_source='calibre'",
            (ids,),
        )
        return {r["book_id"]: {"has_digital": r["has_digital"], "has_physical": r["has_physical"],
                               "physical_location": r["physical_location"]} for r in cur.fetchall()}


def physically_owned_calibre_ids() -> list[int]:
    """Ids of the Calibre books also owned as a physical copy."""
    with pg() as cur:
        cur.execute("SELECT book_id FROM book_ownership WHERE has_physical=TRUE AND book_source='calibre'")
        return [int(r["book_id"]) for r in cur.fetchall()]


# ── Calibre: related rows, batched ────────────────────────────────────────────

def _related(conn: sqlite3.Connection, book_ids) -> dict:
    """{book_id: {"authors": [...], "series": SeriesRef|None, "tags": [...],
                  "rating": float|None}} for every id (missing keys = empty)."""
    out = {bid: {"authors": [], "series": None, "tags": [], "rating": None} for bid in book_ids}
    for chunk in _chunks(book_ids):
        ph = ",".join("?" * len(chunk))
        # Authors in Calibre's own order (the link row order = the order on the
        # title page: "Heath & Chester-Robinson"), not alphabetical -- sorting
        # by name put a contributor ahead of the principal author.
        for r in conn.execute(
            f"SELECT bal.book AS book, a.id, a.name, a.sort FROM books_authors_link bal "
            f"JOIN authors a ON a.id = bal.author WHERE bal.book IN ({ph}) ORDER BY bal.book, bal.id",
            chunk,
        ):
            out[r["book"]]["authors"].append(Author(id=r["id"], name=r["name"], sort=r["sort"]))
        for r in conn.execute(
            f"SELECT bsl.book AS book, s.id, s.name, b.series_index FROM books_series_link bsl "
            f"JOIN series s ON s.id = bsl.series JOIN books b ON b.id = bsl.book "
            f"WHERE bsl.book IN ({ph}) ORDER BY bsl.book, bsl.id",
            chunk,
        ):
            if out[r["book"]]["series"] is None:   # a book is in at most one series
                out[r["book"]]["series"] = SeriesRef(id=r["id"], name=r["name"], series_index=r["series_index"])
        for r in conn.execute(
            f"SELECT btl.book AS book, t.id, t.name FROM books_tags_link btl "
            f"JOIN tags t ON t.id = btl.tag WHERE btl.book IN ({ph}) ORDER BY btl.book, t.name",
            chunk,
        ):
            out[r["book"]]["tags"].append(TagRef(id=r["id"], name=r["name"]))
        for r in conn.execute(
            f"SELECT brl.book AS book, r.rating FROM books_ratings_link brl "
            f"JOIN ratings r ON r.id = brl.rating WHERE brl.book IN ({ph}) ORDER BY brl.book, brl.id",
            chunk,
        ):
            if out[r["book"]]["rating"] is None and r["rating"] is not None:
                out[r["book"]]["rating"] = r["rating"] / 2.0   # Calibre stores 0-10; cards carry 0-5
    return out


def _related_detail(conn: sqlite3.Connection, book_ids) -> dict:
    """{book_id: {"comment", "publisher", "isbn", "formats": [...]}}."""
    out = {bid: {"comment": None, "publisher": None, "isbn": None, "formats": []} for bid in book_ids}
    for chunk in _chunks(book_ids):
        ph = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT book, text FROM comments WHERE book IN ({ph}) ORDER BY book, id", chunk):
            if out[r["book"]]["comment"] is None:
                out[r["book"]]["comment"] = r["text"]
        for r in conn.execute(
            f"SELECT bpl.book AS book, p.name FROM books_publishers_link bpl "
            f"JOIN publishers p ON p.id = bpl.publisher WHERE bpl.book IN ({ph}) ORDER BY bpl.book, bpl.id",
            chunk,
        ):
            if out[r["book"]]["publisher"] is None:
                out[r["book"]]["publisher"] = r["name"]
        for r in conn.execute(
            f"SELECT book, val FROM identifiers WHERE type = 'isbn' AND book IN ({ph}) ORDER BY book, id", chunk
        ):
            if out[r["book"]]["isbn"] is None:
                out[r["book"]]["isbn"] = r["val"]
        for r in conn.execute(
            f"SELECT book, format, uncompressed_size FROM data WHERE book IN ({ph}) ORDER BY book, format", chunk
        ):
            out[r["book"]]["formats"].append(FormatRef(format=r["format"], size=r["uncompressed_size"]))
    return out


def calibre_rows(conn: sqlite3.Connection, book_ids) -> list:
    """The `books` rows for these ids (CALIBRE_BOOK_COLUMNS), in the order given."""
    by_id = {}
    for chunk in _chunks(book_ids):
        ph = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT {CALIBRE_BOOK_COLUMNS} FROM books b WHERE b.id IN ({ph})", chunk):
            by_id[r["id"]] = r
    return [by_id[i] for i in book_ids if i in by_id]


# ── Calibre: BookSummary / BookDetail ─────────────────────────────────────────

def _summary_fields(row, base_url: str, rel: dict, own: dict) -> dict:
    """The fields a summary and a detail share, from one `books` row."""
    bid = row["id"]
    has_cover = bool(row["has_cover"])
    return dict(
        id=bid,
        title=row["title"],
        sort=row["sort"],
        authors=rel["authors"],
        series=rel["series"],
        tags=rel["tags"],
        pubdate=parse_pubdate(row["pubdate"]),
        last_modified=parse_dt(row["last_modified"]),
        has_cover=has_cover,
        cover_url=calibre_cover_url(base_url, bid) if has_cover else None,
        rating=rel["rating"],
        book_source="calibre",
        has_physical=own["has_physical"],
        has_digital=own["has_digital"],
        physical_location=own["physical_location"],
    )


def summaries_for_rows(conn: sqlite3.Connection, rows, base_url: str,
                       ownership_map: dict | None = None) -> list[BookSummary]:
    """A BookSummary per `books` row, in order. Calibre's own data only: callers
    that show pending edits, read status and community ratings pass the result
    through `apply_overlays`."""
    rows = list(rows)
    rel = _related(conn, [r["id"] for r in rows])
    ownership_map = ownership_map or {}
    return [BookSummary(**_summary_fields(r, base_url, rel[r["id"]], ownership_map.get(r["id"]) or _NO_OWNERSHIP))
            for r in rows]


def details_for_rows(conn: sqlite3.Connection, rows, base_url: str, ownership_map: dict) -> list[BookDetail]:
    """A BookDetail per `books` row, in order. `ownership_map` is REQUIRED (from
    fetch_ownership_map): whether missing ownership is acceptable is the
    caller's decision, never a silent default here.

    `date_added` is filled only when the row carries Calibre's `timestamp`
    column (the delta sync selects it; the single-book endpoint does not)."""
    rows = list(rows)
    ids = [r["id"] for r in rows]
    rel = _related(conn, ids)
    det = _related_detail(conn, ids)
    out = []
    for row in rows:
        bid = row["id"]
        d = det[bid]
        out.append(BookDetail(
            **_summary_fields(row, base_url, rel[bid], ownership_map.get(bid) or _NO_OWNERSHIP),
            comment=d["comment"],
            publisher=d["publisher"],
            isbn=d["isbn"],
            uuid=row["uuid"],
            formats=d["formats"],
            path=row["path"],
            series_index=row["series_index"],
            date_added=(parse_dt(row["timestamp"]) if "timestamp" in row.keys() else None),
        ))
    return out


def calibre_summaries(conn: sqlite3.Connection, book_ids, base_url: str) -> dict:
    """{book_id: BookSummary} for these Calibre ids, with physical ownership."""
    ids = list(book_ids)
    if not ids:
        return {}
    rows = calibre_rows(conn, ids)
    return {s.id: s for s in summaries_for_rows(conn, rows, base_url, fetch_ownership_map(ids))}


# ── Native: BookSummary ───────────────────────────────────────────────────────

def native_summary(nb: dict, base_url: str) -> BookSummary:
    """A native_books row as a BookSummary. Native books always report a cover:
    the cover endpoint serves the uploaded image when present, otherwise a
    generated (Calibre-style) one."""
    return BookSummary(
        id=nb["id"],
        title=nb["title"] or "Unknown",
        sort=nb["title"] or "Unknown",
        authors=[{"id": 0, "name": nb["author"], "sort": nb["author"]}] if nb.get("author") else [],
        series=None,
        tags=[],
        pubdate=None,
        cover_url=native_cover_url(base_url, nb),
        has_cover=True,
        rating=nb.get("rating"),
        community_rating=nb.get("community_rating"),
        reading_status=nb.get("reading_status"),
        date_read=nb.get("date_read"),
        last_modified=nb.get("updated_at"),
        book_source="native",
        has_physical=True,
        has_digital=False,
        physical_location=nb.get("location"),
    )


def native_rows(book_ids) -> dict:
    """{id: native_books row} for these ids."""
    ids = list(book_ids)
    if not ids:
        return {}
    with pg() as cur:
        cur.execute("SELECT * FROM native_books WHERE id = ANY(%s)", (ids,))
        return {r["id"]: dict(r) for r in cur.fetchall()}


def native_summaries(book_ids, base_url: str) -> dict:
    """{id: BookSummary} for these native ids."""
    return {i: native_summary(nb, base_url) for i, nb in native_rows(book_ids).items()}


# ── Overlays: what Bibliocapsa knows that Calibre doesn't ─────────────────────

def apply_overlays(items: list) -> list:
    """Merge pending Calibre edits, community ratings and the effective read
    status over a list of BookSummary/BookDetail (Calibre items only; native
    items already carry their own). Mutates and returns `items`."""
    cal_ids = [it.id for it in items if getattr(it, "book_source", None) != "native"]
    overlay.apply_to_items(items, overlay.get_edits(cal_ids))
    if cal_ids:
        from . import community, calibre_read
        ratings = community.get_calibre_ratings(cal_ids)
        # One effective status per book (calibre_read.effective): the mapped
        # Calibre column -- including edits still waiting to sync -- over our own
        # record, with the column's date filling in when ours has none. Clients
        # that order locally (iOS) rely on status and date agreeing with the
        # server's `date_read` sort.
        eff = calibre_read.effective(cal_ids)
        for it in items:
            if getattr(it, "book_source", None) != "native":
                if ratings.get(it.id) is not None:
                    it.community_rating = ratings[it.id]
                st = eff.get(it.id)
                if st:
                    it.reading_status = st["status"]
                    it.date_read = st.get("date_read") or ""
    return items


# ── Compact cards (shelves, Currently Reading, loans) ─────────────────────────

def calibre_briefs(conn: sqlite3.Connection, book_ids, allowed=None) -> dict:
    """{book_id: row(id, title, has_cover, series_index, authors, series_name)}
    for the Calibre ids the caller may see. `authors` is the names joined with
    ", "; `series_name` is None outside a series. Ids the genre allow-list hides
    are simply absent, so callers can use this as their visibility check."""
    pred, pp = access.calibre_predicate(allowed, "b")
    extra = f" AND {pred}" if pred else ""
    out = {}
    for chunk in _chunks(book_ids):
        ph = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"""SELECT b.id, b.title, b.has_cover, b.series_index,
                       (SELECT GROUP_CONCAT(a.name, ', ') FROM authors a
                        JOIN books_authors_link bal ON bal.author=a.id WHERE bal.book=b.id) AS authors,
                       (SELECT s.name FROM series s JOIN books_series_link bsl ON bsl.series=s.id
                        WHERE bsl.book=b.id LIMIT 1) AS series_name
                FROM books b WHERE b.id IN ({ph}){extra}""",
            [*chunk, *pp],
        ):
            out[row["id"]] = row
    return out


def shelf_books(conn: sqlite3.Connection, refs: Iterable[tuple], base_url: str, allowed=None,
                with_ownership: bool = False) -> list[ShelfBook]:
    """ShelfBook cards for an ordered list of `(book_source, book_id, extra)`
    refs, where `extra` holds per-entry fields (`added_at`, `percentage`).
    Books that no longer exist, or that the caller's genre allow-list hides,
    are dropped; order is otherwise kept.

    `with_ownership` adds physical ownership and location. Hand-curated shelves
    report them; smart shelves have never done so, and until that is changed on
    purpose (it alters the payload the apps read) they keep the defaults."""
    refs = list(refs)
    cal_ids = [bid for src, bid, _ in refs if src == "calibre"]
    nat_ids = [bid for src, bid, _ in refs if src == "native"]
    cal = calibre_briefs(conn, cal_ids, allowed) if cal_ids else {}
    nat = native_rows(nat_ids)
    owned = fetch_ownership_map(cal_ids) if (with_ownership and cal_ids) else {}

    out = []
    for src, bid, extra in refs:
        if src == "calibre":
            row = cal.get(bid)
            if not row:
                continue
            has_cover = bool(row["has_cover"])
            card = ShelfBook(
                book_id=bid, book_source="calibre", title=row["title"],
                authors=[row["authors"]] if row["authors"] else [],
                has_cover=has_cover,
                cover_url=calibre_cover_url(base_url, bid) if has_cover else None,
                series_name=row["series_name"], series_index=row["series_index"],
                **extra,
            )
            if with_ownership:
                own = owned.get(bid, {})
                card.has_physical = own.get("has_physical", False)
                card.location = own.get("physical_location")
        elif src == "native":
            nb = nat.get(bid)
            if not nb or (allowed is not None and not access.is_native_allowed(nb.get("categories"), allowed)):
                continue
            card = ShelfBook(
                book_id=bid, book_source="native", title=nb["title"] or "Untitled",
                authors=[nb["author"]] if nb["author"] else [],
                # Native books always have a cover: the endpoint serves the
                # real one or a generated one. Never the raw column.
                has_cover=True, cover_url=native_cover_url(base_url, nb),
                **extra,
            )
            if with_ownership:
                card.location = nb.get("location")
                card.has_digital = (nb.get("format") == "digital")
        else:
            continue
        out.append(card)
    return _with_read_status(out)


def _with_read_status(cards: list[ShelfBook]) -> list[ShelfBook]:
    """Set `reading_status` on each card so it can show the read checkmark:
    Calibre books from the effective status, native books from their own column."""
    from . import calibre_read
    cal_ids = [c.book_id for c in cards if c.book_source == "calibre"]
    nat_ids = [c.book_id for c in cards if c.book_source == "native"]
    cal_stat = {bid: s["status"] for bid, s in calibre_read.effective(cal_ids).items()} if cal_ids else {}
    nat_stat: dict = {}
    if nat_ids:
        with pg() as cur:
            cur.execute("SELECT id, reading_status FROM native_books WHERE id = ANY(%s)", (nat_ids,))
            nat_stat = {r["id"]: r["reading_status"] for r in cur.fetchall()}
    for c in cards:
        c.reading_status = (cal_stat if c.book_source == "calibre" else nat_stat).get(c.book_id)
    return cards
