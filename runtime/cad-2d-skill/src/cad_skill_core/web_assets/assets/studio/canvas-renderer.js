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
    function computeSceneScaleBounds2D(scene = (typeof cadScene !== "undefined" ? cadScene : null)) {
      let minScale = CAM_SCALE_MIN_2D;
      let maxScale = CAM_SCALE_MAX_2D;
      if (!scene || typeof scene !== "object") {
        return { min: minScale, max: maxScale };
      }
      const unitMm = Math.max(sceneUnitToMm2D(scene), 1e-6);
      maxScale = Math.max(maxScale, 12.0 * unitMm);
      minScale = Math.min(minScale, 0.005 * unitMm);
      if (Array.isArray(scene.bounds_mm) && scene.bounds_mm.length >= 4) {
        const [minX, minY, maxX, maxY] = scene.bounds_mm;
        const spanX = Math.max(Number(maxX) - Number(minX), 1e-6);
        const spanY = Math.max(Number(maxY) - Number(minY), 1e-6);
        let w = 1200, h = 800;
        if (typeof document !== "undefined" && document && typeof document.getElementById === "function") {
          const cv = document.getElementById("canvas2d");
          const dpr = (typeof window !== "undefined" && window?.devicePixelRatio) ? window.devicePixelRatio : 1;
          if (cv && Number(cv.width) > 0 && Number(cv.height) > 0) {
            w = cv.width / dpr;
            h = cv.height / dpr;
          }
        }
        const fitRaw = Math.min(Math.max(w - 64, 64) / spanX, Math.max(h - 64, 64) / spanY);
        if (Number.isFinite(fitRaw) && fitRaw > 0) {
          minScale = Math.min(minScale, Math.max(1e-6, fitRaw * 0.1));
          maxScale = Math.max(maxScale, fitRaw * 200.0);
        }
      }
      return { min: minScale, max: Math.max(maxScale, minScale * 10) };
    }
    function computeSubpixelMinFeatureMm2D(scalePxPerUnit, scene = (typeof cadScene !== "undefined" ? cadScene : null)) {
      const s = Number(scalePxPerUnit);
      if (!Number.isFinite(s) || s <= 0) return 0.0;
      const primCount = Array.isArray(scene?.primitives) ? scene.primitives.length : 0;
      if (primCount < 2048) return 0.0;
      const thresh = 0.45 / Math.max(s, 1e-6);
      return thresh >= 0.02 ? thresh : 0.0;
    }
    if (typeof globalThis !== "undefined") {
      globalThis.sceneUnitToMm2D = sceneUnitToMm2D;
      globalThis.sceneScalePxPerMm2D = sceneScalePxPerMm2D;
      globalThis.computeSceneScaleBounds2D = computeSceneScaleBounds2D;
      globalThis.computeSubpixelMinFeatureMm2D = computeSubpixelMinFeatureMm2D;
    }
    function clampCamScale2D(v, scene = (typeof cadScene !== "undefined" ? cadScene : null)) {
      const bounds = computeSceneScaleBounds2D(scene);
      return Number.isFinite(v) && v > 0 ? Math.max(bounds.min, Math.min(bounds.max, v)) : bounds.min;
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
      if (!cadScene || !Array.isArray(cadScene.bounds_mm) || cadScene.bounds_mm.length < 4) return;
      const cv = document.getElementById("canvas2d");
      const dpr = window.devicePixelRatio || 1;
      const w = cv.width / dpr;
      let h = cv.height / dpr;
      // Fit inside the unobstructed viewport; manual pan/zoom still uses the full canvas.
      const canvasRect = cv.getBoundingClientRect?.();
      const dockRect = document.getElementById("studioToolDock")?.getBoundingClientRect?.();
      if (canvasRect && dockRect?.height > 0 && dockRect.bottom <= canvasRect.bottom + 1) {
        const clearHeight = dockRect.top - canvasRect.top - 8;
        if (clearHeight >= 80) h = Math.min(h, clearHeight);
      }
      const [minX, minY, maxX, maxY] = cadScene.bounds_mm;
      const spanX = Math.max(maxX - minX, 1e-6), spanY = Math.max(maxY - minY, 1e-6);
      const fitRaw = Math.min(Math.max(w - 64, 64) / spanX, Math.max(h - 64, 64) / spanY);
      camScale = clampCamScale2D(fitRaw, cadScene);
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

