"""
Pydantic response models for books as the API returns them (library, shelves,
authors, series, tags, sync). They are built in app/book_cards.py. These views
are read-only; edits go through the calibre_edits overlay + Sync to Calibre.
"""

from __future__ import annotations
from pydantic import BaseModel, BeforeValidator, Field
from typing import Annotated, Any, Literal, Optional
from datetime import datetime

from .version import __version__


def _book_source_alias(v):
    # The iOS app calls native books "physical". Accept it on the way in so the
    # value never reaches a table; everything stored and returned is 'native'.
    return "native" if v == "physical" else v


# Which store a book id belongs to. A book is always the pair
# (book_id, book_source): use this type wherever a request carries one, so an
# unknown source is a 422 at the door instead of a row that matches nothing.
BookSource = Annotated[Literal["calibre", "native"], BeforeValidator(_book_source_alias)]

# A book's read status as a request may set it. Unread is None; native books
# also accept "" for unread, which older clients send.
ReadingStatus = Literal["read", "reading"]
NativeReadingStatus = Literal["", "read", "reading"]


class Author(BaseModel):
    id: int
    name: str
    sort: Optional[str] = None
    book_count: Optional[int] = None


class SeriesRef(BaseModel):
    id: int
    name: str
    series_index: Optional[float] = None


class TagRef(BaseModel):
    id: int
    name: str


class FormatRef(BaseModel):
    format: str
    size: Optional[int] = None


class BookSummary(BaseModel):
    id: int
    title: str
    sort: Optional[str] = None
    authors: list[Author] = []
    series: Optional[SeriesRef] = None
    tags: list[TagRef] = []
    pubdate: Optional[datetime] = None
    cover_url: Optional[str] = None
    has_cover: bool = False
    rating: Optional[float] = None
    community_rating: Optional[float] = None  # external (Hardcover) avg, when known
    reading_status: Optional[str] = None      # 'read' | 'reading' | None (unread)
    date_read: Optional[str] = None           # 'YYYY-MM-DD' when finished
    last_modified: Optional[datetime] = None
    # When the book entered the collection, as epoch seconds. Only populated by
    # the date-added sort, which already computes it as its sort key. Clients
    # ordering locally need the real value: without it they can only infer rank,
    # and any locally-added book gets buried under the whole ranked page.
    added: Optional[float] = None
    book_source: str = "calibre"
    has_physical: bool = False
    has_digital: bool = True
    physical_location: Optional[str] = None


class BookDetail(BookSummary):
    comment: Optional[str] = None
    publisher: Optional[str] = None
    isbn: Optional[str] = None
    uuid: Optional[str] = None
    formats: list[FormatRef] = []
    path: Optional[str] = None
    series_index: Optional[float] = None
    date_added: Optional[datetime] = None  # Calibre `timestamp` (when added)
    custom: list = []  # Calibre custom-column values (dynamic per library)


class ShelfBook(BaseModel):
    """The compact card a shelf returns (built in app/book_cards.py)."""
    book_id: int
    book_source: str
    title: str
    authors: list[str]
    cover_url: Optional[str] = None
    has_cover: bool = False
    series_name: Optional[str] = None
    series_index: Optional[float] = None
    added_at: Optional[datetime] = None
    location: Optional[str] = None
    has_physical: bool = False
    has_digital: bool = True
    percentage: Optional[float] = None  # reading progress (0..1), for Currently Reading
    reading_status: Optional[str] = None  # 'read' | 'reading' | None — drives the cover badge


class SeriesDetail(BaseModel):
    id: int
    name: str
    book_count: int
    books: list[BookSummary] = []


class AuthorDetail(BaseModel):
    id: int
    name: str
    sort: Optional[str] = None
    book_count: int
    books: list[BookSummary] = []


class TagDetail(BaseModel):
    id: int
    name: str
    book_count: int


class PaginatedBooks(BaseModel):
    total: int
    page: int
    page_size: int
    pages: int
    items: list[BookSummary]


class SyncResponse(BaseModel):
    since: Optional[datetime] = None
    until: datetime
    total: int
    items: list[BookDetail]


class HealthResponse(BaseModel):
    status: str
    calibre_db: str
    book_count: int        # total across all libraries
    calibre_count: int = 0 # digital books in Calibre
    native_count: int = 0  # physical-only books not in Calibre
    # A factory, not a literal default: a literal would be written into the
    # OpenAPI schema, and every release would then make the generated client
    # types look stale.
    version: str = Field(default_factory=lambda: __version__)


