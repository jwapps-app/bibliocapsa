"""Fixtures for tests that need real data behind the API.

`real_pg`      a real PostgreSQL (TEST_DATABASE_URL), migrated and emptied per test.
`rich_library` a Calibre-shaped SQLite library with enough variety to exercise
               sorting, filtering, series, custom columns and genre restriction.
`seeded`       both of the above plus a fixed set of application rows.

The default fixtures in conftest.py use a one-book library and a fake Postgres
that returns nothing, which is right for testing a single rule but never
executes a query. These exist so that list, shelf and sync behaviour can be
pinned end to end (see test_api_snapshot.py).

Run locally with, for example:

    docker run -d --name bibliocapsa-test-pg -e POSTGRES_USER=bibliocapsa \\
        -e POSTGRES_PASSWORD=test -e POSTGRES_DB=bibliocapsa_test \\
        -p 127.0.0.1:55432:5432 --tmpfs /var/lib/postgresql/data postgres:16-alpine
    TEST_DATABASE_URL=postgresql://bibliocapsa:test@127.0.0.1:55432/bibliocapsa_test \\
        python -m pytest tests -q

Without TEST_DATABASE_URL these tests are skipped, not failed.
"""
import os
import sqlite3
import tempfile

import pytest

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
_migrated = False


def _reset_process_state():
    """Module-level caches that would leak one test's data into the next."""
    from app import ttlcache, auth
    import app.routers.shelves as shelves
    ttlcache._STORE.clear()
    for name in ("_session_cache", "_verify_cache"):
        cache = getattr(auth, name, None)
        if hasattr(cache, "clear"):
            cache.clear()
    from app import settings_store
    settings_store._settings_cache.clear()
    if hasattr(shelves, "_tables_ensured"):
        shelves._tables_ensured = False


@pytest.fixture
def real_pg():
    """Switch every `get_pg()` in the app to a real database for one test."""
    global _migrated
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    import psycopg2
    import app.pg_database as pgdb
    import tests.conftest as cf

    # This fixture DROPS the public schema. Refuse anything that is not plainly
    # a scratch database, so a mistyped URL can never empty a real one.
    dbname = TEST_DATABASE_URL.rsplit("/", 1)[-1].split("?", 1)[0]
    if "test" not in dbname:
        pytest.fail(f"TEST_DATABASE_URL must name a database containing 'test' (got {dbname!r}); "
                    "these tests erase everything in it")

    prior_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
    if not _migrated:
        raw = psycopg2.connect(TEST_DATABASE_URL)
        raw.autocommit = True
        raw.cursor().execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        raw.close()
        pgdb.init_postgres()
        _migrated = True
    raw = psycopg2.connect(TEST_DATABASE_URL)
    raw.autocommit = True
    cur = raw.cursor()
    cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    tables = [r[0] for r in cur.fetchall()]
    # schema_version / one-time flags live in app_settings rows the migrations
    # wrote; keep those, drop everything a test could have written.
    keep = ("schema_version", "goodreads_history_backfilled")
    for t in tables:
        if t == "app_settings":
            cur.execute("DELETE FROM app_settings WHERE key <> ALL(%s)", (list(keep),))
        else:
            cur.execute(f'TRUNCATE TABLE "{t}" RESTART IDENTITY CASCADE')
    raw.close()

    _reset_process_state()
    cf.PG_BACKEND["get"] = cf.REAL_GET_PG
    try:
        yield TEST_DATABASE_URL
    finally:
        cf.PG_BACKEND["get"] = lambda: cf.FakePG()
        _reset_process_state()
        if prior_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prior_url


# ── A richer Calibre library ─────────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, path TEXT, has_cover INT DEFAULT 0,
                    pubdate TEXT, last_modified TEXT, timestamp TEXT, uuid TEXT, series_index REAL DEFAULT 1.0,
                    author_sort TEXT);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE comments (id INTEGER PRIMARY KEY, book INT, text TEXT);
CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT, name TEXT, uncompressed_size INT);
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT);
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INT, type TEXT, val TEXT);
CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT,
                             is_multiple INT, normalized INT, display TEXT DEFAULT '{}',
                             editable INT DEFAULT 1, mark_for_delete INT DEFAULT 0);
-- #read (bool), #dr (datetime), #pages (int): simple columns, one row per book.
CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, book INT, value INT);
CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, book INT, value TEXT);
CREATE TABLE custom_column_4 (id INTEGER PRIMARY KEY, book INT, value INT);
-- #mood (text, normalized): values in custom_column_3, linked through a link table.
CREATE TABLE custom_column_3 (id INTEGER PRIMARY KEY, value TEXT);
CREATE TABLE books_custom_column_3_link (id INTEGER PRIMARY KEY, book INT, value INT);
"""

# id, title, sort, has_cover, pubdate, last_modified, timestamp, series_index, author_sort
_BOOKS = [
    (1, "The Fellowship of the Ring", "Fellowship of the Ring, The", 1, "1954-07-29 00:00:00+00:00",
     "2024-03-01 10:00:00+00:00", "2020-01-10 08:00:00+00:00", 1.0, "Tolkien, J. R. R."),
    (2, "The Two Towers", "Two Towers, The", 1, "1954-11-11 00:00:00+00:00",
     "2024-03-02 10:00:00+00:00", "2020-01-11 08:00:00+00:00", 2.0, "Tolkien, J. R. R."),
    (3, "Dune", "Dune", 0, "1965-08-01 00:00:00+00:00",
     "2023-06-15 12:30:00+00:00", "2021-05-05 09:00:00+00:00", 1.0, "Herbert, Frank"),
    (4, "Émile", "Émile", 1, "0101-01-01 00:00:00+00:00",
     "2022-02-02 02:02:02+00:00", "2019-09-09 09:09:09+00:00", 1.0, "Rousseau, Jean-Jacques"),
    (5, "a lowercase title", "a lowercase title", 1, "2001-01-01 00:00:00+00:00",
     "2024-01-01 00:00:00+00:00", "2022-07-07 07:07:07+00:00", 1.0, "Heath, Chip & Chester-Robinson, Dan"),
    # Same `timestamp` as book 5: a bulk import shares one across many books.
    (6, "Zebra Book", "Zebra Book", 0, "2010-10-10 00:00:00+00:00",
     "2024-01-02 00:00:00+00:00", "2022-07-07 07:07:07+00:00", 1.0, "Larsson, Åsa"),
    (7, "The Hobbit", "Hobbit, The", 1, "1937-09-21 00:00:00+00:00",
     "2024-05-05 05:05:05+00:00", "2018-03-03 03:03:03+00:00", 1.0, "Tolkien, J. R. R."),
    (8, "Collected Poems", "Collected Poems", 1, "1988-01-01 00:00:00+00:00",
     "2021-11-11 11:11:11+00:00", "2023-12-25 00:00:00+00:00", 1.0, "Larkin, Philip"),
]
_AUTHORS = [(1, "J. R. R. Tolkien", "Tolkien, J. R. R."), (2, "Frank Herbert", "Herbert, Frank"),
            (3, "Jean-Jacques Rousseau", "Rousseau, Jean-Jacques"), (4, "Chip Heath", "Heath, Chip"),
            (5, "Dan Chester-Robinson", "Chester-Robinson, Dan"), (6, "Åsa Larsson", "Larsson, Åsa"),
            (7, "Philip Larkin", "Larkin, Philip")]
# Book 5's principal author (Heath, id 4) is linked first although Chester-Robinson
# sorts before it: order must come from the link rows, not the names.
_BOOK_AUTHORS = [(1, 1), (2, 1), (3, 2), (4, 3), (5, 4), (5, 5), (6, 6), (7, 1), (8, 7)]
_SERIES = [(1, "The Lord of the Rings", "Lord of the Rings, The"), (2, "Dune Chronicles", "Dune Chronicles")]
_BOOK_SERIES = [(1, 1), (2, 1), (3, 2)]
_TAGS = [(1, "Fantasy"), (2, "Science Fiction"), (3, "Philosophy"), (4, "Kids"), (5, "Poetry")]
_BOOK_TAGS = [(1, 1), (2, 1), (3, 2), (4, 3), (5, 1), (5, 4), (6, 4), (7, 1), (7, 4), (8, 5)]
_RATINGS = [(1, 10), (2, 8), (3, 6)]
_BOOK_RATINGS = [(1, 1), (2, 2), (3, 2), (7, 3)]
_PUBLISHERS = [(1, "Allen & Unwin"), (2, "Chilton")]
_BOOK_PUBLISHERS = [(1, 1), (2, 1), (7, 1), (3, 2)]


def make_rich_library(path: str) -> None:
    c = sqlite3.connect(path)
    c.executescript(_SCHEMA)
    for (bid, title, sort, cover, pub, mod, ts, sidx, asort) in _BOOKS:
        c.execute("INSERT INTO books (id,title,sort,path,has_cover,pubdate,last_modified,timestamp,uuid,series_index,author_sort) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (bid, title, sort, f"Author/{title} ({bid})", cover, pub, mod, ts, f"uuid-{bid}", sidx, asort))
    c.executemany("INSERT INTO authors VALUES (?,?,?)", _AUTHORS)
    c.executemany("INSERT INTO books_authors_link (book,author) VALUES (?,?)", _BOOK_AUTHORS)
    c.executemany("INSERT INTO series VALUES (?,?,?)", _SERIES)
    c.executemany("INSERT INTO books_series_link (book,series) VALUES (?,?)", _BOOK_SERIES)
    c.executemany("INSERT INTO tags VALUES (?,?)", _TAGS)
    c.executemany("INSERT INTO books_tags_link (book,tag) VALUES (?,?)", _BOOK_TAGS)
    c.executemany("INSERT INTO ratings VALUES (?,?)", _RATINGS)
    c.executemany("INSERT INTO books_ratings_link (book,rating) VALUES (?,?)", _BOOK_RATINGS)
    c.executemany("INSERT INTO publishers VALUES (?,?)", _PUBLISHERS)
    c.executemany("INSERT INTO books_publishers_link (book,publisher) VALUES (?,?)", _BOOK_PUBLISHERS)
    c.executemany("INSERT INTO comments (book,text) VALUES (?,?)",
                  [(1, "<p>One ring.</p>"), (3, "<p>Spice.</p>")])
    c.executemany("INSERT INTO data (book,format,name,uncompressed_size) VALUES (?,?,?,?)",
                  [(1, "EPUB", "fellowship", 1000), (1, "PDF", "fellowship", 5000), (2, "EPUB", "towers", 1100),
                   (3, "EPUB", "dune", 2000), (4, "PDF", "emile", 3000), (5, "EPUB", "lower", 400),
                   (6, "EPUB", "zebra", 500), (7, "EPUB", "hobbit", 900), (8, "EPUB", "poems", 300)])
    c.executemany("INSERT INTO identifiers (book,type,val) VALUES (?,?,?)",
                  [(1, "isbn", "9780261102354"), (1, "goodreads", "34"), (3, "isbn", "9780441172719")])
    c.executemany("INSERT INTO custom_columns (id,label,name,datatype,is_multiple,normalized) VALUES (?,?,?,?,?,?)",
                  [(1, "read", "Read", "bool", 0, 0), (2, "dr", "Date Read", "datetime", 0, 0),
                   (3, "mood", "Mood", "text", 0, 1), (4, "pages", "Pages", "int", 0, 0)])
    c.executemany("INSERT INTO custom_column_1 (book,value) VALUES (?,?)", [(1, 1), (3, 0), (8, 1)])
    c.executemany("INSERT INTO custom_column_2 (book,value) VALUES (?,?)",
                  [(1, "2020-05-05 00:00:00+00:00"), (8, "2024-01-15 00:00:00+00:00")])
    c.executemany("INSERT INTO custom_column_3 (id,value) VALUES (?,?)", [(1, "Epic"), (2, "Cosy")])
    c.executemany("INSERT INTO books_custom_column_3_link (book,value) VALUES (?,?)", [(1, 1), (2, 1), (7, 2)])
    c.executemany("INSERT INTO custom_column_4 (book,value) VALUES (?,?)", [(1, 423), (3, 612), (7, 310)])
    c.commit()
    c.close()


@pytest.fixture
def rich_library(monkeypatch):
    """Point the app at the richer library for one test."""
    import app.database as database
    from app import ttlcache
    d = tempfile.mkdtemp(prefix="bc-richlib-")
    path = os.path.join(d, "metadata.db")
    make_rich_library(path)
    monkeypatch.setattr(database, "_DB_PATH", path)
    ttlcache._STORE.clear()
    yield path
    ttlcache._STORE.clear()


# ── Application rows ─────────────────────────────────────────────────────────

_SEED = """
INSERT INTO users (id, name, username, password_hash, role) VALUES
  (1, 'Admin', 'admin', 'x', 'admin'), (2, 'Kid', 'kid', 'x', 'member');
