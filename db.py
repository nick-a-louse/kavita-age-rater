"""SQLite store for the age-rater web app.

One row per Kavita series. `proposed_rating` is Claude's suggestion; the user may
set `override_rating`; the effective rating (override or proposed) is what gets
written to Kavita on commit.

status:
  pending   - classified, awaiting review/commit (Kavita still Unknown)
  committed - written to Kavita (locked)
  skipped   - user chose to leave it unrated

Collections are tracked separately, so a rated book can still have collections to review.
collection_review has one row per book that has been looked at (it's never asked about
again): pending while there are choices to commit, otherwise done.
collection_pick.state:
  suggested - will be added on commit (Claude's suggestion or the user's choice)
  removed   - the user took it off
  added     - in Kavita
  blocked   - not added, because it would hide the collection from a restricted account
  failed    - Kavita returned an error; the next commit tries again
"""
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    series_id       INTEGER PRIMARY KEY,
    name            TEXT NOT NULL,
    authors         TEXT DEFAULT '',
    summary         TEXT DEFAULT '',
    genres          TEXT DEFAULT '',
    content_hash    TEXT DEFAULT '',
    kavita_current  INTEGER DEFAULT 0,
    proposed_rating TEXT DEFAULT '',
    confidence      REAL DEFAULT 0,
    reasoning       TEXT DEFAULT '',
    override_rating TEXT DEFAULT '',
    status          TEXT DEFAULT 'pending',
    committed_rating TEXT DEFAULT '',
    classified_at   TEXT DEFAULT '',
    updated_at      TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS collection_review (
    series_id  INTEGER PRIMARY KEY,
    status     TEXT NOT NULL,
    reason     TEXT DEFAULT '',
    updated_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS collection_pick (
    series_id     INTEGER NOT NULL,
    collection_id INTEGER NOT NULL,
    title         TEXT NOT NULL,
    state         TEXT NOT NULL,
    note          TEXT DEFAULT '',
    PRIMARY KEY (series_id, collection_id)
);
"""


def _db_path() -> Path:
    return Path(os.environ.get("AGE_RATER_DATA_DIR", ".")) / "agerater.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init() -> None:
    with _LOCK, _connect() as c:
        c.executescript(SCHEMA)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def set_meta(key: str, value: str) -> None:
    with _LOCK, _connect() as c:
        c.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def get_meta(key: str, default: str = "") -> str:
    with _connect() as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_json(key: str, value) -> None:
    set_meta(key, json.dumps(value))


def get_json(key: str, default):
    raw = get_meta(key)
    return json.loads(raw) if raw else default


def get(series_id: int):
    with _connect() as c:
        row = c.execute("SELECT * FROM series WHERE series_id=?", (series_id,)).fetchone()
        return dict(row) if row else None


def has_any() -> bool:
    with _connect() as c:
        return c.execute("SELECT 1 FROM series LIMIT 1").fetchone() is not None


def upsert_pending(s: dict) -> None:
    """Insert/refresh a classified-but-uncommitted series. Preserves any existing
    user override and does not downgrade a committed row."""
    with _LOCK, _connect() as c:
        existing = c.execute("SELECT status, override_rating FROM series WHERE series_id=?",
                             (s["series_id"],)).fetchone()
        override = existing["override_rating"] if existing else ""
        status = "pending"
        if existing and existing["status"] == "skipped":
            status = "skipped"  # keep a user's skip decision
        c.execute("""
            INSERT INTO series(series_id,name,authors,summary,genres,content_hash,
                kavita_current,proposed_rating,confidence,reasoning,override_rating,
                status,classified_at,updated_at)
            VALUES(:series_id,:name,:authors,:summary,:genres,:content_hash,
                :kavita_current,:proposed_rating,:confidence,:reasoning,:override,
                :status,:now,:now)
            ON CONFLICT(series_id) DO UPDATE SET
                name=excluded.name, authors=excluded.authors, summary=excluded.summary,
                genres=excluded.genres, content_hash=excluded.content_hash,
                kavita_current=excluded.kavita_current, proposed_rating=excluded.proposed_rating,
                confidence=excluded.confidence, reasoning=excluded.reasoning,
                status=excluded.status, classified_at=excluded.classified_at,
                updated_at=excluded.updated_at
        """, {**s, "override": override, "status": status, "now": _now()})


def refresh_meta(s: dict) -> None:
    """Update display fields for an already-classified series without re-rating."""
    with _LOCK, _connect() as c:
        c.execute("""UPDATE series SET name=:name, authors=:authors, summary=:summary,
                     genres=:genres, content_hash=:content_hash,
                     kavita_current=:kavita_current, updated_at=:now
                     WHERE series_id=:series_id""", {**s, "now": _now()})


def mark_committed_external(s: dict) -> None:
    """A series that already has a rating in Kavita (we or the user set it)."""
    with _LOCK, _connect() as c:
        c.execute("""
            INSERT INTO series(series_id,name,authors,summary,genres,content_hash,
                kavita_current,status,committed_rating,updated_at)
            VALUES(:series_id,:name,:authors,:summary,:genres,:content_hash,
                :kavita_current,'committed',:committed_rating,:now)
            ON CONFLICT(series_id) DO UPDATE SET
                name=excluded.name, authors=excluded.authors, summary=excluded.summary,
                genres=excluded.genres, content_hash=excluded.content_hash,
                kavita_current=excluded.kavita_current, status='committed',
                committed_rating=excluded.committed_rating, updated_at=excluded.updated_at
        """, {**s, "now": _now()})


def set_override(series_id: int, override: str) -> None:
    with _LOCK, _connect() as c:
        c.execute("UPDATE series SET override_rating=?, updated_at=? WHERE series_id=?",
                  (override or "", _now(), series_id))


def set_status(series_id: int, status: str, committed_rating: str = "") -> None:
    with _LOCK, _connect() as c:
        c.execute("UPDATE series SET status=?, committed_rating=?, updated_at=? WHERE series_id=?",
                  (status, committed_rating, _now(), series_id))


def list_series(status: str = "", search: str = "") -> list:
    q = "SELECT * FROM series"
    clauses, args = [], []
    if status == "collections":   # rated books with collections still to commit
        clauses.append("status='committed' AND series_id IN "
                       "(SELECT series_id FROM collection_review WHERE status='pending')")
    elif status and status != "all":
        clauses.append("status=?")
        args.append(status)
    if search:
        clauses.append("(LOWER(name) LIKE ? OR LOWER(authors) LIKE ?)")
        args += [f"%{search.lower()}%"] * 2
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY (status='pending') DESC, confidence ASC, LOWER(name) ASC"
    with _connect() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


def counts() -> dict:
    with _connect() as c:
        rows = c.execute("SELECT status, COUNT(*) n FROM series GROUP BY status").fetchall()
        d = {r["status"]: r["n"] for r in rows}
        d["total"] = sum(d.values())
        d["collections"] = c.execute(
            "SELECT COUNT(*) n FROM series s JOIN collection_review r USING (series_id) "
            "WHERE s.status='committed' AND r.status='pending'").fetchone()["n"]
        return d


# ---- collections -------------------------------------------------------------
_OPEN = "('suggested','blocked','failed')"


def reviewed_ids() -> set:
    with _connect() as c:
        return {r["series_id"] for r in c.execute("SELECT series_id FROM collection_review")}


def open_pick_ids() -> set:
    """Books with a collection still waiting to be committed."""
    with _connect() as c:
        return {r["series_id"] for r in c.execute(
            f"SELECT DISTINCT series_id FROM collection_pick WHERE state IN {_OPEN}")}


def _set_review(c, series_id: int, status: str) -> None:
    c.execute("INSERT INTO collection_review(series_id,status,updated_at) VALUES(?,?,?) "
              "ON CONFLICT(series_id) DO UPDATE SET status=excluded.status, "
              "updated_at=excluded.updated_at", (series_id, status, _now()))


def save_suggestions(series_id: int, collections: list, reason: str) -> None:
    """Record Claude's answer once. collections: [(id, title)]; empty means no good fit.
    Choices the user made while the scan was running are kept."""
    with _LOCK, _connect() as c:
        for cid, title in collections:
            c.execute("INSERT OR IGNORE INTO collection_pick(series_id,collection_id,title,state) "
                      "VALUES(?,?,?,'suggested')", (series_id, cid, title))
        _set_review(c, series_id, _review_status(c, series_id))
        c.execute("UPDATE collection_review SET reason=? WHERE series_id=?", (reason, series_id))


def _review_status(c, series_id: int) -> str:
    row = c.execute(f"SELECT 1 FROM collection_pick WHERE series_id=? AND state IN {_OPEN}",
                    (series_id,)).fetchone()
    return "pending" if row else "done"


def picks(series_id: int) -> list:
    with _connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM collection_pick WHERE series_id=? ORDER BY LOWER(title)", (series_id,))]


def set_pick(series_id: int, collection_id: int, title: str, state: str, note: str = "") -> None:
    with _LOCK, _connect() as c:
        c.execute("INSERT INTO collection_pick(series_id,collection_id,title,state,note) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(series_id,collection_id) DO UPDATE SET "
                  "title=excluded.title, state=excluded.state, note=excluded.note",
                  (series_id, collection_id, title, state, note))


def reopen_review(series_id: int) -> None:
    """The user edited the choices: keep the book in the review list until committed."""
    with _LOCK, _connect() as c:
        _set_review(c, series_id, "pending")


def finish_review(series_id: int) -> None:
    """After a commit: done, unless something was blocked or failed."""
    with _LOCK, _connect() as c:
        _set_review(c, series_id, _review_status(c, series_id))


def drop_open_picks(series_id: int) -> None:
    """Leave the book out of anything not yet added, and stop asking."""
    with _LOCK, _connect() as c:
        c.execute(f"UPDATE collection_pick SET state='removed', note='' "
                  f"WHERE series_id=? AND state IN {_OPEN}", (series_id,))
        _set_review(c, series_id, "done")


def attach_collections(rows: list) -> list:
    """Add each book's picks (except removed ones) and Claude's reason to series rows."""
    with _connect() as c:
        reasons = {r["series_id"]: r["reason"] for r in c.execute("SELECT * FROM collection_review")}
        by_series = {}
        for p in c.execute("SELECT * FROM collection_pick WHERE state<>'removed' ORDER BY LOWER(title)"):
            by_series.setdefault(p["series_id"], []).append(
                {"id": p["collection_id"], "title": p["title"], "state": p["state"], "note": p["note"]})
    for r in rows:
        r["picks"] = by_series.get(r["series_id"], [])
        r["collections_reason"] = reasons.get(r["series_id"], "")
    return rows


def prune_missing(valid_ids: set) -> int:
    """Delete rows whose series_id is no longer present in Kavita. Returns count."""
    with _LOCK, _connect() as c:
        existing = [row["series_id"] for row in c.execute("SELECT series_id FROM series")]
        gone = [sid for sid in existing if sid not in valid_ids]
        for sid in gone:
            for table in ("series", "collection_review", "collection_pick"):
                c.execute(f"DELETE FROM {table} WHERE series_id=?", (sid,))
        return len(gone)


def seed_from_cache(cache_path: Path) -> int:
    """One-time import of the old cache.json (rating/confidence/reasoning by id)
    so upgrading to the DB doesn't re-spend on classification."""
    if has_any() or not cache_path.exists():
        return 0
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    n = 0
    with _LOCK, _connect() as c:
        for sid, row in cache.items():
            c.execute("""INSERT OR IGNORE INTO series(series_id,name,content_hash,
                         proposed_rating,confidence,reasoning,status,classified_at,updated_at)
                         VALUES(?,?,?,?,?,?, 'pending', ?, ?)""",
                      (int(sid), row.get("name", ""), row.get("hash", ""),
                       row.get("rating", ""), row.get("confidence", 0),
                       row.get("reasoning", ""), _now(), _now()))
            n += 1
    return n
