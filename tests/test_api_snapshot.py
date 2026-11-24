"""Characterization tests: the JSON the API returns, pinned.

Each request below is run against the seeded library (tests/pg_fixtures.py), as
the admin and as a genre-restricted member, and the full response is compared
with tests/golden/api.json. The web app and the iOS app both consume these
payloads field for field, so a refactor that changes one must do it on purpose.

When a payload is MEANT to change, regenerate and review the diff:

    UPDATE_GOLDEN=1 TEST_DATABASE_URL=... python -m pytest tests/test_api_snapshot.py -q
    git diff tests/golden/api.json
"""
import json
import os
import pathlib
import re

import pytest

GOLDEN = pathlib.Path(__file__).parent / "golden" / "api.json"

_SORTS = ["title", "author", "added", "date_read", "pubdate", "last_modified", "series", "series_index"]


def _book_requests():
    out = []
    for fmt in ("digital", "all", "physical"):
        for sort in _SORTS:
            for direction in ("asc", "desc"):
                out.append(("/api/books", {"format_filter": fmt, "sort_by": sort, "sort_dir": direction,
                                           "page_size": 100}))
        for rf in ("read", "reading", "unread"):
            out.append(("/api/books", {"format_filter": fmt, "read_filter": rf, "page_size": 100}))
        out.append(("/api/books", {"format_filter": fmt, "search": "dune", "page_size": 100}))
        out.append(("/api/books", {"format_filter": fmt, "search": "tolkien", "page_size": 100}))
        out.append(("/api/books", {"format_filter": fmt, "collapse_series": "true", "page_size": 100}))
        out.append(("/api/books", {"format_filter": fmt, "collapse_series": "true", "sort_by": "added",
                                   "sort_dir": "desc", "read_filter": "unread", "page_size": 100}))
        # Filters only Calibre books can match: these leave the merged list.
        out.append(("/api/books", {"format_filter": fmt, "author_id": 1, "sort_by": "pubdate", "page_size": 100}))
        out.append(("/api/books", {"format_filter": fmt, "series_id": 1, "sort_by": "series_index", "page_size": 100}))
        out.append(("/api/books", {"format_filter": fmt, "tag_id": 4, "page_size": 100}))
        out.append(("/api/books", {"format_filter": fmt, "tag_id": 1, "read_filter": "read",
                                   "sort_by": "date_read", "sort_dir": "desc", "page_size": 100}))
        out.append(("/api/books", {"format_filter": fmt, "custom_filter": "mood:Epic", "page_size": 100}))
        out.append(("/api/books", {"format_filter": fmt, "custom_filter": "read:true", "page_size": 100}))
        for direction in ("asc", "desc"):
            out.append(("/api/books", {"format_filter": fmt, "sort_by": "custom:pages", "sort_dir": direction,
                                       "page_size": 100}))
            out.append(("/api/books", {"format_filter": fmt, "sort_by": "custom:mood", "sort_dir": direction,
                                       "page_size": 100}))
        out.append(("/api/books", {"format_filter": fmt, "sort_by": "nonsense", "page_size": 100}))
        # Paging: every page of a small page size, so an unstable order shows.
        for page in (1, 2, 3, 4, 5):
            out.append(("/api/books", {"format_filter": fmt, "sort_by": "added", "sort_dir": "desc",
                                       "page": page, "page_size": 3}))
    return out


