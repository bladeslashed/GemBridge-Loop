importScripts("focus_queue.js");

const BRIDGE_BASE = "http://127.0.0.1:8799";
const ALARM_NAME = "gembridge_loop_poll";
const ACTIVE_COLOR = "#0ea5e9"; // Vivid Cyan-Blue for GemBridge

let pollInFlight = false;
let lastIconKey = "";
let bindingQueue = Promise.resolve();
const lastReloadByTab = new Map();
const lastReopenByPath = new Map();
const REOPEN_COOLDOWN_MS = 90000;

const focusQueue = new FocusQueue({
  getActiveTabId: async (windowId) => {
    const q = windowId != null ? { windowId, active: true } : { currentWindow: true, active: true };
    const activeTabs = await chrome.tabs.query(q);
    return activeTabs?.[0]?.id ?? null;
  },
  activateTab: async (tabId) => {
    await chrome.tabs.update(tabId, { active: true });
  },
  isTabHolding: async (tabId, windowId) => {
    try {
      const t = await chrome.tabs.get(tabId);
      if (!t || !t.active || (windowId != null && t.windowId !== windowId)) return false;
      if (!t.url || !t.url.startsWith("https://gemini.google.com/")) return false;
      const res = await sendOrInjectTabMessage(tabId, { type: "CHECK_CONFIRMATION" });
      return Boolean(res && res.waitingConfirmation);
    } catch {
      return false;
    }
  }
});

function isRealChatPath(p) {
  const norm = normalizeChatPath(p);
  return /^\/(?:u\/\d+\/)?(?:(?:app|tasks?)\/[A-Za-z0-9_-]{6,}|gem\/[A-Za-z0-9_-]+\/[A-Za-z0-9_-]{6,})$/.test(norm);
}

function pickTargetGeminiWindowId(tabs) {
  if (!Array.isArray(tabs) || tabs.length === 0) return undefined;
  const active = tabs.find((t) => t.active && t.windowId != null);
  if (active) return active.windowId;
  const first = tabs.find((t) => t.windowId != null);
  return first ? first.windowId : undefined;
}

async function reopenChatTabIfMissing(normPath, existingTabs = []) {
  if (!isRealChatPath(normPath)) return false;
  const prev = lastReopenByPath.get(normPath) || 0;
  if (Date.now() - prev < REOPEN_COOLDOWN_MS) return false;
  lastReopenByPath.set(normPath, Date.now());
  try {
    const windowId = pickTargetGeminiWindowId(existingTabs);
    const createOpts = {
      url: `https://gemini.google.com${normPath}`,
      active: false
    };
    if (windowId != null) createOpts.windowId = windowId;
    await chrome.tabs.create(createOpts);
    return true;
  } catch {
    return false;
  }
}

