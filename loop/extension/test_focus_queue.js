#!/usr/bin/env node
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { FocusQueue } = require("./focus_queue.js");

async function testFifoOrderAndRestore() {
  const events = [];
  let activeTab = 10;
  const q = new FocusQueue(
    {
      getActiveTabId: async () => activeTab,
      activateTab: async (tid) => {
        activeTab = tid;
        events.push(`focus:${tid}`);
      },
      sleep: async () => {},
    },
    { settleMs: 0, postSendMs: 0 }
  );

  const p1 = q.enqueue({
    windowId: 1,
    tabId: 11,
    reason: "subagent-a",
    run: async () => {
      events.push("run:11");
      return { ok: true, id: 11 };
    },
  });
  const p2 = q.enqueue({
    windowId: 1,
    tabId: 12,
    reason: "subagent-b",
    run: async () => {
      events.push("run:12");
      return { ok: true, id: 12 };
    },
  });

  const [r1, r2] = await Promise.all([p1, p2]);
  assert.deepEqual(r1, { ok: true, id: 11 });
  assert.deepEqual(r2, { ok: true, id: 12 });
  assert.deepEqual(events, ["focus:11", "run:11", "focus:12", "run:12", "focus:10"]);
  assert.equal(activeTab, 10);
}

async function testDeduplication() {
  let runs = 0;
  const q = new FocusQueue(
    {
      getActiveTabId: async () => 1,
      activateTab: async () => {},
      sleep: async () => {},
    },
    { settleMs: 0, postSendMs: 0 }
  );

  const p1 = q.enqueue({
    windowId: 1,
    tabId: 2,
    run: async () => {
      runs += 1;
      return { ok: true };
    },
  });
  // Queue tab 3, then duplicate tab 3 before it drains
  const p2 = q.enqueue({
    windowId: 1,
    tabId: 3,
    run: async () => {
      runs += 1;
      return { ok: true, v: 1 };
    },
  });
  const p3 = q.enqueue({
    windowId: 1,
    tabId: 3,
    run: async () => {
      runs += 1;
      return { ok: true, v: 2 };
    },
  });

  assert.equal(p2, p3);
  await Promise.all([p1, p2, p3]);
  assert.equal(runs, 2);
}

async function testHoldModeDoesNotSnapBackAndRespectsCooldown() {
  const focused = [];
  let now = 1000;
  const q = new FocusQueue(
    {
      getActiveTabId: async () => 100,
      activateTab: async (tid) => focused.push(tid),
      sleep: async () => {},
      now: () => now,
    },
    { settleMs: 0, postSendMs: 0, holdCooldownMs: 60000 }
  );

  const r1 = await q.enqueue({ windowId: 1, tabId: 200, mode: "hold", reason: "confirm" });
  assert.equal(r1.ok, true);
  assert.deepEqual(focused, [200]); // Did NOT snap back to 100

  // Second hold within cooldown is skipped
  now += 5000;
  const r2 = await q.enqueue({ windowId: 1, tabId: 200, mode: "hold", reason: "confirm" });
  assert.equal(r2.skipped, true);
  assert.deepEqual(focused, [200]);

  // After cooldown passes, hold fires again
  now += 60000;
  const r3 = await q.enqueue({ windowId: 1, tabId: 200, mode: "hold", reason: "confirm" });
  assert.equal(r3.ok, true);
  assert.deepEqual(focused, [200, 200]);
}

async function testErrorResilienceStillRestoresUserTab() {
  const focused = [];
  const q = new FocusQueue(
    {
      getActiveTabId: async () => 50,
      activateTab: async (tid) => focused.push(tid),
      sleep: async () => {},
    },
    { settleMs: 0, postSendMs: 0 }
  );

  const p1 = q.enqueue({
    windowId: 1,
    tabId: 51,
    run: async () => {
      throw new Error("tab crashed");
    },
  });
  const p2 = q.enqueue({
    windowId: 1,
    tabId: 52,
    run: async () => ({ ok: true }),
  });

  const [r1, r2] = await Promise.all([p1, p2]);
  assert.equal(r1.ok, false);
  assert.match(r1.error, /tab crashed/);
  assert.deepEqual(r2, { ok: true });
  assert.deepEqual(focused, [51, 52, 50]);
}

async function testEnqueueDuringRestoreDoesNotStrandItem() {
  const events = [];
  let activeTab = 10;
  let releaseRestore = null;
  let restoreStarted = null;
  const restoreStartedPromise = new Promise((r) => {
    restoreStarted = r;
  });

  const q = new FocusQueue(
    {
      getActiveTabId: async () => activeTab,
      activateTab: async (tid) => {
        events.push(`focus:${tid}`);
        if (tid === 10 && !releaseRestore) {
          restoreStarted();
          await new Promise((r) => {
            releaseRestore = r;
          });
        }
        activeTab = tid;
      },
      sleep: async () => {},
    },
    { settleMs: 0, postSendMs: 0 }
  );

  const p1 = q.enqueue({
    windowId: 1,
    tabId: 11,
    run: async () => {
      events.push("run:11");
      return { ok: true, id: 11 };
    },
  });

  await restoreStartedPromise;
  // Enqueue tab 12 while restore to tab 10 is still awaiting
  const p2 = q.enqueue({
    windowId: 1,
    tabId: 12,
    run: async () => {
      events.push("run:12");
      return { ok: true, id: 12 };
    },
  });

  releaseRestore();
  const [r1, r2] = await Promise.all([p1, p2]);
  assert.deepEqual(r1, { ok: true, id: 11 });
  assert.deepEqual(r2, { ok: true, id: 12 });
  assert.equal(activeTab, 10);
  assert.equal(q.windows.size, 0);
  assert.ok(events.includes("run:12"));
}

