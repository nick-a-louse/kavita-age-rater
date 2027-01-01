"""Collection suggestions: scanning, the kids' visibility checks and committing.
Uses the pretend Kavita and Claude from scripts/demo.py."""
import importlib
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from demo import FakeClaude, FakeKavita, user  # noqa: E402

KIDS, COMEDY = 1, 2
TEEN, MATURE, TEN_PLUS = 8, 10, 5


class World:
    def __init__(self, monkeypatch):
        import age_rater
        import app
        import book_collections
        import db
        importlib.reload(app)
        self.core, self.db, self.bc, self.app = age_rater, db, book_collections, app
        self.kav = FakeKavita(
            books={1: ("New Kids Book", "A", 0), 2: ("New Adult Book", "B", 0), 3: ("Rated, Loose", "C", TEN_PLUS),
                   10: ("Kids One", "D", 3), 11: ("Kids Two", "D", TEN_PLUS), 12: ("Funny One", "E", MATURE)},
            collections={KIDS: ("Kids Books", "For children", [10, 11]), COMEDY: ("Comedy", "", [12])},
            users=[user("Parent"), user("Robin", TEN_PLUS), user("Ash", TEN_PLUS)])
        self.claude = FakeClaude(
            ratings={1: ("Everyone 10+", 0.9, "ok"), 2: ("Mature 17+", 0.9, "adult")},
            collections={1: ([KIDS], "for kids"), 2: ([KIDS, COMEDY], "funny"), 3: ([KIDS], "for kids")})
        monkeypatch.setattr(age_rater, "kavita_from_env", lambda: self.kav)
        monkeypatch.setattr(age_rater, "anthropic_from_env", lambda: self.claude)
        db.init()
        self.client = app.app.test_client()

    def scan(self):
        self.app._run_scan()
        assert self.app._scan_state["last_error"] is None

    def post(self, url, **body):
        r = self.client.post(url, json=body)
        return r.get_json()

    def state(self, status="all"):
        s = self.client.get(f"/api/state?status={status}").get_json()
        return s, {r["series_id"]: r for r in s["series"]}

    def picks(self, sid):
        return {p["collection_id"]: p["state"] for p in self.db.picks(sid)}


@pytest.fixture()
def w(tmp_path, monkeypatch):
    monkeypatch.setenv("AGE_RATER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COLLECTIONS", raising=False)
    monkeypatch.delenv("COLLECTIONS_MODEL", raising=False)
    return World(monkeypatch)


# ---- scanning
def test_scan_suggests_but_writes_nothing(w):
    w.scan()
    assert w.kav.log == []
    _, rows = w.state()
    assert [p["title"] for p in rows[1]["picks"]] == ["Kids Books"]
    assert [p["title"] for p in rows[2]["picks"]] == ["Comedy", "Kids Books"]


def test_first_scan_leaves_sorted_books_alone(w):
    w.scan()
    asked = w.claude.requests[-1]["messages"][0]["content"]
    assert '"series_id": 3' in asked                      # rated, but in no collection
    assert '"series_id": 10' not in asked and '"series_id": 12' not in asked
    s, rows = w.state("collections")
    assert list(rows) == [3] and s["counts"]["collections"] == 1


def test_each_book_is_asked_about_once(w):
    w.scan()
    n = len(w.claude.requests)
    w.scan()
    assert len(w.claude.requests) == n


def test_book_missing_from_the_answer_is_asked_again(w):
    answer = w.claude.collections.pop(3)
    w.scan()
    assert 3 not in w.db.reviewed_ids()
    w.claude.collections[3] = answer
    w.scan()
    assert w.picks(3) == {KIDS: "suggested"}


def test_invented_collection_ids_are_ignored(w):
    w.claude.collections[3] = ([KIDS, 999], "x")
    w.scan()
    assert w.picks(3) == {KIDS: "suggested"}


def test_suggestion_failure_keeps_ratings_and_recovers(w):
    good = w.kav.users
    w.kav.users = lambda: 1 / 0
    w.scan()
    assert w.state()[0]["last_scan_ok"] and "zero" in w.state()[0]["collections_error"]
    assert w.db.get(1)["proposed_rating"] == "Everyone 10+"
    assert "age_rater_collections_last_ok 0" in w.client.get("/metrics").get_data(as_text=True)
    w.kav.users = good
    w.scan()
    assert w.state()[0]["collections_error"] == ""


# ---- committing
def test_commit_saves_rating_before_collections(w):
    w.scan()
    r = w.post("/api/commit", ids=[1])
    assert r["committed"] == 1 and r["collections"]["added"] == 1
    assert w.kav.log == [("rating", 1, TEN_PLUS), ("collection", KIDS, [1])]
    assert w.picks(1) == {KIDS: "added"}


