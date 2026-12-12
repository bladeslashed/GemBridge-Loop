/* Serialized per-window tab Focus Queue for GemBridge Loop & Swarm (v0.5.5).
 *
 * Keeps all subagents and loops inside the same browser window without opening
 * separate browser instances. Tabs only take focus when strictly necessary:
 *  - mode="auto": Opera GX background-tab send suppression or initial Task-mode
 *    spawn. Activates each queued tab in FIFO order, runs its action, and
 *    restores the user's previously active tab once the window's queue drains.
 *  - mode="hold": A tab is waiting on a user confirmation card. Activates the
 *    tab and yields focus to the user without snapping back.
 */
(function (root) {
  "use strict";

  const DEFAULT_SETTLE_MS = 250;
  const DEFAULT_POST_SEND_MS = 500;
  const DEFAULT_HOLD_COOLDOWN_MS = 60000;

  class FocusQueue {
    constructor(adapter = {}, options = {}) {
      this.getActiveTabId = adapter.getActiveTabId || (async () => null);
      this.activateTab = adapter.activateTab || (async () => {});
      this.sleep = adapter.sleep || ((ms) => new Promise((r) => setTimeout(r, ms)));
      this.now = adapter.now || (() => Date.now());
      this.settleMs = options.settleMs ?? DEFAULT_SETTLE_MS;
      this.postSendMs = options.postSendMs ?? DEFAULT_POST_SEND_MS;
      this.holdCooldownMs = options.holdCooldownMs ?? DEFAULT_HOLD_COOLDOWN_MS;

      // windowKey -> { items: [], draining: false, prevActiveTabId: null, heldByUser: false, heldTabId: null }
      this.windows = new Map();
      // tabId -> timestamp of last "hold" (confirmation-card) focus
      this.lastHoldByTab = new Map();
    }

    _getState(windowId) {
      const key = windowId == null ? "default" : String(windowId);
      let st = this.windows.get(key);
      if (!st) {
        st = { items: [], draining: false, prevActiveTabId: null, heldByUser: false, heldTabId: null };
        this.windows.set(key, st);
      }
      return st;
    }

    /**
     * Queue a tab to receive serialized focus inside its window.
     * Deduplicates by tabId while already queued in the same window.
     */
    enqueue({ windowId, tabId, mode = "auto", reason = "", run = null }) {
      if (!tabId) return Promise.resolve({ ok: false, skipped: true, reason: "Missing tabId" });
      const st = this._getState(windowId);

      if (mode === "hold" && this.lastHoldByTab.has(tabId)) {
        const lastHold = this.lastHoldByTab.get(tabId);
        if (this.now() - lastHold < this.holdCooldownMs) {
          return Promise.resolve({ ok: false, skipped: true, reason: "Hold focus cooldown" });
        }
      }

      const existing = st.items.find((it) => it.tabId === tabId);
      if (existing) {
        // Upgrade an existing queued entry if a newer run or "hold" mode arrives
        if (mode === "hold") existing.mode = "hold";
        if (run) existing.run = run;
        if (reason) existing.reason = reason;
        return existing.promise;
      }

      let resolveFn;
      const promise = new Promise((resolve) => {
        resolveFn = resolve;
      });
      const entry = { windowId, tabId, mode, reason, run, resolve: resolveFn, promise };
      st.items.push(entry);

      if (!st.draining) {
        this._drain(windowId, st);
      }
      return promise;
    }

    clearTab(tabId) {
      this.lastHoldByTab.delete(tabId);
      for (const st of this.windows.values()) {
        if (st.prevActiveTabId === tabId) st.prevActiveTabId = null;
        if (st.heldTabId === tabId) {
          st.heldTabId = null;
          st.heldByUser = false;
        }
        for (let i = st.items.length - 1; i >= 0; i--) {
          if (st.items[i].tabId === tabId) {
            const [removed] = st.items.splice(i, 1);
            removed.resolve({ ok: false, cancelled: true, reason: "Tab removed" });
          }
        }
      }
    }

    pendingCount(windowId = null) {
      if (windowId != null) {
        const st = this.windows.get(String(windowId));
        return st ? st.items.length : 0;
      }
      let total = 0;
      for (const st of this.windows.values()) total += st.items.length;
      return total;
    }

    async _drain(windowId, st) {
      const key = windowId == null ? "default" : String(windowId);
      st.draining = true;
      st.heldByUser = false;
      st.heldTabId = null;
      try {
        try {
          st.prevActiveTabId = await this.getActiveTabId(windowId);
        } catch {
          st.prevActiveTabId = null;
        }

        let lastActivatedTabId = null;
        while (st.items.length > 0) {
          const item = st.items.shift();
          try {
            await this.activateTab(item.tabId);
            lastActivatedTabId = item.tabId;

            if (item.mode === "hold") {
              this.lastHoldByTab.set(item.tabId, this.now());
              st.heldByUser = true;
              st.heldTabId = item.tabId;
              const res = item.run ? await item.run() : { ok: true, focusedForConfirmation: true };
              item.resolve(res);
              continue;
            }

            if (this.settleMs > 0) await this.sleep(this.settleMs);
            const res = item.run ? await item.run() : { ok: true };
            if (res && res.waitingConfirmation) {
              this.lastHoldByTab.set(item.tabId, this.now());
              st.heldByUser = true;
              st.heldTabId = item.tabId;
            } else if (this.postSendMs > 0) {
              await this.sleep(this.postSendMs);
            }
            item.resolve(res);
          } catch (err) {
            item.resolve({ ok: false, error: String(err?.message || err) });
          }
        }

        const restoreTabId = st.heldByUser ? st.heldTabId : st.prevActiveTabId;
        if (st.items.length === 0 && restoreTabId && restoreTabId !== lastActivatedTabId) {
          try {
            await this.activateTab(restoreTabId);
          } catch {}
        }
      } finally {
        st.prevActiveTabId = null;
        st.heldTabId = null;
        st.heldByUser = false;
        st.draining = false;
        if (st.items.length > 0) {
          this._drain(windowId, st);
        } else if (this.windows.get(key) === st) {
          this.windows.delete(key);
        }
      }
    }
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { FocusQueue };
  }
  if (root) {
    root.FocusQueue = FocusQueue;
  }
})(typeof globalThis !== "undefined" ? globalThis : self);
