"""
Smart shelves: rules in, an ordered list of books out.

A smart shelf stores no membership, only `smart_rules` (JSON). `resolve` turns
the rules into ordered `(book_source, book_id, extra)` refs, and that one answer
feeds everything that shows the shelf: the shelf page (cards come from
app/book_cards.py), the sidebar count, the live preview and the OPDS feed. A new
shelf type is one function here.

Rule types:
  reading_status  the caller's KOReader progress, minus books they finished,
                  plus native books marked "reading"
  most_recent     the N most recently added books across both stores
  min_rating      Calibre books rated at least N stars (pending edits included)
  query           user-built conditions (see `_condition_sql`)
  recently_added  legacy "added in the last N days" (new installs use most_recent)

Genre-restricted members only ever get Calibre books they are allowed to see,
and no native books: those are not Calibre-genre-tagged.
"""

from . import access, calibre_overlay as overlay
from .book_cards import calibre_epoch
from .database import get_conn
from .pg_database import pg


def _int_list(ids) -> str:
    """Integer ids from our own data, inlined (no bound-parameter limit)."""
    return "(" + ",".join(str(int(i)) for i in ids) + ")"


# ── Query shelves: conditions -> SQL ──────────────────────────────────────────

_LINK_FIELDS = {  # field -> (link table, link col, target table, name col)
    "tag":       ("books_tags_link", "tag", "tags", "name"),
    "author":    ("books_authors_link", "author", "authors", "name"),
    "series":    ("books_series_link", "series", "series", "name"),
    "publisher": ("books_publishers_link", "publisher", "publishers", "name"),
}


def _condition_sql(conn, c: dict):
    """One smart-shelf condition → (sql, params) referencing `b.id`. None if invalid."""
    field, op, val = c.get("field"), c.get("op"), c.get("value")

    if field in _LINK_FIELDS:
        lt, lc, tt, nc = _LINK_FIELDS[field]
        inner = f"SELECT 1 FROM {lt} l JOIN {tt} t ON t.id = l.{lc} WHERE l.book = b.id AND t.{nc}"
        if op == "is_not":
            return (f"NOT EXISTS ({inner} = ?)", [val])
        if op == "contains":
            return (f"EXISTS ({inner} LIKE ?)", [f"%{val}%"])
        return (f"EXISTS ({inner} = ?)", [val])

    if field == "title":
        return ("b.title = ?", [val]) if op == "is" else ("b.title LIKE ?", [f"%{val}%"])

    if field == "pubdate":
        return ("b.pubdate <= ?", [val]) if op in ("before", "lte", "lt") else ("b.pubdate >= ?", [val])

    if field == "rating":
        cmp = {"gte": ">=", "lte": "<=", "gt": ">", "lt": "<", "is": "="}.get(op, ">=")
        return (f"EXISTS (SELECT 1 FROM books_ratings_link brl JOIN ratings r ON r.id=brl.rating "
                f"WHERE brl.book=b.id AND r.rating {cmp} ?)", [int(float(val)) * 2])

    if field and field.startswith("custom:"):
        col = conn.execute("SELECT id, datatype, normalized FROM custom_columns WHERE label = ?",
                           (field.split(":", 1)[1],)).fetchone()
        if not col:
            return (None, [])
        cid, dt, norm = int(col["id"]), col["datatype"], col["normalized"]
        val_tbl = f"books_custom_column_{cid}_link l WHERE l.book=b.id" if norm else f"custom_column_{cid} cc WHERE cc.book=b.id"
        if op == "is_set":
            return (f"EXISTS (SELECT 1 FROM {val_tbl})", [])
        if op == "not_set":
            return (f"NOT EXISTS (SELECT 1 FROM {val_tbl})", [])
        if dt == "bool":
            clause = f"EXISTS (SELECT 1 FROM custom_column_{cid} cc WHERE cc.book=b.id AND cc.value=1)"
            return (f"NOT {clause}", []) if op == "is_false" else (clause, [])
        if norm:
            inner = f"SELECT 1 FROM books_custom_column_{cid}_link l JOIN custom_column_{cid} v ON v.id=l.value WHERE l.book=b.id AND v.value"
            if op == "contains":
                return (f"EXISTS ({inner} LIKE ?)", [f"%{val}%"])
            if op == "is_not":
                return (f"NOT EXISTS ({inner} = ?)", [val])
            return (f"EXISTS ({inner} = ?)", [val])
        if op == "contains":
            return (f"EXISTS (SELECT 1 FROM custom_column_{cid} cc WHERE cc.book=b.id AND cc.value LIKE ?)", [f"%{val}%"])
        cmp = {"gte": ">=", "lte": "<=", "gt": ">", "lt": "<", "before": "<", "after": ">", "is": "="}.get(op, "=")
        return (f"EXISTS (SELECT 1 FROM custom_column_{cid} cc WHERE cc.book=b.id AND cc.value {cmp} ?)", [val])

    return (None, [])


