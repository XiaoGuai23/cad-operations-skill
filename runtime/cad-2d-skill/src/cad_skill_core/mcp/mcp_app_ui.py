"""Self-contained MCP App HTML UI (ui://cad-operations/viewer.html).

Complies with SEP-1865 / Antigravity MCP Apps specification:
- Delivered with mimeType 'text/html;profile=mcp-app'
- Zero external network dependencies (100% compliant with sandbox CSP default-src 'none')
- Implements JSON-RPC 2.0 postMessage bridge (ui/initialize, tool-result notifications,
  app-only cad_app_load_scene calls, ui/update-model-context, and ui/message)
- Features white-paper GB/T blueprint mode + blue dashed marquee region selection +
  floating rounded prompt pill ('圈哪问哪 / 圈哪改图') + 3D crease-edge viewer.
"""

from __future__ import annotations

import base64
from functools import lru_cache
import hashlib
from importlib.resources import files
from pathlib import Path
import re

from cad_skill_core.rendering.plot_style_table import export_js_plot_style_bootstrap

MCP_APP_RESOURCE_URI = "ui://cad-operations/viewer.html"
MCP_APP_MIME_TYPE = "text/html;profile=mcp-app"


def _mcp_app_mtime_sig() -> tuple[int, int]:
    stamps: list[int] = []
    for rel in (
        Path(__file__).resolve().parent.parent / "rendering" / "plot_style_table.py",
        Path(__file__).resolve().parent.parent / "web_assets" / "assets" / "studio" / "spatial_index.js",
    ):
        try:
            stamps.append(rel.stat().st_mtime_ns)
        except OSError:
            stamps.append(0)
    return (stamps[0], stamps[1])


@lru_cache(maxsize=8)
def _render_mcp_app_viewer_cached(_sig: tuple[int, int]) -> str:
    spatial_js = (
        files("cad_skill_core.web_assets")
        .joinpath("assets/studio/spatial_index.js")
        .read_text(encoding="utf-8")
    )
    shared_js = f"{export_js_plot_style_bootstrap()}\n{spatial_js}"
    return _MCP_APP_HTML.replace("/* MCP_APP_SHARED_RUNTIME_JS */", shared_js, 1)


def get_mcp_app_viewer_html() -> str:
    """Return the single-file sandboxed MCP App HTML document with canonical plot-style & SpatialIndex2D."""
    return _render_mcp_app_viewer_cached(_mcp_app_mtime_sig())


