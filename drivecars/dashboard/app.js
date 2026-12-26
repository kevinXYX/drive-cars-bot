"use strict";
/*
 * The dashboard page. It asks this server for two JSON documents once a second (/api/snapshot and /api/activity)
 * and draws them. Every value from the server is put on the page with textContent, through createElement: never
 * as markup, so text that came from a file (a request's notes, a counterparty's words) can only ever be read, not run.
 * The page holds no word of any business: the pack's own words for its requests and units come in the snapshot.
 * It loads nothing from anywhere else.
 */
(function () {
  var FEED_MAX = 200;
  var FIRST_FEED = 120; // events shown from before the page was opened
  var state = {
    after: null, // the last activity seq seen
    stream: null, // the name of the log those seqs belong to (the server's; it changes when the log is reset)
    feed: [],
    snapshot: null,
    pollMs: 1000,
    painted: {},
    open: {}, // queue and hand-off rows opened by a click
    connected: null
  };

  // The pack's words for what the page names; the snapshot replaces them (drawPack) before anything is drawn.
  var words = { request: "request", requests: "requests", unit: "unit", units: "units" };

  var CHIP_KINDS = { ok: 1, warn: 1, bad: 1, run: 1 };
  var OUTCOME_CLASS = {
    MATCH: "out-match", PROCESS: "out-process", SKIP: "out-skip", HOLD: "out-hold",
    FLAGGED: "out-flagged", CONFLICT: "out-conflict"
  };
  var EVENT_CLASS = {
    decision: "ev-decision", queue_item: "ev-decision", alert: "ev-alert",
    bot_call_started: "ev-bot", bot_call_warning: "ev-bot", bot_call_finished: "ev-bot",
    run_started: "ev-run", run_finished: "ev-run", stage_started: "ev-stage", stage_finished: "ev-stage"
  };

  // ---- small helpers ----------------------------------------------------------------------------------

  function byId(id) { return document.getElementById(id); }

  function cap(text) { text = String(text || ""); return text.charAt(0).toUpperCase() + text.slice(1); }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  function add(parent) {
    for (var i = 1; i < arguments.length; i += 1) {
      if (arguments[i]) { parent.appendChild(arguments[i]); }
    }
    return parent;
  }

  function put(parent, nodes) {
    while (parent.firstChild) { parent.removeChild(parent.firstChild); }
    nodes.forEach(function (node) { parent.appendChild(node); });
  }

  // Draw a section only when its data changed, so a row opened by a click is not closed again a second later.
  function paint(id, data, build) {
    var key = JSON.stringify(data);
    if (state.painted[id] === key) { return; }
    state.painted[id] = key;
    put(byId(id), build(data));
  }

  function chip(text, kind) {
    return el("span", "chip" + (CHIP_KINDS[kind] ? " " + kind : ""), text);
  }

  function empty(text) { return [el("div", "empty", text)]; }

  function money(value) { return "$" + Number(value || 0).toFixed(4); }
  function show(value) { return value === null || value === undefined || value === "" ? "-" : String(value); }
  function ms(value) { return value === null || value === undefined ? "-" : value + " ms"; }
  function percent(rate) { return rate === null || rate === undefined ? "-" : Math.round(rate * 100) + "%"; }

  function kv(pairs) {
    var list = el("dl", "kv");
    pairs.forEach(function (pair) {
      add(list, el("dt", "", pair[0]), el("dd", "", pair[1]));
    });
    return list;
  }

  function table(heads, rows) {
    var t = el("table");
    var head = el("tr");
    heads.forEach(function (h) { add(head, el("th", "", h)); });
    add(t, add(el("thead"), head));
    var body = el("tbody");
    rows.forEach(function (row) { add(body, row); });
    return add(t, body);
  }

  function cells(values) {
    var row = el("tr");
    values.forEach(function (value) {
      add(row, value instanceof Node ? add(el("td"), value) : el("td", "", show(value)));
    });
    return row;
  }

  function lines(parts) {
    var box = el("div", "wrap mono");
    box.textContent = parts.join("\n");
    return box;
  }

  function stateChip(value) {
    var kind = value === "running" ? "run" : value === "failed" || value === "interrupted" ? "bad" : value === "finished" || value === "done" ? "ok" : "";
    return chip(value, kind);
  }

  // ---- the header --------------------------------------------------------------------------------------

  function drawHeader(snap) {
    var chips = [];
    chips.push(state.connected ? chip("connected", "ok") : chip("disconnected, retrying", "bad"));
    chips.push(chip("database: " + snap.db.state, snap.db.state === "ok" ? "ok" : snap.db.state === "missing" ? "" : "warn"));
    if (snap.paused) { chips.push(chip("paused", "warn")); }
    chips.push(chip("read-only, 127.0.0.1", ""));
    put(byId("chips"), chips);
    var notes = [];
    if (snap.db.state === "busy" || snap.db.state === "error") { notes.push(snap.db.message); }
    if (!snap.config.ok) { notes.push(snap.config.message); }
    if (snap.paused) { notes.push("paused: runs print paused and stop before they start (config paused: true or a state/PAUSE file)"); }
    var banner = byId("banner");
    banner.hidden = notes.length === 0;
    banner.textContent = notes.join(" | ");
  }

  // ---- the run ------------------------------------------------------------------------------------------

  function drawRun(run) {
    if (!run) { return empty("No run yet. Start one with: python -m drivecars run --date YYYY-MM-DD --inbox <folder>"); }
    var head = el("div", "row");
    add(head, el("h3", "mono", run.run_id), stateChip(run.state), chip("backend: " + show(run.backend), ""));
    if (run.dry_run) { add(head, chip("dry run", "warn")); }
    if (run.state !== "running" && run.exit_code !== null) {
      add(head, chip("exit " + run.exit_code + " (" + show(run.status) + ")", run.exit_code === 0 ? "ok" : run.exit_code === 10 ? "warn" : "bad"));
      add(head, chip(run.committed ? "saved" : "nothing saved", run.committed ? "ok" : "warn"));
    }
    var out = [head];
    var meta = [["label", show(run.label)], ["run date", show(run.run_date)], ["started", show(run.started)], ["finished", show(run.finished)]];
    if (run.state === "running" && run.stage) { meta.push(["stage now", run.stage]); }
    if (run.cost_usd !== null && run.cost_usd !== undefined) { meta.push(["bot cost", money(run.cost_usd)]); }
    out.push(kv(meta));
    if (run.stages.length) {
      var stages = el("div", "stages");
      run.stages.forEach(function (stage) {
        add(stages, chip(stage.name + (stage.ms !== null && stage.ms !== undefined ? " " + stage.ms + " ms" : ""), stage.state === "running" ? "run" : stage.state === "done" ? "ok" : "bad"));
      });
      out.push(stages);
    }
    if (run.live) {
      var live = "decisions " + run.live.decisions + " | queued " + run.live.queued + " | bot calls " + run.live.bot_calls +
        " | failed calls " + run.live.failed_calls;
      if (run.live.alerts.length) { live += " | alerts: " + run.live.alerts.join(", "); }
      out.push(el("div", "", live));
    }
    if (run.final) {
      var final = Object.keys(run.final).filter(function (key) { return run.final[key]; })
        .map(function (key) { return key + " " + run.final[key]; });
      out.push(el("div", "muted", "counts: " + (final.join(", ") || "all 0")));
    }
    return out;
  }

  // ---- the bots -----------------------------------------------------------------------------------------

  function callLine(stats) {
    return stats.calls + " call" + (stats.calls === 1 ? "" : "s") + ", " + stats.failed + " failed, " + stats.cached + " cached";
  }

  // A bot that is switched off (enabled is false) gets no card. The snapshot still holds every bot, and `bots list`
  // shows them all; the page shows the ones that can be called.
  function drawBots(bots) {
    if (!bots.length) { return empty("No bots are configured."); }
    var on = bots.filter(function (bot) { return bot.enabled; });
    if (!on.length) { return empty("No bot is switched on."); }
    return on.map(function (bot) {
      var card = el("div", "card " + (bot.status === "running" ? "running" : bot.status === "failed" ? "failed" : ""));
      var head = el("div", "head");
      add(head, el("h3", "", bot.name), chip(bot.responsibility, ""), stateChip(bot.status));
      bot.wired.forEach(function (role) { add(head, chip("does " + role, "")); });
      var answered = "-";
      if (bot.in_flight) {
        answered = "calling via " + show(bot.in_flight.backend) + " (effort " + show(bot.in_flight.effort) + ")";
      } else if (bot.last_call) {
        answered = show(bot.last_call.model) + " via " + show(bot.last_call.backend) + ", effort " + show(bot.last_call.effort);
      }
      var run = bot.this_run;
      var all = bot.all_runs;
      var tokens = run.input_tokens + " in / " + run.output_tokens + " out (cache " + run.cache_write_tokens + " w / " + run.cache_read_tokens + " r)";
      add(card, head, kv([
        ["configured", bot.configured.model + ", effort " + show(bot.configured.effort) + (bot.configured.backend ? ", backend " + bot.configured.backend : "")],
        ["answered by", answered],
        ["this run", callLine(run)],
        ["tokens", tokens],
        ["cost", money(run.cost_usd)],
        ["latency", "last " + ms(run.last_latency_ms) + ", average " + ms(run.avg_latency_ms)],
        ["fallback rate", bot.fallback.items ? percent(bot.fallback.rate) + " (" + bot.fallback.fallback + " of " + bot.fallback.items + " items)" : "-"],
        ["approval rate", bot.approval.decided ? percent(bot.approval.rate) + " (" + bot.approval.approved + " of " + bot.approval.decided + " decided)" : "-"],
        ["all runs", callLine(all) + ", " + money(all.cost_usd) + ", average " + ms(all.avg_latency_ms)]
      ]));
      add(card, el("div", "muted", bot.description));
      return card;
    });
  }

  // ---- the queue, hand-offs --------------------------------------------------------------------------------

  function flagChips(flags) {
    var box = el("span");
    flags.forEach(function (flag) { add(box, chip(flag, flag === "fallback" || flag === "stale_draft" || flag === "review_flag" ? "warn" : ""), document.createTextNode(" ")); });
    if (!flags.length) { box.textContent = "-"; }
    return box;
  }

  function itemRows(items, withFlags) {
    var rows = [];
    items.forEach(function (item) {
      var row = cells([
        item.item_id, item.kind, show(item.request), show(item.recipient || item.approver),
        withFlags ? flagChips(item.flags) : stateChip(item.state),
        show(item.written_by || item.bot) + (item.model ? " (" + item.model + ")" : "")
      ]);
      row.className = "click";
      row.addEventListener("click", function () {
        state.open[item.item_id] = !state.open[item.item_id];
        state.painted.queue = null;
        state.painted.handoffs = null;
        if (state.snapshot) { drawLists(state.snapshot); }
      });
      rows.push(row);
      if (state.open[item.item_id]) {
        var body = el("td", "body");
        body.colSpan = 6;
        var text = item.body.slice();
        if (item.body_truncated) { text.push("..."); }
        add(body, kv([["listing", show(item.listing) + (item.unit ? " / " + words.unit + " " + item.unit : "")], ["written by", show(item.written_by || item.bot) + (item.fallback ? " (fallback text)" : "")],
          ["effort", show(item.effort)], ["created in", show(item.created_run)], ["decided by", show(item.decided_by)], ["edited", item.edited ? "yes" : "no"]]), lines(text));
        rows.push(add(el("tr"), body));
      }
    });
    return rows;
  }

  function drawQueue(queue) {
    var counts = queue.counts;
    var summary = el("div", "row");
    ["pending", "approved", "rejected", "withdrawn"].forEach(function (name) { add(summary, chip(counts[name] + " " + name, name === "pending" && counts[name] ? "warn" : "")); });
    add(summary, chip(queue.outbox + " in the outbox", ""));
    Object.keys(queue.pending_by_kind).forEach(function (kind) { add(summary, chip(queue.pending_by_kind[kind] + " pending " + kind, "")); });
    var out = [summary];
    if (queue.truncated) { out.push(el("div", "muted", "Showing the newest " + queue.pending.length + " of " + queue.total_pending + " pending items.")); }
    if (!queue.pending.length) { return out.concat(empty("Nothing is waiting for approval.")); }
    out.push(table(["Item", "Kind", cap(words.request), "To", "Attention", "Written by"], itemRows(queue.pending, true)));
    return out;
  }

  function drawHandoffs(items) {
    if (!items.length) { return empty("No hand-offs."); }
    return [table(["Item", "Kind", cap(words.request), "To", "State", "Written by"], itemRows(items, false))];
  }

  // ---- requests, do-not-contact, alerts, history -----------------------------------------------------------

  function drawRequests(requests) {
    if (!requests.length) { return empty("No " + words.requests + " yet."); }
    return requests.map(function (request) {
      var box = el("div", "block");
      var head = el("div", "row");
      add(head, el("h3", "mono", request.request), stateChip(request.status), el("span", "", show(request.customer)),
        el("span", "muted", show(request.pipeline) + " / " + show(request.stage) + " / " + show(request.owner)));
      if (request.pending) { add(head, chip(request.pending + " pending", "warn")); }
      add(box, head);
      var criteria = Object.keys(request.criteria).map(function (key) { return key + " " + request.criteria[key]; });
      add(box, el("div", "muted", criteria.join(", ") || "no criteria"));
      if (request.notes) { add(box, el("div", "wrap", "Notes: " + request.notes)); }
      if (request.shortlist.length) {
        add(box, table(["#", cap(words.unit), "Why"], request.shortlist.map(function (unit) { return cells([unit.rank, unit.unit, unit.reason]); })));
      } else {
        add(box, el("div", "empty", "No shortlist."));
      }
      if (request.withdrawn) { add(box, el("div", "muted", request.withdrawn + " " + (request.withdrawn === 1 ? words.unit : words.units) + " withdrawn")); }
      return box;
    });
  }

  function drawDnc(dnc) {
    if (!dnc.length) { return empty("Nobody is on the do-not-contact list."); }
    return [table(["Key", "Kind", "Listing", "From", "Logged", "Note"],
      dnc.map(function (entry) { return cells([entry.key, entry.kind, entry.listing, entry.origin, entry.logged_at, entry.note]); }))];
  }

  function drawAlerts(alerts) {
    if (!alerts.length) { return empty("No alerts."); }
    return alerts.map(function (alert) {
      var box = el("div", "block");
      add(box, add(el("div", "row"), chip(alert.kind, alert.severity === "error" ? "bad" : "warn"), el("span", "mono", alert.run), el("span", "muted", alert.written_at)));
      add(box, el("div", "wrap", alert.message));
      add(box, el("div", "muted", (alert.state_changed ? "State changed. " : "No state changed. ") + alert.drafts_created + " draft(s). Exit " + show(alert.exit_code)));
      add(box, el("div", "wrap", "Next: " + alert.next_step));
      return box;
    });
  }

  function drawRuns(runs) {
    if (!runs.length) { return empty("No runs yet."); }
    return [table(["Run", "Date", "Backend", "Exit", "Saved", "Queued", "Bot calls", "Cost"],
      runs.map(function (run) {
        return cells([run.run_id + (run.dry_run ? " (dry run)" : ""), run.run_date, run.backend, show(run.exit_code) + " " + show(run.status),
          run.committed === null ? "-" : run.committed ? "yes" : "no", run.queued, run.bot_calls, money(run.cost_usd)]);
      }))];
  }

  function drawTraces(traces) {
    if (!traces.length) { return empty("No trace yet."); }
    var out = [];
    traces.forEach(function (trace) {
      var total = trace.ms || 1;
      trace.spans.forEach(function (span) {
        if (span.start_ms !== null && span.ms !== null) { total = Math.max(total, span.start_ms + span.ms); }
      });
      var box = el("div", "block");
      add(box, add(el("div", "row"), el("h3", "mono", trace.run_id), stateChip(trace.state), chip("backend: " + show(trace.backend), ""),
        el("span", "muted", show(trace.ms) + " ms in all" + (trace.span_overflow ? ", " + trace.span_overflow + " spans not shown" : ""))));
      trace.spans.forEach(function (span) {
        var row = el("div", "trace-row");
        var label = span.kind === "call" ? span.name + " (" + show(span.model) + ")" : span.kind + " " + span.name;
        var track = el("div", "track");
        var bar = el("div", "bar " + (span.ok === false ? "bad" : span.kind === "stage" ? "stage" : span.kind === "run" ? "run" : ""));
        bar.style.left = (100 * (span.start_ms || 0) / total) + "%";
        bar.style.width = (100 * (span.ms === null ? Math.max(total - (span.start_ms || 0), 0) : span.ms) / total) + "%";
        add(track, bar);
        add(row, el("div", "label", label), track, el("div", "muted", span.ms === null ? "running" : span.ms + " ms"));
        row.title = label;
        add(box, row);
      });
      out.push(box);
    });
    return out;
  }

  // ---- the live feed ------------------------------------------------------------------------------------------

  function describe(event) {
    var p = event.payload || {};
    switch (event.type) {
      case "decision": return show(p.line);
      case "queue_item": return "queued " + show(p.item_id) + " " + show(p.kind) + " for " + show(p.request_id) + " -> " + show(p.approver);
      case "alert": return "ALERT " + show(p.kind) + ": " + show(p.file);
      case "run_started": return "run " + event.run_id + " started (" + show(p.backend) + (p.dry_run ? ", dry run" : "") + ")";
      case "run_finished": return "run " + event.run_id + " finished: exit " + show(p.exit_code) + " " + show(p.status);
      case "stage_started": return "stage " + show(p.stage) + " started";
      case "stage_finished": return "stage " + show(p.stage) + " finished" + (p.ok === false ? " (failed)" : "");
      case "bot_call_started":
        return show(p.bot) + " (" + show(p.responsibility) + ") calls " + show(p["gen_ai.request.model"]) + " via " + show(p.backend) + ", effort " + show(p.effort);
      case "bot_call_warning": return show(p.bot) + " warning " + show(p.code) + ": " + show(p.message);
      case "bot_call_finished":
        return show(p.bot) + (p.ok ? " done" : " FAILED (" + show(p.error_code) + ")") + ": " + show(p["gen_ai.response.model"]) + ", " +
          show(p["gen_ai.usage.input_tokens"]) + " in / " + show(p["gen_ai.usage.output_tokens"]) + " out, " + money(p.cost_usd) + ", " + ms(p.latency_ms) + (p.cached ? ", cached" : "");
      default: return event.type;
    }
  }

  function eventRow(event) {
    var outcome = event.type === "decision" ? OUTCOME_CLASS[event.payload && event.payload.outcome] : "";
    var row = el("div", "ev " + (EVENT_CLASS[event.type] || ""));
    var when = typeof event.ts === "string" && event.ts.length >= 23 ? event.ts.slice(11, 23) : "";
    add(row, el("span", "t", when), el("span", "what " + (outcome || ""), describe(event)));
    return row;
  }

  function drawFeed() {
    var rows = state.feed.slice().reverse().map(eventRow);
    put(byId("feed"), rows.length ? rows : empty("Waiting for activity."));
  }

  // ---- drawing everything ---------------------------------------------------------------------------------------

  function drawLists(snap) {
    paint("queue", [snap.queue, state.open, words], function () { return drawQueue(snap.queue); });
    paint("handoffs", [snap.handoffs, state.open, words], function () { return drawHandoffs(snap.handoffs); });
  }

  function drawPack(pack) {
    if (!pack || typeof pack.words !== "object" || !pack.words) { return; }
    words = pack.words;
    var title = String(pack.title || "") + " bots";
    document.title = title + " - live dashboard";
    byId("app-title").textContent = title;
    byId("requests-title").textContent = cap(words.requests);
  }

  function draw(snap) {
    state.snapshot = snap;
    drawPack(snap.pack);
    state.pollMs = Math.min(Math.max(snap.poll_ms || 1000, 250), 5000);
    drawHeader(snap);
    paint("run", snap.run, drawRun);
    paint("bots", snap.bots, drawBots);
    drawLists(snap);
    paint("requests", [snap.requests, words], function () { return drawRequests(snap.requests); });
    paint("dnc", snap.dnc, drawDnc);
    paint("alerts", snap.alerts, drawAlerts);
    paint("runs", snap.runs, drawRuns);
    paint("traces", snap.traces, drawTraces);
    byId("queue-count").textContent = snap.queue.total_pending + " pending";
    byId("requests-count").textContent = snap.db.totals.requests > snap.requests.length ? "(newest " + snap.requests.length + " of " + snap.db.totals.requests + ")" : "(" + snap.requests.length + ")";
    byId("handoffs-count").textContent = "(" + snap.db.totals.handoffs + ")";
    byId("dnc-count").textContent = snap.db.totals.dnc > snap.dnc.length ? "(newest " + snap.dnc.length + " of " + snap.db.totals.dnc + ")" : "(" + snap.dnc.length + ")";
    byId("alerts-count").textContent = "(" + snap.alerts.length + ")";
  }

  // ---- polling ------------------------------------------------------------------------------------------------------

  function checked(response) {
    if (!response.ok) { throw new Error("status " + response.status); }
    return response.json();
  }

  function onActivity(data) {
    var again = data.more;
    if (data.reset) { // the log is a new one (a reset): its events come from its first, and the old feed goes
      state.feed = [];
      state.after = 0;
    } else if (data.last_seq < state.after) { // a shorter log with the same name: ask again from the start
      state.feed = [];
      state.after = 0;
      again = true;
    }
    state.stream = data.stream || null;
    if (data.events.length) {
      state.feed = state.feed.concat(data.events).slice(-FEED_MAX);
      state.after = data.events[data.events.length - 1].seq;
    } else if (state.after === null) {
      state.after = 0;
    }
    drawFeed();
    return again;
  }

  function streamQuery() {
    return state.stream ? "&stream=" + encodeURIComponent(state.stream) : "";
  }

  function pollActivity(depth) {
    return fetch("/api/activity?after=" + state.after + streamQuery(), { cache: "no-store" }).then(checked).then(function (data) {
      if (onActivity(data) && depth < 5) { return pollActivity(depth + 1); }
      return null;
    });
  }

  function poll() {
    return fetch("/api/snapshot", { cache: "no-store" }).then(checked).then(function (snap) {
      state.connected = true;
      if (state.after === null) {
        state.after = Math.max(0, snap.activity.last_seq - FIRST_FEED);
        state.stream = snap.activity.stream || null;
      }
      draw(snap);
      return pollActivity(0);
    });
  }

  function loop() {
    var began = Date.now();
    poll().catch(function () {
      state.connected = false;
      if (state.snapshot) { drawHeader(state.snapshot); } else { put(byId("chips"), [chip("disconnected, retrying", "bad")]); }
    }).then(function () {
      window.setTimeout(loop, Math.max(100, state.pollMs - (Date.now() - began)));
    });
  }

  loop();
}());