def _query_where(conn, rules: dict, allowed) -> tuple[str, list]:
    """(sql, params) over `books b` for a query shelf, genre allow-list included."""
    join = "OR" if rules.get("match") == "any" else "AND"
    conds, params = [], []
    for c in rules.get("conditions", []):
        sql, p = _condition_sql(conn, c)
        if sql:
            conds.append(sql)
            params += p
    where = ("(" + f" {join} ".join(conds) + ")") if conds else "1=1"
    pred, pp = access.calibre_predicate(allowed, "b")
    if pred:
        where = f"{where} AND {pred}"
        params = params + pp
    return where, params


# ── One function per shelf type ───────────────────────────────────────────────

def _currently_reading(rules: dict, username, allowed) -> list:
    if not username:
        return []
    from . import calibre_read
    with pg() as cur:
        cur.execute(
            """SELECT dm.book_id, kp.percentage,
                      EXTRACT(EPOCH FROM kp.updated_at)::bigint AS updated_at,
                      (SELECT id FROM users u WHERE LOWER(u.username) = LOWER(kp.username) LIMIT 1) AS user_id
               FROM kosync_progress kp JOIN document_map dm ON dm.document = kp.document
               WHERE kp.username = %s AND dm.book_source = 'calibre'
               ORDER BY kp.updated_at DESC""",
            (username,),
        )
        prog = cur.fetchall()
    # Books THIS USER finished drop out of Currently Reading on their own --
    # same personal rule as /api/reading/current.
    latest: dict = {}
    for p in prog:
        latest[p["book_id"]] = max(latest.get(p["book_id"]) or 0, p["updated_at"] or 0)
    finished = calibre_read.finished_for(prog[0]["user_id"] if prog else None, latest)

    candidates = {p["book_id"] for p in prog} - set(finished)
    visible = set()
    if candidates:
        pred, pp = access.calibre_predicate(allowed, "b")
        extra = f" AND {pred}" if pred else ""
        with get_conn() as conn:
            visible = {r["id"] for r in conn.execute(
                f"SELECT b.id FROM books b WHERE b.id IN {_int_list(candidates)}{extra}", pp)}

    refs, emitted = [], set()
    for p in prog:  # most recently read first, one entry per book
        bid = p["book_id"]
        if bid in visible and bid not in emitted:
            emitted.add(bid)
            refs.append(("calibre", bid, {"percentage": p["percentage"]}))
    # Physical books manually marked "currently reading".
    if rules.get("status", "reading") == "reading" and allowed is None:
        with pg() as cur:
            cur.execute("SELECT id FROM native_books WHERE reading_status = 'reading' ORDER BY updated_at DESC")
            refs += [("native", r["id"], {}) for r in cur.fetchall()]
    return refs


