"""
Shelves in PostgreSQL: who can see and change them, and what is on them.

A shelf belongs to a user when `owner_id` is their id. Seeded and legacy shelves
have no owner (or are `is_shared`): everyone sees them, only an admin changes
them. That rule lives here, so /api/shelves and the OPDS feeds cannot disagree
about whose shelf is whose.
"""

from typing import Optional

from .pg_database import pg


def visible_to(user: Optional[dict]) -> list[dict]:
    """The caller's own shelves plus shared/legacy ones, smart shelves first,
    each with `book_count` (0 for smart shelves, which store no membership)."""
    uid = user["id"] if user else -1
    with pg() as cur:
        cur.execute("""
            SELECT s.*,
                   CASE WHEN s.is_smart THEN 0
                        ELSE (SELECT COUNT(*) FROM shelf_books sb WHERE sb.shelf_id = s.id)
                   END AS book_count
            FROM shelves s
            WHERE s.owner_id = %s OR s.owner_id IS NULL OR s.is_shared
            ORDER BY s.is_smart DESC, s.name ASC
        """, (uid,))
        return [dict(r) for r in cur.fetchall()]


def get(shelf_id: int) -> Optional[dict]:
    with pg() as cur:
        cur.execute("SELECT * FROM shelves WHERE id = %s", (shelf_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def can_see(shelf: dict, user: Optional[dict]) -> bool:
    """Own shelf, or a shared / legacy (owner_id NULL) one."""
    return bool(shelf["owner_id"] is None or shelf["is_shared"]
                or (user and shelf["owner_id"] == user["id"]))


def can_edit(cur, shelf_id: int, user: Optional[dict]) -> bool:
    """The owner or an admin. Takes the caller's cursor so the check and the
    write it guards share one transaction."""
    cur.execute("SELECT owner_id FROM shelves WHERE id = %s", (shelf_id,))
    row = cur.fetchone()
    if not row or not user:
        return False
    return row["owner_id"] == user["id"] or user.get("role") == "admin"


def manual_refs(shelf_id: int) -> list[tuple]:
    """A hand-curated shelf's books, newest addition first, as
    `(book_source, book_id, {"added_at": ...})` refs."""
    with pg() as cur:
        cur.execute(
            "SELECT book_id, book_source, added_at FROM shelf_books WHERE shelf_id = %s ORDER BY added_at DESC",
            (shelf_id,))
        return [(r["book_source"], r["book_id"], {"added_at": r["added_at"]}) for r in cur.fetchall()]
