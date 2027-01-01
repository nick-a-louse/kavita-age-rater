"""Run the app with made-up books and a pretend Kavita and Claude: no keys, no network.

    python scripts/demo.py            then open http://localhost:8000

Everything works, including Commit; the data is thrown away when you stop it.
The tests use the same FakeKavita.
"""
import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent

RATINGS = ["Unknown", "Rating Pending", "Early Childhood", "Everyone", "G", "Everyone 10+", "PG",
           "Kids to Adults", "Teen", "MA15+", "Mature 17+", "M", "R18+", "Adults Only 18+", "X18+"]


class FakeKavita:
    """In-memory stand-in for age_rater.Kavita, with the behaviour the app relies on."""

    def __init__(self, books, collections, users):
        # books: {id: (title, author, rating)}; collections: {id: (title, summary, [book ids])}
        self.books = {i: {"name": n, "author": a, "rating": r} for i, (n, a, r) in books.items()}
        self.cols = {i: {"id": i, "title": t, "summary": s, "promoted": True, "ids": list(ids)}
                     for i, (t, s, ids) in collections.items()}
        self._users = users
        self.log = []                 # every write, in order
        self.fail_collections = False

    def age_rating_enum(self):
        return ({t.lower(): i for i, t in enumerate(RATINGS)}, dict(enumerate(RATINGS)))

    def all_series(self):
        return [{"id": i, "name": b["name"]} for i, b in self.books.items()]

    def series_metadata(self, sid):
        b = self.books[sid]
        return {"seriesId": sid, "ageRating": b["rating"], "writers": [{"name": b["author"]}],
                "genres": [], "summary": ""}

    def update_series_rating(self, metadata, value):
        self.books[metadata["seriesId"]]["rating"] = value
        self.log.append(("rating", metadata["seriesId"], value))

    def collections(self):
        return copy.deepcopy(list(self.cols.values()))

    def collection_series(self, cid):
        return [{"id": i, "name": self.books[i]["name"]} for i in self.cols[cid]["ids"] if i in self.books]

    def users(self):
        return copy.deepcopy(self._users)

    def add_to_collection(self, cid, title, ids):
        if self.fail_collections:
            raise RuntimeError("500 Server Error")
        if all(i in self.cols[cid]["ids"] for i in ids):
            raise RuntimeError("400 Bad Request")       # what Kavita does when nothing changes
        self.cols[cid]["ids"] += ids
        self.log.append(("collection", cid, ids))

    def create_collection(self, title, summary, ids):
        if self.fail_collections:
            raise RuntimeError("500 Server Error")
        cid = max(self.cols, default=0) + 1
        self.cols[cid] = {"id": cid, "title": title, "summary": summary, "promoted": True, "ids": list(ids)}
        self.log.append(("create", title, ids))
        return {"id": cid, "warning": ""}


class FakeClaude:
    """Answers the three kinds of request from fixed tables."""

    def __init__(self, ratings, collections, new=()):
        # ratings: {id: (rating, confidence, reason)}; collections: {id: ([collection ids], reason)};
        # new: [(name, description, [book ids])]
        self.ratings, self.collections, self.new, self.requests = ratings, collections, list(new), []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.requests.append(kw)
        props = kw["output_config"]["format"]["schema"]["properties"]
        ids = [json.loads(line)["series_id"] for line in kw["messages"][0]["content"].splitlines()
               if line.startswith('{"series_id"')]
        if "ratings" in props:
            out = {"ratings": [{"series_id": i, "rating": r[0], "confidence": r[1], "reasoning": r[2]}
                               for i in ids if (r := self.ratings.get(i))]}
        elif "collections" in props:
            out = {"collections": [{"name": n, "description": d, "series_ids": b} for n, d, b in self.new]}
        else:
            out = {"books": [{"series_id": i, "collection_ids": c[0], "reasoning": c[1]}
                             for i in ids if (c := self.collections.get(i))]}
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(out))])


def user(name, limit=-1, unknowns=False):
    return {"username": name, "ageRestriction": {"ageRating": limit, "includeUnknowns": unknowns}}


