function bridgeRequest(path, method = "GET", body = null) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage({ type: "BRIDGE_REQUEST", path, method, body }, (resp) => {
      if (chrome.runtime.lastError) {
        resolve({ ok: false, offline: true, error: chrome.runtime.lastError.message });
        return;
      }
      resolve(resp || { ok: false, offline: true });
    });
  });
}

async function getActiveTab() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  return tabs[0] || null;
}

function escapeHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function setActionMsg(text) {
  const el = document.getElementById("actionMsg");
  if (el) el.textContent = text || "";
}

async function ensureContentScript(tabId) {
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["content.js"]
    });
    return true;
  } catch (err) {
    setActionMsg(`Cannot attach to tab: ${err.message || err}`);
    return false;
  }
}

function sendToTab(tabId, msg) {
  return new Promise((resolve) => {
    chrome.tabs.sendMessage(tabId, msg, (resp) => {
      if (chrome.runtime.lastError) {
        resolve({ ok: false, missingReceiver: true, reason: chrome.runtime.lastError.message });
        return;
      }
      resolve(resp || { ok: false, reason: "No response from page" });
    });
  });
}

async function refresh() {
  const badge = document.getElementById("bridgeBadge");
  const loopInfo = document.getElementById("loopInfo");
  const pinInfo = document.getElementById("pinInfo");
  const toggleBtn = document.getElementById("toggleBtn");

  const [resp, cfg, tab] = await Promise.all([
    bridgeRequest("/status", "GET"),
    chrome.storage.local.get(["enabled", "pinnedPath"]),
    getActiveTab()
  ]);

  if (!resp.ok || resp.offline) {
    badge.textContent = "Offline";
    badge.className = "badge off";
    loopInfo.innerHTML =
      '<div class="muted">Local bridge not running.<br/>Run <code>start-bridge.bat</code> in <code>gembridge-loop</code>.</div>';
  } else {
    badge.textContent = "Connected";
    badge.className = "badge ok";
    const d = resp.data || {};
    const status = d.status || "IDLE";
    if (status === "IDLE") {
      loopInfo.innerHTML = '<div><b>Status:</b> IDLE</div><div class="muted">No active loop in SQLite.</div>';
    } else {
      const iter = d.max_iterations ? `${d.iteration}/${d.max_iterations}` : `${d.iteration} (open)`;
      const extra =
        status === "SLEEPING" && d.sleep_until
          ? `<div class="muted">Sleeping until ${escapeHtml(d.sleep_until)}</div>`
          : status === "BUSY" && d.locked_until
            ? `<div class="muted">Busy until ${escapeHtml(d.locked_until)}</div>`
            : "";
      loopInfo.innerHTML = `
        <div><b>${escapeHtml(d.title || d.loop_id)}</b></div>
        <div class="muted">Status: <b>${escapeHtml(status)}</b> · Mode: ${escapeHtml(d.mode)} · Iter: ${escapeHtml(iter)}</div>
        ${extra}
      `;
    }
  }

  const enabled = Boolean(cfg.enabled);
  const pinnedPath = String(cfg.pinnedPath || "");
  if (enabled) {
    pinInfo.textContent = `Auto-continue: ON (${pinnedPath || "no chat pinned"})`;
    toggleBtn.textContent = "Pause Auto-Continue";
    toggleBtn.className = "secondary";
  } else {
    pinInfo.textContent = "Auto-continue: OFF";
    toggleBtn.textContent = "Attach This Chat";
    toggleBtn.className = "primary";
  }

  const onGemini = Boolean(tab && tab.url && tab.url.startsWith("https://gemini.google.com/"));
  toggleBtn.disabled = !enabled && !onGemini;
}

document.getElementById("toggleBtn").addEventListener("click", async () => {
  const cfg = await chrome.storage.local.get(["enabled"]);
  if (cfg.enabled) {
    await chrome.storage.local.set({ enabled: false, pinnedPath: "" });
    setActionMsg("Paused auto-continue.");
  } else {
    const tab = await getActiveTab();
    if (!tab || !tab.id) return;
    await ensureContentScript(tab.id);
    let pathname = "";
    if (tab.url) {
      try {
        pathname = new URL(tab.url).pathname;
      } catch {}
    }
    await chrome.storage.local.set({ enabled: true, pinnedPath: pathname });
    setActionMsg("Attached to this chat!");
  }
  await refresh();
});

document.getElementById("nudgeBtn").addEventListener("click", async () => {
  const tab = await getActiveTab();
  if (!tab || !tab.id) {
    setActionMsg("No active Gemini tab.");
    return;
  }
  setActionMsg("Sending...");
  let res = await sendToTab(tab.id, { type: "SEND_NOW" });
  if (res.missingReceiver) {
    const injected = await ensureContentScript(tab.id);
    if (injected) {
      res = await sendToTab(tab.id, { type: "SEND_NOW" });
    }
  }
  setActionMsg(res.ok ? "Sent!" : res.reason || "Could not send.");
});

document.getElementById("stopBtn").addEventListener("click", async () => {
  await bridgeRequest("/stop", "POST", { reason: "Stopped from Chrome extension popup" });
  await chrome.storage.local.set({ enabled: false, pinnedPath: "" });
  await refresh();
});

refresh();
