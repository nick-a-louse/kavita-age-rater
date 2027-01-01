/* Kavita Age-Rater: review table, collection choices, filters, commit/skip and rescan.
   Theme control and the "Updated" line come from gomez-ui.js. */
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var STATE = { series: [], ratings: [], counts: {}, scan: {} };
  var statusFilter = "pending", searchVal = "", minConf = 0;
  var scanPoll = null, pendingCommit = null;

  function api(url, body) {
    return fetch(url, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : undefined)
      .then(function (r) { return r.json(); });
  }
  function flash(msg) {
    var f = $("flash"); f.textContent = msg; f.classList.add("show");
    clearTimeout(f._t); f._t = setTimeout(function () { f.classList.remove("show"); }, 2600);
  }
  function say(msg, bad) {
    var n = $("notice"); n.textContent = msg || ""; n.hidden = !msg; n.classList.toggle("bad", !!bad);
  }
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, function (m) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[m]; }); }
  function confClass(c) { return c >= 0.8 ? "hi" : (c >= 0.6 ? "mid" : "lo"); }

  function inCollectionsView() { return statusFilter === "collections"; }
  function plural(n, one, many) { return n + " " + (n === 1 ? one : many || one + "s"); }

  function load() {
    var qs = new URLSearchParams({ status: statusFilter, search: searchVal });
    return fetch("/api/state?" + qs).then(function (r) { return r.json(); }).then(function (s) { STATE = s; render(); });
  }

  function render() {
    var c = STATE.counts || {};
    $("counts").innerHTML =
      '<span>Total <b>' + (c.total || 0) + '</b></span>' +
      '<span class="c-pending">Pending <b>' + (c.pending || 0) + '</b></span>' +
      '<span class="c-committed">Committed <b>' + (c.committed || 0) + '</b></span>' +
      '<span>Skipped <b>' + (c.skipped || 0) + '</b></span>' +
      (STATE.collections_enabled ? '<span class="c-pending">Collections to review <b>' + (c.collections || 0) + '</b></span>' +
        ((STATE.collections_proposed || []).length ? '<span class="c-pending">New collections suggested <b>' + STATE.collections_proposed.length + "</b></span>" : "") : "");

    // Scan state: progress and Kavita problems go in the notice; the Updated line shows the last good scan.
    var s = STATE.scan || {};
    if (s.running) say("Scanning the library… " + (s.progress || ""));
    else if (STATE.kavita_error) say("Can't reach Kavita: " + STATE.kavita_error + ". Check KAVITA_URL and KAVITA_API_KEY.", true);
    else if (STATE.collections_error) say("Couldn't suggest collections in the last scan: " + STATE.collections_error + ". Ratings aren't affected. Rescan to try again.", true);
    else say("");
    $("rescanBtn").disabled = !!s.running;
    $("rescanBtn").textContent = s.running ? "Scanning…" : "Rescan now";
    var upd = $("updated");
    if (upd && window.gomezUI) {
      window.gomezUI.setUpdated(upd, STATE.last_success_iso || "",
        STATE.last_scan_ok === false && s.last_error ? "The last scan didn't work: " + s.last_error : null);
    }

    renderAlerts();
    renderProposals();
    var cv = inCollectionsView();
    document.querySelector(".review").classList.toggle("no-cols", !STATE.collections_enabled);
    document.querySelector(".review").classList.toggle("collections-view", cv);
    $("segCollections").hidden = !STATE.collections_enabled;
    $("thRating").textContent = cv ? "Rating" : "Rating to apply";
    $("confFilter").hidden = cv;      // the slider is about ratings
    $("unskipBtn").hidden = cv;
    $("skipBtn").textContent = cv ? "Don't add" : "Skip";
    $("empty").textContent = cv ? "No collections to review." : "Nothing here yet.";

    var rows = (STATE.series || []).filter(function (r) { return cv || (r.confidence || 0) >= minConf || r.status !== "pending"; });
    var tb = $("rows"); tb.innerHTML = "";
    $("empty").hidden = rows.length > 0;
    // The first option (empty value) is Claude's proposal, so the list always shows what will be applied.
    function opts(r) {
      var own = r.override_rating && r.override_rating !== r.proposed_rating ? r.override_rating : "";
      var list = (STATE.ratings || []).filter(function (x) { return x !== r.proposed_rating; });
      if (own && list.indexOf(own) < 0) list.push(own);
      return '<option value="">' + (esc(r.proposed_rating) || "Choose a rating") + "</option>" + list.map(function (x) {
        return "<option " + (x === own ? "selected " : "") + 'value="' + esc(x) + '">' + esc(x) + "</option>";
      }).join("");
    }
    rows.forEach(function (r) {
      var conf = r.confidence || 0, rated = !!r.proposed_rating;
      var tr = document.createElement("tr");
      tr.innerHTML =
        '<td class="pick"><input type="checkbox" class="sel" data-id="' + r.series_id + '" aria-label="Select ' + esc(r.name) + '"></td>' +
        '<td class="book"><b>' + esc(r.name) + "</b><small>" + (esc(r.authors) || "–") + "</small>" +
          (statusFilter === "all" ? '<span class="badge b-' + esc(r.status) + '">' + esc(r.status) + "</span>" : "") + "</td>" +
        '<td class="num cf">' + (rated ? '<span class="conf ' + confClass(conf) + '">' + conf.toFixed(2) + "</span>" : '<span class="quiet">–</span>') + "</td>" +
        '<td class="apply">' + (cv ? esc(r.committed_rating) :
          '<select data-rating data-id="' + r.series_id + '" aria-label="Rating to apply for ' + esc(r.name) + '">' + opts(r) + "</select>" +
          (r.status === "committed" && r.committed_rating ? '<small class="sub">In Kavita: ' + esc(r.committed_rating) + "</small>" :
           r.override_rating && r.override_rating !== r.proposed_rating ? '<small class="sub">Claude proposed ' + esc(r.proposed_rating) + "</small>" : "")) + "</td>" +
        '<td class="cols" data-cols="' + r.series_id + '">' + colsHtml(r) + "</td>" +
        '<td class="why">' + esc(cv ? r.collections_reason : r.reasoning) +
          (!cv && r.status === "pending" && r.collections_reason ? '<small class="sub">Collections: ' + esc(r.collections_reason) + "</small>" : "") + "</td>" +
        "<td class=\"act\">" + (r.status === "committed" && !cv ? "" : '<button class="btn btn-small" type="button" data-commit="' + r.series_id + '">Commit</button>') + "</td>";
      tb.appendChild(tr);
    });
    $("selAll").checked = false;
  }

  // ---- collections: chips with a remove button, and a list to add another
  function editable(r) { return inCollectionsView() || r.status === "pending"; }
  function colsHtml(r) {
    var edit = editable(r), picks = r.picks || [], id = r.series_id;
    var html = picks.map(function (p) {
      var open = p.state !== "added";
      if (open && !edit) return "";
      var problem = p.state === "blocked" || p.state === "failed";
      return '<span class="chip' + (open ? "" : " done") + (problem ? " problem" : "") + '"' + (open ? "" : ' title="In Kavita"') + ">" + esc(p.title) +
        (open ? '<button type="button" data-off="' + p.id + '" data-id="' + id + '" aria-label="Take ' + esc(r.name) + " out of " + esc(p.title) + '">×</button>' : "") + "</span>" +
        (problem ? '<small class="sub bad">' + esc(p.note) + ". " + (p.state === "blocked" && inCollectionsView() ?
          '<button type="button" class="link" data-force="' + p.id + '" data-id="' + id + '">Add anyway</button>' : "") + "</small>" : "");
    }).join("");
    if (edit) {
      var used = picks.map(function (p) { return p.id; });
      var rest = (STATE.collections || []).filter(function (c) { return used.indexOf(c.id) < 0; });
      if (rest.length) html += '<select class="add" data-id="' + id + '" aria-label="Add ' + esc(r.name) + ' to a collection"><option value="">+ Add</option>' +
        rest.map(function (c) { return '<option value="' + c.id + '">' + esc(c.title) + "</option>"; }).join("") + "</select>";
    }
    return html;
  }
  function rowFor(id) { return (STATE.series || []).filter(function (r) { return r.series_id === id; })[0]; }
  // Redraws only this cell, so ticked rows stay ticked.
  function setPick(id, cid, title, on) {
    var r = rowFor(id); if (!r) return;
    api("/api/collections/pick", { series_id: id, collection_id: cid, title: title, on: on }).then(function (res) {
      if (!res.ok) { flash("Couldn't save that: " + res.error); return; }
      r.picks = (r.picks || []).filter(function (p) { return p.id !== cid; });
      if (on) r.picks.push({ id: cid, title: title, state: "suggested", note: "" });
      r.picks.sort(function (a, b) { return a.title.toLowerCase() < b.title.toLowerCase() ? -1 : 1; });
      var td = document.querySelector('[data-cols="' + id + '"]');
      if (td) { td.innerHTML = colsHtml(r); var s = td.querySelector("select"); if (s) s.focus(); }
    }).catch(function () { flash("Couldn't save that. Is the app still running?"); });
  }

  // ---- a collection the kids could see has become hidden
  function joinNames(a) { return a.length < 2 ? a.join("") : a.slice(0, -1).join(", ") + " and " + a[a.length - 1]; }
  function renderAlerts() {
    $("alerts").innerHTML = (STATE.collections_hidden || []).map(function (a) {
      var books = a.books.slice(0, 3).map(function (b) { return b.name + " (" + (b.rating || "no rating") + ")"; });
      if (a.books.length > 3) books.push((a.books.length - 3) + " more");
      return '<div class="notice bad hidden-alert"><p><b>' + esc(a.title) + "</b> is now hidden from " + esc(joinNames(a.accounts)) +
        " because of " + esc(joinNames(books)) + ". Rate the book for their age or take it out of the collection in Kavita, then rescan.</p>" +
        '<button class="btn btn-small" type="button" data-dismiss="' + a.collection_id + '" aria-label="Dismiss the alert about ' + esc(a.title) + '">Dismiss</button></div>';
    }).join("");
  }
  $("alerts").addEventListener("click", function (e) {
    var b = e.target.closest("[data-dismiss]"); if (!b) return;
    api("/api/collections/dismiss-hidden", { collection_id: +b.dataset.dismiss }).then(load);
  });

  // ---- suggested new collections (Collections view). Redrawn only when the suggestions
  // change, so the 15-second refresh doesn't undo what's being typed.
  var drawnProposals = "";
  function renderProposals() {
    var box = $("proposals"), list = STATE.collections_proposed || [];
    box.hidden = !inCollectionsView() || !list.length;
    var now = JSON.stringify(list);
    if (now === drawnProposals) return;
    drawnProposals = now;
    box.innerHTML = list.map(function (p, i) {
      return '<form class="panel proposal" data-suggested="' + esc(p.title) + '" aria-label="Suggested collection: ' + esc(p.title) + '">' +
        "<h2>New collection for " + plural(p.books.length, "book") + "?</h2>" +
        '<label for="pt' + i + '">Name</label><input type="text" id="pt' + i + '" name="title" maxlength="60" required value="' + esc(p.title) + '">' +
        '<label for="ps' + i + '">Description</label><textarea id="ps' + i + '" name="summary" rows="2">' + esc(p.summary) + "</textarea>" +
        "<fieldset><legend>Books to add</legend>" + p.books.map(function (b) {
          return '<label class="pbook"><input type="checkbox" name="book" value="' + b.id + '" checked> <span>' + esc(b.name) + ' <span class="quiet">' + esc(b.rating) + "</span></span></label>";
        }).join("") + "</fieldset>" +
        '<div class="pacts"><button class="btn btn-small" type="submit">Create collection</button>' +
        '<button class="btn btn-small" type="button" data-dismiss-new>Dismiss</button></div></form>';
    }).join("");
  }
  $("proposals").addEventListener("submit", function (e) {
    e.preventDefault();
    var f = e.target, btn = f.querySelector("[type=submit]");
    var ids = Array.prototype.map.call(f.querySelectorAll("[name=book]:checked"), function (x) { return +x.value; });
    if (!ids.length) { flash("Choose at least one book."); return; }
    btn.disabled = true;
    api("/api/collections/create", { suggested: f.dataset.suggested, title: f.elements.title.value, summary: f.elements.summary.value, ids: ids }).then(function (res) {
      btn.disabled = false;
      if (!res.ok) { flash("Couldn't create it: " + res.error + "."); return; }
      flash(res.warning ? res.title + " was " + res.warning + ". Finish it in Kavita." : "Created " + res.title + " with " + plural(res.books, "book"));
      return load();
    }).catch(function () { btn.disabled = false; flash("Couldn't create it. Is the app still running?"); });
  });
  $("proposals").addEventListener("click", function (e) {
    if (!e.target.closest("[data-dismiss-new]")) return;
    api("/api/collections/dismiss-new", { suggested: e.target.closest("form").dataset.suggested }).then(function () {
      flash("Dismissed. It won't be suggested again."); return load();
    });
  });

  function selectedIds() { return Array.prototype.map.call(document.querySelectorAll(".sel:checked"), function (x) { return +x.dataset.id; }); }

  // ---- commit, with an in-page confirm step (no browser pop-up)
  function askCommit(ids, allPending) {
    if (!allPending && ids.length === 0) { flash("Select some rows first."); return; }
    var cv = inCollectionsView();
    var n = allPending ? ((cv ? STATE.counts.collections : STATE.counts.pending) || 0) : ids.length;
    if (n === 0) { flash("Nothing pending to commit."); return; }
    pendingCommit = { body: allPending ? { all_pending: true } : { ids: ids }, collections: cv };
    $("confirmText").textContent = cv
      ? "Save the collections for " + plural(n, "book") + " to Kavita? Age ratings aren't changed."
      : "Commit " + plural(n, "rating") + " to Kavita" + (STATE.collections_enabled ? ", and add the books to the collections shown" : "") + "? This locks the ratings, so a library scan won't change them.";
    $("confirmYes").textContent = "Commit " + n;
    $("confirm").hidden = false;
    $("confirmYes").focus();
  }
  function pickOf(id, cid) { return rowFor(id).picks.filter(function (p) { return p.id === cid; })[0]; }
  function askForce(id, p) {
    pendingCommit = { body: { ids: [id], force_collection_id: p.id }, collections: true };
    $("confirmText").textContent = "Add " + rowFor(id).name + " to " + p.title + " anyway? " + p.note + ".";
    $("confirmYes").textContent = "Add anyway";
    $("confirm").hidden = false;
    $("confirm").scrollIntoView({ block: "nearest" });
    $("confirmYes").focus();
  }
  function closeConfirm() { $("confirm").hidden = true; pendingCommit = null; }
  $("confirmNo").addEventListener("click", closeConfirm);
  $("confirmYes").addEventListener("click", function () {
    var p = pendingCommit; closeConfirm(); if (!p) return;
    flash("Committing…");
    api(p.collections ? "/api/collections/commit" : "/api/commit", p.body).then(function (res) {
      if (!res.ok) { flash("Couldn't commit: " + res.error); return; }
      var c = p.collections ? res : res.collections;
      var msg = p.collections ? [] : [res.committed + " committed, " + res.skipped + " skipped, " + res.failed + " failed"];
      if (c.added || p.collections) msg.push(plural(c.added, "collection addition"));
      if (c.blocked || c.failed) msg.push(plural(c.blocked + c.failed, "needs", "need") + " a look under Collections");
      flash(msg.join(". "));
      return load();
    }).catch(function () { flash("Couldn't commit. Is the app still running?"); });
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && !$("confirm").hidden) closeConfirm(); });

  $("commitSelBtn").addEventListener("click", function () { askCommit(selectedIds(), false); });
  $("commitAllBtn").addEventListener("click", function () { askCommit([], true); });
  $("rows").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    var id = +b.dataset.id;
    if (b.dataset.commit) askCommit([+b.dataset.commit], false);
    else if (b.dataset.off) setPick(id, +b.dataset.off, pickOf(id, +b.dataset.off).title, false);
    else if (b.dataset.force) askForce(id, pickOf(id, +b.dataset.force));
  });
  $("rows").addEventListener("change", function (e) {
    var s = e.target;
    if (s.classList.contains("add") && s.value) setPick(+s.dataset.id, +s.value, s.options[s.selectedIndex].text, true);
    if ("rating" in s.dataset) api("/api/override", { series_id: +e.target.dataset.id, override: e.target.value });
  });
  $("skipBtn").addEventListener("click", function () {
    var ids = selectedIds(); if (!ids.length) { flash("Select some rows first."); return; }
    var cv = inCollectionsView();
    api(cv ? "/api/collections/skip" : "/api/skip", { ids: ids }).then(function () {
      flash(cv ? plural(ids.length, "book") + " left out of collections" : "Skipped " + ids.length); return load();
    });
  });
  $("unskipBtn").addEventListener("click", function () {
    var ids = selectedIds(); if (!ids.length) { flash("Select some rows first."); return; }
    api("/api/unskip", { ids: ids }).then(function () { flash("Reset " + ids.length + " to pending"); return load(); });
  });
  $("selAll").addEventListener("change", function (e) {
    document.querySelectorAll(".sel").forEach(function (x) { x.checked = e.target.checked; });
  });

  // ---- rescan
  $("rescanBtn").addEventListener("click", function () {
    api("/api/scan", {}).then(function (res) {
      if (!res.ok) { flash(res.error || "Couldn't start a scan."); return; }
      flash("Scan started");
      if (scanPoll) clearInterval(scanPoll);
      scanPoll = setInterval(function () {
        load().then(function () {
          if (!STATE.scan.running) { clearInterval(scanPoll); scanPoll = null; flash("Scan finished"); }
        });
      }, 2500);
      load();
    });
  });

  // ---- filters
  $("statusSeg").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    statusFilter = b.dataset.status;
    this.querySelectorAll("button").forEach(function (x) { x.setAttribute("aria-checked", x === b ? "true" : "false"); });
    load();
  });
  var searchTimer;
  $("search").addEventListener("input", function (e) {
    clearTimeout(searchTimer); searchVal = e.target.value; searchTimer = setTimeout(load, 250);
  });
  $("conf").addEventListener("input", function (e) {
    minConf = +e.target.value; $("confVal").textContent = minConf.toFixed(2); render();
  });

  load();
  setInterval(function () { if (!document.querySelector("select:focus") && !document.querySelector(".sel:checked") && $("confirm").hidden) load(); }, 15000);
})();