SELECT setval('users_id_seq', 2);
INSERT INTO user_genre_access (user_id, genre) VALUES (2, 'kids');

INSERT INTO native_books (id, title, author, isbn13, cover_url, description, page_count, publisher, published_date,
                          categories, format, location, rating, community_rating, reading_status, date_read,
                          cover_rev, date_added, created_at, updated_at) VALUES
  (1, 'Physical Alpha', 'Ann Author', '9780000000001', 'manual:1', 'A paper book.', 200, 'Paper House', '1999',
   ARRAY['Kids','Adventure'], 'physical', 'Shelf A', 5, 4.1, 'read', '2024-02-02', 3,
   '2021-06-06 00:00:00+00', '2024-01-01 00:00:00+00', '2024-02-03 00:00:00+00'),
  (2, 'beta physical', 'Émile Zola', NULL, NULL, NULL, NULL, NULL, '1885',
   ARRAY['Classics'], 'physical', NULL, NULL, NULL, 'reading', NULL, 0,
   NULL, '2022-07-07 07:07:07+00', '2024-04-04 00:00:00+00'),
  (3, 'Gamma Digital', NULL, NULL, 'https://example.org/c.jpg', NULL, NULL, NULL, NULL,
   NULL, 'digital', NULL, 3, NULL, NULL, NULL, 1,
   '2023-03-03 00:00:00+00', '2023-03-03 00:00:00+00', '2023-03-04 00:00:00+00'),
  (4, 'Dune', 'Frank Herbert', NULL, NULL, NULL, NULL, NULL, '1965',
   ARRAY['Science Fiction'], 'physical', 'Shelf B', NULL, NULL, '', NULL, 0,
   '2020-01-10 08:00:00+00', '2020-01-10 08:00:00+00', '2020-01-10 08:00:00+00');
