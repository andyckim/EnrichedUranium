"""Server-rendered org-insights dashboard.

Single-string template, no Jinja, no static folder — the dashboard ships as
a self-contained unit.

AUTH IS DEFERRED (token-only cutover). This page's own auth (the ?sf_id= gate)
and its embedded JS still use the legacy X-Salesforce-Id header to call the
/api/admin/* JSON endpoints. Under token-only auth those endpoints now require a
session token + is_admin (via the before_request gate), so the header-based
fetches here will 401 - the dashboard is NOT functional until a focused
first-party admin-login follow-up lands. Until then this page is INTERNAL-ONLY
and MUST be network/edge-restricted (see docs/deploy.md). Left in place, not
deleted, so the follow-up has a starting point; do not invest in making the
header path work.
"""

from flask import Blueprint, Response, request

from ._admin_guard import _require_admin

bp = Blueprint("admin_dashboard", __name__)


@bp.route("/admin/dashboard", methods=["GET"])
def admin_dashboard():
    """Server-rendered dashboard. Auth-gates via ?sf_id=… ; the embedded JS
    re-uses that sf_id as X-Salesforce-Id when calling the JSON endpoints,
    so each fetch independently re-validates admin."""
    sf_id = request.args.get("sf_id", "")
    user, err = _require_admin(sf_id)
    if err:
        # Return the error response status to keep behavior consistent with the API.
        return err

    html = _DASHBOARD_HTML.replace("__SF_ID__", sf_id).replace(
        "__ORG_ID__", user["organization_id"],
    ).replace(
        "__DISPLAY_NAME__", (user.get("display_name") or user.get("username") or sf_id),
    )
    return Response(html, mimetype="text/html")