function normalizeChatPath(p) {
  const raw = String(p || "").split(/[?#]/)[0].replace(/\/+$/, "");
  return raw.replace(/^\/u\/0(?=\/|$)/, "") || "/";
}

function mergeBindingEntry(prev, next) {
  if (!prev) return next;
  if (!next) return prev;
  const prevBound = Boolean(prev.enabled && String(prev.loopId || "").trim());
  const nextBound = Boolean(next.enabled && String(next.loopId || "").trim());
  if (prevBound !== nextBound) return nextBound ? next : prev;
  if (Boolean(prev.enabled) !== Boolean(next.enabled)) return next.enabled ? next : prev;
  return (next.createdAt || 0) >= (prev.createdAt || 0) ? next : prev;
}

function runBindingOp(fn) {
  const next = bindingQueue.then(fn, fn);
  bindingQueue = next.catch(() => {});
  return next;
}

function updateBinding(chatPath, patch) {
  const targetPath = normalizeChatPath(chatPath || "");
  if (!targetPath || targetPath === "/") {
    return Promise.resolve(null);
  }
  return runBindingOp(async () => {
    const bindings = await getBindings();
    if (patch === null) {
      delete bindings[targetPath];
    } else {
      bindings[targetPath] = { ...(bindings[targetPath] || {}), ...(patch || {}) };
    }
    await chrome.storage.local.set({ bindings });
    return bindings;
  });
}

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

async function getBindings() {
  const raw = await chrome.storage.local.get(["bindings", "enabled", "pinnedPath"]);
  const rawB = raw.bindings && typeof raw.bindings === "object" ? raw.bindings : {};
  const bindings = {};
  let migrated = false;
  for (const [k, v] of Object.entries(rawB)) {
    const norm = normalizeChatPath(k);
    if (norm !== k) migrated = true;
    bindings[norm] = mergeBindingEntry(bindings[norm], v);
  }
  // One-time migration from legacy single-chat storage
  if (Object.keys(bindings).length === 0 && raw.enabled && raw.pinnedPath) {
    bindings[normalizeChatPath(raw.pinnedPath)] = {
      loopId: "",
      enabled: true,
      title: "",
      createdAt: Date.now()
    };
    await chrome.storage.local.set({ bindings, enabled: false, pinnedPath: "" });
  } else if (migrated) {
    await chrome.storage.local.set({ bindings });
  }
  return bindings;
}

function drawStatusIcon(size, bgColor) {
  const canvas = new OffscreenCanvas(size, size);
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;

  const pad = size * 0.04;
  const w = size - pad * 2;
  const r = size * 0.22;

  ctx.beginPath();
  ctx.moveTo(pad + r, pad);
  ctx.lineTo(pad + w - r, pad);
  ctx.quadraticCurveTo(pad + w, pad, pad + w, pad + r);
  ctx.lineTo(pad + w, pad + w - r);
  ctx.quadraticCurveTo(pad + w, pad + w, pad + w - r, pad + w);
  ctx.lineTo(pad + r, pad + w);
  ctx.quadraticCurveTo(pad, pad + w, pad, pad + w - r);
  ctx.lineTo(pad, pad + r);
  ctx.quadraticCurveTo(pad, pad, pad + r, pad);
  ctx.closePath();
  ctx.fillStyle = bgColor;
  ctx.fill();

  const cx = size / 2;
  const cy = size / 2;
  const rad = size * 0.25;
  ctx.strokeStyle = "#ffffff";
  ctx.fillStyle = "#ffffff";
  ctx.lineWidth = Math.max(2, size * 0.11);
  ctx.lineCap = "round";

  ctx.beginPath();
  ctx.arc(cx, cy, rad, 0.35, Math.PI - 0.3);
  ctx.stroke();

  ctx.beginPath();
  ctx.arc(cx, cy, rad, -Math.PI + 0.35, -0.3);
  ctx.stroke();

  const aSize = size * 0.14;
  ctx.beginPath();
  ctx.moveTo(cx + rad + aSize * 0.35, cy - aSize * 0.1);
  ctx.lineTo(cx + rad - aSize * 0.85, cy - aSize * 0.45);
  ctx.lineTo(cx + rad + aSize * 0.1, cy - aSize * 1.15);
  ctx.closePath();
  ctx.fill();

  ctx.beginPath();
  ctx.moveTo(cx - rad - aSize * 0.35, cy + aSize * 0.1);
  ctx.lineTo(cx - rad + aSize * 0.85, cy + aSize * 0.45);
  ctx.lineTo(cx - rad - aSize * 0.1, cy + aSize * 1.15);
  ctx.closePath();
  ctx.fill();

  ctx.beginPath();
  ctx.arc(cx, cy, size * 0.08, 0, Math.PI * 2);
  ctx.fill();

  return ctx.getImageData(0, 0, size, size);
}

async function updateActionVisual(status, offline = false, activeCount = 0) {
  let color = "#475569"; // IDLE slate
  let title = "GemBridge Loop Driver: IDLE";
  if (offline) {
    color = "#dc2626";
    title = "GemBridge Loop Driver: Bridge Offline";
  } else if (status === "ACTIVE") {
    color = ACTIVE_COLOR;
    title =
      activeCount > 1
        ? `GemBridge Loop Driver: ${activeCount} ACTIVE loops`
        : "GemBridge Loop Driver: ACTIVE";
  } else if (status === "SLEEPING" || status === "BUSY") {
    color = "#f59e0b";
    title = `GemBridge Loop Driver: ${status}`;
  }

  const badgeText = !offline && activeCount > 1 ? String(activeCount) : "";
  const key = `${color}|${title}|${badgeText}`;
  if (key === lastIconKey) return;
  lastIconKey = key;

  try {
    if (typeof OffscreenCanvas !== "undefined") {
      const i16 = drawStatusIcon(16, color);
      const i32 = drawStatusIcon(32, color);
      if (i16 && i32) {
        await chrome.action.setIcon({ imageData: { 16: i16, 32: i32 } });
      }
    }
    await chrome.action.setTitle({ title });
    await chrome.action.setBadgeText({ text: badgeText });
    if (badgeText) {
      await chrome.action.setBadgeBackgroundColor({ color: "#0284c7" });
    }
  } catch {}
}

async function ensureAlarm() {
  try {
    const existing = await chrome.alarms.get(ALARM_NAME);
    if (!existing) {
      await chrome.alarms.create(ALARM_NAME, { periodInMinutes: 0.5 });
    }
  } catch {}
}

async function injectIntoTab(tabId) {
  if (!tabId) return;
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: ["content.js"] });
  } catch {}
}

