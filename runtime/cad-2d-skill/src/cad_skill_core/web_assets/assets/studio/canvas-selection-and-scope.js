    const sceneIndexes = new WeakMap();
    function sceneCandidates2D(x0, y0, x1, y1, minFeatureMm = 0) {
      const primitives = cadScene.primitives;
      if (primitives.length < 1024 && !(Number(minFeatureMm) > 0)) return primitives;
      let index = sceneIndexes.get(primitives);
      if (!index || index.count !== primitives.length) {
        index = {count: primitives.length, query: createSceneIndex(primitives, cadScene?.bounds_mm)};
        sceneIndexes.set(primitives, index);
      }
      return index.query(x0, y0, x1, y1, minFeatureMm);
    }

    function _defaultDescFromPrim2D(dt, prim) {
      if (!prim) return dt;
      const k = prim.k;
      if (dt === "LINE" && k === "seg" && Array.isArray(prim.d)) {
        const ln = Math.hypot(Number(prim.d[2]) - Number(prim.d[0]), Number(prim.d[3]) - Number(prim.d[1]));
        return `直线 L=${ln.toFixed(2)}`;
      }
      if (dt === "CIRCLE" && k === "circle" && Array.isArray(prim.d)) {
        const [cx, cy, r] = prim.d;
        return `圆孔/圆 ⌀${(2 * Number(r)).toFixed(2)} @ (${Number(cx).toFixed(1)}, ${Number(cy).toFixed(1)})`;
      }
      if (dt === "ARC" && k === "arc" && Array.isArray(prim.d)) {
        const [cx, cy, r] = prim.d;
        return `圆弧 R${Number(r).toFixed(2)} @ (${Number(cx).toFixed(1)}, ${Number(cy).toFixed(1)})`;
      }
      if (dt === "LWPOLYLINE" && k === "poly") {
        const n = Array.isArray(prim.pts) ? prim.pts.length : 0;
        return `${prim.c ? "闭合" : "开放"}多段线 (${n} 顶点)`;
      }
      if ((dt === "TEXT" || dt === "MTEXT") && k === "text") {
        const txt = String(prim.t || "").replace(/\n/g, " ").trim();
        return `文字「${txt.slice(0, 22)}」`;
      }
      return dt;
    }

    function unpackColumnarScene2D(scene) {
      if (!scene || typeof scene !== "object" || !scene.columns || Array.isArray(scene.primitives)) {
        return scene;
      }
      const layerTable = Array.isArray(scene.layer_table) ? scene.layer_table : [];
      const handleTable = Array.isArray(scene.handle_table) ? scene.handle_table : [];
      const typeTable = Array.isArray(scene.type_table) ? scene.type_table : [];
      const runs = Array.isArray(scene.stream_runs) ? scene.stream_runs : [];
      const cols = scene.columns || {};
      const unpackRle = (rle, total) => {
        const out = new Uint8Array(total);
        if (Array.isArray(rle)) {
          for (let i = 0; i + 1 < rle.length; i += 2) {
            const st = Number(rle[i]) | 0;
            const ln = Number(rle[i + 1]) | 0;
            for (let j = Math.max(0, st); j < Math.min(total, st + ln); j++) out[j] = 1;
          }
        }
        return out;
      };
      const segs = cols.segs || {}, segC = segs.c || [], segL = segs.l || [], segH = segs.h || [], segSub = unpackRle(segs.sub, segL.length), segO = segs.o || {};
      const cirs = cols.circles || {}, cirC = cirs.c || [], cirL = cirs.l || [], cirH = cirs.h || [], cirSub = unpackRle(cirs.sub, cirL.length), cirO = cirs.o || {};
      const arcs = cols.arcs || {}, arcC = arcs.c || [], arcL = arcs.l || [], arcH = arcs.h || [], arcSub = unpackRle(arcs.sub, arcL.length), arcO = arcs.o || {};
      const polys = cols.polys || {}, polyC = polys.c || [], polyN = polys.n || [], polyCl = polys.cl || [], polyL = polys.l || [], polyH = polys.h || [], polySub = unpackRle(polys.sub, polyL.length), polyO = polys.o || {};
      const sols = cols.solids || {}, solC = sols.c || [], solN = sols.n || [], solL = sols.l || [], solH = sols.h || [], solSub = unpackRle(sols.sub, solL.length), solO = sols.o || {};
      const txts = cols.texts || {}, txtC = txts.c || [], txtT = txts.t || [], txtA = txts.a || [], txtL = txts.l || [], txtH = txts.h || [], txtSub = unpackRle(txts.sub, txtL.length), txtO = txts.o || {};

      const cursors = [0, 0, 0, 0, 0, 0];
      let polyPtCur = 0, solPtCur = 0;
      const primitives = [];
      const firstPrimByH = new Map();
      for (let rIdx = 0; rIdx + 1 < runs.length; rIdx += 2) {
        const code = Number(runs[rIdx]) | 0;
        const cnt = Number(runs[rIdx + 1]) | 0;
        for (let k = 0; k < cnt; k++) {
          const idx = cursors[code]++;
          let p;
          if (code === 0) {
            const b = idx * 4, hs = handleTable[segH[idx]];
            p = { k: "seg", h: hs, l: layerTable[segL[idx]], d: [segC[b], segC[b + 1], segC[b + 2], segC[b + 3]] };
            if (segSub[idx]) p.sub = true;
            if (segO[idx]) Object.assign(p, segO[idx]);
          } else if (code === 1) {
            const b = idx * 3, hs = handleTable[cirH[idx]];
            p = { k: "circle", h: hs, l: layerTable[cirL[idx]], d: [cirC[b], cirC[b + 1], cirC[b + 2]] };
            if (cirSub[idx]) p.sub = true;
            if (cirO[idx]) Object.assign(p, cirO[idx]);
          } else if (code === 2) {
            const b = idx * 5, hs = handleTable[arcH[idx]];
            p = { k: "arc", h: hs, l: layerTable[arcL[idx]], d: [arcC[b], arcC[b + 1], arcC[b + 2], arcC[b + 3], arcC[b + 4]] };
            if (arcSub[idx]) p.sub = true;
            if (arcO[idx]) Object.assign(p, arcO[idx]);
          } else if (code === 3) {
            const vn = polyN[idx] | 0, pts = new Array(vn);
            for (let j = 0; j < vn; j++) pts[j] = [polyC[polyPtCur + 2 * j], polyC[polyPtCur + 2 * j + 1]];
            polyPtCur += 2 * vn;
            p = { k: "poly", h: handleTable[polyH[idx]], l: layerTable[polyL[idx]], pts, c: Boolean(polyCl[idx]) };
            if (polySub[idx]) p.sub = true;
            if (polyO[idx]) Object.assign(p, polyO[idx]);
          } else if (code === 4) {
            const vn = solN[idx] | 0, pts = new Array(vn);
            for (let j = 0; j < vn; j++) pts[j] = [solC[solPtCur + 2 * j], solC[solPtCur + 2 * j + 1]];
            solPtCur += 2 * vn;
            p = { k: "solid", h: handleTable[solH[idx]], l: layerTable[solL[idx]], pts };
            if (solSub[idx]) p.sub = true;
            if (solO[idx]) Object.assign(p, solO[idx]);
          } else {
            const b = idx * 4, hs = handleTable[txtH[idx]];
            p = { k: "text", h: hs, l: layerTable[txtL[idx]], x: txtC[b], y: txtC[b + 1], s: txtC[b + 2], r: txtC[b + 3], t: txtT[idx] };
            if (txtA[idx]) p.a = txtA[idx];
            if (txtSub[idx]) p.sub = true;
            if (txtO[idx]) Object.assign(p, txtO[idx]);
          }
          if (p.h && !firstPrimByH.has(p.h)) firstPrimByH.set(p.h, p);
          primitives.push(p);
        }
      }
      const mcols = scene.meta_columns || {};
      const metaT = mcols.t || [], metaL = mcols.l || [];
      const roSet = new Set(mcols.ro || []), dynSet = new Set(mcols.dyn || []);
      const dimtypes = mcols.dimtype || {}, descOvr = mcols.desc || {};
      const entitiesMeta = {};
      for (let i = 0; i < metaT.length; i++) {
        const mh = handleTable[i];
        const dtS = typeTable[metaT[i]];
        const descS = Object.prototype.hasOwnProperty.call(descOvr, i) ? descOvr[i] : _defaultDescFromPrim2D(dtS, firstPrimByH.get(mh));
        const entry = { t: dtS, l: layerTable[metaL[i]], ro: roSet.has(i), dyn: dynSet.has(i), desc: descS };
        if (Object.prototype.hasOwnProperty.call(dimtypes, i)) entry.dimtype = Number(dimtypes[i]);
        entitiesMeta[mh] = entry;
      }
      const out = Object.assign({}, scene, { schema_version: "cad-vector-scene/v1", primitives, entities_meta: entitiesMeta });
      delete out.columns;
      delete out.meta_columns;
      delete out.layer_table;
      delete out.handle_table;
      delete out.type_table;
      delete out.stream_runs;
      delete out.encoding;
      return out;
    }

    function computeClientScenePatch2D(beforeScene, afterScene) {
      const b = unpackColumnarScene2D(beforeScene);
      const a = unpackColumnarScene2D(afterScene);
      if (!b || !a || !Array.isArray(b.primitives) || !Array.isArray(a.primitives)) return null;
      const bByH = new Map();
      for (const p of b.primitives) {
        const h = p?.h ? String(p.h) : "";
        if (!bByH.has(h)) bByH.set(h, []);
        bByH.get(h).push(p);
      }
      const aByH = new Map();
      const aOrder = [];
      for (const p of a.primitives) {
        const h = p?.h ? String(p.h) : "";
        if (!aByH.has(h)) { aByH.set(h, []); if (h) aOrder.push(h); }
        aByH.get(h).push(p);
      }
      const bMeta = b.entities_meta || {}, aMeta = a.entities_meta || {};
      for (const h of Object.keys(aMeta)) if (h && !aByH.has(h)) aOrder.push(h);
      const allB = new Set([...Array.from(bByH.keys()).filter(Boolean), ...Object.keys(bMeta)]);
      const allA = new Set([...Array.from(aByH.keys()).filter(Boolean), ...Object.keys(aMeta)]);
      const deleted = [];
      for (const h of allB) if (!allA.has(h)) deleted.push(h);
      const upserted = [];
      for (const h of aOrder) {
        if (!allB.has(h) || JSON.stringify(bByH.get(h)) !== JSON.stringify(aByH.get(h)) || JSON.stringify(bMeta[h]) !== JSON.stringify(aMeta[h])) {
          upserted.push(h);
        }
      }
      const upsSet = new Set(upserted);
      const upsertedMeta = {};
      for (const h of upserted) if (aMeta[h]) upsertedMeta[h] = aMeta[h];
      return {
        schema: "cad-scene-patch/v1",
        base_sha256: b.sha256 || null,
        target_sha256: a.sha256 || null,
        dxf_path: a.dxf_path || null,
        dxf_name: a.dxf_name || null,
        active_layout: a.active_layout || "Model",
        upserted_handles: upserted,
        upserted_primitives: a.primitives.filter(p => p?.h && upsSet.has(String(p.h))),
        deleted_handles: deleted,
        upserted_entities_meta: upsertedMeta,
        upserted_layers: Array.isArray(a.layers) ? a.layers : [],
        bounds: a.bounds_mm || [0, 0, 420, 297],
        bounds_mm: a.bounds_mm || [0, 0, 420, 297],
        entity_count: Number(a.entity_count ?? Object.keys(aMeta).length),
        primitive_count: a.primitives.length
      };
    }

    function applyScenePatch2D(patch, targetScene) {
      if (!patch || patch.schema !== "cad-scene-patch/v1") {
        throw new Error("Invalid scene patch schema; expected cad-scene-patch/v1");
      }
      const rawBase = targetScene || (typeof cadScene !== "undefined" ? cadScene : null);
      const base = typeof unpackColumnarScene2D === "function" ? unpackColumnarScene2D(rawBase) : rawBase;
      if (!base || !Array.isArray(base.primitives)) {
        throw new Error("Cannot apply cad-scene-patch/v1 without an initialized base scene");
      }
      if (patch.base_sha256 && base.sha256 && String(patch.base_sha256) !== String(base.sha256)) {
        throw new Error(`Scene patch base_sha256 mismatch (${patch.base_sha256} !== ${base.sha256})`);
      }
      if (patch.active_layout && base.active_layout && String(patch.active_layout).trim() !== String(base.active_layout).trim()) {
        throw new Error(`Scene patch active_layout mismatch (${patch.active_layout} !== ${base.active_layout})`);
      }
      const delSet = new Set(Array.isArray(patch.deleted_handles) ? patch.deleted_handles.map(String) : []);
      const upsSet = new Set(Array.isArray(patch.upserted_handles) ? patch.upserted_handles.map(String) : []);
      const upsertedPrims = Array.isArray(patch.upserted_primitives) ? patch.upserted_primitives : [];
      const upsertedByHandle = new Map();
      for (let i = 0; i < upsertedPrims.length; i++) {
        const up = upsertedPrims[i];
        if (!up) continue;
        const h = up.h !== undefined && up.h !== null ? String(up.h) : "";
        if (h) {
          upsSet.add(h);
          if (!upsertedByHandle.has(h)) upsertedByHandle.set(h, []);
          upsertedByHandle.get(h).push(up);
        }
      }
      const nextPrims = [];
      const insertedHandles = new Set();
      for (let i = 0; i < base.primitives.length; i++) {
        const p = base.primitives[i];
        const h = p && p.h !== undefined && p.h !== null ? String(p.h) : "";
        if (h && delSet.has(h)) continue;
        if (h && upsSet.has(h)) {
          if (!insertedHandles.has(h)) {
            insertedHandles.add(h);
            const repl = upsertedByHandle.get(h) || [];
            for (let j = 0; j < repl.length; j++) nextPrims.push(repl[j]);
          }
          continue;
        }
        nextPrims.push(p);
      }
      for (let i = 0; i < upsertedPrims.length; i++) {
        const up = upsertedPrims[i];
        if (!up) continue;
        const h = up.h !== undefined && up.h !== null ? String(up.h) : "";
        if (!h) {
          nextPrims.push(up);
        } else if (!insertedHandles.has(h)) {
          insertedHandles.add(h);
          const repl = upsertedByHandle.get(h) || [];
          for (let j = 0; j < repl.length; j++) nextPrims.push(repl[j]);
        }
      }
      const nextMeta = Object.assign({}, base.entities_meta || {});
      for (const dh of delSet) delete nextMeta[dh];
      if (patch.upserted_entities_meta && typeof patch.upserted_entities_meta === "object") {
        Object.assign(nextMeta, patch.upserted_entities_meta);
      }
      const nextScene = Object.assign({}, base, {
        primitives: nextPrims,
        primitive_count: Number.isFinite(patch.primitive_count) ? Number(patch.primitive_count) : nextPrims.length,
        entities_meta: nextMeta,
      });
      if (patch.target_sha256) nextScene.sha256 = patch.target_sha256;
      if (patch.dxf_path) nextScene.dxf_path = patch.dxf_path;
      if (patch.dxf_name) nextScene.dxf_name = patch.dxf_name;
      if (Array.isArray(patch.bounds_mm) && patch.bounds_mm.length === 4) nextScene.bounds_mm = patch.bounds_mm.slice();
      if (Array.isArray(patch.layers)) {
        nextScene.layers = patch.layers;
      } else if (Array.isArray(patch.upserted_layers) && patch.upserted_layers.length && Array.isArray(base.layers)) {
        const lMap = new Map(base.layers.map(l => [l.name, l]));
        for (const ul of patch.upserted_layers) if (ul?.name) lMap.set(ul.name, ul);
        nextScene.layers = Array.from(lMap.values());
      }
      if (Number.isFinite(patch.entity_count)) nextScene.entity_count = Number(patch.entity_count);
      if (!targetScene && typeof cadScene !== "undefined") {
        cadScene = nextScene;
        if (typeof _seededOffLayersScenes2D !== "undefined" && _seededOffLayersScenes2D instanceof WeakSet) {
          _seededOffLayersScenes2D.add(nextScene);
        }
        if (typeof renderLayerPanel === "function" && typeof document !== "undefined" && document.getElementById?.("layerPanel")) {
          try { renderLayerPanel(); } catch (_e) {}
        }
        if (typeof requestDraw2D === "function") requestDraw2D();
      }
      return nextScene;
    }

    let gripEditMode2D = false;
    let currentGrips2D = [];
    let activeGripDrag2D = null;
    let layerFilterText2D = "";
    let lastLayoutSceneRef2D = null;
    const userShownOffLayers2D = (typeof globalThis !== "undefined" && globalThis.userShownOffLayers2D instanceof Set)
      ? globalThis.userShownOffLayers2D
      : new Set();
    if (typeof globalThis !== "undefined") {
      globalThis.userShownOffLayers2D = userShownOffLayers2D;
      globalThis.applyScenePatch2D = applyScenePatch2D;
      globalThis.unpackColumnarScene2D = unpackColumnarScene2D;
      globalThis.computeClientScenePatch2D = computeClientScenePatch2D;
    }
    let _seededOffLayersScenes2D = new WeakSet();

    const _PLOT_ACI_LIGHT_PALETTE_2D = (typeof globalThis !== "undefined" && globalThis.CAD_PLOT_STYLE_TABLE?.aci_light_hex)
      ? globalThis.CAD_PLOT_STYLE_TABLE.aci_light_hex
      : {
          1: "#dc2626",
          2: "#b45309",
          3: "#15803d",
          4: "#0e7490",
          5: "#1d4ed8",
          6: "#a21caf",
          7: "#0f172a",
          8: "#64748b",
          9: "#94a3b8"
        };

    function isPaperSpaceLayoutActive2D(scene = cadScene) {
      const ln = String(scene?.active_layout || (typeof activeLayoutName2D === "string" ? activeLayoutName2D : "Model") || "Model");
      return Boolean(scene && ln && ln !== "Model");
    }

    function resetRedlineCloseoutState2D() {
      if (typeof redlineCloseoutItems2D !== "undefined") redlineCloseoutItems2D = [];
      if (typeof activeRedlineCardId2D !== "undefined") activeRedlineCardId2D = null;
      if (typeof activeRedlineBox2D !== "undefined") activeRedlineBox2D = null;
      if (typeof redlineCloseoutMetaTotal2D !== "undefined") redlineCloseoutMetaTotal2D = null;
      const cBox = document.getElementById("redlineCloseoutBox");
      if (cBox) {
        cBox.style.display = "none";
        cBox.innerHTML = "";
      }
    }

    function isLayerOffOrFrozen2D(layerName, lInfo) {
      if (!lInfo || (!Boolean(lInfo.is_off) && !Boolean(lInfo.is_frozen))) return false;
      const lname = String(layerName || lInfo.name || "");
      if (typeof userShownOffLayers2D !== "undefined" && userShownOffLayers2D instanceof Set && userShownOffLayers2D.has(lname)) {
        return false;
      }
      return true;
    }

    function isLayerPlottable2D(layerName, lInfo) {
      const up = String(layerName || "").split("|").pop().trim().toUpperCase();
      if (up === "DEFPOINTS") return false;
      if (isLayerOffOrFrozen2D(layerName, lInfo)) return false;
      if (lInfo && (lInfo.plot === false || lInfo.plottable === false)) return false;
      return true;
    }

    function resolvePrimitivePlotAppearance(p, lInfo, scalePxPerMm = camScale, opts = null) {
      const layerName = String(p?.l || lInfo?.name || "0");
      if (isLayerOffOrFrozen2D(layerName, lInfo)) {
        return { visible: false, plottable: false, stroke: "transparent", lw: 0, lwMm: 0, dashOverride: 0 };
      }
      const plottable = isLayerPlottable2D(layerName, lInfo);
      const plotOn = opts && typeof opts.plotOn === "boolean"
        ? opts.plotOn
        : (typeof plotPreviewMode2D !== "undefined" && Boolean(plotPreviewMode2D));
      if (plotOn && !plottable) {
        return { visible: false, plottable: false, stroke: "transparent", lw: 0, lwMm: 0, dashOverride: 0 };
      }

      const rawAci = p?.aci ?? lInfo?.aci_color ?? lInfo?.aci;
      const aciNum = Number.isFinite(Number(rawAci)) && Number(rawAci) !== 0 ? Math.abs(Number(rawAci)) : 7;
      const hasExplicitPrimLw = Number.isFinite(p?.lw) && Number(p.lw) >= 0;
      const hasExplicitLayerLw = Number.isFinite(lInfo?.lineweight_mm) && Number(lInfo.lineweight_mm) >= 0;
      const lwMm = hasExplicitPrimLw
        ? Number(p.lw)
        : (hasExplicitLayerLw
          ? Number(lInfo.lineweight_mm)
          : ((layerName === "OUTLINE" || layerName === "FRAME" || layerName === "BUS") ? 0.50 : 0.25));

      if (!plotOn) {
        if (!plottable) {
          return {
            visible: true,
            plottable: false,
            stroke: (typeof darkCadTheme !== "undefined" && darkCadTheme) ? "#64748b" : "#94a3b8",
            lw: 0.75,
            lwMm,
            alphaOverride: 0.48,
            dashOverride: 2
          };
        }
        const strokeNormal = (typeof darkCadTheme !== "undefined" && darkCadTheme)
          ? (lInfo?.hex_dark || "#f8fafc")
          : (lInfo?.hex_light || (layerName === "CENTER" ? "#b91c1c" : "#111827"));
        const lwNormal = (hasExplicitPrimLw && lwMm === 0)
          ? 0.75
          : ((layerName === "OUTLINE" || layerName === "FRAME" || layerName === "BUS") ? 1.45 : 0.9);
        return { visible: true, plottable: true, stroke: strokeNormal, lw: lwNormal, lwMm, dashOverride: null };
      }

      const ctbSelVal = String(opts?.ctb ?? document.getElementById("selAcceptanceCtb")?.value ?? "").toLowerCase();
      const isMonochrome = Boolean(opts?.monochrome) || ctbSelVal.includes("monochrome");
      const isGbStandard = ctbSelVal === "gb-standard.ctb" || ctbSelVal.endsWith("/gb-standard.ctb");
      const canonPlot = (typeof resolveCanonicalPlotStyle2D === "function")
        ? resolveCanonicalPlotStyle2D(p, lInfo, ctbSelVal)
        : null;
      const effLwMm = (canonPlot && (isGbStandard || Boolean(opts?.exactPdfParity)))
        ? canonPlot.lineweight_mm
        : lwMm;
      const isScreenedGray = (
        layerName === "HATCH"
        || layerName === "GRID"
        || layerName === "ARCH-WALL-FILL"
        || [8, 9, 250, 251, 252, 253, 254].includes(aciNum)
      );
      let stroke;
      if (canonPlot && (isGbStandard || Boolean(opts?.exactPdfParity))) {
        stroke = canonPlot.hex;
      } else if (isScreenedGray) {
        stroke = "#64748b";
      } else if (isMonochrome || aciNum === 7) {
        stroke = "#0f172a";
      } else {
        stroke = _PLOT_ACI_LIGHT_PALETTE_2D[aciNum] || _PLOT_ACI_LIGHT_PALETTE_2D[String(aciNum)] || lInfo?.hex_light || "#0f172a";
      }
      // Explicit 0.00 mm (Hairline) renders as crisp 0.75px hairline instead of falling back to 0.50 mm!
      let effPxPerMm = Math.max(Number(scalePxPerMm) || 1, 1e-6);
      if (!opts?.scaleIsPxPerMm) {
        const unitHint = opts?.insunits ?? opts?.units ?? opts?.scene ?? (typeof cadScene !== "undefined" ? cadScene : null);
        let unitToMm = 1.0;
        if (typeof sceneUnitToMm2D === "function") {
          unitToMm = sceneUnitToMm2D(unitHint);
        } else if (unitHint !== null && unitHint !== undefined) {
          const uObjCode = typeof unitHint === "object" ? Number(unitHint.insunits ?? unitHint.units ?? 4) : Number(unitHint);
          const fallbackMap = { 0: 1.0, 1: 25.4, 2: 304.8, 3: 1609344.0, 4: 1.0, 5: 10.0, 6: 1000.0, 7: 1000000.0, 10: 914.4, 13: 0.001, 14: 100.0 };
          if (Number.isFinite(uObjCode) && fallbackMap[uObjCode]) unitToMm = fallbackMap[uObjCode];
          else if (unitHint === "m") unitToMm = 1000.0;
          else if (unitHint === "cm") unitToMm = 10.0;
          else if (unitHint === "in" || unitHint === "inch") unitToMm = 25.4;
          else if (unitHint === "ft") unitToMm = 304.8;
        }
        effPxPerMm = effPxPerMm / Math.max(unitToMm, 1e-9);
      }
      const lw = effLwMm === 0
        ? 0.75
        : Math.max(0.50, Math.min(28.0, effLwMm * Math.max(effPxPerMm, 1e-4)));
      return {
        visible: true,
        plottable: true,
        stroke,
        lw,
        lwMm: effLwMm,
        aci: aciNum,
        dashOverride: null,
        plotRgb: canonPlot ? canonPlot.rgb : null,
        plotHex: canonPlot ? canonPlot.hex : stroke,
        plotLwMm: canonPlot ? canonPlot.lineweight_mm : effLwMm,
        dashCode: canonPlot ? canonPlot.dash_code : "solid",
        dashPattern: canonPlot ? canonPlot.dash_pattern : []
      };
    }
    if (typeof globalThis !== "undefined") {
      globalThis.resolvePrimitivePlotAppearance = resolvePrimitivePlotAppearance;
    }

    function syncLayoutSelector2D(scene) {
      const active = String(scene?.active_layout || "Model");
      if (typeof activeLayoutName2D !== "undefined") activeLayoutName2D = active;
      const sel = document.getElementById("selLayout2D");
      const tabsBar = document.getElementById("layoutTabsBar2D");
      const _esc = typeof esc === "function" ? esc : (s => String(s ?? ""));
      if (scene === lastLayoutSceneRef2D && (!tabsBar || tabsBar.dataset?.syncedLayout === String(scene?.active_layout || ""))) {
        return;
      }
      lastLayoutSceneRef2D = scene;
      const rawLayouts = Array.isArray(scene?.layouts) ? scene.layouts : [];
      const vpByLayout = new Map();
      for (const l of rawLayouts) {
        if (l && typeof l === "object" && l.name) vpByLayout.set(String(l.name), Number(l.viewport_count || 0));
      }
      const availNames = (Array.isArray(scene?.available_layouts) && scene.available_layouts.length)
        ? scene.available_layouts.map(n => String(n))
        : rawLayouts.map(l => (typeof l === "string" ? l : String(l?.name || "Model")));

      if (sel) {
        if (!scene || availNames.length <= 1) {
          sel.style.display = "none";
          sel.innerHTML = `<option value="Model">Model</option>`;
          sel.value = "Model";
        } else {
          sel.innerHTML = availNames.map(name => {
            const vpCnt = vpByLayout.get(name) ? ` (${vpByLayout.get(name)}视口)` : "";
            return `<option value="${_esc(name)}">${_esc(name)}${_esc(vpCnt)}</option>`;
          }).join("");
          sel.value = active;
          sel.style.display = "inline-block";
        }
      }
      if (tabsBar) {
        if (!scene || !availNames.length) {
          tabsBar.style.display = "none";
          tabsBar.innerHTML = "";
          if (tabsBar.dataset) tabsBar.dataset.syncedLayout = "";
        } else {
          tabsBar.style.display = "flex";
          if (tabsBar.dataset) tabsBar.dataset.syncedLayout = active;
          tabsBar.innerHTML = availNames.map(name => {
            const isAct = name === active;
            const vpCnt = vpByLayout.get(name);
            const badgeTxt = vpCnt ? ` (${vpCnt})` : "";
            return `<button type="button" class="layout-tab-btn ${isAct ? "active" : ""}" role="tab" aria-selected="${isAct}" data-action="switch-layout-tab" data-layout="${_esc(name)}">${_esc(name)}${_esc(badgeTxt)}</button>`;
          }).join("");
        }
      }
    }

    function setPlotPreviewMode2D(enabled) {
      plotPreviewMode2D = Boolean(enabled);
      const btn = document.getElementById("btnPlotPreview2D");
      if (btn) {
        btn.classList.toggle("active", plotPreviewMode2D);
        btn.setAttribute?.("aria-pressed", String(plotPreviewMode2D));
      }
      if (typeof studioWritePref === "function") studioWritePref("plotPreviewLwt", plotPreviewMode2D);
      draw2DScene();
      setAlert(
        plotPreviewMode2D
          ? "🖨️ 已开启打印预检 (LWT)：按真实物理线宽 (mm 随缩放成比例)、ACI/CTB 打印色表渲染并隐藏不打印层。"
          : "🎨 已退出打印预检，恢复常规彩色制图视图。",
        "ok"
      );
    }

    function _freezePayloadSnapshot2D(payload) {
      if (!payload || typeof payload !== "object") return null;
      try {
        const cloned = JSON.parse(JSON.stringify(payload));
        return Object.freeze(cloned);
      } catch (_) {
        return { ...payload };
      }
    }

    function openDryRunPreview2D(previewDiff, summaryText = "", onConfirm = null, payloadSnapshot = null) {
      const safeDiff = previewDiff && typeof previewDiff === "object" ? previewDiff : {
        ghost_before_primitives: [],
        preview_after_primitives: [],
        summary: { added: 0, modified: 0, deleted: 0 }
      };
      const frozenSnap = _freezePayloadSnapshot2D(payloadSnapshot);
      if (typeof dryRunPayloadSnapshot2D !== "undefined") dryRunPayloadSnapshot2D = frozenSnap;
      activeDryRunPreview2D = {
        scene: cadScene,
        diff: safeDiff,
        summaryText: String(summaryText || ""),
        snapshot: frozenSnap,
        onConfirm: typeof onConfirm === "function" ? onConfirm : null
      };
      if (typeof dryRunOverlay2D !== "undefined") dryRunOverlay2D = activeDryRunPreview2D;
      const bar = document.getElementById("dryRunPreviewBar2D");
      const sumEl = document.getElementById("dryRunSummary2D");
      const confirmBtn = document.getElementById("btnDryRunConfirm2D");
      if (confirmBtn) {
        confirmBtn.textContent = frozenSnap?.aiReview ? "确认应用 AI 方案" : "✅ 确认应用 (Enter)";
        confirmBtn.title = frozenSnap?.aiReview ? "核对预演，点击确认生成新版本" : "确认应用预演变更 (Enter)";
      }
      const sm = safeDiff.summary || {};
      const afterCnt = (safeDiff.preview_after_primitives || []).length || ((sm.added || 0) + (sm.modified || 0));
      const beforeCnt = (safeDiff.ghost_before_primitives || []).length || ((sm.deleted || 0) + (sm.modified || 0));
      if (sumEl) {
        sumEl.textContent = `${summaryText ? summaryText + " · " : ""}青虚线新几何 ${afterCnt} 项 / 红虚线原几何 ${beforeCnt} 项`;
      }
      if (bar?.style) bar.style.display = "flex";
      const vpDiffEl = document.getElementById("vpDiff");
      if (vpDiffEl?.style && vpDiffEl.style.display === "block") {
        vpDiffEl.style.display = "none";
        const vp2dEl = document.getElementById("vp2d");
        if (vp2dEl?.style) vp2dEl.style.display = "block";
      }
      draw2DScene();
    }

    function dismissDryRunPreview2D(silent = false) {
      const had = Boolean(activeDryRunPreview2D);
      activeDryRunPreview2D = null;
      if (typeof dryRunOverlay2D !== "undefined") dryRunOverlay2D = null;
      if (typeof dryRunPayloadSnapshot2D !== "undefined") dryRunPayloadSnapshot2D = null;
      const bar = document.getElementById("dryRunPreviewBar2D");
      if (bar?.style) bar.style.display = "none";
      if (had) draw2DScene();
      if (had && !silent) {
        setAlert("已取消几何影响域预演，当前图纸未发生任何修改。", "warn");
      }
    }

    function invalidateDryRunIfMutated2D(reason = "") {
      if (typeof activeDryRunPreview2D === "undefined" || !activeDryRunPreview2D) return false;
      dismissDryRunPreview2D(true);
      setAlert(
        `ℹ️ ${reason ? reason + "，" : ""}旧 Dry-Run 几何预演已自动失效；请重新点击「🔍 预演」核对后再确认应用。`,
        "warn"
      );
      return true;
    }

    async function confirmDryRunPreview2D() {
      const cur = activeDryRunPreview2D;
      if (!cur) return;
      if (cur.scene && cadScene && cur.scene !== cadScene) {
        dismissDryRunPreview2D(true);
        return;
      }
      const frozenSnap = cur.snapshot || (typeof dryRunPayloadSnapshot2D !== "undefined" ? dryRunPayloadSnapshot2D : null);
      const fn = cur.onConfirm;
      dismissDryRunPreview2D(true);
      if (typeof fn === "function") {
        await fn(frozenSnap);
      }
    }

    async function switchLayout2D(layoutName) {
      const target = String(layoutName || "Model");
      const active = getActiveVersionBinding2D();
      if (!active.dxfPath && !active.taskId) return false;
      const reqToken = nextStudioReqToken("layout");
      setAlert(`正在切换布局到「${target}」...`);
      try {
        const body = active.dxfPath
          ? { dxf_path: active.dxfPath, layout_name: target }
          : { task_id: active.taskId, artifact_name: active.artifactName || "drawing.dxf", layout_name: target };
        const r = await fetch("/api/v1/cad-scene", {
          method: "POST", headers: authHeaders(), body: JSON.stringify(body)
        });
        const scene = await readJsonSafe(r);
        if (!isStudioReqCurrent("layout", reqToken)) return false;
        if (!r.ok) {
          setAlert(`切换布局失败：${apiErrorText(scene, r.status)}`, "error");
          const sel = document.getElementById("selLayout2D");
          if (sel && cadScene?.active_layout) sel.value = cadScene.active_layout;
          return false;
        }
        if (gripEditMode2D && typeof setGripEditMode2D === "function" && target !== "Model") {
          setGripEditMode2D(false);
        }
        if (target !== "Model") {
          dismissDryRunPreview2D(true);
        }
        cadScene = scene;
        if (typeof activeLayoutName2D !== "undefined") activeLayoutName2D = String(scene?.active_layout || target);
        lastLayoutSceneRef2D = null;
        hiddenLayers.clear();
        if (typeof savedLayerIsolationSnapshot2D !== "undefined") savedLayerIsolationSnapshot2D = null;
        highlightedHandle = null;
        highlightedHandleSet = null;
        closePromptPill2D();
        syncLayoutSelector2D(scene);
        renderLayerPanel();
        fit2DCamera();
        setAlert(
          target === "Model"
            ? "✅ 已切回模型空间 (Model)，可执行点选/框选改图与夹点微调。"
            : `✅ 已切换到图纸空间布局「${target}」（共 ${scene.primitive_count || 0} 个图元；模型空间改图、红线与图钉已与纸面坐标系隔离，改图请切回 Model）。`,
          "ok"
        );
        return true;
      } catch (err) {
        if (isStudioReqCurrent("layout", reqToken)) setAlert(`切换布局失败：${apiErrorText(err)}`, "error");
        return false;
      }
    }

    function draw2DScene() {
      const cv = document.getElementById("canvas2d");
      if (!cv) return;
      const measuring = measure2D.mode;
      measure2D.syncScene(cadScene);
      for (const id of ["btnMeasure2D", "btnDistance2D", "btnAngle2D"]) {
        const el = document.getElementById(id);
        if (el) el.disabled = !cadScene;
      }
      if (typeof syncLayerIsolationButtons2D === "function") syncLayerIsolationButtons2D();
      const gripBtn = document.getElementById("btnGripEdit2D");
      if (gripBtn) {
        const canGrip = Boolean(cadScene && (!cadScene.active_layout || cadScene.active_layout === "Model"));
        gripBtn.disabled = !canGrip;
        if (!canGrip && gripEditMode2D) {
          gripEditMode2D = false;
          activeGripDrag2D = null;
          gripBtn.classList.remove("active");
          gripBtn.setAttribute?.("aria-pressed", "false");
        }
      }
      syncLayoutSelector2D(cadScene);
      if (measuring) syncMeasureUI2D();
      const ctx = cv.getContext("2d");
      const dpr = window.devicePixelRatio || 1;
      const W = cv.width / dpr, H = cv.height / dpr;
      ctx.save();
      ctx.scale(dpr, dpr);
      const plotOn = typeof plotPreviewMode2D !== "undefined" && Boolean(plotPreviewMode2D);
      const plotBtn = document.getElementById("btnPlotPreview2D");
      if (plotBtn) {
        plotBtn.classList.toggle("active", plotOn);
        plotBtn.setAttribute?.("aria-pressed", String(plotOn));
      }
      ctx.fillStyle = plotOn ? "#cbd5e1" : (darkCadTheme ? "#10283a" : "#e8eef5");
      ctx.fillRect(0, 0, W, H);

      let whiteSheetScreenRect = null;
      if (cadScene && (!darkCadTheme || plotOn)) {
        const [bx0, by0, bx1, by1] = cadScene.bounds_mm;
        const sx0 = camPanX + (bx0 - 6) * camScale;
        const sy0 = camPanY - (by1 + 6) * camScale;
        const sx1 = camPanX + (bx1 + 6) * camScale;
        const sy1 = camPanY - (by0 - 6) * camScale;
        whiteSheetScreenRect = { sx0, sy0, sx1, sy1, W, H };
        ctx.save();
        ctx.fillStyle = "#ffffff";
        ctx.shadowColor = plotOn ? "rgba(15, 23, 42, 0.22)" : "rgba(15, 23, 42, 0.10)";
        ctx.shadowBlur = plotOn ? 24 : 18;
        ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.restore();
      }
      syncClearCanvasButton2D(whiteSheetScreenRect, W, H);

      if (showCadGrid) {
        let stepMm = 10;
        while (stepMm * camScale < 28 && stepMm < 1e9) stepMm *= 2;
        while (stepMm * camScale > 90 && stepMm > 1) stepMm /= 2;
        ctx.strokeStyle = darkCadTheme ? "rgba(51,65,85,0.32)" : "rgba(203,213,225,0.55)";
        ctx.lineWidth = 0.6;
        const x0 = Math.floor((-camPanX / camScale) / stepMm) * stepMm;
        const x1 = Math.ceil(((W - camPanX) / camScale) / stepMm) * stepMm;
        const y0 = Math.floor(((camPanY - H) / camScale) / stepMm) * stepMm;
        const y1 = Math.ceil((camPanY / camScale) / stepMm) * stepMm;
        ctx.beginPath();
        for (let x = x0; x <= x1; x += stepMm) {
          const sx = camPanX + x * camScale;
          ctx.moveTo(sx, 0); ctx.lineTo(sx, H);
        }
        for (let y = y0; y <= y1; y += stepMm) {
          const sy = camPanY - y * camScale;
          ctx.moveTo(0, sy); ctx.lineTo(W, sy);
        }
        ctx.stroke();
      }

      if (!cadScene) {
        ctx.fillStyle = "#64748b";
        ctx.font = "13px 'Microsoft YaHei', sans-serif";
        ctx.fillText("交互式矢量 CAD 审图画布 — 生成图纸后可直接拉出蓝色虚线框针对局部提问或改图", Math.max(24, W / 2 - 245), H / 2);
        ctx.restore();
        return;
      }

      const lyrMap = {};
      for (const l of cadScene.layers) lyrMap[l.name] = l;

      const isPaperSpace = isPaperSpaceLayoutActive2D(cadScene);
      const diffOn = !isPaperSpace && vectorDiffActive2D && currentVectorDiff2D;
      const diffAdded = diffOn ? new Set(currentVectorDiff2D.added_handles || []) : null;
      const diffMod = diffOn ? new Set(currentVectorDiff2D.modified_handles || []) : null;

      function renderPrimPath2D(p) {
        if (p.k === "seg") {
          const [x1, y1, x2, y2] = p.d;
          ctx.beginPath();
          ctx.moveTo(camPanX + x1 * camScale, camPanY - y1 * camScale);
          ctx.lineTo(camPanX + x2 * camScale, camPanY - y2 * camScale);
          ctx.stroke();
        } else if (p.k === "circle") {
          const [cx, cy, r] = p.d;
          ctx.beginPath();
          ctx.arc(camPanX + cx * camScale, camPanY - cy * camScale, Math.max(r * camScale, 0.5), 0, Math.PI * 2);
          ctx.stroke();
        } else if (p.k === "arc") {
          const [cx, cy, r, sa, ea] = p.d;
          ctx.beginPath();
          ctx.arc(
            camPanX + cx * camScale,
            camPanY - cy * camScale,
            Math.max(r * camScale, 0.5),
            (-sa * Math.PI) / 180,
            (-ea * Math.PI) / 180,
            true
          );
          ctx.stroke();
        } else if (p.k === "poly" || p.k === "solid") {
          ctx.beginPath();
          p.pts.forEach(([x, y], i) => {
            const sx = camPanX + x * camScale, sy = camPanY - y * camScale;
            if (i === 0) ctx.moveTo(sx, sy); else ctx.lineTo(sx, sy);
          });
          if (p.c || p.k === "solid") ctx.closePath();
          if (p.k === "solid") ctx.fill(); else ctx.stroke();
        } else if (p.k === "text") {
          const pxSize = Math.max((Number(p.s) || 3.5) * camScale, 1.0);
          if (pxSize >= 3.5) {
            const fontPx = Math.min(pxSize, 52);
            const lines = String(p.t ?? "").split(/\r?\n/);
            const nLines = lines.length;
            const lineStepPx = fontPx * 1.25;
            const align = String(p.a || "").toLowerCase();
            ctx.save();
            ctx.translate(camPanX + p.x * camScale, camPanY - p.y * camScale);
            if (p.r) ctx.rotate((-Number(p.r) * Math.PI) / 180);
            ctx.font = `${fontPx}px 'Microsoft YaHei', Arial, sans-serif`;
            if (align === "r" || align === "tr" || align === "mr" || align === "br") {
              ctx.textAlign = "right";
            } else if (align === "c" || align === "tc" || align === "mc" || align === "bc") {
              ctx.textAlign = "center";
            } else {
              ctx.textAlign = "left";
            }
            if (align === "tl" || align === "tc" || align === "tr") {
              ctx.textBaseline = "top";
              for (let i = 0; i < nLines; i++) {
                ctx.fillText(lines[i], 0, i * lineStepPx);
              }
            } else if (align === "ml" || align === "mc" || align === "mr") {
              ctx.textBaseline = "middle";
              const midIdx = 0.5 * (nLines - 1);
              for (let i = 0; i < nLines; i++) {
                ctx.fillText(lines[i], 0, (i - midIdx) * lineStepPx);
              }
            } else {
              ctx.textBaseline = "alphabetic";
              for (let i = 0; i < nLines; i++) {
                ctx.fillText(lines[i], 0, -(nLines - 1 - i) * lineStepPx);
              }
            }
            ctx.restore();
          }
        }
      }

      // 1. If Red/Green Vector Diff is active (ModelSpace only), render ghost pre-edit / deleted contours in Crimson Red Dashed
      if (diffOn && Array.isArray(currentVectorDiff2D.ghost_before_primitives)) {
        ctx.save();
        ctx.globalAlpha = 0.88;
        ctx.strokeStyle = "#ef4444";
        ctx.fillStyle = "#ef4444";
        ctx.lineWidth = 2.1;
        ctx.setLineDash([6, 4]);
        for (const gp of currentVectorDiff2D.ghost_before_primitives) {
          if (hiddenLayers.has(gp.l)) continue;
          renderPrimPath2D(gp);
        }
        ctx.restore();
      }

      // 2. Render current vector scene primitives with state-grouped segment batching
      //    (avoids per-primitive ctx.save()/restore() on 100k-entity sheets while preserving z-order).
      const procOn = procOverlayActive() && procStep >= 0;
      const dryActiveForLod = !isPaperSpace && typeof activeDryRunPreview2D !== "undefined" && Boolean(activeDryRunPreview2D?.diff);
      const minLodMm = (!diffOn && !procOn && !dryActiveForLod && typeof computeSubpixelMinFeatureMm2D === "function")
        ? computeSubpixelMinFeatureMm2D(camScale, cadScene)
        : 0;
      const viewportPrimitives = sceneCandidates2D(
        (-camPanX - 3) / camScale, (camPanY - H - 3) / camScale,
        (W - camPanX + 3) / camScale, (camPanY + 3) / camScale,
        minLodMm
      );
      let activeStyleKey = "";
      let segBatchOpen = false;
      const flushSegBatch = () => {
        if (segBatchOpen) {
          ctx.stroke();
          segBatchOpen = false;
        }
      };
      const applyPrimStyle = (stroke, lw, alpha, dashCode) => {
        const key = `${stroke}|${lw}|${alpha}|${dashCode}`;
        if (key === activeStyleKey) return;
        flushSegBatch();
        activeStyleKey = key;
        ctx.globalAlpha = alpha;
        ctx.strokeStyle = stroke;
        ctx.fillStyle = stroke;
        ctx.lineWidth = lw;
        if (dashCode === 1) ctx.setLineDash([10, 4, 2, 4]);
        else if (dashCode === 2) ctx.setLineDash([6, 4]);
        else ctx.setLineDash([]);
      };

      const lwtPxPerMm = typeof sceneScalePxPerMm2D === "function"
        ? sceneScalePxPerMm2D(camScale, cadScene)
        : (camScale / Math.max(({ 1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0 })[Number(cadScene?.insunits ?? cadScene?.units ?? 4)] || 1.0, 1e-9));
      const appearanceOpts = { plotOn, scaleIsPxPerMm: true };
      const appearanceCache = new Map();
      for (const p of viewportPrimitives) {
        if (hiddenLayers.has(p.l)) continue;
        const lInfo = lyrMap[p.l];
        const appKey = `${p.l || ""}|${p.aci ?? ""}|${p.lw ?? ""}`;
        let appearance = appearanceCache.get(appKey);
        if (!appearance) {
          appearance = resolvePrimitivePlotAppearance(p, lInfo, lwtPxPerMm, appearanceOpts);
          appearanceCache.set(appKey, appearance);
        }
        if (!appearance.visible) continue;
        let procCurrent = false;
        if (procOn) {
          const si = procHandleStage.get(p.h);
          if (si === undefined || si > procStep) continue;
          procCurrent = si === procStep;
        }
        const isHi = (highlightedHandle && p.h === highlightedHandle) || (highlightedHandleSet && highlightedHandleSet.has(p.h));
        const isHover = !isHi && hoverHandle2D && p.h === hoverHandle2D;
        const isDiffGreen = diffOn && (diffAdded.has(p.h) || diffMod.has(p.h));
        const dryActive = !isPaperSpace && typeof activeDryRunPreview2D !== "undefined" && Boolean(activeDryRunPreview2D?.diff);

        let stroke = appearance.stroke;
        let lw = appearance.lw;
        let alpha = ((diffOn && !isDiffGreen) || dryActive) && !isHi && !isHover
          ? 0.28
          : (typeof appearance.alphaOverride === "number" ? appearance.alphaOverride : 1.0);
        if (isDiffGreen) {
          stroke = "#10b981";
          lw = 2.4;
        }
        if (procCurrent && !isHover && !isHi) {
          stroke = "#f97316";
          lw = Math.max(lw, 1.9);
        }
        if (isHover) {
          stroke = "#f59e0b";
          lw = 2.5;
        }
        if (isHi) {
          stroke = "#1668dc";
          lw = 2.5;
        }
        const lt = lInfo?.linetype || "CONTINUOUS";
        const dashCode = (!isHi && !isHover && !isDiffGreen)
          ? (appearance.dashOverride !== null && appearance.dashOverride !== undefined
            ? appearance.dashOverride
            : (lt.includes("CENTER") ? 1 : (lt.includes("HIDDEN") ? 2 : 0)))
          : 0;

        applyPrimStyle(stroke, lw, alpha, dashCode);
        if (p.k === "seg") {
          if (!segBatchOpen) {
            ctx.beginPath();
            segBatchOpen = true;
          }
          const [x1, y1, x2, y2] = p.d;
          ctx.moveTo(camPanX + x1 * camScale, camPanY - y1 * camScale);
          ctx.lineTo(camPanX + x2 * camScale, camPanY - y2 * camScale);
        } else {
          flushSegBatch();
          renderPrimPath2D(p);
        }
      }
      flushSegBatch();
      ctx.globalAlpha = 1.0;
      ctx.setLineDash([]);

      // 2a. Annotation Grip Edit Overlay (cyan grips + live drag collision preview)
      if (!isPaperSpace && gripEditMode2D && typeof StudioCadTools2D !== "undefined" && StudioCadTools2D.collectAnnotationGrips2D) {
        currentGrips2D = StudioCadTools2D.collectAnnotationGrips2D(cadScene, hiddenLayers);
        StudioCadTools2D.drawGripsOverlay2D(ctx, currentGrips2D, activeGripDrag2D, camPanX, camPanY, camScale);
      } else {
        currentGrips2D = [];
      }

      // 2a2. Alt+drag linear/aligned dimension live guide preview
      const dimPrev = !isPaperSpace && typeof globalThis !== "undefined" ? globalThis._dimDragPreview2D : null;
      if (dimPrev) {
        const ox = camPanX + dimPrev.origWx * camScale, oy = camPanY - dimPrev.origWy * camScale;
        const cx = camPanX + dimPrev.curWx * camScale, cy = camPanY - dimPrev.curWy * camScale;
        ctx.save();
        ctx.strokeStyle = "#06b6d4";
        ctx.lineWidth = 1.8;
        ctx.setLineDash([5, 3]);
        ctx.beginPath();
        ctx.moveTo(ox, oy); ctx.lineTo(cx, cy);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.beginPath();
        ctx.moveTo(cx - 8, cy); ctx.lineTo(cx + 8, cy);
        ctx.moveTo(cx, cy - 8); ctx.lineTo(cx, cy + 8);
        ctx.stroke();
        ctx.fillStyle = "#06b6d4";
        ctx.beginPath();
        ctx.arc(cx, cy, 3.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }

      // 2b. Drafting process overlay: current stage box + pinned check markers
      if (!isPaperSpace && typeof drawProcessOverlay2D === "function") drawProcessOverlay2D(ctx);
      if (typeof holeScope !== "undefined" && holeScope && (holeScope.scene !== cadScene || isPaperSpace)) {
        if (typeof dismissHoleScope === "function") dismissHoleScope();
      }
      if (!isPaperSpace && typeof holeScope !== "undefined" && holeScope) {
        ctx.save();
        ctx.setLineDash([5, 3]);
        ctx.strokeStyle = "#ef5449";
        ctx.lineWidth = 2;
        for (const p of holeScope.holes) {
          if (!holeScope.selected.has(p.h)) continue;
          ctx.beginPath();
          ctx.arc(camPanX + p.d[0]*camScale, camPanY - p.d[1]*camScale, holeScope.diameter*camScale/2, 0, 2*Math.PI);
          ctx.stroke();
        }
        ctx.restore();
      }

      // 2c. Visual Dry-Run Impact Overlay (ModelSpace only)
      if (!isPaperSpace && typeof activeDryRunPreview2D !== "undefined" && activeDryRunPreview2D) {
        if (activeDryRunPreview2D.scene && activeDryRunPreview2D.scene !== cadScene) {
          dismissDryRunPreview2D(true);
        } else if (activeDryRunPreview2D.diff) {
          const drDiff = activeDryRunPreview2D.diff;
          if (Array.isArray(drDiff.impact_bounds_mm) && drDiff.impact_bounds_mm.length === 4) {
            const [ix0, iy0, ix1, iy1] = drDiff.impact_bounds_mm;
            const sx0 = camPanX + (ix0 - 2.5) * camScale, sy1 = camPanY - (iy0 - 2.5) * camScale;
            const sx1 = camPanX + (ix1 + 2.5) * camScale, sy0 = camPanY - (iy1 + 2.5) * camScale;
            ctx.save();
            ctx.fillStyle = "rgba(6, 182, 212, 0.06)";
            ctx.strokeStyle = "rgba(6, 182, 212, 0.55)";
            ctx.lineWidth = 1.4;
            ctx.setLineDash([4, 4]);
            ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
            ctx.strokeRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
            ctx.restore();
          }
          if (Array.isArray(drDiff.ghost_before_primitives) && drDiff.ghost_before_primitives.length) {
            ctx.save();
            ctx.globalAlpha = 0.92;
            ctx.strokeStyle = "#ef4444";
            ctx.fillStyle = "#ef4444";
            ctx.lineWidth = 2.2;
            ctx.setLineDash([6, 4]);
            for (const gp of drDiff.ghost_before_primitives) {
              if (hiddenLayers.has(gp.l)) continue;
              renderPrimPath2D(gp);
            }
            ctx.restore();
          }
          if (Array.isArray(drDiff.preview_after_primitives) && drDiff.preview_after_primitives.length) {
            ctx.save();
            ctx.globalAlpha = 0.96;
            ctx.strokeStyle = "#06b6d4";
            ctx.fillStyle = "#10b981";
            ctx.lineWidth = 2.6;
            ctx.setLineDash([7, 3]);
            for (const ap of drDiff.preview_after_primitives) {
              if (hiddenLayers.has(ap.l)) continue;
              renderPrimPath2D(ap);
            }
            ctx.restore();
          }
        }
      }

      // 2d. Active Redline Closeout Card Focus Region Overlay (ModelSpace only — never misplot onto PaperSpace mm!)
      if (!isPaperSpace && typeof activeRedlineBox2D !== "undefined" && Array.isArray(activeRedlineBox2D) && activeRedlineBox2D.length === 4) {
        const [rx0, ry0, rx1, ry1] = activeRedlineBox2D;
        const sx0 = camPanX + rx0 * camScale, sy1 = camPanY - ry0 * camScale;
        const sx1 = camPanX + rx1 * camScale, sy0 = camPanY - ry1 * camScale;
        ctx.save();
        ctx.fillStyle = "rgba(244, 63, 94, 0.08)";
        ctx.strokeStyle = "#f43f5e";
        ctx.lineWidth = 2.0;
        ctx.setLineDash([6, 3]);
        ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.strokeRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.setLineDash([]);
        const rlTag = typeof activeRedlineCardId2D === "string" && activeRedlineCardId2D ? activeRedlineCardId2D : "RL";
        ctx.font = "bold 11px 'Microsoft YaHei', sans-serif";
        const tw = ctx.measureText(rlTag).width + 10;
        ctx.fillStyle = "#e11d48";
        ctx.fillRect(sx0, Math.max(4, sy0 - 20), tw, 18);
        ctx.fillStyle = "#ffffff";
        ctx.textBaseline = "middle";
        ctx.fillText(rlTag, sx0 + 5, Math.max(13, sy0 - 11));
        ctx.restore();
      }

      // 3. Diff Legend Banner on Canvas
      if (diffOn && currentVectorDiff2D.summary) {
        const sm = currentVectorDiff2D.summary;
        const banner = `🔴 旧轮廓/已删: ${sm.deleted + sm.modified}   🟢 新特征/已改: ${sm.added + sm.modified}   ⚪ 未动图元: ${sm.untouched}`;
        ctx.save();
        ctx.font = "bold 12px 'Microsoft YaHei', sans-serif";
        const bw = ctx.measureText(banner).width + 24;
        ctx.fillStyle = "rgba(15, 23, 42, 0.86)";
        ctx.fillRect(W - bw - 14, 12, bw, 28);
        ctx.fillStyle = "#f8fafc";
        ctx.textBaseline = "middle";
        ctx.fillText(banner, W - bw - 2, 26);
        ctx.restore();
      }

      // 4. Legacy Audit Issue Markers & Saved ModelSpace Region Pins (ModelSpace only)
      if (!isPaperSpace) {
        for (let i = 0; i < legacyAuditIssues2D.length; i++) {
          const iss = legacyAuditIssues2D[i];
          if (!iss.location_box) continue;
          const [lx0, ly0, lx1, ly1] = iss.location_box;
          const sx0 = camPanX + lx0 * camScale, sy1 = camPanY - ly0 * camScale;
          const sx1 = camPanX + lx1 * camScale, sy0 = camPanY - ly1 * camScale;
          const isErr = iss.severity === "error";
          const col = isErr ? "#ef4444" : "#f59e0b";
          ctx.save();
          ctx.strokeStyle = col;
          ctx.fillStyle = isErr ? "rgba(239,68,68,0.09)" : "rgba(245,158,11,0.09)";
          ctx.lineWidth = 1.6;
          ctx.setLineDash([4, 3]);
          ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
          ctx.strokeRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
          ctx.setLineDash([]);
          ctx.fillStyle = col;
          ctx.beginPath();
          ctx.arc(sx1 + 9, sy0 - 9, 10.5, 0, Math.PI * 2);
          ctx.fill();
          ctx.fillStyle = "#fff";
          ctx.font = "bold 10.5px sans-serif";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillText("!" + (i + 1), sx1 + 9, sy0 - 8.5);
          ctx.restore();
        }

        for (const pin of savedRegionPins2D) {
          const sx0 = camPanX + pin.wx0 * camScale, sy1 = camPanY - pin.wy0 * camScale;
          const sx1 = camPanX + pin.wx1 * camScale, sy0 = camPanY - pin.wy1 * camScale;
          ctx.save();
          ctx.fillStyle = "rgba(22, 104, 220, 0.05)";
          ctx.strokeStyle = "rgba(22, 104, 220, 0.55)";
          ctx.lineWidth = 1.4;
          ctx.setLineDash([5, 4]);
          ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
          ctx.strokeRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
          ctx.restore();
          drawBlueSpeechBadge2D(ctx, sx1, sy0, pin.idx);
        }
      }

      // Active CAD Marquee Box: Left→Right Blue Solid Window vs Right→Left Green Dashed Crossing
      if (typeof activeMarquee2D !== "undefined" && activeMarquee2D) {
        const sx0 = camPanX + activeMarquee2D.wx0 * camScale, sy1 = camPanY - activeMarquee2D.wy0 * camScale;
        const sx1 = camPanX + activeMarquee2D.wx1 * camScale, sy0 = camPanY - activeMarquee2D.wy1 * camScale;
        const rw = sx1 - sx0, rh = sy1 - sy0;
        const isCrossing = activeMarquee2D.mode === "crossing";
        ctx.save();
        if (isCrossing) {
          ctx.fillStyle = "rgba(16, 185, 129, 0.12)";
          ctx.fillRect(sx0, sy0, rw, rh);
          ctx.strokeStyle = "#10b981";
          ctx.lineWidth = 2.0;
          ctx.setLineDash([6, 4]);
          ctx.strokeRect(sx0, sy0, rw, rh);
        } else {
          ctx.fillStyle = "rgba(22, 104, 220, 0.10)";
          ctx.fillRect(sx0, sy0, rw, rh);
          ctx.strokeStyle = "#1668dc";
          ctx.lineWidth = 2.0;
          ctx.setLineDash([]);
          ctx.strokeRect(sx0, sy0, rw, rh);
        }
        ctx.restore();
        if (!isSelectingBox2D && Math.abs(rw) > 8 && Math.abs(rh) > 8) {
          drawBlueSpeechBadge2D(ctx, sx1, sy0, "");
        }
      }

      if (measuring && typeof drawMeasureCanvasOverlay2D === "function") {
        drawMeasureCanvasOverlay2D(ctx, W, H);
      }

      ctx.restore();
      if (typeof syncPromptPill2DPos === "function") syncPromptPill2DPos();
      const baseScale = (typeof fitCamScale2D === "number" && fitCamScale2D > 0) ? fitCamScale2D : 2.0;
      const zoomPct = Math.max(1, Math.round((camScale / baseScale) * 100));
      const layoutTag = cadScene.active_layout && cadScene.active_layout !== "Model" ? ` · 布局: ${cadScene.active_layout}` : "";
      document.getElementById("sceneStats").textContent = `图元: ${cadScene.primitive_count}${cadScene.preview_truncated ? "（超过预览上限，仅显示部分图元）" : ""}${layoutTag} · 批注: ${savedRegionPins2D.length} · 缩放: ${zoomPct}%`;
    }

    function syncClearCanvasButton2D(whiteRect = null, viewW = 0, viewH = 0) {
      const btn = document.getElementById("btnClearCanvas2D");
      if (!btn) return;
      const hasLoaded = Boolean(cadScene || revState?.dxfPath || lastTaskData);
      if (!hasLoaded) {
        btn.style.display = "none";
        return;
      }
      btn.style.display = "inline-flex";
      btn.classList.toggle("dark-mode", Boolean(darkCadTheme));
      if (whiteRect && viewW > 60 && viewH > 60 && whiteRect.sx1 > 44 && whiteRect.sy1 > 44 && whiteRect.sx0 < viewW - 44 && whiteRect.sy0 < viewH - 44) {
        const leftPx = Math.max(12, Math.min(viewW - 40, whiteRect.sx1 - 38));
        const topPx = Math.max(8, Math.min(viewH - 40, whiteRect.sy0 + 8));
        btn.style.left = leftPx + "px";
        btn.style.right = "auto";
        btn.style.top = topPx + "px";
      } else {
        btn.style.left = "auto";
        btn.style.right = "12px";
        btn.style.top = "10px";
      }
    }

    function clearCurrentDrawingStudio(ev) {
      if (ev) {
        ev.preventDefault();
        ev.stopPropagation();
      }
      cadScene = null;
      mesh3d = null;
      lastTaskData = null;
      lastNlDiffPair = null;
      pendingDwgUploadFile = null;
      revState = {
        dxfPath: null,
        latestRevisedDxfPath: null,
        originalDwgPath: null,
        originalFilename: null,
        sourceFormat: null,
        dwgVersion: null,
        conversionDriver: null,
        taskId: null,
        sha256: null,
        units: "mm",
        entities: [],
        boxSelectedHandles: [],
        selectedEntity: null
      };
      versionStack2D = [];
      versionCursor2D = -1;
      currentVectorDiff2D = null;
      vectorDiffActive2D = false;
      legacyAuditIssues2D = [];
      currentAcceptance2D = null;
      if (typeof nextStudioReqToken === "function") {
        nextStudioReqToken("acceptance");
        nextStudioReqToken("diff");
        nextStudioReqToken("grip");
        nextStudioReqToken("redline-closeout");
        nextStudioReqToken("redline-rerun");
      }
      savedRegionPins2D = [];
      activeMarquee2D = null;
      editingPinIndex2D = null;
      highlightedHandle = null;
      highlightedHandleSet = null;
      hoverHandle2D = null;
      if (typeof activeGripDrag2D !== "undefined") activeGripDrag2D = null;
      dismissDryRunPreview2D(true);
      resetRedlineCloseoutState2D();
      if (typeof savedLayerIsolationSnapshot2D !== "undefined") savedLayerIsolationSnapshot2D = null;
      if (typeof userShownOffLayers2D !== "undefined" && userShownOffLayers2D instanceof Set) userShownOffLayers2D.clear();
      hiddenLayers.clear();

      const fileInp = document.getElementById("hiddenFileInput");
      if (fileInp) fileInp.value = "";
      if (typeof measure2D !== "undefined" && measure2D.mode && typeof setMeasureMode2D === "function") setMeasureMode2D(null);
      if (typeof gripEditMode2D !== "undefined" && gripEditMode2D && typeof setGripEditMode2D === "function") setGripEditMode2D(false);
      lastLayoutSceneRef2D = null;
      syncLayoutSelector2D(null);
      syncLayerIsolationButtons2D();
      dismissHoleScope();
      clearProcess();
      closePromptPill2D();
      renderPinChipsBar2D();
      syncVersionButtons2D();
      renderLayerPanel();

      for (const hideId of ["btnClearCanvas2D", "btnLegacyClean2D", "btnQuickDiff2D", "btnSendToRevise", "activeFileBadge2D", "activeAcceptanceBadge2D", "btnDownloadActiveDxf2D", "acceptancePanel2D", "layerPanel", "versionHistoryPanel2D", "dryRunPreviewBar2D", "measureCard2D", "layoutTabsBar2D", "vp3d", "vpDiff", "vpEnvSample"]) {
        const el = document.getElementById(hideId);
        if (el) el.style.display = "none";
      }
      if (typeof syncActiveDrawingContext2D === "function") syncActiveDrawingContext2D();
      if (typeof syncActionFooterForMode2D === "function") syncActionFooterForMode2D();
      const vp2d = document.getElementById("vp2d");
      if (vp2d) vp2d.style.display = "block";
      const stage = document.getElementById("stage");
      if (stage) stage.classList.remove("split");

      const badges = document.getElementById("auditBadges");
      if (badges) {
        badges.innerHTML = `<span class="badge">就绪 — 选择左侧参数点击“立即生成”，或点击/拖拽导入本地 .dxf / .dwg 图纸</span>`;
      }
      const bar = document.getElementById("artifactBar");
      if (bar) {
        bar.innerHTML = `<span style="font-size:11.5px;color:var(--muted);">工程产物下载区：生成后在此一键下载 .dxf / .dwg / .svg / .png / .pdf / .glb / .stl</span>`;
      }
      const stats = document.getElementById("sceneStats");
      if (stats) stats.textContent = "图元: 0 · 缩放: 100%";
      if (activeTab === "revise") renderReviseSidebar();
      draw2DScene();
      setAlert("已关闭并清除当前图纸，可重新上传或生成新图纸。", "ok");
    }

    function selectablePrimitive2D(p) {
      if (!p.h || p.l === "FRAME" || p.vp_border || hiddenLayers.has(p.l)) return false;
      if (Array.isArray(cadScene?.layers)) {
        const lInfo = cadScene.layers.find(lyr => lyr && lyr.name === p.l);
        if (lInfo && isLayerOffOrFrozen2D(p.l, lInfo)) return false;
      }
      return (!procOverlayActive() || procStep < 0 || procHandleStage.get(p.h) <= procStep);
    }

    function estimateTextLineWidth2D(str, h) {
      let units = 0;
      const s = String(str ?? "");
      for (let i = 0; i < s.length; i++) {
        units += s.charCodeAt(i) > 0x2e7f ? 0.98 : 0.62;
      }
      return Math.max(h * 0.62, units * h);
    }

    function computeTextBoxGeometry2D(p) {
      const h = Math.max(Number(p?.s) || 0, 1e-4);
      const lines = String(p?.t ?? "").split(/\r?\n/);
      const nLines = Math.max(1, lines.length);
      let tw = h * 0.62;
      for (const ln of lines) {
        const w = estimateTextLineWidth2D(ln, h);
        if (w > tw) tw = w;
      }
      const totalH = h + (nLines - 1) * h * 1.25;
      const align = String(p?.a || "").toLowerCase();
      let lx0, lx1;
      if (align === "r" || align === "tr" || align === "mr" || align === "br") {
        lx0 = -tw;
        lx1 = 0;
      } else if (align === "c" || align === "tc" || align === "mc" || align === "bc") {
        lx0 = -tw * 0.5;
        lx1 = tw * 0.5;
      } else {
        lx0 = 0;
        lx1 = tw;
      }
      let ly0, ly1;
      if (align === "tl" || align === "tc" || align === "tr") {
        ly0 = -totalH;
        ly1 = 0;
      } else if (align === "ml" || align === "mc" || align === "mr") {
        ly0 = -totalH * 0.5;
        ly1 = totalH * 0.5;
      } else {
        ly0 = 0;
        ly1 = totalH;
      }
      const rotDeg = Number(p?.r) || 0;
      const rad = (rotDeg * Math.PI) / 180;
      const cosA = Math.cos(rad);
      const sinA = Math.sin(rad);
      const px = Number(p?.x) || 0;
      const py = Number(p?.y) || 0;
      const corners = [
        [px + lx0 * cosA - ly0 * sinA, py + lx0 * sinA + ly0 * cosA],
        [px + lx1 * cosA - ly0 * sinA, py + lx1 * sinA + ly0 * cosA],
        [px + lx1 * cosA - ly1 * sinA, py + lx1 * sinA + ly1 * cosA],
        [px + lx0 * cosA - ly1 * sinA, py + lx0 * sinA + ly1 * cosA]
      ];
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (const [cx, cy] of corners) {
        if (cx < x0) x0 = cx;
        if (cx > x1) x1 = cx;
        if (cy < y0) y0 = cy;
        if (cy > y1) y1 = cy;
      }
      return { lx0, ly0, lx1, ly1, cosA, sinA, corners, aabb: [x0, y0, x1, y1] };
    }
    if (typeof globalThis !== "undefined") {
      globalThis.computeTextBoxGeometry2D = computeTextBoxGeometry2D;
    }

    function primitiveBounds2D(p) {
      if (p.k === "seg") {
        const [x1, y1, x2, y2] = p.d;
        return [Math.min(x1, x2), Math.min(y1, y2), Math.max(x1, x2), Math.max(y1, y2)];
      }
      if (p.k === "circle") {
        const [cx, cy, r] = p.d;
        return [cx - r, cy - r, cx + r, cy + r];
      }
      if (p.k === "arc") {
        const [cx, cy, r, sa, ea] = p.d;
        const sweep = ((ea - sa) % 360 + 360) % 360 || (Math.abs(ea - sa) >= 359.999 ? 360 : 0);
        if (sweep >= 359.999) return [cx - r, cy - r, cx + r, cy + r];
        const sRad = (sa * Math.PI) / 180, eRad = (ea * Math.PI) / 180;
        let x0 = Math.min(cx + r * Math.cos(sRad), cx + r * Math.cos(eRad));
        let x1 = Math.max(cx + r * Math.cos(sRad), cx + r * Math.cos(eRad));
        let y0 = Math.min(cy + r * Math.sin(sRad), cy + r * Math.sin(eRad));
        let y1 = Math.max(cy + r * Math.sin(sRad), cy + r * Math.sin(eRad));
        for (const [deg, dx, dy] of [[0, 1, 0], [90, 0, 1], [180, -1, 0], [270, 0, -1]]) {
          const rel = ((deg - sa) % 360 + 360) % 360;
          if (rel <= sweep + 1e-6) {
            const px = cx + r * dx, py = cy + r * dy;
            if (px < x0) x0 = px;
            if (px > x1) x1 = px;
            if (py < y0) y0 = py;
            if (py > y1) y1 = py;
          }
        }
        return [x0, y0, x1, y1];
      }
      if ((p.k === "poly" || p.k === "solid") && Array.isArray(p.pts) && p.pts.length) {
        let x0 = 1e18, y0 = 1e18, x1 = -1e18, y1 = -1e18;
        for (const [x, y] of p.pts) {
          if (x < x0) x0 = x;
          if (x > x1) x1 = x;
          if (y < y0) y0 = y;
          if (y > y1) y1 = y;
        }
        return x0 <= x1 ? [x0, y0, x1, y1] : null;
      }
      if (p.k === "text") {
        return computeTextBoxGeometry2D(p).aabb;
      }
      return null;
    }
    if (typeof globalThis !== "undefined") {
      globalThis.primitiveBounds2D = primitiveBounds2D;
    }

    const _marqueeBoundsCache2D = new WeakMap();
    function getMarqueeEntityBounds2D() {
      const prims = cadScene.primitives;
      const hiddenKey = typeof hiddenLayers !== "undefined" ? JSON.stringify(Array.from(hiddenLayers).sort()) : "[]";
      const procKey = (typeof procOverlayActive === "function" && procOverlayActive()) ? procStep : -1;
      const filterKey = `${prims.length}|${hiddenKey}|${procKey}`;
      const cached = _marqueeBoundsCache2D.get(prims);
      if (cached && cached.key === filterKey) return cached.entries;
      const entBounds = new Map();
      for (const p of prims) {
        if (!selectablePrimitive2D(p)) continue;
        const pb = primitiveBounds2D(p);
        if (!pb) continue;
        const key = p.mc !== undefined ? `${p.h}\0${p.mc}` : p.h;
        const cur = entBounds.get(key);
        if (!cur) {
          entBounds.set(key, { h: p.h, b: [pb[0], pb[1], pb[2], pb[3]] });
        } else {
          if (pb[0] < cur.b[0]) cur.b[0] = pb[0];
          if (pb[1] < cur.b[1]) cur.b[1] = pb[1];
          if (pb[2] > cur.b[2]) cur.b[2] = pb[2];
          if (pb[3] > cur.b[3]) cur.b[3] = pb[3];
        }
      }
      const entries = Array.from(entBounds.values());
      _marqueeBoundsCache2D.set(prims, { key: filterKey, entries });
      return entries;
    }

    function _segCross2D(ax, ay, bx, by, cx, cy, dx, dy) {
      const orient = (px, py, qx, qy, rx, ry) => (qx - px) * (ry - py) - (qy - py) * (rx - px);
      const onSeg = (px, py, qx, qy, rx, ry) =>
        qx >= Math.min(px, rx) - 1e-6 && qx <= Math.max(px, rx) + 1e-6 &&
        qy >= Math.min(py, ry) - 1e-6 && qy <= Math.max(py, ry) + 1e-6;
      const o1 = orient(ax, ay, bx, by, cx, cy);
      const o2 = orient(ax, ay, bx, by, dx, dy);
      const o3 = orient(cx, cy, dx, dy, ax, ay);
      const o4 = orient(cx, cy, dx, dy, bx, by);
      if (((o1 > 0 && o2 < 0) || (o1 < 0 && o2 > 0)) && ((o3 > 0 && o4 < 0) || (o3 < 0 && o4 > 0))) return true;
      if (Math.abs(o1) <= 1e-9 && onSeg(ax, ay, cx, cy, bx, by)) return true;
      if (Math.abs(o2) <= 1e-9 && onSeg(ax, ay, dx, dy, bx, by)) return true;
      if (Math.abs(o3) <= 1e-9 && onSeg(cx, cy, ax, ay, dx, dy)) return true;
      if (Math.abs(o4) <= 1e-9 && onSeg(cx, cy, bx, by, dx, dy)) return true;
      return false;
    }

    function segIntersectsOrInsideBox2D(x1, y1, x2, y2, bx0, by0, bx1, by1, eps = 1e-3) {
      const rx0 = bx0 - eps, ry0 = by0 - eps, rx1 = bx1 + eps, ry1 = by1 + eps;
      if (Math.max(x1, x2) < rx0 || Math.min(x1, x2) > rx1 || Math.max(y1, y2) < ry0 || Math.min(y1, y2) > ry1) return false;
      if ((x1 >= rx0 && x1 <= rx1 && y1 >= ry0 && y1 <= ry1) || (x2 >= rx0 && x2 <= rx1 && y2 >= ry0 && y2 <= ry1)) return true;
      return (
        _segCross2D(x1, y1, x2, y2, rx0, ry0, rx1, ry0) ||
        _segCross2D(x1, y1, x2, y2, rx1, ry0, rx1, ry1) ||
        _segCross2D(x1, y1, x2, y2, rx1, ry1, rx0, ry1) ||
        _segCross2D(x1, y1, x2, y2, rx0, ry1, rx0, ry0)
      );
    }

    function primitiveIntersectsOrInsideBox2D(p, bx0, by0, bx1, by1) {
      const eps = 1e-3;
      const pb = primitiveBounds2D(p);
      if (!pb) return false;
      if (pb[2] < bx0 - eps || pb[0] > bx1 + eps || pb[3] < by0 - eps || pb[1] > by1 + eps) return false;
      if (pb[0] >= bx0 - eps && pb[2] <= bx1 + eps && pb[1] >= by0 - eps && pb[3] <= by1 + eps) return true;
      if (p.k === "seg") {
        return segIntersectsOrInsideBox2D(p.d[0], p.d[1], p.d[2], p.d[3], bx0, by0, bx1, by1, eps);
      }
      if (p.k === "circle") {
        const [cx, cy, r] = p.d;
        const nx = Math.max(bx0, Math.min(cx, bx1));
        const ny = Math.max(by0, Math.min(cy, by1));
        if (Math.hypot(cx - nx, cy - ny) > r + eps) return false;
        const maxCorner = Math.max(
          Math.hypot(cx - bx0, cy - by0),
          Math.hypot(cx - bx1, cy - by0),
          Math.hypot(cx - bx1, cy - by1),
          Math.hypot(cx - bx0, cy - by1)
        );
        return maxCorner >= r - eps;
      }
      if (p.k === "arc") {
        const [cx, cy, r, sa, ea] = p.d;
        let sweep = ((ea - sa) % 360 + 360) % 360;
        if (sweep === 0 && Math.abs(ea - sa) >= 359.999) sweep = 360;
        const steps = Math.max(8, Math.min(72, Math.ceil(sweep / 5)));
        let prevX = cx + r * Math.cos((sa * Math.PI) / 180);
        let prevY = cy + r * Math.sin((sa * Math.PI) / 180);
        for (let i = 1; i <= steps; i++) {
          const rad = ((sa + (sweep * i) / steps) * Math.PI) / 180;
          const curX = cx + r * Math.cos(rad);
          const curY = cy + r * Math.sin(rad);
          if (segIntersectsOrInsideBox2D(prevX, prevY, curX, curY, bx0, by0, bx1, by1, eps)) return true;
          prevX = curX;
          prevY = curY;
        }
        return false;
      }
      if ((p.k === "poly" || p.k === "solid") && Array.isArray(p.pts) && p.pts.length >= 2) {
        const cnt = (p.c || p.k === "solid") ? p.pts.length : p.pts.length - 1;
        for (let i = 0; i < cnt; i++) {
          const [x1, y1] = p.pts[i];
          const [x2, y2] = p.pts[(i + 1) % p.pts.length];
          if (segIntersectsOrInsideBox2D(x1, y1, x2, y2, bx0, by0, bx1, by1, eps)) return true;
        }
        return false;
      }
      if (p.k === "text") {
        const geom = computeTextBoxGeometry2D(p);
        const corners = geom.corners;
        for (let i = 0; i < 4; i++) {
          const [x1, y1] = corners[i];
          const [x2, y2] = corners[(i + 1) % 4];
          if (segIntersectsOrInsideBox2D(x1, y1, x2, y2, bx0, by0, bx1, by1, eps)) return true;
        }
        const dx = 0.5 * (bx0 + bx1) - (Number(p.x) || 0);
        const dy = 0.5 * (by0 + by1) - (Number(p.y) || 0);
        const lx = dx * geom.cosA + dy * geom.sinA;
        const ly = -dx * geom.sinA + dy * geom.cosA;
        return lx >= geom.lx0 - eps && lx <= geom.lx1 + eps && ly >= geom.ly0 - eps && ly <= geom.ly1 + eps;
      }
      return false;
    }

    function hitTestCrossing2D(wx0, wy0, wx1, wy1) {
      if (!cadScene || !Array.isArray(cadScene.primitives)) return [];
      const bx0 = Math.min(wx0, wx1), by0 = Math.min(wy0, wy1);
      const bx1 = Math.max(wx0, wx1), by1 = Math.max(wy0, wy1);
      const eps = 1e-3;
      const candidates = sceneCandidates2D(bx0 - eps, by0 - eps, bx1 + eps, by1 + eps);
      const handles = [];
      const seen = new Set();
      for (const p of candidates) {
        if (!selectablePrimitive2D(p)) continue;
        if (seen.has(p.h)) continue;
        if (primitiveIntersectsOrInsideBox2D(p, bx0, by0, bx1, by1)) {
          seen.add(p.h);
          handles.push(p.h);
        }
      }
      return handles;
    }

    function mergeShiftSelection2D(baseHandles, deltaHandles) {
      if (!Array.isArray(baseHandles)) return Array.isArray(deltaHandles) ? [...deltaHandles] : [];
      const delta = Array.isArray(deltaHandles) ? deltaHandles.filter(Boolean) : [];
      if (!delta.length) return [...baseHandles];
      const baseSet = new Set(baseHandles);
      const allAlreadySelected = delta.every(h => baseSet.has(h));
      if (allAlreadySelected) {
        const removeSet = new Set(delta);
        return baseHandles.filter(h => !removeSet.has(h));
      }
      const out = [...baseHandles];
      for (const h of delta) {
        if (!baseSet.has(h)) {
          baseSet.add(h);
          out.push(h);
        }
      }
      return out;
    }

    function hitTestMarquee2D(wx0, wy0, wx1, wy1, mode = "window") {
      if (!cadScene || !Array.isArray(cadScene.primitives)) return [];
      if (mode === "crossing") {
        return hitTestCrossing2D(wx0, wy0, wx1, wy1);
      }
      const bx0 = Math.min(wx0, wx1), by0 = Math.min(wy0, wy1);
      const bx1 = Math.max(wx0, wx1), by1 = Math.max(wy0, wy1);
      const eps = 1e-3;
      // Aggregate full entity bounds by DXF handle (and MINSERT array cell `p.mc` when present)
      // so large HATCH/LEADER/INSERT/LINE entities extending outside the selection window are
      // NEVER partially pulled in, while individual cells of an array INSERT remain selectable.
      const entries = getMarqueeEntityBounds2D();
      const handles = [];
      const seen = new Set();
      for (const { h, b: eb } of entries) {
        if (eb[0] >= bx0 - eps && eb[2] <= bx1 + eps && eb[1] >= by0 - eps && eb[3] <= by1 + eps) {
          if (!seen.has(h)) {
            seen.add(h);
            handles.push(h);
          }
        }
      }
      return handles;
    }

    function distToSeg2D(px, py, x1, y1, x2, y2) {
      const dx = x2 - x1, dy = y2 - y1;
      const l2 = dx * dx + dy * dy;
      if (l2 <= 1e-12) return Math.hypot(px - x1, py - y1);
      const t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / l2));
      return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
    }

    function hitTestPoint2D(wx, wy, tolMm) {
      if (!cadScene) return null;
      let bestHandle = null;
      let bestDist = tolMm;
      for (const p of sceneCandidates2D(wx-tolMm, wy-tolMm, wx+tolMm, wy+tolMm)) {
        if (!selectablePrimitive2D(p)) continue;
        let d = 1e9;
        if (p.k === "seg") {
          d = distToSeg2D(wx, wy, p.d[0], p.d[1], p.d[2], p.d[3]);
        } else if (p.k === "circle") {
          d = Math.abs(Math.hypot(wx - p.d[0], wy - p.d[1]) - p.d[2]);
        } else if (p.k === "arc") {
          const [cx, cy, r, sa, ea] = p.d;
          const ang = ((Math.atan2(wy - cy, wx - cx) * 180) / Math.PI + 360) % 360;
          let sweep = (ea - sa + 360) % 360;
          if (sweep === 0 && ea !== sa) sweep = 360; // full-circle arc (e.g. 0 -> 360)
          const rel = (ang - sa + 360) % 360;
          if (rel <= sweep + 2.0) d = Math.abs(Math.hypot(wx - cx, wy - cy) - r);
        } else if (p.k === "poly" || p.k === "solid") {
          const cnt = (p.c || p.k === "solid") ? p.pts.length : p.pts.length - 1;
          for (let i = 0; i < cnt; i++) {
            const [x1, y1] = p.pts[i], [x2, y2] = p.pts[(i + 1) % p.pts.length];
            d = Math.min(d, distToSeg2D(wx, wy, x1, y1, x2, y2));
          }
        } else if (p.k === "text") {
          const geom = computeTextBoxGeometry2D(p);
          const dx = wx - (Number(p.x) || 0);
          const dy = wy - (Number(p.y) || 0);
          const lx = dx * geom.cosA + dy * geom.sinA;
          const ly = -dx * geom.sinA + dy * geom.cosA;
          const outDx = lx < geom.lx0 ? geom.lx0 - lx : (lx > geom.lx1 ? lx - geom.lx1 : 0);
          const outDy = ly < geom.ly0 ? geom.ly0 - ly : (ly > geom.ly1 ? ly - geom.ly1 : 0);
          const boxDist = Math.hypot(outDx, outDy);
          if (boxDist <= tolMm * 0.4) {
            d = Math.max(0.05, boxDist);
          }
        }
        if (d < bestDist) {
          bestDist = d;
          bestHandle = p.h;
        }
      }
      return bestHandle;
    }

    function computeHandlesBounds2D(handles, nearPt) {
      if (!cadScene || !handles?.length) return null;
      const hset = new Set(handles);
      let restrictMc = null;
      if (handles.length === 1 && nearPt && Number.isFinite(nearPt.x) && Number.isFinite(nearPt.y)) {
        const cellBounds = new Map();
        for (const p of cadScene.primitives) {
          if (p.h !== handles[0] || p.mc === undefined) continue;
          const pb = primitiveBounds2D(p);
          if (!pb) continue;
          const cur = cellBounds.get(p.mc);
          if (!cur) cellBounds.set(p.mc, [pb[0], pb[1], pb[2], pb[3]]);
          else {
            if (pb[0] < cur[0]) cur[0] = pb[0];
            if (pb[1] < cur[1]) cur[1] = pb[1];
            if (pb[2] > cur[2]) cur[2] = pb[2];
            if (pb[3] > cur[3]) cur[3] = pb[3];
          }
        }
        if (cellBounds.size > 1) {
          let bestDist = Infinity;
          for (const [mc, b] of cellBounds.entries()) {
            const dx = nearPt.x < b[0] ? b[0] - nearPt.x : (nearPt.x > b[2] ? nearPt.x - b[2] : 0);
            const dy = nearPt.y < b[1] ? b[1] - nearPt.y : (nearPt.y > b[3] ? nearPt.y - b[3] : 0);
            const dist = Math.hypot(dx, dy);
            if (dist < bestDist) {
              bestDist = dist;
              restrictMc = mc;
            }
          }
        }
      }
      let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
      const acc = (x, y) => { if (x < x0) x0 = x; if (y < y0) y0 = y; if (x > x1) x1 = x; if (y > y1) y1 = y; };
      for (const p of cadScene.primitives) {
        if (!hset.has(p.h)) continue;
        if (restrictMc !== null && p.mc !== restrictMc) continue;
        const pb = primitiveBounds2D(p);
        if (pb) {
          acc(pb[0], pb[1]);
          acc(pb[2], pb[3]);
        }
      }
      if (x0 > x1) return null;
      return { wx0: x0 - 2.5, wy0: y0 - 2.5, wx1: x1 + 2.5, wy1: y1 + 2.5 };
    }

    function findClickedLegacyPin2D(mx, my) {
      for (let i = legacyAuditIssues2D.length - 1; i >= 0; i--) {
        const iss = legacyAuditIssues2D[i];
        if (!iss.location_box) continue;
        const sx1 = camPanX + iss.location_box[2] * camScale;
        const sy0 = camPanY - iss.location_box[3] * camScale;
        if (Math.hypot(mx - (sx1 + 9), my - (sy0 - 9)) <= 15) return i;
      }
      return -1;
    }

    function syncVersionButtons2D() {
      const bVer = document.getElementById("versionBadge2D");
      const bUndo = document.getElementById("btnUndo2D");
      const bRedo = document.getElementById("btnRedo2D");
      const bVDiff = document.getElementById("btnVectorDiff2D");
      if (versionStack2D.length > 0 && versionCursor2D >= 0) {
        const cur = versionStack2D[versionCursor2D];
        bVer.style.display = "inline-block";
        bVer.textContent = `${cur.label} (${versionCursor2D + 1}/${versionStack2D.length})`;
        bUndo.style.display = versionStack2D.length > 1 ? "inline-block" : "none";
        bRedo.style.display = versionStack2D.length > 1 ? "inline-block" : "none";
        bUndo.disabled = versionCursor2D <= 0;
        bRedo.disabled = versionCursor2D >= versionStack2D.length - 1;
        bUndo.style.opacity = bUndo.disabled ? "0.4" : "1";
        bRedo.style.opacity = bRedo.disabled ? "0.4" : "1";
        bVDiff.style.display = cur.vectorDiff ? "inline-block" : "none";
        bVDiff.classList.toggle("active", vectorDiffActive2D && !!cur.vectorDiff);
      } else {
        bVer.style.display = "none";
        bUndo.style.display = "none";
        bRedo.style.display = "none";
        bVDiff.style.display = "none";
      }
      if (typeof syncActiveDrawingContext2D === "function") syncActiveDrawingContext2D();
    }

    function renderArtifactBar2D(artifacts, expectedDxfSha256 = null) {
      const bar = document.getElementById("artifactBar");
      if (!bar) return { synced: true, dxfSha256: null };
      bar.innerHTML = "";
      bar.replaceChildren?.();
      let primaryDxfSha = null;
      let hashSynced = true;
      let has2DDxfChip = false;
      (artifacts || []).forEach(a => {
        const isDxf = String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf";
        if (isDxf) {
          has2DDxfChip = true;
          if (!primaryDxfSha) {
            primaryDxfSha = a.sha256 || null;
            if (expectedDxfSha256 && primaryDxfSha && primaryDxfSha !== expectedDxfSha256) {
              hashSynced = false;
            }
          }
        }
        const chip = document.createElement("span");
        chip.className = "dl-chip";
        if (a.sha256) chip.dataset.sha256 = a.sha256;
        if (a.path) chip.dataset.path = a.path;
        if (a.download_url) chip.dataset.downloadUrl = a.download_url;
        chip.textContent = `⬇ ${a.name} (${((a.size || 0) / 1024).toFixed(1)} KB)`;
        chip.onclick = async () => {
          try {
            const dl = await fetch(a.download_url, { headers: authHeaders() });
            if (!dl.ok) {
              setAlert(`下载 ${a.name} 失败：${apiErrorText(await readJsonSafe(dl), dl.status)}`, "error");
              return;
            }
            const u = URL.createObjectURL(await dl.blob());
            const l = document.createElement("a");
            l.href = u;
            l.download = a.name;
            l.click();
            setTimeout(() => URL.revokeObjectURL(u), 1000);
          } catch (err) {
            setAlert(`下载 ${a.name} 失败：${apiErrorText(err)}`, "error");
          }
        };
        bar.appendChild(chip);
      });
      const hasDwgArt = (artifacts || []).some(a => String(a.name || "").toLowerCase().endsWith(".dwg"));
      const activeBind = typeof getActiveVersionBinding2D === "function" ? getActiveVersionBinding2D() : null;
      if (!has2DDxfChip && (activeBind?.dxfPath || activeBind?.taskId)) {
        const dxfChip = document.createElement("span");
        dxfChip.className = "dl-chip";
        if (activeBind?.sha256) dxfChip.dataset.sha256 = activeBind.sha256;
        if (activeBind?.dxfPath) dxfChip.dataset.path = activeBind.dxfPath;
        dxfChip.textContent = `⬇ ${activeBind.displayName?.toLowerCase().endsWith(".dxf") ? activeBind.displayName : "当前版本.dxf"}`;
        dxfChip.onclick = () => { if (typeof downloadActiveVersionDxf2D === "function") downloadActiveVersionDxf2D(); };
        bar.appendChild(dxfChip);
        if (!primaryDxfSha && activeBind?.sha256) primaryDxfSha = activeBind.sha256;
      }
      if (!hasDwgArt && (primaryDxfSha || activeBind?.dxfPath)) {
        const dwgChip = document.createElement("span");
        dwgChip.className = "dl-chip";
        if (activeBind?.sha256) dwgChip.dataset.sha256 = activeBind.sha256;
        if (activeBind?.dxfPath) dwgChip.dataset.path = activeBind.dxfPath;
        dwgChip.textContent = "⬇ 导出为 .dwg";
        dwgChip.onclick = () => exportCurrentDrawingAsDwg();
        bar.appendChild(dwgChip);
      }
      return { synced: hashSynced, dxfSha256: primaryDxfSha };
    }

    function selectRevisedDrawing2D(resData, actionLabel) {
      let nextScene = resData.scene;
      if (!nextScene && resData.scene_patch && cadScene && typeof applyScenePatch2D === "function") {
        try { nextScene = applyScenePatch2D(resData.scene_patch, cadScene); } catch (_e) { nextScene = null; }
      }
      if (typeof unpackColumnarScene2D === "function" && nextScene) {
        nextScene = unpackColumnarScene2D(nextScene);
      }
      cadScene = nextScene || cadScene;
      lastTaskData = resData;
      const inventory = resData.inventory;
      const dxfArt = (resData.artifacts || []).find(a => a.path === resData.output_path)
        || (resData.artifacts || []).find(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
      revState = {
        ...revState,
        dxfPath: resData.output_path,
        taskId: resData.task_id || null,
        artifactName: dxfArt?.name || null,
        sha256: cadScene?.sha256 || inventory?.sha256 || null,
        units: inventory?.units || revState.units,
        entities: inventory?.entities || [],
        selectedEntity: null
      };
      pushVersionNode2D(resData.output_path, cadScene, resData.vector_diff || null, actionLabel, {
        feedbackId: resData.selection_feedback?.feedback_id || null,
        taskId: resData.task_id || null,
        artifactName: dxfArt?.name || null,
        artifacts: resData.artifacts || [],
        scenePatch: resData.scene_patch || null,
        inverseScenePatch: resData.inverse_scene_patch || null
      });
      syncActiveVersionExports2D();
      if (activeTab === "revise") renderReviseSidebar();
    }

    function _deriveActiveDisplayName2D({ originalFilename, artifactName, dxfPath }) {
      if (originalFilename) return String(originalFilename);
      if (artifactName && artifactName !== "drawing.dxf") return String(artifactName);
      if (dxfPath) {
        const base = String(dxfPath).split(/[\\/]/).pop();
        if (base) return base;
      }
      if (typeof cadScene !== "undefined" && cadScene?.dxf_name && cadScene.dxf_name !== "live") return String(cadScene.dxf_name);
      return artifactName || "drawing.dxf";
    }

    function getActiveVersionBinding2D() {
      const hasNode = Array.isArray(versionStack2D) && versionStack2D.length > 0 && versionCursor2D >= 0 && versionCursor2D < versionStack2D.length;
      if (hasNode) {
        const node = versionStack2D[versionCursor2D];
        const dxfPath = node.dxfPath || node.scene?.dxf_path || null;
        const sha256 = node.sha256 || node.scene?.sha256 || null;
        const prevNode = versionCursor2D > 0 ? versionStack2D[versionCursor2D - 1] : null;
        const prevPath = prevNode ? (prevNode.dxfPath || prevNode.scene?.dxf_path || null) : null;
        const artifactName = node.artifactName || node.revision?.artifactName || "drawing.dxf";
        const originalFilename = node.revision?.originalFilename || revState?.originalFilename || null;
        return {
          node,
          dxfPath,
          sha256,
          taskId: node.taskId || node.revision?.taskId || null,
          artifactName,
          originalFilename,
          displayName: _deriveActiveDisplayName2D({ originalFilename, artifactName, dxfPath }),
          shortVersionLabel: node.label || `v${versionCursor2D}`,
          versionLabel: `${node.label} (${versionCursor2D + 1}/${versionStack2D.length})`,
          artifacts: Array.isArray(node.artifacts) ? node.artifacts : [],
          diffPair: (prevPath && dxfPath && prevPath !== dxfPath)
            ? { before: prevPath, after: dxfPath, node }
            : null
        };
      }
      if (revState?.dxfPath) {
        const artifactName = revState.artifactName || "drawing.dxf";
        const originalFilename = revState.originalFilename || null;
        return {
          node: null,
          dxfPath: revState.dxfPath,
          sha256: revState.sha256 || cadScene?.sha256 || null,
          taskId: revState.taskId || null,
          artifactName,
          originalFilename,
          displayName: _deriveActiveDisplayName2D({ originalFilename, artifactName, dxfPath: revState.dxfPath }),
          shortVersionLabel: "v0 原图",
          versionLabel: "v0 原图",
          artifacts: lastTaskData?.artifacts || [],
          diffPair: null
        };
      }
      const fallbackArt = (lastTaskData?.artifacts || []).find(
        a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf"
      );
      const dxfPath = cadScene?.dxf_path || fallbackArt?.path || null;
      const taskId = lastTaskData?.task_id || revState?.taskId || null;
      const artifactName = fallbackArt?.name || "drawing.dxf";
      return {
        node: null,
        dxfPath,
        sha256: cadScene?.sha256 || fallbackArt?.sha256 || null,
        taskId,
        artifactName,
        originalFilename: null,
        displayName: (dxfPath || taskId) ? _deriveActiveDisplayName2D({ originalFilename: null, artifactName, dxfPath }) : "",
        shortVersionLabel: (dxfPath || taskId) ? "v0 原图" : "",
        versionLabel: (dxfPath || taskId) ? "v0 原图" : "",
        artifacts: lastTaskData?.artifacts || [],
        diffPair: null
      };
    }

    function doesAcceptanceMatchActive2D(acc, active = null) {
      if (!acc || typeof acc !== "object") return false;
      const cur = active || getActiveVersionBinding2D();
      if (!cur.dxfPath && !cur.sha256 && !cur.taskId) return false;
      const accSha = String(acc._bound?.sha256 || acc.target_dxf?.sha256 || "").toLowerCase();
      const curSha = String(cur.sha256 || "").toLowerCase();
      if (curSha && accSha && curSha !== accSha) return false;
      const accPath = acc._bound?.dxfPath || acc.target_dxf?.path || null;
      if (cur.dxfPath && accPath && accPath !== cur.dxfPath) {
        if (!(curSha && accSha && curSha === accSha)) return false;
      }
      return Boolean(curSha ? (accSha === curSha || !accSha) : true);
    }

    function bindAcceptanceToActive2D(acc, active = null) {
      const cur = active || getActiveVersionBinding2D();
      if (!acc || typeof acc !== "object") {
        if (typeof currentAcceptance2D !== "undefined") currentAcceptance2D = null;
        syncActiveDrawingContext2D();
        return null;
      }
      const tier = acc.tier || "light";
      acc._bound = {
        dxfPath: cur.dxfPath || acc.target_dxf?.path || null,
        sha256: cur.sha256 || acc.target_dxf?.sha256 || null,
        versionLabel: cur.shortVersionLabel || "v0 原图",
        fileName: cur.displayName || "drawing.dxf",
        tier
      };
      if (cur.node) {
        if (!cur.node.acceptanceByTier) cur.node.acceptanceByTier = {};
        cur.node.acceptanceByTier[tier] = acc;
        cur.node.lastAcceptanceTier = tier;
      }
      if (typeof currentAcceptance2D !== "undefined") currentAcceptance2D = acc;
      syncActiveDrawingContext2D();
      return acc;
    }

    function syncAcceptanceToActiveVersion2D(closeOpenPanel = true) {
      if (typeof nextStudioReqToken === "function") {
        nextStudioReqToken("acceptance");
        nextStudioReqToken("diff");
      }
      if (closeOpenPanel) {
        const panel = document.getElementById("acceptancePanel2D");
        if (panel?.style) panel.style.display = "none";
      }
      const cur = getActiveVersionBinding2D();
      let matched = null;
      if (cur.node?.acceptanceByTier) {
        const prefTier = document.getElementById("selAcceptanceTier")?.value || cur.node.lastAcceptanceTier || "light";
        const candidate = cur.node.acceptanceByTier[prefTier] || cur.node.acceptanceByTier.light || cur.node.acceptanceByTier.delivery || null;
        if (candidate && doesAcceptanceMatchActive2D(candidate, cur)) matched = candidate;
      }
      if (!matched && typeof currentAcceptance2D !== "undefined" && currentAcceptance2D && doesAcceptanceMatchActive2D(currentAcceptance2D, cur)) {
        matched = bindAcceptanceToActive2D(currentAcceptance2D, cur);
      }
      if (typeof currentAcceptance2D !== "undefined") currentAcceptance2D = matched;
      syncActiveDrawingContext2D();
      return matched;
    }

    function syncActiveDrawingContext2D() {
      const cur = getActiveVersionBinding2D();
      const hasDrawing = Boolean(cur.dxfPath || cur.taskId);
      const bFile = document.getElementById("activeFileBadge2D");
      const bAcc = document.getElementById("activeAcceptanceBadge2D");
      const bDl = document.getElementById("btnDownloadActiveDxf2D");
      if (bFile?.style) {
        if (hasDrawing && cur.displayName) {
          bFile.style.display = "inline-block";
          bFile.textContent = `📄 ${cur.displayName}`;
          bFile.title = `当前图纸：${cur.displayName}${cur.sha256 ? " · SHA-256: " + cur.sha256.slice(0, 12) + "..." : ""}`;
        } else {
          bFile.style.display = "none";
          bFile.textContent = "";
        }
      }
      if (bAcc?.style) {
        if (hasDrawing) {
          bAcc.style.display = "inline-block";
          const validAcc = (typeof currentAcceptance2D !== "undefined" && currentAcceptance2D && doesAcceptanceMatchActive2D(currentAcceptance2D, cur))
            ? currentAcceptance2D
            : null;
          if (validAcc) {
            const cls = validAcc.status === "passed" ? "ok" : (validAcc.status === "failed" ? "err" : "warn");
            const stText = validAcc.status === "passed" ? "通过" : (validAcc.status === "failed" ? "失败" : "待确认");
            bAcc.className = "badge " + cls;
            bAcc.textContent = `🛡️ 验收(${validAcc.tier || "light"}): ${stText}`;
            bAcc.title = `${cur.displayName} · ${cur.shortVersionLabel} · 分级验收(${validAcc.tier || "light"}): ${stText}（点击查看报告）`;
          } else {
            bAcc.className = "badge";
            bAcc.textContent = "🛡️ 验收: 待核验";
            bAcc.title = `${cur.displayName} · ${cur.shortVersionLabel} 尚未核验（点击运行分级验收）`;
          }
        } else {
          bAcc.style.display = "none";
          bAcc.textContent = "";
        }
      }
      if (bDl?.style) {
        if (hasDrawing) {
          bDl.style.display = "inline-block";
          if (bDl.dataset) {
            bDl.dataset.sha256 = cur.sha256 || "";
            bDl.dataset.path = cur.dxfPath || "";
            bDl.dataset.version = cur.shortVersionLabel || "";
          }
          bDl.title = `下载当前展示版本 (${cur.displayName} · ${cur.shortVersionLabel})`;
        } else {
          bDl.style.display = "none";
        }
      }
      if (typeof syncActionFooterForMode2D === "function") syncActionFooterForMode2D();
    }

    async function downloadActiveVersionDxf2D() {
      const cur = getActiveVersionBinding2D();
      if (!cur.dxfPath && !cur.taskId) {
        setAlert("当前没有可下载的激活图纸版本", "warn");
        return;
      }
      const dxfArt = (cur.artifacts || []).find(a => {
        if (!(String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf" && a.download_url)) return false;
        if (cur.sha256 && a.sha256 && a.sha256.toLowerCase() !== cur.sha256.toLowerCase()) return false;
        return true;
      });
      const baseStem = (cur.displayName || "drawing").replace(/\.(dwg|dxf)$/i, "");
      const verSlug = String(cur.shortVersionLabel || "").replace(/[^A-Za-z0-9\u4e00-\u9fa5_-]+/g, "_");
      const downloadName = dxfArt?.name || `${baseStem}${verSlug ? "-" + verSlug : ""}.dxf`;
      try {
        let dl;
        if (dxfArt?.download_url) {
          dl = await fetch(dxfArt.download_url, { headers: authHeaders() });
        } else {
          dl = await fetch("/api/v1/tasks/export-dxf", {
            method: "POST",
            headers: authHeaders(),
            body: JSON.stringify({
              dxf_path: cur.dxfPath || null,
              task_id: cur.dxfPath ? null : cur.taskId,
              artifact_name: cur.artifactName || "drawing.dxf",
              expected_sha256: cur.sha256 || null,
              output_filename: downloadName
            })
          });
        }
        if (!dl.ok) {
          const errObj = typeof readJsonSafe === "function" ? await readJsonSafe(dl) : { error: `HTTP ${dl.status}` };
          setAlert(`下载当前版失败：${typeof apiErrorText === "function" ? apiErrorText(errObj, dl.status) : errObj.error}`, "error");
          return;
        }
        const blob = await dl.blob();
        const u = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = u;
        link.download = downloadName.toLowerCase().endsWith(".dxf") ? downloadName : `${downloadName}.dxf`;
        link.click();
        setTimeout(() => URL.revokeObjectURL(u), 1000);
        setAlert(`✅ 已下载当前版本图纸：${link.download}`, "ok");
      } catch (err) {
        setAlert(`下载当前版失败：${typeof apiErrorText === "function" ? apiErrorText(err) : String(err)}`, "error");
      }
    }

    async function openStudioDiff2D(beforePath, afterPath, expectedAfterSha = null) {
      if (!beforePath || !afterPath) return false;
      const expectedScene = cadScene;
      const reqToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken("diff") : 0;
      const snapActive = getActiveVersionBinding2D();
      setAlert("正在渲染改图前后像素级对比图...");
      const dr = await fetch("/api/v1/tasks/diff", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ before_dxf_path: beforePath, after_dxf_path: afterPath })
      });
      if (typeof isStudioReqCurrent === "function" && !isStudioReqCurrent("diff", reqToken)) return false;
      const nowActive = getActiveVersionBinding2D();
      if (
        cadScene !== expectedScene ||
        (snapActive.dxfPath && nowActive.dxfPath !== snapActive.dxfPath) ||
        (expectedAfterSha && nowActive.sha256 && nowActive.sha256 !== expectedAfterSha)
      ) {
        return false;
      }
      if (!dr.ok) {
        setAlert("暂时无法生成修改前后对比图。", "warn");
        return false;
      }
      const diffData = await dr.json();
      if (typeof isStudioReqCurrent === "function" && !isStudioReqCurrent("diff", reqToken)) return false;
      const postActive = getActiveVersionBinding2D();
      if (
        cadScene !== expectedScene ||
        (snapActive.dxfPath && postActive.dxfPath !== snapActive.dxfPath) ||
        (expectedAfterSha && postActive.sha256 && postActive.sha256 !== expectedAfterSha)
      ) {
        return false;
      }
      setAlert("✅ 分屏对比已打开（再次点击右上角“🔍 分屏对比”可切回交互蓝图画布）", "ok");
      await showBeforeAfterDiff(diffData, null, expectedScene);
      return true;
    }

    function syncActiveVersionExports2D() {
      const active = getActiveVersionBinding2D();
      lastNlDiffPair = active.diffPair;
      const diffBtn = document.getElementById("btnQuickDiff2D");
      if (diffBtn?.style) diffBtn.style.display = active.diffPair ? "inline-block" : "none";
      syncActiveDrawingContext2D();
      return renderArtifactBar2D(active.artifacts || [], active.sha256);
    }

    function applyNlRevisionResultToStudio2D(resData, opts = {}) {
      if (opts.expectedSourceScene && opts.expectedSourceScene !== cadScene) {
        return { synced: false, abortedStaleScene: true };
      }
      const actionLabel = opts.defaultActionLabel || resData.action || "改图";
      const upsertPinFn = opts.upsertPinFn || null;
      selectRevisedDrawing2D(resData, actionLabel);
      const canvasSha = revState.sha256;
      const badges = document.getElementById("auditBadges");
      if (badges) {
        badges.innerHTML = `<span class="badge ok">✅ 口语局部改图完成 · ${(typeof esc === "function" ? esc : s => String(s ?? ""))(resData.task_id)}</span>`;
        if (resData.rubric_score) appendRubricBadge(resData.rubric_score, badges);
      }
      const barSync = syncActiveVersionExports2D();
      const pNo = typeof upsertPinFn === "function" ? upsertPinFn(true) : null;
      highlightedHandleSet = null;
      renderLayerPanel();
      draw2DScene();
      if (!barSync.synced) {
        setAlert(`⚠️ 检测到下载文件哈希与当前画布不一致（canvas=${canvasSha?.slice(0, 8)} vs file=${barSync.dxfSha256?.slice(0, 8)}），请重新生成或刷新。`, "warn");
        return barSync;
      }
      const prefix = pNo !== null ? `[批注 #${pNo} 已生效] ` : "";
      const suffix = pNo !== null ? `（点击蓝色角标 #${pNo} 可继续二次修改或删除批注）` : "";
      setAlert(`✅ ${prefix}${resData.summary_zh || "局部改图已原地生效！"}${suffix}`, "ok");
      return barSync;
    }

    let redlineCloseoutMetaTotal2D = null;

    function cloneRedlineSnapshot2D() {
      const srcItems = (typeof redlineCloseoutItems2D !== "undefined" && Array.isArray(redlineCloseoutItems2D))
        ? redlineCloseoutItems2D
        : [];
      return {
        items: srcItems.map(it => ({
          ...it,
          padded_box: Array.isArray(it.padded_box) ? [...it.padded_box] : null,
          handles: Array.isArray(it.handles) ? [...it.handles] : []
        })),
        activeCardId: typeof activeRedlineCardId2D !== "undefined" ? (activeRedlineCardId2D || null) : null,
        activeBox: (typeof activeRedlineBox2D !== "undefined" && Array.isArray(activeRedlineBox2D))
          ? [...activeRedlineBox2D]
          : null,
        metaTotal: Number.isFinite(redlineCloseoutMetaTotal2D) ? redlineCloseoutMetaTotal2D : null
      };
    }

    function syncActiveVersionRedlineSnapshot2D() {
      if (typeof versionStack2D !== "undefined" && Array.isArray(versionStack2D) && versionCursor2D >= 0 && versionCursor2D < versionStack2D.length) {
        versionStack2D[versionCursor2D].redlineSnapshot = cloneRedlineSnapshot2D();
      }
    }

    function restoreRedlineSnapshot2D(snap) {
      const restoredItems = Array.isArray(snap?.items)
        ? snap.items.map(it => ({
            ...it,
            padded_box: Array.isArray(it.padded_box) ? [...it.padded_box] : null,
            handles: Array.isArray(it.handles) ? [...it.handles] : []
          }))
        : [];
      if (typeof redlineCloseoutItems2D !== "undefined") redlineCloseoutItems2D = restoredItems;
      if (typeof activeRedlineCardId2D !== "undefined") activeRedlineCardId2D = snap?.activeCardId || null;
      if (typeof activeRedlineBox2D !== "undefined") {
        activeRedlineBox2D = Array.isArray(snap?.activeBox) ? [...snap.activeBox] : null;
      }
      redlineCloseoutMetaTotal2D = Number.isFinite(snap?.metaTotal) ? snap.metaTotal : null;
      if (typeof renderRedlineCloseoutCardsStudio === "function") {
        renderRedlineCloseoutCardsStudio(
          restoredItems.length && Number.isFinite(redlineCloseoutMetaTotal2D)
            ? { total: redlineCloseoutMetaTotal2D }
            : null
        );
      } else if (!restoredItems.length) {
        const cBox = document.getElementById("redlineCloseoutBox");
        if (cBox) {
          cBox.style.display = "none";
          cBox.innerHTML = "";
        }
      }
    }

    function cloneRegionPinsSnapshot2D() {
      const srcPins = (typeof savedRegionPins2D !== "undefined" && Array.isArray(savedRegionPins2D))
        ? savedRegionPins2D
        : [];
      return srcPins.map(pin => ({
        ...pin,
        handles: Array.isArray(pin?.handles) ? [...pin.handles] : []
      }));
    }

    function restoreRegionPinsSnapshot2D(snapPins) {
      if (typeof savedRegionPins2D === "undefined" || !Array.isArray(savedRegionPins2D)) return;
      const cloned = Array.isArray(snapPins)
        ? snapPins.map(pin => ({
            ...pin,
            handles: Array.isArray(pin?.handles) ? [...pin.handles] : []
          }))
        : [];
      savedRegionPins2D.splice(0, savedRegionPins2D.length, ...cloned);
      if (typeof renderPinChipsBar2D === "function") renderPinChipsBar2D();
    }

    function initVersionStack2D(dxfPath, scene, sha256 = null, label = "v0 原图", artifacts = null, taskId = null) {
      if (typeof unpackColumnarScene2D === "function" && scene) scene = unpackColumnarScene2D(scene);
      if (!scene) return;
      const resolvedPath = dxfPath || scene.dxf_path || null;
      const resolvedSha = sha256 || scene.sha256 || null;
      const resolvedArts = Array.isArray(artifacts) ? artifacts : (lastTaskData?.artifacts || []);
      const dxfArt = resolvedArts.find(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
      const matchesRev = revState.dxfPath === resolvedPath && (!resolvedSha || !revState.sha256 || revState.sha256 === resolvedSha);
      const revSnapshot = matchesRev
        ? { ...revState, dxfPath: resolvedPath, sha256: resolvedSha }
        : {
            dxfPath: resolvedPath,
            taskId: taskId || lastTaskData?.task_id || null,
            artifactName: dxfArt?.name || "drawing.dxf",
            sha256: resolvedSha,
            units: revState?.units || "mm",
            entities: [],
            selectedEntity: null
          };
      revState = { ...revSnapshot };
      // Edits the user undid and never redid are abandoned when a new drawing is loaded.
      flushDiscardedVersionFeedback2D(versionStack2D.slice(versionCursor2D + 1));
      if (typeof nextStudioReqToken === "function") {
        nextStudioReqToken("grip");
        nextStudioReqToken("redline-closeout");
        nextStudioReqToken("redline-rerun");
      }
      if (typeof activeGripDrag2D !== "undefined") activeGripDrag2D = null;
      if (typeof hoverHandle2D !== "undefined") hoverHandle2D = null;
      if (typeof isSelectingBox2D !== "undefined") isSelectingBox2D = false;
      if (typeof activeMarquee2D !== "undefined") activeMarquee2D = null;
      if (typeof editingPinIndex2D !== "undefined") editingPinIndex2D = null;
      if (typeof userShownOffLayers2D !== "undefined" && userShownOffLayers2D instanceof Set) userShownOffLayers2D.clear();
      if (typeof hiddenLayers !== "undefined" && hiddenLayers instanceof Set && Array.isArray(scene.layers)) {
        for (const lyr of scene.layers) {
          if (lyr?.name && (Boolean(lyr.is_off) || Boolean(lyr.is_frozen))) {
            hiddenLayers.add(lyr.name);
          }
        }
        if (typeof _seededOffLayersScenes2D !== "undefined" && _seededOffLayersScenes2D instanceof WeakSet) {
          _seededOffLayersScenes2D.add(scene);
        }
      }
      if (!(typeof lastTaskData !== "undefined" && lastTaskData?._preserveRedlineCloseout)) {
        if (typeof resetRedlineCloseoutState2D === "function") resetRedlineCloseoutState2D();
        if (typeof savedRegionPins2D !== "undefined" && Array.isArray(savedRegionPins2D)) {
          savedRegionPins2D.splice(0, savedRegionPins2D.length);
          if (typeof renderPinChipsBar2D === "function") renderPinChipsBar2D();
        }
      }
      versionStack2D = [{
        dxfPath: resolvedPath,
        sha256: resolvedSha,
        scene,
        revision: { ...revSnapshot },
        taskId: revSnapshot.taskId || null,
        artifactName: revSnapshot.artifactName || null,
        vectorDiff: null,
        artifacts: resolvedArts,
        acceptanceByTier: {},
        redlineSnapshot: cloneRedlineSnapshot2D(),
        regionPinsSnapshot: cloneRegionPinsSnapshot2D(),
        label,
        createdAt: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })
      }];
      versionCursor2D = 0;
      currentVectorDiff2D = null;
      vectorDiffActive2D = false;
      legacyAuditIssues2D = [];
      if (typeof dismissDryRunPreview2D === "function") dismissDryRunPreview2D(true);
      if (typeof savedLayerIsolationSnapshot2D !== "undefined") savedLayerIsolationSnapshot2D = null;
      if (typeof lastLayoutSceneRef2D !== "undefined") lastLayoutSceneRef2D = null;
      if (typeof syncLayoutSelector2D === "function") syncLayoutSelector2D(scene);
      if (typeof syncLayerIsolationButtons2D === "function") syncLayerIsolationButtons2D();
      const legBtn = document.getElementById("btnLegacyClean2D");
      if (legBtn?.style) legBtn.style.display = "none";
      if (typeof syncAcceptanceToActiveVersion2D === "function") syncAcceptanceToActiveVersion2D(true);
      const vpDiffEl = document.getElementById("vpDiff");
      if (vpDiffEl?.style && vpDiffEl.style.display === "block") {
        vpDiffEl.style.display = "none";
        const vp2dEl = document.getElementById("vp2d");
        if (vp2dEl?.style) vp2dEl.style.display = "block";
      }
      syncVersionButtons2D();
      syncActiveVersionExports2D();
    }

    // Tell the selection-feedback ledger that these edits were rejected. Only called when an undone
    // branch is really discarded (new edit after undo, or a new drawing), so undo → redo stays "accepted".
    function flushDiscardedVersionFeedback2D(nodes) {
      for (const node of nodes || []) {
        if (!node || !(node.feedbackId || node.taskId)) continue;
        if (typeof fetch !== "function") continue;
        fetch("/api/v1/selection-feedback", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({ action: "mark_undone", feedback_id: node.feedbackId || null, task_id: node.taskId || null })
        }).catch(() => {});
      }
    }

    const MAX_VERSION_NODES_2D = 30;
    function pushVersionNode2D(dxfPath, scene, vectorDiff, labelSuffix = "", meta = {}) {
      if (typeof unpackColumnarScene2D === "function" && scene) scene = unpackColumnarScene2D(scene);
      if (!scene) return;
      if (versionCursor2D >= 0 && versionCursor2D < versionStack2D.length) {
        versionStack2D[versionCursor2D].regionPinsSnapshot = cloneRegionPinsSnapshot2D();
      }
      if (versionCursor2D < versionStack2D.length - 1) {
        flushDiscardedVersionFeedback2D(versionStack2D.slice(versionCursor2D + 1));
        versionStack2D = versionStack2D.slice(0, versionCursor2D + 1);
      }
      const prevNode = versionStack2D.length ? versionStack2D[versionStack2D.length - 1] : null;
      const forwardPatch = meta?.scenePatch || ((prevNode?.scene && typeof computeClientScenePatch2D === "function") ? computeClientScenePatch2D(prevNode.scene, scene) : null);
      const inversePatch = meta?.inverseScenePatch || ((prevNode?.scene && typeof computeClientScenePatch2D === "function") ? computeClientScenePatch2D(scene, prevNode.scene) : null);
      const nextNo = versionStack2D.length;
      const resolvedPath = dxfPath || scene.dxf_path || null;
      versionStack2D.push({
        dxfPath: resolvedPath,
        sha256: scene.sha256 || null,
        scene,
        forwardPatch,
        inversePatch,
        revision: revState.dxfPath === resolvedPath ? { ...revState } : null,
        vectorDiff: vectorDiff || null,
        feedbackId: meta?.feedbackId || null,
        taskId: meta?.taskId || null,
        artifactName: meta?.artifactName || null,
        artifacts: Array.isArray(meta?.artifacts) ? meta.artifacts : [],
        acceptanceByTier: {},
        redlineSnapshot: cloneRedlineSnapshot2D(),
        regionPinsSnapshot: cloneRegionPinsSnapshot2D(),
        label: `v${nextNo}${labelSuffix ? "·" + labelSuffix : ""}`,
        createdAt: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })
      });
      // Each node holds a full scene; bound memory on long sessions but always keep the original (v0).
      while (versionStack2D.length > MAX_VERSION_NODES_2D) versionStack2D.splice(1, 1);
      versionCursor2D = versionStack2D.length - 1;
      currentVectorDiff2D = vectorDiff || null;
      if (currentVectorDiff2D) vectorDiffActive2D = true; // Auto-highlight red/green changes right after edit!
      syncAcceptanceToActiveVersion2D(true);
      syncVersionButtons2D();
      renderVersionHistoryPanel2D();
    }

    function renderVersionHistoryPanel2D() {
      const panel = document.getElementById("versionHistoryPanel2D");
      if (!panel || panel.style?.display !== "block") return;
      const _esc = typeof esc === "function" ? esc : (s => String(s ?? ""));
      if (!versionStack2D.length) {
        panel.innerHTML = `<div class="popover-head"><strong style="color:var(--accent);">版本时间线</strong><button type="button" class="ghost" data-action="close-popover" data-target="versionHistoryPanel2D">✕</button></div><div style="color:var(--muted);">暂无版本记录</div>`;
        return;
      }
      const curNode = versionStack2D[versionCursor2D];
      const rows = versionStack2D.map((n, idx) => {
        const isCur = idx === versionCursor2D;
        const canDiff = !isCur && curNode?.dxfPath && n.dxfPath && curNode.dxfPath !== n.dxfPath;
        const shaShort = n.sha256 ? n.sha256.slice(0, 8) : "—";
        return `
          <div class="popover-row ${isCur ? "active" : ""}">
            <div style="min-width:0;">
              <div style="font-weight:600;color:${isCur ? "var(--accent)" : "#f1f5f9"};overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${_esc(n.label)} ${isCur ? "(当前)" : ""}</div>
              <div style="font-size:10.5px;color:var(--muted);">${_esc(n.createdAt || "")} · sha:${_esc(shaShort)}</div>
            </div>
            <div class="row" style="gap:4px;flex-shrink:0;">
              ${!isCur ? `<button type="button" class="ghost" data-action="jump-version" data-ver-idx="${idx}">切换</button>` : ""}
              ${canDiff ? `<button type="button" class="ghost" data-action="diff-version" data-ver-idx="${idx}">对比</button>` : ""}
            </div>
          </div>`;
      }).reverse().join("");
      panel.innerHTML = `
        <div class="popover-head">
          <strong style="color:var(--accent);">🕒 版本时间线 (${versionStack2D.length})</strong>
          <button type="button" class="ghost" data-action="close-popover" data-target="versionHistoryPanel2D">✕</button>
        </div>
        ${rows}
      `;
    }

    function toggleVersionHistoryPanel2D() {
      const panel = document.getElementById("versionHistoryPanel2D");
      if (!panel) return;
      const open = panel.style.display !== "block";
      panel.style.display = open ? "block" : "none";
      if (open) renderVersionHistoryPanel2D();
    }

    function applyVersionNode2D(idx) {
      if (idx < 0 || idx >= versionStack2D.length) return;
      const prevCursor = versionCursor2D;
      const prevNode = (prevCursor >= 0 && prevCursor < versionStack2D.length) ? versionStack2D[prevCursor] : null;
      if (prevNode && prevCursor !== idx) {
        prevNode.regionPinsSnapshot = cloneRegionPinsSnapshot2D();
      }
      if (typeof nextStudioReqToken === "function") nextStudioReqToken("grip");
      if (typeof activeGripDrag2D !== "undefined") activeGripDrag2D = null;
      if (typeof hoverHandle2D !== "undefined") hoverHandle2D = null;
      if (typeof isSelectingBox2D !== "undefined") isSelectingBox2D = false;
      if (typeof activeMarquee2D !== "undefined") activeMarquee2D = null;
      if (typeof editingPinIndex2D !== "undefined") editingPinIndex2D = null;
      if (typeof dismissDryRunPreview2D === "function") dismissDryRunPreview2D(true);
      versionCursor2D = idx;
      const node = versionStack2D[idx];
      // Incremental `< 30 ms` delta Undo / Redo via `cad-scene-patch/v1` when stepping +/-1 version!
      let patchedScene = null;
      if (cadScene && typeof applyScenePatch2D === "function") {
        try {
          if (idx === prevCursor - 1 && prevNode?.inversePatch) {
            patchedScene = applyScenePatch2D(prevNode.inversePatch, cadScene);
          } else if (idx === prevCursor + 1 && node?.forwardPatch) {
            patchedScene = applyScenePatch2D(node.forwardPatch, cadScene);
          }
        } catch (_patchErr) {
          patchedScene = null;
        }
      }
      cadScene = patchedScene || (typeof unpackColumnarScene2D === "function" ? unpackColumnarScene2D(node.scene) : node.scene);
      node.scene = cadScene;
      currentVectorDiff2D = node.vectorDiff;
      if (!currentVectorDiff2D) vectorDiffActive2D = false;
      // Legacy-audit markers belong to the version they were computed on.
      legacyAuditIssues2D = [];
      const legacyCleanBtn = document.getElementById("btnLegacyClean2D");
      if (legacyCleanBtn?.style) legacyCleanBtn.style.display = "none";
      restoreRedlineSnapshot2D(node.redlineSnapshot || null);
      restoreRegionPinsSnapshot2D(node.regionPinsSnapshot || null);
      if (node.dxfPath) {
        revState = {
          ...(node.revision || {}),
          dxfPath: node.dxfPath,
          sha256: node.sha256,
          taskId: node.taskId || node.revision?.taskId || null,
          artifactName: node.artifactName || node.revision?.artifactName || null,
          units: node.revision?.units || revState?.units || "mm",
          entities: node.revision?.entities || [],
          selectedEntity: null
        };
        if (activeTab === "revise") renderReviseSidebar();
      }
      syncAcceptanceToActiveVersion2D(true);
      syncActiveVersionExports2D();
      const diffViewport = document.getElementById("vpDiff");
      if (diffViewport?.style?.display === "block") {
        diffViewport.style.display = "none";
        const vp2dEl = document.getElementById("vp2d");
        if (vp2dEl?.style) vp2dEl.style.display = "block";
        resizeCanvases();
      }
      highlightedHandle = null;
      highlightedHandleSet = null;
      if (typeof lastLayoutSceneRef2D !== "undefined") lastLayoutSceneRef2D = null;
      closePromptPill2D();
      syncVersionButtons2D();
      renderVersionHistoryPanel2D();
      renderLayerPanel();
      draw2DScene();
      setAlert(`⏱️ 已切换至历史版本 ${node.label}`, "ok");
    }

    function findClickedPinIndex2D(mx, my) {
      for (let i = savedRegionPins2D.length - 1; i >= 0; i--) {
        const pin = savedRegionPins2D[i];
        const sx1 = camPanX + pin.wx1 * camScale;
        const sy0 = camPanY - pin.wy1 * camScale;
        // drawBlueSpeechBadge2D draws the badge centred on (sx1, sy0), r=13, with a tail down-left.
        if (Math.hypot(mx - sx1, my - sy0) <= 16) return i;
      }
      return -1;
    }

    function renderPinChipsBar2D() {
      const bar = document.getElementById("pinChipsBar2D");
      if (!bar) return;
      if (!savedRegionPins2D.length) {
        bar.style.display = "none";
        bar.innerHTML = "";
        return;
      }
      bar.style.display = "flex";
      bar.innerHTML = "";
      savedRegionPins2D.forEach((pin, idx) => {
        const chip = document.createElement("span");
        chip.style.cssText = "display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;font-size:11.5px;cursor:pointer;background:" + (pin.applied ? "rgba(16,185,129,0.92)" : "rgba(22,104,220,0.92)") + ";color:#fff;box-shadow:0 2px 6px rgba(15,23,42,0.18);";
        const shortTxt = pin.text.length > 16 ? pin.text.slice(0, 16) + "…" : pin.text;
        chip.textContent = `#${pin.idx} ${shortTxt} ✎`;
        chip.title = "点击二次修改或重新执行该批注";
        chip.onclick = (ev) => { ev.stopPropagation(); reopenSavedPin2D(idx); };
        bar.appendChild(chip);
      });
    }

    async function reopenSavedPin2D(index) {
      const pin = savedRegionPins2D[index];
      if (!pin) return;
      if (typeof isPaperSpaceLayoutActive2D === "function" && isPaperSpaceLayoutActive2D()) {
        const ok = await switchLayout2D("Model");
        if (!ok) return;
      }
      editingPinIndex2D = index;
      const freshHandles = hitTestMarquee2D(pin.wx0, pin.wy0, pin.wx1, pin.wy1);
      activeMarquee2D = {
        wx0: pin.wx0, wy0: pin.wy0, wx1: pin.wx1, wy1: pin.wy1,
        exactHandles: pin.exactHandles,
        handles: pin.exactHandles ? pin.handles : (freshHandles.length ? freshHandles : (pin.handles || []))
      };
      highlightedHandleSet = new Set(activeMarquee2D.handles);
      draw2DScene();
      openPromptPill2D(pin.text);
    }

    function deleteEditingPin2D() {
      if (editingPinIndex2D === null || editingPinIndex2D < 0 || editingPinIndex2D >= savedRegionPins2D.length) return;
      const removed = savedRegionPins2D.splice(editingPinIndex2D, 1)[0];
      savedRegionPins2D.forEach((p, i) => { p.idx = i + 1; });
      editingPinIndex2D = null;
      highlightedHandleSet = null;
      closePromptPill2D();
      renderPinChipsBar2D();
      setAlert(`🗑️ 已删除批注 #${removed.idx}（剩余批注已自动重排编号）`, "ok");
    }

    function openPromptPill2D(prefillText = null) {
      if (!activeMarquee2D) return;
      const pill = document.getElementById("promptPill2D");
      const inp = document.getElementById("pillInput2D");
      const delBtn = document.getElementById("pillDelete2D");
      const cn = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"];
      const idx = editingPinIndex2D !== null ? editingPinIndex2D : savedRegionPins2D.length;
      inp.placeholder = `问题${cn[idx] || (idx + 1)}（输入提问或局部改图指令...）`;
      // Cheap layer lookup: the full hole-group solve is O(N²) and froze large sheets on every marquee.
      const pickedSet = new Set(activeMarquee2D.handles || []);
      const onBolt = pickedSet.size > 0 && (cadScene?.primitives || []).some(p => p.k === "circle" && p.l === "FLANGE_BOLTS" && pickedSet.has(p.h));
      inp.value = prefillText ?? (onBolt ? "这四个安装孔都改到 Ø18，孔心照旧" : "");
      if (delBtn) delBtn.style.display = editingPinIndex2D !== null ? "inline-flex" : "none";
      document.getElementById("pillHits2D").textContent = `${activeMarquee2D.handles.length} 图元`;
      pill.style.display = "flex";
      syncPromptPill2DPos();
      setTimeout(() => { inp.focus(); if (prefillText !== null) inp.select(); }, 20);
    }

    function syncPromptPill2DPos() {
      const pill = document.getElementById("promptPill2D");
      if (!activeMarquee2D || !pill || pill.style.display === "none") return;
      const vp = document.getElementById("vp2d").getBoundingClientRect();
      const sx0 = camPanX + activeMarquee2D.wx0 * camScale;
      const sy0 = camPanY - activeMarquee2D.wy1 * camScale;
      const sx1 = camPanX + activeMarquee2D.wx1 * camScale;
      const sy1 = camPanY - activeMarquee2D.wy0 * camScale;
      const cx = (sx0 + sx1) / 2, cy = (sy0 + sy1) / 2;
      const pw = Math.min(410, vp.width - 28);
      pill.style.left = Math.max(12, Math.min(vp.width - pw - 12, cx - pw * 0.25)) + "px";
      pill.style.top = Math.max(12, Math.min(vp.height - 64, cy - 10)) + "px";
    }

    function closePromptPill2D() {
      activeMarquee2D = null;
      editingPinIndex2D = null;
      const pill = document.getElementById("promptPill2D");
      const delBtn = document.getElementById("pillDelete2D");
      if (pill) pill.style.display = "none";
      if (delBtn) delBtn.style.display = "none";
      draw2DScene();
    }

    let lastNlDiffPair = null;
    let flangeBaseline = null;
    let holeScope = null;

    function circumcircle2D(ax, ay, bx, by, cx, cy) {
      const d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by));
      if (Math.abs(d) < 1e-6) return null;
      const a2 = ax * ax + ay * ay, b2 = bx * bx + by * by, c2 = cx * cx + cy * cy;
      const ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d;
      const uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d;
      const r = Math.hypot(ax - ux, ay - uy);
      return (r > 0 && r < 50000) ? [ux, uy, r] : null;
    }

    function isUniformBoltRing2D(holes, cx, cy) {
      const k = holes.length;
      if (k < 3) return { ok: false, err: 999 };
      const angles = holes
        .map(h => ((Math.atan2(h.d[1] - cy, h.d[0] - cx) + 2 * Math.PI) % (2 * Math.PI)))
        .sort((a, b) => a - b);
      const gaps = [];
      for (let i = 0; i < k - 1; i++) gaps.push(angles[i + 1] - angles[i]);
      gaps.push(angles[0] + 2 * Math.PI - angles[k - 1]);
      if (Math.max(...gaps) > Math.PI * 1.12) return { ok: false, err: 999 };
      const step = (2 * Math.PI) / k;
      const err = Math.max(...gaps.map(g => Math.abs(g - step) / step));
      return { ok: err <= 0.20, err };
    }

    function sortHolesCcw2D(holes, cx, cy) {
      return [...holes].sort((a, b) => {
        let da = ((Math.atan2(a.d[1] - cy, a.d[0] - cx) * 180) / Math.PI + 360) % 360;
        let db = ((Math.atan2(b.d[1] - cy, b.d[0] - cx) * 180) / Math.PI + 360) % 360;
        if (da >= 359.5) da = 0;
        if (db >= 359.5) db = 0;
        return da - db;
      });
    }

    function resolveLocalPartHoleGroup2D(anchorHandles = null) {
      if (!cadScene || !Array.isArray(cadScene.primitives)) {
        return { holes: [], pickedHoles: [], center: [0, 0], resolvedFromPartContour: false };
      }
      if (!resolveLocalPartHoleGroup2D._cache) resolveLocalPartHoleGroup2D._cache = new WeakMap();
      let classified = resolveLocalPartHoleGroup2D._cache.get(cadScene.primitives);
      if (!classified || classified.count !== cadScene.primitives.length) {
        const skipLyr = new Set(["FRAME", "BORDER", "TITLE", "DIM", "HATCH", "TEXT"]);
        const solidCircles = [];
        const centerCircles = [];
        let minSolidR = Infinity;
        for (const p of cadScene.primitives) {
          const lyr = String(p.l || "").toUpperCase();
          if (p.k === "circle") {
            if (lyr.includes("CENTER") || lyr.includes("AXIS")) centerCircles.push(p);
            else if (!skipLyr.has(lyr)) {
              solidCircles.push(p);
              if (p.d[2] < minSolidR) minSolidR = p.d[2];
            }
          } else if (p.k === "arc" && (lyr.includes("CENTER") || lyr.includes("AXIS"))) {
            const span = ((p.d[4] - p.d[3]) % 360 + 360) % 360;
            if (span === 0 || span >= 240) centerCircles.push(p);
          }
        }
        const rimHandles = new Set();
        const boreHandles = new Set();
        // Precompute pitch-circle ring memberships once in O(N * P) instead of O(N^2 * P).
        const pcRings = centerCircles.map(pc => {
          const tol = Math.max(0.65, pc.d[2] * 0.03);
          const onRing = new Set();
          for (const h of solidCircles) {
            if (Math.abs(Math.hypot(h.d[0] - pc.d[0], h.d[1] - pc.d[1]) - pc.d[2]) <= tol) onRing.add(h.h);
          }
          return { pc, onRing };
        });
        for (const c of solidCircles) {
          const hasPc = centerCircles.some(pc =>
            Math.hypot(pc.d[0] - c.d[0], pc.d[1] - c.d[1]) <= 1.5 && c.d[2] > pc.d[2] * 1.03
          );
          if (hasPc) { rimHandles.add(c.h); continue; }
          if (c.d[2] < minSolidR * 2.05) continue; // too small to enclose any other circle
          let encCnt = 0;
          for (const o of solidCircles) {
            if (o.h === c.h || c.d[2] < o.d[2] * 2.05) continue;
            const dist = Math.hypot(o.d[0] - c.d[0], o.d[1] - c.d[1]);
            if (dist > Math.max(1.2, o.d[2] * 1.05) && dist + o.d[2] < c.d[2] * 0.995) {
              if (++encCnt >= 2) { rimHandles.add(c.h); break; }
            }
          }
        }
        const rimCircles = solidCircles.filter(c => rimHandles.has(c.h));
        for (const c of solidCircles) {
          if (rimHandles.has(c.h)) continue;
          const onRimCtr = rimCircles.some(rim =>
            Math.hypot(c.d[0] - rim.d[0], c.d[1] - rim.d[1]) <= 1.5 && c.d[2] >= rim.d[2] * 0.16
          );
          const onPcCtr = onRimCtr || pcRings.some(({ pc, onRing }) =>
            Math.hypot(c.d[0] - pc.d[0], c.d[1] - pc.d[1]) <= 1.5 &&
            c.d[2] < pc.d[2] * 0.92 &&
            (onRing.size - (onRing.has(c.h) ? 1 : 0)) >= 2
          );
          if (onRimCtr || onPcCtr) boreHandles.add(c.h);
        }
        let candidateHoles = solidCircles.filter(c => !rimHandles.has(c.h) && !boreHandles.has(c.h));
        if (!candidateHoles.length && solidCircles.length) candidateHoles = [...solidCircles];
        classified = { count: cadScene.primitives.length, solidCircles, centerCircles, rimHandles, boreHandles, rimCircles, candidateHoles };
        resolveLocalPartHoleGroup2D._cache.set(cadScene.primitives, classified);
      }
      const { solidCircles, centerCircles, rimHandles, boreHandles, rimCircles, candidateHoles } = classified;
      if (!solidCircles.length) {
        return { holes: [], pickedHoles: [], center: [0, 0], resolvedFromPartContour: false };
      }

      const anchorSet = new Set((anchorHandles || []).map(h => String(h).toUpperCase()));
      if (!anchorSet.size) {
        const firstAnchor = candidateHoles[0];
        return resolveLocalPartHoleGroup2D([firstAnchor.h]);
      }

      const pickedHoles = candidateHoles.filter(c => anchorSet.has(String(c.h).toUpperCase()));
      if (pickedHoles.length) {
        const anchor = pickedHoles[0];
        const [ax, ay, ar] = anchor.d;
        const enclosingRims = rimCircles
          .filter(rim =>
            Math.hypot(ax - rim.d[0], ay - rim.d[1]) + ar < rim.d[2] * 0.995 &&
            Math.hypot(ax - rim.d[0], ay - rim.d[1]) > Math.max(1.2, ar * 1.05)
          )
          .sort((a, b) => a.d[2] - b.d[2]);

        let partCx = null, partCy = null, partOuterR = null;
        if (enclosingRims.length) {
          const innerRim = enclosingRims[0];
          const concentric = enclosingRims.filter(r => Math.hypot(r.d[0] - innerRim.d[0], r.d[1] - innerRim.d[1]) <= 1.5);
          const outerRim = concentric[concentric.length - 1];
          partCx = outerRim.d[0]; partCy = outerRim.d[1]; partOuterR = outerRim.d[2];
        }
        const matchingPc = centerCircles.find(pc =>
          Math.abs(Math.hypot(ax - pc.d[0], ay - pc.d[1]) - pc.d[2]) <= Math.max(0.65, pc.d[2] * 0.03) &&
          pc.d[2] > ar * 1.2 &&
          (partCx === null || Math.hypot(pc.d[0] - partCx, pc.d[1] - partCy) <= 2.0)
        );
        if (matchingPc && partCx === null) {
          partCx = matchingPc.d[0]; partCy = matchingPc.d[1];
        }

        if (partCx !== null) {
          const anchorR = Math.hypot(ax - partCx, ay - partCy);
          const rTol = Math.max(0.65, anchorR * 0.025);
          const anchorLyr = String(anchor.l || "").toUpperCase();
          if (anchorR > 1.5) {
            const sameRing = candidateHoles.filter(c =>
              Math.abs(Math.hypot(c.d[0] - partCx, c.d[1] - partCy) - anchorR) <= rTol &&
              (partOuterR === null || Math.hypot(c.d[0] - partCx, c.d[1] - partCy) + c.d[2] < partOuterR * 0.995) &&
              (String(c.l || "").toUpperCase() === anchorLyr || ["OUTLINE", "0", "FLANGE_BOLTS"].includes(anchorLyr))
            );
            if (sameRing.length >= 3 || matchingPc || (sameRing.length >= 2 && anchorLyr === "FLANGE_BOLTS")) {
              return {
                holes: sortHolesCcw2D(sameRing, partCx, partCy),
                pickedHoles,
                center: [partCx, partCy],
                resolvedFromPartContour: false
              };
            }
          }
        }

        // Circumcircle + uniform angular spacing fallback for non-circular / multi-mount plates
        const nearPool = candidateHoles
          .filter(c => c.h !== anchor.h && Math.abs(c.d[2] - ar) <= Math.max(0.35, ar * 0.12))
          .sort((a, b) => Math.hypot(a.d[0] - ax, a.d[1] - ay) - Math.hypot(b.d[0] - ax, b.d[1] - ay))
          .slice(0, 20);
        let best = null;
        for (let i = 0; i < nearPool.length; i++) {
          for (let j = i + 1; j < nearPool.length; j++) {
            const cc = circumcircle2D(ax, ay, nearPool[i].d[0], nearPool[i].d[1], nearPool[j].d[0], nearPool[j].d[1]);
            if (!cc || cc[2] <= Math.max(1.5, ar * 1.35)) continue;
            const [cx, cy, rPcd] = cc;
            const rTol = Math.max(0.65, rPcd * 0.025);
            const ring = candidateHoles.filter(c =>
              Math.abs(Math.hypot(c.d[0] - cx, c.d[1] - cy) - rPcd) <= rTol &&
              Math.abs(c.d[2] - ar) <= Math.max(0.5, ar * 0.35)
            );
            if (ring.length < 3) continue;
            const crossesRim = rimCircles.some(rim => {
              const flags = ring.map(h => Math.hypot(h.d[0] - rim.d[0], h.d[1] - rim.d[1]) + h.d[2] < rim.d[2] * 0.995);
              return flags.some(Boolean) && !flags.every(Boolean);
            });
            if (crossesRim) continue;
            const reg = isUniformBoltRing2D(ring, cx, cy);
            if (!reg.ok) continue;
            if (!best || rPcd < best.rPcd - 0.5 || (Math.abs(rPcd - best.rPcd) <= 0.5 && ring.length > best.ring.length)) {
              best = { cx, cy, rPcd, ring };
            }
          }
        }
        if (best) {
          return {
            holes: sortHolesCcw2D(best.ring, best.cx, best.cy),
            pickedHoles,
            center: [best.cx, best.cy],
            resolvedFromPartContour: false
          };
        }
        return { holes: pickedHoles, pickedHoles, center: [ax, ay], resolvedFromPartContour: false };
      }

      // User clicked a flange's outer rim / central bore / pitch circle -> locate its local bolt circle
      let refCx = null, refCy = null, refOuterR = null;
      for (const c of solidCircles) {
        if (anchorSet.has(String(c.h).toUpperCase())) {
          refCx = c.d[0]; refCy = c.d[1];
          const sameRims = rimCircles.filter(r => Math.hypot(r.d[0] - refCx, r.d[1] - refCy) <= 1.5);
          refOuterR = sameRims.length ? Math.max(...sameRims.map(r => r.d[2])) : c.d[2];
          break;
        }
      }
      if (refCx === null) {
        for (const pc of centerCircles) {
          if (anchorSet.has(String(pc.h).toUpperCase())) {
            refCx = pc.d[0]; refCy = pc.d[1];
            const sameRims = rimCircles.filter(r => Math.hypot(r.d[0] - refCx, r.d[1] - refCy) <= 1.5);
            refOuterR = sameRims.length ? Math.max(...sameRims.map(r => r.d[2])) : pc.d[2] * 1.45;
            break;
          }
        }
      }
      if (refCx !== null && refOuterR !== null) {
        const localCands = candidateHoles.filter(c => {
          const rp = Math.hypot(c.d[0] - refCx, c.d[1] - refCy);
          return rp > 1.5 && rp + c.d[2] < refOuterR * 0.995;
        });
        const clusters = [];
        for (const c of localCands) {
          const rp = Math.hypot(c.d[0] - refCx, c.d[1] - refCy);
          const hit = clusters.find(cl => Math.abs(rp - cl.rp) <= Math.max(0.65, cl.rp * 0.025));
          if (hit) {
            hit.items.push(c);
            hit.rp = hit.items.reduce((s, m) => s + Math.hypot(m.d[0] - refCx, m.d[1] - refCy), 0) / hit.items.length;
          } else {
            clusters.push({ rp, items: [c] });
          }
        }
        const valid = clusters.filter(cl => cl.items.length >= 2).sort((a, b) => b.items.length - a.items.length);
        if (valid.length) {
          return {
            holes: sortHolesCcw2D(valid[0].items, refCx, refCy),
            pickedHoles: [],
            center: [refCx, refCy],
            resolvedFromPartContour: true
          };
        }
      }
      return { holes: [], pickedHoles: [], center: [0, 0], resolvedFromPartContour: false };
    }

    function flangeHoles(anchorHandles = null) {
      return resolveLocalPartHoleGroup2D(anchorHandles).holes;
    }

    function holeSeatLabel2D(p, cx = 0, cy = 0, idx = 0) {
      const dx = p.d[0] - cx, dy = p.d[1] - cy;
      if (Math.hypot(dx, dy) < 1.0) return `孔#${idx + 1}`;
      const deg = ((Math.atan2(dy, dx) * 180) / Math.PI + 360) % 360;
      if (deg < 22.5 || deg >= 337.5) return "右孔";
      if (deg >= 67.5 && deg < 112.5) return "上孔";
      if (deg >= 157.5 && deg < 202.5) return "左孔";
      if (deg >= 247.5 && deg < 292.5) return "下孔";
      return `${Math.round(deg)}°孔`;
    }

    function dismissHoleScope() {
      holeScope = null;
      document.getElementById("holeScope").style.display = "none";
    }

    function syncScopeSelection() {
      highlightedHandleSet = new Set(holeScope.selected);
      const apply = document.getElementById("scopeApply");
      apply.disabled = !holeScope.selected.size;
      apply.textContent = "应用到 " + holeScope.selected.size + " 个孔";
      for (const input of document.querySelectorAll("#scopeChoices input")) {
        input.checked = holeScope.selected.has(input.value);
      }
      draw2DScene();
    }

    async function previewFlangeScope(text) {
      const rawAnchorHandles = activeMarquee2D?.handles || [];
      if (!rawAnchorHandles.length) return false;
      const localGroup = resolveLocalPartHoleGroup2D(rawAnchorHandles);
      let holes = localGroup.holes;
      const picked = localGroup.pickedHoles;
      const contourAsksHoles = (
        localGroup.resolvedFromPartContour &&
        holes.length >= 2 &&
        /(?:安装孔|螺栓孔|法兰孔|这(?:一)?组孔|同组孔|孔组|孔)/i.test(text) &&
        !/外径|外圆|内径|中心孔|轴孔|内孔/i.test(text)
      );
      if (!picked.length && !contourAsksHoles) return false;
      const diamMatch = /(?:(?:改到|改为|改成|扩大到|扩到|缩到|设为|调整为)\s*[ØΦφ⌀]?\s*(\d+(?:\.\d+)?)|[ØΦφ⌀]\s*(\d+(?:\.\d+)?))\s*(?:mm|毫米)?/i.exec(text);
      if (!diamMatch || /[?？]|能否|是否|多少/.test(text)) {
        if (/(?:改|扩|缩|调|设).*(?:孔径|直径|[ØΦφ⌀]|\d)/.test(text) && !/[?？]|能否|是否|多少/.test(text)) {
          setAlert("请写明孔径和范围，例如“这组孔改到 Ø18”或“这个孔改为 Ø16”，再核对预览。");
          return true;
        }
        return false;
      }
      const diameter = Number(diamMatch[1] || diamMatch[2]);
      if (!(diameter > 0 && diameter < 160)) {
        setAlert("孔径数值超出当前零件合理范围，请核对后再试。", "warn");
        return true;
      }
      const explicitSingle = /(?:这个孔|这一个孔|此孔|该孔|单孔|只改这一个|仅改这一个)/i.test(text) && !/(?:以后|今后|默认)/.test(text.split(/[，,。；;]/)[0] || "");
      const explicitGroup = /(?:(?:这(?:一)?|该|本)\s*(?:组|圈)(?:安装孔|螺栓孔|法兰孔|孔)?|这\s*(?:\d+|两|三|四|六|八|几)\s*个|全部|所有|整组|同组|(?:安装孔|螺栓孔|这些孔).*(?:都|全部|一起)|这次.*(?:整组|同组|都)改)/i.test(text);
      const repeatedPin = activeMarquee2D.exactHandles && savedRegionPins2D[editingPinIndex2D]?.text === text;
      let partCx = localGroup.center[0];
      let partCy = localGroup.center[1];
      let initialHandles = ((explicitGroup || contourAsksHoles) && !repeatedPin)
        ? holes.map(p => p.h)
        : (explicitSingle ? (picked.length ? picked.map(p => p.h) : holes.slice(0, 1).map(p => p.h)) : ((/(?:安装孔|螺栓孔)/.test(text) && picked.length === 1 && !repeatedPin) ? holes.map(p => p.h) : picked.map(p => p.h)));

      // Share backend hole-group attribution & learned scope so canvas candidate list and backend stay 100% aligned
      const dxfPath = cadScene?.dxf_path || revState.dxfPath || null;
      const taskId = (!dxfPath && lastTaskData?.task_id) ? lastTaskData.task_id : null;
      // Snapshot what the preview is about; if the user re-marquees, closes the pill or switches
      // drawings while propose-scope is in flight, the stale proposal must be dropped.
      const scene0 = cadScene, marquee0 = activeMarquee2D;
      if ((dxfPath || taskId) && !repeatedPin) {
        try {
          const pr = await fetch("/api/v1/tasks/propose-scope", {
            method: "POST",
            headers: authHeaders(),
            body: JSON.stringify({
              dxf_path: dxfPath,
              task_id: taskId,
              picked_handles: picked.length ? picked.map(p => p.h) : rawAnchorHandles,
              prompt_text: text
            })
          });
          if (cadScene !== scene0 || activeMarquee2D !== marquee0) return true;
          if (pr.ok) {
            const prop = await pr.json();
            if (cadScene !== scene0 || activeMarquee2D !== marquee0) return true;
            const byH = new Map(
              (cadScene?.primitives || [])
                .filter(p => p.k === "circle")
                .map(p => [String(p.h).toUpperCase(), p])
            );
            const backendGroup = (Array.isArray(prop.candidate_group_handles) && prop.candidate_group_handles.length)
              ? prop.candidate_group_handles
              : (Array.isArray(prop.peer_bolt_handles) ? prop.peer_bolt_handles : []);
            const mappedGroup = backendGroup.map(h => byH.get(String(h).toUpperCase())).filter(Boolean);
            if (mappedGroup.length) {
              holes = mappedGroup;
            }
            if (Array.isArray(prop.part_instance?.center_mm) && prop.part_instance.center_mm.length === 2) {
              partCx = Number(prop.part_instance.center_mm[0]);
              partCy = Number(prop.part_instance.center_mm[1]);
            }
            if (Array.isArray(prop.proposed_handles) && prop.proposed_handles.length) {
              const propSet = new Set(prop.proposed_handles.map(h => String(h).toUpperCase()));
              const matchedInitial = holes.filter(p => propSet.has(String(p.h).toUpperCase())).map(p => p.h);
              initialHandles = matchedInitial.length
                ? matchedInitial
                : prop.proposed_handles.map(h => byH.get(String(h).toUpperCase())?.h || h);
            }
          }
        } catch (err) {
          console.warn("[studio] propose-scope failed; falling back to local hole grouping", err);
        }
      }

      if (cadScene !== scene0 || !activeMarquee2D || activeMarquee2D !== marquee0) return true;
      if (!holes.length) return false;
      const anchor = {...activeMarquee2D};
      const pinIndex = editingPinIndex2D;
      closePromptPill2D();
      if (procOverlayActive()) procShowAll();
      const avgCx = Number.isFinite(partCx) ? partCx : (holes.reduce((s, p) => s + p.d[0], 0) / holes.length);
      const avgCy = Number.isFinite(partCy) ? partCy : (holes.reduce((s, p) => s + p.d[1], 0) / holes.length);
      holeScope = {
        scene: scene0,
        holes,
        diameter,
        pickedHandles: picked.length ? picked.map(p => p.h) : [...rawAnchorHandles],
        proposedHandles: [...initialHandles],
        selected: new Set(initialHandles),
        anchor,
        pinIndex,
        text
      };
      document.getElementById("scopeHeading").textContent = "预览孔径 Ø" + diameter + " " + StudioMeasurement.unit(cadScene?.units);
      const choices = document.getElementById("scopeChoices");
      choices.replaceChildren();
      holes.forEach((p, idx) => {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.value = p.h;
        input.onchange = () => {
          if (input.checked) holeScope.selected.add(p.h);
          else holeScope.selected.delete(p.h);
          syncScopeSelection();
        };
        label.append(input, holeSeatLabel2D(p, avgCx, avgCy, idx));
        choices.append(label);
      });
      document.getElementById("holeScope").style.display = "block";
      syncScopeSelection();
      return true;
    }

    document.getElementById("scopeCancel").onclick = () => {
      dismissHoleScope(); highlightedHandleSet = null; draw2DScene();
    };
    document.getElementById("scopeApply").onclick = () => {
      const review = holeScope;
      if (!review || !review.selected.size || review.scene !== cadScene) return;
      dismissHoleScope();
      const handles = Array.from(review.selected);
      activeMarquee2D = {
        ...review.anchor,
        handles,
        pickedHandles: review.pickedHandles,
        proposedHandles: review.proposedHandles,
        exactHandles: true
      };
      editingPinIndex2D = review.pinIndex;
      document.getElementById("pillInput2D").value = review.text;
      submitPromptPill2D(review.diameter);
    };


    // Guard against double submission (Enter auto-repeat, Enter + click) while a request is in flight.
    async function submitPromptPill2D(approvedDiameter = null) {
      if (submitPromptPill2D._busy) return;
      submitPromptPill2D._busy = true;
      try { return await submitPromptPill2DImpl(approvedDiameter); }
      finally { submitPromptPill2D._busy = false; }
    }

    async function submitPromptPill2DImpl(approvedDiameter = null) {
      if (!activeMarquee2D) return;
      if (typeof isPaperSpaceLayoutActive2D === "function" && isPaperSpaceLayoutActive2D()) {
        const savedM = { ...activeMarquee2D, handles: [...(activeMarquee2D.handles || [])] };
        const savedPin = editingPinIndex2D;
        const ok = await switchLayout2D("Model");
        if (!ok) return;
        activeMarquee2D = savedM;
        editingPinIndex2D = savedPin;
      }
      const inp = document.getElementById("pillInput2D");
      const txt = inp.value.trim() || "问题一";
      if (approvedDiameter === null && await previewFlangeScope(txt)) return;
      const sourceScene = cadScene;
      const boxMm = [
        +activeMarquee2D.wx0.toFixed(2),
        +activeMarquee2D.wy0.toFixed(2),
        +activeMarquee2D.wx1.toFixed(2),
        +activeMarquee2D.wy1.toFixed(2)
      ];
      const handles = activeMarquee2D.handles;
      const marqueeSnap = { ...activeMarquee2D };
      const targetPinIdx = editingPinIndex2D;
      closePromptPill2D();

      function upsertPinRecord(appliedFlag) {
        const refreshed = marqueeSnap.exactHandles ? handles : hitTestMarquee2D(marqueeSnap.wx0, marqueeSnap.wy0, marqueeSnap.wx1, marqueeSnap.wy1);
        if (targetPinIdx !== null && targetPinIdx >= 0 && targetPinIdx < savedRegionPins2D.length) {
          savedRegionPins2D[targetPinIdx].exactHandles = marqueeSnap.exactHandles;
          savedRegionPins2D[targetPinIdx].text = txt;
          savedRegionPins2D[targetPinIdx].handles = refreshed.length ? refreshed : handles;
          savedRegionPins2D[targetPinIdx].applied = !!appliedFlag;
          renderPinChipsBar2D();
          return savedRegionPins2D[targetPinIdx].idx;
        }
        const pinNo = savedRegionPins2D.length + 1;
        savedRegionPins2D.push({
          idx: pinNo, exactHandles: marqueeSnap.exactHandles,
          wx0: marqueeSnap.wx0, wy0: marqueeSnap.wy0, wx1: marqueeSnap.wx1, wy1: marqueeSnap.wy1,
          text: txt, handles: refreshed.length ? refreshed : handles, applied: !!appliedFlag
        });
        renderPinChipsBar2D();
        return pinNo;
      }

      // Determine current 2D DXF source (supports continuous multi-step marquee edits!)
      let dxfPath = sourceScene?.dxf_path || revState.dxfPath || null;
      let taskId = null;
      let artName = "drawing.dxf";
      if (!dxfPath && lastTaskData?.task_id) {
        const dxfArt = (lastTaskData.artifacts || []).find(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
        if (dxfArt) {
          taskId = lastTaskData.task_id;
          artName = dxfArt.name;
        }
      }

      if (dxfPath || taskId) {
        setAlert(`正在解析并执行框选指令：「${txt}」...`);
        try {
          const r = await fetch("/api/v1/tasks/revise-nl", {
            method: "POST",
            headers: authHeaders(),
            body: JSON.stringify({
              dxf_path: dxfPath,
              task_id: dxfPath ? null : taskId,
              artifact_name: artName,
              prompt_text: txt,
              approved_diameter: approvedDiameter,
              picked_handles: marqueeSnap.pickedHandles || handles,
              proposed_handles: marqueeSnap.proposedHandles || null,
              confirmed_handles: marqueeSnap.exactHandles ? handles : null,
              expected_sha256: sourceScene?.sha256,
              region_box: boxMm,
              candidate_handles: handles
            })
          });
          const res = await readJsonSafe(r);
          if (!r.ok) {
            setAlert(apiErrorText(res, r.status), "warn");
            return;
          }

          if (sourceScene !== cadScene) return;
          if (res.mode === "revision" && res.scene) {
            applyNlRevisionResultToStudio2D(res, {
              defaultActionLabel: res.action || "改图",
              upsertPinFn: upsertPinRecord,
              expectedSourceScene: sourceScene
            });
            return;
          }

          if (res.mode === "block_scope_confirmation" && res.block_reference_info) {
            const bInfo = res.block_reference_info;
            const selectedInsHandles = Array.isArray(bInfo.selected_insert_handles) && bInfo.selected_insert_handles.length
              ? bInfo.selected_insert_handles
              : (bInfo.insert_handle ? [bInfo.insert_handle] : handles);
            const coCircles = Array.isArray(bInfo.co_selected_circle_handles) ? bInfo.co_selected_circle_handles : [];
            const fullTargetHandles = [...selectedInsHandles, ...coCircles];
            highlightedHandleSet = new Set(bInfo.all_instance_handles || fullTargetHandles);
            draw2DScene();
            const box = document.getElementById("alertBox");
            box.style.display = "block";
            box.className = "alert";
            // The server only offers "edit block definition" when the reference scan is complete.
            const allowBlockDef = !Array.isArray(bInfo.options) || bInfo.options.includes("block_definition");
            box.innerHTML = `
              <div>⚠️ ${esc(res.summary_zh)}</div>
              <div class="row" style="gap:8px;margin-top:6px;">
                <button type="button" class="primary" style="font-size:11.5px;padding:4px 10px;" id="btnBlkSingle2D">✂️ 仅拆解已选的 ${selectedInsHandles.length} 处修改</button>
                ${allowBlockDef ? `<button type="button" class="secondary" style="font-size:11.5px;padding:4px 10px;" id="btnBlkAll2D">🔄 修改块定义同步更新全部 ${esc(bInfo.total_instances)} 处</button>` : ""}
              </div>
            `;
            let blkBusy = false;
            const _repostBlk = async (modeChoice) => {
              if (blkBusy) return;
              if (sourceScene !== cadScene) {
                setAlert("⚠️ 当前画布已切换至其他图纸，已取消旧图纸的块改图操作。", "warn");
                return;
              }
              blkBusy = true;
              for (const id of ["btnBlkSingle2D", "btnBlkAll2D"]) { const b = document.getElementById(id); if (b) b.disabled = true; }
              try {
              const r2 = await fetch("/api/v1/tasks/revise-nl", {
                method: "POST",
                headers: authHeaders(),
                body: JSON.stringify({
                  dxf_path: dxfPath,
                  task_id: dxfPath ? null : taskId,
                  artifact_name: artName,
                  prompt_text: txt,
                  approved_diameter: approvedDiameter,
                  block_edit_mode: modeChoice,
                  picked_handles: marqueeSnap.pickedHandles || fullTargetHandles,
                  confirmed_handles: fullTargetHandles,
                  expected_sha256: sourceScene?.sha256,
                  region_box: boxMm,
                  candidate_handles: fullTargetHandles
                })
              });
              const res2 = await readJsonSafe(r2);
              if (sourceScene !== cadScene) return;
              if (r2.ok && res2.scene) {
                applyNlRevisionResultToStudio2D(res2, {
                  defaultActionLabel: res2.action || "块改图",
                  upsertPinFn: upsertPinRecord,
                  expectedSourceScene: sourceScene
                });
              } else {
                setAlert(apiErrorText(res2, r2.status), "warn");
              }
              } catch (err) {
                setAlert(`块改图请求失败：${apiErrorText(err)}`, "error");
              } finally {
                blkBusy = false;
                for (const id of ["btnBlkSingle2D", "btnBlkAll2D"]) { const b = document.getElementById(id); if (b) b.disabled = false; }
              }
            };
            document.getElementById("btnBlkSingle2D").onclick = () => _repostBlk("single_instance");
            const btnBlkAll = document.getElementById("btnBlkAll2D");
            if (btnBlkAll) btnBlkAll.onclick = () => _repostBlk("block_definition");
            return;
          }

          // Question / inspection pin mode (supports secondary editing!)
          const pinNo = upsertPinRecord(false);
          highlightedHandleSet = new Set(handles);
          draw2DScene();
          setAlert(`💬 [批注 #${pinNo}] ${res.summary_zh || `命中 ${handles.length} 个图元`}（点击角标 #${pinNo} 可二次修改为改图指令或删除）`, "ok");
          return;
        } catch (err) {
          setAlert(apiErrorText(err), "error");
          return;
        }
      }

      const pinNo = upsertPinRecord(false);
      highlightedHandleSet = new Set(handles);
      draw2DScene();
      setAlert(`已保存框选批注 #${pinNo}（点击角标 #${pinNo} 可随时二次修改或删除）`, "ok");
    }

    document.getElementById("btnQuickDiff2D").onclick = async () => {
      const vpDiff = document.getElementById("vpDiff");
      if (vpDiff.style.display === "block") {
        if (typeof nextStudioReqToken === "function") nextStudioReqToken("diff");
        vpDiff.style.display = "none";
        document.getElementById("vp2d").style.display = "block";
        syncActiveVersionExports2D();
        draw2DScene();
        return;
      }
      const active = getActiveVersionBinding2D();
      if (!active.diffPair) {
        syncActiveVersionExports2D();
        return;
      }
      await openStudioDiff2D(active.diffPair.before, active.diffPair.after, active.sha256);
    };

    async function submitFrozenPillDryRunSnapshot2D(frozenSnap) {
      if (!frozenSnap || !frozenSnap.body || submitPromptPill2D._busy) return;
      if (typeof isPaperSpaceLayoutActive2D === "function" && isPaperSpaceLayoutActive2D()) {
        const ok = await switchLayout2D("Model");
        if (!ok) return;
      }
      const sourceScene = cadScene;
      if (frozenSnap.sourceSha256 && sourceScene?.sha256 && frozenSnap.sourceSha256 !== sourceScene.sha256) {
        setAlert("⚠️ 当前图纸版本已变更，旧 Dry-Run 快照已自动作废，请重新预演。", "warn");
        return;
      }
      const marqueeSnap = frozenSnap.marqueeSnap || { wx0: 0, wy0: 0, wx1: 0, wy1: 0, handles: [] };
      const targetPinIdx = frozenSnap.pinSnap ?? null;
      const txt = String(frozenSnap.promptText || frozenSnap.body.prompt_text || "");
      const handles = Array.isArray(marqueeSnap.handles) ? marqueeSnap.handles : [];
      function upsertPinRecord(appliedFlag) {
        const refreshed = marqueeSnap.exactHandles ? handles : hitTestMarquee2D(marqueeSnap.wx0, marqueeSnap.wy0, marqueeSnap.wx1, marqueeSnap.wy1);
        if (targetPinIdx !== null && targetPinIdx >= 0 && targetPinIdx < savedRegionPins2D.length) {
          savedRegionPins2D[targetPinIdx].exactHandles = marqueeSnap.exactHandles;
          savedRegionPins2D[targetPinIdx].text = txt;
          savedRegionPins2D[targetPinIdx].handles = refreshed.length ? refreshed : handles;
          savedRegionPins2D[targetPinIdx].applied = !!appliedFlag;
          renderPinChipsBar2D();
          return savedRegionPins2D[targetPinIdx].idx;
        }
        const pinNo = savedRegionPins2D.length + 1;
        savedRegionPins2D.push({
          idx: pinNo, exactHandles: marqueeSnap.exactHandles,
          wx0: marqueeSnap.wx0, wy0: marqueeSnap.wy0, wx1: marqueeSnap.wx1, wy1: marqueeSnap.wy1,
          text: txt, handles: refreshed.length ? refreshed : handles, applied: !!appliedFlag
        });
        renderPinChipsBar2D();
        return pinNo;
      }
      submitPromptPill2D._busy = true;
      setAlert(`正在应用已核对的 Dry-Run 冻结快照：「${txt}」...`);
      try {
        const r = await fetch(frozenSnap.endpoint || "/api/v1/tasks/revise-nl", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify(frozenSnap.body)
        });
        const res = await readJsonSafe(r);
        if (!r.ok) {
          setAlert(apiErrorText(res, r.status), "warn");
          return;
        }
        if (sourceScene !== cadScene) return;
        if (res.mode === "revision" && res.scene) {
          applyNlRevisionResultToStudio2D(res, {
            defaultActionLabel: res.action || "改图",
            upsertPinFn: upsertPinRecord,
            expectedSourceScene: sourceScene
          });
        }
      } catch (err) {
        setAlert(apiErrorText(err), "error");
      } finally {
        submitPromptPill2D._busy = false;
      }
    }

    async function previewPromptPillDryRun2D() {
      if (previewPromptPillDryRun2D._busy || !activeMarquee2D) return;
      const inp = document.getElementById("pillInput2D");
      const txt = (inp?.value || "").trim();
      if (!txt) {
        setAlert("请先输入局部改图指令（如：把孔改成Ø18 / 删除虚线），再点击「预演」。", "warn");
        return;
      }
      const marqueeSnap = { ...activeMarquee2D, handles: [...(activeMarquee2D.handles || [])] };
      const pinSnap = editingPinIndex2D;
      if (typeof isPaperSpaceLayoutActive2D === "function" && isPaperSpaceLayoutActive2D()) {
        const ok = await switchLayout2D("Model");
        if (!ok) return;
        activeMarquee2D = marqueeSnap;
        editingPinIndex2D = pinSnap;
      }
      const sourceScene = cadScene;
      const boxMm = [
        +marqueeSnap.wx0.toFixed(2),
        +marqueeSnap.wy0.toFixed(2),
        +marqueeSnap.wx1.toFixed(2),
        +marqueeSnap.wy1.toFixed(2)
      ];
      let dxfPath = sourceScene?.dxf_path || revState.dxfPath || null;
      let taskId = null;
      let artName = "drawing.dxf";
      if (!dxfPath && lastTaskData?.task_id) {
        const dxfArt = (lastTaskData.artifacts || []).find(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
        if (dxfArt) { taskId = lastTaskData.task_id; artName = dxfArt.name; }
      }
      if (!dxfPath && !taskId) {
        setAlert("请先加载或生成一份 2D DXF 图纸再执行几何影响域预演。", "warn");
        return;
      }
      const baseReqBody = {
        dxf_path: dxfPath,
        task_id: dxfPath ? null : taskId,
        artifact_name: artName,
        prompt_text: txt,
        picked_handles: marqueeSnap.pickedHandles || marqueeSnap.handles,
        confirmed_handles: marqueeSnap.exactHandles ? marqueeSnap.handles : null,
        expected_sha256: sourceScene?.sha256,
        region_box: boxMm,
        candidate_handles: [...marqueeSnap.handles]
      };
      const frozenSnapshot = _freezePayloadSnapshot2D({
        kind: "revise-nl",
        endpoint: "/api/v1/tasks/revise-nl",
        body: { ...baseReqBody, dry_run: false },
        promptText: txt,
        marqueeSnap,
        pinSnap,
        sourceSha256: sourceScene?.sha256 || null
      });
      previewPromptPillDryRun2D._busy = true;
      const reqToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken("pill-dry-run") : 0;
      setAlert(`🔍 正在计算局部改图几何影响域预演：「${txt}」...`);
      try {
        const r = await fetch("/api/v1/tasks/revise-nl", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({ ...baseReqBody, dry_run: true })
        });
        const res = await readJsonSafe(r);
        if (typeof isStudioReqCurrent === "function" && !isStudioReqCurrent("pill-dry-run", reqToken)) return;
        if (sourceScene !== cadScene) return;
        if (!r.ok || res.status === "failed") {
          setAlert(apiErrorText(res, r.status), "warn");
          return;
        }
        closePromptPill2D();
        openDryRunPreview2D(
          res.preview_vector_diff || null,
          res.summary_zh || txt,
          async (snap) => {
            await submitFrozenPillDryRunSnapshot2D(snap || frozenSnapshot);
          },
          frozenSnapshot
        );
        setAlert("🔍 已叠加画布级几何影响域预演（青虚线=新几何，红虚线=原几何）：按 Enter 确认应用，按 Esc 取消预演。", "ok");
      } catch (err) {
        setAlert(`几何预演失败：${apiErrorText(err)}`, "error");
      } finally {
        previewPromptPillDryRun2D._busy = false;
      }
    }

    document.getElementById("pillSubmit2D").onclick = () => submitPromptPill2D();
    const _pillDryRunBtn2D = document.getElementById("pillDryRun2D");
    if (_pillDryRunBtn2D) _pillDryRunBtn2D.onclick = () => previewPromptPillDryRun2D();
    document.getElementById("pillCancel2D").onclick = closePromptPill2D;
    document.getElementById("pillDelete2D").onclick = deleteEditingPin2D;
    document.getElementById("pillInput2D").addEventListener("input", () => {
      invalidateDryRunIfMutated2D("批注胶囊指令已修改");
    });
    document.getElementById("pillInput2D").addEventListener("keydown", e => {
      // Enter while an IME (pinyin) candidate is open only commits the candidate.
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter") { e.preventDefault(); if (!e.repeat) submitPromptPill2D(); }
      else if (e.key === "Escape") closePromptPill2D();
    });

    function drawOsnapMarkerSymbol2D(ctx, sx, sy, kind, isHover = false, showLabel = true) {
      const sym = StudioMeasurement.osnapSymbol(kind);
      const col = (kind === "圆心" || kind === "象限点") ? "#f59e0b" : "#06b6d4";
      const r = isHover ? 6.5 : 5.5;
      ctx.save();
      ctx.strokeStyle = col;
      ctx.fillStyle = "rgba(15, 23, 42, 0.72)";
      ctx.lineWidth = 2.0;
      ctx.setLineDash([]);
      if (sym === "square") {
        ctx.fillRect(sx - r, sy - r, r * 2, r * 2);
        ctx.strokeRect(sx - r, sy - r, r * 2, r * 2);
      } else if (sym === "triangle") {
        ctx.beginPath();
        ctx.moveTo(sx, sy - r - 1.5);
        ctx.lineTo(sx + r + 1, sy + r);
        ctx.lineTo(sx - r - 1, sy + r);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
      } else if (sym === "circle") {
        ctx.beginPath();
        ctx.arc(sx, sy, r + 1, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(sx - 3.5, sy);
        ctx.lineTo(sx + 3.5, sy);
        ctx.moveTo(sx, sy - 3.5);
        ctx.lineTo(sx, sy + 3.5);
        ctx.stroke();
      } else if (sym === "diamond") {
        ctx.beginPath();
        ctx.moveTo(sx, sy - r - 1.5);
        ctx.lineTo(sx + r + 1.5, sy);
        ctx.lineTo(sx, sy + r + 1.5);
        ctx.lineTo(sx - r - 1.5, sy);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
      } else {
        ctx.beginPath();
        ctx.moveTo(sx - r, sy - r);
        ctx.lineTo(sx + r, sy + r);
        ctx.moveTo(sx + r, sy - r);
        ctx.lineTo(sx - r, sy + r);
        ctx.stroke();
      }
      if (showLabel) {
        const badge = StudioMeasurement.osnapBadge(kind);
        ctx.font = "bold 11px 'Microsoft YaHei', sans-serif";
        const tw = ctx.measureText(badge).width + 12;
        const bx = sx + 10;
        const by = Math.max(20, sy - 10);
        ctx.fillStyle = "rgba(9, 14, 26, 0.92)";
        ctx.fillRect(bx, by - 16, tw, 20);
        ctx.strokeStyle = col;
        ctx.lineWidth = 1.2;
        ctx.strokeRect(bx, by - 16, tw, 20);
        ctx.fillStyle = col === "#f59e0b" ? "#fde68a" : "#67e8f9";
        ctx.textBaseline = "middle";
        ctx.textAlign = "left";
        ctx.fillText(badge, bx + 6, by - 6);
      }
      ctx.restore();
    }

    function drawMeasureCanvasOverlay2D(ctx, W, H) {
      if (!measure2D?.mode) return;
      const pts = measure2D.points || [];
      const h = measure2D.hover;
      const [a, b, c] = pts;
      const toScreen = pt => [camPanX + pt.x * camScale, camPanY - pt.y * camScale];

      // Highlight hovered/selected circle or arc circumference when inspecting R / Ø
      const activeCircPt = (!b && (a || h)) ? (a || h) : null;
      const rad = activeCircPt ? StudioMeasurement.radialMetrics(activeCircPt, cadScene?.units) : null;
      if (rad) {
        const [csx, csy] = [camPanX + rad.cx * camScale, camPanY - rad.cy * camScale];
        ctx.save();
        ctx.strokeStyle = "rgba(245, 158, 11, 0.85)";
        ctx.lineWidth = 1.8;
        ctx.setLineDash([5, 4]);
        ctx.beginPath();
        ctx.arc(csx, csy, Math.max(2, rad.radius * camScale), 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
      }

      if (measure2D.mode !== "angle") {
        const endPt = b || (a && h && (h.x !== a.x || h.y !== a.y) ? h : null);
        if (a && endPt) {
          const [sx0, sy0] = toScreen(a);
          const [sx1, sy1] = toScreen(endPt);
          ctx.save();
          // Orthogonal ΔX / ΔY dotted helper legs
          if (Math.abs(sx1 - sx0) > 6 && Math.abs(sy1 - sy0) > 6) {
            ctx.strokeStyle = darkCadTheme ? "rgba(148, 163, 184, 0.55)" : "rgba(71, 85, 105, 0.52)";
            ctx.lineWidth = 1.2;
            ctx.setLineDash([3, 3]);
            ctx.beginPath();
            ctx.moveTo(sx0, sy0);
            ctx.lineTo(sx1, sy0);
            ctx.lineTo(sx1, sy1);
            ctx.stroke();
          }
          // Primary dashed measurement dimension line
          ctx.strokeStyle = darkCadTheme ? "#fbbf24" : "#0284c7";
          ctx.lineWidth = 2.2;
          ctx.setLineDash([7, 4]);
          ctx.beginPath();
          ctx.moveTo(sx0, sy0);
          ctx.lineTo(sx1, sy1);
          ctx.stroke();
          ctx.restore();
        }
      } else if (a && (b || h)) {
        const ptB = b || h;
        const ptC = c || (b && h ? h : null);
        const [sxA, syA] = toScreen(a);
        const [sxB, syB] = toScreen(ptB);
        ctx.save();
        ctx.strokeStyle = darkCadTheme ? "#fbbf24" : "#0284c7";
        ctx.lineWidth = 2.0;
        ctx.setLineDash([6, 4]);
        ctx.beginPath();
        ctx.moveTo(sxA, syA);
        ctx.lineTo(sxB, syB);
        if (ptC) {
          const [sxC, syC] = toScreen(ptC);
          ctx.lineTo(sxC, syC);
        }
        ctx.stroke();
        ctx.restore();
      }

      for (const p of pts) {
        const [sx, sy] = toScreen(p);
        drawOsnapMarkerSymbol2D(ctx, sx, sy, p.kind, false);
      }
      if (h && !measure2D.complete) {
        const [hx, hy] = toScreen(h);
        drawOsnapMarkerSymbol2D(ctx, hx, hy, h.kind, true);
      }
    }

    function getSelectedHandlesForLayerIso2D() {
      const set = new Set();
      if (typeof highlightedHandleSet !== "undefined" && highlightedHandleSet && highlightedHandleSet.size) {
        for (const h of highlightedHandleSet) if (h) set.add(String(h));
      }
      if (typeof highlightedHandle === "string" && highlightedHandle) set.add(highlightedHandle);
      if (Array.isArray(activeMarquee2D?.handles)) {
        for (const h of activeMarquee2D.handles) if (h) set.add(String(h));
      }
      if (!set.size) {
        if (Array.isArray(revState?.boxSelectedHandles)) {
          for (const h of revState.boxSelectedHandles) if (h) set.add(String(h));
        }
        if (revState?.selectedEntity?.handle) {
          set.add(String(revState.selectedEntity.handle));
        }
      }
      return set;
    }

    function resolveLayersForHandles2D(handleSet) {
      const layers = new Set();
      if (!cadScene || !handleSet || !handleSet.size) return layers;
      for (const p of (cadScene.primitives || [])) {
        if (p && p.h && handleSet.has(String(p.h)) && p.l) {
          layers.add(String(p.l));
        }
      }
      const metaMap = cadScene.entities_meta || {};
      for (const h of handleSet) {
        const m = metaMap[h];
        if (m?.l) layers.add(String(m.l));
        else if (m?.layer) layers.add(String(m.layer));
      }
      return layers;
    }

    function syncLayerIsolationBannerDOM2D() {
      const hasScene = Boolean(cadScene && Array.isArray(cadScene.layers) && cadScene.layers.length);
      const isIso = hasScene && typeof savedLayerIsolationSnapshot2D !== "undefined" && savedLayerIsolationSnapshot2D instanceof Set;
      let banner = document.getElementById("layerIsoBanner2D");
      if (!isIso) {
        if (banner?.style) banner.style.display = "none";
        return;
      }
      const allLayers = Array.isArray(cadScene.layers) ? cadScene.layers : [];
      const isoCount = Math.max(1, allLayers.filter(l => !hiddenLayers.has(l.name)).length);
      const labelTxt = `🎯 已隔离图层 ${isoCount} 个 · 点击恢复全部图层 (LAYUNISO)`;
      const vp2d = document.getElementById("vp2d");
      if (!banner && vp2d && typeof document.createElement === "function" && typeof vp2d.appendChild === "function") {
        banner = document.createElement("button");
        banner.type = "button";
        banner.id = "layerIsoBanner2D";
        banner.style.cssText = "position:absolute;top:44px;left:50%;transform:translateX(-50%);z-index:26;padding:5px 14px;border-radius:999px;font-size:12px;font-weight:700;cursor:pointer;background:rgba(245,158,11,0.95);color:#0f172a;border:1px solid #fde68a;box-shadow:0 4px 14px rgba(15,23,42,0.38);";
        vp2d.appendChild(banner);
      }
      if (banner) {
        if (banner.dataset) banner.dataset.action = "unisolate-layer";
        if (!banner._isoBound) {
          banner._isoBound = true;
          banner.onclick = ev => {
            ev?.stopPropagation?.();
            unisolateLayers2D();
          };
        }
        banner.textContent = labelTxt;
        banner.title = "点击一键还原隔离前的全部图层显隐状态 (LAYUNISO)";
        if (banner.style) banner.style.display = "inline-flex";
      }
    }

    function syncLayerIsolationButtons2D() {
      const isoBtn = document.getElementById("btnIsolateLayer2D");
      const unisoBtn = document.getElementById("btnUnisolateLayer2D");
      const hasScene = Boolean(cadScene && Array.isArray(cadScene.layers) && cadScene.layers.length);
      const isIso = typeof savedLayerIsolationSnapshot2D !== "undefined" && savedLayerIsolationSnapshot2D instanceof Set;
      if (isoBtn) {
        isoBtn.disabled = !hasScene;
        isoBtn.classList.toggle("active", isIso);
      }
      if (unisoBtn) {
        unisoBtn.disabled = !hasScene || !isIso;
        unisoBtn.classList.toggle("active", isIso);
      }
      if (typeof syncLayerIsolationBannerDOM2D === "function") syncLayerIsolationBannerDOM2D();
    }

    function isolateSelectedLayers2D() {
      if (!cadScene || !Array.isArray(cadScene.layers) || !cadScene.layers.length) {
        setAlert("请先加载或生成一份 2D 图纸再执行图层隔离 (LAYISO)。", "warn");
        return false;
      }
      const selectedHandles = getSelectedHandlesForLayerIso2D();
      if (!selectedHandles.size) {
        setAlert("请先在画布单击点选或拉框选中图元，再点击「🎯 隔离选中层 (LAYISO)」。", "warn");
        return false;
      }
      const keepLayers = resolveLayersForHandles2D(selectedHandles);
      if (!keepLayers.size) {
        setAlert("未能解析选中图元所属图层，请重新点选有效图元。", "warn");
        return false;
      }
      if (!(savedLayerIsolationSnapshot2D instanceof Set)) {
        savedLayerIsolationSnapshot2D = new Set(hiddenLayers);
      }
      hiddenLayers.clear();
      for (const lyr of cadScene.layers) {
        if (lyr?.name && !keepLayers.has(lyr.name)) {
          hiddenLayers.add(lyr.name);
        }
      }
      for (const p of (cadScene.primitives || [])) {
        if (p?.l && !keepLayers.has(p.l)) {
          hiddenLayers.add(p.l);
        }
      }
      if (cadScene.primitives) _marqueeBoundsCache2D.delete(cadScene.primitives);
      syncLayerIsolationButtons2D();
      renderLayerPanel();
      draw2DScene();
      setAlert(
        `🎯 已隔离选中层 [${Array.from(keepLayers).join(", ")}]（隐藏其余 ${hiddenLayers.size} 个图层）；点击「👁️ 恢复图层」一键还原。`,
        "ok"
      );
      return true;
    }

    function unisolateLayers2D() {
      if (!(savedLayerIsolationSnapshot2D instanceof Set)) {
        setAlert("当前未处于图层隔离状态，无需恢复。", "warn");
        return false;
      }
      const restored = savedLayerIsolationSnapshot2D;
      savedLayerIsolationSnapshot2D = null;
      hiddenLayers.clear();
      for (const name of restored) hiddenLayers.add(name);
      if (cadScene?.primitives) _marqueeBoundsCache2D.delete(cadScene.primitives);
      syncLayerIsolationButtons2D();
      renderLayerPanel();
      draw2DScene();
      setAlert("👁️ 已恢复隔离前的图层显隐状态 (LAYUNISO)。", "ok");
      return true;
    }

    function renderLayerPanel() {
      const panel = document.getElementById("layerPanel");
      if (!cadScene) { panel.innerHTML = "<span style='color:var(--muted)'>暂无图层</span>"; return; }
      const q = (typeof layerFilterText2D === "string" ? layerFilterText2D : "").trim().toLowerCase();
      const allLayers = Array.isArray(cadScene.layers) ? cadScene.layers : [];
      const canTrackSeeded = typeof _seededOffLayersScenes2D !== "undefined" && _seededOffLayersScenes2D instanceof WeakSet;
      const userShownSet = (typeof userShownOffLayers2D !== "undefined" && userShownOffLayers2D instanceof Set)
        ? userShownOffLayers2D
        : null;
      if (!canTrackSeeded || !_seededOffLayersScenes2D.has(cadScene)) {
        for (const l of allLayers) {
          if (l?.name && (Boolean(l.is_off) || Boolean(l.is_frozen)) && !(userShownSet && userShownSet.has(l.name))) {
            hiddenLayers.add(l.name);
          }
        }
        if (canTrackSeeded) _seededOffLayersScenes2D.add(cadScene);
      }
      const visibleLayers = allLayers.filter(l => !hiddenLayers.has(l.name));
      const soloName = visibleLayers.length === 1 && allLayers.length > 1 ? visibleLayers[0].name : null;
      const hasIso = typeof savedLayerIsolationSnapshot2D !== "undefined" && savedLayerIsolationSnapshot2D instanceof Set;
      if (typeof syncLayerIsolationBannerDOM2D === "function") syncLayerIsolationBannerDOM2D();
      const isoBannerHtml = hasIso
        ? `<button type="button" id="layerPanelIsoBanner2D" data-action="unisolate-layer" style="width:100%;margin-bottom:4px;padding:5px 8px;border-radius:6px;font-size:11.5px;font-weight:700;cursor:pointer;background:rgba(245,158,11,0.2);color:#fcd34d;border:1px solid rgba(245,158,11,0.65);text-align:left;">🎯 已隔离图层 ${Math.max(1, visibleLayers.length)} 个 · 点击恢复全部图层 (LAYUNISO)</button>`
        : "";
      panel.innerHTML = `
        <div class="lyr-controls">
          ${isoBannerHtml}
          <div style="font-weight:700;color:var(--accent);">图层显隐控制 (${visibleLayers.length}/${allLayers.length})</div>
          <input type="text" id="layerSearch2D" placeholder="搜索图层名..." value="${esc(typeof layerFilterText2D === "string" ? layerFilterText2D : "")}" aria-label="搜索图层" />
          <div class="row" style="gap:4px;">
            <button type="button" class="ghost" id="btnLayersShowAll">全显</button>
            <button type="button" class="ghost" id="btnLayersHideAll">全隐</button>
            <button type="button" class="ghost" id="btnLayersInvert">反选</button>
          </div>
          <div class="row" style="gap:4px;">
            <button type="button" class="ghost ${hasIso ? "active" : ""}" data-action="isolate-layer" title="隐藏非选中图元所在图层 (LAYISO)">🎯 隔离选中层</button>
            <button type="button" class="ghost ${hasIso ? "active" : ""}" data-action="unisolate-layer" ${hasIso ? "" : "disabled"} title="还原隔离前的图层状态 (LAYUNISO)">👁️ 恢复图层</button>
          </div>
        </div>`;
      const searchEl = panel.querySelector?.("#layerSearch2D");
      if (searchEl && typeof searchEl.addEventListener === "function") {
        searchEl.addEventListener("input", e => {
          layerFilterText2D = e.target.value;
          renderLayerPanel();
          const refreshed = document.getElementById("layerSearch2D");
          if (refreshed?.focus) {
            refreshed.focus();
            refreshed.setSelectionRange?.(layerFilterText2D.length, layerFilterText2D.length);
          }
        });
      }
      const btnAll = panel.querySelector?.("#btnLayersShowAll");
      if (btnAll) btnAll.onclick = () => {
        if (typeof savedLayerIsolationSnapshot2D !== "undefined") savedLayerIsolationSnapshot2D = null;
        hiddenLayers.clear();
        if (userShownSet) {
          allLayers.forEach(l => { if (l?.name && (Boolean(l.is_off) || Boolean(l.is_frozen))) userShownSet.add(l.name); });
        }
        if (typeof syncLayerIsolationButtons2D === "function") syncLayerIsolationButtons2D();
        renderLayerPanel();
        draw2DScene();
      };
      const btnNone = panel.querySelector?.("#btnLayersHideAll");
      if (btnNone) btnNone.onclick = () => {
        if (typeof savedLayerIsolationSnapshot2D !== "undefined") savedLayerIsolationSnapshot2D = null;
        allLayers.forEach(l => hiddenLayers.add(l.name));
        if (userShownSet) userShownSet.clear();
        if (typeof syncLayerIsolationButtons2D === "function") syncLayerIsolationButtons2D();
        renderLayerPanel();
        draw2DScene();
      };
      const btnInv = panel.querySelector?.("#btnLayersInvert");
      if (btnInv) btnInv.onclick = () => {
        allLayers.forEach(l => {
          if (hiddenLayers.has(l.name)) {
            hiddenLayers.delete(l.name);
            if (userShownSet && (Boolean(l.is_off) || Boolean(l.is_frozen))) userShownSet.add(l.name);
          } else {
            hiddenLayers.add(l.name);
            if (userShownSet) userShownSet.delete(l.name);
          }
        });
        renderLayerPanel();
        draw2DScene();
      };
      allLayers.forEach(l => {
        if (q && !String(l.name || "").toLowerCase().includes(q)) return;
        const row = document.createElement("label");
        row.className = "lyr-item";
        const checked = !hiddenLayers.has(l.name) ? "checked" : "";
        const rawDotColor = String((darkCadTheme ? l.hex_dark : l.hex_light) || "").trim();
        const dotColor = /^(?:#[0-9a-fA-F]{3,8}|rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\))$/.test(rawDotColor)
          ? rawDotColor
          : "#94a3b8";
        const isSolo = soloName === l.name;
        const stateTag = l.is_frozen ? " [冻]" : (l.is_off ? " [关]" : "");
        row.innerHTML = `<input type="checkbox" ${checked} /> <span class="color-dot" style="background:${esc(dotColor)}"></span> <span>${esc(l.name)}${esc(stateTag)} (${esc(l.count)})</span><button type="button" class="lyr-solo ${isSolo ? "active" : ""}" title="${isSolo ? "恢复全部图层" : "仅显示该图层 (孤立)"}">${isSolo ? "恢复" : "孤立"}</button>`;
        const cb = row.querySelector("input");
        if (cb) cb.onchange = e => {
          if (e.target.checked) {
            hiddenLayers.delete(l.name);
            if (userShownSet && (Boolean(l.is_off) || Boolean(l.is_frozen))) userShownSet.add(l.name);
          } else {
            hiddenLayers.add(l.name);
            if (userShownSet) userShownSet.delete(l.name);
          }
          renderLayerPanel();
          draw2DScene();
        };
        const soloBtn = row.querySelector(".lyr-solo");
        if (soloBtn) soloBtn.onclick = e => {
          e.preventDefault();
          e.stopPropagation();
          if (soloName === l.name) {
            hiddenLayers.clear();
            if (userShownSet) userShownSet.clear();
            allLayers.forEach(other => {
              if (other?.name && (Boolean(other.is_off) || Boolean(other.is_frozen))) {
                hiddenLayers.add(other.name);
              }
            });
          } else {
            hiddenLayers.clear();
            if (userShownSet) {
              userShownSet.clear();
              if (Boolean(l.is_off) || Boolean(l.is_frozen)) userShownSet.add(l.name);
            }
            allLayers.forEach(other => { if (other.name !== l.name) hiddenLayers.add(other.name); });
          }
          renderLayerPanel();
          draw2DScene();
        };
        panel.appendChild(row);
      });
    }

    // 2D Canvas Wheel Zoom, Marquee Box Selection & Drag Pan