_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Quopilot — Org Insights</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<style>
  :root {
    --bg: #0F1115; --card: #1A1D24; --border: #2A2E38;
    --fg: #E6E9EF; --muted: #8A94A0; --blue: #4DA3FF; --accent: #FFD166;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: var(--bg); color: var(--fg); }
  header { padding: 18px 28px; border-bottom: 1px solid var(--border);
           display: flex; align-items: baseline; justify-content: space-between; }
  header h1 { margin: 0; font-size: 18px; font-weight: 700; }
  header .meta { color: var(--muted); font-size: 13px; }
  main { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; padding: 16px 28px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 16px; }
  .card.full { grid-column: 1 / -1; }
  .card h2 { margin: 0 0 12px; font-size: 14px; font-weight: 600; color: var(--muted);
             text-transform: uppercase; letter-spacing: 0.5px; }
  .controls { display: flex; gap: 8px; align-items: center; margin-bottom: 12px; }
  select, button { background: var(--bg); color: var(--fg); border: 1px solid var(--border);
                   border-radius: 6px; padding: 6px 10px; font-size: 13px; }
  button { cursor: pointer; }
  button:hover { border-color: var(--blue); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.4px; }
  tr:last-child td { border-bottom: none; }
  td.num { text-align: right; font-variant-numeric: tabular-nums; color: var(--accent); }
  tr.clickable { cursor: pointer; }
  tr.clickable:hover { background: rgba(77, 163, 255, 0.08); }
  .empty { padding: 24px; text-align: center; color: var(--muted); font-size: 13px; }
  canvas { max-height: 280px; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Quopilot — Org Insights</h1>
    <div class="meta">org <code>__ORG_ID__</code> · admin <code>__DISPLAY_NAME__</code></div>
  </div>
  <div class="controls">
    <label class="meta" for="days">Window:</label>
    <select id="days">
      <option value="7">Last 7 days</option>
      <option value="30" selected>Last 30 days</option>
      <option value="90">Last 90 days</option>
    </select>
    <button id="refresh">Refresh</button>
  </div>
</header>
<main>
  <section class="card">
    <h2>Top Rules</h2>
    <table id="rules-table">
      <thead><tr><th>Rule</th><th>Events</th><th>Reps</th></tr></thead>
      <tbody></tbody>
    </table>
  </section>

  <section class="card">
    <h2>Top Reps</h2>
    <table id="users-table">
      <thead><tr><th>Rep</th><th>Events</th><th>Distinct rules</th></tr></thead>
      <tbody></tbody>
    </table>
  </section>

  <section class="card full">
    <h2>Top Branches <span class="meta">— specific OR-branches firing within rules</span></h2>
    <table id="branches-table">
      <thead><tr>
        <th>Rule</th>
        <th>Branch</th>
        <th>Description</th>
        <th>Events</th>
        <th>Reps</th>
      </tr></thead>
      <tbody></tbody>
    </table>
  </section>

  <section class="card full">
    <h2>Where Determinism Is Weak
        <span class="meta">— branches the deterministic describer keeps failing on</span></h2>
    <table id="fallback-table">
      <thead><tr>
        <th>Rule</th>
        <th>Branch</th>
        <th>Fallbacks</th>
        <th class="rate-col">Rate</th>
        <th>Top reason</th>
        <th>Rejected deterministic text</th>
        <th>Sample LLM rewrite</th>
      </tr></thead>
      <tbody></tbody>
    </table>
  </section>

  <section class="card">
    <h2>Top Functions Feeding the LLM</h2>
    <table id="features-table">
      <thead><tr><th>Function</th><th>Fallbacks</th><th>Rules</th></tr></thead>
      <tbody></tbody>
    </table>
  </section>

  <section class="card">
    <h2>Fallback Reasons</h2>
    <table id="reasons-table">
      <thead><tr><th>Reason</th><th>Fallbacks</th><th>Rules</th></tr></thead>
      <tbody></tbody>
    </table>
  </section>

  <section class="card full">
    <h2>Daily Volume <span id="ts-rule" class="meta"></span></h2>
    <canvas id="ts-chart"></canvas>
  </section>
</main>

<script>
const SF_ID = "__SF_ID__";

function fetchJSON(path) {
  return fetch(path, { headers: { "X-Salesforce-Id": SF_ID } })
    .then(r => r.ok ? r.json() : Promise.reject(r.statusText));
}

function days() { return document.getElementById("days").value; }
function fmtTs(s) { if (!s) return ""; return new Date(s).toLocaleDateString(); }

let chart = null;

async function loadRules() {
  const tbody = document.querySelector("#rules-table tbody");
  tbody.innerHTML = "";
  try {
    const data = await fetchJSON(`/api/admin/top-rules?days=${days()}`);
    if (!data.rules.length) {
      tbody.innerHTML = '<tr><td colspan="3" class="empty">No events yet — try the extension on Salesforce first.</td></tr>';
      return;
    }
    for (const r of data.rules) {
      const tr = document.createElement("tr");
      tr.className = "clickable";
      tr.innerHTML = `<td>${r.rule_name}</td><td class="num">${r.count}</td><td class="num">${r.unique_users}</td>`;
      tr.addEventListener("click", () => loadTimeseries(r.rule_name));
      tbody.appendChild(tr);
    }
    if (data.rules[0]) loadTimeseries(data.rules[0].rule_name);
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="3" class="empty">Error: ${e}</td></tr>`;
  }
}

async function loadUsers() {
  const tbody = document.querySelector("#users-table tbody");
  tbody.innerHTML = "";
  try {
    const data = await fetchJSON(`/api/admin/top-users?days=${days()}`);
    if (!data.users.length) {
      tbody.innerHTML = '<tr><td colspan="3" class="empty">No rep activity yet.</td></tr>';
      return;
    }
    for (const u of data.users) {
      const name = u.display_name || u.email || u.salesforce_user_id;
      const tr = document.createElement("tr");
      tr.innerHTML = `<td title="${u.salesforce_user_id}">${name}</td>`
                   + `<td class="num">${u.count}</td>`
                   + `<td class="num">${u.unique_rules}</td>`;
      tbody.appendChild(tr);
    }
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="3" class="empty">Error: ${e}</td></tr>`;
  }
}

function renderChart(labels, counts, suffix) {
  document.getElementById("ts-rule").textContent = suffix ? `· ${suffix}` : "";
  const ctx = document.getElementById("ts-chart");
  if (chart) chart.destroy();
  chart = new Chart(ctx, {
    type: "line",
    data: { labels, datasets: [{ label: "Events", data: counts, borderColor: "#4DA3FF",
            backgroundColor: "rgba(77,163,255,0.15)", fill: true, tension: 0.25 }] },
    options: { plugins: { legend: { display: false } },
               scales: { x: { ticks: { color: "#8A94A0" }, grid: { color: "#2A2E38" } },
                         y: { beginAtZero: true, ticks: { color: "#8A94A0" }, grid: { color: "#2A2E38" } } } }
  });
}

async function loadTimeseries(rule) {
  if (!rule) { document.getElementById("ts-rule").textContent = ""; return; }
  try {
    const data = await fetchJSON(`/api/admin/rule-timeseries?rule=${encodeURIComponent(rule)}&days=${days()}`);
    renderChart(data.points.map(p => p.date), data.points.map(p => p.count), rule);
  } catch (e) {
    console.warn("rule timeseries failed:", e);
  }
}

async function loadBranchTimeseries(rule, branchIndex) {
  try {
    const data = await fetchJSON(
      `/api/admin/branch-timeseries?rule=${encodeURIComponent(rule)}&branch=${branchIndex}&days=${days()}`
    );
    renderChart(data.points.map(p => p.date), data.points.map(p => p.count),
                `${rule} · branch ${branchIndex}`);
  } catch (e) {
    console.warn("branch timeseries failed:", e);
  }
}

async function loadBranches() {
  const tbody = document.querySelector("#branches-table tbody");
  tbody.innerHTML = "";
  try {
    const data = await fetchJSON(`/api/admin/top-branches?days=${days()}`);
    if (!data.branches.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="empty">No branch-level data yet — events recorded before this feature shipped will not appear here.</td></tr>';
      return;
    }
    for (const b of data.branches) {
      const tr = document.createElement("tr");
      tr.className = "clickable";
      const desc = b.description || "(no description recorded)";
      const truncated = desc.length > 90 ? desc.slice(0, 87) + "…" : desc;
      tr.innerHTML = `<td>${b.rule_name}</td>`
                   + `<td class="num">#${b.branch_index}</td>`
                   + `<td title="${desc.replace(/"/g, '&quot;')}">${truncated}</td>`
                   + `<td class="num">${b.count}</td>`
                   + `<td class="num">${b.unique_users}</td>`;
      tr.addEventListener("click", () => loadBranchTimeseries(b.rule_name, b.branch_index));
      tbody.appendChild(tr);
    }
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="5" class="empty">Error: ${e}</td></tr>`;
  }
}

function esc(s) { return String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;"); }

function cell(text, max) {
  const full = text || "—";
  const short = full.length > max ? full.slice(0, max - 3) + "…" : full;
  return `<td title="${esc(full).replace(/"/g, '&quot;')}">${esc(short)}</td>`;
}

// Per-branch fallback RATE comes from error_events.top_branches, which only
// carries `fallback_rate` once the sibling PR lands. Until then this map stays
// empty and the Rate column is hidden — the ranking works on volume alone, so
// a missing rate must degrade silently, never error.
async function loadFallbackRates() {
  try {
    const data = await fetchJSON(`/api/admin/top-branches?days=${days()}`);
    const map = new Map();
    for (const b of (data.branches || [])) {
      if (typeof b.fallback_rate === "number") {
        map.set(`${b.rule_name}::${b.branch_index}`, b.fallback_rate);
      }
    }
    return map;
  } catch (e) {
    console.warn("fallback rates unavailable:", e);
    return new Map();
  }
}

async function loadFallbackBranches() {
  const tbody = document.querySelector("#fallback-table tbody");
  tbody.innerHTML = "";
  const [rates, data] = await Promise.all([
    loadFallbackRates(),
    fetchJSON(`/api/admin/top-fallback-branches?days=${days()}`).catch(e => ({ error: e })),
  ]);
  // Hide the Rate column entirely when no rate data exists yet.
  const showRate = rates.size > 0;
  for (const el of document.querySelectorAll("#fallback-table .rate-col")) {
    el.style.display = showRate ? "" : "none";
  }
  const cols = showRate ? 7 : 6;

  if (data.error) {
    tbody.innerHTML = `<tr><td colspan="${cols}" class="empty">Error: ${esc(data.error)}</td></tr>`;
    return;
  }
  const branches = data.branches || [];
  if (!branches.length) {
    tbody.innerHTML = `<tr><td colspan="${cols}" class="empty">No LLM fallbacks recorded — the deterministic describer is handling everything seen so far.</td></tr>`;
    return;
  }
  for (const b of branches) {
    const tr = document.createElement("tr");
    const rate = rates.get(`${b.rule_name}::${b.branch_index}`);
    const rateCell = showRate
      ? `<td class="num rate-col">${typeof rate === "number" ? (rate * 100).toFixed(0) + "%" : "—"}</td>`
      : "";
    const llm = b.llm_status === "ok" ? b.llm_description
              : `(${b.llm_status || "no rewrite"})`;
    tr.innerHTML = `<td>${esc(b.rule_name)}</td>`
                 + `<td class="num">#${esc(b.branch_index)}</td>`
                 + `<td class="num">${esc(b.count)}</td>`
                 + rateCell
                 + `<td>${esc(b.top_reason || "—")}</td>`
                 + cell(b.rejected_description, 70)
                 + cell(llm, 70);
    tbody.appendChild(tr);
  }
}

async function loadSimpleTable(sel, path, key, nameField, colspan, emptyMsg) {
  const tbody = document.querySelector(`${sel} tbody`);
  tbody.innerHTML = "";
  try {
    const data = await fetchJSON(`${path}?days=${days()}`);
    const rows = data[key] || [];
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="${colspan}" class="empty">${emptyMsg}</td></tr>`;
      return;
    }
    for (const r of rows) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${esc(r[nameField] || "—")}</td>`
                   + `<td class="num">${esc(r.count)}</td>`
                   + `<td class="num">${esc(r.unique_rules)}</td>`;
      tbody.appendChild(tr);
    }
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="${colspan}" class="empty">Error: ${esc(e)}</td></tr>`;
  }
}

function refreshAll() {
  loadRules();
  loadUsers();
  loadBranches();
  loadFallbackBranches();
  loadSimpleTable("#features-table", "/api/admin/top-fallback-features", "features",
                  "function", 3, "No function-level fallbacks recorded.");
  loadSimpleTable("#reasons-table", "/api/admin/top-fallback-reasons", "reasons",
                  "reason", 3, "No fallback reasons recorded.");
}

document.getElementById("refresh").addEventListener("click", refreshAll);
document.getElementById("days").addEventListener("change", refreshAll);
refreshAll();
</script>
</body>
</html>
"""
