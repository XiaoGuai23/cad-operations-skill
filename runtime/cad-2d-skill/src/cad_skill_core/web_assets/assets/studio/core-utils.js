// Shared Studio helpers: HTML escaping, readable API errors, tolerant JSON parsing,
// safe browser storage persistence, and request generation guards.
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
  const pick = d.error ?? d.detail ?? d.message ?? d.message_zh
    ?? d.lp_invert_solution?.message_zh ?? d.lp_optimization?.message_zh
    ?? d.clash_audit?.issues?.[0]?.message_zh ?? d.hydraulic_audit?.issues?.[0]?.message_zh;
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

// Safe localStorage/sessionStorage wrappers (never throw in private mode or Node VM tests).
const STUDIO_STORAGE_PREFIX = "cad_studio_v2:";
function studioReadPref(key, fallback = null, useSession = false) {
  try {
    const store = useSession ? globalThis.sessionStorage : globalThis.localStorage;
    if (!store) return fallback;
    const raw = store.getItem(STUDIO_STORAGE_PREFIX + key);
    return raw === null ? fallback : JSON.parse(raw);
  } catch (_) {
    return fallback;
  }
}
function studioWritePref(key, value, useSession = false) {
  try {
    const store = useSession ? globalThis.sessionStorage : globalThis.localStorage;
    if (!store) return;
    if (value === undefined || value === null) store.removeItem(STUDIO_STORAGE_PREFIX + key);
    else store.setItem(STUDIO_STORAGE_PREFIX + key, JSON.stringify(value));
  } catch (_) {
    // Ignore quota or disabled storage errors
  }
}

// Monotonic per-channel request generation tokens to prevent stale async responses from overwriting state.
const _studioReqTokens = Object.create(null);
function nextStudioReqToken(channel) {
  const next = (_studioReqTokens[channel] || 0) + 1;
  _studioReqTokens[channel] = next;
  return next;
}
function isStudioReqCurrent(channel, token) {
  return _studioReqTokens[channel] === token;
}

// Last line of defence: any async handler that throws (network down, non-JSON 502 page, ...)
// must not leave a stale "正在…" message on screen.
if (typeof window !== "undefined") window.addEventListener("unhandledrejection", ev => {
  const reason = ev.reason;
  if (reason && reason.name === "AbortError") return;
  const msg = reason instanceof SyntaxError
    ? "服务器返回了非 JSON 响应（可能是网关或服务器内部错误），请查看服务端日志后重试"
    : (reason instanceof TypeError && /fetch|network/i.test(String(reason.message))
      ? "网络请求失败：无法连接到 Studio 服务，请确认服务仍在运行"
      : `操作失败：${apiErrorText(reason)}`);
  setAlert(msg, "error");
  console.error("[studio] unhandled rejection", reason);
});

// Both generation paths receive valid simulations even when a basin is at risk.
function showStormResult2D(d) {
  const overflow = d.status === "overflow_detected" || Boolean(d.first_overflow);
  const warning = d.freeboard_warnings?.[0];
  const insufficient = d.compliance_status === "freeboard_insufficient"
    || d.status === "freeboard_insufficient" || d.freeboard_ok === false || Boolean(warning);
  const ok = !overflow && !insufficient && d.overall_passed === true;
  let summary = ok ? "全历时无溢流，所有池体超高满足要求" : "超高校核结果待确认";
  if (overflow) {
    const first = d.first_overflow;
    summary = first ? `发生溢流，首个溢流池为${first.basin_name}，时间 ${first.time_min} min` : "发生溢流";
  } else if (insufficient) {
    summary = warning
      ? `未发生溢流，${warning.basin_name}最小超高 ${warning.min_freeboard_m} m，低于要求的 ${warning.min_required_freeboard_m} m`
      : "未发生溢流，部分池体超高不足";
  }
  const box = document.getElementById("envStormResultBox");
  if (box) {
    const peaks = (d.basins || []).map(b => b.peak_water_level_m).filter(Number.isFinite);
    box.style.display = "block";
    box.innerHTML = [
      `<strong style="color:${ok ? '#34d399' : '#fbbf24'};">${esc(summary)}</strong>`,
      `峰值进水 ${esc(d.peak_inflow_m3_s)} m³/s · 最高受纳潮位 ${esc(d.peak_receiving_stage_m)} m`,
      peaks.length ? `串联池最高水位 ${Math.max(...peaks).toFixed(2)} m` : ""
    ].join("<br/>");
  }
  setAlert(summary, ok ? "ok" : "warn");
}