def test_blocked_when_it_would_hide_the_collection(w):
    w.scan()
    r = w.post("/api/commit", ids=[2])
    assert r["committed"] == 1 and r["collections"]["added"] == 1 and r["collections"]["blocked"] == 1
    assert 2 not in w.kav.cols[KIDS]["ids"] and 2 in w.kav.cols[COMEDY]["ids"]
    _, rows = w.state("collections")                      # still there to decide on
    note = {p["title"]: p["note"] for p in rows[2]["picks"]}["Kids Books"]
    assert note == "Would hide Kids Books from Robin and Ash"


def test_the_users_own_rating_is_what_counts(w):
    w.scan()
    w.post("/api/override", series_id=1, override="Teen")
    r = w.post("/api/commit", ids=[1])
    assert r["collections"]["blocked"] == 1 and 1 not in w.kav.cols[KIDS]["ids"]


def test_add_anyway_adds_only_that_one(w):
    w.scan()
    w.kav.fail_collections = True
    w.post("/api/commit", ids=[2])
    w.kav.fail_collections = False
    assert w.picks(2) == {KIDS: "blocked", COMEDY: "failed"}
    r = w.post("/api/collections/commit", ids=[2], force_collection_id=KIDS)
    assert r["added"] == 1 and w.picks(2) == {KIDS: "added", COMEDY: "failed"}
    w.scan()
    assert w.state()[0]["collections_hidden"] == []       # chosen on purpose: no alert


def test_add_anyway_is_one_book_at_a_time(w):
    w.scan()
    assert w.client.post("/api/collections/commit", json={"ids": [1, 2], "force_collection_id": KIDS}).status_code == 400
    assert w.client.post("/api/collections/commit", json={"all_pending": True, "force_collection_id": KIDS}).status_code == 400
    assert w.kav.log == []


def test_collection_failure_keeps_the_rating_and_can_be_retried(w):
    w.scan()
    w.kav.fail_collections = True
    r = w.post("/api/commit", ids=[1])
    assert r["committed"] == 1 and r["collections"]["failed"] == 1
    assert w.kav.books[1]["rating"] == TEN_PLUS and w.db.get(1)["status"] == "committed"
    w.kav.fail_collections = False
    assert w.post("/api/collections/commit", all_pending=True)["added"] == 2    # books 1 and 3
    assert w.picks(1) == {KIDS: "added"}


def test_kavita_users_unreadable_means_nothing_is_added(w):
    w.scan()
    w.kav.users = lambda: 1 / 0
    r = w.post("/api/commit", ids=[1])
    assert r["committed"] == 1 and r["collections"]["failed"] == 1 and 1 not in w.kav.cols[KIDS]["ids"]
    assert w.picks(1) == {KIDS: "suggested"}


def test_committing_twice_or_already_in_kavita_is_fine(w):
    w.scan()
    w.kav.cols[KIDS]["ids"].append(3)                     # added by hand in the meantime
    assert w.post("/api/collections/commit", ids=[3])["failed"] == 0
    assert w.post("/api/collections/commit", ids=[3]) == {"ok": True, "added": 0, "blocked": 0, "failed": 0, "detail": []}
    assert w.kav.log == [] and w.picks(3) == {KIDS: "added"}


def test_collections_view_never_writes_a_rating(w):
    w.scan()
    w.post("/api/override", series_id=3, override="Mature 17+")
    w.post("/api/collections/commit", all_pending=True)
    assert w.kav.log == [("collection", KIDS, [3])]


def test_unrated_book_is_not_added(w):
    w.scan()
    r = w.post("/api/collections/commit", ids=[1])
    assert r["failed"] == 1 and "age rating first" in r["detail"][0]["msg"] and w.kav.log == []
    w.claude.ratings[1] = ("Rating Pending", 0.1, "unsure")
    w.post("/api/override", series_id=1, override="Rating Pending")
    assert w.post("/api/commit", ids=[1])["skipped"] == 1 and w.kav.log == []


# ---- the user's choices
def test_choices_are_followed(w):
    w.scan()
    w.post("/api/collections/pick", series_id=1, collection_id=KIDS, title="Kids Books", on=False)
    w.post("/api/collections/pick", series_id=1, collection_id=COMEDY, title="Comedy", on=True)
    w.post("/api/commit", ids=[1])
    assert 1 not in w.kav.cols[KIDS]["ids"] and 1 in w.kav.cols[COMEDY]["ids"]


