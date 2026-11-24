"""
The PostgreSQL schema, as an ordered list of migrations.

    MIGRATIONS = [(1, "baseline", fn), (2, ...), ...]

`run()` applies, in order, every migration whose number is above the stored
`schema_version` (a row in `app_settings`), each in its own transaction together
with the version bump. So a migration runs exactly once per database, a failed
one leaves the version where it was, and "run this once" never needs a flag of
its own again.

Rules:
  * ALL schema lives here. No CREATE/ALTER anywhere else in the app, and nothing
    is created lazily on first request.
  * Never edit a migration that has shipped: add a new one. An existing install
    has already recorded it as done.
  * A migration receives a plain cursor (rows are tuples) inside an open
    transaction. It must not commit.

Migration 1 is the schema as it stood when migrations were introduced. It is
written to be idempotent (IF NOT EXISTS throughout), because every install that
predates versioning starts at version 0 and runs it once more.
"""

import logging

logger = logging.getLogger(__name__)

VERSION_KEY = "schema_version"
_LOCK_ID = 0x6269626C  # "bibl": serialises migration runs across processes


def _m001_baseline(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id          SERIAL PRIMARY KEY,
            name        TEXT NOT NULL,
            email       TEXT UNIQUE,
            role        TEXT NOT NULL DEFAULT 'member',  -- admin, member
            avatar_url  TEXT,
            created_at  TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS native_books (
            id              SERIAL PRIMARY KEY,
            title           TEXT NOT NULL,
            author          TEXT,
            isbn            TEXT,
            isbn13          TEXT,
            cover_url       TEXT,
            description     TEXT,
            page_count      INTEGER,
            publisher       TEXT,
            published_date  TEXT,
            categories      TEXT[],
            language        TEXT DEFAULT 'en',
            format          TEXT NOT NULL DEFAULT 'physical',  -- physical, digital
            location        TEXT,  -- shelf, room, etc.
            owner_id        INTEGER REFERENCES users(id),
            added_by        INTEGER REFERENCES users(id),
            created_at      TIMESTAMPTZ DEFAULT NOW(),
            updated_at      TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS shelves (
            id          SERIAL PRIMARY KEY,
            name        TEXT NOT NULL,
            description TEXT,
            is_smart    BOOLEAN DEFAULT FALSE,  -- smart (saved-query) vs manual shelf
            smart_rules JSONB,                  -- rules for smart shelves
            owner_id    INTEGER REFERENCES users(id),
            is_shared   BOOLEAN DEFAULT FALSE,
            created_at  TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS shelf_books (
            shelf_id    INTEGER REFERENCES shelves(id) ON DELETE CASCADE,
            book_id     INTEGER,
            book_source TEXT NOT NULL DEFAULT 'native',  -- native, calibre
            added_at    TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (shelf_id, book_id, book_source)
        );

        -- Which Calibre books are also owned physically (+ location). The
        -- Goodreads import populates it, but core book-listing code reads it,
        -- so it must exist on a fresh database (created here, not just lazily
        -- on first import).
        -- Application change journal for Calibre books (see app/changes.py):
        -- the delta sync's second clock, for data Calibre's last_modified
        -- never sees (ownership, pending edits, read status).
        CREATE TABLE IF NOT EXISTS calibre_changes (
            book_id    INTEGER PRIMARY KEY,
            changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_calibre_changes_at ON calibre_changes(changed_at);

        CREATE TABLE IF NOT EXISTS book_ownership (
            book_id           INTEGER NOT NULL,
            book_source       TEXT NOT NULL DEFAULT 'calibre',
            has_digital       BOOLEAN DEFAULT FALSE,
            has_physical      BOOLEAN DEFAULT FALSE,
            physical_location TEXT,
            PRIMARY KEY (book_id, book_source)
        );

        -- Goodreads ratings/reviews. Read by the (member-facing) ratings
        -- endpoint, so it must exist even before any Goodreads import has run
        -- (the import also self-heals it) — otherwise the endpoint 503s.
        CREATE TABLE IF NOT EXISTS book_ratings (
            id          SERIAL PRIMARY KEY,
            book_id     INTEGER NOT NULL,
            book_source TEXT NOT NULL DEFAULT 'calibre',
            source      TEXT NOT NULL DEFAULT 'goodreads',
            rating      INTEGER,
            review      TEXT,
            date_read   TEXT,
            UNIQUE(book_id, book_source, source)
        );

        CREATE TABLE IF NOT EXISTS lending (
            id              SERIAL PRIMARY KEY,
            book_id         INTEGER NOT NULL,
            book_source     TEXT NOT NULL DEFAULT 'native',  -- native, calibre
            borrower_name   TEXT NOT NULL,
            borrower_email  TEXT,
            borrower_phone  TEXT,
            lent_by         INTEGER REFERENCES users(id),
            loan_date       TIMESTAMPTZ DEFAULT NOW(),
            due_date        TIMESTAMPTZ,
            returned_date   TIMESTAMPTZ,
            notes           TEXT,
            created_at      TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS reading_progress (
            id              SERIAL PRIMARY KEY,
            book_id         INTEGER NOT NULL,
            book_source     TEXT NOT NULL DEFAULT 'calibre',  -- native, calibre
            user_id         INTEGER REFERENCES users(id),
            device          TEXT,
            progress        REAL DEFAULT 0,  -- 0.0 to 1.0
            current_page    INTEGER,
            total_pages     INTEGER,
            cfi             TEXT,  -- EPUB CFI position
            percentage      REAL,
            last_read_at    TIMESTAMPTZ DEFAULT NOW(),
            created_at      TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(book_id, book_source, user_id, device)
        );

        -- Key/value app settings (Hardcover API token, etc.)
        CREATE TABLE IF NOT EXISTS app_settings (
            key         TEXT PRIMARY KEY,
            value       TEXT,
            updated_at  TIMESTAMPTZ DEFAULT NOW()
        );

        -- ── Authentication ──────────────────────────────────────────────
        -- One account per person, used for the web/API login AND KOReader
        -- sync. `password_hash` is PBKDF2 (web login); `kosync_key` is the
        -- MD5 KOReader sends (same password, two derivations — see auth.py).
        ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS kosync_key TEXT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS kindle_email TEXT;  -- Send-to-Kindle target
        ALTER TABLE users ADD COLUMN IF NOT EXISTS theme TEXT;  -- UI colour theme
        ALTER TABLE users ADD COLUMN IF NOT EXISTS font TEXT;   -- UI font scheme
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(LOWER(username));

        -- Server-side sessions (revocable; no signing secret needed).
        CREATE TABLE IF NOT EXISTS sessions (
            token       TEXT PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at  TIMESTAMPTZ DEFAULT NOW(),
            expires_at  TIMESTAMPTZ NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

        -- Per-member content access: allow-list of genres (lowercased tag /
        -- category names). A user with NO rows is unrestricted; admins are
        -- always unrestricted. A book is visible if ANY of its genres match.
        CREATE TABLE IF NOT EXISTS user_genre_access (
            user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            genre    TEXT NOT NULL,
            PRIMARY KEY (user_id, genre)
        );

        -- The earlier standalone KOSync account table is superseded by the
        -- unified users table above.
        DROP TABLE IF EXISTS kosync_users;

        -- Pending Calibre metadata edits (the "edit overlay"). Each row is a
        -- field change not yet pushed to Calibre; merged over Calibre data on
        -- read, and applied via calibredb on the deliberate "Sync to Calibre".
        CREATE TABLE IF NOT EXISTS calibre_edits (
            book_id     INTEGER NOT NULL,
            field       TEXT NOT NULL,
            value       JSONB,
            updated_at  TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (book_id, field)
        );

        -- Records the outcome of the bulk missing-metadata scan per Calibre
        -- book, so future scans skip ones already tried (status: filled|no_match).
        CREATE TABLE IF NOT EXISTS calibre_enrich_log (
            book_id     INTEGER PRIMARY KEY,
            status      TEXT,
            scanned_at  TIMESTAMPTZ DEFAULT NOW()
        );

        -- Pending new-book uploads: files added in Bibliocapsa, queued to be
        -- imported into Calibre via `calibredb add` on the next sync.
        CREATE TABLE IF NOT EXISTS calibre_uploads (
            id          SERIAL PRIMARY KEY,
            filename    TEXT NOT NULL,   -- stored name under the uploads volume
            orig_name   TEXT,
            title       TEXT,
            authors     TEXT,
            format      TEXT,
            size        BIGINT,
            created_at  TIMESTAMPTZ DEFAULT NOW()
        );

        -- Maps a KOReader document hash (partial MD5 of the file) to the
        -- Bibliocapsa book it belongs to. Populated when a file is served,
        -- so KOSync progress can be tied back to a specific book.
        CREATE TABLE IF NOT EXISTS document_map (
            document     TEXT PRIMARY KEY,
            book_id      INTEGER NOT NULL,
            book_source  TEXT NOT NULL DEFAULT 'calibre',
            format       TEXT,
            updated_at   TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_document_map_book ON document_map(book_id, book_source);

        -- Reading position per (user, document). `document` is KOReader's
        -- opaque content/filename hash; `progress` is its position string.
        CREATE TABLE IF NOT EXISTS kosync_progress (
            username    TEXT NOT NULL,
            document    TEXT NOT NULL,
            progress    TEXT,
            percentage  DOUBLE PRECISION,
            device      TEXT,
            device_id   TEXT,
            updated_at  TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (username, document)
        );

        -- Metadata enrichment columns on existing native_books table.
        -- (CREATE TABLE IF NOT EXISTS above won't add columns to an existing table.)
        ALTER TABLE native_books ADD COLUMN IF NOT EXISTS metadata_source TEXT;
        ALTER TABLE native_books ADD COLUMN IF NOT EXISTS enriched_at TIMESTAMPTZ;
        ALTER TABLE native_books ADD COLUMN IF NOT EXISTS enrich_status TEXT;  -- NULL=never, ok, no_match, error, manual
        ALTER TABLE native_books ADD COLUMN IF NOT EXISTS rating INTEGER;  -- personal rating 1-5, NULL=unrated
        ALTER TABLE native_books ADD COLUMN IF NOT EXISTS community_rating REAL;  -- Hardcover community avg (0-5)
        ALTER TABLE native_books ADD COLUMN IF NOT EXISTS reading_status TEXT;  -- NULL=unread, 'reading', 'read'
        ALTER TABLE native_books ADD COLUMN IF NOT EXISTS date_read TEXT;  -- 'YYYY-MM-DD' when finished
        ALTER TABLE native_books ADD COLUMN IF NOT EXISTS cover_variant INTEGER;  -- chosen generated-cover style (NULL = auto from title)
        ALTER TABLE native_books ADD COLUMN IF NOT EXISTS cover_rev INTEGER DEFAULT 0;  -- bumped whenever the cover a client would see changes (cache-busting ?v=)
        ALTER TABLE native_books ADD COLUMN IF NOT EXISTS date_added TIMESTAMPTZ;  -- when added to the collection (e.g. Goodreads "Date Added"); falls back to created_at for sorting

        -- Community (Hardcover) rating for Calibre books, captured during lookups.
        CREATE TABLE IF NOT EXISTS calibre_community_rating (
            book_id    INTEGER PRIMARY KEY,
            rating     REAL,
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );

        -- Read/Unread status for Calibre (digital) books. Calibre is read-only,
        -- so Bibliocapsa keeps its own status here — the single source of truth
        -- for the UI and the unified Read/Unread filter. When an admin maps a
        -- Calibre Yes/No column (Settings → Reading columns), marking a book read
        -- is ALSO queued as an overlay edit so it exports back into Calibre.
        CREATE TABLE IF NOT EXISTS calibre_read_status (
            book_id    INTEGER PRIMARY KEY,
            status     TEXT,        -- 'read' | 'reading' | NULL (unread)
            date_read  TEXT,        -- 'YYYY-MM-DD'
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_calibre_read_status ON calibre_read_status(status);

        -- Per-user read history: one row per time a user finished a book
        -- (digital or physical). Powers the running "read N times" list and
        -- lets users add / adjust / delete dates manually (e.g. to fix a date
        -- KOReader didn't capture). Independent of Calibre's single Date Read
        -- column, which only ever holds the original/first date.
        CREATE TABLE IF NOT EXISTS read_log (
            id          SERIAL PRIMARY KEY,
            book_id     INTEGER NOT NULL,
            book_source TEXT NOT NULL DEFAULT 'calibre',  -- 'calibre' | 'native'
            user_id     INTEGER REFERENCES users(id) ON DELETE CASCADE,
            date_read   TEXT,        -- 'YYYY-MM-DD'
            source      TEXT,        -- 'manual' | 'koreader' | 'toggle'
            created_at  TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_read_log_book ON read_log(book_id, book_source, user_id);
        -- Reading goals / year-in-review filter by user + year prefix; the
        -- book-first index above can't serve that, so it was a seq scan.
        CREATE INDEX IF NOT EXISTS idx_read_log_user_date ON read_log(user_id, date_read);

        -- Per-user annual reading goal ("read N books this year").
        CREATE TABLE IF NOT EXISTS reading_goals (
            user_id    INTEGER REFERENCES users(id) ON DELETE CASCADE,
            year       INTEGER NOT NULL,
            target     INTEGER NOT NULL,
            updated_at TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (user_id, year)
        );

        -- Per-user "want to read" list — un-owned books (book_id NULL) AND
        -- owned library books bookmarked to read (book_id/book_source set).
        CREATE TABLE IF NOT EXISTS wishlist (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER REFERENCES users(id) ON DELETE CASCADE,
            title       TEXT NOT NULL,
            author      TEXT,
            isbn        TEXT,
            cover_url   TEXT,
            notes       TEXT,
            book_id     INTEGER,   -- set when bookmarking an owned library book
            book_source TEXT,      -- 'calibre' | 'native' (with book_id)
            added_at    TIMESTAMPTZ DEFAULT NOW()
        );
        ALTER TABLE wishlist ADD COLUMN IF NOT EXISTS book_id     INTEGER;
        ALTER TABLE wishlist ADD COLUMN IF NOT EXISTS book_source TEXT;
        CREATE INDEX IF NOT EXISTS idx_wishlist_user ON wishlist(user_id, added_at DESC);

        -- Per-user saved library views: a named bundle of filters + sort +
        -- layout. Shared by the web app and iOS, so `config` is stored as
        -- client-agnostic JSON keyed by NAME (not Calibre ids), letting the
        -- local-first iOS catalog resolve the same view offline.
        CREATE TABLE IF NOT EXISTS saved_views (
            id         SERIAL PRIMARY KEY,
            user_id    INTEGER REFERENCES users(id) ON DELETE CASCADE,
            name       TEXT NOT NULL,
            config     JSONB NOT NULL,
            position   INTEGER DEFAULT 0,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_saved_views_user ON saved_views(user_id, position, id);

        -- Indexes
        CREATE INDEX IF NOT EXISTS idx_native_books_isbn ON native_books(isbn);
        CREATE INDEX IF NOT EXISTS idx_native_books_enrich ON native_books(enrich_status);
        CREATE INDEX IF NOT EXISTS idx_lending_book ON lending(book_id, book_source);
        CREATE INDEX IF NOT EXISTS idx_lending_active ON lending(returned_date) WHERE returned_date IS NULL;
        CREATE INDEX IF NOT EXISTS idx_reading_progress_book ON reading_progress(book_id, book_source, user_id);
    """)

    # Backfill date_added for physical books imported before this column
    # existed — idempotent (only fills NULLs) and guarded (only runs if the
    # Goodreads table is present). Keeps upgrades hands-off: no manual SQL.
    cur.execute("SELECT to_regclass('public.goodreads_books')")
    if cur.fetchone()[0] is not None:
        cur.execute("""
            UPDATE native_books nb
            SET date_added = to_timestamp(gb.date_added, 'YYYY/MM/DD')
            FROM goodreads_books gb
            WHERE gb.native_book_id = nb.id
              AND gb.date_added ~ '^[0-9]{4}/[0-9]{2}/[0-9]{2}$'
              AND nb.date_added IS NULL
        """)
        # Goodreads "Date Read" history -> read_log, for imports made BEFORE
        # the importer recorded history itself. ONE TIME ONLY (flagged in
        # app_settings): run on every start, it re-created history a user had
        # deliberately deleted and credited every later import -- whoever ran
        # it -- to the first account. Imports now write their own history,
        # for the importing user, as they run.
        cur.execute("ALTER TABLE goodreads_books ADD COLUMN IF NOT EXISTS imported_by INTEGER")
        cur.execute("SELECT 1 FROM app_settings WHERE key = 'goodreads_history_backfilled'")
        first_time = cur.fetchone() is None
        cur.execute("""
            INSERT INTO app_settings (key, value) VALUES ('goodreads_history_backfilled', 'true')
            ON CONFLICT (key) DO NOTHING
        """)
        # Shelves made by those older imports have no owner, which the shelf
        # rules read as "legacy: visible to everyone". They were private
        # Goodreads shelves; give them to the account that history went to.
        cur.execute("""
            UPDATE shelves s SET owner_id = u.id
            FROM goodreads_shelves gs,
                 (SELECT id FROM users WHERE password_hash IS NOT NULL ORDER BY id LIMIT 1) u
            WHERE gs.shelf_id = s.id AND s.owner_id IS NULL AND NOT COALESCE(s.is_shared, FALSE)
        """)
        cur.execute("""
            INSERT INTO read_log (book_id, book_source, user_id, date_read, source)
            SELECT COALESCE(gb.calibre_book_id, gb.native_book_id),
                   CASE WHEN gb.calibre_book_id IS NOT NULL THEN 'calibre' ELSE 'native' END,
                   u.id,
                   to_char(to_date(gb.date_read, 'YYYY/MM/DD'), 'YYYY-MM-DD'),
                   'goodreads'
            FROM goodreads_books gb
            CROSS JOIN (SELECT id FROM users WHERE password_hash IS NOT NULL ORDER BY id LIMIT 1) u
            WHERE gb.date_read ~ '^[0-9]{4}/[0-9]{2}/[0-9]{2}$'
              AND COALESCE(gb.calibre_book_id, gb.native_book_id) IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM read_log rl
                  WHERE rl.book_id = COALESCE(gb.calibre_book_id, gb.native_book_id)
                    AND rl.book_source = CASE WHEN gb.calibre_book_id IS NOT NULL THEN 'calibre' ELSE 'native' END
                    AND rl.user_id = u.id
                    AND rl.date_read = to_char(to_date(gb.date_read, 'YYYY/MM/DD'), 'YYYY-MM-DD')
              )
              AND gb.imported_by IS NULL  -- newer imports recorded their own
              AND %s
        """, (first_time,))

    # Pending Calibre edits carry their ORIGIN: 'user' (a deliberate edit --
    # eligible for auto-sync) or 'enrich' (a bulk-enrichment PROPOSAL that
    # must wait for review on the Sync page). Before this column existed the
    # two were indistinguishable, so auto-sync pushed proposals along with
    # whatever field the user had just edited, and the startup re-queue
    # pushed all of them. On first migration, rows that look like
    # enrichment output are marked as such (the safe direction: a mislabelled
    # user edit merely waits for the manual Sync, which applies everything).
    cur.execute("SELECT 1 FROM information_schema.columns "
                "WHERE table_name='calibre_edits' AND column_name='origin'")
    if not cur.fetchone():
        cur.execute("ALTER TABLE calibre_edits ADD COLUMN origin TEXT NOT NULL DEFAULT 'user'")
        cur.execute("""
            UPDATE calibre_edits e SET origin = 'enrich'
            WHERE e.field IN ('comment','pubdate','publisher','isbn','series')
              AND EXISTS (SELECT 1 FROM calibre_enrich_log l
                          WHERE l.book_id = e.book_id AND l.status = 'filled')
        """)
        logger.info("calibre_edits.origin added; %d pending row(s) marked as enrichment proposals", cur.rowcount)

    # Security: wrap any legacy bare-md5 KOReader keys with the server HMAC so
    # a DB leak can't be rainbow-tabled back to passwords. A bare md5 hex is
    # 32 chars; a wrapped sha256 hex is 64 — so this is idempotent and only
    # touches not-yet-migrated rows. KOReader keeps working without re-login.
    cur.execute("SELECT id, kosync_key FROM users WHERE kosync_key IS NOT NULL AND length(kosync_key) = 32")
    legacy_keys = cur.fetchall()
    if legacy_keys:
        from .auth import kosync_wrap
        for uid, md5_hex in legacy_keys:
            cur.execute("UPDATE users SET kosync_key = %s WHERE id = %s", (kosync_wrap(md5_hex), uid))
        logger.info("Wrapped %d legacy KOReader key(s) with server HMAC", len(legacy_keys))


def _m002_goodreads_tables(cur):
    """Goodreads import tables. These used to be created by the importer itself
    on first use, while startup code and the ratings endpoint already read them."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS goodreads_books (
            id                  SERIAL PRIMARY KEY,
            goodreads_id        TEXT UNIQUE NOT NULL,
            calibre_book_id     INTEGER,
            native_book_id      INTEGER,
            is_dual_format      BOOLEAN DEFAULT FALSE,
            title               TEXT,
            author              TEXT,
            isbn                TEXT,
            isbn13              TEXT,
            my_rating           INTEGER,
            publisher           TEXT,
            binding             TEXT,
            pages               INTEGER,
            year_published      INTEGER,
            date_read           TEXT,
            date_added          TEXT,
            exclusive_shelf     TEXT,
            bookshelves         TEXT,
            my_review           TEXT,
            read_count          INTEGER DEFAULT 0,
            owned_copies        INTEGER DEFAULT 0,
            imported_at         TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS goodreads_shelves (
            id          SERIAL PRIMARY KEY,
            name        TEXT UNIQUE NOT NULL,
            shelf_id    INTEGER REFERENCES shelves(id) ON DELETE SET NULL
        );

        -- Provenance, so Undo reverts what the import DID rather than wiping
        -- whole tables: who imported, and what the Calibre book's ownership row
        -- looked like before the FIRST import touched it.
        ALTER TABLE goodreads_books ADD COLUMN IF NOT EXISTS imported_by        INTEGER;
        ALTER TABLE goodreads_books ADD COLUMN IF NOT EXISTS own_touched        BOOLEAN DEFAULT FALSE;
        ALTER TABLE goodreads_books ADD COLUMN IF NOT EXISTS own_prev_existed   BOOLEAN;
        ALTER TABLE goodreads_books ADD COLUMN IF NOT EXISTS own_prev_physical  BOOLEAN;
        ALTER TABLE goodreads_books ADD COLUMN IF NOT EXISTS shelved_on         INTEGER[] DEFAULT '{}';
        ALTER TABLE goodreads_books ADD COLUMN IF NOT EXISTS native_created     BOOLEAN;
    """)


def _m003_default_shelves(cur):
    """Shelf columns that postdate the original table, and the default smart
    shelves. This used to run on the first shelf request of every process."""
    cur.execute("""
        ALTER TABLE shelves ADD COLUMN IF NOT EXISTS is_smart    BOOLEAN DEFAULT FALSE;
        ALTER TABLE shelves ADD COLUMN IF NOT EXISTS smart_rules JSONB;
        ALTER TABLE shelves ADD COLUMN IF NOT EXISTS owner_id    INTEGER;
        ALTER TABLE shelves ADD COLUMN IF NOT EXISTS is_shared   BOOLEAN DEFAULT FALSE;
    """)
    cur.execute("SELECT COUNT(*) FROM shelves WHERE is_smart = TRUE")
    if cur.fetchone()[0] == 0:
        for name, desc, rules in (
            ("Most Recent", "The 50 most recently added books (digital + physical)",
             '{"type": "most_recent", "limit": 50}'),
            ("Highly Rated", "Books rated 4 stars or higher",
             '{"type": "min_rating", "rating": 4}'),
            ("Currently Reading", "Books with reading progress started but not finished",
             '{"type": "reading_status", "status": "reading"}'),
        ):
            cur.execute(
                "INSERT INTO shelves (name, description, is_smart, smart_rules, is_shared) "
                "VALUES (%s, %s, TRUE, %s::jsonb, TRUE)", (name, desc, rules))
    # The old default "Recently Added / 30 days" shelf becomes "Most Recent / 50"
    # (only the untouched default, never a shelf someone customised).
    cur.execute("""
        UPDATE shelves SET name='Most Recent',
            description='The 50 most recently added books (digital + physical)',
            smart_rules='{"type":"most_recent","limit":50}'::jsonb
        WHERE is_smart = TRUE AND name='Recently Added'
          AND smart_rules->>'type' = 'recently_added'
    """)


# Every table that points at a book by (book_id, book_source), with the columns
# that -- together with book_source -- must stay unique (None: no such rule).
_BOOK_REF_TABLES = {
    "shelf_books":      ("shelf_id", "book_id"),
    "book_ownership":   ("book_id",),
    "book_ratings":     ("book_id", "source"),
    "reading_progress": ("book_id", "user_id", "device"),
    "document_map":     None,
    "lending":          None,
    "read_log":         None,
    "wishlist":         None,
}


def _add_check(cur, table: str, name: str, condition: str) -> None:
    """Add a CHECK that binds every new or changed row at once, then try to
    prove it for the rows already there. If old rows break it, the constraint
    stays NOT VALID (still enforced for writes) and the log says what to fix:
    a decade-old stray value must not stop the app from starting."""
    cur.execute(f'ALTER TABLE "{table}" DROP CONSTRAINT IF EXISTS "{name}"')
    cur.execute(f'ALTER TABLE "{table}" ADD CONSTRAINT "{name}" CHECK ({condition}) NOT VALID')
    cur.execute("SAVEPOINT validate_check")
    try:
        cur.execute(f'ALTER TABLE "{table}" VALIDATE CONSTRAINT "{name}"')
        cur.execute("RELEASE SAVEPOINT validate_check")
    except Exception as e:
        cur.execute("ROLLBACK TO SAVEPOINT validate_check")
        logger.warning("%s.%s holds for new rows only; existing rows violate it: %s",
                       table, name, str(e).strip().splitlines()[0])


def _m004_book_source_and_status_rules(cur):
    """The database, not each caller, now guarantees what a book reference and
    a read status can be.

    `book_source` is 'calibre' or 'native'. The iOS app has been sending
    'physical' for native books on shelves and loans; those rows matched
    neither branch anywhere (a shelf silently omitted them). They are rewritten
    to 'native' here, and the API accepts 'physical' as an alias from now on
    (app/schemas.py BookSource)."""
    for table, unique_with in _BOOK_REF_TABLES.items():
        if unique_with:
            # A 'physical' row that would collide with an existing 'native' one
            # is the same fact recorded twice: keep the 'native' row.
            same = " AND ".join(f"n.{c} IS NOT DISTINCT FROM p.{c}" for c in unique_with)
            cur.execute(f"""DELETE FROM "{table}" p WHERE p.book_source = 'physical' AND EXISTS (
                                SELECT 1 FROM "{table}" n WHERE n.book_source = 'native' AND {same})""")
        cur.execute(f"UPDATE \"{table}\" SET book_source = 'native' WHERE book_source = 'physical'")
        if cur.rowcount:
            logger.info("%s: %d row(s) with book_source 'physical' rewritten to 'native'", table, cur.rowcount)
        _add_check(cur, table, f"{table}_book_source_check", "book_source IN ('calibre', 'native')")
    _add_check(cur, "calibre_read_status", "calibre_read_status_status_check",
               "status IS NULL OR status IN ('read', 'reading')")
    # '' is how older clients wrote "unread"; it is read as unread everywhere.
    _add_check(cur, "native_books", "native_books_reading_status_check",
               "reading_status IS NULL OR reading_status IN ('', 'read', 'reading')")


MIGRATIONS = [
    (1, "baseline schema", _m001_baseline),
    (2, "goodreads import tables", _m002_goodreads_tables),
    (3, "shelf columns and default smart shelves", _m003_default_shelves),
    (4, "book_source and read-status constraints", _m004_book_source_and_status_rules),
]

LATEST = MIGRATIONS[-1][0]


def _current_version(cur) -> int:
    cur.execute("SELECT value FROM app_settings WHERE key = %s", (VERSION_KEY,))
    row = cur.fetchone()
    try:
        return int(row[0]) if row and row[0] is not None else 0
    except (TypeError, ValueError):
        return 0


def run(conn) -> int:
    """Apply every pending migration on `conn` (a plain psycopg2 connection)
    and return the resulting schema version. Raises on the first failure, with
    that migration rolled back and the version unchanged."""
    cur = conn.cursor()
    # The version lives in app_settings, so that table must exist before
    # anything else can be decided.
    cur.execute("""CREATE TABLE IF NOT EXISTS app_settings (
                       key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMPTZ DEFAULT NOW())""")
    conn.commit()
    for number, name, migrate in MIGRATIONS:
        try:
            # One runner at a time, and re-read the version once we hold the
            # lock: another process may have just applied this migration.
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
            if _current_version(cur) >= number:
                conn.commit()
                continue
            migrate(cur)
            cur.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES (%s, %s, NOW()) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
                (VERSION_KEY, str(number)))
            conn.commit()
            logger.info("Schema migration %d applied: %s", number, name)
        except Exception:
            conn.rollback()
            logger.error("Schema migration %d (%s) FAILED and was rolled back", number, name)
            raise
    cur.execute("SELECT value FROM app_settings WHERE key = %s", (VERSION_KEY,))
    version = int(cur.fetchone()[0])
    conn.commit()
    return version