async function testClearTabClearsPrevActiveAndHeldTab() {
  const focused = [];
  let q;
  q = new FocusQueue(
    {
      getActiveTabId: async () => 10,
      activateTab: async (tid) => focused.push(tid),
      sleep: async () => {},
    },
    { settleMs: 0, postSendMs: 0 }
  );

  await q.enqueue({
    windowId: 1,
    tabId: 11,
    run: async () => {
      // Simulate user closing original active tab 10 mid-drain
      q.clearTab(10);
      return { ok: true };
    },
  });
  assert.deepEqual(focused, [11]);
}

function loadBackgroundHarness({ storageInit = {}, tabs = [], fetchHandler = null, sendMessageHandler = null } = {}) {
  const store = { ...storageInit };
  const tabList = tabs.map((t) => ({ ...t }));
  const createdTabs = [];
  const injectedTabs = [];
  const activatedTabs = [];
  let onMessageListener = null;
  let onActivatedListener = null;

  const chrome = {
    storage: {
      local: {
        get: async (keys) => {
          const out = {};
          const list = Array.isArray(keys) ? keys : [keys];
          for (const k of list) out[k] = store[k];
          return out;
        },
        set: async (obj) => {
          Object.assign(store, obj);
        },
      },
    },
    tabs: {
      query: async (q = {}) => {
        return tabList.filter((t) => {
          if (q.active != null && Boolean(t.active) !== Boolean(q.active)) return false;
          if (q.windowId != null && t.windowId !== q.windowId) return false;
          return true;
        });
      },
      get: async (tabId) => tabList.find((t) => t.id === tabId) || null,
      update: async (tabId, props) => {
        if (props.active) {
          const target = tabList.find((t) => t.id === tabId);
          if (target) {
            for (const t of tabList) {
              if (t.windowId === target.windowId) t.active = t.id === tabId;
            }
          }
          activatedTabs.push(tabId);
        }
      },
      create: async (opts) => {
        const newTab = { id: 900 + createdTabs.length, windowId: opts.windowId ?? 1, url: opts.url, active: Boolean(opts.active), status: "loading" };
        createdTabs.push(newTab);
        tabList.push(newTab);
        return newTab;
      },
      reload: async () => {},
      sendMessage: (tabId, msg, cb) => {
        Promise.resolve(sendMessageHandler ? sendMessageHandler(tabId, msg) : { ok: true }).then((resp) => cb(resp));
      },
      onUpdated: { addListener: () => {} },
      onActivated: {
        addListener: (fn) => {
          onActivatedListener = fn;
        },
      },
      onRemoved: { addListener: () => {} },
    },
    windows: {
      create: async (opts) => {
        const t = { id: 950 + createdTabs.length, windowId: 2, url: opts.url, active: false, status: "loading" };
        createdTabs.push(t);
        tabList.push(t);
        return { id: 2, tabs: [t] };
      },
    },
    scripting: {
      executeScript: async ({ target }) => {
        injectedTabs.push(target.tabId);
      },
    },
    alarms: {
      get: async () => ({ name: "gembridge_loop_poll" }),
      create: async () => {},
      onAlarm: { addListener: () => {} },
    },
    action: {
      setIcon: async () => {},
      setTitle: async () => {},
      setBadgeText: async () => {},
      setBadgeBackgroundColor: async () => {},
    },
    runtime: {
      lastError: null,
      onConnect: { addListener: () => {} },
      onInstalled: { addListener: () => {} },
      onStartup: { addListener: () => {} },
      onMessage: {
        addListener: (fn) => {
          onMessageListener = fn;
        },
      },
    },
  };

  const sandbox = {
    console,
    URL,
    Date,
    Math,
    Set,
    Map,
    Promise,
    Object,
    Array,
    Number,
    String,
    Boolean,
    RegExp,
    JSON,
    chrome,
    FocusQueue,
    importScripts: () => {},
    setTimeout: (fn) => {
      return { unref() {} };
    },
    setInterval: () => ({ unref() {} }),
    clearInterval: () => {},
    fetch: async (url, opts) => {
      if (fetchHandler) return fetchHandler(url, opts);
      return { ok: true, status: 200, json: async () => ({ status: "IDLE", loops: [] }) };
    },
  };
  sandbox.globalThis = sandbox;
  sandbox.self = sandbox;

  const src = fs.readFileSync(path.join(__dirname, "background.js"), "utf8");
  // Prevent initial auto-poll from racing our test assertions and expose internals for test harness
  const patchedSrc =
    src.replace(/pollAll\(\);\s*setInterval\(\(\) => pollAll\(\), 6000\);/, "") +
    "\nglobalThis.__bgExports = { focusQueue, sendWithFocusFallback, nudgeBoundTabsIfReady, pollSwarmIfActive, pendingSpawns };\n";
  vm.runInNewContext(patchedSrc, sandbox, { filename: "background.js" });
  const bg = sandbox.__bgExports;
  bg.focusQueue.settleMs = 0;
  bg.focusQueue.postSendMs = 0;

  return {
    sandbox: bg,
    store,
    tabList,
    createdTabs,
    injectedTabs,
    activatedTabs,
    getOnMessage: () => onMessageListener,
    getOnActivated: () => onActivatedListener,
  };
}

