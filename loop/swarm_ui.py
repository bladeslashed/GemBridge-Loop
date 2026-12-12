#!/usr/bin/env python3
"""Self-contained local Swarm Dashboard (Board / Members / Mention Graph) served at /swarm."""

from __future__ import annotations

SWARM_UI_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>GemBridge Swarm Board</title>
<style>
  :root {
    --bg: #0f1117;
    --panel: #171b24;
    --panel-2: #1e2430;
    --border: #2a3242;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #38bdf8;
    --green: #4ade80;
    --amber: #fbbf24;
    --red: #f87171;
    --purple: #c084fc;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    height: 100vh;
    display: flex;
    flex-direction: column;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 12px 18px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 15px; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--accent); display: inline-block; }
  .controls { display: flex; align-items: center; gap: 8px; }
  select, input, textarea, button {
    font-family: inherit;
    font-size: 13px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--panel-2);
    color: var(--text);
    padding: 6px 10px;
  }
  button { cursor: pointer; font-weight: 600; }
  button.primary { background: #0284c7; border-color: #0284c7; color: #fff; }
  button.danger { background: #991b1b; border-color: #991b1b; color: #fff; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .tabs {
    display: flex;
    gap: 6px;
    padding: 10px 18px 0;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
  }
  .tab {
    padding: 8px 14px;
    border: none;
    border-bottom: 2px solid transparent;
    border-radius: 6px 6px 0 0;
    background: transparent;
    color: var(--muted);
    font-weight: 600;
  }
  .tab.active { color: var(--accent); border-bottom-color: var(--accent); background: rgba(56,189,248,0.08); }
  main { flex: 1; overflow: auto; padding: 16px 18px; max-width: 1120px; width: 100%; margin: 0 auto; }
  .goal-bar {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 14px;
    margin-bottom: 14px;
    font-size: 13px;
    display: flex;
    justify-content: space-between;
    gap: 12px;
    align-items: center;
  }
  .pill {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.02em;
  }
  .st-ACTIVE { background: rgba(56,189,248,0.18); color: var(--accent); }
  .st-BUSY { background: rgba(192,132,252,0.18); color: var(--purple); }
  .st-WAITING { background: rgba(251,191,36,0.16); color: var(--amber); }
  .st-SPAWNING { background: rgba(74,222,128,0.16); color: var(--green); }
  .st-KILLED, .st-STOPPED { background: rgba(248,113,113,0.16); color: var(--red); }
  .st-DONE { background: rgba(74,222,128,0.2); color: var(--green); }
  .post {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 11px 14px;
    margin-bottom: 10px;
  }
  .post-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; font-size: 12px; }
  .author { font-weight: 700; color: var(--accent); }
  .kind { font-size: 11px; color: var(--muted); background: var(--panel-2); padding: 1px 6px; border-radius: 4px; margin-left: 6px; }
  .post-body { white-space: pre-wrap; line-height: 1.48; font-size: 13px; }
  .mention { color: #7dd3fc; font-weight: 600; }
  .composer {
    display: flex;
    gap: 8px;
    padding: 12px 18px;
    background: var(--panel);
    border-top: 1px solid var(--border);
  }
  .composer input { flex: 1; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 12px; }
  .member-card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px 14px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .member-head { display: flex; justify-content: space-between; align-items: center; }
  .muted { color: var(--muted); font-size: 12px; }
  .graph-wrap {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 14px;
    text-align: center;
  }
  .scrubber { display: flex; align-items: center; gap: 10px; margin-top: 10px; justify-content: center; }
  .empty { text-align: center; padding: 48px 16px; color: var(--muted); }
</style>
</head>
<body>
<header>
  <div class="brand"><span class="dot"></span> GemBridge Swarm</div>
  <div class="controls">
    <select id="swarmSelect"></select>
    <button id="doneBtn" class="primary">Mark Done</button>
    <button id="stopBtn" class="danger">Stop Swarm</button>
  </div>
</header>

<div class="tabs">
  <button class="tab active" data-tab="board">Board</button>
  <button class="tab" data-tab="members">Members</button>
  <button class="tab" data-tab="graph">Graph Replay</button>
</div>

<main>
  <div id="goalBar" class="goal-bar" style="display:none;"></div>
  <section id="tab-board"></section>
  <section id="tab-members" style="display:none;"></section>
  <section id="tab-graph" style="display:none;"></section>
</main>

<form class="composer" id="postForm">
  <select id="postAs" style="width:130px;">
    <option value="user">@user</option>
    <option value="coordinator">@coordinator</option>
  </select>
  <input id="postInput" type="text" placeholder="Steer the swarm: e.g. @verifier also run integration tests" autocomplete="off" />
  <button type="submit" class="primary">Post</button>
</form>

<script>
let activeTab = "board";
let selectedSwarmId = "";
let state = null;
let replayLimit = null;
let isScrubbing = false;
let pollInFlight = false;

window.addEventListener("pointerup", () => { isScrubbing = false; });
window.addEventListener("pointercancel", () => { isScrubbing = false; });

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function safeClass(s) {
  return String(s ?? "").replace(/[^A-Za-z0-9_-]/g, "");
}

function highlightMentions(text) {
  return esc(text).replace(/(^|[^A-Za-z0-9_])(@[A-Za-z0-9][A-Za-z0-9_-]{0,31})/g, '$1<span class="mention">$2</span>');
}

async function api(path, method = "GET", body = null) {
  const res = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined
  });
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = { ok: false, error: `HTTP ${res.status}` };
  }
  if (!res.ok && data && typeof data === "object" && data.ok !== false) {
    data.ok = false;
    data.error = data.error || `HTTP ${res.status}`;
  }
  return data;
}

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    isScrubbing = false;
    activeTab = btn.dataset.tab;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b === btn));
    ["board", "members", "graph"].forEach((t) => {
      document.getElementById("tab-" + t).style.display = t === activeTab ? "block" : "none";
    });
    render();
  });
});