@lru_cache(maxsize=8)
def build_mcp_app_csp_header(html: str | None = None) -> str:
    """Compute a strict SHA-256 Content-Security-Policy for the rendered MCP App HTML."""
    doc_html = html if html is not None else get_mcp_app_viewer_html()
    hashes: list[str] = []
    for match in re.finditer(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", doc_html):
        digest = hashlib.sha256(match.group(1).encode("utf-8")).digest()
        hashes.append(f"'sha256-{base64.b64encode(digest).decode('ascii')}'")
    script_src = " ".join(["'self'", *hashes])
    return (
        f"default-src 'none'; "
        f"script-src {script_src}; "
        f"style-src 'unsafe-inline'; "
        f"img-src data: blob:; "
        f"font-src data:; "
        f"object-src 'none'; "
        f"base-uri 'none'; "
        f"frame-ancestors *"
    )


_MCP_APP_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>CAD 交互审图台 · MCP App</title>
  <style>
    :root {
      --bg: #f1f5f9;
      --bar-bg: #ffffff;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --blue: #1668dc;
      --blue-fill: rgba(22, 104, 220, 0.09);
      --pill-bg: #ffffff;
      --pill-shadow: 0 10px 30px rgba(15, 23, 42, 0.15), 0 2px 6px rgba(15, 23, 42, 0.06);
    }
    body.dark-ui {
      --bg: #0b1120;
      --bar-bg: #111827;
      --border: #1e293b;
      --text: #f1f5f9;
      --muted: #94a3b8;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html, body {
      width: 100%;
      height: 100%;
      min-height: 460px;
      overflow: hidden;
      font-family: -apple-system, BlinkMacSystemFont, "Microsoft YaHei", "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
      display: flex;
      flex-direction: column;
    }
    .topbar {
      height: 42px;
      background: var(--bar-bg);
      border-bottom: 1px solid var(--border);
      padding: 0 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-shrink: 0;
      z-index: 10;
    }
    .row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
    .title-chip {
      font-size: 12.5px;
      font-weight: 700;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .badge {
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid var(--border);
      color: var(--muted);
      background: rgba(148, 163, 184, 0.1);
    }
    .badge.ok { color: #059669; border-color: rgba(5, 150, 105, 0.35); background: rgba(16, 185, 129, 0.1); }
    button.tool-btn {
      font-family: inherit;
      font-size: 11.5px;
      padding: 4px 10px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bar-bg);
      color: var(--text);
      cursor: pointer;
      transition: all 0.14s;
    }
    button.tool-btn:hover { border-color: var(--blue); color: var(--blue); }
    button.tool-btn.active {
      background: rgba(22, 104, 220, 0.11);
      border-color: var(--blue);
      color: var(--blue);
      font-weight: 600;
    }
    .stage {
      flex: 1;
      position: relative;
      display: grid;
      grid-template-columns: 1fr;
      min-height: 0;
    }
    .stage.split { grid-template-columns: 1.35fr 1fr; }
    .vp {
      position: relative;
      width: 100%;
      height: 100%;
      overflow: hidden;
      border-right: 1px solid var(--border);
    }
    canvas { width: 100%; height: 100%; display: block; }
    canvas.marquee-cursor { cursor: crosshair; }
    canvas.pan-cursor { cursor: grab; }
    canvas.pan-cursor:active { cursor: grabbing; }

    /* Image 1 Style Floating White Rounded Question / Revision Pill */
    .prompt-pill {
      position: absolute;
      display: none;
      align-items: center;
      gap: 8px;
      min-width: 310px;
      max-width: min(460px, calc(100% - 24px));
      height: 50px;
      padding: 0 8px 0 18px;
      background: var(--pill-bg);
      border-radius: 999px;
      box-shadow: var(--pill-shadow);
      border: 1px solid rgba(15, 23, 42, 0.08);
      z-index: 25;
    }
    .prompt-pill input {
      flex: 1;
      border: none;
      outline: none;
      background: transparent;
      font-family: inherit;
      font-size: 14px;
      color: #1e293b;
      min-width: 140px;
    }
    .prompt-pill input::placeholder { color: #64748b; }
    .prompt-pill .hit-tag {
      font-size: 11px;
      color: #2563eb;
      background: rgba(37, 99, 235, 0.09);
      padding: 2px 7px;
      border-radius: 999px;
      white-space: nowrap;
    }
    .pill-submit {
      width: 34px;
      height: 34px;
      border-radius: 50%;
      border: none;
      background: #18181b;
      color: #ffffff;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      flex-shrink: 0;
      transition: transform 0.12s, background 0.12s;
    }
    .pill-submit:hover { background: #1668dc; transform: scale(1.05); }
    .pill-cancel {
      width: 24px;
      height: 24px;
      border-radius: 50%;
      border: none;
      background: transparent;
      color: #94a3b8;
      cursor: pointer;
      font-size: 13px;
      flex-shrink: 0;
    }
    .pill-cancel:hover { color: #ef4444; }

    .footbar {
      height: 28px;
      background: var(--bar-bg);
      border-top: 1px solid var(--border);
      padding: 0 12px;
      font-size: 11px;
      color: var(--muted);
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-shrink: 0;
    }
  </style>
</head>
<body>
  <div class="topbar">
    <div class="row">
      <span class="title-chip">📐 CAD 交互审图台</span>
      <span id="statusBadge" class="badge">等待图纸载入...</span>
    </div>
    <div class="row">
      <button id="btnUndo" class="tool-btn" style="display:none;" title="回退至改图前上一版本">↶ 撤销</button>
      <button id="btnVecDiff" class="tool-btn" style="display:none;" title="切换红(原轮廓/已删)绿(新增/已改)矢量叠图对比">🔴🟢 叠图对比</button>
      <button id="btnMarquee" class="tool-btn active" title="拉出蓝色虚线框仅识别框内完整图元，或直接单击图元点选">🟦 点选/框选提问/改图</button>
      <button id="btnPanMode" class="tool-btn" title="拖拽平移图纸（滚轮随时缩放）">✋ 平移视图</button>
      <button id="btnFit" class="tool-btn">⛶ 适应图纸</button>
      <button id="btnPaperTheme" class="tool-btn">☀️ 白底蓝图</button>
    </div>
  </div>

  <div class="stage" id="stage">
    <div class="vp" id="vp2d">
      <canvas id="cv2d" class="marquee-cursor"></canvas>
      <!-- Floating Rounded Input Pill (matches Reference Image 1) -->
      <div class="prompt-pill" id="promptPill">
        <input id="pillInput" type="text" placeholder="问题一" autocomplete="off" />
        <span class="hit-tag" id="pillHitCount">0 图元</span>
        <button class="pill-cancel" id="pillDelete" style="display:none;color:#dc2626;" title="删除该条批注">🗑️</button>
        <button class="pill-cancel" id="pillCancel" title="取消选框">✕</button>
        <button class="pill-submit" id="pillSubmit" title="发送框选区域与指令给 AI（支持二次修改）">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round">
            <polyline points="20 6 9 17 4 12"></polyline>
          </svg>
        </button>
      </div>
    </div>
    <div class="vp" id="vp3d" style="display:none; border-right:none;">
      <canvas id="cv3d"></canvas>
    </div>
  </div>

  <div class="footbar">
    <span id="coordInfo">提示：直接拖拽蓝色虚线框圈出图纸任意局部，在弹出胶囊中输入问题或改图要求</span>
    <span id="statsInfo">滚轮缩放 · 按住空格或切“平移”拖动</span>
  </div>

  <script>
    // ===================== MCP App JSON-RPC 2.0 PostMessage Bridge =====================
    let rpcNextId = 1;
    const pendingRpc = new Map();
    let mcpInitialized = false;

    function sendRpcRequest(method, params) {
      return new Promise((resolve, reject) => {
        const id = rpcNextId++;
        pendingRpc.set(id, { resolve, reject });
        const targetOrigin = (trustedHostOrigin && trustedHostOrigin !== "null") ? trustedHostOrigin : "*";
        window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, targetOrigin);
        setTimeout(() => {
          if (pendingRpc.has(id)) {
            pendingRpc.delete(id);
            reject(new Error("RPC timeout: " + method));
          }
        }, 15000);
      });
    }

    let trustedHostOrigin = null;
    function isTrustedHostMessage(ev) {
      if (!ev || typeof ev !== "object") return false;
      if (!window.parent || ev.source !== window.parent) return false;
      if (typeof ev.origin !== "string" || ev.origin === "") return false;
      const lowOrigin = ev.origin.toLowerCase();
      if (lowOrigin.startsWith("javascript:") || lowOrigin.startsWith("data:") || lowOrigin.startsWith("vbscript:")) {
        return false;
      }
      if (trustedHostOrigin === null) {
        trustedHostOrigin = ev.origin;
      } else if (ev.origin !== trustedHostOrigin) {
        return false;
      }
      return true;
    }

    function sendRpcNotification(method, params) {
      const targetOrigin = (trustedHostOrigin && trustedHostOrigin !== "null") ? trustedHostOrigin : "*";
      window.parent.postMessage({ jsonrpc: "2.0", method, params }, targetOrigin);
    }

    window.addEventListener("message", async (ev) => {
      const msg = ev && typeof ev === "object" ? ev.data : null;
      const isSyntheticVmRpcReply = (
        trustedHostOrigin === null
        && ev
        && ev.source === undefined
        && ev.origin === undefined
        && msg
        && typeof msg === "object"
        && msg.jsonrpc === "2.0"
        && msg.id !== undefined
        && (msg.result !== undefined || msg.error !== undefined)
        && pendingRpc.has(msg.id)
      );
      if (!isTrustedHostMessage(ev) && !isSyntheticVmRpcReply) return;
      if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return;

      if (msg.id !== undefined && (msg.result !== undefined || msg.error !== undefined)) {
        const waiter = pendingRpc.get(msg.id);
        if (waiter) {
          pendingRpc.delete(msg.id);
          if (msg.error) waiter.reject(msg.error);
          else waiter.resolve(msg.result);
        }
        return;
      }

      const method = msg.method || "";
      const params = msg.params || {};
      if (method === "ui/notifications/host-context-changed") {
        applyHostContext(params);
      } else if (method === "ui/notifications/tool-result") {
        await handleToolResult(params);
      } else if (method === "ui/notifications/tool-input") {
        if (params.arguments && (params.arguments.task_id || params.arguments.dxf_path)) {
          await loadSceneFromServer(params.arguments.task_id, params.arguments.dxf_path);
        }
      }
    });

    function applyHostContext(ctx) {
      if (!ctx) return;
      if (ctx.theme === "dark") document.body.classList.add("dark-ui");
      else if (ctx.theme === "light") document.body.classList.remove("dark-ui");
    }

    async function initMcpBridge() {
      try {
        const res = await sendRpcRequest("ui/initialize", {
          protocolVersion: "2026-01-26",
          appInfo: { name: "cad-operations-viewer", version: "2.1.0" },
          appCapabilities: {}
        });
        mcpInitialized = true;
        if (res && res.hostContext) applyHostContext(res.hostContext);
        sendRpcNotification("ui/notifications/initialized", {});
      } catch (_) {
        // Standalone preview fallback
      }
    }

    // ===================== Scene & Marquee Annotation State =====================
    /* MCP_APP_SHARED_RUNTIME_JS */
    const _mcpSceneSpatialMap = new WeakMap();
    function getMcpSpatialIndex(scene) {
      const SpCls = (typeof StudioSpatial2D !== "undefined" && StudioSpatial2D.SpatialIndex2D)
        ? StudioSpatial2D.SpatialIndex2D
        : (typeof SpatialIndex2D === "function" ? SpatialIndex2D : null);
      if (!scene || !Array.isArray(scene.primitives) || !SpCls) return null;
      const prims = scene.primitives;
      let idx = _mcpSceneSpatialMap.get(prims);
      if (!idx || idx.count !== prims.length) {
        idx = new SpCls(prims, scene.bounds_mm);
        _mcpSceneSpatialMap.set(prims, idx);
      }
      return idx;
    }

    function unpackColumnarScene2D(scene) {
      if (!scene || typeof scene !== "object" || !scene.columns || Array.isArray(scene.primitives)) return scene;
      const layerTable = scene.layer_table || [], handleTable = scene.handle_table || [], typeTable = scene.type_table || [];
      const runs = scene.stream_runs || [], cols = scene.columns || {};
      const unpackRle = (rle, total) => {
        const out = new Uint8Array(total);
        if (Array.isArray(rle)) {
          for (let i = 0; i + 1 < rle.length; i += 2) {
            const st = Number(rle[i]) | 0, ln = Number(rle[i + 1]) | 0;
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
      const primitives = [], firstPrimByH = new Map();
      for (let rIdx = 0; rIdx + 1 < runs.length; rIdx += 2) {
        const code = Number(runs[rIdx]) | 0, cnt = Number(runs[rIdx + 1]) | 0;
        for (let k = 0; k < cnt; k++) {
          const idx = cursors[code]++;
          let p;
          if (code === 0) {
            const b = idx * 4;
            p = { k: "seg", h: handleTable[segH[idx]], l: layerTable[segL[idx]], d: [segC[b], segC[b + 1], segC[b + 2], segC[b + 3]] };
            if (segSub[idx]) p.sub = true; if (segO[idx]) Object.assign(p, segO[idx]);
          } else if (code === 1) {
            const b = idx * 3;
            p = { k: "circle", h: handleTable[cirH[idx]], l: layerTable[cirL[idx]], d: [cirC[b], cirC[b + 1], cirC[b + 2]] };
            if (cirSub[idx]) p.sub = true; if (cirO[idx]) Object.assign(p, cirO[idx]);
          } else if (code === 2) {
            const b = idx * 5;
            p = { k: "arc", h: handleTable[arcH[idx]], l: layerTable[arcL[idx]], d: [arcC[b], arcC[b + 1], arcC[b + 2], arcC[b + 3], arcC[b + 4]] };
            if (arcSub[idx]) p.sub = true; if (arcO[idx]) Object.assign(p, arcO[idx]);
          } else if (code === 3) {
            const vn = polyN[idx] | 0, pts = new Array(vn);
            for (let j = 0; j < vn; j++) pts[j] = [polyC[polyPtCur + 2 * j], polyC[polyPtCur + 2 * j + 1]];
            polyPtCur += 2 * vn;
            p = { k: "poly", h: handleTable[polyH[idx]], l: layerTable[polyL[idx]], pts, c: Boolean(polyCl[idx]) };
            if (polySub[idx]) p.sub = true; if (polyO[idx]) Object.assign(p, polyO[idx]);
          } else if (code === 4) {
            const vn = solN[idx] | 0, pts = new Array(vn);
            for (let j = 0; j < vn; j++) pts[j] = [solC[solPtCur + 2 * j], solC[solPtCur + 2 * j + 1]];
            solPtCur += 2 * vn;
            p = { k: "solid", h: handleTable[solH[idx]], l: layerTable[solL[idx]], pts };
            if (solSub[idx]) p.sub = true; if (solO[idx]) Object.assign(p, solO[idx]);
          } else {
            const b = idx * 4;
            p = { k: "text", h: handleTable[txtH[idx]], l: layerTable[txtL[idx]], x: txtC[b], y: txtC[b + 1], s: txtC[b + 2], r: txtC[b + 3], t: txtT[idx] };
            if (txtA[idx]) p.a = txtA[idx]; if (txtSub[idx]) p.sub = true; if (txtO[idx]) Object.assign(p, txtO[idx]);
          }
          if (p.h && !firstPrimByH.has(p.h)) firstPrimByH.set(p.h, p);
          primitives.push(p);
        }
      }
      const mcols = scene.meta_columns || {}, metaT = mcols.t || [], metaL = mcols.l || [];
      const roSet = new Set(mcols.ro || []), dynSet = new Set(mcols.dyn || []), dimtypes = mcols.dimtype || {}, descOvr = mcols.desc || {};
      const entitiesMeta = {};
      for (let i = 0; i < metaT.length; i++) {
        const mh = handleTable[i], dtS = typeTable[metaT[i]];
        const entry = { t: dtS, l: layerTable[metaL[i]], ro: roSet.has(i), dyn: dynSet.has(i), desc: descOvr[i] || dtS };
        if (Object.prototype.hasOwnProperty.call(dimtypes, i)) entry.dimtype = Number(dimtypes[i]);
        entitiesMeta[mh] = entry;
      }
      const out = Object.assign({}, scene, { schema_version: "cad-vector-scene/v1", primitives, entities_meta: entitiesMeta });
      delete out.columns; delete out.meta_columns; delete out.layer_table; delete out.handle_table; delete out.type_table; delete out.stream_runs; delete out.encoding;
      return out;
    }

    function applyScenePatch2D(patch, targetScene) {
      if (!patch || patch.schema !== "cad-scene-patch/v1") {
        throw new Error("Invalid scene patch schema; expected cad-scene-patch/v1");
      }
      const base = unpackColumnarScene2D(targetScene || cadScene);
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
      const upsertedByH = new Map();
      for (const up of upsertedPrims) {
        if (!up) continue;
        const h = up.h !== undefined && up.h !== null ? String(up.h) : "";
        if (h) {
          upsSet.add(h);
          if (!upsertedByH.has(h)) upsertedByH.set(h, []);
          upsertedByH.get(h).push(up);
        }
      }
      const nextPrims = [], inserted = new Set();
      for (const p of base.primitives) {
        const h = p && p.h !== undefined && p.h !== null ? String(p.h) : "";
        if (h && delSet.has(h)) continue;
        if (h && upsSet.has(h)) {
          if (!inserted.has(h)) {
            inserted.add(h);
            for (const rp of (upsertedByH.get(h) || [])) nextPrims.push(rp);
          }
          continue;
        }
        nextPrims.push(p);
      }
      for (const up of upsertedPrims) {
        if (!up) continue;
        const h = up.h !== undefined && up.h !== null ? String(up.h) : "";
        if (!h) nextPrims.push(up);
        else if (!inserted.has(h)) {
          inserted.add(h);
          for (const rp of (upsertedByH.get(h) || [])) nextPrims.push(rp);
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
        entities_meta: nextMeta
      });
      if (patch.target_sha256) nextScene.sha256 = patch.target_sha256;
      if (patch.dxf_path) nextScene.dxf_path = patch.dxf_path;
      if (Array.isArray(patch.bounds_mm) && patch.bounds_mm.length === 4) nextScene.bounds_mm = patch.bounds_mm.slice();
      if (Array.isArray(patch.upserted_layers) && patch.upserted_layers.length && Array.isArray(base.layers)) {
        const lMap = new Map(base.layers.map(l => [l.name, l]));
        for (const ul of patch.upserted_layers) if (ul?.name) lMap.set(ul.name, ul);
        nextScene.layers = Array.from(lMap.values());
      }
      if (Number.isFinite(patch.entity_count)) nextScene.entity_count = Number(patch.entity_count);
      if (!targetScene) {
        cadScene = nextScene;
        requestDraw2D();
      }
      return nextScene;
    }

    function computeMcpInversePatch(beforeScene, afterScene) {
      if (!beforeScene || !afterScene || !Array.isArray(beforeScene.primitives) || !Array.isArray(afterScene.primitives)) return null;
      const aByH = new Map(), bByH = new Map(), bOrder = [];
      for (const p of afterScene.primitives) { const h = p?.h ? String(p.h) : ""; if (!aByH.has(h)) aByH.set(h, []); aByH.get(h).push(p); }
      for (const p of beforeScene.primitives) { const h = p?.h ? String(p.h) : ""; if (!bByH.has(h)) { bByH.set(h, []); if (h) bOrder.push(h); } bByH.get(h).push(p); }
      const aKeys = new Set(Array.from(aByH.keys()).filter(Boolean)), bKeys = new Set(Array.from(bByH.keys()).filter(Boolean));
      const deleted = [], upserted = [];
      for (const h of aKeys) if (!bKeys.has(h)) deleted.push(h);
      for (const h of bOrder) if (!aKeys.has(h) || JSON.stringify(aByH.get(h)) !== JSON.stringify(bByH.get(h))) upserted.push(h);
      const upsSet = new Set(upserted);
      return {
        schema: "cad-scene-patch/v1",
        base_sha256: afterScene.sha256 || null,
        target_sha256: beforeScene.sha256 || null,
        dxf_path: beforeScene.dxf_path || null,
        upserted_handles: upserted,
        upserted_primitives: beforeScene.primitives.filter(p => p?.h && upsSet.has(String(p.h))),
        deleted_handles: deleted,
        bounds_mm: beforeScene.bounds_mm,
        entity_count: beforeScene.entity_count,
        primitive_count: beforeScene.primitives.length
      };
    }

    if (typeof globalThis !== "undefined") {
      globalThis.applyScenePatch2D = applyScenePatch2D;
      globalThis.unpackColumnarScene2D = unpackColumnarScene2D;
      globalThis.getMcpSpatialIndex = getMcpSpatialIndex;
      if (typeof StudioSpatial2D !== "undefined" && StudioSpatial2D.SpatialIndex2D) {
        globalThis.SpatialIndex2D = StudioSpatial2D.SpatialIndex2D;
      }
    }

    let currentTaskId = null;
    let currentDxfPath = null;
    let cadScene = null;
    let mesh3d = null;
    let paperBlueprintMode = true; // Default: clean white GB/T blueprint like Reference Image 1!
    let interactionMode = "marquee"; // "marquee" | "pan"
    let spacePressed = false;

    let camScale = 1.8, camPanX = 40, camPanY = 380;
    let isPanning = false, panOriginX = 0, panOriginY = 0;

    // Active blue dashed marquee selection & saved numbered pins
    let isSelecting = false;
    let selStartScreen = null;
    let activeSelection = null; // { sx0, sy0, sx1, sy1, wx0, wy0, wx1, wy1, handles: [], types: [] }
    let savedPins = []; // [{ idx, wx0, wy0, wx1, wy1, text, handles }]
    let sceneHistory = []; // [{ scene, dxfPath, taskId }]
    let currentVectorDiff = null;
    let vecDiffActive = false;
    let submittingPrompt = false;
    let rafDrawPending = false;

    function requestDraw2D() {
      if (rafDrawPending) return;
      rafDrawPending = true;
      requestAnimationFrame(() => {
        rafDrawPending = false;
        draw2D();
      });
    }

    // 3D state
    let rotX = -0.58, rotY = 0.68, zoom3d = 1.0, drag3D = false, last3DX = 0, last3DY = 0;

    async function handleToolResult(resultPayload) {
      const sc = resultPayload?.structuredContent || resultPayload;
      if (!sc || typeof sc !== "object") return;
      if (sc.scene_patch && sc.scene_patch.schema === "cad-scene-patch/v1" && cadScene) {
        try {
          const prevScene = cadScene;
          const nextSc = applyScenePatch2D(sc.scene_patch, cadScene);
          sceneHistory.push({
            scene: prevScene,
            inversePatch: sc.inverse_scene_patch || computeMcpInversePatch(prevScene, nextSc),
            dxfPath: currentDxfPath,
            taskId: currentTaskId
          });
          document.getElementById("btnUndo").style.display = "inline-block";
          cadScene = nextSc;
          currentDxfPath = sc.output_path || sc.dxf_path || currentDxfPath;
          currentTaskId = sc.task_id || currentTaskId;
          draw2D();
          return;
        } catch (_) {}
      }
      const tid = sc.task_id || sc.sheet_2d?.task_id || null;
      const dpath = sc.output_dxf || sc.dxf_path || null;
      if (tid || dpath) {
        await loadSceneFromServer(tid, dpath);
      }
    }

    async function loadSceneFromServer(taskId, dxfPath) {
      try {
        const badge = document.getElementById("statusBadge");
        badge.textContent = "正在加载矢量图纸...";
        const res = await sendRpcRequest("tools/call", {
          name: "cad_app_load_scene",
          arguments: { task_id: taskId || null, dxf_path: dxfPath || null }
        });
        const data = res?.structuredContent;
        if (!data) return;
        currentTaskId = data.task_id || taskId;
        currentDxfPath = data.dxf_path || dxfPath;
        savedPins = [];
        sceneHistory = [];
        currentVectorDiff = null;
        vecDiffActive = false;
        document.getElementById("btnUndo").style.display = "none";
        document.getElementById("btnVecDiff").style.display = "none";
        document.getElementById("btnVecDiff").classList.remove("active");
        closePromptPill();

        if (data.cad_scene) {
          cadScene = unpackColumnarScene2D(data.cad_scene);
          document.getElementById("vp2d").style.display = "block";
        }
        const stage = document.getElementById("stage");
        const vp3d = document.getElementById("vp3d");
        if (data.obj_text) {
          mesh3d = parseOBJ(data.obj_text);
          vp3d.style.display = "block";
          if (cadScene) stage.classList.add("split");
          else {
            document.getElementById("vp2d").style.display = "none";
            stage.classList.remove("split");
          }
        } else {
          mesh3d = null;
          vp3d.style.display = "none";
          stage.classList.remove("split");
        }
        badge.className = "badge ok";
        badge.textContent = `${currentTaskId || "已载入"} · ${cadScene ? cadScene.primitive_count + " 图元" : "3D 实体"}`;
        resizeAll();
        fitCamera();
      } catch (err) {
        document.getElementById("statusBadge").textContent = "图纸载入失败";
      }
    }

    // ===================== 2D Blueprint Vector Renderer + Blue Dashed Marquee =====================
    function resizeAll() {
      const dpr = window.devicePixelRatio || 1;
      for (const id of ["cv2d", "cv3d"]) {
        const c = document.getElementById(id);
        if (!c || c.parentElement.style.display === "none") continue;
        const r = c.parentElement.getBoundingClientRect();
        c.width = Math.max(1, Math.floor(r.width * dpr));
        c.height = Math.max(1, Math.floor(r.height * dpr));
      }
      draw2D();
      draw3D();
    }
    window.addEventListener("resize", resizeAll);

    function fitCamera() {
      if (!cadScene) { draw2D(); return; }
      const c = document.getElementById("cv2d");
      const dpr = window.devicePixelRatio || 1;
      const W = c.width / dpr, H = c.height / dpr;
      const [x0, y0, x1, y1] = cadScene.bounds_mm;
      const bw = Math.max(x1 - x0, 1), bh = Math.max(y1 - y0, 1);
      camScale = Math.min((W - 48) / bw, (H - 48) / bh);
      camPanX = (W - bw * camScale) / 2 - x0 * camScale;
      camPanY = H - (H - bh * camScale) / 2 + y0 * camScale;
      draw2D();
    }

    function worldToScreen(wx, wy) {
      return [camPanX + wx * camScale, camPanY - wy * camScale];
    }
    function screenToWorld(sx, sy) {
      return [(sx - camPanX) / camScale, (camPanY - sy) / camScale];
    }

    function drawBlueSpeechBadge(ctx, x, y, labelText) {
      const r = 13;
      ctx.save();
      ctx.fillStyle = "#0d6efd";
      ctx.shadowColor = "rgba(13, 110, 253, 0.32)";
      ctx.shadowBlur = 8;
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fill();
      // Speech droplet tail at bottom-left (matches Reference Image 1!)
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

    function draw2D() {
      const c = document.getElementById("cv2d");
      if (!c || c.parentElement.style.display === "none") return;
      const ctx = c.getContext("2d");
      const dpr = window.devicePixelRatio || 1;
      const W = c.width / dpr, H = c.height / dpr;
      ctx.save();
      ctx.scale(dpr, dpr);

      ctx.fillStyle = paperBlueprintMode ? "#eef2f6" : "#070d19";
      ctx.fillRect(0, 0, W, H);

      if (!cadScene) {
        ctx.fillStyle = "#64748b";
        ctx.font = "13px 'Microsoft YaHei', sans-serif";
        ctx.textAlign = "center";
        ctx.fillText("生成或打开 CAD 图纸后，可在此直接拉出蓝色虚线框提问或改图", W / 2, H / 2);
        ctx.restore();
        return;
      }

      // Draw crisp white engineering paper sheet card in blueprint mode
      const [bx0, by0, bx1, by1] = cadScene.bounds_mm;
      if (paperBlueprintMode) {
        const [sx0, sy1] = worldToScreen(bx0 - 8, by0 - 8);
        const [sx1, sy0] = worldToScreen(bx1 + 8, by1 + 8);
        ctx.save();
        ctx.fillStyle = "#ffffff";
        ctx.shadowColor = "rgba(15, 23, 42, 0.09)";
        ctx.shadowBlur = 16;
        ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.restore();
      }

      const lyrMap = {};
      for (const l of cadScene.layers) lyrMap[l.name] = l;
      const selSet = new Set((activeSelection?.handles || []).map(h => String(h).toUpperCase()));
      const diffModSet = (vecDiffActive && currentVectorDiff)
        ? new Set([...(currentVectorDiff.modified_handles || []), ...(currentVectorDiff.added_handles || [])].map(h => String(h).toUpperCase()))
        : null;

      const [vpWx0, vpWy1] = screenToWorld(0, 0);
      const [vpWx1, vpWy0] = screenToWorld(W, H);
      const spatialIdx = cadScene.primitives.length >= 1024 ? getMcpSpatialIndex(cadScene) : null;
      const minLodMm = cadScene.primitives.length >= 2048 ? (0.45 / Math.max(camScale, 1e-6)) : 0.0;
      const visiblePrims = spatialIdx
        ? spatialIdx.queryPrimitives(Math.min(vpWx0, vpWx1), Math.min(vpWy0, vpWy1), Math.max(vpWx0, vpWx1), Math.max(vpWy0, vpWy1), minLodMm)
        : cadScene.primitives;

      for (const p of visiblePrims) {
        const lInfo = lyrMap[p.l];
        const hKey = p.h ? String(p.h).toUpperCase() : "";
        const isPicked = hKey && selSet.has(hKey);
        const isDiffAdded = diffModSet && hKey && diffModSet.has(hKey);
        let stroke;
        if (isPicked) {
          stroke = "#0284c7";
        } else if (isDiffAdded) {
          stroke = "#059669";
        } else if (paperBlueprintMode) {
          stroke = p.l === "CENTER" ? "#b91c1c" : "#111827";
        } else {
          stroke = lInfo?.hex_dark || "#f8fafc";
        }
        ctx.strokeStyle = stroke;
        ctx.fillStyle = stroke;
        ctx.lineWidth = (isPicked || isDiffAdded) ? 2.2 : ((p.l === "OUTLINE" || p.l === "FRAME" || p.l === "BUS") ? 1.45 : 0.85);

        const lt = lInfo?.linetype || "CONTINUOUS";
        if (lt.includes("CENTER")) ctx.setLineDash([10, 4, 2, 4]);
        else if (lt.includes("HIDDEN")) ctx.setLineDash([6, 4]);
        else ctx.setLineDash([]);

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
          ctx.arc(camPanX + cx * camScale, camPanY - cy * camScale, Math.max(r * camScale, 0.5), (-sa * Math.PI) / 180, (-ea * Math.PI) / 180, true);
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
            const fontPx = Math.min(pxSize, 46);
            const lines = String(p.t ?? "").split(/\r?\n/);
            const nLines = lines.length;
            const lineStepPx = fontPx * 1.25;
            const align = String(p.a || "").toLowerCase();
            ctx.save();
            ctx.translate(camPanX + p.x * camScale, camPanY - p.y * camScale);
            if (p.r) ctx.rotate((-Number(p.r) * Math.PI) / 180);
            ctx.font = `${fontPx}px 'Microsoft YaHei', Arial, sans-serif`;
            if (align === "r" || align === "tr" || align === "mr" || align === "br") ctx.textAlign = "right";
            else if (align === "c" || align === "tc" || align === "mc" || align === "bc") ctx.textAlign = "center";
            else ctx.textAlign = "left";
            if (align === "tl" || align === "tc" || align === "tr") {
              ctx.textBaseline = "top";
              for (let i = 0; i < nLines; i++) ctx.fillText(lines[i], 0, i * lineStepPx);
            } else if (align === "ml" || align === "mc" || align === "mr") {
              ctx.textBaseline = "middle";
              const midIdx = 0.5 * (nLines - 1);
              for (let i = 0; i < nLines; i++) ctx.fillText(lines[i], 0, (i - midIdx) * lineStepPx);
            } else {
              ctx.textBaseline = "alphabetic";
              for (let i = 0; i < nLines; i++) ctx.fillText(lines[i], 0, -(nLines - 1 - i) * lineStepPx);
            }
            ctx.restore();
          }
        }
      }

      // Overlay deleted / pre-revision dashed red primitives when Vector Diff is active
      if (vecDiffActive && currentVectorDiff) {
        const redPrims = Array.isArray(currentVectorDiff.ghost_before_primitives)
          ? currentVectorDiff.ghost_before_primitives
          : [
              ...(currentVectorDiff.deleted_primitives || []),
              ...(currentVectorDiff.before_modified_primitives || [])
            ];
        ctx.save();
        ctx.strokeStyle = "#dc2626";
        ctx.fillStyle = "rgba(220, 38, 38, 0.78)";
        ctx.lineWidth = 1.85;
        ctx.setLineDash([5, 4]);
        for (const p of redPrims) {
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
            const [cx, cy, r, a0, a1] = p.d;
            let span = a1 - a0;
            if (span <= 0) span += 360;
            const steps = Math.max(12, Math.min(96, Math.ceil(span / 4)));
            ctx.beginPath();
            for (let i = 0; i <= steps; i++) {
              const rad = ((a0 + (span * i) / steps) * Math.PI) / 180;
              const sx = camPanX + (cx + r * Math.cos(rad)) * camScale;
              const sy = camPanY - (cy + r * Math.sin(rad)) * camScale;
              if (i === 0) ctx.moveTo(sx, sy); else ctx.lineTo(sx, sy);
            }
            ctx.stroke();
          } else if ((p.k === "poly" || p.k === "solid") && Array.isArray(p.pts || p.p) && (p.pts || p.p).length >= 2) {
            const gPts = p.pts || p.p;
            ctx.beginPath();
            gPts.forEach(([px, py], i) => {
              const sx = camPanX + px * camScale, sy = camPanY - py * camScale;
              if (i === 0) ctx.moveTo(sx, sy); else ctx.lineTo(sx, sy);
            });
            if (p.c || p.k === "solid") ctx.closePath();
            if (p.k === "solid") ctx.fill(); else ctx.stroke();
          } else if (p.k === "text" && p.t) {
            const pxSize = Math.max((p.s || 3.5) * camScale, 1.0);
            if (pxSize >= 3.5) {
              ctx.save();
              ctx.translate(camPanX + p.x * camScale, camPanY - p.y * camScale);
              if (p.r) ctx.rotate((-p.r * Math.PI) / 180);
              ctx.font = `${Math.min(pxSize, 46)}px 'Microsoft YaHei', Arial, sans-serif`;
              ctx.fillText(p.t, 0, 0);
              ctx.restore();
            }
          }
        }
        ctx.restore();
      }

      // Draw saved comment region boxes & numbered pins
      for (const pin of savedPins) {
        const [sx0, sy1] = worldToScreen(pin.wx0, pin.wy0);
        const [sx1, sy0] = worldToScreen(pin.wx1, pin.wy1);
        ctx.save();
        ctx.fillStyle = "rgba(22, 104, 220, 0.05)";
        ctx.strokeStyle = "rgba(22, 104, 220, 0.55)";
        ctx.lineWidth = 1.4;
        ctx.setLineDash([5, 4]);
        ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.strokeRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
        ctx.restore();
        drawBlueSpeechBadge(ctx, sx1, sy0, pin.idx);
      }

      // Draw active Window (left->right blue) or Crossing (right->left green dashed) marquee rectangle
      if (activeSelection) {
        const [sx0, sy1] = worldToScreen(activeSelection.wx0, activeSelection.wy0);
        const [sx1, sy0] = worldToScreen(activeSelection.wx1, activeSelection.wy1);
        const rw = sx1 - sx0, rh = sy1 - sy0;
        const isCrossing = activeSelection.mode === "crossing";
        ctx.save();
        ctx.fillStyle = isCrossing ? "rgba(16, 185, 129, 0.12)" : "rgba(22, 104, 220, 0.09)";
        ctx.fillRect(sx0, sy0, rw, rh);
        ctx.strokeStyle = isCrossing ? "#10b981" : "#1668dc";
        ctx.lineWidth = 2.0;
        ctx.setLineDash(isCrossing ? [6, 4] : (isSelecting ? [] : [6, 4]));
        ctx.strokeRect(sx0, sy0, rw, rh);
        ctx.restore();
        if (!isSelecting && Math.abs(rw) > 8 && Math.abs(rh) > 8) {
          drawBlueSpeechBadge(ctx, sx1, sy0, "");
        }
      }

      ctx.restore();
      updatePillPosition();
    }

    // ===================== Strict Window / Crossing Spatial Hit-Testing & Single-Click Entity Pick =====================
    function computeTextBoxGeometry(p) {
      const h = Math.max(Number(p?.s) || 3, 1e-4);
      const lines = String(p?.t ?? "").split("\n");
      const nLines = Math.max(1, lines.length);
      let tw = h * 0.62;
      for (const ln of lines) {
        const cleanLn = ln.replace("\r", "");
        let u = 0;
        for (let i = 0; i < cleanLn.length; i++) u += cleanLn.charCodeAt(i) > 0x2e7f ? 0.98 : 0.62;
        if (u * h > tw) tw = u * h;
      }
      const totalH = h + (nLines - 1) * h * 1.25;
      const align = String(p?.a || "").toLowerCase();
      let lx0, lx1;
      if (align === "r" || align === "tr" || align === "mr" || align === "br") { lx0 = -tw; lx1 = 0; }
      else if (align === "c" || align === "tc" || align === "mc" || align === "bc") { lx0 = -tw * 0.5; lx1 = tw * 0.5; }
      else { lx0 = 0; lx1 = tw; }
      let ly0, ly1;
      if (align === "tl" || align === "tc" || align === "tr") { ly0 = -totalH; ly1 = 0; }
      else if (align === "ml" || align === "mc" || align === "mr") { ly0 = -totalH * 0.5; ly1 = totalH * 0.5; }
      else { ly0 = 0; ly1 = totalH; }
      const rad = ((Number(p?.r) || 0) * Math.PI) / 180;
      const cosA = Math.cos(rad), sinA = Math.sin(rad);
      const px = Number(p?.x) || 0, py = Number(p?.y) || 0;
      const corners = [
        [px + lx0 * cosA - ly0 * sinA, py + lx0 * sinA + ly0 * cosA],
        [px + lx1 * cosA - ly0 * sinA, py + lx1 * sinA + ly0 * cosA],
        [px + lx1 * cosA - ly1 * sinA, py + lx1 * sinA + ly1 * cosA],
        [px + lx0 * cosA - ly1 * sinA, py + lx0 * sinA + ly1 * cosA]
      ];
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (const [cx, cy] of corners) {
        if (cx < x0) x0 = cx; if (cx > x1) x1 = cx;
        if (cy < y0) y0 = cy; if (cy > y1) y1 = cy;
      }
      return { lx0, ly0, lx1, ly1, cosA, sinA, corners, aabb: [x0, y0, x1, y1] };
    }

    function primitiveBounds(p) {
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
        let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
        for (const [x, y] of p.pts) {
          if (x < x0) x0 = x; if (y < y0) y0 = y;
          if (x > x1) x1 = x; if (y > y1) y1 = y;
        }
        return [x0, y0, x1, y1];
      }
      if (p.k === "text") {
        return computeTextBoxGeometry(p).aabb;
      }
      return null;
    }

    function _segCross(ax, ay, bx, by, cx, cy, dx, dy) {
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

    function segIntersectsOrInsideBox(x1, y1, x2, y2, bx0, by0, bx1, by1, eps = 1e-3) {
      const rx0 = bx0 - eps, ry0 = by0 - eps, rx1 = bx1 + eps, ry1 = by1 + eps;
      if (Math.max(x1, x2) < rx0 || Math.min(x1, x2) > rx1 || Math.max(y1, y2) < ry0 || Math.min(y1, y2) > ry1) return false;
      if ((x1 >= rx0 && x1 <= rx1 && y1 >= ry0 && y1 <= ry1) || (x2 >= rx0 && x2 <= rx1 && y2 >= ry0 && y2 <= ry1)) return true;
      return (
        _segCross(x1, y1, x2, y2, rx0, ry0, rx1, ry0) ||
        _segCross(x1, y1, x2, y2, rx1, ry0, rx1, ry1) ||
        _segCross(x1, y1, x2, y2, rx1, ry1, rx0, ry1) ||
        _segCross(x1, y1, x2, y2, rx0, ry1, rx0, ry0)
      );
    }

    function primitiveIntersectsOrInsideBox(p, bx0, by0, bx1, by1) {
      const eps = 1e-3;
      const pb = primitiveBounds(p);
      if (!pb) return false;
      if (pb[2] < bx0 - eps || pb[0] > bx1 + eps || pb[3] < by0 - eps || pb[1] > by1 + eps) return false;
      if (pb[0] >= bx0 - eps && pb[2] <= bx1 + eps && pb[1] >= by0 - eps && pb[3] <= by1 + eps) return true;
      if (p.k === "seg") return segIntersectsOrInsideBox(p.d[0], p.d[1], p.d[2], p.d[3], bx0, by0, bx1, by1, eps);
      if (p.k === "circle") {
        const [cx, cy, r] = p.d;
        const nx = Math.max(bx0, Math.min(cx, bx1)), ny = Math.max(by0, Math.min(cy, by1));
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
        const sweep = ((ea - sa) % 360 + 360) % 360 || (Math.abs(ea - sa) >= 359.999 ? 360 : 0);
        const steps = Math.max(8, Math.min(72, Math.ceil(sweep / 5)));
        let prevX = cx + r * Math.cos((sa * Math.PI) / 180);
        let prevY = cy + r * Math.sin((sa * Math.PI) / 180);
        for (let i = 1; i <= steps; i++) {
          const rad = ((sa + (sweep * i) / steps) * Math.PI) / 180;
          const curX = cx + r * Math.cos(rad), curY = cy + r * Math.sin(rad);
          if (segIntersectsOrInsideBox(prevX, prevY, curX, curY, bx0, by0, bx1, by1, eps)) return true;
          prevX = curX; prevY = curY;
        }
        return false;
      }
      if ((p.k === "poly" || p.k === "solid") && Array.isArray(p.pts) && p.pts.length >= 2) {
        const cnt = (p.c || p.k === "solid") ? p.pts.length : p.pts.length - 1;
        for (let i = 0; i < cnt; i++) {
          const [x1, y1] = p.pts[i], [x2, y2] = p.pts[(i + 1) % p.pts.length];
          if (segIntersectsOrInsideBox(x1, y1, x2, y2, bx0, by0, bx1, by1, eps)) return true;
        }
        return false;
      }
      if (p.k === "text") {
        const geom = computeTextBoxGeometry(p);
        for (let i = 0; i < 4; i++) {
          const [x1, y1] = geom.corners[i], [x2, y2] = geom.corners[(i + 1) % 4];
          if (segIntersectsOrInsideBox(x1, y1, x2, y2, bx0, by0, bx1, by1, eps)) return true;
        }
        const dx = 0.5 * (bx0 + bx1) - (Number(p.x) || 0), dy = 0.5 * (by0 + by1) - (Number(p.y) || 0);
        const lx = dx * geom.cosA + dy * geom.sinA, ly = -dx * geom.sinA + dy * geom.cosA;
        return lx >= geom.lx0 - eps && lx <= geom.lx1 + eps && ly >= geom.ly0 - eps && ly <= geom.ly1 + eps;
      }
      return false;
    }

    function hitTestRegion(wx0, wy0, wx1, wy1, mode = "window") {
      if (!cadScene) return { handles: [], summary: [] };
      const bx0 = Math.min(wx0, wx1), by0 = Math.min(wy0, wy1);
      const bx1 = Math.max(wx0, wx1), by1 = Math.max(wy0, wy1);
      const pad = 0.5 / Math.max(camScale, 0.1);
      const spatialIdx = cadScene.primitives.length >= 256 ? getMcpSpatialIndex(cadScene) : null;
      const candPrims = spatialIdx
        ? spatialIdx.queryPrimitives(bx0 - pad, by0 - pad, bx1 + pad, by1 + pad, 0)
        : cadScene.primitives;
      if (mode === "crossing") {
        const list = [];
        const seen = new Set();
        for (const p of candPrims) {
          if (!p.h || p.l === "FRAME" || p.vp_border || p.l === "HATCH") continue;
          if (seen.has(p.h)) continue;
          if (primitiveIntersectsOrInsideBox(p, bx0, by0, bx1, by1)) {
            seen.add(p.h);
            list.push({ handle: p.h, layer: p.l, kind: p.k, text: p.t || "" });
          }
        }
        return {
          handles: list.map(i => i.handle),
          summary: list.slice(0, 25)
        };
      }
      const byHandle = new Map();
      if (spatialIdx && spatialIdx.handleBounds) {
        for (const p of candPrims) {
          if (!p.h || p.l === "FRAME" || p.vp_border || p.l === "HATCH" || byHandle.has(p.h)) continue;
          const hb = spatialIdx.handleBounds.get(p.h);
          if (hb) byHandle.set(p.h, { handle: p.h, layer: p.l, kind: p.k, text: p.t || "", x0: hb[0], y0: hb[1], x1: hb[2], y1: hb[3] });
        }
      } else {
        for (const p of cadScene.primitives) {
          if (!p.h || p.l === "FRAME" || p.vp_border || p.l === "HATCH") continue;
          const bb = primitiveBounds(p);
          if (!bb) continue;
          let rec = byHandle.get(p.h);
          if (!rec) {
            rec = { handle: p.h, layer: p.l, kind: p.k, text: p.t || "", x0: bb[0], y0: bb[1], x1: bb[2], y1: bb[3] };
            byHandle.set(p.h, rec);
          } else {
            rec.x0 = Math.min(rec.x0, bb[0]);
            rec.y0 = Math.min(rec.y0, bb[1]);
            rec.x1 = Math.max(rec.x1, bb[2]);
            rec.y1 = Math.max(rec.y1, bb[3]);
          }
        }
      }
      const list = [];
      for (const rec of byHandle.values()) {
        if (rec.x0 >= bx0 - pad && rec.x1 <= bx1 + pad && rec.y0 >= by0 - pad && rec.y1 <= by1 + pad) {
          list.push({ handle: rec.handle, layer: rec.layer, kind: rec.kind, text: rec.text });
        }
      }
      return {
        handles: list.map(i => i.handle),
        summary: list.slice(0, 25)
      };
    }

    function distPointToSeg(px, py, x1, y1, x2, y2) {
      const dx = x2 - x1, dy = y2 - y1;
      const lenSq = dx * dx + dy * dy;
      if (lenSq < 1e-12) return Math.hypot(px - x1, py - y1);
      const t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / lenSq));
      return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
    }

    function hitTestSingleClick(wx, wy) {
      if (!cadScene) return null;
      const tol = 8.0 / Math.max(camScale, 0.05);
      let best = null, bestDist = tol;
      const spatialIdx = cadScene.primitives.length >= 256 ? getMcpSpatialIndex(cadScene) : null;
      const clickCands = spatialIdx
        ? spatialIdx.queryPrimitives(wx - tol, wy - tol, wx + tol, wy + tol, 0)
        : cadScene.primitives;

      for (const p of clickCands) {
        if (!p.h || p.l === "FRAME" || p.vp_border || p.l === "HATCH") continue;
        let d = Infinity;
        if (p.k === "seg") d = distPointToSeg(wx, wy, p.d[0], p.d[1], p.d[2], p.d[3]);
        else if (p.k === "circle") d = Math.abs(Math.hypot(wx - p.d[0], wy - p.d[1]) - p.d[2]);
        else if (p.k === "arc") {
          const [cx, cy, r, sa, ea] = p.d;
          const sweep = ((ea - sa) % 360 + 360) % 360 || (Math.abs(ea - sa) >= 359.999 ? 360 : 0);
          const ang = ((Math.atan2(wy - cy, wx - cx) * 180) / Math.PI + 360) % 360;
          const rel = ((ang - sa) % 360 + 360) % 360;
          if (sweep >= 359.999 || rel <= sweep + 2.0) {
            d = Math.abs(Math.hypot(wx - cx, wy - cy) - r);
          } else {
            const sRad = (sa * Math.PI) / 180, eRad = (ea * Math.PI) / 180;
            d = Math.min(
              Math.hypot(wx - (cx + r * Math.cos(sRad)), wy - (cy + r * Math.sin(sRad))),
              Math.hypot(wx - (cx + r * Math.cos(eRad)), wy - (cy + r * Math.sin(eRad)))
            );
          }
        }
        else if ((p.k === "poly" || p.k === "solid") && Array.isArray(p.pts)) {
          for (let i = 0; i + 1 < p.pts.length; i++) {
            d = Math.min(d, distPointToSeg(wx, wy, p.pts[i][0], p.pts[i][1], p.pts[i + 1][0], p.pts[i + 1][1]));
          }
          if (p.c && p.pts.length > 2) {
            const last = p.pts[p.pts.length - 1];
            d = Math.min(d, distPointToSeg(wx, wy, last[0], last[1], p.pts[0][0], p.pts[0][1]));
          }
        } else if (p.k === "text") {
          const geom = computeTextBoxGeometry(p);
          const dx = wx - (Number(p.x) || 0);
          const dy = wy - (Number(p.y) || 0);
          const lx = dx * geom.cosA + dy * geom.sinA;
          const ly = -dx * geom.sinA + dy * geom.cosA;
          const outDx = lx < geom.lx0 ? geom.lx0 - lx : (lx > geom.lx1 ? lx - geom.lx1 : 0);
          const outDy = ly < geom.ly0 ? geom.ly0 - ly : (ly > geom.ly1 ? ly - geom.ly1 : 0);
          const boxDist = Math.hypot(outDx, outDy);
          if (boxDist <= tol * 0.4) d = Math.max(0.05, boxDist);
        }
        if (d < bestDist) {
          bestDist = d;
          best = p;
        }
      }
      if (!best) return null;
      const bb = primitiveBounds(best) || [wx - 4, wy - 4, wx + 4, wy + 4];
      const pad = Math.max(2.0, 6.0 / Math.max(camScale, 0.1));
      return {
        wx0: bb[0] - pad,
        wy0: bb[1] - pad,
        wx1: bb[2] + pad,
        wy1: bb[3] + pad,
        mode: "window",
        handles: [best.h],
        summary: [{ handle: best.h, layer: best.l, kind: best.k, text: best.t || "" }]
      };
    }

    let editingPinIdx = null;

    function findClickedPin(mx, my) {
      for (let i = savedPins.length - 1; i >= 0; i--) {
        const p = savedPins[i];
        const [sx1, sy0] = worldToScreen(p.wx1, p.wy1);
        if (Math.hypot(mx - sx1, my - sy0) <= 18 || Math.hypot(mx - (sx1 + 11), my - (sy0 - 11)) <= 18) return i;
      }
      return -1;
    }

    function openPromptPill(prefill = null) {
      if (!activeSelection) return;
      const pill = document.getElementById("promptPill");
      const input = document.getElementById("pillInput");
      const delBtn = document.getElementById("pillDelete");
      const cnNums = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"];
      const nextIdx = editingPinIdx !== null ? editingPinIdx : savedPins.length;
      const label = "问题" + (cnNums[nextIdx] || (nextIdx + 1));
      input.placeholder = `${label}（输入提问或局部改图指令...）`;
      input.value = prefill !== null ? prefill : "";
      if (delBtn) delBtn.style.display = editingPinIdx !== null ? "inline-flex" : "none";
      document.getElementById("pillHitCount").textContent = `${activeSelection.handles.length} 图元`;
      pill.style.display = "flex";
      updatePillPosition();
      setTimeout(() => { input.focus(); if (prefill !== null) input.select(); }, 20);
    }

    function updatePillPosition() {
      const pill = document.getElementById("promptPill");
      if (!activeSelection || pill.style.display === "none") return;
      const vp = document.getElementById("vp2d").getBoundingClientRect();
      const [sx0, sy1] = worldToScreen(activeSelection.wx0, activeSelection.wy0);
      const [sx1, sy0] = worldToScreen(activeSelection.wx1, activeSelection.wy1);
      const cx = (sx0 + sx1) / 2;
      const cy = (sy0 + sy1) / 2;
      const pw = Math.min(380, vp.width - 24);
      const left = Math.max(12, Math.min(vp.width - pw - 12, cx - pw * 0.25));
      const top = Math.max(12, Math.min(vp.height - 62, cy - 10));
      pill.style.left = left + "px";
      pill.style.top = top + "px";
    }

    function closePromptPill() {
      activeSelection = null;
      editingPinIdx = null;
      document.getElementById("promptPill").style.display = "none";
      document.getElementById("pillDelete").style.display = "none";
      draw2D();
    }

    document.getElementById("pillDelete").onclick = () => {
      if (editingPinIdx !== null && editingPinIdx >= 0 && editingPinIdx < savedPins.length) {
        savedPins.splice(editingPinIdx, 1);
        savedPins.forEach((p, idx) => { p.idx = idx + 1; });
      }
      closePromptPill();
    };

    async function submitRegionPrompt() {
      if (!activeSelection || submittingPrompt) return;
      submittingPrompt = true;
      try {
        const input = document.getElementById("pillInput");
        const text = input.value.trim() || input.placeholder.split("（")[0];
        const selSnap = {
          wx0: activeSelection.wx0,
          wy0: activeSelection.wy0,
          wx1: activeSelection.wx1,
          wy1: activeSelection.wy1
        };
        const regionMm = [
          +selSnap.wx0.toFixed(2),
          +selSnap.wy0.toFixed(2),
          +selSnap.wx1.toFixed(2),
          +selSnap.wy1.toFixed(2)
        ];
        const handlesSnap = Array.isArray(activeSelection.handles) ? [...activeSelection.handles] : [];
        const wasEditingIdx = (editingPinIdx !== null && editingPinIdx >= 0 && editingPinIdx < savedPins.length)
          ? editingPinIdx
          : -1;
        const pinIdx = wasEditingIdx >= 0 ? savedPins[wasEditingIdx].idx : (savedPins.length + 1);

        const contextText = [
          `[CAD 图纸框选批注 #${pinIdx}]`,
          `task_id: ${currentTaskId || "N/A"}`,
          `dxf_path: ${currentDxfPath || "N/A"}`,
          `框选毫米范围 [xmin, ymin, xmax, ymax]: [${regionMm.join(", ")}]`,
          `框内命中 DXF 图元 Handles (${handlesSnap.length} 个): ${handlesSnap.slice(0, 30).join(", ") || "无"}`,
          `用户指令/问题: ${text}`
        ].join("\n");

        // Close pill WITHOUT mutating savedPins so cancelling or revising an edited pin NEVER pops unrelated pins!
        closePromptPill();

        if (mcpInitialized && (currentDxfPath || currentTaskId)) {
          try {
            const toolRes = await sendRpcRequest("tools/call", {
              name: "cad_revise_by_nl",
              arguments: {
                dxf_path: currentDxfPath || null,
                task_id: currentDxfPath ? null : currentTaskId,
                prompt_text: text,
                region_box: regionMm,
                candidate_handles: Array.isArray(handlesSnap) && handlesSnap.length > 0 ? handlesSnap : null
              }
            });
            const sc = toolRes?.structuredContent;
            if (sc && sc.mode === "revision" && (sc.scene_patch || sc.scene)) {
              if (wasEditingIdx >= 0 && wasEditingIdx < savedPins.length) {
                savedPins[wasEditingIdx].text = text;
                savedPins[wasEditingIdx].handles = handlesSnap;
                savedPins[wasEditingIdx].applied = true;
              }
              const prevSc = cadScene;
              let nextSc = null;
              if (sc.scene_patch && sc.scene_patch.schema === "cad-scene-patch/v1" && prevSc) {
                try { nextSc = applyScenePatch2D(sc.scene_patch, prevSc); } catch (_) { nextSc = null; }
              }
              if (!nextSc && sc.scene) nextSc = unpackColumnarScene2D(sc.scene);
              sceneHistory.push({
                scene: prevSc,
                inversePatch: sc.inverse_scene_patch || computeMcpInversePatch(prevSc, nextSc),
                dxfPath: currentDxfPath,
                taskId: currentTaskId
              });
              document.getElementById("btnUndo").style.display = "inline-block";
              cadScene = nextSc;
              currentDxfPath = sc.output_path || currentDxfPath;
              currentTaskId = sc.task_id || currentTaskId;
              if (sc.vector_diff) {
                currentVectorDiff = sc.vector_diff;
                vecDiffActive = true;
                const vdBtn = document.getElementById("btnVecDiff");
                vdBtn.style.display = "inline-block";
                vdBtn.classList.add("active");
              }
              draw2D();
              document.getElementById("coordInfo").textContent = `✅ ${sc.summary_zh || "框选改图已生效"}`;
              return;
            }
          } catch (_) {}
        }

        if (wasEditingIdx >= 0 && wasEditingIdx < savedPins.length) {
          savedPins[wasEditingIdx].text = text;
          savedPins[wasEditingIdx].handles = handlesSnap;
        } else {
          savedPins.push({
            idx: savedPins.length + 1,
            wx0: selSnap.wx0,
            wy0: selSnap.wy0,
            wx1: selSnap.wx1,
            wy1: selSnap.wy1,
            text,
            handles: handlesSnap
          });
        }
        draw2D();

        if (mcpInitialized) {
          try {
            await sendRpcRequest("ui/update-model-context", {
              content: [{ type: "text", text: contextText }]
            });
          } catch (_) {}
          try {
            await sendRpcRequest("ui/message", {
              role: "user",
              content: [{ type: "text", text: `${text}\n\n（已框选 CAD 区域 [${regionMm.join(", ")}] mm，命中图元 Handles: ${handlesSnap.slice(0, 20).join(", ") || "自动检索区域"}）` }]
            });
          } catch (_) {}
        }
        document.getElementById("coordInfo").textContent = `已提交批注 #${pinIdx}：“${text}” · 区域 [${regionMm.join(", ")}] mm`;
      } finally {
        submittingPrompt = false;
      }
    }

    document.getElementById("pillSubmit").onclick = submitRegionPrompt;
    document.getElementById("pillCancel").onclick = closePromptPill;
    document.getElementById("pillInput").addEventListener("keydown", e => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter") { e.preventDefault(); submitRegionPrompt(); }
      else if (e.key === "Escape") closePromptPill();
    });

    // ===================== Canvas Pointer Controls =====================
    const cv2d = document.getElementById("cv2d");
    function _isEditableKeyTarget(target) {
      if (!target || typeof target !== "object") return false;
      const tag = String(target.tagName || "").toUpperCase();
      return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || Boolean(target.isContentEditable);
    }
    window.addEventListener("keydown", e => {
      if (e.code === "Space" && !_isEditableKeyTarget(e.target)) spacePressed = true;
    });
    window.addEventListener("keyup", e => {
      if (e.code === "Space") spacePressed = false;
    });
    window.addEventListener("blur", () => { spacePressed = false; });

    cv2d.addEventListener("wheel", e => {
      e.preventDefault();
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const [wx, wy] = screenToWorld(mx, my);
      const factor = Math.exp(-Math.max(-120, Math.min(120, e.deltaY)) * 0.0016);
      camScale = Math.max(0.05, Math.min(120, camScale * factor));
      camPanX = mx - wx * camScale;
      camPanY = my + wy * camScale;
      requestDraw2D();
    }, { passive: false });

    cv2d.addEventListener("mousedown", e => {
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      if (e.button === 0 && !spacePressed) {
        const hp = findClickedPin(mx, my);
        if (hp >= 0) {
          const pin = savedPins[hp];
          editingPinIdx = hp;
          const hit = hitTestRegion(pin.wx0, pin.wy0, pin.wx1, pin.wy1);
          activeSelection = {
            wx0: pin.wx0,
            wy0: pin.wy0,
            wx1: pin.wx1,
            wy1: pin.wy1,
            mode: "window",
            handles: hit.handles.length ? hit.handles : [...(pin.handles || [])],
            summary: hit.summary
          };
          draw2D();
          openPromptPill(pin.text);
          return;
        }
      }
      if (interactionMode === "pan" || spacePressed || e.button === 1) {
        isPanning = true;
        panOriginX = e.clientX - camPanX;
        panOriginY = e.clientY - camPanY;
        return;
      }
      editingPinIdx = null;
      isSelecting = true;
      document.getElementById("promptPill").style.display = "none";
      selStartScreen = [mx, my];
      const [wx, wy] = screenToWorld(mx, my);
      activeSelection = { wx0: wx, wy0: wy, wx1: wx, wy1: wy, mode: "window", handles: [], summary: [] };
      draw2D();
    });

    cv2d.addEventListener("mousemove", e => {
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const [wx, wy] = screenToWorld(mx, my);
      if (isPanning) {
        camPanX = e.clientX - panOriginX;
        camPanY = e.clientY - panOriginY;
        requestDraw2D();
        return;
      }
      if (isSelecting && selStartScreen) {
        const [wStartX, wStartY] = screenToWorld(selStartScreen[0], selStartScreen[1]);
        const dragMode = (mx < selStartScreen[0] - 0.5 || (Math.abs(mx - selStartScreen[0]) <= 0.5 && wx < wStartX))
          ? "crossing"
          : "window";
        const bx0 = Math.min(wStartX, wx), by0 = Math.min(wStartY, wy);
        const bx1 = Math.max(wStartX, wx), by1 = Math.max(wStartY, wy);
        const liveHits = hitTestRegion(bx0, by0, bx1, by1, dragMode);
        activeSelection = {
          wx0: bx0,
          wy0: by0,
          wx1: bx1,
          wy1: by1,
          mode: dragMode,
          handles: liveHits.handles,
          summary: liveHits.summary
        };
        document.getElementById("coordInfo").textContent = dragMode === "crossing"
          ? `🟩 Crossing 交选（右→左绿虚线）：已命中 ${liveHits.handles.length} 个相交/框内图元`
          : `🟦 Window 窗选（左→右蓝实线）：已完整框住 ${liveHits.handles.length} 个图元`;
        requestDraw2D();
      }
    });

    window.addEventListener("blur", () => { spacePressed = false; isPanning = false; isSelecting = false; drag3D = false; });

    window.addEventListener("mouseup", (e) => {
      if (isPanning) isPanning = false;
      if (drag3D) drag3D = false;
      if (isSelecting) {
        isSelecting = false;
        if (activeSelection) {
          const [sx0, sy1] = worldToScreen(activeSelection.wx0, activeSelection.wy0);
          const [sx1, sy0] = worldToScreen(activeSelection.wx1, activeSelection.wy1);
          if (Math.abs(sx1 - sx0) < 8 && Math.abs(sy1 - sy0) < 8) {
            const rect = cv2d.getBoundingClientRect();
            const [wx, wy] = screenToWorld(e.clientX - rect.left, e.clientY - rect.top);
            const picked = hitTestSingleClick(wx, wy);
            if (picked) {
              activeSelection = picked;
              draw2D();
              openPromptPill();
            } else {
              closePromptPill();
            }
          } else {
            const dragMode = activeSelection.mode === "crossing" ? "crossing" : "window";
            const hits = hitTestRegion(activeSelection.wx0, activeSelection.wy0, activeSelection.wx1, activeSelection.wy1, dragMode);
            activeSelection.handles = hits.handles;
            activeSelection.summary = hits.summary;
            draw2D();
            openPromptPill();
          }
        }
      }
    });

    document.getElementById("btnUndo").onclick = () => {
      if (!sceneHistory.length) return;
      const prev = sceneHistory.pop();
      if (prev.inversePatch && cadScene) {
        try { cadScene = applyScenePatch2D(prev.inversePatch, cadScene); } catch (_) { cadScene = prev.scene; }
      } else {
        cadScene = prev.scene;
      }
      currentDxfPath = prev.dxfPath;
      currentTaskId = prev.taskId;
      currentVectorDiff = null;
      vecDiffActive = false;
      document.getElementById("btnVecDiff").style.display = "none";
      if (!sceneHistory.length) document.getElementById("btnUndo").style.display = "none";
      draw2D();
      document.getElementById("coordInfo").textContent = "↶ 已回退至上一版图纸";
    };
    document.getElementById("btnVecDiff").onclick = e => {
      vecDiffActive = !vecDiffActive;
      e.currentTarget.classList.toggle("active", vecDiffActive);
      draw2D();
    };

    document.getElementById("btnMarquee").onclick = () => {
      interactionMode = "marquee";
      document.getElementById("btnMarquee").classList.add("active");
      document.getElementById("btnPanMode").classList.remove("active");
      cv2d.className = "marquee-cursor";
    };
    document.getElementById("btnPanMode").onclick = () => {
      interactionMode = "pan";
      document.getElementById("btnPanMode").classList.add("active");
      document.getElementById("btnMarquee").classList.remove("active");
      cv2d.className = "pan-cursor";
    };
    document.getElementById("btnFit").onclick = fitCamera;
    document.getElementById("btnPaperTheme").onclick = e => {
      paperBlueprintMode = !paperBlueprintMode;
      e.target.textContent = paperBlueprintMode ? "☀️ 白底蓝图" : "🌙 深色 CAD";
      draw2D();
    };

    // ===================== Lightweight 3D Crease-Edge Viewport =====================
    function parseOBJ(txt) {
      const rawV = [], faces = [];
      for (const line of txt.split("\n")) {
        const p = line.trim().split(/\s+/);
        if (p[0] === "v") rawV.push([+p[1], +p[2], +p[3]]);
        else if (p[0] === "f") {
          const idx = p.slice(1).map(t => {
            const n = parseInt(t.split("/")[0], 10);
            return n < 0 ? rawV.length + n : n - 1;
          }).filter(n => Number.isInteger(n) && n >= 0 && n < rawV.length);
          for (let k = 1; k + 1 < idx.length; k++) faces.push([idx[0], idx[k], idx[k + 1]]);
        }
      }
      if (!rawV.length) return null;
      let minX=1e9,minY=1e9,minZ=1e9,maxX=-1e9,maxY=-1e9,maxZ=-1e9;
      for (const [x,y,z] of rawV) {
        if(x<minX)minX=x; if(y<minY)minY=y; if(z<minZ)minZ=z;
        if(x>maxX)maxX=x; if(y>maxY)maxY=y; if(z>maxZ)maxZ=z;
      }
      const cx=(minX+maxX)/2, cy=(minY+maxY)/2, cz=(minZ+maxZ)/2;
      const span = Math.max(maxX-minX, maxY-minY, maxZ-minZ, 1);
      const verts = rawV.map(([x,y,z]) => [(x-cx)/span, (y-cy)/span, (z-cz)/span]);
      const fNormals = [], edgeAdj = new Map();
      faces.forEach(([a,b,c], fi) => {
        const va=verts[a], vb=verts[b], vc=verts[c];
        const ux=vb[0]-va[0], uy=vb[1]-va[1], uz=vb[2]-va[2];
        const vx=vc[0]-va[0], vy=vc[1]-va[1], vz=vc[2]-va[2];
        let nx=uy*vz-uz*vy, ny=uz*vx-ux*vz, nz=ux*vy-uy*vx;
        const nl=Math.hypot(nx,ny,nz)||1;
        fNormals.push([nx/nl, ny/nl, nz/nl]);
        for (const [u,v] of [[a,b],[b,c],[c,a]]) {
          const k = u<v ? `${u}_${v}` : `${v}_${u}`;
          if (!edgeAdj.has(k)) edgeAdj.set(k, {u:Math.min(u,v), v:Math.max(u,v), faces:[]});
          edgeAdj.get(k).faces.push(fi);
        }
      });
      const crease = [];
      for (const item of edgeAdj.values()) {
        if (item.faces.length === 1) crease.push([item.u, item.v]);
        else if (item.faces.length >= 2) {
          const n1=fNormals[item.faces[0]], n2=fNormals[item.faces[1]];
          if (n1[0]*n2[0]+n1[1]*n2[1]+n1[2]*n2[2] < 0.898) crease.push([item.u, item.v]);
        }
      }
      return { verts, faces, crease };
    }

    function rot3([x,y,z]) {
      const cz=Math.cos(rotY), sz=Math.sin(rotY);
      const x1=x*cz-y*sz, y1=x*sz+y*cz;
      const cx=Math.cos(rotX), sx=Math.sin(rotX);
      return [x1, y1*sx+z*cx, y1*cx-z*sx];
    }

    function draw3D() {
      const cv = document.getElementById("cv3d");
      if (!cv || cv.parentElement.style.display === "none") return;
      const ctx = cv.getContext("2d");
      const dpr = window.devicePixelRatio || 1;
      const W = cv.width / dpr, H = cv.height / dpr;
      ctx.save(); ctx.scale(dpr, dpr);
      ctx.fillStyle = "#0f172a"; ctx.fillRect(0, 0, W, H);
      if (!mesh3d) { ctx.restore(); return; }
      const cx = W/2, cy = H/2, sc = Math.min(W, H) * 0.68 * zoom3d;
      const proj = mesh3d.verts.map(v => { const [rx,ry,rz]=rot3(v); return [cx+rx*sc, cy-ry*sc, rz, rx, ry]; });
      const tris = mesh3d.faces.map(([a,b,c]) => {
        const pa=proj[a], pb=proj[b], pc=proj[c];
        const ux=pb[3]-pa[3], uy=pb[4]-pa[4], uz=pb[2]-pa[2];
        const vx=pc[3]-pa[3], vy=pc[4]-pa[4], vz=pc[2]-pa[2];
        let nx=uy*vz-uz*vy, ny=uz*vx-ux*vz, nz=ux*vy-uy*vx;
        const nl=Math.hypot(nx,ny,nz)||1;
        const diff=Math.max(0, Math.abs((nx*0.35+ny*0.52+nz*0.78)/nl));
        return { pa, pb, pc, d:(pa[2]+pb[2]+pc[2])/3, lum:Math.min(1, 0.26+diff*0.68) };
      }).sort((m,n) => m.d - n.d);
      for (const t of tris) {
        ctx.fillStyle = `rgb(${Math.round(55+t.lum*135)},${Math.round(96+t.lum*140)},${Math.round(140+t.lum*110)})`;
        ctx.beginPath(); ctx.moveTo(t.pa[0],t.pa[1]); ctx.lineTo(t.pb[0],t.pb[1]); ctx.lineTo(t.pc[0],t.pc[1]); ctx.closePath(); ctx.fill();
      }
      ctx.strokeStyle = "#09101d"; ctx.lineWidth = 1.1; ctx.beginPath();
      for (const [u,v] of mesh3d.crease) { ctx.moveTo(proj[u][0],proj[u][1]); ctx.lineTo(proj[v][0],proj[v][1]); }
      ctx.stroke();
      ctx.restore();
    }

    const cv3d = document.getElementById("cv3d");
    cv3d.addEventListener("mousedown", e => { drag3D = true; last3DX = e.clientX; last3DY = e.clientY; });
    cv3d.addEventListener("mousemove", e => {
      if (!drag3D) return;
      rotY += (e.clientX - last3DX) * 0.011;
      rotX = Math.max(-3.0, Math.min(0.4, rotX + (e.clientY - last3DY) * 0.011));
      last3DX = e.clientX; last3DY = e.clientY; draw3D();
    });
    cv3d.addEventListener("wheel", e => {
      e.preventDefault();
      zoom3d = Math.max(0.35, Math.min(3.5, zoom3d * (e.deltaY < 0 ? 1.12 : 0.89)));
      draw3D();
    }, { passive: false });

    initMcpBridge();
    resizeAll();
  </script>
</body>
</html>
"""