async function testSendWithFocusFallbackStaleActiveAndWaitingConfirmation() {
  let calls = 0;
  const { sandbox, activatedTabs } = loadBackgroundHarness({
    tabs: [
      { id: 10, windowId: 1, url: "https://gemini.google.com/app/userchat01", active: true },
      { id: 20, windowId: 1, url: "https://gemini.google.com/app/workerchat1", active: false },
    ],
    sendMessageHandler: (tabId) => {
      if (tabId === 20) {
        calls += 1;
        if (calls === 1) return { ok: false, needsFocus: true, reason: "Background tab suppressed send" };
        return { ok: true, reason: "Sent after focus" };
      }
      return { ok: true };
    },
  });

  // Pass stale active:true snapshot; needsFocus must still trigger focus & retry
  const res1 = await sandbox.sendWithFocusFallback(
    { id: 20, windowId: 1, active: true },
    { type: "TRIGGER_SWARM_TICK" }
  );
  assert.equal(res1.ok, true);
  assert.equal(calls, 2);
  assert.deepEqual(activatedTabs, [20, 10]);

  // Waiting confirmation must hold focus on tab 20 and preserve ok:false + waitingConfirmation:true
  const { sandbox: sb2, activatedTabs: act2 } = loadBackgroundHarness({
    tabs: [
      { id: 10, windowId: 1, url: "https://gemini.google.com/app/userchat01", active: true },
      { id: 20, windowId: 1, url: "https://gemini.google.com/app/workerchat1", active: false },
    ],
    sendMessageHandler: (tabId) =>
      tabId === 20
        ? { ok: false, waitingConfirmation: true, reason: "Waiting for user confirmation" }
        : { ok: true, waitingConfirmation: false },
  });
  const res2 = await sb2.sendWithFocusFallback(
    { id: 20, windowId: 1, active: true }, // stale active:true, live tab is active:false
    { type: "TRIGGER_TICK" }
  );
  assert.equal(res2.ok, false);
  assert.equal(res2.waitingConfirmation, true);
  assert.equal(res2.focusedForConfirmation, true);
  assert.deepEqual(act2, [20]);
}

async function testNudgeBoundTabsExpiresStaleAutoAttachWithoutReferenceError() {
  const nudged = [];
  const { sandbox, store } = loadBackgroundHarness({
    storageInit: {
      bindings: {
        "/app/stale0001": { loopId: "", enabled: true, autoAttached: true, createdAt: Date.now() - 300000 },
        "/app/live00002": { loopId: "lp_12345678", enabled: true, createdAt: Date.now() },
      },
    },
    tabs: [
      { id: 30, windowId: 1, url: "https://gemini.google.com/app/live00002", active: true },
    ],
    fetchHandler: async (url) => {
      if (url.endsWith("/loops")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            status: "ACTIVE",
            loops: [{ loop_id: "lp_12345678", status: "ACTIVE" }],
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    },
    sendMessageHandler: (tabId, msg) => {
      nudged.push({ tabId, type: msg.type });
      return { ok: true };
    },
  });

  await sandbox.nudgeBoundTabsIfReady();
  assert.equal(store.bindings["/app/stale0001"], undefined);
  assert.ok(store.bindings["/app/live00002"]);
  assert.deepEqual(nudged, [{ tabId: 30, type: "TRIGGER_TICK" }]);
}

async function testPendingSpawnsNoDuplicateAndRetryAndPrune() {
  const initDeliveries = [];
  const now = Date.now();
  const { sandbox, store, createdTabs } = loadBackgroundHarness({
    storageInit: {
      swarmPendingSpawns: {
        42: { swarmId: "sw_1", handle: "worker1", createdAt: now - 10000 },
        99: { swarmId: "sw_old", handle: "stale", createdAt: now - 10000 },
        77: { swarmId: "sw_1", handle: "worker_expired", createdAt: now - 250000 },
      },
    },
    tabs: [
      { id: 42, windowId: 1, url: "https://gemini.google.com/app", active: false, status: "complete" },
    ],
    fetchHandler: async (url) => {
      if (url.endsWith("/swarm/state")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            swarm: { swarm_id: "sw_1", title: "Test", goal: "Fix", status: "ACTIVE" },
            members: [
              { handle: "worker1", role: "worker", status: "SPAWNING", chat_path: "", account_slot: "u/0" },
            ],
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    },
    sendMessageHandler: (tabId, msg) => {
      if (msg.type === "SWARM_INIT") {
        initDeliveries.push({ tabId, handle: msg.payload.handle });
        return { ok: true };
      }
      return { ok: true };
    },
  });

  // Simulates service worker restart: spawningInFlight is empty, pendingSpawns only in storage
  await sandbox.pollSwarmIfActive();
  assert.equal(createdTabs.length, 0, "Must not open duplicate tab when pendingSpawns already tracks worker1");
  assert.deepEqual(initDeliveries, [{ tabId: 42, handle: "worker1" }]);
  assert.deepEqual(Object.keys(store.swarmPendingSpawns), [], "Delivered, wrong-swarm, and expired spawns must be pruned");
}

function makeMockElement(tagName, { attrs = {}, text = "", children = [], visible = true, disabled = false, parent = null } = {}) {
  const el = {
    nodeType: 1,
    tagName: tagName.toUpperCase(),
    className: attrs.class || "",
    disabled,
    parentElement: parent,
    childNodes: [],
    _attrs: { ...attrs },
    _visible: visible,
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this._attrs, name) ? this._attrs[name] : null;
    },
    hasAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this._attrs, name);
    },
    getBoundingClientRect() {
      return this._visible ? { width: 80, height: 24 } : { width: 0, height: 0 };
    },
    closest(sel) {
      const parts = sel.split(",").map((s) => s.trim());
      let cur = this;
      while (cur) {
        if (matchesSimpleSelector(cur, parts)) return cur;
        cur = cur.parentElement;
      }
      return null;
    },
    querySelectorAll(sel) {
      const parts = sel.split(",").map((s) => s.trim());
      const out = [];
      const walk = (node) => {
        for (const ch of node.childNodes || []) {
          if (ch.nodeType === 1) {
            if (matchesSimpleSelector(ch, parts)) out.push(ch);
            walk(ch);
          }
        }
      };
      walk(this);
      return out;
    },
    get textContent() {
      return (this.childNodes || []).map((c) => (c.nodeType === 3 ? c.nodeValue : c.textContent)).join("");
    },
    get innerText() {
      return this.textContent;
    },
  };
  if (text) {
    el.childNodes.push({ nodeType: 3, nodeValue: text });
  }
  for (const ch of children) {
    ch.parentElement = el;
    el.childNodes.push(ch);
  }
  return el;
}