function renderBoard(posts) {
  const el = document.getElementById("tab-board");
  if (!state?.swarm) {
    el.innerHTML = '<div class="empty">No swarm yet. Ask Gemini with <code>@gembridge-swarm</code> to start one.</div>';
    return;
  }
  if (!posts.length) {
    el.innerHTML = '<div class="empty">Board is empty.</div>';
    return;
  }
  el.innerHTML = posts.map((p) => `
    <div class="post">
      <div class="post-head">
        <div><span class="author">@${esc(p.author)}</span><span class="kind">${esc(p.kind)}</span></div>
        <div class="muted">#${esc(p.id)} · ${esc(p.created_at)}</div>
      </div>
      <div class="post-body">${highlightMentions(p.body)}</div>
    </div>
  `).join("");
}

function renderMembers(members) {
  const el = document.getElementById("tab-members");
  if (!state?.swarm) { el.innerHTML = '<div class="empty">No active swarm.</div>'; return; }
  el.innerHTML = '<div class="grid">' + members.map((m) => `
    <div class="member-card">
      <div class="member-head">
        <div><b>@${esc(m.handle)}</b> <span class="muted">(${esc(m.role)})</span></div>
        <span class="pill st-${safeClass(m.status)}">${esc(m.status)}</span>
      </div>
      <div class="muted">Account: <b>${esc(m.account_slot)}</b> · Unread: ${esc(m.unread_hint)}</div>
      ${m.branch ? `<div class="muted">Branch: <code>${esc(m.branch)}</code></div>` : ""}
      ${m.owned_paths?.length ? `<div class="muted">Owns: ${esc(m.owned_paths.join(", "))}</div>` : ""}
      ${m.brief ? `<div style="font-size:12px;margin-top:4px;">${esc(m.brief)}</div>` : ""}
      ${m.role !== "coordinator" && m.status !== "KILLED" ? `<div style="margin-top:6px;"><button class="danger" data-kill-handle="${esc(m.handle)}">Kill @${esc(m.handle)}</button></div>` : ""}
    </div>
  `).join("") + '</div>';
  el.querySelectorAll("button[data-kill-handle]").forEach((btn) => {
    btn.addEventListener("click", () => killMember(btn.dataset.killHandle));
  });
}

