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
  }
  canvas.addEventListener("mousedown", event => {
    if (!event.altKey || event.button !== 0 || !cadScene || spaceHeld2D || holeScope || isMeasuring()) return;
    event.stopImmediatePropagation();
    event.preventDefault();
    if (saving) return;
    const [x,y] = world(event);
    const handle = hitTestPoint2D(x,y,7/camScale);
    if (cadScene.entities_meta?.[handle]?.t !== "DIMENSION") {
      setAlert("按住 Alt 拖动线性或对齐尺寸的尺寸线。", "warn");
      return;
    }
    if (!cadScene.dxf_path || !cadScene.sha256) {
      setAlert("请先完成出图或上传 DXF。", "warn");
      return;
    }
    drag = {scene: cadScene, handle, startX: event.clientX, startY: event.clientY};
    readout.textContent = "松开鼠标放置尺寸线，Esc 取消";
  }, true);
  window.addEventListener("mousemove", event => {
    if (!drag) return;
    if (cadScene !== drag.scene || !(event.buttons & 1)) { cancel(); return; }
    event.stopImmediatePropagation();
    readout.textContent = "尺寸线 #" + drag.handle + " → " + world(event).map(v => v.toFixed(3)).join(", ");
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
    const plan = {schema:"cad-revision/v1", baseline_sha256:scene.sha256, units, tolerance:1e-4,
      operations:[{id:"drag-dimension", type:"dimension_move", target:{handle}, position:world(event)}]};
    saving = true;
    try {
      const res = await fetch("/api/v1/tasks/revise", {method:"POST", headers:authHeaders(),
        body:JSON.stringify({dxf_path:scene.dxf_path, plan, dry_run:false})});
      const result = await res.json();
      if (cadScene !== scene) return;
      if (!res.ok) throw new Error(result.error || result.detail || JSON.stringify(result));
      const path = result.revision_result?.output_path;
      if (!path || !result.scene || !result.inventory) throw new Error("缺少修改后的图纸或回读结果");
      selectRevisedDrawing2D({...result, output_path:path}, "拖动尺寸线");
      renderArtifactBar2D(result.artifacts, revState.sha256);
      renderLayerPanel();
      draw2DScene();
      setAlert("尺寸线已移至新位置，可撤销或下载修改后的图纸。", "ok");
    } catch (err) {
      if (cadScene === scene) setAlert(String(err.message || err), "error");
    } finally { saving = false; }
  }, true);
}
