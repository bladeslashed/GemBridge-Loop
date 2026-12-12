#!/usr/bin/env node
"use strict";

const assert = require("node:assert/strict");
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

(async () => {
  await testFifoOrderAndRestore();
  await testDeduplication();
  await testHoldModeDoesNotSnapBackAndRespectsCooldown();
  await testErrorResilienceStillRestoresUserTab();
  console.log("ALL FOCUS QUEUE TESTS PASSED");
})();
