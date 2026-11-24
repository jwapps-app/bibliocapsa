"""The schema is a numbered list (app/migrations.py). These run it for real."""
import psycopg2
import pytest


def _raw(url):
    c = psycopg2.connect(url)
    c.autocommit = True
    return c


def test_a_fresh_database_reaches_the_latest_version_and_reruns_are_no_ops(real_pg):
    from app import migrations
    conn = psycopg2.connect(real_pg)
    try:
        assert migrations.run(conn) == migrations.LATEST
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM shelves")
        before = cur.fetchone()[0]
        assert migrations.run(conn) == migrations.LATEST        # nothing pending: nothing runs
        cur.execute("SELECT COUNT(*) FROM shelves")
        assert cur.fetchone()[0] == before
    finally:
        conn.close()


def test_migration_numbers_are_ordered_and_never_reused():
    from app import migrations
    numbers = [n for n, _, _ in migrations.MIGRATIONS]
    assert numbers == list(range(1, len(numbers) + 1))


def test_no_schema_is_defined_outside_the_migrations_module():
    import pathlib, re
    app_dir = pathlib.Path(__file__).resolve().parent.parent / "app"
    ddl = re.compile(r"\b(CREATE\s+TABLE|ALTER\s+TABLE|CREATE\s+(UNIQUE\s+)?INDEX)\b", re.I)
    # search_index.py owns a separate, rebuildable SQLite cache, not this schema.
    allowed = {"migrations.py", "search_index.py"}
    offenders = [str(p.relative_to(app_dir)) for p in app_dir.rglob("*.py")
                 if p.name not in allowed and ddl.search(p.read_text())]
    assert not offenders, f"schema statements outside app/migrations.py: {offenders}"


def test_a_failed_migration_rolls_back_and_keeps_the_version(real_pg, monkeypatch):
    from app import migrations

    def boom(cur):
        cur.execute("CREATE TABLE half_done (id INT)")
        raise RuntimeError("boom")

    monkeypatch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS + [(migrations.LATEST + 1, "boom", boom)])
    conn = psycopg2.connect(real_pg)
    try:
        with pytest.raises(RuntimeError):
            migrations.run(conn)
        cur = conn.cursor()
        cur.execute("SELECT value FROM app_settings WHERE key = 'schema_version'")
        assert int(cur.fetchone()[0]) == migrations.LATEST
        cur.execute("SELECT to_regclass('public.half_done')")
        assert cur.fetchone()[0] is None
    finally:
        conn.close()


def test_physical_rows_are_rewritten_to_native_without_duplicating(real_pg):
    """What migration 4 does to data written by the iOS app before the alias."""
    from app import migrations
    raw = _raw(real_pg)
    cur = raw.cursor()
    for t in ("shelf_books", "lending"):
        cur.execute(f"ALTER TABLE {t} DROP CONSTRAINT {t}_book_source_check")
    cur.execute("INSERT INTO shelves (id, name, is_smart, is_shared) VALUES (50, 'S', FALSE, FALSE)")
    cur.execute("INSERT INTO shelf_books (shelf_id, book_id, book_source) VALUES "
                "(50, 1, 'physical'), (50, 2, 'physical'), (50, 2, 'native'), (50, 3, 'calibre')")
    cur.execute("INSERT INTO lending (book_id, book_source, borrower_name) VALUES (1, 'physical', 'Bob')")
    cur.execute("BEGIN")
    migrations._m004_book_source_and_status_rules(cur)
    cur.execute("COMMIT")
    cur.execute("SELECT book_id, book_source FROM shelf_books WHERE shelf_id = 50 ORDER BY book_id, book_source")
    assert cur.fetchall() == [(1, "native"), (2, "native"), (3, "calibre")]
    cur.execute("SELECT book_source FROM lending")
    assert cur.fetchall() == [("native",)]
    with pytest.raises(psycopg2.errors.CheckViolation):
        cur.execute("INSERT INTO shelf_books (shelf_id, book_id, book_source) VALUES (50, 9, 'physical')")
    raw.close()


def test_a_constraint_old_rows_break_still_binds_new_rows(real_pg):
    from app import migrations
    raw = _raw(real_pg)
    cur = raw.cursor()
    cur.execute("ALTER TABLE read_log DROP CONSTRAINT read_log_book_source_check")
    cur.execute("INSERT INTO read_log (book_id, book_source) VALUES (1, 'junk')")
    cur.execute("BEGIN")
    migrations._add_check(cur, "read_log", "read_log_book_source_check", "book_source IN ('calibre', 'native')")
    cur.execute("COMMIT")                                      # did not raise: startup survives old junk
    with pytest.raises(psycopg2.errors.CheckViolation):
        cur.execute("INSERT INTO read_log (book_id, book_source) VALUES (2, 'junk')")
    cur.execute("DELETE FROM read_log")
    cur.execute("ALTER TABLE read_log VALIDATE CONSTRAINT read_log_book_source_check")
    raw.close()


# ── book_source at the API boundary ──────────────────────────────────────────
def test_physical_is_accepted_as_native_and_anything_else_is_refused(seeded, client):
    assert client.post("/api/shelves/4/books", json={"book_id": 2, "book_source": "physical"}).status_code == 201
    on_shelf = {(b["book_source"], b["book_id"]) for b in client.get("/api/shelves/4/books").json()}
    assert ("native", 2) in on_shelf                      # stored as native, so the shelf shows it
    assert client.delete("/api/shelves/4/books/2", params={"book_source": "physical"}).status_code == 204
    assert ("native", 2) not in {(b["book_source"], b["book_id"]) for b in client.get("/api/shelves/4/books").json()}

    loan = client.post("/api/lending", json={"book_id": 2, "book_source": "physical", "borrower_name": "Eve"})
    assert loan.status_code == 201 and loan.json()["book_source"] == "native"
    listed = {l["id"]: l for l in client.get("/api/lending").json()}
    assert listed[loan.json()["id"]]["book_title"] == "beta physical"     # a 'physical' loan had no title

    assert client.post("/api/shelves/4/books", json={"book_id": 2, "book_source": "kindle"}).status_code == 422
    assert client.get("/api/reading/history/kindle/1").status_code == 422
    assert client.get("/api/wishlist/contains", params={"book_id": 5, "book_source": "x"}).status_code == 422
    assert client.put("/api/native/books/2", json={"reading_status": "abandoned"}).status_code == 422
    assert client.put("/api/native/books/2", json={"reading_status": ""}).status_code == 200
