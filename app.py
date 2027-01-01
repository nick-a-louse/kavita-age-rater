"""Kavita age-rater web app.

Long-running container: a background scheduler periodically classifies unrated
Kavita books with Claude (storing results in SQLite), and a small web UI lets you
review, override, and commit those age ratings to Kavita individually or in bulk.
"""
import mimetypes
import os
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, Response, jsonify, render_template, request
from waitress import serve

import age_rater as core
import book_collections
import db

HERE = Path(__file__).resolve().parent
for candidate in (HERE / ".env", HERE / "config.env"):
    core.load_env_file(candidate)

WEB_PORT = int(os.environ.get("WEB_PORT", "8000"))
INTERVAL_HOURS = float(os.environ.get("INTERVAL_HOURS", "24"))
AUTO_SCAN = os.environ.get("AUTO_SCAN", "true").lower() not in ("0", "false", "no")

# Release number. The image build adds its git commit (APP_VERSION, e.g. "sha-25556b1...").
RELEASE = "1.3.0"
_build = os.environ.get("APP_VERSION", "").strip()
if _build.startswith("sha-"):
    _build = _build[:11]
VERSION = RELEASE if not _build or _build.lstrip("v") == RELEASE else f"{RELEASE} ({_build})"

mimetypes.add_type("application/manifest+json", ".webmanifest")
app = Flask(__name__)

# ---- scan state / scheduler -------------------------------------------------
_scan_lock = threading.Lock()
_create_lock = threading.Lock()
_scan_state = {"running": False, "last_run": None, "last_result": None,
               "last_error": None, "progress": ""}


def _run_scan(reclassify: bool = False) -> None:
    if not _scan_lock.acquire(blocking=False):
        return  # a scan is already running
    _scan_state.update(running=True, last_error=None, progress="starting")
    try:
        kav = core.kavita_from_env()
        client = core.anthropic_from_env()

        def log(msg):
            _scan_state["progress"] = msg
            print(f"[scan] {msg}", flush=True)

        books = []
        result = core.scan_once(kav, client, core.model_from_env(),
                                reclassify=reclassify, log=log, books=books)
        if book_collections.enabled():
            _scan_collections(kav, client, books, result, log)
        _scan_state.update(last_result=result, progress="done")
        # Persisted so /metrics survives a container restart (otherwise a
        # restart would look like a stale scan and fire the alert).
        db.set_meta("last_success_epoch", str(int(time.time())))
        db.set_meta("last_scan_ok", "1")
    except Exception as e:  # noqa: BLE001
        _scan_state["last_error"] = str(e)
        db.set_meta("last_scan_ok", "0")
        traceback.print_exc()
    finally:
        _scan_state.update(running=False, last_run=time.strftime("%Y-%m-%d %H:%M:%S"))
        db.set_meta("last_scan", _scan_state["last_run"] or "")
        _scan_lock.release()


def _scan_collections(kav, client, books, result, log) -> None:
    """Runs after the ratings are saved. A failure here is shown on the page and in
    /metrics, but doesn't make the rating scan count as failed."""
    try:
        _, value_to_title = kav.age_rating_enum()
        result["collections"] = book_collections.scan(
            kav, client, book_collections.model_from_env(core.model_from_env()),
            books, value_to_title, log)
        db.set_meta("collections_error", "")
    except Exception as e:  # noqa: BLE001
        db.set_meta("collections_error", str(e) or type(e).__name__)
        traceback.print_exc()


def _scheduler() -> None:
    # Initial scan on boot if we've never scanned and auto-scan is on.
    if AUTO_SCAN and not db.get_meta("last_scan"):
        _run_scan()
    while AUTO_SCAN:
        time.sleep(max(1.0, INTERVAL_HOURS * 3600))
        _run_scan()


# ---- helpers ----------------------------------------------------------------
def _rating_order(value_to_title: dict) -> list:
    """Committable ratings (value >= 2), youngest -> oldest, for the dropdown."""
    return [value_to_title[v] for v in sorted(value_to_title) if v >= 2]


