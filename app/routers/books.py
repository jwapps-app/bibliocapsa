"""Books endpoints: the library list and a single book.

Filtering, sorting and paging live in app/book_list.py; cards are built in
app/book_cards.py. This file only reads the request and returns the result.
"""

from fastapi import APIRouter, Query, HTTPException, Request
from typing import Optional, Literal

from .. import access, book_cards, book_list, calibre_custom
from .. import calibre_overlay as overlay
from ..database import get_conn
from ..deps import base_url as _base_url
from ..schemas import BookDetail, PaginatedBooks

router = APIRouter()


@router.get("", response_model=PaginatedBooks, summary="List all books")
def list_books(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    search: Optional[str] = Query(None),
    author_id: Optional[int] = Query(None),
    series_id: Optional[int] = Query(None),
    tag_id: Optional[int] = Query(None),
    sort_by: str = Query("title", description="One of the built-ins, or 'custom:<label>' for a custom column"),
    # A validated Literal, and only ever turned into a boolean: `Query(enum=...)`
    # is OpenAPI documentation, not validation, and the direction used to reach
    # the SQL verbatim. No SQL is ordered by a request value at all now.
    sort_dir: Literal["asc", "desc"] = Query("asc"),
    collapse_series: bool = Query(False),
    format_filter: Literal["all", "digital", "physical"] = Query("digital"),
    custom_filter: Optional[str] = Query(None, description="Filter by a Calibre custom column: 'label:value'"),
    read_filter: Optional[str] = Query(None, description="Unified read status: 'read' | 'reading' | 'unread'"),
):
    query = book_list.ListQuery(
        search=search, author_id=author_id, series_id=series_id, tag_id=tag_id,
        custom_filter=custom_filter, read_filter=read_filter, format_filter=format_filter,
        collapse_series=collapse_series, sort_by=sort_by, descending=(sort_dir == "desc"),
    )
    return book_list.list_books(query, page, page_size,
                                access.restriction_for_request(request), _base_url(request))


@router.get("/{book_id}", response_model=BookDetail, summary="Get a single book")
def get_book(book_id: int, request: Request):
    with get_conn() as conn:
        rows = book_cards.calibre_rows(conn, [book_id])
        # Hidden by the caller's genre allow-list looks exactly like missing.
        if not rows or not access.is_calibre_book_allowed(conn, book_id, access.restriction_for_request(request)):
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
        detail = book_cards.details_for_rows(
            conn, rows, _base_url(request), book_cards.fetch_ownership_map([book_id]))[0]
        edits = overlay.get_edits([book_id]).get(book_id) or {}
        if edits:
            overlay.apply_to_detail(detail, edits)
        detail.custom = calibre_custom.fetch_for_book(conn, book_id)
        custom_edits = {k[len("custom:"):]: v for k, v in edits.items() if k.startswith("custom:")}
        if custom_edits:
            detail.custom = calibre_custom.merge_overlay(conn, detail.custom, custom_edits)
    from .. import community, calibre_read
    detail.community_rating = community.get_calibre_ratings([book_id]).get(book_id)
    st = calibre_read.get_status(book_id)  # same rule as the list payload
    detail.reading_status = st["status"]
    detail.date_read = st.get("date_read") or ""
    return detail
