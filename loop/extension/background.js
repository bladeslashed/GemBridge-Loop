const BRIDGE_BASE = "http://127.0.0.1:8799";
const ALARM_NAME = "gembridge_loop_poll";

async function fetchBridge(path, method = "GET", body = null) {
  const payload = body ? JSON.stringify(body) : undefined;
  try {
    const res = await fetch(`${BRIDGE_BASE}${path}`, {
      method,
      headers: payload ? { "Content-Type": "application/json" } : {},
      body: payload
    });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, statusCode: res.status, data };
  } catch (err) {
    return { ok: false, offline: true, error: String(err?.message || err) };
  }
}

async function ensureAlarm() {
  try {
    const existing = await chrome.alarms.get(ALARM_NAME);
    if (!existing) {
      await chrome.alarms.create(ALARM_NAME, { periodInMinutes: 0.5 });
    }
  } catch {}
}

async function injectIntoOpenGeminiTabs() {
  try {
    const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
    for (const tab of tabs) {
      if (!tab.id) continue;
      chrome.scripting
        .executeScript({ target: { tabId: tab.id }, files: ["content.js"] })
        .catch(() => {});
    }
  } catch {}
}

function sendTabMessage(tabId, msg) {
  return new Promise((resolve) => {
    chrome.tabs.sendMessage(tabId, msg, (resp) => {
      if (chrome.runtime.lastError) {
        resolve({ ok: false, missingReceiver: true, error: chrome.runtime.lastError.message });
        return;
      }
      resolve(resp || { ok: false });
    });
  });
}

async function nudgePinnedTabIfReady() {
  const cfg = await chrome.storage.local.get(["enabled", "pinnedPath"]);
  const enabled = Boolean(cfg.enabled);
  const pinnedPath = String(cfg.pinnedPath || "");
  if (!enabled || !pinnedPath) return;

  const next = await fetchBridge("/next", "POST", {});
  if (!next.ok || !next.data?.should_send) return;

  const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
  const target = tabs.find((t) => {
    if (!t.id || !t.url) return false;
    try {
      return new URL(t.url).pathname === pinnedPath;
    } catch {
      return false;
    }
  });
  if (!target || !target.id) return;

  let res = await sendTabMessage(target.id, { type: "TRIGGER_TICK" });
  if (res.missingReceiver) {
    try {
      await chrome.scripting.executeScript({ target: { tabId: target.id }, files: ["content.js"] });
      await sendTabMessage(target.id, { type: "TRIGGER_TICK" });
    } catch {}
  }
}

chrome.runtime.onInstalled.addListener(() => {
  ensureAlarm();
  injectIntoOpenGeminiTabs();
});

chrome.runtime.onStartup.addListener(() => {
  ensureAlarm();
  injectIntoOpenGeminiTabs();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm?.name === ALARM_NAME) {
    nudgePinnedTabIfReady();
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || msg.type !== "BRIDGE_REQUEST") return false;
  ensureAlarm();

  const path = String(msg.path || "/status");
  const method = String(msg.method || "GET").toUpperCase();
  fetchBridge(path, method, msg.body || null).then((resp) => sendResponse(resp));
  return true;
});

ensureAlarm();