function matchesSimpleSelector(el, parts) {
  const tag = (el.tagName || "").toLowerCase();
  const clsList = String(el.className || "").split(/\s+/).filter(Boolean);
  for (const p of parts) {
    if (p === tag) return true;
    if (p.startsWith(".") && clsList.includes(p.slice(1))) return true;
    const roleM = p.match(/^\[role="([^"]+)"\]$/);
    if (roleM && el.getAttribute("role") === roleM[1]) return true;
    const dtM = p.match(/^\[data-test-id\*="([^"]+)"\s*i\]$/);
    if (dtM && String(el.getAttribute("data-test-id") || "").toLowerCase().includes(dtM[1].toLowerCase())) return true;
  }
  return false;
}

function loadContentHarness({ pathname = "/app/chat_aaa111", rootChildren = [], bridgeResponder = null, storageInit = {}, hidden = false } = {}) {
  const rootEl = makeMockElement("body", { children: rootChildren });
  const HTMLElementCtor = function HTMLElement() {};
  const setProto = (node) => {
    if (node && node.nodeType === 1) {
      Object.setPrototypeOf(node, HTMLElementCtor.prototype);
      for (const c of node.childNodes || []) setProto(c);
    }
  };
  setProto(rootEl);

  const locationObj = { pathname };
  let messageListener = null;
  const sentMessages = [];

  const documentObj = {
    hidden,
    body: rootEl,
    execCommand: () => false,
    createRange: () => ({ selectNodeContents() {} }),
    querySelectorAll: (sel) => rootEl.querySelectorAll(sel),
    querySelector: (sel) => rootEl.querySelectorAll(sel)[0] || null,
    getElementById: () => null,
    createElement: () => ({ style: {}, remove() {} }),
    addEventListener: () => {},
  };

  const windowObj = {
    location: locationObj,
    HTMLElement: HTMLElementCtor,
    Element: HTMLElementCtor,
    getComputedStyle: () => ({ visibility: "visible", display: "block" }),
    getSelection: () => ({ removeAllRanges() {}, addRange() {} }),
  };

  const chrome = {
    runtime: {
      id: "test-ext-id",
      lastError: null,
      connect: () => ({
        postMessage: () => {},
        onDisconnect: { addListener: () => {} },
      }),
      sendMessage: (payload, cb) => {
        sentMessages.push(payload);
        Promise.resolve(bridgeResponder ? bridgeResponder(payload) : { ok: true }).then((r) => cb(r));
      },
      onMessage: {
        addListener: (fn) => {
          messageListener = fn;
        },
      },
    },
    storage: {
      local: {
        get: async (keys) => {
          const out = {};
          const list = Array.isArray(keys) ? keys : [keys];
          for (const k of list) out[k] = storageInit[k];
          return out;
        },
        set: async (obj) => {
          Object.assign(storageInit, obj);
        },
      },
      onChanged: { addListener: () => {} },
    },
  };

  const sandbox = {
    console,
    Date,
    Math,
    Set,
    Map,
    Promise,
    Object,
    Array,
    Number,
    String,
    Boolean,
    RegExp,
    JSON,
    chrome,
    window: windowObj,
    document: documentObj,
    HTMLElement: HTMLElementCtor,
    Element: HTMLElementCtor,
    Event: function Event(t) { this.type = t; },
    InputEvent: function InputEvent(t) { this.type = t; },
    KeyboardEvent: function KeyboardEvent(t) { this.type = t; },
    setTimeout: (fn) => { fn(); return 0; },
    setInterval: () => 0,
    clearInterval: () => {},
  };

  const src = fs.readFileSync(path.join(__dirname, "content.js"), "utf8");
  const instrumented = src.replace(
    /loadConfig\(\)\.then\([\s\S]*?\);\s*\}\)\(\);/,
    "window.__testExports = { hasPendingConfirmationCard, handleSwarmTick, tick, injectAndSend, loadConfig, normalizeChatPath, isRealChatPath }; })();"
  );
  vm.runInNewContext(instrumented, sandbox, { filename: "content.js" });

  return {
    exports: windowObj.__testExports,
    locationObj,
    documentObj,
    sentMessages,
    setRootChildren: (kids) => {
      rootEl.childNodes = [];
      for (const ch of kids) {
        ch.parentElement = rootEl;
        rootEl.childNodes.push(ch);
        setProto(ch);
      }
    },
  };
}