SELECT setval('native_books_id_seq', 4);

INSERT INTO book_ownership (book_id, book_source, has_digital, has_physical, physical_location) VALUES
  (1, 'calibre', TRUE, TRUE, 'Study'), (3, 'calibre', TRUE, TRUE, NULL), (6, 'calibre', TRUE, FALSE, NULL);

INSERT INTO calibre_read_status (book_id, status, date_read, updated_at) VALUES
  (2, 'read', '2023-05-01', '2023-05-01 00:00:00+00'), (7, 'reading', NULL, '2024-05-05 00:00:00+00'),
  (1, 'read', '2021-01-01', '2021-01-01 00:00:00+00');

INSERT INTO app_settings (key, value) VALUES ('reading_col_read', 'read'), ('reading_col_date', 'dr');

INSERT INTO calibre_edits (book_id, field, value, updated_at, origin) VALUES
  (3, 'title', '"Dune (Deluxe)"', '2024-06-01 00:00:00+00', 'user'),
  (8, 'rating', '5', '2024-06-02 00:00:00+00', 'user'),
  (4, 'custom:read', 'true', '2024-06-03 00:00:00+00', 'user'),
  (4, 'custom:dr', '"2024-06-03"', '2024-06-03 00:00:00+00', 'user'),
  (6, 'comment', '"<p>Proposed.</p>"', '2024-06-04 00:00:00+00', 'enrich');

