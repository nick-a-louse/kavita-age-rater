"""Collection suggestions: which Kavita collections does each new book belong in?

Suggestions are stored in SQLite (db.py), reviewed in the web UI and written to
Kavita only on commit. This module only ever adds books to collections that exist.

Kavita hides a whole collection from an age-restricted account if any book in it is
above the account's limit or unrated. So before adding a book, this checks whether
the addition would hide the collection from someone who can see it now.
"""
import json
import os

import db

BATCH_SIZE = 15
EXAMPLES = 8          # member titles shown to Claude for each collection
UNRATED_MAX = 1       # Unknown (0) and Rating Pending (1) don't count as a rating


def enabled() -> bool:
    return os.environ.get("COLLECTIONS", "true").strip().lower() not in ("0", "false", "no")


def model_from_env(default: str) -> str:
    return os.environ.get("COLLECTIONS_MODEL", "").strip() or default


# --------------------------------------------------------------------------- #
# Who can see what (same rule as Kavita's RestrictAgainstAgeRestriction)
# --------------------------------------------------------------------------- #
def restricted_accounts(users: list) -> list:
    """[{name, limit, unknowns}] for accounts with an age limit."""
    out = []
    for u in users:
        r = u.get("ageRestriction") or {}
        limit = r.get("ageRating", -1)
        if limit is not None and limit >= 0:
            out.append({"name": u.get("username", "?"), "limit": limit,
                        "unknowns": bool(r.get("includeUnknowns"))})
    return out


def book_visible(rating: int, account: dict) -> bool:
    return rating <= account["limit"] and (account["unknowns"] or rating > 0)


def would_hide_from(ratings, new_rating: int, accounts: list) -> list:
    """Names of accounts that can see a collection now but couldn't after adding a
    book rated new_rating. ratings: the ratings of the books already in it."""
    return [a["name"] for a in accounts
            if not book_visible(new_rating, a) and all(book_visible(r, a) for r in ratings)]


def _names(names: list) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# --------------------------------------------------------------------------- #
# Suggestions
# --------------------------------------------------------------------------- #
SUGGEST_SYSTEM = """You organise a family's ebook library into collections.

You will receive the library's collections (id, name, sometimes a description, and \
some books already in each) and a batch of books. For EACH book, list the ids of the \
existing collections it clearly belongs in.

- Follow a collection's description when it has one. Otherwise infer its purpose from \
its name and the books in it.
- A book can belong in several collections, or in none. Return an empty list rather \
than force a fit: a wrong addition is worse than a missing one.
- A collection for children only takes books written for children. Use the age rating, \
when given, as a guide to the audience.
- Use only collection ids from the list.

Return your answer using the provided JSON schema, with one entry for every book. \
`reasoning` is one short sentence."""

SUGGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "books": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "series_id": {"type": "integer"},
                    "collection_ids": {"type": "array", "items": {"type": "integer"}},
                    "reasoning": {"type": "string"},
                },
                "required": ["series_id", "collection_ids", "reasoning"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["books"],
    "additionalProperties": False,
}