async function injectIntoOpenGeminiTabs() {
  try {
    const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
    for (const tab of tabs) {
      if (tab.id && !tab.discarded) injectIntoTab(tab.id);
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

async function sendOrInjectTabMessage(tabId, msg) {
  let res = await sendTabMessage(tabId, msg);
  if (res.missingReceiver) {
    await injectIntoTab(tabId);
    res = await sendTabMessage(tabId, msg);
  }
  return res;
}

async function getLiveTabState(tab) {
  if (!tab?.id || !chrome.tabs?.get) return tab;
  try {
    const fresh = await chrome.tabs.get(tab.id);
    if (fresh && fresh.id) return fresh;
  } catch {}
  return tab;
}

async function sendWithFocusFallback(tab, msg) {
  const res = await sendOrInjectTabMessage(tab.id, msg);
  if (res && res.waitingConfirmation) {
    const liveTab = await getLiveTabState(tab);
    if (!liveTab?.active) {
      const focusRes = await focusQueue.enqueue({
        windowId: liveTab?.windowId ?? tab.windowId,
        tabId: tab.id,
        mode: "hold",
        reason: "waiting_confirmation"
      });
      return {
        ...res,
        focusedForConfirmation: Boolean(focusRes?.ok),
        deferred: Boolean(focusRes?.deferred)
      };
    }
    return res;
  }
  if (res && !res.missingReceiver && !res.needsFocus && res.waitingConfirmation !== true) {
    focusQueue.clearHoldCooldown(tab.id);
    focusQueue.releaseHold(tab.windowId, tab.id);
  }
  if (res && res.needsFocus) {
    const liveTab = await getLiveTabState(tab);
    return focusQueue.enqueue({
      windowId: liveTab?.windowId ?? tab.windowId,
      tabId: tab.id,
      mode: "auto",
      reason: msg?.type || "send",
      run: () => sendOrInjectTabMessage(tab.id, msg)
    });
  }
  return res;
}

async function nudgeBoundTabsIfReady() {
  if (pollInFlight) return;
  pollInFlight = true;
  try {
    const loopsResp = await fetchBridge("/loops", "GET");
    if (!loopsResp.ok || loopsResp.offline) {
      await updateActionVisual("OFFLINE", true, 0);
      return;
    }

    const loops = Array.isArray(loopsResp.data?.loops) ? loopsResp.data.loops : [];
    const summaryStatus = loopsResp.data?.status || "IDLE";
    await updateActionVisual(summaryStatus, false, loops.length);

    let bindings = await getBindings();
    const nowMs = Date.now();
    for (const [chatPath, b] of Object.entries(bindings)) {
      if (
        b &&
        b.enabled &&
        !String(b.loopId || "").trim() &&
        b.autoAttached &&
        b.createdAt &&
        nowMs - b.createdAt > 180000
      ) {
        bindings = (await updateBinding(chatPath, null)) || bindings;
      }
    }
    const enabledEntries = Object.entries(bindings).filter(([, b]) => b && b.enabled);
    if (enabledEntries.length === 0) return;

    const hasBoundLoopId = enabledEntries.some(([, b]) => Boolean(String(b.loopId || "").trim()));
    if (loops.length === 0 && !hasBoundLoopId) return;

    const loopById = new Map(loops.map((l) => [l.loop_id, l]));
    const claimedIds = new Set(
      enabledEntries.map(([, b]) => String(b.loopId || "").trim()).filter(Boolean)
    );
    const hasUnclaimedActive = loops.some(
      (l) => l.status === "ACTIVE" && !claimedIds.has(l.loop_id)
    );

    const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
    const tabByPath = new Map();
    for (const t of tabs) {
      if (!t.id || !t.url) continue;
      try {
        const p = normalizeChatPath(new URL(t.url).pathname);
        const existing = tabByPath.get(p);
        if (!existing || (existing.discarded && !t.discarded) || (!existing.active && t.active && !t.discarded)) {
          tabByPath.set(p, t);
        }
      } catch {}
    }

    const nudgeTasks = [];
    for (const [chatPath, binding] of enabledEntries) {
      const normPath = normalizeChatPath(chatPath);
      const boundLoopId = String(binding.loopId || "").trim();
      const boundLoop = boundLoopId ? loopById.get(boundLoopId) : null;
      let shouldNudge = false;
      let checkConfirmOnly = false;
      if (boundLoopId) {
        // Nudge if loop is ACTIVE (ready) OR if it disappeared (so content.js can auto-unbind/toast).
        // When BUSY, check for mid-turn confirmation cards without injecting prompts (SLEEPING stays untouched).
        if (!boundLoop || boundLoop.status === "ACTIVE") {
          shouldNudge = true;
        } else if (boundLoop.status === "BUSY") {
          checkConfirmOnly = true;
        }
      } else {
        shouldNudge = hasUnclaimedActive;
      }
      if (!shouldNudge && !checkConfirmOnly) continue;

      const tab = tabByPath.get(normPath);
      if (!tab || !tab.id) {
        // If user navigated that Gemini tab to another chat (or closed it) while an ACTIVE loop is ready,
        // reopen the bound chat URL as a background tab in the existing Gemini window.
        if (shouldNudge && boundLoop && boundLoop.status === "ACTIVE") {
          await reopenChatTabIfMissing(normPath, tabs);
        }
        continue;
      }
      lastReopenByPath.delete(normPath);
      const tabId = tab.id;

      // Wake Chrome-discarded background tabs (common with 3+ Gemini windows/accounts)
      if (tab.discarded) {
        if (checkConfirmOnly) continue;
        const prev = lastReloadByTab.get(tabId) || 0;
        if (Date.now() - prev > 60000) {
          lastReloadByTab.set(tabId, Date.now());
          try {
            await chrome.tabs.reload(tabId);
          } catch {}
        }
        continue;
      }

      nudgeTasks.push(
        sendWithFocusFallback(tab, { type: checkConfirmOnly ? "CHECK_CONFIRMATION" : "TRIGGER_TICK" })
      );
    }
    if (nudgeTasks.length > 0) {
      await Promise.allSettled(nudgeTasks);
    }
  } finally {
    pollInFlight = false;
  }
}

async function pollAll() {
  await nudgeBoundTabsIfReady();
}

chrome.runtime.onConnect.addListener((port) => {
  if (!port || port.name !== "loop-keepalive") return;
  ensureAlarm();
  port.onMessage.addListener((msg) => {
    if (msg && msg.type === "PING") {
      try {
        port.postMessage({ type: "PONG", ts: Date.now() });
      } catch {}
    }
  });
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  const url = changeInfo.url || tab?.url || "";
  if ((changeInfo.status === "complete" || changeInfo.url) && url.startsWith("https://gemini.google.com/")) {
    ensureAlarm();
    injectIntoTab(tabId);
  }
});

chrome.tabs.onActivated?.addListener((activeInfo) => {
  if (activeInfo && activeInfo.tabId != null) {
    focusQueue.notifyUserActivatedTab(activeInfo.windowId, activeInfo.tabId);
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  lastReloadByTab.delete(tabId);
  focusQueue.clearTab(tabId);
});

chrome.runtime.onInstalled.addListener(() => {
  ensureAlarm();
  injectIntoOpenGeminiTabs();
  pollAll();
});

chrome.runtime.onStartup.addListener(() => {
  ensureAlarm();
  injectIntoOpenGeminiTabs();
  pollAll();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm?.name === ALARM_NAME) {
    pollAll();
  }
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg) return false;
  if (msg.type === "REQUEST_SEND_FOCUS") {
    const senderTab = sender?.tab || null;
    if (!senderTab?.id) {
      sendResponse({ ok: false });
      return false;
    }
    getLiveTabState(senderTab).then(async (liveTab) => {
      if (liveTab?.active) {
        const res = await sendOrInjectTabMessage(senderTab.id, { type: "TRIGGER_TICK" });
        sendResponse(res || { ok: false });
        return;
      }
      const focusRes = await focusQueue.enqueue({
        windowId: liveTab?.windowId ?? senderTab.windowId,
        tabId: senderTab.id,
        mode: "auto",
        reason: "loop_send",
        run: () => sendOrInjectTabMessage(senderTab.id, { type: "TRIGGER_TICK" })
      });
      sendResponse(focusRes || { ok: false });
    });
    return true;
  }
  if (msg.type === "REQUEST_CONFIRMATION_FOCUS") {
    const senderTab = sender?.tab || null;
    if (!senderTab?.id) {
      sendResponse({ ok: false });
      return false;
    }
    getLiveTabState(senderTab).then(async (liveTab) => {
      if (liveTab?.active) {
        sendResponse({ ok: true, alreadyActive: true });
        return;
      }
      const focusRes = await focusQueue.enqueue({
        windowId: liveTab?.windowId ?? senderTab.windowId,
        tabId: senderTab.id,
        mode: "hold",
        reason: "waiting_confirmation"
      });
      sendResponse(focusRes || { ok: false });
    });
    return true;
  }
  if (msg.type === "UPDATE_BINDING") {
    const targetPath = normalizeChatPath(msg.chatPath || "");
    if (!targetPath || targetPath === "/") {
      sendResponse({ ok: false });
      return false;
    }
    updateBinding(targetPath, msg.patch).then((bindings) => {
      sendResponse(bindings ? { ok: true, bindings } : { ok: false });
    });
    return true;
  }
  if (msg.type === "CLEAR_BINDINGS") {
    const targetLoopId = String(msg.loopId || "").trim();
    const clearAll = Boolean(msg.all);
    runBindingOp(async () => {
      const bindings = clearAll ? {} : await getBindings();
      if (!clearAll && targetLoopId) {
        for (const [p, b] of Object.entries(bindings)) {
          if (b?.loopId === targetLoopId) delete bindings[p];
        }
      }
      await chrome.storage.local.set({ bindings });
      return { ok: true, bindings };
    }).then((res) => sendResponse(res));
    return true;
  }
  if (msg.type === "CLAIM_LOOP") {
    const targetPath = normalizeChatPath(msg.chatPath || "");
    const force = Boolean(msg.force);
    const hintLoopId = String(msg.hintLoopId || "").trim();
    runBindingOp(async () => {
      const bindings = await getBindings();
      const existing = targetPath ? bindings[targetPath] : null;
      if (existing && existing.enabled && existing.loopId) {
        return { ok: true, loopId: existing.loopId, title: existing.title || "", newlyBound: false };
      }
      const loopsResp = await fetchBridge("/loops", "GET");
      if (!loopsResp.ok || loopsResp.offline) {
        return { ok: false, offline: true, loopId: "" };
      }
      const loops = Array.isArray(loopsResp.data?.loops) ? loopsResp.data.loops : [];
      if (loops.length === 0) return { ok: true, loopId: "" };

      const claimedByOthers = new Set(
        Object.entries(bindings)
          .filter(([p, b]) => p !== targetPath && b && b.enabled && b.loopId)
          .map(([, b]) => String(b.loopId).trim())
      );

      // 1. Deterministic match: if this chat's own messages mention a specific lp_xxxxxxxx:
      //    - If it's in active /loops (and not claimed by another chat), bind to it.
      //    - If it's NOT in active /loops, check /status: if it already ended (DONE/STOPPED/MAX_ITERATIONS),
      //      do NOT fall through and steal another chat's active loop — unbind this chat cleanly!
      let candidate = null;
      if (hintLoopId) {
        const direct = loops.find((l) => l.loop_id === hintLoopId) || null;
        if (direct && !claimedByOthers.has(direct.loop_id)) {
          candidate = direct;
        } else if (!direct && !force) {
          const stResp = await fetchBridge(`/status?loop_id=${encodeURIComponent(hintLoopId)}`, "GET");
          const st = stResp.ok && stResp.data ? stResp.data.status : "";
          if (st === "DONE" || st === "STOPPED" || st === "MAX_ITERATIONS") {
            if (targetPath && bindings[targetPath]?.autoAttached && !bindings[targetPath]?.loopId) {
              delete bindings[targetPath];
              await chrome.storage.local.set({ bindings });
            }
            return { ok: true, loopId: "", endedLoopId: hintLoopId, endedStatus: st, newlyBound: false };
          }
        }
      }

      // 2. Otherwise pick an unclaimed non-BUSY loop.
      //    For auto-attached chats (triggered by @gembridge-loop), ONLY claim loops created
      //    inside this chat's attach window [createdAt - 15s, createdAt + 180s] so a zombie
      //    auto-attached tab can NEVER steal a loop started later in another chat/account.
      if (!candidate) {
        const isAuto = Boolean(existing && existing.autoAttached && existing.createdAt);
        const attachMs = isAuto ? Number(existing.createdAt) : 0;
        const minCreatedMs = isAuto ? attachMs - 15000 : 0;
        const maxCreatedMs = isAuto ? attachMs + 180000 : 0;
        const eligible = loops.filter((l) => {
          if (claimedByOthers.has(l.loop_id)) return false;
          if (!force && l.status === "BUSY") return false;
          if (isAuto && l.created_at) {
            const cMs = Date.parse(l.created_at);
            if (!Number.isNaN(cMs) && (cMs < minCreatedMs || cMs > maxCreatedMs)) return false;
          }
          return true;
        });
        candidate = eligible.find((l) => l.status === "ACTIVE") || eligible[0] || null;
      }

      if (candidate) {
        if (targetPath && bindings[targetPath]?.enabled) {
          bindings[targetPath] = {
            ...bindings[targetPath],
            loopId: candidate.loop_id,
            title: candidate.title || ""
          };
          await chrome.storage.local.set({ bindings });
          return { ok: true, loopId: candidate.loop_id, title: candidate.title || "", newlyBound: true };
        }
        return { ok: true, loopId: candidate.loop_id, title: candidate.title || "", newlyBound: false };
      }
      return { ok: true, loopId: force ? loops[0].loop_id : "", title: force ? loops[0].title || "" : "", newlyBound: false };
    }).then((res) => sendResponse(res));
    return true;
  }
  if (msg.type !== "BRIDGE_REQUEST") return false;
  ensureAlarm();

  const path = String(msg.path || "/loops");
  const method = String(msg.method || "GET").toUpperCase();
  fetchBridge(path, method, msg.body || null).then((resp) => {
    if (resp.offline) {
      updateActionVisual("OFFLINE", true, 0);
    } else if (path === "/loops" && resp.ok && resp.data?.status) {
      const cnt = Array.isArray(resp.data.loops) ? resp.data.loops.length : 0;
      updateActionVisual(resp.data.status, false, cnt);
    }
    sendResponse(resp);
  });
  return true;
});

ensureAlarm();
injectIntoOpenGeminiTabs();
pollAll();
setInterval(() => pollAll(), 6000);
