// Move an existing dimension line through the same verified revision path as the sidebar.
function installDimensionDrag(canvas, isMeasuring = () => false) {
  let drag = null;
  let saving = false;
  const readout = document.getElementById("coordReadout");
  function world(event) {
    const rect = canvas.getBoundingClientRect();
    return [(event.clientX - rect.left - camPanX) / camScale,
            (camPanY - event.clientY + rect.top) / camScale];
  }
  function cancel() {
    if (drag) readout.textContent = "";
    drag = null;
    if (typeof globalThis !== "undefined") globalThis._dimDragPreview2D = null;
    if (typeof requestDraw2D === "function") requestDraw2D();
  }
  function intercept(event) {
    event.stopImmediatePropagation();
    event.preventDefault();
  }
  canvas.addEventListener("mousedown", event => {
    if (!event.altKey || event.button !== 0 || !cadScene || spaceHeld2D || holeScope || isMeasuring()) return;
    const [x,y] = world(event);
    const handle = hitTestPoint2D(x,y,7/camScale);
    const meta = handle ? cadScene.entities_meta?.[handle] : null;
    // Not over a dimension: leave Alt+click to the normal canvas handlers.
    if (meta?.t !== "DIMENSION") return;
    const blocked = dimensionDragBlocker2D(meta);
    if (blocked) {
      // The server would reject this subtype; explain instead of sending a doomed request.
      setAlert(blocked, "warn");
      return;
    }
    intercept(event);
    if (saving) {
      setAlert("正在保存…上一次尺寸线拖动尚未完成，请稍候。", "warn");
      return;
    }
    if (!cadScene.dxf_path || !cadScene.sha256) {
      setAlert("请先完成出图或上传 DXF。", "warn");
      return;
    }
    drag = {scene: cadScene, handle, startX: event.clientX, startY: event.clientY, origWx: x, origWy: y};
    if (typeof globalThis !== "undefined") {
      globalThis._dimDragPreview2D = { handle, origWx: x, origWy: y, curWx: x, curWy: y };
    }
    if (typeof requestDraw2D === "function") requestDraw2D();
    readout.textContent = "松开鼠标放置尺寸线，Esc 取消";
  }, true);
  window.addEventListener("mousemove", event => {
    if (!drag) return;
    if (cadScene !== drag.scene || !(event.buttons & 1)) { cancel(); return; }
    event.stopImmediatePropagation();
    const cur = world(event);
    if (typeof globalThis !== "undefined") {
      globalThis._dimDragPreview2D = { handle: drag.handle, origWx: drag.origWx, origWy: drag.origWy, curWx: cur[0], curWy: cur[1] };
    }
    if (typeof requestDraw2D === "function") requestDraw2D();
    readout.textContent = "尺寸线 #" + drag.handle + " → " + cur.map(v => v.toFixed(3)).join(", ");
  }, true);
  window.addEventListener("blur", cancel);
  window.addEventListener("keydown", event => { if (event.key === "Escape") cancel(); });
  window.addEventListener("mouseup", async event => {
    if (!drag || event.button !== 0) return;
    const {scene, handle, startX, startY} = drag;
    cancel();
    if (cadScene !== scene || Math.hypot(event.clientX-startX,event.clientY-startY) < 3) return;
    const rect = canvas.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) return;
    const units = {0:"unitless",1:"in",2:"ft",4:"mm",5:"cm",6:"m"}[scene.units];
    if (!units) { setAlert("当前图纸单位尚不支持尺寸线拖动。", "warn"); return; }
    if (saving) { setAlert("正在保存…上一次尺寸线拖动尚未完成，请稍候。", "warn"); return; }
    const plan = {schema:"cad-revision/v1", baseline_sha256:scene.sha256, units, tolerance:1e-4,
      operations:[{id:"drag-dimension", type:"dimension_move", target:{handle}, position:world(event)}]};
    saving = true;
    readout.textContent = "正在保存尺寸线 #" + handle + "…";
    try {
      const res = await fetch("/api/v1/tasks/revise", {method:"POST", headers:authHeaders(),
        body:JSON.stringify({dxf_path:scene.dxf_path, plan, dry_run:false})});
      const {result, text} = await readRevisionResponse2D(res);
      if (cadScene !== scene) return;
      if (!res.ok) throw new Error(revisionErrorText2D(res, result, text));
      if (!result || typeof result !== "object") throw new Error("保存失败：服务器返回了无法解析的响应。");
      const path = result.revision_result?.output_path;
      if (!path || !result.scene || !result.inventory) throw new Error("缺少修改后的图纸或回读结果");
      selectRevisedDrawing2D({...result, output_path:path}, "拖动尺寸线");
      renderArtifactBar2D(result.artifacts, revState.sha256);
      renderLayerPanel();
      draw2DScene();
      setAlert("尺寸线已移至新位置，可撤销或下载修改后的图纸。", "ok");
    } catch (err) {
      if (cadScene === scene) setAlert(String(err?.message || err || "保存失败"), "error");
    } finally {
      saving = false;
      if (String(readout.textContent || "").startsWith("正在保存尺寸线")) readout.textContent = "";
    }
  }, true);
}