def _last_success() -> tuple[str, int]:
    """ISO time (UTC) and Unix time of the last successful scan; ("", 0) if none."""
    try:
        epoch = int(float(db.get_meta("last_success_epoch", "0") or 0))
    except ValueError:
        epoch = 0
    iso = datetime.fromtimestamp(epoch, timezone.utc).isoformat() if epoch else ""
    return iso, epoch


def _fresh_limits() -> tuple[int, int]:
    """Minutes the Updated line stays green, and when it turns red: one scan interval
    plus 2 h of slack, then twice the interval plus 1 h."""
    ok = int(INTERVAL_HOURS * 60 + 120)
    return ok, int(INTERVAL_HOURS * 120 + 60)


# ---- routes -----------------------------------------------------------------
@app.get("/")
def index():
    iso, _ = _last_success()
    ok_mins, stale_mins = _fresh_limits()
    last_error = _scan_state["last_error"] if db.get_meta("last_scan_ok", "") == "0" else None
    return render_template("index.html", version=VERSION, last_success_iso=iso,
                           ok_mins=ok_mins, stale_mins=stale_mins, last_error=last_error)


@app.get("/healthz")
def healthz():
    """200 while the database answers and scans are not overdue; 503 otherwise.
    Before the first successful scan it reports healthy, so a fresh install can start."""
    db.counts()
    _, epoch = _last_success()
    _, stale_mins = _fresh_limits()
    overdue = AUTO_SCAN and epoch and (time.time() - epoch) > stale_mins * 60
    body = {"ok": not overdue, "version": VERSION, "last_scan_ok": db.get_meta("last_scan_ok", "") != "0"}
    return jsonify(body), (503 if overdue else 200)


@app.get("/api/state")
def api_state():
    ratings, collections = [], []
    kav_error = None
    use_collections = book_collections.enabled()
    try:
        kav = core.kavita_from_env()
        _, value_to_title = kav.age_rating_enum()
        ratings = _rating_order(value_to_title)
        if use_collections:
            collections = [{"id": c["id"], "title": c["title"]} for c in kav.collections()]
    except Exception as e:  # noqa: BLE001
        kav_error = str(e)
    return jsonify({
        "counts": db.counts(),
        "ratings": ratings,
        "series": db.attach_collections(db.list_series(
            status=request.args.get("status", ""), search=request.args.get("search", ""))),
        "collections_enabled": use_collections,
        "collections": collections,
        "collections_proposed": book_collections.proposals_for_page() if use_collections else [],
        "collections_error": db.get_meta("collections_error") if use_collections else "",
        "collections_hidden": db.get_json("collections_hidden", []) if use_collections else [],
        "scan": _scan_state,
        "last_success_iso": _last_success()[0],
        "last_scan_ok": db.get_meta("last_scan_ok", "") != "0",
        "kavita_error": kav_error,
        "interval_hours": INTERVAL_HOURS,
        "auto_scan": AUTO_SCAN,
    })