INSERT INTO calibre_community_rating (book_id, rating) VALUES (1, 4.3), (3, 4.25);
INSERT INTO calibre_changes (book_id, changed_at) VALUES (3, '2024-06-01 00:00:00+00');

INSERT INTO shelves (id, name, description, is_smart, smart_rules, owner_id, is_shared, created_at) VALUES
  (1, 'Most Recent', 'recent', TRUE, '{"type": "most_recent", "limit": 5}', NULL, TRUE, '2020-01-01 00:00:00+00'),
  (2, 'Highly Rated', 'rated', TRUE, '{"type": "min_rating", "rating": 4}', NULL, TRUE, '2020-01-01 00:00:00+00'),
  (3, 'Currently Reading', 'reading', TRUE, '{"type": "reading_status", "status": "reading"}', NULL, TRUE, '2020-01-01 00:00:00+00'),
  (4, 'Favourites', NULL, FALSE, NULL, 1, FALSE, '2021-01-01 00:00:00+00'),
  (5, 'Kid shelf', NULL, FALSE, NULL, 2, FALSE, '2021-02-01 00:00:00+00'),
  (6, 'Fantasy 4+', NULL, TRUE,
   '{"type": "query", "match": "all", "conditions": [{"field": "tag", "op": "is", "value": "Fantasy"}, {"field": "rating", "op": "gte", "value": 4}]}',
   1, TRUE, '2021-03-01 00:00:00+00'),
  (7, 'Legacy window', NULL, TRUE, '{"type": "recently_added", "days": 100000}', 1, TRUE, '2021-04-01 00:00:00+00'),
  (8, 'Any of', NULL, TRUE,
   '{"type": "query", "match": "any", "conditions": [{"field": "author", "op": "contains", "value": "Larkin"}, {"field": "custom:read", "op": "is_true"}, {"field": "custom:mood", "op": "is", "value": "Cosy"}, {"field": "title", "op": "contains", "value": "zebra"}, {"field": "custom:pages", "op": "gte", "value": 600}]}',
   1, FALSE, '2021-05-01 00:00:00+00');
SELECT setval('shelves_id_seq', 8);
INSERT INTO shelf_books (shelf_id, book_id, book_source, added_at) VALUES
  (4, 1, 'calibre', '2022-01-01 00:00:00+00'), (4, 1, 'native', '2022-01-02 00:00:00+00'),
  (4, 5, 'calibre', '2022-01-03 00:00:00+00'), (4, 3, 'native', '2022-01-04 00:00:00+00'),
  (4, 4, 'calibre', '2022-01-05 00:00:00+00'), (5, 6, 'calibre', '2022-02-01 00:00:00+00');

INSERT INTO document_map (document, book_id, book_source, format, updated_at) VALUES
  ('doc7', 7, 'calibre', 'epub', '2024-01-01 00:00:00+00'), ('doc2', 2, 'calibre', 'epub', '2024-01-01 00:00:00+00'),
  ('doc5', 5, 'calibre', 'epub', '2024-01-01 00:00:00+00'), ('doc6', 6, 'calibre', 'epub', '2024-01-01 00:00:00+00');
