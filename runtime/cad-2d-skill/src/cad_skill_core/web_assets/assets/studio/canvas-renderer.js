    // ===================== Interactive 2D Vector CAD Canvas =====================
    const CAM_SCALE_MIN_2D = 0.05, CAM_SCALE_MAX_2D = 80.0;
    const INSUNITS_TO_MM_2D = Object.freeze({
      0: 1.0,
      1: 25.4,
      2: 304.8,
      3: 1609344.0,
      4: 1.0,
      5: 10.0,
      6: 1000.0,
      7: 1000000.0,
      8: 0.0000254,
      9: 0.0254,
      10: 914.4,
      13: 0.001,
      14: 100.0
    });
    function sceneUnitToMm2D(sceneOrUnits) {
      if (sceneOrUnits && typeof sceneOrUnits === "object") {
        const psMm = Number(sceneOrUnits.paper_setup?.ps_to_mm);
        if (String(sceneOrUnits.active_layout || "Model") !== "Model" && Number.isFinite(psMm) && psMm > 0) {
          return psMm;
        }
        const uCode = Number(sceneOrUnits.insunits ?? sceneOrUnits.units ?? 4);
        return INSUNITS_TO_MM_2D[uCode] || 1.0;
      }
      if (typeof sceneOrUnits === "string") {
        const uStr = sceneOrUnits.trim().toLowerCase();
        if (uStr === "m" || uStr === "meter" || uStr === "meters" || uStr === "metre") return 1000.0;
        if (uStr === "cm") return 10.0;
        if (uStr === "dm") return 100.0;
        if (uStr === "km") return 1000000.0;
        if (uStr === "in" || uStr === "inch" || uStr === "inches") return 25.4;
        if (uStr === "ft" || uStr === "foot" || uStr === "feet") return 304.8;
        const parsed = Number(uStr);
        return (Number.isFinite(parsed) && INSUNITS_TO_MM_2D[parsed]) ? INSUNITS_TO_MM_2D[parsed] : 1.0;
      }
      const numCode = Number(sceneOrUnits);
      return (Number.isFinite(numCode) && INSUNITS_TO_MM_2D[numCode]) ? INSUNITS_TO_MM_2D[numCode] : 1.0;
    }
    function sceneScalePxPerMm2D(scalePxPerUnit, sceneOrUnits) {
      const rawScale = Number(scalePxPerUnit);
      if (!Number.isFinite(rawScale) || rawScale <= 0) return 0.05;
      return rawScale / Math.max(sceneUnitToMm2D(sceneOrUnits), 1e-9);
    }
    if (typeof globalThis !== "undefined") {
      globalThis.sceneUnitToMm2D = sceneUnitToMm2D;
      globalThis.sceneScalePxPerMm2D = sceneScalePxPerMm2D;
    }
    function clampCamScale2D(v) {
      return Number.isFinite(v) && v > 0 ? Math.max(CAM_SCALE_MIN_2D, Math.min(CAM_SCALE_MAX_2D, v)) : CAM_SCALE_MIN_2D;
    }

    // Coalesce high-frequency input (mousemove / wheel / trackpad pinch) into one redraw per frame.
    let draw2DFrame = 0;
    function requestDraw2D() {
      if (draw2DFrame) return;
      const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (cb => setTimeout(cb, 16));
      draw2DFrame = raf(() => { draw2DFrame = 0; draw2DScene(); });
    }

    function resizeCanvases() {
      for (const id of ["canvas2d", "viewer3d"]) {
        const cv = document.getElementById(id);
        if (!cv || !cv.parentElement) continue;
        const rect = cv.parentElement.getBoundingClientRect();
        if (rect.width > 10 && rect.height > 10) {
          const dpr = window.devicePixelRatio || 1;
          const nw = Math.floor(rect.width * dpr), nh = Math.floor(rect.height * dpr);
          // Assigning width/height clears the canvas even when unchanged; skip no-op resizes.
          if (cv.width !== nw) cv.width = nw;
          if (cv.height !== nh) cv.height = nh;
        }
      }
      draw2DScene();
      draw3D();
    }
    // Resize on window changes *and* on layout changes (sidebar collapse, split view, DPR change).
    let resize2DFrame = 0;
    function requestResizeCanvases() {
      if (resize2DFrame) return;
      resize2DFrame = requestAnimationFrame(() => { resize2DFrame = 0; resizeCanvases(); });
    }
    window.addEventListener("resize", requestResizeCanvases);
    if (typeof ResizeObserver === "function") {
      const ro2D = new ResizeObserver(requestResizeCanvases);
      for (const id of ["vp2d", "vp3d"]) { const el = document.getElementById(id); if (el) ro2D.observe(el); }
    }

    let fitCamScale2D = 1.0;
    function fit2DCamera() {
      if (!cadScene) return;
      const cv = document.getElementById("canvas2d");
      const dpr = window.devicePixelRatio || 1;
      const w = cv.width / dpr, h = cv.height / dpr;
      const [minX, minY, maxX, maxY] = cadScene.bounds_mm;
      const spanX = Math.max(maxX - minX, 1), spanY = Math.max(maxY - minY, 1);
      camScale = clampCamScale2D(Math.min((w - 64) / spanX, (h - 64) / spanY));
      fitCamScale2D = camScale;
      camPanX = (w - spanX * camScale) / 2 - minX * camScale;
      camPanY = h - (h - spanY * camScale) / 2 + minY * camScale;
      draw2DScene();
    }

    function drawBlueSpeechBadge2D(ctx, x, y, labelText) {
      const r = 13;
      ctx.save();
      ctx.fillStyle = "#0d6efd";
      ctx.shadowColor = "rgba(13, 110, 253, 0.34)";
      ctx.shadowBlur = 8;
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fill();
      ctx.beginPath();
      ctx.moveTo(x - r, y);
      ctx.lineTo(x - r, y + r);
      ctx.lineTo(x, y + r);
      ctx.closePath();
      ctx.fill();
      ctx.shadowBlur = 0;
      if (labelText) {
        ctx.fillStyle = "#ffffff";
        ctx.font = "bold 11px sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(String(labelText), x, y + 0.5);
      }
      ctx.restore();
    }