async function testHasPendingConfirmationCardFalsePositivesAndMisses() {
  const h = loadContentHarness();

  // 1. Historical model-response with Allow/Cancel followed by a newer normal model-response => FALSE
  h.setRootChildren([
    makeMockElement("model-response", {
      children: [
        makeMockElement("div", {
          children: [
            makeMockElement("button", { text: "Allow" }),
            makeMockElement("button", { text: "Cancel" }),
          ],
        }),
      ],
    }),
    makeMockElement("model-response", {
      children: [makeMockElement("div", { text: "All done!" })],
    }),
  ]);
  assert.equal(h.exports.hasPendingConfirmationCard(), false, "Historical confirmation card must not false-positive");

  // 2. Latest model-response has code block Run + unrelated feedback No => FALSE
  h.setRootChildren([
    makeMockElement("model-response", {
      children: [
        makeMockElement("pre", {
          children: [makeMockElement("button", { text: "Run" })],
        }),
        makeMockElement("div", {
          children: [makeMockElement("button", { text: "No" })],
        }),
      ],
    }),
  ]);
  assert.equal(h.exports.hasPendingConfirmationCard(), false, "Code block Run + unrelated No must not false-positive");

  // 3. Latest model-response has aria-disabled="true" buttons => FALSE
  h.setRootChildren([
    makeMockElement("model-response", {
      children: [
        makeMockElement("div", {
          children: [
            makeMockElement("button", { attrs: { "aria-disabled": "true" }, text: "Allow" }),
            makeMockElement("button", { attrs: { "aria-disabled": "true" }, text: "Cancel" }),
          ],
        }),
      ],
    }),
  ]);
  assert.equal(h.exports.hasPendingConfirmationCard(), false, "aria-disabled buttons must not false-positive");

  // 4. Latest model-response with mat-icon ligatures + variant labels ("Allow once" / "Don't allow") => TRUE
  h.setRootChildren([
    makeMockElement("model-response", {
      children: [
        makeMockElement("div", {
          children: [
            makeMockElement("button", {
              children: [
                makeMockElement("mat-icon", { text: "check" }),
                makeMockElement("span", { text: "Allow once" }),
              ],
            }),
            makeMockElement("button", {
              children: [
                makeMockElement("mat-icon", { text: "close" }),
                makeMockElement("span", { text: "Don't allow" }),
              ],
            }),
          ],
        }),
      ],
    }),
  ]);
  assert.equal(h.exports.hasPendingConfirmationCard(), true, "Icon-prefixed Allow once / Don't allow must be detected");

  // 5. Active alertdialog with Confirm + Cancel => TRUE
  h.setRootChildren([
    makeMockElement("div", {
      attrs: { role: "alertdialog" },
      children: [
        makeMockElement("button", { text: "Confirm" }),
        makeMockElement("button", { text: "Cancel" }),
      ],
    }),
  ]);
  assert.equal(h.exports.hasPendingConfirmationCard(), true, "alertdialog confirmation card must be detected");
}

async function testHandleSwarmTickSpaNavigationGuard() {
  const composer = makeMockElement("textarea", { attrs: { "aria-label": "Enter a prompt" } });
  composer.value = "";
  composer.focus = () => {};
  composer.dispatchEvent = () => {};

  let navTrigger = null;
  const h = loadContentHarness({
    pathname: "/app/chat_aaa111",
    rootChildren: [composer],
    bridgeResponder: (payload) => {
      if (payload.type === "BRIDGE_REQUEST" && payload.path === "/swarm/next") {
        // User navigates SPA to a different chat while /swarm/next is in flight
        if (navTrigger) navTrigger();
        return { ok: true, data: { status: "ACTIVE", should_send: true, prompt: "Wake up!" } };
      }
      return { ok: true };
    },
  });
  navTrigger = () => {
    h.locationObj.pathname = "/app/chat_bbb222";
  };

  const res = await h.exports.handleSwarmTick("sw_1", "worker1");
  assert.equal(res.ok, false);
  assert.equal(res.reason, "Navigated away before send");
  assert.equal(composer.value, "", "Must not inject prompt into the newly navigated chat");

  // When swarm ends (DONE) while user navigated away, unbind original tickPath, not new path
  const h2 = loadContentHarness({
    pathname: "/app/chat_aaa111",
    rootChildren: [composer],
    bridgeResponder: (payload) => {
      if (payload.type === "BRIDGE_REQUEST" && payload.path === "/swarm/next") {
        h2.locationObj.pathname = "/app/chat_bbb222";
        return { ok: true, data: { status: "DONE" } };
      }
      return { ok: true, swarmBindings: {} };
    },
  });
  await h2.exports.handleSwarmTick("sw_1", "worker1");
  const unbindCall = h2.sentMessages.find((m) => m.type === "UPDATE_SWARM_BINDING");
  assert.ok(unbindCall, "Should send serialized UPDATE_SWARM_BINDING");
  assert.equal(unbindCall.chatPath, "/app/chat_aaa111");
  assert.equal(unbindCall.patch, null);
}