INSERT INTO kosync_progress (username, document, progress, percentage, device, device_id, updated_at) VALUES
  ('admin', 'doc7', '/body/1', 0.4, 'Kobo', 'd1', '2024-05-01 00:00:00+00'),
  ('admin', 'doc2', '/body/9', 0.99, 'Kobo', 'd1', '2023-04-30 00:00:00+00'),
  ('admin', 'doc5', '/body/2', 0.1, 'Kobo', 'd1', '2024-04-01 00:00:00+00'),
  ('kid', 'doc6', '/body/3', 0.5, 'Kindle', 'd2', '2024-05-02 00:00:00+00'),
  ('kid', 'doc7', '/body/4', 0.2, 'Kindle', 'd2', '2024-05-03 00:00:00+00');

INSERT INTO read_log (book_id, book_source, user_id, date_read, source, created_at) VALUES
  (2, 'calibre', 1, '2023-05-01', 'toggle', '2023-05-01 00:00:00+00'),
  (1, 'native', 1, '2024-02-02', 'toggle', '2024-02-02 00:00:00+00'),
  (1, 'calibre', 1, '2021-01-01', 'manual', '2021-01-01 00:00:00+00'),
  (1, 'calibre', 1, '2024-03-03', 'manual', '2024-03-03 00:00:00+00'),
  (6, 'calibre', 2, '2024-04-04', 'manual', '2024-04-04 00:00:00+00');
INSERT INTO reading_goals (user_id, year, target) VALUES (1, 2024, 12);

INSERT INTO lending (id, book_id, book_source, borrower_name, borrower_email, lent_by, loan_date, due_date,
                     returned_date, notes, created_at) VALUES
  (1, 1, 'native', 'Bob', 'bob@example.org', 1, '2024-01-01 00:00:00+00', '2024-02-01 00:00:00+00', NULL, 'careful',
   '2024-01-01 00:00:00+00'),
  (2, 1, 'calibre', 'Cy', NULL, 1, '2023-01-01 00:00:00+00', NULL, '2023-02-01 00:00:00+00', NULL,
   '2023-01-01 00:00:00+00'),
  (3, 3, 'native', 'Dee', NULL, 1, '2024-03-01 00:00:00+00', '2999-01-01 00:00:00+00', NULL, NULL,
   '2024-03-01 00:00:00+00');
SELECT setval('lending_id_seq', 3);

INSERT INTO wishlist (id, user_id, title, author, isbn, cover_url, notes, book_id, book_source, added_at) VALUES
  (1, 1, 'Unowned Book', 'Some One', '9781111111111', NULL, 'gift idea', NULL, NULL, '2024-01-01 00:00:00+00'),
  (2, 1, 'a lowercase title', 'Chip Heath', NULL, NULL, NULL, 5, 'calibre', '2024-01-02 00:00:00+00'),
  (3, 2, 'Zebra Book', NULL, NULL, NULL, NULL, 6, 'calibre', '2024-01-03 00:00:00+00');
SELECT setval('wishlist_id_seq', 3);

INSERT INTO saved_views (id, user_id, name, config, position, created_at) VALUES
  (1, 1, 'LOTR', '{"filter": {"type": "series", "value": "The Lord of the Rings"}, "sort_by": "series_index"}', 0,
   '2024-01-01 00:00:00+00'),
  (2, 1, 'Unread physical', '{"status": "unread", "format": "physical", "layout": "list"}', 1, '2024-01-02 00:00:00+00');
SELECT setval('saved_views_id_seq', 2);

INSERT INTO book_ratings (book_id, book_source, source, rating, review, date_read) VALUES
  (1, 'calibre', 'goodreads', 5, 'Loved it', '2021/01/01'), (1, 'native', 'goodreads', 4, NULL, NULL);
"""


@pytest.fixture
def seeded(real_pg, rich_library):
    """The rich library plus a fixed set of users, native books, shelves,
    progress, loans and settings. Ids match conftest.ADMIN (1) / MEMBER (2)."""
    import psycopg2
    raw = psycopg2.connect(real_pg)
    raw.autocommit = True
    raw.cursor().execute(_SEED)
    raw.close()
    _reset_process_state()
    return real_pg
