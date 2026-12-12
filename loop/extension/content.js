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
  const SWARM_MENTION_RE = /@gembridge-swarm\b/i;
  const SWARM_CHIP_RE = /^@?gembridge-swarm$/i;
  const TOAST_LABEL = "GemBridge Loop";
  const QUOTA_LIMIT_RE =
    /(?:you(?:'ve| have)?\s+(?:reached|hit)\s+your\s+[^.\n]{0,40}limit|usage\s+limit|message\s+limit|rate\s+limit|quota\s+(?:exceeded|reached)|limit\s+(?:reached|resets?)|too\s+many\s+requests|try\s+again\s+(?:in\s+\d+|at\s+\d+|after\s+\d+)|mencapai\s+batas|batas\s+penggunaan|coba\s+lagi\s+(?:dalam\s+\d+|pukul\s+\d+))/i;
  const NO_PROGRESS_BACKOFF_MIN = [1, 15, 30, 60];

  let bindings = {};
  let swarmBindings = {};
  let continuePrompt = "";
  let lastPathname = normalizeChatPath(window.location.pathname);
  let initialUserQueryCount = document.querySelectorAll("user-query").length;
  let lastUserSubmitAt = 0;
  let wasGenerating = false;
  let idleSince = 0;
  let lastSendAt = 0;
  let sending = false;
  let tickRunning = false;
  let pendingAutoAttachUntil = 0;
  let pendingSwarmAttachUntil = 0;
  let lastSentLoopId = "";
  let lastSentIteration = -1;
  let consecutiveNoProgress = 0;
  let localCooldownUntil = 0;
  let cooldownBackedByBridge = false;
  let handledQuotaSignature = "";
  let pollTimerId = null;
  let keepAlivePort = null;
  let keepAliveTimerId = null;
  const swarmInitSeen = new Set();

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
      'button[aria-label*="Kirim" i]',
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
    for (const icon of document.querySelectorAll('mat-icon[fonticon="send"], mat-icon[data-mat-icon-name="send"]')) {
      const btn = icon.closest("button");
      if (btn && isVisible(btn) && !btn.disabled && btn.getAttribute("aria-disabled") !== "true") {
        return btn;
      }
    }
    return null;
  }

  function findStopButton() {
    const selectors = [
      'button[aria-label*="Stop" i]',
      'button[aria-label*="Berhenti" i]',
      'button[aria-label*="Hentikan" i]',
      'button[data-test-id="stop-button"]',
      "button.stop-button"
    ];
    for (const sel of selectors) {
      for (const node of document.querySelectorAll(sel)) {
        if (isVisible(node)) return node;
      }
    }
    for (const icon of document.querySelectorAll('mat-icon[fonticon="stop"], mat-icon[data-mat-icon-name="stop"]')) {
      const btn = icon.closest("button");
      if (btn && isVisible(btn)) return btn;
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

  function isButtonDisabled(btn) {
    return Boolean(
      !btn ||
      btn.disabled ||
      btn.hasAttribute?.("disabled") ||
      btn.getAttribute?.("aria-disabled") === "true"
    );
  }

  function isInsideCodeBlock(el) {
    return Boolean(el && el.closest && el.closest("pre, code, code-block, .code-block, .code-block-decoration"));
  }

  function buttonsShareInnerContainer(a, b, rootBox, maxHops = 4) {
    const ancestors = new Set();
    let cur = a.parentElement;
    for (let i = 0; i < maxHops && cur && cur !== rootBox; i += 1) {
      ancestors.add(cur);
      cur = cur.parentElement;
    }
    cur = b.parentElement;
    for (let i = 0; i < maxHops && cur && cur !== rootBox; i += 1) {
      if (ancestors.has(cur)) return true;
      cur = cur.parentElement;
    }
    return false;
  }

  function hasPendingConfirmationCard() {
    const confirmRe =
      /^(?:confirm|allow|allow\s+once|always\s+allow|allow\s+always|allow\s+this\s+time|approve|approve\s*(?:&|and)\s*run|confirm\s*(?:&|and)\s*run|run|run\s+tool|continue|proceed|accept|yes,?\s*(?:allow|continue|proceed)|izinkan|izinkan\s+sekali|selalu\s+izinkan|setuju|konfirmasi)$/i;
    const cancelRe =
      /^(?:cancel|deny|decline|reject|don'?t\s+allow|do\s+not\s+allow|never\s+allow|skip|dismiss|no|batal|tolak|jangan\s+izinkan)$/i;

    const containers = [];
    for (const el of document.querySelectorAll(
      '[role="dialog"], [role="alertdialog"], [data-test-id*="confirm" i], [data-test-id*="approval" i]'
    )) {
      containers.push({ box: el, requireInnerContainer: false });
    }
    // Only inspect the latest model-response (never stale historical turns, and not if a newer user-query followed)
    const turns = document.querySelectorAll("model-response, user-query");
    if (turns.length > 0) {
      const latestTurn = turns[turns.length - 1];
      if ((latestTurn.tagName || "").toLowerCase() === "model-response") {
        containers.push({ box: latestTurn, requireInnerContainer: true });
      }
    }

    for (const { box, requireInnerContainer } of containers) {
      if (!isVisible(box)) continue;
      const confirmBtns = [];
      const cancelBtns = [];
      for (const btn of box.querySelectorAll('button, [role="button"]')) {
        if (!isVisible(btn) || isButtonDisabled(btn) || isInsideCodeBlock(btn)) continue;
        const lbl = (visibleLabelText(btn) || btn.getAttribute?.("aria-label") || "").replace(/\s+/g, " ").trim();
        if (!lbl || lbl.length > 36) continue;
        if (confirmRe.test(lbl)) confirmBtns.push(btn);
        else if (cancelRe.test(lbl)) cancelBtns.push(btn);
      }
      if (confirmBtns.length === 0 || cancelBtns.length === 0) continue;
      if (!requireInnerContainer) return true;
      for (const cBtn of confirmBtns) {
        for (const xBtn of cancelBtns) {
          if (buttonsShareInnerContainer(cBtn, xBtn, box, 4)) return true;
        }
      }
    }
    return false;
  }

  function parseResetDelayMinutes(text) {
    const s = String(text || "");
    // 1. Relative duration: e.g. "in 4 hours 15 minutes", "in 45 min", "dalam 3 jam 20 menit"
    // Require at least one duration unit so earlier "in <app name>" doesn't swallow the match.
    const relRe =
      /(?:in|dalam)\s+(?:(\d{1,2})\s*(?:hours?|hrs?|h|jam)\b(?:\s*(?:and|dan)?\s*(\d{1,3})\s*(?:minutes?|mins?|m|menit)\b)?|(\d{1,3})\s*(?:minutes?|mins?|m|menit)\b)/i;
    const rel = s.match(relRe);
    if (rel) {
      const hrs = Number(rel[1] || 0);
      const minsOnly = Number(rel[2] || rel[3] || 0);
      const mins = hrs * 60 + minsOnly;
      if (mins >= 1 && mins <= 360) {
        return Math.min(360, Math.max(5, mins + 2));
      }
    }

    // 2. Clock time: e.g. "resets at 6:30 PM", "until 18:15", "after 5 PM", "pukul 18.15"
    // Require either :MM/.MM or am/pm so "after 2 hours" or "until 2026" won't match.
    const clockRe =
      /(?:at|until|after|pukul)\s+(\d{1,2})(?:[:.](\d{2})(?:\s*(am|pm))?|\s*(am|pm))\b/i;
    const clk = s.match(clockRe);
    if (clk) {
      let hr = Number(clk[1]);
      const mn = Number(clk[2] || 0);
      const ampm = (clk[3] || clk[4] || "").toLowerCase();
      if (ampm && (hr < 1 || hr > 12)) return 0;
      if (ampm === "pm" && hr < 12) hr += 12;
      if (ampm === "am" && hr === 12) hr = 0;
      if (hr >= 0 && hr <= 23 && mn >= 0 && mn <= 59) {
        const now = new Date();
        const target = new Date(now.getTime());
        target.setHours(hr, mn, 0, 0);
        if (target.getTime() <= now.getTime() + 60000) {
          target.setDate(target.getDate() + 1);
        }
        const diffMin = Math.ceil((target.getTime() - now.getTime()) / 60000);
        if (diffMin >= 2 && diffMin <= 360) {
          return Math.min(360, diffMin + 2);
        }
      }
    }
    return 0;
  }

  function detectQuotaLimit() {
    // Check visible banners, alerts, snackbars, dialogs
    const bannerSelectors = [
      '[role="alert"]',
      "mat-snack-bar-container",
      ".cdk-overlay-container [role=\"dialog\"]",
      '[data-test-id*="limit" i]',
      '[data-test-id*="quota" i]',
      '[data-test-id*="error" i]',
      "message-content.error"
    ];
    for (const sel of bannerSelectors) {
      for (const node of document.querySelectorAll(sel)) {
        if (!isVisible(node)) continue;
        const txt = (node.innerText || node.textContent || "").trim();
        if (txt && txt.length <= 600 && QUOTA_LIMIT_RE.test(txt)) {
          return {
            detected: true,
            text: txt,
            minutes: parseResetDelayMinutes(txt),
            signature: `banner:${txt.slice(0, 80)}`
          };
        }
      }
    }

    // Check only the very last model-response, and only if short plain text (no code blocks)
    const responses = document.querySelectorAll("model-response");
    if (responses.length > 0) {
      const last = responses[responses.length - 1];
      if (isVisible(last) && !last.querySelector("pre, code")) {
        const txt = (last.innerText || last.textContent || "").trim();
        if (txt && txt.length <= 450 && QUOTA_LIMIT_RE.test(txt)) {
          return {
            detected: true,
            text: txt,
            minutes: parseResetDelayMinutes(txt),
            signature: `resp:${responses.length}:${txt.slice(0, 80)}`
          };
        }
      }
    }
    return { detected: false, text: "", minutes: 0, signature: "" };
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
      if (!inserted || !(composer.textContent || "").trim()) {
        composer.textContent = text;
        composer.dispatchEvent(new InputEvent("input", { bubbles: true, data: text, inputType: "insertText" }));
      }
    }

    let btn = null;
    for (let i = 0; i < 5; i++) {
      await new Promise((r) => setTimeout(r, 200));
      btn = findSendButton();
      if (btn) break;
    }
    const prevQueryCount = document.querySelectorAll("user-query").length;
    if (btn) {
      btn.click();
    } else {
      composer.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true })
      );
    }
    // Verify the message actually submitted instead of being suppressed or wiped in a background tab
    for (let i = 0; i < 4; i++) {
      await new Promise((r) => setTimeout(r, 150));
      const cur = findComposer();
      const remaining = cur
        ? (cur.tagName === "TEXTAREA" ? cur.value || "" : cur.innerText || cur.textContent || "").trim()
        : "";
      const submitted =
        isGenerating() ||
        document.querySelectorAll("user-query").length > prevQueryCount ||
        (!remaining && Boolean(btn));
      if (submitted) return true;
    }
    if (document.hidden) {
      const cur = findComposer();
      if (cur) {
        if (cur.tagName === "TEXTAREA") cur.value = "";
        else cur.textContent = "";
        cur.dispatchEvent(new Event("input", { bubbles: true }));
      }
      return false;
    }
    return Boolean(btn);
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

  function mergeBindingEntry(prev, next) {
    if (!prev) return next;
    if (!next) return prev;
    const prevBound = Boolean(prev.enabled && String(prev.loopId || "").trim());
    const nextBound = Boolean(next.enabled && String(next.loopId || "").trim());
    if (prevBound !== nextBound) return nextBound ? next : prev;
    if (Boolean(prev.enabled) !== Boolean(next.enabled)) return next.enabled ? next : prev;
    return (next.createdAt || 0) >= (prev.createdAt || 0) ? next : prev;
  }

  async function loadConfig() {
    const data = await chrome.storage.local.get([
      "bindings",
      "swarmBindings",
      "enabled",
      "pinnedPath",
      "continuePrompt"
    ]);
    const rawB = data.bindings && typeof data.bindings === "object" ? data.bindings : {};
    const b = {};
    for (const [k, v] of Object.entries(rawB)) {
      const norm = normalizeChatPath(k);
      b[norm] = mergeBindingEntry(b[norm], v);
    }
    if (Object.keys(b).length === 0 && data.enabled && data.pinnedPath) {
      b[normalizeChatPath(data.pinnedPath)] = {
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
    swarmBindings =
      data.swarmBindings && typeof data.swarmBindings === "object" ? { ...data.swarmBindings } : {};
    continuePrompt = String(data.continuePrompt || "").trim();
  }

  async function saveSwarmBinding(chatPath, patch) {
    const normPath = normalizeChatPath(chatPath);
    if (!normPath || normPath === "/") return;
    const resp = await sendRuntimeMessageOnce({ type: "UPDATE_SWARM_BINDING", chatPath: normPath, patch });
    if (resp && resp.ok && resp.swarmBindings) {
      swarmBindings = resp.swarmBindings;
      return;
    }
    const fresh = await chrome.storage.local.get(["swarmBindings"]);
    const next =
      fresh.swarmBindings && typeof fresh.swarmBindings === "object" ? { ...fresh.swarmBindings } : {};
    if (patch === null) {
      delete next[normPath];
      if (chatPath !== normPath) delete next[chatPath];
    } else {
      next[normPath] = { ...(next[normPath] || {}), ...patch, updatedAt: Date.now() };
    }
    swarmBindings = next;
    try {
      await chrome.storage.local.set({ swarmBindings: next });
    } catch {}
  }

  async function saveBindingForPath(targetPath, patch) {
    const normTarget = normalizeChatPath(targetPath);
    const resp = await sendRuntimeMessageOnce({ type: "UPDATE_BINDING", chatPath: normTarget, patch });
    if (resp && resp.ok && resp.bindings) {
      bindings = resp.bindings;
      return;
    }
    // Fallback if service worker was temporarily unreachable
    const fresh = await chrome.storage.local.get(["bindings"]);
    const rawB = fresh.bindings && typeof fresh.bindings === "object" ? fresh.bindings : {};
    const next = {};
    for (const [k, v] of Object.entries(rawB)) {
      const norm = normalizeChatPath(k);
      next[norm] = mergeBindingEntry(next[norm], v);
    }
    if (patch === null) {
      delete next[normTarget];
    } else {
      next[normTarget] = { ...(next[normTarget] || {}), ...patch };
    }
    bindings = next;
    try {
      await chrome.storage.local.set({ bindings: next });
    } catch {}
  }

  function normalizeChatPath(p) {
    const raw = String(p || "").split(/[?#]/)[0].replace(/\/+$/, "");
    // Canonicalize /u/0/... to /... so default account 0 never duplicates bindings,
    // while /u/1/, /u/2/, /u/3/, /u/10/, ... remain distinct per-account paths.
    return raw.replace(/^\/u\/0(?=\/|$)/, "") || "/";
  }

  function isRealChatPath(p) {
    const norm = normalizeChatPath(p);
    return /^\/(?:u\/\d+\/)?(?:(?:app|tasks?)\/[A-Za-z0-9_-]{6,}|gem\/[A-Za-z0-9_-]+\/[A-Za-z0-9_-]{6,})$/.test(norm);
  }

  function saveThisBinding(patch) {
    return saveBindingForPath(normalizeChatPath(window.location.pathname), patch);
  }

  function composerMentionsPattern(el, textRe, chipRe) {
    if (!el) return false;
    const text =
      el.tagName === "TEXTAREA"
        ? el.value || ""
        : el.innerText || el.textContent || "";
    if (textRe.test(text)) return true;
    if (el.querySelectorAll) {
      for (const chip of el.querySelectorAll(
        '[contenteditable="false"], [data-test-id*="mention" i], .mention, .chip, mat-chip'
      )) {
        if (chipRe.test((chip.textContent || "").trim())) return true;
      }
    }
    return false;
  }

  function elementMentionsLoopSkill(el) {
    return composerMentionsPattern(el, SKILL_MENTION_RE, SKILL_CHIP_RE);
  }

  function composerMentionsSkill(composer) {
    return elementMentionsLoopSkill(composer);
  }

  function composerMentionsSwarm(composer) {
    return composerMentionsPattern(composer, SWARM_MENTION_RE, SWARM_CHIP_RE);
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
    // Catch newly sent user messages mentioning @gembridge-loop only when the user actually
    // submitted within the last 15s (prevents false attach when Angular hydrates old chats).
    const queries = document.querySelectorAll("user-query");
    if (queries.length > initialUserQueryCount) {
      initialUserQueryCount = queries.length;
      if (!sending && Date.now() - lastSendAt >= MIN_SEND_COOLDOWN_MS && Date.now() - lastUserSubmitAt <= 15000) {
        const latest = queries[queries.length - 1];
        if (elementMentionsLoopSkill(latest)) {
          pendingAutoAttachUntil = Math.max(pendingAutoAttachUntil, Date.now() + AUTO_ATTACH_WINDOW_MS);
        }
      }
    }
    if (pendingAutoAttachUntil <= Date.now()) return;
    const currentPath = normalizeChatPath(window.location.pathname);
    if (!isRealChatPath(currentPath)) return;
    pendingAutoAttachUntil = 0;

    await loadConfig();
    const existing = bindings[currentPath];
    if (!existing || !existing.enabled) {
      await saveBindingForPath(currentPath, {
        loopId: "",
        enabled: true,
        autoAttached: true,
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
          autoAttached: true,
          title: "",
          createdAt: Date.now()
        });
        showToast("Re-armed chat for new loop");
      }
    }
  }

  async function tryCompleteSwarmCoordinatorAttach() {
    if (!chrome.runtime?.id) return;
    if (pendingSwarmAttachUntil <= Date.now()) return;
    const currentPath = window.location.pathname;
    if (!isRealChatPath(currentPath)) return;
    pendingSwarmAttachUntil = 0;

    await loadConfig();
    const stResp = await bridgeRequest("/swarm/state", "GET");
    const sw = stResp.ok && stResp.data?.swarm ? stResp.data.swarm : null;
    const swarmId = sw && sw.status === "ACTIVE" ? sw.swarm_id : "";
    await saveSwarmBinding(currentPath, {
      swarmId,
      handle: "coordinator",
      enabled: true
    });
    if (swarmId) {
      const m = currentPath.match(/^\/u\/(\d+)\//);
      await bridgeRequest("/swarm/spawn-ack", "POST", {
        swarm_id: swarmId,
        handle: "coordinator",
        chat_path: currentPath,
        account_slot: m ? `u/${m[1]}` : "u/0"
      });
    }
    showToast("Swarm @coordinator attached");
  }

  function armAutoAttachIfTriggered() {
    if (!chrome.runtime?.id || sending) return;
    lastUserSubmitAt = Date.now();
    const composer = findComposer();
    if (!composer) return;
    if (composerMentionsSkill(composer)) {
      pendingAutoAttachUntil = Date.now() + AUTO_ATTACH_WINDOW_MS;
      tryCompleteAutoAttach();
    }
    if (composerMentionsSwarm(composer)) {
      pendingSwarmAttachUntil = Date.now() + AUTO_ATTACH_WINDOW_MS;
      tryCompleteSwarmCoordinatorAttach();
    }
  }

  function getThisBinding() {
    return bindings[normalizeChatPath(window.location.pathname)] || null;
  }

  function findMentionedLoopIdInChat() {
    const nodes = Array.from(document.querySelectorAll("model-response, user-query"));
    for (let i = nodes.length - 1; i >= Math.max(0, nodes.length - 6); i--) {
      const txt = nodes[i]?.innerText || nodes[i]?.textContent || "";
      const matches = txt.match(/\blp_[0-9a-f]{8}\b/gi);
      if (matches && matches.length > 0) {
        return matches[matches.length - 1].toLowerCase();
      }
    }
    return "";
  }

  async function resolveLoopIdForThisChat(force, targetPath = normalizeChatPath(window.location.pathname)) {
    const binding = bindings[targetPath] || null;
    if (binding && binding.loopId) {
      return binding.loopId;
    }

    // Serialized through background service worker so two tabs can never claim the same loop
    const hintLoopId = findMentionedLoopIdInChat();
    const resp = await sendRuntimeMessageOnce({
      type: "CLAIM_LOOP",
      chatPath: targetPath,
      hintLoopId,
      force: Boolean(force)
    });
    if (resp && resp.ok && resp.endedLoopId) {
      await loadConfig();
      showToast(`Loop ${resp.endedLoopId} already ${resp.endedStatus}`);
      return "";
    }
    if (resp && resp.ok && resp.loopId) {
      if (resp.newlyBound) {
        await loadConfig();
        showToast(`Bound to ${resp.title || resp.loopId}`);
      }
      return resp.loopId;
    }
    // Expire stale unbound auto-attach after 3 minutes so an idle chat can never become a zombie thief
    if (!force && binding && binding.autoAttached && !binding.loopId && binding.createdAt && Date.now() - binding.createdAt > 180000) {
      await saveBindingForPath(targetPath, null);
    }
    return "";
  }

  async function tick(force = false, fromAlarm = false, overrideLoopId = "") {
    if (!chrome.runtime?.id) {
      if (pollTimerId) clearInterval(pollTimerId);
      return { ok: false, reason: "Extension reloaded" };
    }
    if (tickRunning) return { ok: false, reason: "Already checking" };
    tickRunning = true;
    try {
      const tickPath = normalizeChatPath(window.location.pathname);
      if (tickPath !== lastPathname) {
        lastPathname = tickPath;
        initialUserQueryCount = document.querySelectorAll("user-query").length;
        wasGenerating = false;
        idleSince = 0;
        lastSendAt = 0;
        lastSentLoopId = "";
        lastSentIteration = -1;
        consecutiveNoProgress = 0;
        localCooldownUntil = 0;
        cooldownBackedByBridge = false;
        handledQuotaSignature = "";
      }
      await tryCompleteAutoAttach();
      await tryCompleteSwarmCoordinatorAttach();
      if (sending) return { ok: false, reason: "Already sending" };

      const binding = bindings[tickPath] || null;
      if (!force && (!binding || !binding.enabled)) {
        return { ok: false, reason: "Not attached" };
      }

      if (force) {
        consecutiveNoProgress = 0;
        localCooldownUntil = 0;
        cooldownBackedByBridge = false;
        handledQuotaSignature = "";
      }

      const now = Date.now();
      // If background.js nudged us (fromAlarm=true), SQLite already transitioned back to ACTIVE
      // (either sleep expired or user manually woke via CLI/Viewer), so release bridge-backed cooldown.
      if (fromAlarm && cooldownBackedByBridge && localCooldownUntil > now) {
        localCooldownUntil = 0;
        cooldownBackedByBridge = false;
      }
      if (!force && localCooldownUntil > now) {
        const remSec = Math.ceil((localCooldownUntil - now) / 1000);
        return { ok: false, reason: `Rate-limit cooldown (${remSec}s)` };
      }

      // Check confirmation cards BEFORE isGenerating()/SETTLE_MS/MIN_SEND_COOLDOWN_MS because
      // Gemini keeps the Stop button / streaming indicator visible while paused on a tool approval card.
      if (!force && hasPendingConfirmationCard()) {
        if (!fromAlarm && document.hidden) {
          sendRuntimeMessageOnce({ type: "REQUEST_CONFIRMATION_FOCUS" }).catch(() => {});
        }
        return { ok: false, waitingConfirmation: true, reason: "Waiting for user confirmation" };
      }

      const gen = isGenerating();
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
          if (normalizeChatPath(window.location.pathname) !== tickPath) {
            return { ok: false, reason: "Navigated away" };
          }
          if (!force && hasPendingConfirmationCard()) {
            return { ok: false, waitingConfirmation: true, reason: "Waiting for user confirmation" };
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
      if (!composer && !document.hidden) return { ok: false, reason: "Composer not found on page" };
      if (!force && composer && composerHasDraft(composer)) return { ok: false, reason: "Draft text in composer" };

      const cleanOverride = String(overrideLoopId || "").trim();
      const targetLoopId = cleanOverride || (await resolveLoopIdForThisChat(force, tickPath));
      if (!targetLoopId && !force) {
        return { ok: false, reason: "Waiting for an unclaimed active loop" };
      }

      // Layer 1: Detect Gemini 5-hour / usage-limit banner or error response before spamming
      // (Skip a stale historical signature we already slept through so post-reset probe can run)
      if (!force) {
        const quota = detectQuotaLimit();
        if (quota.detected && quota.signature !== handledQuotaSignature) {
          handledQuotaSignature = quota.signature;
          const sleepMin =
            quota.minutes ||
            NO_PROGRESS_BACKOFF_MIN[Math.min(consecutiveNoProgress + 1, NO_PROGRESS_BACKOFF_MIN.length - 1)];
          consecutiveNoProgress += 1;
          localCooldownUntil = Date.now() + sleepMin * 60 * 1000;
          cooldownBackedByBridge = false;
          if (targetLoopId) {
            const slResp = await bridgeRequest("/sleep", "POST", {
              loop_id: targetLoopId,
              sleep_minutes: sleepMin,
              reason: `Gemini quota limit detected: ${quota.text.slice(0, 120)}`
            });
            if (slResp && slResp.ok) cooldownBackedByBridge = true;
          }
          showToast(`Gemini limit detected — sleeping ${sleepMin}m`);
          return { ok: false, reason: `Gemini limit detected (sleeping ${sleepMin}m)` };
        }
      }

      sending = true;
      try {
        const body = {};
        if (targetLoopId) body.loop_id = targetLoopId;
        if (continuePrompt) body.prompt = continuePrompt;
        if (force) body.force = true;

        const resp = await bridgeRequest("/next", "POST", body);
        if (resp.offline) {
          return { ok: false, reason: "Bridge offline (run start-bridge.bat)" };
        }
        if (!resp.ok) {
          return { ok: false, reason: resp.data?.error || `Bridge error (${resp.statusCode || resp.status || "unknown"})` };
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
          // Focus hidden tabs BEFORE incrementing backoff or touching the composer:
          // Chrome/Opera GX background tabs throttle timers & break Quill insertText.
          if (!force && document.hidden) {
            if (!fromAlarm) {
              sendRuntimeMessageOnce({ type: "REQUEST_SEND_FOCUS" }).catch(() => {});
            }
            return { ok: false, needsFocus: true, reason: "Background tab needs focus to send" };
          }
          if (!findComposer()) {
            return { ok: false, reason: "Composer not found on page" };
          }
          const respLoopId = String(resp.data.loop_id || targetLoopId || "");
          const respIter = Number(resp.data.iteration ?? -1);

          // Layer 2: Stalled-iteration backoff (handles silent 5-hr quota walls or dropped turns)
          if (!force && respLoopId && respLoopId === lastSentLoopId && respIter === lastSentIteration) {
            consecutiveNoProgress += 1;
            const idx = Math.min(consecutiveNoProgress - 1, NO_PROGRESS_BACKOFF_MIN.length - 1);
            const backoffMin = NO_PROGRESS_BACKOFF_MIN[idx];
            localCooldownUntil = Date.now() + backoffMin * 60 * 1000;
            cooldownBackedByBridge = false;
            if (consecutiveNoProgress >= 2) {
              const slResp = await bridgeRequest("/sleep", "POST", {
                loop_id: respLoopId,
                sleep_minutes: backoffMin,
                reason: `No iteration progress after ${consecutiveNoProgress} sends (possible 5h limit)`
              });
              if (slResp && slResp.ok) cooldownBackedByBridge = true;
              showToast(`No progress — sleeping ${backoffMin}m (possible limit)`);
              return { ok: false, reason: `No progress — sleeping ${backoffMin}m` };
            }
          } else {
            consecutiveNoProgress = 0;
          }

          if (normalizeChatPath(window.location.pathname) !== tickPath) {
            return { ok: false, reason: "Navigated away before send" };
          }
          const ok = await injectAndSend(promptText);
          if (ok) {
            lastSendAt = Date.now();
            idleSince = 0;
            lastSentLoopId = respLoopId;
            lastSentIteration = respIter;
            return { ok: true, reason: `Sent continuation for ${respLoopId || "active loop"}` };
          }
          return { ok: false, needsFocus: Boolean(document.hidden), reason: document.hidden ? "Background tab suppressed send" : "Failed to inject prompt" };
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

  function isInsideExcludedChrome(el) {
    if (!el || !el.closest) return false;
    return Boolean(
      el.closest(
        'nav, aside, header, [role="navigation"], [role="dialog"], mat-sidenav, bard-sidenav, side-navigation, .sidenav'
      )
    );
  }

  function visibleLabelText(el) {
    if (!el) return "";
    const parts = [];
    const walk = (node) => {
      if (!node) return;
      if (node.nodeType === 3) {
        const t = (node.nodeValue || "").trim();
        if (t) parts.push(t);
        return;
      }
      if (node.nodeType !== 1) return;
      const tag = (node.tagName || "").toLowerCase();
      if (tag === "mat-icon" || tag === "svg" || tag === "style" || tag === "script") return;
      if (node.getAttribute && node.getAttribute("aria-hidden") === "true") return;
      const cls = typeof node.className === "string" ? node.className : "";
      if (/(?:^|\s)(?:mat-icon|material-icons|material-symbols|google-symbols)/i.test(cls)) return;
      for (const child of node.childNodes || []) walk(child);
    };
    walk(el);
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  function controlLabel(el) {
    if (!el) return { text: "", aria: "" };
    const text = visibleLabelText(el);
    const aria = (el.getAttribute && el.getAttribute("aria-label") ? el.getAttribute("aria-label") : "")
      .replace(/\s+/g, " ")
      .trim();
    return { text, aria };
  }

  function isTaskControl(el) {
    const { text, aria } = controlLabel(el);
    const exactRe = /^(?:task|tasks|tugas)(?:\s+mode)?$/i;
    const switchRe = /^switch\s+to\s+tasks?(?:\s+mode)?$/i;
    return exactRe.test(text) || exactRe.test(aria) || switchRe.test(aria);
  }

  function isChatControl(el) {
    const { text, aria } = controlLabel(el);
    const exactRe = /^(?:chat|obrolan)(?:\s+mode)?$/i;
    const switchRe = /^switch\s+to\s+chat(?:\s+mode)?$/i;
    return exactRe.test(text) || exactRe.test(aria) || switchRe.test(aria);
  }

  function isControlSelected(el) {
    if (!el) return false;
    const targets = [el];
    if (el.closest) {
      const host = el.closest("mat-button-toggle, [role='tab'], [role='radio']");
      if (host && host !== el) targets.push(host);
    }
    for (const node of targets) {
      if (
        node.getAttribute?.("aria-selected") === "true" ||
        node.getAttribute?.("aria-pressed") === "true" ||
        node.getAttribute?.("aria-checked") === "true" ||
        node.getAttribute?.("data-selected") === "true" ||
        node.getAttribute?.("data-active") === "true"
      ) {
        return true;
      }
      const cls = typeof node.className === "string" ? node.className : "";
      if (
        /(?:^|\s)(?:selected|active|is-selected|is-active|mdc-tab--active|mat-mdc-tab-active|mat-button-toggle-checked)(?:\s|$)/i.test(
          cls
        )
      ) {
        return true;
      }
    }
    return false;
  }

  function findTaskModeToggle() {
    const ctrlSel =
      'button, [role="button"], [role="tab"], [role="radio"], [role="switch"], [role="option"], [role="menuitemradio"]';
    const candidates = Array.from(document.querySelectorAll(ctrlSel)).filter(
      (el) => isVisible(el) && !isInsideExcludedChrome(el) && isTaskControl(el)
    );
    if (!candidates.length) return null;

    // Priority 1: Task control paired with a nearby Chat control (Chat | Task switcher)
    for (const el of candidates) {
      let ancestor = el.parentElement;
      for (let depth = 0; depth < 4 && ancestor; depth += 1) {
        const siblings = ancestor.querySelectorAll(ctrlSel);
        for (const sib of siblings) {
          if (sib !== el && isVisible(sib) && isChatControl(sib)) {
            return el;
          }
        }
        ancestor = ancestor.parentElement;
      }
    }

    // Priority 2: Task control inside main content / composer region
    for (const el of candidates) {
      if (el.closest('main, [role="main"], chat-window, input-area-v2')) {
        return el;
      }
    }
    return null;
  }

  async function ensureTaskMode(maxWaitMs = 4000) {
    const deadline = Date.now() + maxWaitMs;
    let toggle = null;
    while (Date.now() < deadline) {
      toggle = findTaskModeToggle();
      if (toggle) break;
      await new Promise((r) => setTimeout(r, 200));
    }
    if (!toggle) return { ok: false, reason: "Task toggle not found" };
    if (isControlSelected(toggle)) return { ok: true, alreadyActive: true };

    try {
      toggle.click();
    } catch {
      return { ok: false, reason: "Click failed" };
    }

    const settleDeadline = Date.now() + 2500;
    while (Date.now() < settleDeadline) {
      await new Promise((r) => setTimeout(r, 150));
      const fresh = findTaskModeToggle() || toggle;
      if (isControlSelected(fresh)) {
        await new Promise((r) => setTimeout(r, 250));
        return { ok: true, clicked: true };
      }
    }
    // Even if aria-selected isn't reflected, wait briefly for composer transition
    await new Promise((r) => setTimeout(r, 300));
    return { ok: true, clicked: true, unconfirmed: true };
  }

  async function handleSwarmInit(payload) {
    if (!payload || !payload.swarmId || !payload.handle) return { ok: false, reason: "Invalid payload" };
    const initKey = `${payload.swarmId}:${payload.handle}`;
    if (swarmInitSeen.has(initKey)) return { ok: true, deduped: true };
    swarmInitSeen.add(initKey);
    // Wait up to 15s for composer to render on newly opened Gemini tab
    let composer = null;
    for (let i = 0; i < 30; i++) {
      composer = findComposer();
      if (composer) break;
      await new Promise((r) => setTimeout(r, 500));
    }
    if (!composer) {
      swarmInitSeen.delete(initKey);
      return { ok: false, reason: "Composer not ready" };
    }

    const parentHandle = payload.parentHandle || "coordinator";
    const lines = [
      `Use @gembridge-swarm and @Gembridge as @${payload.handle} (${payload.role || "worker"}) in swarm ${payload.swarmId} ("${payload.title || ""}").`,
      `Delegated by: @${parentHandle}`,
      `Brief: ${payload.brief || payload.goal || ""}`
    ];
    if (payload.ownedPaths?.length) lines.push(`Owned files: ${payload.ownedPaths.join(", ")}`);
    if (payload.forbiddenPaths?.length) lines.push(`Do not touch: ${payload.forbiddenPaths.join(", ")}`);
    if (payload.worktreePath) lines.push(`Worktree: ${payload.worktreePath} (branch ${payload.branch || ""})`);
    if (payload.verifyCmd) lines.push(`Verify command: ${payload.verifyCmd}`);
    if (payload.role === "monitor") {
      lines.push(
        "MONITOR RULES: Never edit files, run builds, review code, or do worker tasks. Call swarm_read and swarm_status to check for stalls. Post ONLY to break a real stall: one short post addressed to ONE member (`@handle [stall] #<seq> ...`), citing the post #seq and since when. Never use @all, never reply to replies, and always pass park=true."
      );
    } else {
      lines.push(
        `Start by calling swarm_read(swarm_id='${payload.swarmId}', handle='${payload.handle}'). Complete your brief, then report back via swarm_post(swarm_id='${payload.swarmId}', handle='${payload.handle}', kind='verdict', body='@${parentHandle} ...', park=true) so @${parentHandle} wakes up automatically.`
      );
    }

    let taskModeResult = { ok: false, skipped: true };
    if ((payload.mode || "task") === "task") {
      taskModeResult = await ensureTaskMode();
      // Re-verify composer is mounted after switching from Chat to Task mode
      for (let i = 0; i < 10; i++) {
        if (findComposer()) break;
        await new Promise((r) => setTimeout(r, 250));
      }
    }

    sending = true;
    try {
      const ok = await injectAndSend(lines.join("\n"));
      if (!ok) {
        swarmInitSeen.delete(initKey);
        return {
          ok: false,
          needsFocus: Boolean(document.hidden),
          reason: document.hidden ? "Background tab suppressed brief send" : "Failed to inject brief"
        };
      }
      lastSendAt = Date.now();
      showToast(taskModeResult.ok ? `Spawned @${payload.handle} (Task)` : `Spawned @${payload.handle}`);
    } finally {
      sending = false;
    }

    // Wait up to 20s for URL to settle to /u/<slot>/app/<chatId>
    let rawChatPath = window.location.pathname;
    for (let i = 0; i < 40; i++) {
      if (isRealChatPath(window.location.pathname)) {
        rawChatPath = window.location.pathname;
        break;
      }
      await new Promise((r) => setTimeout(r, 500));
    }
    const settled = isRealChatPath(rawChatPath);
    const chatPath = settled ? normalizeChatPath(rawChatPath) : "";
    const slotMatch = String(rawChatPath || "").match(/^\/u\/(\d+)\//);
    const resolvedSlot = slotMatch ? `u/${slotMatch[1]}` : payload.accountSlot || "u/0";
    if (settled) {
      await saveSwarmBinding(chatPath, {
        swarmId: payload.swarmId,
        handle: payload.handle,
        enabled: true
      });
    }
    await bridgeRequest("/swarm/spawn-ack", "POST", {
      swarm_id: payload.swarmId,
      handle: payload.handle,
      chat_path: chatPath,
      account_slot: resolvedSlot
    });
    return { ok: true, chatPath, taskMode: Boolean(taskModeResult.ok) };
  }

  async function handleSwarmTick(swarmId, handle) {
    if (!chrome.runtime?.id || sending || tickRunning) return { ok: false, reason: "Busy" };
    const tickPath = normalizeChatPath(window.location.pathname);
    // Check confirmation cards BEFORE isGenerating()/cooldown so mid-turn tool approvals always surface.
    if (hasPendingConfirmationCard()) {
      return { ok: false, waitingConfirmation: true, reason: "Waiting for user confirmation" };
    }
    if (isGenerating()) {
      wasGenerating = true;
      idleSince = 0;
      return { ok: false, reason: "Generating" };
    }
    if (Date.now() - lastSendAt < MIN_SEND_COOLDOWN_MS) return { ok: false, reason: "Cooldown" };
    const composer = findComposer();
    if (!composer && !document.hidden) return { ok: false, reason: "Composer unavailable" };
    if (composer && composerHasDraft(composer)) return { ok: false, reason: "Composer unavailable or has draft" };

    sending = true;
    try {
      const resp = await bridgeRequest("/swarm/next", "POST", { swarm_id: swarmId, handle });
      if (!resp.ok || resp.offline) return { ok: false, reason: "Bridge offline" };
      const st = resp.data?.status || "WAITING";
      if (st === "KILLED" || st === "DONE" || st === "STOPPED") {
        await saveSwarmBinding(tickPath, null);
        showToast(`Swarm @${handle} ended (${st})`);
        return { ok: false, reason: st };
      }
      if (resp.data?.should_send && resp.data?.prompt) {
        if (normalizeChatPath(window.location.pathname) !== tickPath) {
          return { ok: false, reason: "Navigated away before send" };
        }
        if (document.hidden) {
          return { ok: false, needsFocus: true, reason: "Background tab needs focus to send" };
        }
        if (!findComposer()) {
          return { ok: false, reason: "Composer unavailable" };
        }
        const ok = await injectAndSend(resp.data.prompt);
        if (ok) {
          lastSendAt = Date.now();
          idleSince = 0;
          return { ok: true, reason: `Woke @${handle}` };
        }
        return { ok: false, needsFocus: Boolean(document.hidden), reason: document.hidden ? "Background tab suppressed send" : "Failed to inject prompt" };
      }
      return { ok: false, reason: st };
    } finally {
      sending = false;
    }
  }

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
    if (msg && msg.type === "SWARM_INIT") {
      handleSwarmInit(msg.payload).then((res) => sendResponse(res));
      return true;
    }
    if (msg && msg.type === "TRIGGER_SWARM_TICK") {
      handleSwarmTick(msg.swarmId, msg.handle).then((res) => sendResponse(res));
      return true;
    }
    if (msg && msg.type === "CHECK_CONFIRMATION") {
      sendResponse({
        ok: true,
        waitingConfirmation: hasPendingConfirmationCard(),
        generating: isGenerating()
      });
      return false;
    }
    if (msg && msg.type === "GET_PAGE_INFO") {
      sendResponse({
        pathname: normalizeChatPath(window.location.pathname),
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
        'button[aria-label*="Send" i], button[aria-label*="Submit" i], button[aria-label*="Kirim" i], button[data-test-id="send-button"], button.send-button'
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