// ezdxf DIMENSION dimtype & 7: only linear (0) and aligned (1) are movable server-side.
const DIMENSION_KINDS_2D = {0:"linear", 1:"aligned", 2:"angular", 3:"diameter", 4:"radius", 5:"angular", 6:"ordinate"};
const DIMENSION_KIND_NAMES_2D = {angular:"角度", diameter:"直径", radius:"半径", ordinate:"坐标"};

// Returns linear|aligned|angular|diameter|radius|ordinate, or "unknown" when the scene
// metadata does not say (the server then remains the authority).
function dimensionKind2D(meta) {
  const raw = meta?.dimtype ?? meta?.dim_type ?? meta?.subtype;
  if (Number.isInteger(Number(raw)) && raw !== "" && raw !== null) return DIMENSION_KINDS_2D[Number(raw) & 7] || "unknown";
  if (typeof raw === "string") {
    const m = raw.toLowerCase().match(/linear|rotated|aligned|angular|diameter|radi|ordinate/);
    if (m) return {rotated:"linear", radi:"radius"}[m[0]] || m[0];
  }
  // Scene desc is "尺寸标注「<text or measurement>」"; recognise explicit kind words and
  // the conventional R / Ø / ° prefixes of radial, diameter and angular dimension text.
  const desc = String(meta?.desc || "");
  const label = (desc.match(/「([^」]*)」/) || [, ""])[1].trim();
  if (/角度|angular/i.test(desc) || /°|%%d/i.test(label)) return "angular";
  if (/直径|diameter/i.test(desc) || /^(?:[Øø⌀∅]|%%c)/i.test(label)) return "diameter";
  if (/半径|radius|radial/i.test(desc) || /^R\s*\d/.test(label)) return "radius";
  if (/坐标|ordinate/i.test(desc)) return "ordinate";
  if (/对齐|aligned/i.test(desc)) return "aligned";
  if (/线性|linear/i.test(desc)) return "linear";
  return "unknown";
}

function dimensionDragBlocker2D(meta) {
  const kind = dimensionKind2D(meta);
  if (DIMENSION_KIND_NAMES_2D[kind]) {
    return DIMENSION_KIND_NAMES_2D[kind] + "尺寸不支持拖动，Alt+拖动仅适用于线性或对齐尺寸。";
  }
  const raw = Number(meta?.dimtype ?? meta?.dim_type);
  if (Number.isInteger(raw) && (raw & 128)) return "该尺寸文字已手动定位，暂不支持拖动尺寸线。";
  return "";
}

// Read a revise response without assuming JSON: a proxy or server 500 page may be HTML.
async function readRevisionResponse2D(res) {
  let text = "";
  try {
    if (typeof res?.text === "function") text = await res.text();
    else if (typeof res?.json === "function") return {result: await res.json(), text: ""};
  } catch (err) {
    return {result: null, text: ""};
  }
  try { return {result: text ? JSON.parse(text) : null, text}; }
  catch (err) { return {result: null, text}; }
}

function revisionErrorText2D(res, result, text) {
  const status = res?.status ? `HTTP ${res.status}` : "请求失败";
  let detail = result && typeof result === "object" ? (result.error ?? result.detail ?? result.message) : null;
  if (detail && typeof detail === "object") detail = detail.message || detail.msg || JSON.stringify(detail);
  if (!detail && text) {
    detail = String(text).replace(/<(script|style)[\s\S]*?<\/\1>/gi, " ").replace(/<[^>]*>/g, " ")
      .replace(/\s+/g, " ").trim().slice(0, 200);
  }
  return `尺寸线保存失败（${status}）` + (detail ? `：${detail}` : "。");
}