def demo():
    kavita = FakeKavita(
        books={
            1: ("Hollow Crown Saga, Book 3", "D. Varga", 0),
            2: ("The Glass Orchard", "E. Lindqvist", 0),
            3: ("Night Market Detectives", "L. Moreau", 0),
            4: ("Moonfall Academy", "R. Calloway", 0),
            5: ("Ironvale: The Long Winter", "J. Petrakis", 0),
            6: ("The Lantern Keepers", "M. Ashdown", 0),
            7: ("Pip and the Cloud Whale", "S. Okafor", 0),
            10: ("The Otter Who Kept Bees", "S. Okafor", 3),
            11: ("Captain Marmalade", "T. Finch", 5),
            12: ("Hollow Crown Saga, Book 1", "D. Varga", 8),
            13: ("A Short History of Puddles", "N. Abara", 10),
            14: ("The Accidental Landlord", "P. Quill", 10),
            15: ("Starling Station", "K. Ito", 8),
            20: ("The Reluctant Beekeeper", "P. Quill", 10),
            21: ("Comet Season", "K. Ito", 8),
            22: ("One Pan, Forty Suppers", "R. Adeyemi", 3),
            23: ("The Patient Loaf", "G. Marsh", 3),
            24: ("Pickles and Other Arguments", "R. Adeyemi", 3),
        },
        collections={
            1: ("Kids Books", "Books written for children", [10, 11]),
            2: ("Comedy", "Funny books for grown-ups", [13, 14]),
            3: ("Fantasy", "", [12]),
            4: ("Science Fiction", "", [15]),
            5: ("Crime & Mystery", "", [14]),
        },
        users=[user("Parent"), user("Robin", 5), user("Ash", 5)])
    claude = FakeClaude(
        ratings={
            1: ("Teen", 0.58, "Political fantasy; occasional swearing and a non-explicit implied relationship. Earlier books were rated Teen."),
            2: ("Mature 17+", 0.66, "Literary novel dealing with addiction and self-harm; adult themes rather than explicit scenes."),
            3: ("Everyone 10+", 0.72, "Mystery with a kidnapping plot and some menace; resolved safely, mild language."),
            4: ("Teen", 0.84, "Boarding-school fantasy with duels and some romance; one character death described without detail."),
            5: ("Mature 17+", 0.88, "War fiction with graphic battle scenes, strong language throughout and themes of torture."),
            6: ("Everyone 10+", 0.91, "Gentle adventure about siblings who look after a lighthouse; mild peril, no violence or strong language."),
            7: ("Everyone", 0.95, "Picture-book length story for young readers; no concerning content."),
        },
        collections={
            1: ([3], "Book 1 of the same series is in Fantasy."),
            2: ([], "Literary fiction; no collection is a clear fit."),
            3: ([1, 5], "A children's detective story."),
            4: ([1, 3], "School fantasy for younger readers."),
            5: ([3], "Epic war fantasy."),
            6: ([1], "An adventure written for children."),
            7: ([1], "A picture book."),
            20: ([2], "A comic novel by the author of The Accidental Landlord."),
            21: ([4], "Space adventure by the author of Starling Station."),
            22: ([], "A cookbook; there's no cooking collection."),
            23: ([], "A baking book; there's no cooking collection."),
            24: ([], "A book about preserving food; there's no cooking collection."),
        },
        new=[("Food & Cooking", "Cookbooks, and books about making and preserving food.", [22, 23, 24])])
    return kavita, claude


def main():
    sys.path.insert(0, str(ROOT))
    os.environ["AGE_RATER_DATA_DIR"] = tempfile.mkdtemp(prefix="age-rater-demo-")
    os.environ["AUTO_SCAN"] = "true"
    import age_rater
    import app
    import db
    kavita, claude = demo()
    age_rater.kavita_from_env = lambda: kavita
    age_rater.anthropic_from_env = lambda: claude
    db.init()
    app._run_scan()
    if "--hidden" in sys.argv:      # show the "collection has become hidden" alert
        kavita.cols[1]["ids"].append(13)
        app._run_scan()
    app.serve(app.app, host="127.0.0.1", port=int(os.environ.get("WEB_PORT", "8000")), threads=4)


if __name__ == "__main__":
    main()
