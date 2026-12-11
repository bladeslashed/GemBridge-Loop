(() => {
  "use strict";
  if (window.__GEMBRIDGE_LOOP_LOADED__) return;
  window.__GEMBRIDGE_LOOP_LOADED__ = true;

  const POLL_MS = 2000;
  const SETTLE_MS = 3500;
  const MIN_SEND_COOLDOWN_MS = 12000;
  const AUTO_ATTACH_WINDOW_MS = 30000;
  const SKILL_MENTION_RE = /@gembridge-loop\b/i;
  const SKILL_CHIP_RE = /^@?gembridge-loop$/i;
  const TOAST_LABEL = "GemBridge Loop";

  let bindings = {};
  let continuePrompt = "";
  let lastPathname = window.location.pathname;
  let wasGenerating = false;
  let idleSince = 0;
  let lastSendAt = 0;
  let sending = false;
  let tickRunning = false;
  let pendingAutoAttachUntil = 0;
  let pollTimerId = null;
  let keepAlivePort = null;
  let keepAliveTimerId = null;

  function startKeepAlivePort() {
    if (!chrome.runtime?.id) return;
    try {
      keepAlivePort = chrome.runtime.connect({ name: "loop-keepalive" });
      if (keepAliveTimerId) clearInterval(keepAliveTimerId);
      keepAliveTimerId = setInterval(() => {
        if (!chrome.runtime?.id || !keepAlivePort) {
          if (keepAliveTimerId) clearInterval(keepAliveTimerId);
          return;
        }
        try {
          keepAlivePort.postMessage({ type: "PING" });
        } catch {
          if (keepAliveTimerId) clearInterval(keepAliveTimerId);
        }
      }, 20000);
      keepAlivePort.onDisconnect.addListener(() => {
        keepAlivePort = null;
        if (keepAliveTimerId) clearInterval(keepAliveTimerId);
        if (chrome.runtime?.id) {
          setTimeout(startKeepAlivePort, 2000);
        }
      });
    } catch {}
  }

  function isVisible(el) {
    if (!el || !(el instanceof HTMLElement)) return false;
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    return (
      rect.width > 0 &&
      rect.height > 0 &&
      style.visibility !== "hidden" &&
      style.display !== "none"
    );
  }

  function findComposer() {
    const selectors = [
      'rich-textarea .ql-editor[contenteditable="true"]',
      'rich-textarea [contenteditable="true"]',
      'div[contenteditable="true"][role="textbox"]',
      'div[contenteditable="true"][aria-label*="prompt" i]',
      'textarea[aria-label*="prompt" i]',
      "textarea"
    ];
    for (const sel of selectors) {
      for (const node of document.querySelectorAll(sel)) {
        if (isVisible(node)) return node;
      }
    }
    return null;
  }

  function findSendButton() {
    const selectors = [
      'button[aria-label*="Send" i]',
      'button[aria-label*="Submit" i]',
      'button[data-test-id="send-button"]',
      "button.send-button"
    ];
    for (const sel of selectors) {
      for (const node of document.querySelectorAll(sel)) {
        if (isVisible(node) && !node.disabled && node.getAttribute("aria-disabled") !== "true") {
          return node;
        }
      }
    }
    return null;
  }

  function findStopButton() {
    const selectors = [
      'button[aria-label*="Stop" i]',
      'button[data-test-id="stop-button"]',
      "button.stop-button"
    ];
    for (const sel of selectors) {
      for (const node of document.querySelectorAll(sel)) {
        if (isVisible(node)) return node;
      }
    }
    return null;
  }

  function isGenerating() {
    if (findStopButton()) return true;
    const streaming = document.querySelector(
      'model-response[aria-busy="true"], .response-streaming, .pending-response, [data-streaming="true"]'
    );
    return Boolean(streaming && isVisible(streaming));
  }

  function composerHasDraft(composer) {
    if (!composer) return false;
    const txt = (composer.tagName === "TEXTAREA" ? composer.value : composer.textContent || "").trim();
    return txt.length > 0;
  }

  async function injectAndSend(text) {
    const composer = findComposer();
    if (!composer) return false;
    composer.focus();

    if (composer.tagName === "TEXTAREA") {
      composer.value = text;
      composer.dispatchEvent(new Event("input", { bubbles: true }));
    } else {
      const sel = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(composer);
      sel.removeAllRanges();
      sel.addRange(range);
      const inserted = document.execCommand("insertText", false, text);
      if (!inserted) {
        composer.textContent = text;
        composer.dispatchEvent(new InputEvent("input", { bubbles: true, data: text, inputType: "insertText" }));
      }
    }

    await new Promise((r) => setTimeout(r, 350));
    const btn = findSendButton();
    if (btn) {
      btn.click();
    } else {
      composer.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true })
      );
    }
    await new Promise((r) => setTimeout(r, 100));
    return true;
  }

  function sendRuntimeMessageOnce(payload) {
    return new Promise((resolve) => {
      if (!chrome.runtime?.id) {
        resolve({ ok: false, invalidated: true, offline: true });
        return;
      }
      try {
        chrome.runtime.sendMessage(payload, (resp) => {
          if (chrome.runtime.lastError) {
            resolve({ ok: false, transient: true, offline: true, error: chrome.runtime.lastError.message });
            return;
          }
          resolve(resp || { ok: false, transient: true, offline: true });
        });
      } catch (err) {
        resolve({ ok: false, invalidated: true, offline: true, error: String(err) });
      }
    });
  }

  async function bridgeRequest(path, method = "GET", body = null) {
    const payload = { type: "BRIDGE_REQUEST", path, method, body };
    let resp = await sendRuntimeMessageOnce(payload);
    if (resp.transient && !resp.invalidated) {
      await new Promise((r) => setTimeout(r, 450));
      resp = await sendRuntimeMessageOnce(payload);
    }
    return resp;
  }

  async function loadConfig() {
    const data = await chrome.storage.local.get(["bindings", "enabled", "pinnedPath", "continuePrompt"]);
    let b = data.bindings && typeof data.bindings === "object" ? { ...data.bindings } : {};
    if (Object.keys(b).length === 0 && data.enabled && data.pinnedPath) {
      b[String(data.pinnedPath)] = {
        loopId: "",
        enabled: true,
        title: "",
        createdAt: Date.now()
      };
      try {
        await chrome.storage.local.set({ bindings: b, enabled: false, pinnedPath: "" });
      } catch {}
    }
    bindings = b;
    continuePrompt = String(data.continuePrompt || "").trim();
  }

  async function saveBindingForPath(targetPath, patch) {
    const fresh = await chrome.storage.local.get(["bindings"]);
    const next = fresh.bindings && typeof fresh.bindings === "object" ? { ...fresh.bindings } : {};
    if (patch === null) {
      delete next[targetPath];
    } else {
      next[targetPath] = { ...(next[targetPath] || {}), ...patch };
    }
    bindings = next;
    try {
      await chrome.storage.local.set({ bindings: next });
    } catch {}
  }

  async function saveThisBinding(patch) {
    return saveBindingForPath(window.location.pathname, patch);
  }

  function isRealChatPath(p) {
    return /^\/(?:u\/\d+\/)?app\/[A-Za-z0-9_-]{6,}/.test(String(p || ""));
  }

  function composerMentionsSkill(composer) {
    if (!composer) return false;
    const text =
      composer.tagName === "TEXTAREA"
        ? composer.value || ""
        : composer.innerText || composer.textContent || "";
    if (SKILL_MENTION_RE.test(text)) return true;
    if (composer.querySelectorAll) {
      for (const chip of composer.querySelectorAll(
        '[contenteditable="false"], [data-test-id*="mention" i], .mention'
      )) {
        if (SKILL_CHIP_RE.test((chip.textContent || "").trim())) return true;
      }
    }
    return false;
  }

  function showToast(message) {
    try {
      const existing = document.getElementById("__gembridge_loop_toast__");
      if (existing) existing.remove();
      const el = document.createElement("div");
      el.id = "__gembridge_loop_toast__";
      el.textContent = `${TOAST_LABEL}: ${message}`;
      Object.assign(el.style, {
        position: "fixed",
        right: "18px",
        bottom: "18px",
        zIndex: "2147483647",
        background: "#1d2026",
        color: "#7ee787",
        border: "1px solid #2c313c",
        borderRadius: "8px",
        padding: "8px 12px",
        fontSize: "12px",
        fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
        boxShadow: "0 4px 16px rgba(0,0,0,0.4)",
        pointerEvents: "none"
      });
      document.body.appendChild(el);
      setTimeout(() => el.remove(), 3500);
    } catch {}
  }

  async function tryCompleteAutoAttach() {
    if (!chrome.runtime?.id) return;
    if (pendingAutoAttachUntil <= Date.now()) return;
    const currentPath = window.location.pathname;
    if (!isRealChatPath(currentPath)) return;
    pendingAutoAttachUntil = 0;

    await loadConfig();
    const existing = bindings[currentPath];
    if (!existing || !existing.enabled) {
      await saveBindingForPath(currentPath, {
        loopId: "",
        enabled: true,
        title: "",
        createdAt: Date.now()
      });
      showToast("Auto-attached to this chat");
    } else if (existing.loopId) {
      // If this chat was still bound to an ended loop, clear stale loopId so a new loop can be claimed
      const stResp = await bridgeRequest(`/status?loop_id=${encodeURIComponent(existing.loopId)}`, "GET");
      const st = stResp.ok && stResp.data ? stResp.data.status : "";
      if (st === "DONE" || st === "STOPPED" || st === "MAX_ITERATIONS" || st === "IDLE") {
        await saveBindingForPath(currentPath, {
          loopId: "",
          enabled: true,
          title: "",
          createdAt: Date.now()
        });
        showToast("Re-armed chat for new loop");
      }
    }
  }

  function armAutoAttachIfTriggered() {
    if (!chrome.runtime?.id || sending) return;
    const composer = findComposer();
    if (!composer || !composerMentionsSkill(composer)) return;
    pendingAutoAttachUntil = Date.now() + AUTO_ATTACH_WINDOW_MS;
    tryCompleteAutoAttach();
  }

  function getThisBinding() {
    return bindings[window.location.pathname] || null;
  }

  async function resolveLoopIdForThisChat(force) {
    const currentPath = window.location.pathname;
    const binding = getThisBinding();
    if (binding && binding.loopId) {
      return binding.loopId;
    }

    // Try to claim the newest ACTIVE loop not already bound to another enabled chat
    const loopsResp = await bridgeRequest("/loops", "GET");
    if (!loopsResp.ok || loopsResp.offline) return "";
    const loops = Array.isArray(loopsResp.data?.loops) ? loopsResp.data.loops : [];
    if (loops.length === 0) return "";

    // Reload bindings right before claiming to reduce cross-tab race
    await loadConfig();
    const claimedByOthers = new Set(
      Object.entries(bindings)
        .filter(([p, b]) => p !== currentPath && b && b.enabled && b.loopId)
        .map(([, b]) => String(b.loopId).trim())
    );
    const unclaimed =
      loops.find((l) => l.status === "ACTIVE" && !claimedByOthers.has(l.loop_id)) ||
      loops.find((l) => !claimedByOthers.has(l.loop_id));
    if (unclaimed) {
      if (bindings[currentPath]?.enabled) {
        await saveThisBinding({
          loopId: unclaimed.loop_id,
          title: unclaimed.title || ""
        });
        showToast(`Bound to ${unclaimed.title || unclaimed.loop_id}`);
      }
      return unclaimed.loop_id;
    }
    return force ? loops[0].loop_id : "";
  }

  async function tick(force = false, fromAlarm = false, overrideLoopId = "") {
    if (!chrome.runtime?.id) {
      if (pollTimerId) clearInterval(pollTimerId);
      return { ok: false, reason: "Extension reloaded" };
    }
    if (tickRunning) return { ok: false, reason: "Already checking" };
    tickRunning = true;
    try {
      const tickPath = window.location.pathname;
      if (tickPath !== lastPathname) {
        lastPathname = tickPath;
        wasGenerating = false;
        idleSince = 0;
        lastSendAt = 0;
      }
      await tryCompleteAutoAttach();
      if (sending) return { ok: false, reason: "Already sending" };

      const binding = bindings[tickPath] || null;
      if (!force && (!binding || !binding.enabled)) {
        return { ok: false, reason: "Not attached" };
      }

      const gen = isGenerating();
      const now = Date.now();
      if (gen) {
        wasGenerating = true;
        idleSince = 0;
        return { ok: false, reason: "Gemini is currently generating" };
      }
      if (wasGenerating || idleSince === 0) {
        wasGenerating = false;
        idleSince = now;
        if (!force && !fromAlarm) return { ok: false, reason: "Settling" };
        if (fromAlarm) {
          await new Promise((r) => setTimeout(r, 1500));
          if (window.location.pathname !== tickPath) {
            return { ok: false, reason: "Navigated away" };
          }
          if (isGenerating()) {
            wasGenerating = true;
            idleSince = 0;
            return { ok: false, reason: "Gemini is currently generating" };
          }
        }
      }
      if (!force && !fromAlarm && now - idleSince < SETTLE_MS) return { ok: false, reason: "Settling" };
      if (!force && now - lastSendAt < MIN_SEND_COOLDOWN_MS) return { ok: false, reason: "Cooldown" };

      const composer = findComposer();
      if (!composer) return { ok: false, reason: "Composer not found on page" };
      if (!force && composerHasDraft(composer)) return { ok: false, reason: "Draft text in composer" };

      const cleanOverride = String(overrideLoopId || "").trim();
      const targetLoopId = cleanOverride || (await resolveLoopIdForThisChat(force));
      if (!targetLoopId && !force) {
        return { ok: false, reason: "Waiting for an unclaimed active loop" };
      }

      sending = true;
      try {
        const body = {};
        if (targetLoopId) body.loop_id = targetLoopId;
        if (continuePrompt) body.prompt = continuePrompt;

        const resp = await bridgeRequest("/next", "POST", body);
        if (!resp.ok || resp.offline) {
          return { ok: false, reason: "Bridge offline (run start-bridge.bat)" };
        }

        const st = resp.data?.status || "IDLE";
        if (
          targetLoopId &&
          !cleanOverride &&
          binding &&
          binding.enabled &&
          (st === "DONE" || st === "STOPPED" || st === "MAX_ITERATIONS" || st === "IDLE")
        ) {
          await saveBindingForPath(tickPath, null);
          showToast(`Loop ${targetLoopId} finished (${st})`);
          return { ok: false, reason: `Loop ${targetLoopId} is ${st}` };
        }

        const promptText = resp.data?.prompt || "";
        if (resp.data && resp.data.should_send && promptText) {
          if (window.location.pathname !== tickPath) {
            return { ok: false, reason: "Navigated away before send" };
          }
          const ok = await injectAndSend(promptText);
          if (ok) {
            lastSendAt = Date.now();
            idleSince = 0;
            return { ok: true, reason: `Sent continuation for ${resp.data.loop_id || "active loop"}` };
          }
          return { ok: false, reason: "Failed to inject prompt" };
        }
        return { ok: false, reason: `Loop status is ${st}` };
      } finally {
        sending = false;
      }
    } finally {
      tickRunning = false;
    }
  }

  chrome.storage.onChanged.addListener(() => {
    if (!chrome.runtime?.id) return;
    loadConfig().catch(() => {});
  });

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "SEND_NOW") {
      loadConfig()
        .then(() => tick(true, false, msg.loopId || ""))
        .then((res) => sendResponse(res));
      return true;
    }
    if (msg && msg.type === "TRIGGER_TICK") {
      loadConfig()
        .then(() => tick(false, true))
        .then((res) => sendResponse(res));
      return true;
    }
    if (msg && msg.type === "GET_PAGE_INFO") {
      sendResponse({
        pathname: window.location.pathname,
        generating: isGenerating(),
        hasComposer: Boolean(findComposer())
      });
      return false;
    }
    return false;
  });

  document.addEventListener(
    "keydown",
    (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey) {
        armAutoAttachIfTriggered();
      }
    },
    true
  );

  document.addEventListener(
    "click",
    (e) => {
      const target = e.target;
      if (!(target instanceof Element)) return;
      const btn = target.closest(
        'button[aria-label*="Send" i], button[aria-label*="Submit" i], button[data-test-id="send-button"], button.send-button'
      );
      if (btn) {
        armAutoAttachIfTriggered();
      }
    },
    true
  );

  loadConfig().then(() => {
    startKeepAlivePort();
    pollTimerId = setInterval(() => tick(false, false), POLL_MS);
  });
})();