function renderGraph(members, posts) {
  const el = document.getElementById("tab-graph");
  if (!state?.swarm) { el.innerHTML = '<div class="empty">No swarm to graph.</div>'; return; }
  const maxStep = posts.length;
  const step = replayLimit === null ? maxStep : Math.min(replayLimit, maxStep);
  const sliced = posts.slice(0, step);

  const handles = Array.from(new Set([
    ...members.map((m) => m.handle),
    ...sliced.map((p) => p.author)
  ]));
  const W = 720, H = 380, cx = W / 2, cy = H / 2, R = 135;
  const pos = {};
  handles.forEach((h, i) => {
    const a = (2 * Math.PI * i) / Math.max(1, handles.length) - Math.PI / 2;
    pos[h] = { x: cx + R * Math.cos(a), y: cy + R * Math.sin(a) };
  });

  const memberByHandle = new Map(members.map((m) => [m.handle, m]));
  const workerHandles = members
    .filter((m) => m.role !== "coordinator" && m.role !== "monitor")
    .map((m) => m.handle);

  const edgeMap = new Map();
  for (const p of sliced) {
    for (const dst of (p.mentions || [])) {
      let targets = [];
      if (dst === "all") {
        targets = handles.filter((h) => h !== p.author);
      } else if (dst === "workers") {
        targets = workerHandles.filter((h) => h !== p.author);
      } else if (pos[dst]) {
        targets = [dst];
      }
      for (const t of targets) {
        if (t === p.author) continue;
        const k = p.author + "\u0000" + t;
        edgeMap.set(k, (edgeMap.get(k) || 0) + 1);
      }
    }
  }

  let edgesSvg = "";
  for (const [k, cnt] of edgeMap.entries()) {
    const [a, b] = k.split("\u0000");
    const p1 = pos[a], p2 = pos[b];
    if (!p1 || !p2) continue;
    const mx = (p1.x + p2.x) / 2, my = (p1.y + p2.y) / 2;
    edgesSvg += `<line x1="${p1.x}" y1="${p1.y}" x2="${p2.x}" y2="${p2.y}" stroke="#38bdf8" stroke-opacity="0.55" stroke-width="${Math.min(5, 1 + cnt)}" marker-end="url(#arrow)" />`;
    edgesSvg += `<text x="${mx}" y="${my - 4}" fill="#94a3b8" font-size="11" text-anchor="middle">${cnt}</text>`;
  }

  const colorMap = { ACTIVE: "#38bdf8", BUSY: "#c084fc", WAITING: "#fbbf24", SPAWNING: "#4ade80", KILLED: "#f87171" };
  let nodesSvg = handles.map((h) => {
    const p = pos[h];
    const m = memberByHandle.get(h);
    const col = colorMap[m?.status] || "#94a3b8";
    return `
      <circle cx="${p.x}" cy="${p.y}" r="24" fill="#171b24" stroke="${col}" stroke-width="2.5" />
      <text x="${p.x}" y="${p.y + 4}" fill="#e6edf3" font-size="11" font-weight="700" text-anchor="middle">@${esc(h)}</text>
    `;
  }).join("");

  const lastPost = sliced[sliced.length - 1];
  const svgHtml = `
    <svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" style="max-width:100%;height:auto;">
      <defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="26" refY="3" orient="auto"><path d="M0,0 L0,6 L7,3 z" fill="#38bdf8"/></marker></defs>
      ${edgesSvg}
      ${nodesSvg}
    </svg>
  `;
  const captionHtml = lastPost
    ? `#${esc(lastPost.id)} @${esc(lastPost.author)}: ${esc(String(lastPost.body ?? "").slice(0, 140))}`
    : "";

  let svgWrap = el.querySelector("#graphSvgWrap");
  let stepLabel = el.querySelector("#replayStepLabel");
  let range = el.querySelector("#replayRange");
  let caption = el.querySelector("#replayCaption");

  if (!svgWrap || !range) {
    el.innerHTML = `
      <div class="graph-wrap">
        <div id="graphSvgWrap"></div>
        <div class="scrubber">
          <span class="muted" id="replayStepLabel"></span>
          <input type="range" min="0" max="${maxStep}" value="${step}" id="replayRange" style="width:260px;" />
          <button id="replayLiveBtn">Live</button>
        </div>
        <div class="muted" id="replayCaption" style="margin-top:8px;"></div>
      </div>
    `;
    svgWrap = el.querySelector("#graphSvgWrap");
    stepLabel = el.querySelector("#replayStepLabel");
    range = el.querySelector("#replayRange");
    caption = el.querySelector("#replayCaption");
    range.addEventListener("pointerdown", () => { isScrubbing = true; });
    range.addEventListener("pointerup", () => { isScrubbing = false; });
    range.addEventListener("change", () => { isScrubbing = false; });
    range.addEventListener("input", (e) => {
      replayLimit = Number(e.target.value);
      renderGraph(state?.members || members, state?.posts || posts);
    });
    const liveBtn = el.querySelector("#replayLiveBtn");
    if (liveBtn) {
      liveBtn.addEventListener("click", () => {
        isScrubbing = false;
        replayLimit = null;
        renderGraph(state?.members || members, state?.posts || posts);
      });
    }
  }

  svgWrap.innerHTML = svgHtml;
  if (stepLabel) stepLabel.textContent = `Replay post: ${step}/${maxStep}`;
  range.max = String(maxStep);
  if (!isScrubbing) range.value = String(step);
  if (caption) caption.innerHTML = captionHtml;
}