async function testPopupTaskPathSupport() {
  const src = fs.readFileSync(path.join(__dirname, "popup.js"), "utf8");
  const sandbox = {
    document: { getElementById: () => ({ addEventListener: () => {} }) },
    chrome: { runtime: {}, storage: { local: {} }, tabs: {} },
    String,
    RegExp,
    Array,
    Object,
    Map,
    Set,
    Date,
    Number,
    Boolean,
    Promise,
  };
  const trimmed = src.replace(/document\.getElementById\("loopSelect"\)\.addEventListener[\s\S]*$/, "");
  vm.runInNewContext(trimmed, sandbox, { filename: "popup.js" });

  assert.equal(sandbox.normalizeChatPath("/u/0/task/abc12345?hl=en#x"), "/task/abc12345");
  assert.equal(sandbox.isRealChatPath("/task/abc12345"), true);
  assert.equal(sandbox.isRealChatPath("/tasks/abc12345"), true);
  assert.equal(sandbox.isRealChatPath("/u/2/task/abc12345"), true);
  assert.equal(sandbox.isRealChatPath("/app"), false);
  assert.equal(sandbox.shortChatId("/u/1/task/abcdef123456"), "abcdef12");
}

async function testHoldPersistsAcrossDrainsAndDefersOtherTabsUntilPauseEnds() {
  const focused = [];
  let activeTab = 10;
  const holdingTabs = new Set([20]);
  const q = new FocusQueue(
    {
      getActiveTabId: async () => activeTab,
      activateTab: async (tid) => {
        activeTab = tid;
        focused.push(tid);
      },
      isTabHolding: async (tid) => activeTab === tid && holdingTabs.has(tid),
      sleep: async () => {},
    },
    { settleMs: 0, postSendMs: 0, holdCooldownMs: 60000 }
  );

  // Queue Tab 20 (hold) and Tab 21 (auto) in the same batch: Tab 21 must defer, NOT flash past Tab 20
  const p1 = q.enqueue({ windowId: 1, tabId: 20, mode: "hold", reason: "confirm-a" });
  const p2 = q.enqueue({ windowId: 1, tabId: 21, mode: "auto", reason: "send-b", run: async () => ({ ok: true }) });
  const [r1, r2] = await Promise.all([p1, p2]);
  assert.equal(r1.ok, true);
  assert.equal(r2.ok, false);
  assert.equal(r2.deferred, true);
  assert.equal(r2.heldByTabId, 20);
  assert.deepEqual(focused, [20]);
  assert.equal(activeTab, 20);

  // Subsequent poll while user is still paused on Tab 20 must also defer Tab 22
  const r3 = await q.enqueue({ windowId: 1, tabId: 22, mode: "hold", reason: "confirm-c" });
  assert.equal(r3.ok, false);
  assert.equal(r3.deferred, true);
  assert.equal(r3.heldByTabId, 20);
  assert.deepEqual(focused, [20]);

  // User clicks Allow on Tab 20 -> pause ends -> Tab 22 now focuses cleanly
  holdingTabs.delete(20);
  const r4 = await q.enqueue({ windowId: 1, tabId: 22, mode: "hold", reason: "confirm-c" });
  assert.equal(r4.ok, true);
  assert.deepEqual(focused, [20, 22]);
  assert.equal(activeTab, 22);
}

async function testUserAlreadyOnConfirmingTabNotInterrupted() {
  const focused = [];
  let activeTab = 10;
  let tab10Confirming = true;
  const q = new FocusQueue(
    {
      getActiveTabId: async () => activeTab,
      activateTab: async (tid) => {
        activeTab = tid;
        focused.push(tid);
      },
      isTabHolding: async (tid) => tid === 10 && tab10Confirming,
      sleep: async () => {},
    },
    { settleMs: 0, postSendMs: 0 }
  );

  // Tab 10 was never enqueued, but user is already on it with an open confirmation card
  const r1 = await q.enqueue({ windowId: 1, tabId: 20, mode: "auto", run: async () => ({ ok: true }) });
  assert.equal(r1.ok, false);
  assert.equal(r1.deferred, true);
  assert.equal(r1.heldByTabId, 10);
  assert.deepEqual(focused, []);

  // Once user finishes confirming on Tab 10, Tab 20 focuses, runs, and restores Tab 10
  tab10Confirming = false;
  const r2 = await q.enqueue({ windowId: 1, tabId: 20, mode: "auto", run: async () => ({ ok: true }) });
  assert.equal(r2.ok, true);
  assert.deepEqual(focused, [20, 10]);
  assert.equal(activeTab, 10);
}

async function testManualTabSwitchReleasesHoldAndClearCooldownAllowsNextCard() {
  const focused = [];
  let activeTab = 10;
  let now = 1000;
  const q = new FocusQueue(
    {
      getActiveTabId: async () => activeTab,
      activateTab: async (tid) => {
        activeTab = tid;
        focused.push(tid);
      },
      sleep: async () => {},
      now: () => now,
    },
    { settleMs: 0, postSendMs: 0, holdCooldownMs: 60000 }
  );

  await q.enqueue({ windowId: 1, tabId: 20, mode: "hold", reason: "confirm-1" });
  assert.equal(activeTab, 20);

  // User manually switches away to Tab 10 -> hold releases so Tab 21 can run, while Tab 20 stays in cooldown
  activeTab = 10;
  q.notifyUserActivatedTab(1, 10);
  const rBlocked = await q.enqueue({ windowId: 1, tabId: 20, mode: "hold", reason: "same-card" });
  assert.equal(rBlocked.skipped, true);

  const rAuto = await q.enqueue({ windowId: 1, tabId: 21, mode: "auto", run: async () => ({ ok: true }) });
  assert.equal(rAuto.ok, true);
  assert.deepEqual(focused, [20, 21, 10]);

  // Once Tab 20's first confirmation clears, clearHoldCooldown lets a NEW confirmation card focus immediately
  now += 5000;
  q.clearHoldCooldown(20);
  const rSecond = await q.enqueue({ windowId: 1, tabId: 20, mode: "hold", reason: "confirm-2" });
  assert.equal(rSecond.ok, true);
  assert.deepEqual(focused, [20, 21, 10, 20]);
}

