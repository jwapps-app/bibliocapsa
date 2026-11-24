"""
Shelves: hand-curated lists and smart (rule-based) ones.

This file reads the request and checks who is asking. What a smart shelf
contains is decided in app/shelf_rules.py, storage and visibility rules are in
app/shelf_store.py, and cards are built in app/book_cards.py.
"""

import json
import logging

from fastapi import APIRouter, HTTPException, Request
from .. import schemas as S
from pydantic import BaseModel
from typing import Optional
from datetime import datetime

from .. import access, book_cards, shelf_rules, shelf_store, ttlcache
from ..database import get_conn
from ..deps import base_url as _base_url, optional_user as _user
from ..pg_database import pg
from ..schemas import BookSource, ShelfBook

logger = logging.getLogger(__name__)
router = APIRouter()


class ShelfCreate(BaseModel):
    name: str
    description: Optional[str] = None
    is_smart: bool = False
    smart_rules: Optional[dict] = None  # JSON rules for smart shelves
    owner_id: Optional[int] = None
    is_shared: bool = False

class Shelf(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    is_smart: bool
    smart_rules: Optional[dict] = None
    owner_id: Optional[int] = None
    is_shared: bool
    book_count: int = 0
    created_at: Optional[datetime] = None

class ShelfBookAdd(BaseModel):
    book_id: int
    book_source: BookSource = "calibre"


def _shelf(row: dict, book_count: int) -> Shelf:
    return Shelf(id=row["id"], name=row["name"], description=row["description"],
                 is_smart=row["is_smart"], smart_rules=row["smart_rules"],
                 owner_id=row["owner_id"], is_shared=row["is_shared"],
                 book_count=book_count, created_at=row["created_at"])


def _smart_count(rules: dict, username, allowed) -> int:
    """A smart shelf's badge. The sidebar asks for every one on every page, so
    it is cached per (rules, user, allow-list, library change marker). A shelf
    whose rules cannot be evaluated shows 0 rather than taking the sidebar down."""
    key = ("smart-count", ttlcache.calibre_marker(), ttlcache.allowed_key(allowed),
           username, json.dumps(rules, sort_keys=True, default=str))
    try:
        return ttlcache.get_or_set(key, 30, lambda: shelf_rules.count(rules, username, allowed))
    except Exception as e:
        logger.warning("smart shelf count failed (%s): %s", rules.get("type"), e)
        return 0


@router.get("", response_model=list[Shelf], summary="List the caller's shelves + shared shelves")
def list_shelves(request: Request):
    user = _user(request)
    username = user.get("username") if user else None
    allowed = access.restriction_for_request(request)
    result = []
    for row in shelf_store.visible_to(user):
        count = row["book_count"]
        if row["is_smart"] and row["smart_rules"]:
            count = _smart_count(dict(row["smart_rules"]), username, allowed)
        result.append(_shelf(row, count))
    return result


class PreviewBody(BaseModel):
    smart_rules: dict


@router.post("/preview", response_model=S.Count, response_model_exclude_unset=True, summary="Count books matching smart-shelf rules (live preview)")
def preview_shelf(body: PreviewBody, request: Request):
    rules = body.smart_rules or {}
    if rules.get("type") != "query":   # the shelf builder only composes query shelves
        return {"count": 0}
    return {"count": shelf_rules.count(rules, allowed=access.restriction_for_request(request))}


@router.post("", response_model=Shelf, status_code=201, summary="Create a shelf (owned by the caller)")
def create_shelf(shelf: ShelfCreate, request: Request):
    user = _user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    # owner_id is the session user; only an admin may publish a shared shelf.
    is_shared = bool(shelf.is_shared) and user.get("role") == "admin"
    with pg() as cur:
        cur.execute(
            """INSERT INTO shelves (name, description, is_smart, smart_rules, owner_id, is_shared)
               VALUES (%s,%s,%s,%s::jsonb,%s,%s) RETURNING *""",
            (shelf.name, shelf.description, shelf.is_smart,
             json.dumps(shelf.smart_rules) if shelf.smart_rules else None,
             user["id"], is_shared)
        )
        return _shelf(cur.fetchone(), 0)


@router.delete("/{shelf_id}", status_code=204, summary="Delete a shelf (owner or admin)")
def delete_shelf(shelf_id: int, request: Request):
    with pg() as cur:
        if not shelf_store.can_edit(cur, shelf_id, _user(request)):
            raise HTTPException(status_code=403, detail="Not your shelf")
        cur.execute("DELETE FROM shelves WHERE id = %s", (shelf_id,))


@router.get("/{shelf_id}/books", response_model=list[ShelfBook], summary="Get books on a shelf")
def get_shelf_books(shelf_id: int, request: Request):
    allowed = access.restriction_for_request(request)
    user = _user(request)
    shelf = shelf_store.get(shelf_id)
    if not shelf:
        raise HTTPException(status_code=404, detail=f"Shelf {shelf_id} not found")
    if not shelf_store.can_see(shelf, user):
        raise HTTPException(status_code=403, detail="Not your shelf")

    smart = bool(shelf["is_smart"] and shelf["smart_rules"])
    if smart:
        refs = shelf_rules.resolve(dict(shelf["smart_rules"]),
                                   username=user.get("username") if user else None, allowed=allowed)
    else:
        refs = shelf_store.manual_refs(shelf_id)
    with get_conn() as conn:
        return book_cards.shelf_books(conn, refs, _base_url(request), allowed, with_ownership=not smart)


@router.post("/{shelf_id}/books", status_code=201, summary="Add a book to a shelf (owner or admin)")
def add_book_to_shelf(shelf_id: int, book: ShelfBookAdd, request: Request):
    with pg() as cur:
        if not shelf_store.can_edit(cur, shelf_id, _user(request)):
            raise HTTPException(status_code=403, detail="Not your shelf")
        cur.execute(
            """INSERT INTO shelf_books (shelf_id, book_id, book_source)
               VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
            (shelf_id, book.book_id, book.book_source)
        )
    return {"status": "added"}


@router.delete("/{shelf_id}/books/{book_id}", status_code=204, summary="Remove a book from a shelf (owner or admin)")
def remove_book_from_shelf(shelf_id: int, book_id: int, request: Request, book_source: BookSource = "calibre"):
    with pg() as cur:
        if not shelf_store.can_edit(cur, shelf_id, _user(request)):
            raise HTTPException(status_code=403, detail="Not your shelf")
        cur.execute(
            "DELETE FROM shelf_books WHERE shelf_id=%s AND book_id=%s AND book_source=%s",
            (shelf_id, book_id, book_source)
        )
