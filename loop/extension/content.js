(() => {
  "use strict";
  if (window.__GEMBRIDGE_LOOP_LOADED__) return;
  window.__GEMBRIDGE_LOOP_LOADED__ = true;

  const POLL_MS = 2000;
  const SETTLE_MS = 3500;
  const MIN_SEND_COOLDOWN_MS = 12000;

  let enabled = false;
  let pinnedPath = "";
  let wasGenerating = false;
  let idleSince = 0;
  let lastSendAt = 0;
  let sending = false;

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

  function injectAndSend(text) {
    const composer = findComposer();
    if (!composer) return false;
    composer.focus();

    if (composer.tagName === "TEXTAREA") {
      composer.value = text;
      composer.dispatchEvent(new Event("input", { bubbles: true }));
    } else {
      // Clear and insert via execCommand so Angular/Quill updates its model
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

    setTimeout(() => {
      const btn = findSendButton();
      if (btn) {
        btn.click();
      } else {
        composer.dispatchEvent(
          new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true })
        );
      }
    }, 350);
    return true;
  }

  function bridgeRequest(path, method = "GET", body = null) {
    return new Promise((resolve) => {
      chrome.runtime.sendMessage({ type: "BRIDGE_REQUEST", path, method, body }, (resp) => {
        if (chrome.runtime.lastError) {
          resolve({ ok: false, offline: true });
          return;
        }
        resolve(resp || { ok: false, offline: true });
      });
    });
  }

  async function loadConfig() {
    const data = await chrome.storage.local.get(["enabled", "pinnedPath"]);
    enabled = Boolean(data.enabled);
    pinnedPath = String(data.pinnedPath || "");
  }

  function isThisChatPinned() {
    if (!enabled) return false;
    if (!pinnedPath) return true;
    return window.location.pathname === pinnedPath;
  }

  async function tick(force = false) {
    if (sending) return { ok: false, reason: "Already sending" };
    if (!force && !isThisChatPinned()) return { ok: false, reason: "Not pinned" };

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
      if (!force) return { ok: false, reason: "Settling" };
    }
    if (!force && now - idleSince < SETTLE_MS) return { ok: false, reason: "Settling" };
    if (!force && now - lastSendAt < MIN_SEND_COOLDOWN_MS) return { ok: false, reason: "Cooldown" };

    const composer = findComposer();
    if (!composer) return { ok: false, reason: "Composer not found on page" };
    if (!force && composerHasDraft(composer)) return { ok: false, reason: "Draft text in composer" };

    sending = true;
    try {
      const resp = await bridgeRequest("/next", "POST", {});
      if (!resp.ok || resp.offline) {
        return { ok: false, reason: "Bridge offline (run start-bridge.bat)" };
      }
      if (resp.data && resp.data.should_send && resp.data.prompt) {
        const ok = injectAndSend(resp.data.prompt);
        if (ok) {
          lastSendAt = Date.now();
          idleSince = 0;
          return { ok: true, reason: "Sent continuation prompt" };
        }
        return { ok: false, reason: "Failed to inject prompt" };
      }
      return { ok: false, reason: `Loop status is ${resp.data?.status || "IDLE"}` };
    } finally {
      sending = false;
    }
  }

  chrome.storage.onChanged.addListener(() => {
    loadConfig();
  });

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "SEND_NOW") {
      tick(true).then((res) => sendResponse(res));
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

  loadConfig().then(() => {
    setInterval(() => tick(false), POLL_MS);
  });
})();
