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


# ---- new collections
LOOSE = [21, 22, 23]
COOKING = ("Cooking", "Cookbooks.", LOOSE)


@pytest.fixture()
def n(w):
    """A library with three rated cookbooks in no collection."""
    for i in LOOSE:
        w.kav.books[i] = {"name": f"Cookbook {i}", "author": "F", "rating": 3}
        w.claude.collections[i] = ([], "no fit")
    w.claude.new = [COOKING]
    return w


def proposed(w):
    return {p["title"]: [b["id"] for b in p["books"]] for p in w.state()[0]["collections_proposed"]}


def new_requests(w):
    return [r for r in w.claude.requests
            if "collections" in r["output_config"]["format"]["schema"]["properties"]]


def create(w, suggested="Cooking", **kw):
    return w.client.post("/api/collections/create",
                         json={"suggested": suggested, "title": suggested, "summary": "Cookbooks.", "ids": LOOSE, **kw})


def test_new_collection_is_suggested_not_created(n):
    n.scan()
    assert proposed(n) == {"Cooking": LOOSE} and n.kav.log == []
    assert "age_rater_collections_proposed 1" in n.client.get("/metrics").get_data(as_text=True)
    asked = new_requests(n)[0]["messages"][0]["content"]
    assert '"series_id": 3,' not in asked                 # has a suggestion waiting
    assert '"series_id": 1,' not in asked and '"series_id": 10,' not in asked   # unrated; already placed


def test_claude_is_asked_again_only_when_the_loose_books_change(n):
    n.scan()
    n.scan()
    assert len(new_requests(n)) == 1 and proposed(n) == {"Cooking": LOOSE}
    n.kav.books[24] = {"name": "Cookbook 24", "author": "F", "rating": 3}
    n.claude.collections[24] = ([], "no fit")
    n.scan()
    assert len(new_requests(n)) == 2


def test_create_uses_the_users_name_description_and_books(n):
    n.scan()
    r = create(n, title="  Food   & Drink ", summary=" Recipes. ", ids=[21, 23, 999]).get_json()
    assert r == {"ok": True, "title": "Food & Drink", "books": 2, "warning": ""}
    made = list(n.kav.cols.values())[-1]
    assert (made["title"], made["summary"], made["ids"], made["promoted"]) == ("Food & Drink", "Recipes.", [21, 23], True)
    assert proposed(n) == {} and n.picks(21) == {made["id"]: "added"} and n.picks(22) == {}


def test_creating_twice_makes_one(n):
    n.scan()
    assert create(n).status_code == 200 and create(n).status_code == 400
    assert [x[0] for x in n.kav.log] == ["create"]


@pytest.mark.parametrize("change,error", [
    ({"title": "kids  BOOKS"}, "already a collection"), ({"title": "  "}, "name"), ({"title": "x" * 61}, "60"),
    ({"ids": []}, "at least one"), ({"ids": [10]}, "at least one")])
def test_create_refuses(n, change, error):
    n.scan()
    r = create(n, **change)
    assert r.status_code == 400 and error in r.get_json()["error"]
    assert n.kav.log == [] and proposed(n) == {"Cooking": LOOSE}


def test_create_refuses_a_book_that_lost_its_rating(n):
    n.scan()
    n.kav.books[22]["rating"] = 0
    assert "Cookbook 22 has no age rating" in create(n).get_json()["error"] and n.kav.log == []


def test_failed_create_can_be_retried(n):
    n.scan()
    n.kav.fail_collections = True
    assert create(n).status_code == 502 and proposed(n) == {"Cooking": LOOSE}
    n.kav.fail_collections = False
    assert create(n).status_code == 200


def test_dismissed_is_not_suggested_again(n):
    n.scan()
    n.post("/api/collections/dismiss-new", suggested="Cooking")
    assert proposed(n) == {}
    n.kav.books[24] = {"name": "Cookbook 24", "author": "F", "rating": 3}
    n.claude.collections[24] = ([], "no fit")
    n.claude.new = [("COOKING", "x", LOOSE + [24]), ("Recipes", "same books, new name", LOOSE)]
    n.scan()
    assert proposed(n) == {} and '["Cooking"]' in new_requests(n)[-1]["messages"][0]["content"]


def test_poor_suggestions_are_ignored(n):
    n.claude.new = [("Too Few", "x", [21, 22]), ("Padded", "x", [21, 21, 22, 999]), ("comedy", "x", LOOSE),
                    ("", "x", LOOSE), COOKING, ("cooking", "twice", LOOSE)]
    n.scan()
    assert proposed(n) == {"Cooking": LOOSE}


def test_suggestion_goes_when_its_books_find_a_home(n):
    n.scan()
    n.kav.cols[COMEDY]["ids"].append(21)
    n.scan()
    assert proposed(n) == {}


def test_too_few_loose_books_means_no_request(n):
    del n.kav.books[21]
    n.scan()
    assert new_requests(n) == [] and proposed(n) == {}


def test_failed_request_is_tried_again_next_scan(n):
    n.claude.new = [("broken",)]
    n.scan()
    assert n.state()[0]["collections_error"] and n.picks(3) == {KIDS: "suggested"}
    n.claude.new = [COOKING]
    n.scan()
    assert proposed(n) == {"Cooking": LOOSE} and n.state()[0]["collections_error"] == ""


@pytest.mark.parametrize("update_fails", [False, True])
def test_create_collection_requests(w, update_fails):
    sent, old = [], {"id": 1, "title": "Comedy", "promoted": False}
    made = {"id": 9, "title": "Cooking", "promoted": False, "coverImageLocked": False}

    class Reply:
        def __init__(self, data=None, bad=False):
            self.data, self.bad = data, bad

        def json(self):
            return self.data

        def raise_for_status(self):
            if self.bad:
                raise RuntimeError("500")

    class Session:
        def get(self, url, params, timeout):
            return Reply([old, made] if sent else [old])

        def post(self, url, json, timeout):
            sent.append((url.rsplit("/", 1)[1], json))
            return Reply(bad=update_fails and url.endswith("/update"))
    k = w.core.Kavita("http://your-server", "key")
    k.session = Session()
    r = k.create_collection("Cooking", "Cookbooks.", [7])
    assert sent == [("update-for-series", {"collectionTagId": 0, "collectionTagTitle": "Cooking", "seriesIds": [7]}),
                    ("update", {**made, "summary": "Cookbooks.", "promoted": True})]
    assert r["id"] == 9 and bool(r["warning"]) == update_fails