# ── Other payloads ────────────────────────────────────────────────────────────
# Every JSON route declares what it returns, so the OpenAPI schema describes the
# whole API and client types can be generated from it (web: `npm run gen:types`).
# Routes that build plain dicts use `response_model_exclude_unset=True`: a key
# the handler did not set is left out, exactly as before, never sent as null.

class Count(BaseModel):
    count: int


class CustomColumnDef(BaseModel):
    id: int
    label: str
    name: str
    datatype: str
    is_multiple: bool


class MissingBook(BaseModel):
    id: int
    title: str
    author: Optional[str] = None


class MissingBooks(BaseModel):
    total: int
    field: str
    page: int
    page_size: int
    items: list[MissingBook]


class PendingEdit(BaseModel):
    book_id: int
    fields: dict[str, Any]          # field name -> pending value ('custom:<label>' for custom columns)
    updated_at: Optional[int] = None  # epoch seconds


class PendingUpload(BaseModel):
    id: int
    filename: str
    orig_name: Optional[str] = None
    title: Optional[str] = None
    authors: Optional[str] = None
    format: Optional[str] = None
    size: Optional[int] = None
    ts: Optional[int] = None        # epoch seconds


class PendingChanges(BaseModel):
    count: int                      # pending field edits + uploads
    books: int
    items: list[PendingEdit]
    uploads: list[PendingUpload]


class ReadStatusOut(BaseModel):
    status: Optional[str] = None    # 'read' | 'reading' | None (unread)
    date_read: Optional[str] = None


class ReadingColumnMap(BaseModel):
    read: Optional[str] = None
    progress: Optional[str] = None
    date: Optional[str] = None


class NavCounts(BaseModel):
    books: int
    series: int
    authors: int
    genres: int
    lending: int
    wishlist: int


class Ownership(BaseModel):
    has_digital: Optional[bool] = None    # the columns are nullable
    has_physical: Optional[bool] = None
    physical_location: Optional[str] = None


class GoodreadsRating(BaseModel):
    rating: Optional[int] = None
    review: Optional[str] = None
    date_read: Optional[str] = None


class PublisherCount(BaseModel):
    name: str
    book_count: int


class ProgressPoint(BaseModel):
    percentage: Optional[float] = None
    cfi: Optional[str] = None       # browser reader position
    progress: Optional[str] = None  # KOReader position
    device: Optional[str] = None
    ts: Optional[int] = None        # epoch seconds


class BookProgress(BaseModel):
    browser: Optional[ProgressPoint] = None
    synced: Optional[ProgressPoint] = None


class CurrentlyReading(BaseModel):
    book_id: int
    book_source: str
    title: str
    has_cover: bool
    cover_url: Optional[str] = None
    percentage: Optional[float] = None
    device: Optional[str] = None
    updated_at: Optional[int] = None  # epoch seconds


class ReadHistoryEntry(BaseModel):
    id: int
    date_read: Optional[str] = None
    source: Optional[str] = None
    ts: Optional[int] = None


class ReadingGoal(BaseModel):
    year: int
    target: Optional[int] = None
    count: int


class YearBook(BaseModel):
    book_id: int
    book_source: str
    title: Optional[str] = None
    author: Optional[str] = None
    author_id: Optional[int] = None
    author_ids: list[int] = []
    has_cover: bool
    date_read: Optional[str] = None


class NameCount(BaseModel):
    name: str
    count: int
    id: Optional[int] = None


class FormatCounts(BaseModel):
    digital: int
    physical: int


class YearReview(BaseModel):
    year: int
    total_books: int
    by_month: list[int]
    by_format: FormatCounts
    top_authors: list[NameCount]
    top_genres: list[NameCount]
    books: list[YearBook]


class SyncIds(BaseModel):
    ids: list[int]


class SavedView(BaseModel):
    id: int
    name: str
    config: dict[str, Any]
    position: int
    filter_id: Optional[int] = None  # Calibre id of a name-keyed filter, when it resolves


class WishlistItem(BaseModel):
    id: int
    title: str
    author: Optional[str] = None
    isbn: Optional[str] = None
    cover_url: Optional[str] = None
    notes: Optional[str] = None
    book_id: Optional[int] = None
    book_source: Optional[str] = None
    added_ts: Optional[int] = None


class WishlistContains(BaseModel):
    bookmarked: bool
    id: Optional[int] = None