async function testBusyLoopAndSwarmTabsCheckedForConfirmationWhileSleepingSkipped() {
  const sent = [];
  const { sandbox, activatedTabs } = loadBackgroundHarness({
    storageInit: {
      bindings: {
        "/app/busy_loop01": { loopId: "lp_busy0001", enabled: true, createdAt: Date.now() },
        "/app/sleep_loop1": { loopId: "lp_sleep001", enabled: true, createdAt: Date.now() },
      },
    },
    tabs: [
      { id: 10, windowId: 1, url: "https://gemini.google.com/app/userchat01", active: true },
      { id: 31, windowId: 1, url: "https://gemini.google.com/app/busy_loop01", active: false },
      { id: 32, windowId: 1, url: "https://gemini.google.com/app/sleep_loop1", active: false },
      { id: 41, windowId: 1, url: "https://gemini.google.com/app/swarm_busy1", active: false },
      { id: 42, windowId: 1, url: "https://gemini.google.com/app/swarm_wait1", active: false },
    ],
    fetchHandler: async (url) => {
      if (url.endsWith("/loops")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            status: "BUSY",
            loops: [
              { loop_id: "lp_busy0001", status: "BUSY" },
              { loop_id: "lp_sleep001", status: "SLEEPING" },
            ],
          }),
        };
      }
      if (url.endsWith("/swarm/state")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            swarm: { swarm_id: "sw_busy", title: "Busy Test", goal: "Test", status: "ACTIVE" },
            members: [
              { handle: "worker1", role: "worker", status: "BUSY", chat_path: "/app/swarm_busy1" },
              { handle: "worker2", role: "worker", status: "WAITING", chat_path: "/app/swarm_wait1" },
            ],
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    },
    sendMessageHandler: (tabId, msg) => {
      sent.push({ tabId, type: msg.type });
      if (tabId === 31 && msg.type === "CHECK_CONFIRMATION") {
        return { ok: true, waitingConfirmation: true };
      }
      if (tabId === 41 && msg.type === "CHECK_CONFIRMATION") {
        return { ok: true, waitingConfirmation: true };
      }
      return { ok: true, waitingConfirmation: false };
    },
  });

  await sandbox.nudgeBoundTabsIfReady();
  assert.ok(sent.some((s) => s.tabId === 31 && s.type === "CHECK_CONFIRMATION"), "BUSY loop must be checked for confirmation");
  assert.ok(!sent.some((s) => s.tabId === 32), "SLEEPING loop must never be checked or focused");
  assert.deepEqual(activatedTabs, [31], "BUSY loop with confirmation card must be focused");

  // Swarm BUSY worker is checked, but deferred while tab 31 is actively held for confirmation!
  await sandbox.pollSwarmIfActive();
  assert.ok(sent.some((s) => s.tabId === 41 && s.type === "CHECK_CONFIRMATION"), "BUSY swarm member must be checked");
  assert.ok(!sent.some((s) => s.tabId === 42), "WAITING swarm member must never be checked");
  assert.deepEqual(activatedTabs, [31], "Must not steal focus from held tab 31 while confirmation card is still open");
}

async function testConfirmationDetectedDuringGeneratingInContent() {
  const h = loadContentHarness();
  // Stop button visible (isGenerating() === true) AND confirmation card visible simultaneously
  h.setRootChildren([
    makeMockElement("button", { attrs: { "data-test-id": "stop-button" }, text: "Stop" }),
    makeMockElement("model-response", {
      children: [
        makeMockElement("div", {
          children: [
            makeMockElement("button", { text: "Allow once" }),
            makeMockElement("button", { text: "Don't allow" }),
          ],
        }),
      ],
    }),
  ]);
  const res = await h.exports.handleSwarmTick("sw_1", "worker1");
  assert.equal(res.ok, false);
  assert.equal(res.waitingConfirmation, true, "Confirmation card must be detected even while Stop button is visible");
}

