const BRIDGE_BASE = "http://127.0.0.1:8799";

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || msg.type !== "BRIDGE_REQUEST") return false;

  const path = String(msg.path || "/status");
  const method = String(msg.method || "GET").toUpperCase();
  const body = msg.body ? JSON.stringify(msg.body) : undefined;

  fetch(`${BRIDGE_BASE}${path}`, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body
  })
    .then(async (res) => {
      const data = await res.json().catch(() => ({}));
      sendResponse({ ok: res.ok, statusCode: res.status, data });
    })
    .catch((err) => {
      sendResponse({ ok: false, offline: true, error: String(err) });
    });

  return true;
});
