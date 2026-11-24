"""
The library list: one pipeline for every combination of filter and sort.

    filter  ->  light rows (source, id, sort key, title key) from each store
            ->  one ordering rule (`ordered`)
            ->  this page's slice
            ->  full cards for the slice only (app/book_cards.py)

Calibre books and native books live in different databases that collate
differently (SQLite NOCASE is ASCII-only, PostgreSQL lower() is locale-aware,
and the read date is not a column in either), so ordering is never left to
either database: every matching book contributes two or three scalars, and the
order is decided once, here. A new filter is one more condition in
`_calibre_where` / `_native_where`; a new sort is one more entry in the two key
tables. There is no second code path to keep in step.
"""

import math
import unicodedata
from dataclasses import dataclass
from typing import Optional

from . import access, book_cards, calibre_custom
from .book_cards import calibre_epoch
from .database import get_conn
from .pg_database import pg
from .schemas import PaginatedBooks

# Sorts every book can take part in. Anything else is sorted by title --
# explicitly, here, rather than by falling through a chain of elifs.
STANDARD_SORTS = {"title", "author", "added", "date_read", "pubdate", "last_modified",
                  "series", "series_index"}
CUSTOM_SORT_PREFIX = "custom:"   # 'custom:<label>': a Calibre custom column


@dataclass
class ListQuery:
    """What the caller asked to see. Values arrive validated from the route."""
    search: Optional[str] = None
    author_id: Optional[int] = None
    series_id: Optional[int] = None
    tag_id: Optional[int] = None
    custom_filter: Optional[str] = None      # 'label:value'
    read_filter: Optional[str] = None        # 'read' | 'reading' | 'unread'
    format_filter: str = "digital"           # 'all' | 'digital' | 'physical'
    collapse_series: bool = False
    sort_by: str = "title"
    descending: bool = False

    @property
    def custom_sort(self) -> bool:
        return self.sort_by.startswith(CUSTOM_SORT_PREFIX)

    @property
    def calibre_only(self) -> bool:
        """True when only Calibre books can match: the Digital view, or a filter
        or sort on something native books don't have (a Calibre author, series,
        tag or custom column)."""
        return (self.format_filter == "digital" or self.author_id is not None
                or self.series_id is not None or self.tag_id is not None
                or bool(self.custom_filter) or self.custom_sort)


# ── Ordering ──────────────────────────────────────────────────────────────────

def text_key(v) -> str:
    """Case- and accent-insensitive text key, identical for both stores."""
    t = unicodedata.normalize("NFKD", str(v or ""))
    return "".join(c for c in t if not unicodedata.combining(c)).casefold().strip()


def sort_key(sort_by, v):
    """Normalise one raw sort value. None = "has no value" (always sorted last)."""
    if v is None or v == "":
        return None
    if sort_by in ("added", "last_modified"):
        k = float(v) if isinstance(v, (int, float)) or hasattr(v, "__float__") else calibre_epoch(v)
        return k or None
    if sort_by in ("date_read", "pubdate"):
        d = str(v)[:10]
        return None if d.startswith("0101-01-01") else d  # Calibre's "undefined date"
    if sort_by == "series_index":
        return float(v)
    if sort_by.startswith(CUSTOM_SORT_PREFIX) and isinstance(v, (int, float)):
        return float(v)                                   # numeric / yes-no / rating columns
    return text_key(v) or None


def ordered(light, reverse, by_title_within_ties=False):
    """ONE ordering rule for (source, id, key, title_key) rows: by key in the
    requested direction; rows without a key always last; ties -- and the keyless
    tail -- by (source, id), so the order is total and a book can neither repeat
    nor vanish between pages. (source, id) is also the order equal keys have
    always come back in, which matters: the iOS app ranks "date added" from
    this list, and a bulk import shares one timestamp across hundreds of books.)
    Text sorts pass by_title_within_ties so one author's books run A-Z."""
    tie = (lambda t: (t[3], t[0], t[1])) if by_title_within_ties else (lambda t: (t[0], t[1]))
    have = sorted((t for t in light if t[2] is not None), key=tie)
    have.sort(key=lambda t: t[2], reverse=reverse)  # stable: keeps the tie order
    return have + sorted((t for t in light if t[2] is None), key=tie)


# ── Filters ───────────────────────────────────────────────────────────────────

def _int_list(ids) -> str:
    """Integer primary keys from our own data, inlined: avoids SQLite's bound-
    parameter limit on large id sets. Never use for client-supplied values."""
    return "(" + ",".join(str(int(i)) for i in sorted(ids)) + ")"