def test_removed_by_hand_in_kavita_stays_removed(w):
    w.scan()
    w.post("/api/collections/commit", ids=[3])
    w.kav.cols[KIDS]["ids"].remove(3)
    w.scan()
    w.post("/api/collections/commit", all_pending=True)
    assert 3 not in w.kav.cols[KIDS]["ids"] and list(w.state("collections")[1]) == []


def test_dont_add_leaves_the_rating_alone(w):
    w.scan()
    w.post("/api/collections/skip", ids=[3])
    assert w.db.get(3)["status"] == "committed" and w.picks(3) == {KIDS: "removed"}
    assert list(w.state("collections")[1]) == []


def test_collection_deleted_in_kavita(w):
    w.scan()
    del w.kav.cols[KIDS]
    assert w.post("/api/collections/commit", ids=[3])["failed"] == 0
    assert list(w.state("collections")[1]) == []


# ---- visibility
@pytest.mark.parametrize("ratings,new,unknowns,expected", [
    ([3, 5], 8, False, ["Kid"]),    # above the limit
    ([3, 5], 0, False, ["Kid"]),    # unrated
    ([3, 5], 0, True, []),          # unrated, but the account includes unknowns
    ([3, 5], 5, False, []),         # at the limit
    ([3, 10], 10, False, []),       # can't see it anyway
])
def test_would_hide_from(w, ratings, new, unknowns, expected):
    accounts = w.bc.restricted_accounts([user("Adult"), user("Kid", 5, unknowns)])
    assert w.bc.would_hide_from(ratings, new, accounts) == expected


def test_alert_when_a_collection_becomes_hidden_then_clears(w):
    w.scan()
    assert w.state()[0]["collections_hidden"] == []       # Comedy was never visible to the kids
    w.kav.cols[KIDS]["ids"].append(12)
    w.scan()
    w.scan()                                              # still hidden: still reported
    (a,) = w.state()[0]["collections_hidden"]
    assert a["title"] == "Kids Books" and a["accounts"] == ["Robin", "Ash"]
    assert a["books"] == [{"name": "Funny One", "rating": "Mature 17+"}]
    assert "age_rater_collections_hidden 1" in w.client.get("/metrics").get_data(as_text=True)
    w.kav.cols[KIDS]["ids"].remove(12)
    w.scan()
    assert w.state()[0]["collections_hidden"] == []


def test_dismissed_alert_stays_dismissed(w):
    w.scan()
    w.kav.cols[KIDS]["ids"].append(12)
    w.scan()
    w.post("/api/collections/dismiss-hidden", collection_id=KIDS)
    assert w.state()[0]["collections_hidden"] == []
    w.scan()
    assert w.state()[0]["collections_hidden"] == []


# ---- upgrade, switch-off, Kavita calls
def test_database_from_v1_1_1_still_opens(tmp_path, w):
    old = tmp_path / "old"
    old.mkdir()
    before_collections = w.db.SCHEMA.split("CREATE TABLE IF NOT EXISTS collection_review")[0]
    con = sqlite3.connect(old / "agerater.db")
    con.executescript(before_collections)
    con.execute("INSERT INTO series(series_id,name,status,committed_rating) VALUES(3,'Rated, Loose','committed','Everyone 10+')")
    con.commit()
    con.close()
    import os
    os.environ["AGE_RATER_DATA_DIR"] = str(old)           # restored by the fixture's monkeypatch
    w.db.init()
    w.scan()
    assert w.db.get(3)["committed_rating"] == "Everyone 10+" and w.picks(3) == {KIDS: "suggested"}


def test_pruning_removes_a_deleted_books_choices(w):
    w.scan()
    del w.kav.books[3]
    w.scan()
    assert w.picks(3) == {} and 3 not in w.db.reviewed_ids()


def test_can_be_switched_off(w, monkeypatch):
    monkeypatch.setenv("COLLECTIONS", "false")
    w.scan()
    s, _ = w.state()
    assert s["collections_enabled"] is False and s["collections"] == [] and len(w.claude.requests) == 1
    assert "collections" not in w.client.get("/metrics").get_data(as_text=True)
    w.post("/api/commit", ids=[1])
    assert w.kav.log == [("rating", 1, TEN_PLUS)]


def test_add_to_collection_request(w):
    sent = []

    class Session:
        def post(self, url, json, timeout):
            sent.append((url, json))
            return type("R", (), {"raise_for_status": lambda self: None})()
    k = w.core.Kavita("http://your-server/", "key")
    k.session = Session()
    k.add_to_collection(4, "Comedy", [7])
    assert sent == [("http://your-server/api/Collection/update-for-series",
                     {"collectionTagId": 4, "collectionTagTitle": "Comedy", "seriesIds": [7]})]
    with pytest.raises(ValueError):
        k.add_to_collection(0, "Comedy", [7])             # 0 would create a new collection