async function testHiddenLoopTickRequestsFocusWithoutFalseSendOrBackoff() {
  // Hidden loop tab with unpainted composer (no composer in DOM) must still check /next and request focus
  const h = loadContentHarness({
    pathname: "/app/loop_due_01",
    hidden: true,
    storageInit: {
      bindings: {
        "/app/loop_due_01": { loopId: "lp_due00001", enabled: true, createdAt: Date.now() },
      },
    },
    bridgeResponder: (payload) => {
      if (payload.type === "BRIDGE_REQUEST" && payload.path === "/next") {
        return {
          ok: true,
          data: {
            status: "ACTIVE",
            should_send: true,
            loop_id: "lp_due00001",
            iteration: 3,
            prompt: "Continue lp_due00001",
          },
        };
      }
      return { ok: true };
    },
  });
  await h.exports.loadConfig();

  // 1. Alarm-driven tick while hidden returns needsFocus: true immediately (even without composer painted)
  const r1 = await h.exports.tick(false, true);
  assert.equal(r1.ok, false);
  assert.equal(r1.needsFocus, true, "Hidden due loop must request focus");
  assert.ok(!h.sentMessages.some((m) => m.type === "REQUEST_SEND_FOCUS"), "fromAlarm returns needsFocus directly");

  // 2. Repeated hidden tick must NOT trigger stalled-iteration backoff or local cooldown before focus
  const r2 = await h.exports.tick(false, true);
  assert.equal(r2.ok, false);
  assert.equal(r2.needsFocus, true, "Repeated hidden tick must still request focus without backoff");

  // 3. Local poll (fromAlarm=false) while hidden must proactively send REQUEST_SEND_FOCUS to background
  // Advance past SETTLE_MS by calling with fromAlarm=false after idleSince was set (simulate aged idleSince via second call)
  const hLocal = loadContentHarness({
    pathname: "/app/loop_due_02",
    hidden: true,
    storageInit: {
      bindings: {
        "/app/loop_due_02": { loopId: "lp_due00002", enabled: true, createdAt: Date.now() },
      },
    },
    bridgeResponder: (payload) => {
      if (payload.type === "BRIDGE_REQUEST" && payload.path === "/next") {
        return {
          ok: true,
          data: { status: "ACTIVE", should_send: true, loop_id: "lp_due00002", iteration: 1, prompt: "Go" },
        };
      }
      return { ok: true };
    },
  });
  await hLocal.exports.loadConfig();
  // First tick sets idleSince via alarm, then force-test local poll path by overriding Date.now
  await hLocal.exports.tick(false, true);
  const origNow = Date.now;
  Date.now = () => origNow() + 5000;
  try {
    const rLocal = await hLocal.exports.tick(false, false);
    assert.equal(rLocal.ok, false);
    assert.equal(rLocal.needsFocus, true);
    assert.ok(
      hLocal.sentMessages.some((m) => m.type === "REQUEST_SEND_FOCUS"),
      "Local hidden poll must notify background with REQUEST_SEND_FOCUS"
    );
  } finally {
    Date.now = origNow;
  }
}

async function testBackgroundRequestSendFocusSwitchesAndRestoresTab() {
  let tickCalls = 0;
  const { activatedTabs, getOnMessage } = loadBackgroundHarness({
    tabs: [
      { id: 10, windowId: 1, url: "https://gemini.google.com/app/userchat01", active: true },
      { id: 25, windowId: 1, url: "https://gemini.google.com/app/loopchat01", active: false },
    ],
    sendMessageHandler: (tabId, msg) => {
      if (tabId === 25 && msg.type === "TRIGGER_TICK") {
        tickCalls += 1;
        return { ok: true, reason: "Sent continuation" };
      }
      return { ok: true, waitingConfirmation: false };
    },
  });

  const onMsg = getOnMessage();
  const resp = await new Promise((resolve) => {
    const isAsync = onMsg(
      { type: "REQUEST_SEND_FOCUS" },
      { tab: { id: 25, windowId: 1, active: false } },
      (r) => resolve(r)
    );
    assert.equal(isAsync, true);
  });
  assert.equal(resp.ok, true);
  assert.equal(tickCalls, 1);
  assert.deepEqual(activatedTabs, [25, 10], "Must focus loop tab, trigger send, and restore user tab");
}

async function testInjectAndSendDoesNotFalsePositiveWhenTextWipedWithoutSendButton() {
  const composer = makeMockElement("textarea", { attrs: { "aria-label": "Enter a prompt" } });
  composer.value = "";
  composer.focus = () => {};
  // Simulate Angular/Quill wiping composer text when Send button never appeared
  composer.dispatchEvent = () => {
    composer.value = "";
  };
  const h = loadContentHarness({
    pathname: "/app/loop_wiped1",
    hidden: false,
    rootChildren: [composer],
  });
  const ok = await h.exports.injectAndSend("Continue loop");
  assert.equal(ok, false, "Must not falsely report sent when Send button never appeared and no user-query was added");
}

(async () => {
  await testFifoOrderAndRestore();
  await testDeduplication();
  await testHoldModeDoesNotSnapBackAndRespectsCooldown();
  await testErrorResilienceStillRestoresUserTab();
  await testEnqueueDuringRestoreDoesNotStrandItem();
  await testClearTabClearsPrevActiveAndHeldTab();
  await testSendWithFocusFallbackStaleActiveAndWaitingConfirmation();
  await testNudgeBoundTabsExpiresStaleAutoAttachWithoutReferenceError();
  await testPendingSpawnsNoDuplicateAndRetryAndPrune();
  await testHasPendingConfirmationCardFalsePositivesAndMisses();
  await testHandleSwarmTickSpaNavigationGuard();
  await testPopupTaskPathSupport();
  await testHoldPersistsAcrossDrainsAndDefersOtherTabsUntilPauseEnds();
  await testUserAlreadyOnConfirmingTabNotInterrupted();
  await testManualTabSwitchReleasesHoldAndClearCooldownAllowsNextCard();
  await testBusyLoopAndSwarmTabsCheckedForConfirmationWhileSleepingSkipped();
  await testConfirmationDetectedDuringGeneratingInContent();
  await testHiddenLoopTickRequestsFocusWithoutFalseSendOrBackoff();
  await testBackgroundRequestSendFocusSwitchesAndRestoresTab();
  await testInjectAndSendDoesNotFalsePositiveWhenTextWipedWithoutSendButton();
  console.log("ALL FOCUS QUEUE TESTS PASSED");
})();