function render() {
  const goalBar = document.getElementById("goalBar");
  const doneBtn = document.getElementById("doneBtn");
  const stopBtn = document.getElementById("stopBtn");
  if (state?.swarm) {
    goalBar.style.display = "flex";
    goalBar.innerHTML = `
      <div><b>${esc(state.swarm.title)}</b> <span class="muted">(${esc(state.swarm.swarm_id)})</span><div class="muted">${esc(state.swarm.goal)}</div></div>
      <span class="pill st-${safeClass(state.swarm.status)}">${esc(state.swarm.status)}</span>
    `;
    const isAct = state.swarm.status === "ACTIVE";
    doneBtn.disabled = !isAct;
    stopBtn.disabled = !isAct;
  } else {
    goalBar.style.display = "none";
    doneBtn.disabled = true;
    stopBtn.disabled = true;
  }
  const posts = state?.posts || [];
  const members = state?.members || [];
  if (activeTab === "board") renderBoard(posts);
  else if (activeTab === "members") renderMembers(members);
  else if (!isScrubbing) renderGraph(members, posts);
}

async function killMember(handle) {
  if (!state?.swarm) return;
  await api("/swarm/kill", "POST", { swarm_id: state.swarm.swarm_id, handle, reason: "Killed from Swarm UI" });
  await poll();
}
window.killMember = killMember;

document.getElementById("swarmSelect").addEventListener("change", (e) => {
  selectedSwarmId = e.target.value;
  replayLimit = null;
  poll();
});

document.getElementById("doneBtn").addEventListener("click", async () => {
  if (!state?.swarm) return;
  await api("/swarm/stop", "POST", { swarm_id: state.swarm.swarm_id, status: "DONE", reason: "Marked DONE from Swarm UI" });
  await poll();
});

document.getElementById("stopBtn").addEventListener("click", async () => {
  if (!state?.swarm) return;
  await api("/swarm/stop", "POST", { swarm_id: state.swarm.swarm_id, status: "STOPPED", reason: "Stopped from Swarm UI" });
  await poll();
});

document.getElementById("postForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = document.getElementById("postInput");
  const body = input.value.trim();
  if (!body || !state?.swarm) return;
  const handle = document.getElementById("postAs").value;
  const res = await api("/swarm/post", "POST", { swarm_id: state.swarm.swarm_id, handle, body, kind: "update" });
  if (res && res.ok) {
    input.value = "";
    await poll();
  } else if (res && res.error) {
    alert("Failed to post: " + res.error);
  }
});

async function poll() {
  if (pollInFlight) return;
  pollInFlight = true;
  try {
    const [listRes, stRes] = await Promise.all([
      api("/swarm/list"),
      api("/swarm/state" + (selectedSwarmId ? "?swarm_id=" + encodeURIComponent(selectedSwarmId) : ""))
    ]);
    const sel = document.getElementById("swarmSelect");
    const swarms = listRes.swarms || [];
    const curVal = selectedSwarmId || stRes?.swarm?.swarm_id || "";
    sel.innerHTML = swarms.length
      ? swarms.map((s) => `<option value="${esc(s.swarm_id)}" ${s.swarm_id === curVal ? "selected" : ""}>${esc(s.title)} (${esc(s.status)})</option>`).join("")
      : '<option value="">No swarms</option>';
    state = stRes;
    render();
  } catch {
  } finally {
    pollInFlight = false;
  }
}

poll();
setInterval(poll, 3000);
</script>
</body>
</html>
"""