def _most_recent(rules: dict, username, allowed) -> list:
    limit = rules.get("limit", 50)
    # The genre restriction applies BEFORE the limit, so a restricted user gets
    # their N most-recent *allowed* books, not the allowed subset of the global N.
    pred, pp = access.calibre_predicate(allowed, "b")
    where = f"WHERE {pred}" if pred else ""
    with get_conn() as conn:
        merged = [(calibre_epoch(r["timestamp"]), ("calibre", r["id"], {})) for r in conn.execute(
            f"SELECT b.id, b.timestamp FROM books b {where} ORDER BY b.timestamp DESC LIMIT ?", pp + [limit])]
    if allowed is None:
        with pg() as cur:
            # The real added-date (Goodreads "Date Added" for imports), falling
            # back to row creation -- otherwise a bulk import makes every
            # physical book look "added today" and floods this shelf.
            cur.execute("SELECT id, EXTRACT(EPOCH FROM COALESCE(date_added, created_at)) AS ek "
                        "FROM native_books ORDER BY COALESCE(date_added, created_at) DESC LIMIT %s", (limit,))
            merged += [(float(r["ek"] or 0), ("native", r["id"], {})) for r in cur.fetchall()]
    merged.sort(key=lambda t: t[0], reverse=True)
    return [ref for _, ref in merged[:limit]]


def _recently_added(rules: dict, username, allowed) -> list:
    days = rules.get("days", 30)
    pred, pp = access.calibre_predicate(allowed, "b")
    extra = f" AND {pred}" if pred else ""
    with get_conn() as conn:
        return [("calibre", r["id"], {}) for r in conn.execute(
            f"SELECT b.id FROM books b "
            f"WHERE substr(b.timestamp, 1, 19) >= strftime('%Y-%m-%d %H:%M:%S', 'now', ?){extra} "
            f"ORDER BY b.timestamp DESC LIMIT 50",
            [f"-{days} days"] + pp)]


def _min_rating(rules: dict, username, allowed) -> list:
    raw = rules.get("rating", 4)
    threshold = raw / 2 if raw > 5 else raw  # accept stars (0–5) or Calibre 0–10
    pred, pp = access.calibre_predicate(allowed, "b")
    extra = f" AND {pred}" if pred else ""
    with get_conn() as conn:
        # Effective rating = the pending edit if there is one, else Calibre's.
        eff = {r["id"]: (r["rating"] or 0) / 2.0 for r in conn.execute(
            "SELECT brl.book AS id, r.rating AS rating FROM books_ratings_link brl "
            "JOIN ratings r ON r.id = brl.rating")}
        for book_id, value in overlay.field_edits("rating").items():
            try:
                eff[book_id] = float(value)
            except (TypeError, ValueError):
                pass
        qualifying = [bid for bid, rt in eff.items() if rt is not None and rt >= threshold]
        if not qualifying:
            return []
        return [("calibre", r["id"], {}) for r in conn.execute(
            f"SELECT b.id FROM books b WHERE b.id IN {_int_list(qualifying)}{extra} ORDER BY b.id", pp)]


def _query(rules: dict, username, allowed) -> list:
    with get_conn() as conn:
        where, params = _query_where(conn, rules, allowed)
        return [("calibre", r["id"], {}) for r in conn.execute(
            f"SELECT b.id FROM books b WHERE {where} ORDER BY b.sort ASC", params)]


_TYPES = {
    "reading_status": _currently_reading,
    "most_recent": _most_recent,
    "recently_added": _recently_added,
    "min_rating": _min_rating,
    "query": _query,
}


# ── Public ────────────────────────────────────────────────────────────────────

def resolve(rules: dict, username: str = None, allowed=None) -> list:
    """The shelf's books, in shelf order, as `(book_source, book_id, extra)`.
    `allowed` is the caller's genre allow-list (None = unrestricted)."""
    fn = _TYPES.get(rules.get("type"))
    return fn(rules, username, allowed) if fn else []


def count(rules: dict, username: str = None, allowed=None) -> int:
    """How many books `resolve` would return. A query shelf can match the whole
    library, so it is counted in SQL over the same WHERE clause; every other
    type is small or already capped, and is simply resolved."""
    if rules.get("type") == "query":
        with get_conn() as conn:
            where, params = _query_where(conn, rules, allowed)
            return conn.execute(f"SELECT COUNT(*) FROM books b WHERE {where}", params).fetchone()[0]
    return len(resolve(rules, username, allowed))