def _examples(names: list) -> list:
    """A few titles spread evenly through the collection, the same ones every time."""
    names = sorted(names)
    if len(names) <= EXAMPLES:
        return names
    return [names[i * len(names) // EXAMPLES] for i in range(EXAMPLES)]


def suggest_batch(client, model: str, collections: list, books: list) -> dict:
    """{series_id: {"collection_ids": [...], "reasoning": str}} for the books Claude answered."""
    lines = ["Collections:"]
    for c in collections:
        lines.append(json.dumps({"id": c["id"], "name": c["title"], "description": c["summary"],
                                 "books": _examples(list(c["members"].values()))}, ensure_ascii=False))
    lines += ["", "Books to place:"]
    for b in books:
        lines.append(json.dumps({"series_id": b["series_id"], "title": b["name"],
                                 "author": b["authors"] or "(unknown)", "genres": b["genres"],
                                 "age_rating": b.get("rating_title", ""),
                                 "summary": b["summary"][:1200]}, ensure_ascii=False))
    resp = client.messages.create(
        model=model, max_tokens=4000, system=SUGGEST_SYSTEM,
        output_config={"format": {"type": "json_schema", "schema": SUGGEST_SCHEMA}},
        messages=[{"role": "user", "content": "\n".join(lines)}])
    text = next((b.text for b in resp.content if b.type == "text"), "{}")
    asked = {b["series_id"] for b in books}
    known = {c["id"] for c in collections}
    out = {}
    for row in json.loads(text).get("books", []):
        sid = int(row["series_id"])
        if sid in asked:
            ids = [int(i) for i in row["collection_ids"] if int(i) in known]
            out[sid] = {"collection_ids": list(dict.fromkeys(ids)), "reasoning": row["reasoning"].strip()}
    return out


def load_collections(kav) -> list:
    """Collections owned by this account, each with members {series_id: name}."""
    return [{"id": c["id"], "title": c["title"], "summary": (c.get("summary") or "").strip(),
             "promoted": bool(c.get("promoted")),
             "members": {s["id"]: s["name"] for s in kav.collection_series(c["id"])}}
            for c in kav.collections()]


def scan(kav, client, model: str, books: list, value_to_title: dict, log=print) -> dict:
    """Suggest collections for books not looked at before, then check that no collection
    has become hidden. books: every series from the rating scan, with its Kavita rating."""
    collections = load_collections(kav)
    placed = {sid for c in collections for sid in c["members"]}
    reviewed = db.reviewed_ids()
    todo = []
    for b in books:
        sid = b["series_id"]
        if sid in reviewed:
            continue
        if sid in placed:
            db.save_suggestions(sid, [], "")   # already sorted by hand: never ask about it
            continue
        row = db.get(sid) or {}
        todo.append({**b, "rating_title": row.get("committed_rating") or row.get("override_rating")
                     or row.get("proposed_rating") or ""})

    suggested = 0
    if collections:
        titles = {c["id"]: c["title"] for c in collections}
        for i in range(0, len(todo), BATCH_SIZE):
            chunk = todo[i:i + BATCH_SIZE]
            log(f"Suggesting collections {i + 1}-{i + len(chunk)} of {len(todo)}")
            # A book missing from the answer gets no row here, so the next scan asks again.
            for sid, r in suggest_batch(client, model, collections, chunk).items():
                db.save_suggestions(sid, [(cid, titles[cid]) for cid in r["collection_ids"]], r["reasoning"])
                suggested += 1

    hidden = check_visibility(collections, {b["series_id"]: b["kavita_current"] for b in books},
                              restricted_accounts(kav.users()), value_to_title)
    return {"suggested": suggested, "hidden": len(hidden)}


# --------------------------------------------------------------------------- #
# Has a collection become hidden from an account that could see it?
# --------------------------------------------------------------------------- #
def check_visibility(collections, ratings: dict, accounts, value_to_title) -> list:
    """Compare with what each restricted account could see before. Something that was
    visible stays on the list until it's visible again or the alert is dismissed."""
    expected = db.get_json("collections_expected", {})
    new_expected, alerts = {}, []
    for c in collections:
        if not c["promoted"] or not c["members"]:
            continue
        before = set(expected.get(str(c["id"]), []))
        keep, lost, culprits = [], [], {}
        for a in accounts:
            bad = [sid for sid in c["members"] if not book_visible(ratings.get(sid, 0), a)]
            if not bad:
                keep.append(a["name"])
            elif a["name"] in before:
                keep.append(a["name"])
                lost.append(a["name"])
                culprits.update({sid: ratings.get(sid, 0) for sid in bad})
        if keep:
            new_expected[str(c["id"])] = keep
        if lost:
            alerts.append({"collection_id": c["id"], "title": c["title"], "accounts": lost,
                           "books": [{"name": c["members"][sid],
                                      "rating": value_to_title.get(r, str(r)) if r else ""}
                                     for sid, r in culprits.items()]})
    db.set_json("collections_expected", new_expected)
    db.set_json("collections_hidden", alerts)
    return alerts


def dismiss_alert(collection_id: int) -> None:
    """The user is happy for this collection to be hidden: stop expecting it to be seen."""
    alerts = db.get_json("collections_hidden", [])
    lost = {n for a in alerts if a["collection_id"] == collection_id for n in a["accounts"]}
    _forget(collection_id, lost)
    db.set_json("collections_hidden", [a for a in alerts if a["collection_id"] != collection_id])


def _forget(collection_id: int, names) -> None:
    expected = db.get_json("collections_expected", {})
    left = [n for n in expected.get(str(collection_id), []) if n not in names]
    if left:
        expected[str(collection_id)] = left
    else:
        expected.pop(str(collection_id), None)
    db.set_json("collections_expected", expected)


# --------------------------------------------------------------------------- #
# Commit
# --------------------------------------------------------------------------- #
class Committer:
    """Adds reviewed books to their collections. Make one per request: it reads Kavita's
    current state once and keeps it up to date as it adds books."""

    def __init__(self, kav):
        self.kav = kav
        self.accounts = restricted_accounts(kav.users())
        self.titles = {c["id"]: c["title"] for c in kav.collections()}
        self._members, self._ratings = {}, {}

    def _rating(self, series_id: int) -> int:
        if series_id not in self._ratings:
            self._ratings[series_id] = self.kav.series_metadata(series_id).get("ageRating") or 0
        return self._ratings[series_id]

    def _in(self, collection_id: int) -> set:
        if collection_id not in self._members:
            self._members[collection_id] = {s["id"] for s in self.kav.collection_series(collection_id)}
        return self._members[collection_id]

    def _would_hide_from(self, collection_id: int, rating: int) -> list:
        # Only look up the members' ratings if this book could make a difference.
        at_risk = [a for a in self.accounts if not book_visible(rating, a)]
        for sid in self._in(collection_id):
            if not at_risk:
                break
            at_risk = [a for a in at_risk if book_visible(self._rating(sid), a)]
        return [a["name"] for a in at_risk]

    def commit(self, series_id: int, force: int | None = None) -> dict:
        """Add the book to its chosen collections. force: a collection id to add even if
        that hides it from someone. Returns {"added", "blocked", "failed"}."""
        res = {"added": 0, "blocked": 0, "failed": 0}
        self._ratings.pop(series_id, None)           # it may have just been committed
        rating = self._rating(series_id)
        if rating <= UNRATED_MAX:
            raise ValueError("commit an age rating first")
        for p in db.picks(series_id):
            cid, title = p["collection_id"], p["title"]
            if p["state"] not in ("suggested", "blocked", "failed") or (force is not None and cid != force):
                continue
            try:
                if cid not in self.titles:
                    db.set_pick(series_id, cid, title, "removed")   # deleted in Kavita since
                    continue
                if series_id not in self._in(cid):
                    names = self._would_hide_from(cid, rating)
                    if names and cid != force:
                        db.set_pick(series_id, cid, title, "blocked",
                                    f"Would hide {title} from {_names(names)}")
                        res["blocked"] += 1
                        continue
                    self.kav.add_to_collection(cid, title, [series_id])
                    self._in(cid).add(series_id)
                    if names:
                        _forget(cid, names)
                    res["added"] += 1
                db.set_pick(series_id, cid, title, "added")
            except Exception as e:  # noqa: BLE001
                db.set_pick(series_id, cid, title, "failed", f"Couldn't add to {title}: {e}")
                res["failed"] += 1
        db.finish_review(series_id)
        return res
