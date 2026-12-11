const DEFAULT_PROMPT = "Use @gembridge-loop and @Gembridge to continue loop {loop_id}.";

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

async function getBindings() {
  const raw = await chrome.storage.local.get(["bindings", "enabled", "pinnedPath"]);
  let bindings = raw.bindings && typeof raw.bindings === "object" ? { ...raw.bindings } : {};
  if (Object.keys(bindings).length === 0 && raw.enabled && raw.pinnedPath) {
    bindings[String(raw.pinnedPath)] = {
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

function parseAccountTag(pathname) {
  const m = String(pathname || "").match(/^\/u\/(\d+)\//);
  return m ? `u/${m[1]}` : "u/0";
}

function shortChatId(pathname) {
  const m = String(pathname || "").match(/\/app\/([A-Za-z0-9_-]+)/);
  return m ? m[1].slice(0, 8) : String(pathname || "/").slice(0, 14);
}

function isRealChatPath(pathname) {
  return /^\/(?:u\/\d+\/)?app\/[A-Za-z0-9_-]{6,}/.test(String(pathname || ""));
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
      currentPath = new URL(tab.url).pathname;
    } catch {}
  }

  chatTag.textContent = onGemini ? `${parseAccountTag(currentPath)} · ${shortChatId(currentPath)}` : "Not on Gemini";

  const promptEl = document.getElementById("continuePrompt");
  if (promptEl && document.activeElement !== promptEl) {
    promptEl.value = String(promptCfg.continuePrompt || "").trim() || DEFAULT_PROMPT;
  }

  cachedLoops = Array.isArray(loopsResp.data?.loops) ? loopsResp.data.loops : [];
  const loopById = new Map(cachedLoops.map((l) => [l.loop_id, l]));
  const thisBinding = currentPath ? bindings[currentPath] || null : null;
  const thisBoundLoop = thisBinding?.loopId ? loopById.get(thisBinding.loopId) || null : null;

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
  if (onGemini && !realChat && !isAttached) {
    setActionMsg("Send a message first (or mention @gembridge-loop to auto-attach).");
  }
  const nudgeBtn = document.getElementById("nudgeBtn");
  if (nudgeBtn) nudgeBtn.disabled = !onGemini;
  stopBtn.disabled = !loopsResp.ok || loopsResp.offline || (cachedLoops.length === 0 && !thisBinding?.loopId);
  stopBtn.textContent = thisBinding?.loopId ? "Stop This Loop" : "Stop Loop";

  // Render active bindings list across all chats/accounts
  const enabledEntries = Object.entries(bindings).filter(([, b]) => b && b.enabled);
  const tabByPath = new Map();
  for (const t of allGeminiTabs) {
    if (!t.id || !t.url) continue;
    try {
      tabByPath.set(new URL(t.url).pathname, t);
    } catch {}
  }

  if (enabledEntries.length > 0 || cachedLoops.length > 1) {
    bindingsCard.style.display = "block";
    bindingsCount.textContent = String(enabledEntries.length);
    stopAllBtn.style.display = cachedLoops.length > 1 ? "inline-block" : "none";

    if (enabledEntries.length === 0) {
      bindingsList.innerHTML = '<div class="muted">No chats attached yet.</div>';
    } else {
      bindingsList.innerHTML = "";
      for (const [chatPath, b] of enabledEntries) {
        const lp = b.loopId ? loopById.get(b.loopId) : null;
        const openTab = tabByPath.get(chatPath);
        const item = document.createElement("div");
        item.className = "binding-item";

        const titleText = lp?.title || b.title || b.loopId || "Auto (unclaimed)";
        const statusText = lp ? `${lp.status} · #${lp.iteration}` : b.loopId ? "ended" : "waiting";
        const isCurrent = chatPath === currentPath;

        item.innerHTML = `
          <div class="binding-meta">
            <div class="binding-title">${escapeHtml(titleText)}</div>
            <div class="binding-sub">
              <span class="pill">${escapeHtml(parseAccountTag(chatPath))}</span>${escapeHtml(shortChatId(chatPath))}${isCurrent ? " (here)" : ""} · ${escapeHtml(statusText)}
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
          const next = await getBindings();
          delete next[chatPath];
          await chrome.storage.local.set({ bindings: next });
          setActionMsg("Unbound chat.");
          await refresh();
        });
        actions.appendChild(rmBtn);
        bindingsList.appendChild(item);
      }
    }
  } else {
    bindingsCard.style.display = "none";
  }
}

document.getElementById("loopSelect").addEventListener("change", async (e) => {
  if (!currentPath) return;
  const selectedId = String(e.target.value || "").trim();
  const bindings = await getBindings();
  if (bindings[currentPath]?.enabled) {
    const lp = cachedLoops.find((l) => l.loop_id === selectedId);
    bindings[currentPath] = {
      ...bindings[currentPath],
      loopId: selectedId,
      title: lp?.title || ""
    };
    await chrome.storage.local.set({ bindings });
    setActionMsg(selectedId ? `Bound this chat to ${selectedId}.` : "Set to auto-bind.");
    await refresh();
  }
});

document.getElementById("toggleBtn").addEventListener("click", async () => {
  if (!currentTab?.id || !currentPath) return;
  const bindings = await getBindings();
  if (bindings[currentPath]?.enabled) {
    delete bindings[currentPath];
    await chrome.storage.local.set({ bindings });
    setActionMsg("Paused this chat.");
  } else {
    await ensureContentScript(currentTab.id);
    const selectedId = String(document.getElementById("loopSelect")?.value || "").trim();
    const lp = cachedLoops.find((l) => l.loop_id === selectedId);
    bindings[currentPath] = {
      loopId: selectedId,
      enabled: true,
      title: lp?.title || "",
      createdAt: Date.now()
    };
    await chrome.storage.local.set({ bindings });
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

document.getElementById("savePromptBtn").addEventListener("click", async () => {
  const promptEl = document.getElementById("continuePrompt");
  const val = String(promptEl?.value || "").trim();
  const toSave = !val || val === DEFAULT_PROMPT ? "" : val;
  await chrome.storage.local.set({ continuePrompt: toSave });
  if (promptEl) promptEl.value = toSave || DEFAULT_PROMPT;
  setActionMsg(toSave ? "Custom loop message saved." : "Using default loop message.");
});

document.getElementById("resetPromptBtn").addEventListener("click", async () => {
  const promptEl = document.getElementById("continuePrompt");
  await chrome.storage.local.set({ continuePrompt: "" });
  if (promptEl) promptEl.value = DEFAULT_PROMPT;
  setActionMsg("Reset to default loop message.");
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

  await bridgeRequest("/stop", "POST", {
    loop_id: targetId,
    reason: "Stopped from Chrome extension popup"
  });
  for (const [p, b] of Object.entries(bindings)) {
    if (b?.loopId === targetId) delete bindings[p];
  }
  await chrome.storage.local.set({ bindings });
  setActionMsg(`Stopped ${targetId}.`);
  await refresh();
});

document.getElementById("stopAllBtn").addEventListener("click", async () => {
  await bridgeRequest("/stop", "POST", {
    stop_all: true,
    reason: "Stopped all loops from Chrome extension popup"
  });
  await chrome.storage.local.set({ bindings: {} });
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
