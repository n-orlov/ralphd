"""D.4 (Decision 9): listings are bounded pages with an opaque, stable cursor.

A real SQLite catalogue is seeded with 5,000 runs (and jobs, assignments and events); the listings are
walked page by page. The seed is logged and replays from ``RALPHD_DIST_PAGINATION_SEED``. No assertion
reads a clock.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import sqlite3

import pytest

from ralphd.dist.store import catalogue as store
from ralphd.dist.store.listing import (
    BAD_CURSOR,
    BAD_LIMIT,
    LISTINGS,
    MAX_PAGE,
    RUN_REQUIRED,
    ListingRefused,
    Page,
    list_page,
)

pytestmark = pytest.mark.component

RUNS = 5000
SEED = int(os.environ.get("RALPHD_DIST_PAGINATION_SEED", "20260421"))
DIGEST = hashlib.sha256(b"{}").hexdigest()
ASSIGNED = 400  # runs 0..399 hold an assignment (epoch 1)
EVENT_RUNS = 3
EVENTS_PER_RUN = 150


def _insert_run(conn: sqlite3.Connection, n: int, generation: int) -> None:
    conn.execute(
        "INSERT INTO jobs (job_id, payload, payload_sha256, node, run_id, submitted_generation)"
        " VALUES (?, ?, ?, NULL, ?, ?)",
        (f"job-{n:05d}", b"{}", DIGEST, f"run-{n:05d}", generation),
    )
    conn.execute(
        "INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES (?, ?, NULL, NULL, ?)",
        (f"run-{n:05d}", f"job-{n:05d}", generation),
    )


@pytest.fixture
def seeded(tmp_path, capsys):
    print(f"pagination seed {SEED} (replay with RALPHD_DIST_PAGINATION_SEED={SEED})")
    rng = random.Random(SEED)
    path = tmp_path / "catalogue.db"
    path.touch()
    conn = store.create_catalogue(path, "cat-0001")
    # Many runs share a generation (ties) and the insert order is shuffled: the key, not the order the
    # rows were written in, decides the listing.
    order = list(range(RUNS))
    rng.shuffle(order)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO nodes (name, installation, registered_generation) VALUES ('node-a', 'inst-a', 1)"
    )
    for n in order:
        _insert_run(conn, n, 1 + n // 7)
    for n in range(ASSIGNED):
        conn.execute(
            "INSERT INTO assignments (assignment_id, run_id, job_id, epoch, node, installation, catalogue_id,"
            " issue_generation, payload, payload_sha256, delivery)"
            " VALUES (?, ?, ?, 1, 'node-a', 'inst-a', 'cat-0001', ?, ?, ?, 'sent')",
            (f"asg-{n:05d}", f"run-{n:05d}", f"job-{n:05d}", 1 + n // 3, b"{}", DIGEST),
        )
    for r in range(EVENT_RUNS):
        for seq in range(1, EVENTS_PER_RUN + 1):
            conn.execute(
                "INSERT INTO events (run_id, epoch, seq, content) VALUES (?, 1, ?, ?)",
                (f"run-{r:05d}", seq, f"e{seq}"),
            )
    conn.execute("COMMIT")
    yield conn
    conn.close()


def _walk(conn, kind, *, limit=None, run_id=None) -> list[Page]:
    pages: list[Page] = []
    cursor = None
    while True:
        page = list_page(conn, kind, limit=limit, cursor=cursor, run_id=run_id)
        pages.append(page)
        cursor = page.next_cursor
        if cursor is None:
            return pages


def _ids(pages: list[Page], column: str) -> list:
    return [item[column] for page in pages for item in page.items]


def test_every_run_is_listed_exactly_once_across_bounded_pages(seeded):
    pages = _walk(seeded, "runs")
    ids = _ids(pages, "run_id")
    assert sorted(ids) == [f"run-{n:05d}" for n in range(RUNS)]
    assert len(ids) == len(set(ids)) == RUNS
    assert max(len(p.items) for p in pages) <= MAX_PAGE
    assert len(pages) == RUNS // MAX_PAGE
    assert all(p.next_cursor is not None for p in pages[:-1]) and pages[-1].next_cursor is None


@pytest.mark.parametrize("limit", [7, 33, MAX_PAGE])
def test_a_smaller_limit_is_honoured_and_changes_no_membership(seeded, limit):
    pages = _walk(seeded, "runs", limit=limit)
    assert all(len(p.items) <= limit for p in pages)
    assert sorted(_ids(pages, "run_id")) == [f"run-{n:05d}" for n in range(RUNS)]


def test_a_limit_of_one_pages_one_row_at_a_time(seeded):
    cursor, seen = None, []
    for _ in range(30):
        page = list_page(seeded, "runs", limit=1, cursor=cursor)
        assert len(page.items) == 1
        seen.append(page.items[0]["run_id"])
        cursor = page.next_cursor
    assert seen == [f"run-{n:05d}" for n in range(30)]


def test_the_order_is_the_key_not_the_insert_order(seeded):
    rows = _ids(_walk(seeded, "runs"), "created_generation")
    assert rows == sorted(rows)
    ties = _ids(_walk(seeded, "runs"), "run_id")
    assert ties == sorted(ties, key=lambda r: (1 + int(r.split("-")[1]) // 7, r))


def test_the_cursor_is_stable_across_inserts_after_it(seeded):
    first = list_page(seeded, "runs", limit=50)
    cursor = first.next_cursor
    before = list_page(seeded, "runs", limit=50, cursor=cursor)
    again = list_page(seeded, "runs", limit=50, cursor=cursor)
    assert again == before and cursor == list_page(seeded, "runs", limit=50).next_cursor
    # Runs written after the cursor's position, in the last generation and later.
    seeded.execute("BEGIN IMMEDIATE")
    for n in range(RUNS, RUNS + 300):
        _insert_run(seeded, n, 1 + n // 7)
    seeded.execute("COMMIT")
    assert list_page(seeded, "runs", limit=50) == first
    assert list_page(seeded, "runs", limit=50, cursor=cursor) == before
    ids = _ids(_walk(seeded, "runs"), "run_id")
    assert sorted(ids) == [f"run-{n:05d}" for n in range(RUNS + 300)]
    assert len(ids) == len(set(ids))


def test_a_walk_in_progress_sees_rows_inserted_after_it_exactly_once(seeded):
    seen: list[str] = []
    cursor = None
    inserted = False
    while True:
        page = list_page(seeded, "runs", cursor=cursor)
        seen.extend(item["run_id"] for item in page.items)
        if not inserted:
            inserted = True
            seeded.execute("BEGIN IMMEDIATE")
            for n in range(RUNS, RUNS + 20):
                _insert_run(seeded, n, 10_000 + n)
            seeded.execute("COMMIT")
        cursor = page.next_cursor
        if cursor is None:
            break
    assert len(seen) == len(set(seen)) == RUNS + 20


def test_the_cursor_is_opaque_and_names_the_next_row(seeded):
    cursor = list_page(seeded, "runs", limit=10).next_cursor
    assert isinstance(cursor, str) and "run-" not in cursor and cursor.isascii()
    assert list_page(seeded, "runs", limit=10, cursor=cursor).items[0]["run_id"] == "run-00010"


def test_jobs_assignments_and_events_listings_are_bounded_and_complete(seeded):
    jobs = _walk(seeded, "jobs")
    assert sorted(_ids(jobs, "job_id")) == [f"job-{n:05d}" for n in range(RUNS)]
    assert max(len(p.items) for p in jobs) <= MAX_PAGE
    assignments = _walk(seeded, "assignments", limit=64)
    assert sorted(_ids(assignments, "assignment_id")) == [f"asg-{n:05d}" for n in range(ASSIGNED)]
    assert max(len(p.items) for p in assignments) <= 64
    for r in range(EVENT_RUNS):
        events = _walk(seeded, "events", run_id=f"run-{r:05d}")
        assert _ids(events, "seq") == list(range(1, EVENTS_PER_RUN + 1))
        assert max(len(p.items) for p in events) <= MAX_PAGE
        assert set(_ids(events, "run_id")) == {f"run-{r:05d}"}


def test_jobs_and_assignments_narrowed_to_one_run_hold_only_that_run(seeded):
    assert _ids(_walk(seeded, "jobs", run_id="run-00007"), "job_id") == ["job-00007"]
    assert _ids(_walk(seeded, "assignments", run_id="run-00007"), "assignment_id") == ["asg-00007"]


def test_events_for_one_run_are_in_order_and_stable_across_later_events_and_epochs(seeded):
    page = list_page(seeded, "events", limit=40, run_id="run-00001")
    assert [i["seq"] for i in page.items] == list(range(1, 41))
    cursor = page.next_cursor
    before = list_page(seeded, "events", limit=40, cursor=cursor, run_id="run-00001")
    seeded.execute("BEGIN IMMEDIATE")
    for epoch, seqs in ((1, range(EVENTS_PER_RUN + 1, EVENTS_PER_RUN + 31)), (2, range(1, 21))):
        for seq in seqs:
            seeded.execute(
                "INSERT INTO events (run_id, epoch, seq, content) VALUES ('run-00001', ?, ?, 'late')", (epoch, seq)
            )
    seeded.execute("COMMIT")
    assert list_page(seeded, "events", limit=40, cursor=cursor, run_id="run-00001") == before
    walked = [(i["epoch"], i["seq"]) for p in _walk(seeded, "events", run_id="run-00001") for i in p.items]
    assert walked == [(1, s) for s in range(1, EVENTS_PER_RUN + 31)] + [(2, s) for s in range(1, 21)]


def test_events_without_a_run_are_refused(seeded):
    with pytest.raises(ListingRefused) as err:
        list_page(seeded, "events")
    assert err.value.reason == RUN_REQUIRED


def test_a_cursor_names_the_same_position_after_the_catalogue_is_reopened(seeded, tmp_path):
    cursor = list_page(seeded, "runs", limit=25).next_cursor
    before = list_page(seeded, "runs", limit=25, cursor=cursor)
    seeded.close()
    reopened = store.open_connection(tmp_path / "catalogue.db")
    try:
        assert list_page(reopened, "runs", limit=25, cursor=cursor) == before
    finally:
        reopened.close()


def test_a_listing_does_not_change_the_catalogue(seeded):
    def state():
        return seeded.execute("SELECT generation FROM catalogue_meta").fetchall(), seeded.total_changes

    before = state()
    for kind, listing in LISTINGS.items():
        _walk(seeded, kind, run_id="run-00000" if listing.run_required else None)
    assert state() == before


@pytest.mark.parametrize("limit", [0, -1, MAX_PAGE + 1, "10", 2.0, True, [1]])
def test_a_limit_outside_the_bound_is_refused(seeded, limit):
    with pytest.raises(ListingRefused) as err:
        list_page(seeded, "runs", limit=limit)  # type: ignore[arg-type]
    assert err.value.reason == BAD_LIMIT


def _token(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _forge(kind="runs", after=(1, "x"), run=None, v=1, extra=None):
    body = {"v": v, "kind": kind, "after": list(after), "run": run}
    body.update(extra or {})
    return _token(json.dumps(body))


@pytest.mark.parametrize(
    "token",
    [
        "",
        "not a cursor",
        "!!!!",
        "e30",  # {}
        _forge(after=(1,)),  # wrong key length
        _forge(after=("1", "x")),  # a string where the generation is a number
        _forge(after=(1.5, "x")),
        _forge(after=(True, "x")),
        _forge(after=(2**64, "x")),  # beyond what SQLite can bind
        _forge(after=(1, 7)),  # a number where the id is a string
        _forge(after=(1, "\ud800")),  # a lone surrogate SQLite cannot bind
        _token("[" * 100_000),  # nesting too deep
        _forge(kind="jobs"),  # another listing's cursor
        _forge(v=2),
        _forge(run="run-00001"),  # bound to a run filter this request does not carry
        _forge(extra={"more": 1}),
        42,
    ],
)
def test_a_token_that_is_not_this_listings_cursor_is_refused(seeded, token):
    with pytest.raises(ListingRefused) as err:
        list_page(seeded, "runs", cursor=token)  # type: ignore[arg-type]
    assert err.value.reason == BAD_CURSOR


def test_a_cursor_of_one_run_filter_is_refused_for_another(seeded):
    cursor = list_page(seeded, "events", limit=10, run_id="run-00000").next_cursor
    with pytest.raises(ListingRefused) as err:
        list_page(seeded, "events", cursor=cursor, run_id="run-00001")
    assert err.value.reason == BAD_CURSOR


def test_an_empty_listing_is_one_empty_page_without_a_cursor(tmp_path):
    path = tmp_path / "catalogue.db"
    path.touch()
    conn = store.create_catalogue(path, "cat-0001")
    try:
        for kind in LISTINGS:
            run = "run-00000" if LISTINGS[kind].run_required else None
            assert list_page(conn, kind, run_id=run) == Page((), None)
    finally:
        conn.close()
