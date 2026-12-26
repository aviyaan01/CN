/**
 * Lightweight frontend error reporter forwarding uncaught errors to POST /api/client-errors
 * (which logs structured JSON and forwards to Sentry when SENTRY_DSN is configured).
 */

const MAX_REPORTS_PER_SESSION = 5;
let sentCount = 0;
const seenKeys = new Set();

function sendErrorReport(payload) {
  if (sentCount >= MAX_REPORTS_PER_SESSION) return;
  const key = `${payload.name || ""}:${payload.message || ""}:${payload.source || ""}:${payload.line || 0}`;
  if (seenKeys.has(key)) return;
  seenKeys.add(key);
  sentCount += 1;
  try {
    const base = (window.NETCHAT && window.NETCHAT.API_BASE) || "";
    const url = `${base.replace(/\/+$/, "")}/api/client-errors`;
    const body = JSON.stringify(payload);
    if (navigator.sendBeacon) {
      const blob = new Blob([body], { type: "application/json" });
      navigator.sendBeacon(url, blob);
    } else {
      fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body,
        keepalive: true,
      }).catch(() => {});
    }
  } catch {}
}

let initialized = false;
export function initFrontendErrorReporter() {
  if (initialized) return;
  initialized = true;
  window.addEventListener("error", (ev) => {
    if (!ev || !ev.message) return;
    sendErrorReport({
      name: (ev.error && ev.error.name) || "Error",
      message: String(ev.message).slice(0, 400),
      source: String(ev.filename || "").slice(0, 200),
      line: Number(ev.lineno || 0),
    });
  });
  window.addEventListener("unhandledrejection", (ev) => {
    const reason = ev && ev.reason;
    const msg = reason && reason.message ? reason.message : String(reason || "Unhandled promise rejection");
    sendErrorReport({
      name: (reason && reason.name) || "UnhandledRejection",
      message: String(msg).slice(0, 400),
      source: "",
      line: 0,
    });
  });
}
