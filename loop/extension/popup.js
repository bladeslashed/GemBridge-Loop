const DEFAULT_PROMPT = "Use @gembridge-loop and @Gembridge to continue loop {loop_id}.";

function runtimeMessage(payload) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage(payload, (resp) => {
      if (chrome.runtime.lastError) {
        resolve({ ok: false, offline: true, error: chrome.runtime.lastError.message });
        return;
      }
      resolve(resp || { ok: false, offline: true });
    });
  });
}

function bridgeRequest(path, method = "GET", body = null) {
  return runtimeMessage({ type: "BRIDGE_REQUEST", path, method, body });
}

async function updateBinding(chatPath, patch) {
  const resp = await runtimeMessage({ type: "UPDATE_BINDING", chatPath, patch });
  if (resp && resp.ok) return resp.bindings;
  const next = await getBindings();
  if (patch === null) delete next[chatPath];
  else next[chatPath] = { ...(next[chatPath] || {}), ...patch };
  await chrome.storage.local.set({ bindings: next });
  return next;
}

async function clearBindings({ loopId = "", all = false }) {
  const resp = await runtimeMessage({ type: "CLEAR_BINDINGS", loopId, all });
  if (resp && resp.ok) return resp.bindings;
  const next = all ? {} : await getBindings();
  if (!all && loopId) {
    for (const [p, b] of Object.entries(next)) {
      if (b?.loopId === loopId) delete next[p];
    }
  }
  await chrome.storage.local.set({ bindings: next });
  return next;
}

async function getActiveTab() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  return tabs[0] || null;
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

async function getBindings() {
  const raw = await chrome.storage.local.get(["bindings", "enabled", "pinnedPath"]);
  const rawB = raw.bindings && typeof raw.bindings === "object" ? raw.bindings : {};
  const bindings = {};
  for (const [k, v] of Object.entries(rawB)) {
    const norm = normalizeChatPath(k);
    bindings[norm] = mergeBindingEntry(bindings[norm], v);
  }
  if (Object.keys(bindings).length === 0 && raw.enabled && raw.pinnedPath) {
    bindings[normalizeChatPath(raw.pinnedPath)] = {
      loopId: "",
      enabled: true,
      title: "",
      createdAt: Date.now()
    };
    await chrome.storage.local.set({ bindings, enabled: false, pinnedPath: "" });
  }
  return bindings;
}

function escapeHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function normalizeChatPath(pathname) {
  const raw = String(pathname || "").split(/[?#]/)[0].replace(/\/+$/, "");
  return raw.replace(/^\/u\/0(?=\/|$)/, "") || "/";
}

function parseAccountTag(pathname) {
  const m = String(pathname || "").match(/^\/u\/(\d+)\//);
  return m ? `u/${m[1]}` : "u/0";
}

function shortChatId(pathname) {
  const p = String(pathname || "");
  const mApp = p.match(/\/(?:app|tasks?)\/([A-Za-z0-9_-]+)/);
  if (mApp) return mApp[1].slice(0, 8);
  const mGem = p.match(/\/gem\/[A-Za-z0-9_-]+\/([A-Za-z0-9_-]+)/);
  if (mGem) return `gem:${mGem[1].slice(0, 6)}`;
  return (p || "/").slice(0, 14);
}

function isRealChatPath(pathname) {
  const norm = normalizeChatPath(pathname);
  return /^\/(?:u\/\d+\/)?(?:(?:app|tasks?)\/[A-Za-z0-9_-]{6,}|gem\/[A-Za-z0-9_-]+\/[A-Za-z0-9_-]{6,})$/.test(norm);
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

let cachedLoops = [];
let currentTab = null;
let currentPath = "";
let activePromptTargetId = "";
let lastBridgeOffline = true;

function syncLoopPromptEditor(targetLoopId, offline = false) {
  const loopPromptEl = document.getElementById("loopPrompt");
  const targetSpan = document.getElementById("loopPromptTarget");
  const saveLoopBtn = document.getElementById("saveLoopPromptBtn");
  const clearLoopBtn = document.getElementById("clearLoopPromptBtn");
  if (!loopPromptEl) return;

  const lp = targetLoopId ? cachedLoops.find((l) => l.loop_id === targetLoopId) || null : null;
  const targetChanged = targetLoopId !== activePromptTargetId;
  activePromptTargetId = lp ? lp.loop_id : "";

  if (!lp || offline) {
    if (targetSpan) targetSpan.textContent = "(select or bind a loop)";
    loopPromptEl.disabled = true;
    if (document.activeElement !== loopPromptEl || targetChanged) {
      loopPromptEl.value = "";
    }
    if (saveLoopBtn) saveLoopBtn.disabled = true;
    if (clearLoopBtn) clearLoopBtn.disabled = true;
    return;
  }

  const customMsg = String(lp.continue_prompt || "").trim();
  if (targetSpan) {
    targetSpan.textContent = `(${lp.loop_id}${customMsg ? " · custom" : " · global default"})`;
  }
  loopPromptEl.disabled = false;
  if (document.activeElement !== loopPromptEl || targetChanged) {
    loopPromptEl.value = customMsg;
  }
  if (saveLoopBtn) saveLoopBtn.disabled = false;
  if (clearLoopBtn) clearLoopBtn.disabled = !customMsg;
}

async function refresh() {
  const badge = document.getElementById("bridgeBadge");
  const loopInfo = document.getElementById("loopInfo");
  const chatTag = document.getElementById("chatTag");
  const loopSelect = document.getElementById("loopSelect");
  const toggleBtn = document.getElementById("toggleBtn");
  const stopBtn = document.getElementById("stopBtn");
  const bindingsCard = document.getElementById("bindingsCard");
  const bindingsCount = document.getElementById("bindingsCount");
  const bindingsList = document.getElementById("bindingsList");
  const stopAllBtn = document.getElementById("stopAllBtn");

  const [loopsResp, swarmResp, bindings, promptCfg, tab, allGeminiTabs] = await Promise.all([
    bridgeRequest("/loops", "GET"),
    bridgeRequest("/swarm/state", "GET"),
    getBindings(),
    chrome.storage.local.get(["continuePrompt", "swarmAccountSlots"]),
    getActiveTab(),
    chrome.tabs.query({ url: "https://gemini.google.com/*" })
  ]);

  // Render Agent Swarm summary card
  const swarmStatusBadge = document.getElementById("swarmStatusBadge");
  const swarmInfo = document.getElementById("swarmInfo");
  const stopSwarmBtn = document.getElementById("stopSwarmBtn");
  const slotsInput = document.getElementById("swarmSlots");
  if (slotsInput && document.activeElement !== slotsInput) {
    const savedSlots = Array.isArray(promptCfg.swarmAccountSlots) ? promptCfg.swarmAccountSlots : ["u/0"];
    slotsInput.value = savedSlots.join(", ");
  }
  const activeSwarm = swarmResp.ok && swarmResp.data?.swarm ? swarmResp.data.swarm : null;
  if (activeSwarm && activeSwarm.status === "ACTIVE") {
    const members = Array.isArray(swarmResp.data.members) ? swarmResp.data.members : [];
    const activeCnt = members.filter((m) => m.status === "ACTIVE" || m.status === "BUSY").length;
    const waitCnt = members.filter((m) => m.status === "WAITING").length;
    const spawnCnt = members.filter((m) => m.status === "SPAWNING").length;
    if (swarmStatusBadge) swarmStatusBadge.textContent = "ACTIVE";
    if (swarmInfo) {
      swarmInfo.innerHTML = `<div><b>${escapeHtml(activeSwarm.title)}</b></div><div class="muted">${activeCnt} active · ${waitCnt} waiting${spawnCnt ? ` · ${spawnCnt} spawning` : ""}</div>`;
    }
    if (stopSwarmBtn) stopSwarmBtn.style.display = "inline-block";
  } else {
    if (swarmStatusBadge) swarmStatusBadge.textContent = "IDLE";
    if (swarmInfo) swarmInfo.textContent = "No active swarm.";
    if (stopSwarmBtn) stopSwarmBtn.style.display = "none";
  }

  currentTab = tab;
  const onGemini = Boolean(tab && tab.url && tab.url.startsWith("https://gemini.google.com/"));
  currentPath = "";
  if (onGemini) {
    try {
      currentPath = normalizeChatPath(new URL(tab.url).pathname);
    } catch {}
  }

  chatTag.textContent = onGemini ? `${parseAccountTag(currentPath)} · ${shortChatId(currentPath)}` : "Not on Gemini";

  const promptEl = document.getElementById("continuePrompt");
  if (promptEl && document.activeElement !== promptEl) {
    promptEl.value = String(promptCfg.continuePrompt || "").trim() || DEFAULT_PROMPT;
  }

  cachedLoops = Array.isArray(loopsResp.data?.loops) ? loopsResp.data.loops : [];
  lastBridgeOffline = !loopsResp.ok || Boolean(loopsResp.offline);
  const loopById = new Map(cachedLoops.map((l) => [l.loop_id, l]));
  const thisBinding = currentPath ? bindings[currentPath] || null : null;
  const thisBoundLoop = thisBinding?.enabled && thisBinding?.loopId ? loopById.get(thisBinding.loopId) || null : null;

  if (!loopsResp.ok || loopsResp.offline) {
    badge.textContent = "Offline";
    badge.className = "badge off";
    loopInfo.innerHTML =
      '<div class="muted">Local bridge not running.<br/>Run <code>start-bridge.bat</code> in <code>gembridge-loop</code>.</div>';
  } else {
    badge.textContent = cachedLoops.length > 0 ? `${cachedLoops.length} Active` : "Connected";
    badge.className = "badge ok";

    if (thisBoundLoop) {
      const iter = thisBoundLoop.max_iterations
        ? `${thisBoundLoop.iteration}/${thisBoundLoop.max_iterations}`
        : `${thisBoundLoop.iteration} (open)`;
      const extra =
        thisBoundLoop.status === "SLEEPING" && thisBoundLoop.sleep_until
          ? `<div class="muted">Sleeping until ${escapeHtml(thisBoundLoop.sleep_until)}</div>`
          : thisBoundLoop.status === "BUSY" && thisBoundLoop.locked_until
            ? `<div class="muted">Busy until ${escapeHtml(thisBoundLoop.locked_until)}</div>`
            : "";
      loopInfo.innerHTML = `
        <div><b>${escapeHtml(thisBoundLoop.title || thisBoundLoop.loop_id)}</b></div>
        <div class="muted">${escapeHtml(thisBoundLoop.loop_id)} · <b>${escapeHtml(thisBoundLoop.status)}</b> · Iter: ${escapeHtml(iter)}</div>
        ${extra}
      `;
    } else if (cachedLoops.length === 0) {
      loopInfo.innerHTML = '<div><b>Status:</b> IDLE</div><div class="muted">No active loops in SQLite.</div>';
    } else if (thisBinding?.enabled) {
      loopInfo.innerHTML = `<div><b>Attached (auto-bind)</b></div><div class="muted">${cachedLoops.length} active loop(s) available.</div>`;
    } else {
      loopInfo.innerHTML = `<div class="muted">${cachedLoops.length} active loop(s) running. Pick one below or attach this chat.</div>`;
    }
  }

  // Populate loop selector
  const claimedByOthers = new Map();
  for (const [p, b] of Object.entries(bindings)) {
    if (p !== currentPath && b?.enabled && b.loopId) {
      claimedByOthers.set(b.loopId, p);
    }
  }
  const prevSelection = thisBinding?.loopId || loopSelect.value || "";
  loopSelect.innerHTML = '<option value="">Auto (next unclaimed loop)</option>';
  for (const lp of cachedLoops) {
    const opt = document.createElement("option");
    opt.value = lp.loop_id;
    const takenBy = claimedByOthers.get(lp.loop_id);
    const labelTitle = (lp.title || lp.loop_id).slice(0, 28);
    const iter = lp.max_iterations ? `${lp.iteration}/${lp.max_iterations}` : `${lp.iteration}`;
    opt.textContent = `${labelTitle} (${lp.loop_id} · #${iter}${takenBy ? " · other tab" : ""})`;
    loopSelect.appendChild(opt);
  }
  if (prevSelection && loopById.has(prevSelection)) {
    loopSelect.value = prevSelection;
  } else {
    loopSelect.value = "";
  }

  const promptTargetId =
    thisBoundLoop?.loop_id ||
    (loopSelect.value && loopById.has(loopSelect.value) ? loopSelect.value : "") ||
    (cachedLoops.length === 1 ? cachedLoops[0].loop_id : "");
  syncLoopPromptEditor(promptTargetId, lastBridgeOffline);

  const isAttached = Boolean(thisBinding && thisBinding.enabled);
  const realChat = onGemini && isRealChatPath(currentPath);
  if (isAttached) {
    toggleBtn.textContent = "Pause This Chat";
    toggleBtn.className = "secondary";
  } else {
    toggleBtn.textContent = "Attach This Chat";
    toggleBtn.className = "primary";
  }
  toggleBtn.disabled = !isAttached && !realChat;
  const actionMsgEl = document.getElementById("actionMsg");
  if (onGemini && !realChat && !isAttached && (!actionMsgEl || !actionMsgEl.textContent)) {
    setActionMsg("Send a message first (or mention @gembridge-loop to auto-attach).");
  }
  const nudgeBtn = document.getElementById("nudgeBtn");
  if (nudgeBtn) nudgeBtn.disabled = !onGemini;
  stopBtn.disabled = !loopsResp.ok || loopsResp.offline || (cachedLoops.length === 0 && !thisBinding?.loopId);
  stopBtn.textContent = thisBinding?.loopId ? "Stop This Loop" : "Stop Loop";

  // Render active bindings AND detected open Gemini chat windows across all accounts (/u/0, /u/1, /u/2, /u/3, ...)
  const enabledEntries = Object.entries(bindings).filter(([, b]) => b && b.enabled);
  const enabledPathSet = new Set(enabledEntries.map(([p]) => normalizeChatPath(p)));
  const tabByPath = new Map();
  const detectedUnboundTabs = [];
  for (const t of allGeminiTabs) {
    if (!t.id || !t.url) continue;
    try {
      const p = normalizeChatPath(new URL(t.url).pathname);
      const existing = tabByPath.get(p);
      if (!existing) {
        tabByPath.set(p, t);
        if (isRealChatPath(p) && !enabledPathSet.has(p)) {
          detectedUnboundTabs.push({ path: p, tab: t });
        }
      } else if ((existing.discarded && !t.discarded) || (!existing.active && t.active && !t.discarded)) {
        tabByPath.set(p, t);
        const idx = detectedUnboundTabs.findIndex((x) => x.path === p);
        if (idx >= 0) detectedUnboundTabs[idx].tab = t;
      }
    } catch {}
  }

  detectedUnboundTabs.sort((a, b) => {
    const idx = (p) => {
      const m = String(p || "").match(/^\/u\/(\d+)(?:\/|$)/);
      return m ? Number(m[1]) : 0;
    };
    return idx(a.path) - idx(b.path) || a.path.localeCompare(b.path);
  });

  if (enabledEntries.length > 0 || detectedUnboundTabs.length > 0 || cachedLoops.length > 1) {
    bindingsCard.style.display = "block";
    bindingsCount.textContent =
      detectedUnboundTabs.length > 0
        ? `${enabledEntries.length} / ${enabledEntries.length + detectedUnboundTabs.length} open`
        : String(enabledEntries.length);
    stopAllBtn.style.display = cachedLoops.length > 1 ? "inline-block" : "none";

    if (enabledEntries.length === 0 && detectedUnboundTabs.length === 0) {
      bindingsList.innerHTML = '<div class="muted">No chats attached yet.</div>';
    } else {
      bindingsList.innerHTML = "";
      for (const [chatPath, b] of enabledEntries) {
        const normPath = normalizeChatPath(chatPath);
        const lp = b.loopId ? loopById.get(b.loopId) : null;
        const openTab = tabByPath.get(normPath);
        const item = document.createElement("div");
        item.className = "binding-item";

        const titleText = lp?.title || b.title || b.loopId || "Auto (unclaimed)";
        const customBadge = lp?.continue_prompt ? '<span class="pill">custom msg</span>' : "";
        const statusText = lp ? `${lp.status} · #${lp.iteration}` : b.loopId ? "ended" : "waiting";
        const isCurrent = normPath === currentPath;

        item.innerHTML = `
          <div class="binding-meta">
            <div class="binding-title">${escapeHtml(titleText)}</div>
            <div class="binding-sub">
              <span class="pill">${escapeHtml(parseAccountTag(normPath))}</span>${customBadge}${escapeHtml(shortChatId(normPath))}${isCurrent ? " (here)" : ""} · ${escapeHtml(statusText)}
            </div>
          </div>
          <div class="binding-actions"></div>
        `;
        const actions = item.querySelector(".binding-actions");
        if (openTab && !isCurrent) {
          const goBtn = document.createElement("button");
          goBtn.className = "secondary btn-sm";
          goBtn.textContent = "Go";
          goBtn.addEventListener("click", async () => {
            await chrome.tabs.update(openTab.id, { active: true });
            if (openTab.windowId) await chrome.windows.update(openTab.windowId, { focused: true });
          });
          actions.appendChild(goBtn);
        }
        const rmBtn = document.createElement("button");
        rmBtn.className = "secondary btn-sm";
        rmBtn.textContent = "×";
        rmBtn.title = "Unbind this chat";
        rmBtn.addEventListener("click", async () => {
          await updateBinding(normPath, null);
          setActionMsg("Unbound chat.");
          await refresh();
        });
        actions.appendChild(rmBtn);
        bindingsList.appendChild(item);
      }

      for (const { path: tabPath, tab: openTab } of detectedUnboundTabs) {
        const item = document.createElement("div");
        item.className = "binding-item";
        const isCurrent = tabPath === currentPath;
        const rawTitle = String(openTab.title || "").replace(/\s*-\s*Google Gemini$/i, "").trim();
        const titleText = rawTitle || shortChatId(tabPath);

        item.innerHTML = `
          <div class="binding-meta">
            <div class="binding-title">${escapeHtml(titleText)}</div>
            <div class="binding-sub">
              <span class="pill">${escapeHtml(parseAccountTag(tabPath))}</span>${escapeHtml(shortChatId(tabPath))}${isCurrent ? " (here)" : ""} · detected
            </div>
          </div>
          <div class="binding-actions"></div>
        `;
        const actions = item.querySelector(".binding-actions");
        const attachBtn = document.createElement("button");
        attachBtn.className = "primary btn-sm";
        attachBtn.textContent = "Attach";
        attachBtn.addEventListener("click", async () => {
          if (openTab.discarded) {
            try {
              await chrome.tabs.reload(openTab.id);
            } catch {}
          } else {
            await ensureContentScript(openTab.id);
          }
          await updateBinding(tabPath, {
            loopId: "",
            enabled: true,
            title: titleText,
            createdAt: Date.now()
          });
          setActionMsg(`Attached ${parseAccountTag(tabPath)} · ${shortChatId(tabPath)}.`);
          await refresh();
        });
        actions.appendChild(attachBtn);
        if (!isCurrent) {
          const goBtn = document.createElement("button");
          goBtn.className = "secondary btn-sm";
          goBtn.textContent = "Go";
          goBtn.addEventListener("click", async () => {
            await chrome.tabs.update(openTab.id, { active: true });
            if (openTab.windowId) await chrome.windows.update(openTab.windowId, { focused: true });
          });
          actions.appendChild(goBtn);
        }
        bindingsList.appendChild(item);
      }
    }
  } else {
    bindingsCard.style.display = "none";
  }
}

document.getElementById("loopSelect").addEventListener("change", async (e) => {
  const selectedId = String(e.target.value || "").trim();
  syncLoopPromptEditor(selectedId || (cachedLoops.length === 1 ? cachedLoops[0].loop_id : ""), lastBridgeOffline);
  if (!currentPath) return;
  const bindings = await getBindings();
  if (bindings[currentPath]?.enabled) {
    const lp = cachedLoops.find((l) => l.loop_id === selectedId);
    await updateBinding(currentPath, {
      loopId: selectedId,
      title: lp?.title || ""
    });
    setActionMsg(selectedId ? `Bound this chat to ${selectedId}.` : "Set to auto-bind.");
    await refresh();
  }
});

document.getElementById("toggleBtn").addEventListener("click", async () => {
  if (!currentTab?.id || !currentPath) return;
  const bindings = await getBindings();
  if (bindings[currentPath]?.enabled) {
    await updateBinding(currentPath, null);
    setActionMsg("Paused this chat.");
  } else {
    await ensureContentScript(currentTab.id);
    const selectedId = String(document.getElementById("loopSelect")?.value || "").trim();
    const lp = cachedLoops.find((l) => l.loop_id === selectedId);
    await updateBinding(currentPath, {
      loopId: selectedId,
      enabled: true,
      title: lp?.title || "",
      createdAt: Date.now()
    });
    setActionMsg(selectedId ? `Attached to ${selectedId}!` : "Attached this chat!");
  }
  await refresh();
});

document.getElementById("nudgeBtn").addEventListener("click", async () => {
  const tab = await getActiveTab();
  if (!tab || !tab.id) {
    setActionMsg("No active Gemini tab.");
    return;
  }
  const selectedId = String(document.getElementById("loopSelect")?.value || "").trim();
  setActionMsg("Sending...");
  let res = await sendToTab(tab.id, { type: "SEND_NOW", loopId: selectedId });
  if (res.missingReceiver) {
    const injected = await ensureContentScript(tab.id);
    if (injected) {
      res = await sendToTab(tab.id, { type: "SEND_NOW", loopId: selectedId });
    }
  }
  setActionMsg(res.ok ? "Sent!" : res.reason || "Could not send.");
});

document.getElementById("saveLoopPromptBtn").addEventListener("click", async () => {
  if (!activePromptTargetId) {
    setActionMsg("Select or bind a loop first.");
    return;
  }
  const el = document.getElementById("loopPrompt");
  const val = String(el?.value || "").trim();
  const res = await bridgeRequest("/prompt", "POST", {
    loop_id: activePromptTargetId,
    continue_prompt: val
  });
  if (!res.ok || !res.data?.ok) {
    setActionMsg(res.offline ? "Bridge offline — could not save." : (res.data?.error || res.error || "Failed to save loop message."));
    return;
  }
  setActionMsg(val ? `Saved custom message for ${activePromptTargetId}.` : `Cleared override for ${activePromptTargetId} (using global default).`);
  await refresh();
});

document.getElementById("clearLoopPromptBtn").addEventListener("click", async () => {
  if (!activePromptTargetId) return;
  const res = await bridgeRequest("/prompt", "POST", {
    loop_id: activePromptTargetId,
    continue_prompt: ""
  });
  if (!res.ok || !res.data?.ok) {
    setActionMsg(res.offline ? "Bridge offline — could not reset." : (res.data?.error || res.error || "Failed to reset loop message."));
    return;
  }
  const el = document.getElementById("loopPrompt");
  if (el) el.value = "";
  setActionMsg(`${activePromptTargetId} now uses global default.`);
  await refresh();
});

document.getElementById("savePromptBtn").addEventListener("click", async () => {
  const promptEl = document.getElementById("continuePrompt");
  const val = String(promptEl?.value || "").trim();
  const toSave = !val || val === DEFAULT_PROMPT ? "" : val;
  await chrome.storage.local.set({ continuePrompt: toSave });
  if (promptEl) promptEl.value = toSave || DEFAULT_PROMPT;
  setActionMsg(toSave ? "Global default message saved." : "Using built-in global default.");
});

document.getElementById("resetPromptBtn").addEventListener("click", async () => {
  const promptEl = document.getElementById("continuePrompt");
  await chrome.storage.local.set({ continuePrompt: "" });
  if (promptEl) promptEl.value = DEFAULT_PROMPT;
  setActionMsg("Reset global default message.");
});

document.getElementById("stopBtn").addEventListener("click", async () => {
  const bindings = await getBindings();
  const thisBinding = currentPath ? bindings[currentPath] : null;
  const selectedId = String(document.getElementById("loopSelect")?.value || "").trim();
  let targetId = thisBinding?.loopId || selectedId || "";
  if (!targetId && cachedLoops.length === 1) {
    targetId = cachedLoops[0].loop_id;
  }

  if (!targetId) {
    setActionMsg("Select a loop to stop, or use Stop All.");
    return;
  }

  const res = await bridgeRequest("/stop", "POST", {
    loop_id: targetId,
    reason: "Stopped from Chrome extension popup"
  });
  if (!res.ok) {
    setActionMsg(res.offline ? "Bridge offline — could not stop." : (res.data?.error || res.error || "Stop failed."));
    return;
  }
  await clearBindings({ loopId: targetId });
  setActionMsg(`Stopped ${targetId}.`);
  await refresh();
});

document.getElementById("stopAllBtn").addEventListener("click", async () => {
  const res = await bridgeRequest("/stop", "POST", {
    stop_all: true,
    reason: "Stopped all loops from Chrome extension popup"
  });
  if (!res.ok) {
    setActionMsg(res.offline ? "Bridge offline — could not stop all." : (res.data?.error || res.error || "Stop all failed."));
    return;
  }
  await clearBindings({ all: true });
  setActionMsg("Stopped all loops.");
  await refresh();
});

document.getElementById("openSwarmBtn")?.addEventListener("click", () => {
  chrome.tabs.create({ url: "http://127.0.0.1:8799/swarm" });
});

document.getElementById("stopSwarmBtn")?.addEventListener("click", async () => {
  await bridgeRequest("/swarm/stop", "POST", {
    status: "STOPPED",
    reason: "Stopped from Chrome extension popup"
  });
  await chrome.storage.local.set({ swarmBindings: {} });
  setActionMsg("Swarm stopped.");
  await refresh();
});

document.getElementById("saveSlotsBtn")?.addEventListener("click", async () => {
  const raw = String(document.getElementById("swarmSlots")?.value || "");
  const slots = raw
    .split(",")
    .map((s) => s.trim().replace(/^\/+|\/+$/g, ""))
    .filter(Boolean);
  const finalSlots = slots.length ? slots : ["u/0"];
  await chrome.storage.local.set({ swarmAccountSlots: finalSlots });
  setActionMsg(`Saved slots: ${finalSlots.join(", ")}`);
});

refresh();