REQUESTS = (
    _book_requests()
    + [(f"/api/books/{i}", {}) for i in (1, 3, 4, 5, 6, 8, 99)]
    + [("/api/native/books", {}), ("/api/native/books", {"search": "alpha"}),
       ("/api/native/books", {"format": "digital"})]
    + [(f"/api/native/books/{i}", {}) for i in (1, 2, 3, 4, 99)]
    + [("/api/shelves", {})]
    + [(f"/api/shelves/{i}/books", {}) for i in range(1, 10)]
    + [("/api/reading/current", {}), ("/api/reading/book/7", {}), ("/api/reading/book/2", {}),
       ("/api/reading/history/calibre/1", {}), ("/api/reading/history/native/1", {}),
       ("/api/reading/1", {})]
    + [("/api/sync", {}), ("/api/sync", {"since": "2024-01-01T00:00:00Z"}), ("/api/sync/ids", {})]
    + [("/api/authors", {}), ("/api/authors/1", {}), ("/api/series", {}), ("/api/series/1", {}),
       ("/api/tags", {}), ("/api/publishers", {})]
    + [("/api/lending", {"active_only": "false"}), ("/api/lending", {}), ("/api/lending/overdue", {})]
    + [("/api/wishlist", {}), ("/api/wishlist/contains", {"book_id": 5}),
       ("/api/wishlist/contains", {"book_id": 6})]
    + [("/api/views", {}), ("/api/counts", {}), ("/api/health", {})]
    + [("/api/stats/goal", {"year": 2024}), ("/api/stats/year", {"year": 2024}),
       ("/api/stats/year", {"year": 2021})]
    + [("/api/goodreads/ownership/1", {}), ("/api/goodreads/ownership/2", {}),
       ("/api/goodreads/ratings/1", {}), ("/api/goodreads/ratings/1", {"book_source": "native"})]
    + [("/opds", {}), ("/opds/books", {}), ("/opds/books", {"page": 2, "page_size": 3}),
       ("/opds/series", {}), ("/opds/series/1", {}), ("/opds/authors", {}), ("/opds/authors/1", {}),
       ("/opds/shelves", {}), ("/opds/wishlist", {})]
    + [(f"/opds/shelves/{i}", {}) for i in range(1, 10)]
    + [("/api/calibre/read-status/1", {}), ("/api/calibre/read-status/4", {}),
       ("/api/calibre/read-status/7", {}), ("/api/calibre/reading-map", {}),
       ("/api/calibre/custom-columns", {}), ("/api/calibre/pending", {}),
       ("/api/calibre/pending/count", {}), ("/api/calibre/missing", {"field": "description"})]
)

POSTS = [
    ("/api/shelves/preview", {"smart_rules": {"type": "min_rating", "rating": 3}}),
    ("/api/shelves/preview", {"smart_rules": {"type": "query", "match": "all", "conditions": [
        {"field": "tag", "op": "is", "value": "Kids"}]}}),
    ("/api/shelves/preview", {"smart_rules": {"type": "query", "match": "any", "conditions": [
        {"field": "series", "op": "contains", "value": "Dune"},
        {"field": "publisher", "op": "is", "value": "Allen & Unwin"},
        {"field": "pubdate", "op": "before", "value": "1940-01-01"}]}}),
    ("/api/shelves/preview", {"smart_rules": {"type": "most_recent", "limit": 3}}),
]

# Values that depend on when or where the test ran, not on the code.
_VOLATILE = {"version", "calibre_db", "is_overdue", "until"}


def _scrub(v):
    if isinstance(v, dict):
        return {k: ("<volatile>" if k in _VOLATILE else _scrub(x)) for k, x in v.items()}
    if isinstance(v, list):
        return [_scrub(x) for x in v]
    return v


def _label(who, method, path, payload):
    return f"{who} {method} {path} {json.dumps(payload, sort_keys=True, ensure_ascii=False)}"


def _capture(client, as_user):
    from tests.conftest import ADMIN, MEMBER
    out = {}
    for who, user in (("admin", ADMIN), ("member", MEMBER)):
        as_user(user)
        for path, params in REQUESTS:
            r = client.get(path, params=params)
            out[_label(who, "GET", path, params)] = _body(r)
        for path, body in POSTS:
            r = client.post(path, json=body)
            out[_label(who, "POST", path, body)] = _body(r)
    return out


def _body(r):
    try:
        data = _scrub(r.json())
    except Exception:
        # OPDS (Atom XML): feed-level <updated> is the time of the request.
        # (Book entries carry Calibre's own "YYYY-MM-DD HH:MM:SS" and are kept.)
        data = re.sub(r"<updated>\d{4}-\d\d-\d\dT[^<]*</updated>", "<updated/>", r.text)
    return {"status": r.status_code, "body": data}


def test_api_payloads_match_the_golden_file(seeded, client, as_user):
    got = _capture(client, as_user)
    if os.getenv("UPDATE_GOLDEN"):
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
        pytest.skip("golden file rewritten")
    want = json.loads(GOLDEN.read_text())
    assert sorted(got) == sorted(want), "the request list changed: regenerate the golden file"
    wrong = [k for k in want if got[k] != want[k]]
    if wrong:
        k = wrong[0]
        pytest.fail(f"{len(wrong)} response(s) differ from tests/golden/api.json. First: {k}\n"
                    f"--- expected\n{json.dumps(want[k], indent=1, ensure_ascii=False)[:3000]}\n"
                    f"--- got\n{json.dumps(got[k], indent=1, ensure_ascii=False)[:3000]}")


def test_no_seeded_request_is_a_server_error(seeded, client, as_user):
    """A snapshot of a 500 would pin a bug. Every seeded request must answer."""
    got = _capture(client, as_user)
    bad = {k: v for k, v in got.items() if v["status"] >= 500}
    assert not bad, json.dumps(bad, indent=1, ensure_ascii=False)[:4000]