def _calibre_read_condition(read_filter) -> Optional[str]:
    """Condition on `b.id` for a read-status filter -- built from
    calibre_read.effective(), the SAME calculation that fills `reading_status`
    in the payload, so a book can never sit in a filter its own card contradicts
    (Calibre's mapped column, edits still waiting to sync, and Bibliocapsa's own
    record are all folded in there)."""
    if read_filter not in ("read", "reading", "unread"):
        return None
    from . import calibre_read
    eff = calibre_read.effective(None)
    read_ids = {bid for bid, st in eff.items() if st["status"] == "read"}
    reading_ids = {bid for bid, st in eff.items() if st["status"] == "reading"}
    if read_filter == "read":
        return f"b.id IN {_int_list(read_ids)}" if read_ids else "1=0"
    if read_filter == "reading":
        return f"b.id IN {_int_list(reading_ids)}" if reading_ids else "1=0"
    busy = read_ids | reading_ids
    return f"b.id NOT IN {_int_list(busy)}" if busy else "1=1"


def _calibre_where(conn, q: ListQuery, allowed) -> tuple[str, list]:
    """(sql, params) selecting the Calibre books (alias `b`) that match `q` and
    that the caller's genre allow-list permits."""
    conds, params = ["1=1"], []
    if q.search:
        conds.append("(b.title LIKE ? OR EXISTS ("
                     "SELECT 1 FROM authors a JOIN books_authors_link bal ON bal.author=a.id "
                     "WHERE bal.book=b.id AND a.name LIKE ?))")
        params += [f"%{q.search}%", f"%{q.search}%"]
    if q.format_filter == "physical":
        # Only Calibre books also owned physically (ownership lives in PostgreSQL).
        owned = book_cards.physically_owned_calibre_ids()
        conds.append(f"b.id IN {_int_list(owned)}" if owned else "1=0")
    if q.author_id is not None:
        conds.append("EXISTS (SELECT 1 FROM books_authors_link WHERE book=b.id AND author=?)")
        params.append(q.author_id)
    if q.series_id is not None:
        conds.append("EXISTS (SELECT 1 FROM books_series_link WHERE book=b.id AND series=?)")
        params.append(q.series_id)
    if q.tag_id is not None:
        conds.append("EXISTS (SELECT 1 FROM books_tags_link WHERE book=b.id AND tag=?)")
        params.append(q.tag_id)
    if q.custom_filter and ":" in q.custom_filter:
        label, value = q.custom_filter.split(":", 1)
        pred = calibre_custom.filter_predicate(conn, label, value)
        if pred:
            conds.append(pred[0])
            params += pred[1]
    pred, pred_params = access.calibre_predicate(allowed, "b")
    if pred:
        conds.append(pred)
        params += pred_params
    read = _calibre_read_condition(q.read_filter)
    if read:
        conds.append(read)
    where = " AND ".join(conds)
    if q.collapse_series:
        # Keep only the first book of each series, among ALL its books -- not
        # just the ones that match -- so a series whose first volume is filtered
        # out drops from the list rather than promoting its second.
        where = (f"({where}) AND ("
                 "NOT EXISTS (SELECT 1 FROM books_series_link bsl WHERE bsl.book = b.id) "
                 "OR b.id = (SELECT b2.id FROM books b2 JOIN books_series_link bsl2 ON bsl2.book = b2.id "
                 "WHERE bsl2.series = (SELECT series FROM books_series_link WHERE book = b.id LIMIT 1) "
                 "ORDER BY b2.series_index ASC, b2.id ASC LIMIT 1))")
    return where, params


def _native_where(q: ListQuery, allowed) -> tuple[str, list]:
    """(sql, params) selecting the native_books rows that match `q`."""
    conds, params = ["1=1"], []
    if q.search:
        conds.append("(title ILIKE %s OR author ILIKE %s)")
        params += [f"%{q.search}%", f"%{q.search}%"]
    pred, pred_params = access.native_predicate(allowed)
    if pred:
        conds.append(pred)
        params += pred_params
    if q.read_filter == "read":
        conds.append("reading_status = 'read'")
    elif q.read_filter == "reading":
        conds.append("reading_status = 'reading'")
    elif q.read_filter == "unread":
        conds.append("(reading_status IS NULL OR reading_status = '')")
    if q.format_filter == "physical":
        conds.append("(format != 'digital' OR format IS NULL)")
    return " AND ".join(conds), params


# ── Light rows ────────────────────────────────────────────────────────────────

_SERIES_NAME_SQL = ("(SELECT s.name FROM series s JOIN books_series_link bsl ON bsl.series=s.id "
                    "WHERE bsl.book=b.id LIMIT 1)")

_CALIBRE_KEY_SQL = {
    "title":         "b.sort",
    "author":        "b.author_sort",
    "added":         "b.timestamp",
    "last_modified": "b.last_modified",
    "pubdate":       "b.pubdate",
    "series_index":  "b.series_index",
    "series":        _SERIES_NAME_SQL,
}

_NATIVE_KEY_SQL = {
    # "Date added" = when the book entered the collection: the Goodreads "Date
    # Added" for imports (stored in date_added), falling back to the row's
    # creation time for manually-added books.
    "added":         "EXTRACT(EPOCH FROM COALESCE(date_added, created_at))",
    "last_modified": "EXTRACT(EPOCH FROM updated_at)",
    "date_read":     "CASE WHEN reading_status='read' THEN date_read END",
    "author":        "author",
    "pubdate":       "published_date",
    "title":         "title",
}  # series / series_index: native books have neither