@app.get("/metrics")
def metrics():
    """Prometheus metrics for VictoriaMetrics. Deliberately does no external
    calls (Kavita/Anthropic) so scrapes are cheap and can't fail spuriously —
    upstream problems surface as last_scan_ok=0 / a stale timestamp."""
    c = db.counts()
    try:
        last_epoch = int(float(db.get_meta("last_success_epoch", "0") or 0))
    except ValueError:
        last_epoch = 0
    last_ok = 1 if db.get_meta("last_scan_ok", "0") == "1" else 0
    out = [
        "# HELP age_rater_build_info Build information.",
        "# TYPE age_rater_build_info gauge",
        f'age_rater_build_info{{version="{VERSION}"}} 1',
        "# HELP age_rater_up 1 if the age-rater app is responding.",
        "# TYPE age_rater_up gauge",
        "age_rater_up 1",
        "# HELP age_rater_last_scan_timestamp_seconds Unix time of the last SUCCESSFUL scan.",
        "# TYPE age_rater_last_scan_timestamp_seconds gauge",
        f"age_rater_last_scan_timestamp_seconds {last_epoch}",
        "# HELP age_rater_last_scan_ok 1 if the most recent scan finished without error.",
        "# TYPE age_rater_last_scan_ok gauge",
        f"age_rater_last_scan_ok {last_ok}",
        "# HELP age_rater_scan_running 1 while a scan is in progress.",
        "# TYPE age_rater_scan_running gauge",
        f"age_rater_scan_running {1 if _scan_state['running'] else 0}",
        "# HELP age_rater_books Books by review status.",
        "# TYPE age_rater_books gauge",
    ]
    for st in ("pending", "committed", "skipped"):
        out.append(f'age_rater_books{{status="{st}"}} {c.get(st, 0)}')
    if book_collections.enabled():
        out += [
            "# HELP age_rater_collections_pending Rated books with collections to review.",
            "# TYPE age_rater_collections_pending gauge",
            f"age_rater_collections_pending {c.get('collections', 0)}",
            "# HELP age_rater_collections_proposed New collections suggested and not yet decided on.",
            "# TYPE age_rater_collections_proposed gauge",
            f"age_rater_collections_proposed {len(db.get_json('collections_proposed', []))}",
            "# HELP age_rater_collections_last_ok 1 if the last collections step finished without error.",
            "# TYPE age_rater_collections_last_ok gauge",
            f"age_rater_collections_last_ok {0 if db.get_meta('collections_error') else 1}",
            "# HELP age_rater_collections_hidden Collections that have become hidden from a restricted account.",
            "# TYPE age_rater_collections_hidden gauge",
            f"age_rater_collections_hidden {len(db.get_json('collections_hidden', []))}",
        ]
    return Response("\n".join(out) + "\n", mimetype="text/plain; version=0.0.4")


@app.post("/api/override")
def api_override():
    data = request.get_json(force=True)
    db.set_override(int(data["series_id"]), (data.get("override") or "").strip())
    return jsonify(ok=True)


@app.post("/api/skip")
def api_skip():
    ids = request.get_json(force=True).get("ids", [])
    for sid in ids:
        db.set_status(int(sid), "skipped")
    return jsonify(ok=True, skipped=len(ids))


@app.post("/api/unskip")
def api_unskip():
    ids = request.get_json(force=True).get("ids", [])
    for sid in ids:
        db.set_status(int(sid), "pending")
    return jsonify(ok=True, reset=len(ids))


# ---- collections
@app.post("/api/collections/pick")
def api_collections_pick():
    """Choose ({"on": true}) or take off ({"on": false}) a collection for a book."""
    data = request.get_json(force=True)
    sid, cid = int(data["series_id"]), int(data["collection_id"])
    if not db.get(sid):
        return jsonify(ok=False, error="book not found"), 404
    state = "suggested" if data.get("on") else "removed"
    db.set_pick(sid, cid, str(data.get("title") or cid), state)
    db.reopen_review(sid)
    return jsonify(ok=True)


@app.post("/api/collections/skip")
def api_collections_skip():
    """Don't add these books to anything more. Leaves their age ratings alone."""
    ids = request.get_json(force=True).get("ids", [])
    for sid in ids:
        db.drop_open_picks(int(sid))
    return jsonify(ok=True, skipped=len(ids))


@app.post("/api/collections/commit")
def api_collections_commit():
    """Add already-rated books to their collections. Never writes an age rating."""
    data = request.get_json(force=True)
    force = data.get("force_collection_id")
    ids = ([r["series_id"] for r in db.list_series(status="collections")] if data.get("all_pending")
           else [int(x) for x in data.get("ids", [])])
    if force is not None and (data.get("all_pending") or len(ids) != 1):
        return jsonify(ok=False, error="'add anyway' works on one book at a time"), 400
    try:
        committer = book_collections.Committer(core.kavita_from_env())
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error=f"Kavita: {e}"), 502
    res = {"added": 0, "blocked": 0, "failed": 0, "detail": []}
    for sid in ids:
        _commit_collections(committer, sid, res, None if force is None else int(force))
    return jsonify(ok=True, **res)


@app.post("/api/collections/dismiss-hidden")
def api_collections_dismiss_hidden():
    book_collections.dismiss_alert(int(request.get_json(force=True)["collection_id"]))
    return jsonify(ok=True)


