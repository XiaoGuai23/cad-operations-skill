// Shared Studio helpers: HTML escaping, readable API errors and tolerant JSON parsing.
// Inlined at the top of the Studio <script>; Node-based regression tests can load this file directly.
// HTML-escape any server, upload or DXF-derived value before it goes into innerHTML.
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
}

// Turn an API error body (string, {error}, {detail: string|array|object}) into readable text.
function apiErrorText(d, status) {
  if (d == null || d === "") return status ? `请求失败 (HTTP ${status})` : "请求失败";
  if (typeof d === "string") return d;
  if (d instanceof Error) return d.message || String(d);
  const pick = d.error ?? d.detail ?? d.message;
  if (Array.isArray(pick)) {
    return pick.map(e => (e && typeof e === "object")
      ? `${(e.loc || []).filter(x => x !== "body").join(".")}${e.loc ? ": " : ""}${e.msg || JSON.stringify(e)}`
      : String(e)).join("; ");
  }
  if (pick && typeof pick === "object") return pick.message || pick.error || JSON.stringify(pick);
  if (pick != null) return String(pick);
  try { return JSON.stringify(d); } catch (_) { return String(d); }
}

// Parse a fetch Response as JSON without throwing on HTML/plain-text error pages.
async function readJsonSafe(r) {
  if (typeof r.text !== "function") {
    try { return await r.json(); } catch (_) { return { status: "error", error: `HTTP ${r.status}` }; }
  }
  const text = await r.text();
  if (!text) return {};
  try { return JSON.parse(text); }
  catch (_) { return { status: "error", error: `HTTP ${r.status}: ${text.slice(0, 300)}` }; }
}

// Last line of defence: any async handler that throws (network down, non-JSON 502 page, ...)
// must not leave a stale "正在…" message on screen.
if (typeof window !== "undefined") window.addEventListener("unhandledrejection", ev => {
  const reason = ev.reason;
  const msg = reason instanceof SyntaxError
    ? "服务器返回了非 JSON 响应（可能是网关或服务器内部错误），请查看服务端日志后重试"
    : (reason instanceof TypeError && /fetch|network/i.test(String(reason.message))
      ? "网络请求失败：无法连接到 Studio 服务，请确认服务仍在运行"
      : `操作失败：${apiErrorText(reason)}`);
  setAlert(msg, "error");
  console.error("[studio] unhandled rejection", reason);
});