def _custom_key_sql(conn, sort_by: str) -> Optional[str]:
    """Value expression for sorting by a Calibre custom column, or None if the
    library has no such column. Normalized columns (text / enumeration /
    series-like) keep values in custom_column_N and link books through
    books_custom_column_N_link; simple ones hold `book` directly."""
    label = sort_by[len(CUSTOM_SORT_PREFIX):]
    col = conn.execute("SELECT id, normalized FROM custom_columns WHERE label = ?", (label,)).fetchone()
    if not col:
        return None
    cid = int(col["id"])  # an integer from Calibre's own table: safe as part of a table name
    if col["normalized"]:
        return (f"(SELECT MIN(v.value) FROM books_custom_column_{cid}_link l "
                f"JOIN custom_column_{cid} v ON v.id = l.value WHERE l.book = b.id)")
    return f"(SELECT cc.value FROM custom_column_{cid} cc WHERE cc.book = b.id)"


def _calibre_light(conn, where: str, params: list, sort_by: str) -> list[tuple]:
    """(source, id, key, title_key) for every Calibre book matching `where`."""
    if sort_by.startswith(CUSTOM_SORT_PREFIX):
        key_sql = _custom_key_sql(conn, sort_by)
        if key_sql is None:                       # unknown column: by title
            sort_by, key_sql = "title", _CALIBRE_KEY_SQL["title"]
    else:
        key_sql = _CALIBRE_KEY_SQL.get(sort_by, "NULL")
    rows = conn.execute(
        f"SELECT b.id, b.sort, b.title, b.series_index, {key_sql} AS k FROM books b WHERE {where}", params
    ).fetchall()
    if sort_by == "date_read":
        # The effective read date -- Calibre's column, edits waiting to sync and
        # our own record -- i.e. exactly the `date_read` the payload reports.
        from . import calibre_read
        eff = calibre_read.effective(None)
        dates = {bid: st.get("date_read") for bid, st in eff.items() if st["status"] == "read"}
        key = lambda r: sort_key(sort_by, dates.get(r["id"]))
    elif sort_by == "series":
        # Within a series, by position.
        key = lambda r: (text_key(r["k"]), float(r["series_index"] or 0)) if r["k"] else None
    else:
        key = lambda r: sort_key(sort_by, r["k"] or (r["title"] if sort_by == "title" else None))
    return [("calibre", r["id"], key(r), text_key(r["sort"] or r["title"])) for r in rows]


def _native_light(q: ListQuery, allowed, sort_by: str) -> list[tuple]:
    """(source, id, key, title_key) for every native book matching `q`."""
    where, params = _native_where(q, allowed)
    key_sql = _NATIVE_KEY_SQL.get(sort_by, "NULL")
    with pg() as cur:
        cur.execute(f"SELECT id, title, {key_sql} AS k FROM native_books WHERE {where}", params)
        return [("native", r["id"], sort_key(sort_by, r["k"]), text_key(r["title"])) for r in cur.fetchall()]


# ── The pipeline ──────────────────────────────────────────────────────────────

def list_books(q: ListQuery, page: int, page_size: int, allowed, base_url: str) -> PaginatedBooks:
    """One page of the library for `q`, as the caller with genre allow-list
    `allowed` (None = unrestricted) may see it."""
    sort_by = q.sort_by if (q.sort_by in STANDARD_SORTS or q.custom_sort) else "title"
    offset = (page - 1) * page_size

    native_light = [] if q.calibre_only else _native_light(q, allowed, sort_by)
    with get_conn() as conn:
        where, params = _calibre_where(conn, q, allowed)
        calibre_light = _calibre_light(conn, where, params, sort_by)

        # Sorts with large tie groups read A-Z inside each group: one author's
        # books, a series' volumes, every book at the same series position or
        # with the same custom-column value. Date sorts keep (source, id).
        merged = ordered(calibre_light + native_light, q.descending,
                         by_title_within_ties=sort_by in ("author", "series", "series_index") or q.custom_sort)
        page_slice = merged[offset:offset + page_size]

        calibre_cards = book_cards.calibre_summaries(
            conn, [bid for src, bid, _, _ in page_slice if src == "calibre"], base_url)
    native_cards = book_cards.native_summaries(
        [bid for src, bid, _, _ in page_slice if src == "native"], base_url)

    items = []
    for src, bid, key, _ in page_slice:
        card = (calibre_cards if src == "calibre" else native_cards).get(bid)
        if card is None:
            continue
        # The date-added sort key IS the real "entered the collection" timestamp,
        # so hand it back rather than making clients infer it from rank.
        if sort_by == "added" and isinstance(key, (int, float)) and key > 0:
            card.added = float(key)
        items.append(card)

    total = len(merged)
    return PaginatedBooks(
        total=total,
        page=page,
        page_size=page_size,
        pages=math.ceil(total / page_size) if total else 0,
        items=book_cards.apply_overlays(items),
    )