@app.post("/api/collections/create")
def api_collections_create():
    """Create a suggested collection in Kavita. "suggested" is the name as suggested,
    "title" the name to use."""
    data = request.get_json(force=True)
    with _create_lock:      # a double click must not create it twice
        try:
            made = book_collections.create_proposal(
                core.kavita_from_env(), str(data["suggested"]), str(data.get("title", "")),
                str(data.get("summary", "")), [int(i) for i in data.get("ids", [])])
        except (ValueError, LookupError) as e:
            return jsonify(ok=False, error=str(e)), 400
        except Exception as e:  # noqa: BLE001
            return jsonify(ok=False, error=f"Kavita: {e}"), 502
    return jsonify(ok=True, **made)


@app.post("/api/collections/dismiss-new")
def api_collections_dismiss_new():
    try:
        book_collections.dismiss_proposal(str(request.get_json(force=True)["suggested"]))
    except LookupError:
        pass                # already gone: nothing to do
    return jsonify(ok=True)


def _commit_collections(committer, series_id: int, totals: dict, force: int | None = None) -> None:
    try:
        for k, v in committer.commit(series_id, force).items():
            totals[k] += v
    except Exception as e:  # noqa: BLE001
        totals["failed"] += 1
        totals["detail"].append({"series_id": series_id, "ok": False, "msg": f"collections: {e}"})


@app.post("/api/commit")
def api_commit():
    """Write ratings to Kavita, then add each book to its chosen collections."""
    data = request.get_json(force=True)
    try:
        kav = core.kavita_from_env()
        title_to_value, _ = kav.age_rating_enum()
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error=f"Kavita: {e}"), 502

    if data.get("all_pending"):
        ids = [r["series_id"] for r in db.list_series(status="pending")]
    else:
        ids = [int(x) for x in data.get("ids", [])]

    results = {"committed": 0, "skipped": 0, "failed": 0, "detail": []}
    collected = {"added": 0, "blocked": 0, "failed": 0, "detail": []}
    committer = None
    for sid in ids:
        row = db.get(sid)
        if not row:
            continue
        rating = (row.get("override_rating") or row.get("proposed_rating") or "").strip()
        try:
            ok, msg = core.commit_series(kav, title_to_value, sid, rating)
            if ok:
                results["committed"] += 1
            elif "unrated" in msg:
                results["skipped"] += 1
            else:
                results["failed"] += 1
            results["detail"].append({"series_id": sid, "name": row["name"], "ok": ok, "msg": msg})
        except Exception as e:  # noqa: BLE001
            results["failed"] += 1
            results["detail"].append({"series_id": sid, "name": row["name"],
                                      "ok": False, "msg": str(e)})
            continue
        if not ok or not book_collections.enabled() or not db.picks(sid):
            continue
        # The rating is saved by now, so a problem here only affects the collections:
        # the book moves to "Collections to review" with its choices intact.
        try:
            committer = committer or book_collections.Committer(kav)
        except Exception as e:  # noqa: BLE001
            collected["failed"] += 1
            collected["detail"].append({"series_id": sid, "ok": False, "msg": f"collections: {e}"})
            continue
        _commit_collections(committer, sid, collected)
    return jsonify(ok=True, **results, collections=collected)


@app.post("/api/scan")
def api_scan():
    if _scan_state["running"]:
        return jsonify(ok=False, error="scan already running"), 409
    reclassify = bool((request.get_json(silent=True) or {}).get("reclassify"))
    threading.Thread(target=_run_scan, kwargs={"reclassify": reclassify}, daemon=True).start()
    return jsonify(ok=True)


def main() -> None:
    db.init()
    seeded = db.seed_from_cache(Path(os.environ.get("AGE_RATER_DATA_DIR", ".")) / "cache.json")
    if seeded:
        print(f"[init] seeded {seeded} rows from cache.json", flush=True)
    threading.Thread(target=_scheduler, daemon=True).start()
    print(f"[web] v{VERSION} serving on 0.0.0.0:{WEB_PORT} (auto_scan={AUTO_SCAN}, "
          f"interval={INTERVAL_HOURS}h)", flush=True)
    serve(app, host="0.0.0.0", port=WEB_PORT, threads=8)


if __name__ == "__main__":
    main()
