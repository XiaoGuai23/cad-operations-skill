    function renderAcceptancePanel2D(acc) {
      currentAcceptance2D = acc;
      const panel = document.getElementById("acceptancePanel2D");
      const titleEl = document.getElementById("acceptanceTitle2D");
      const body = document.getElementById("acceptanceBody2D");
      const btnCap = document.getElementById("btnCaptureAcceptanceReg");
      if (!acc || !body) return;
      const active = typeof getActiveVersionBinding2D === "function" ? getActiveVersionBinding2D() : {};
      const boundFile = acc._bound?.fileName || active.displayName || (acc.target_dxf?.path ? String(acc.target_dxf.path).split(/[\\/]/).pop() : "drawing.dxf");
      const boundVer = acc._bound?.versionLabel || active.shortVersionLabel || "v0 原图";
      const tierCode = acc.tier || "light";
      const tierText = tierCode === "delivery" ? "正式交付核验 (delivery)" : "日常改图轻量检查 (light)";
      const approved = tierCode === "delivery" && acc.status === "passed" && acc.delivery_allowed === true;
      const sourceLabel = acc.workflow?.origin === "controlled_pipeline" ? "受控制图流程"
        : acc.workflow?.origin === "external" ? "外部图纸" : "来源待核对";
      if (titleEl) {
        titleEl.textContent = `🛡️ 分级验收 · ${boundFile} · ${boundVer} · ${tierCode}`;
      }
      const selTier = document.getElementById("selAcceptanceTier");
      if (selTier) selTier.value = tierCode;
      if (btnCap?.style) btnCap.style.display = acc.status === "failed" ? "inline-block" : "none";

      const stMap = {
        passed: ["✅ 通过 (passed)", "#34d399"],
        failed: ["❌ 失败 (failed)", "#f87171"],
        pending_confirmation: ["⏳ 待确认 (pending_confirmation)", "#fbbf24"]
      };
      const [stLabel, stCol] = stMap[acc.status] || [esc(acc.status), "#cbd5e1"];
      const sm = acc.summary || {};
      const rowsHtml = (acc.checks || []).map(chk => {
        const [cLbl, cCol] = stMap[chk.status] || [esc(chk.status), "#cbd5e1"];
        const missHtml = (chk.missing_evidence || []).length
          ? `<div style="margin-top:3px;font-size:11px;color:#fbbf24;">缺少证据: ${chk.missing_evidence.map(m => `<code>${esc(m)}</code>`).join(" · ")}</div>`
          : "";
        return `
          <div style="border-top:1px solid #1e293b;padding:7px 0;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
              <strong>${esc(chk.title_zh)} <span style="font-weight:400;color:var(--muted);font-size:11px;">(${esc(chk.id)})</span></strong>
              <span style="color:${cCol};font-weight:700;font-size:11.5px;white-space:nowrap;">${cLbl}</span>
            </div>
            <div style="color:#94a3b8;font-size:11.5px;margin-top:2px;">${esc(chk.summary_zh)}</div>
            ${missHtml}
          </div>
        `;
      }).join("");

      const dp = acc.dimension_provenance;
      let provLedgerHtml = "";
      if (dp) {
        const uChips = (dp.user_specified || []).map(p => `${esc(p.label_zh)} ${esc(fmtProvVal2D(p))} <span style="opacity:.7;">[${esc(p.source_file || 'input')}·${esc(p.source_locator)}]</span>`).join(" · ") || "无";
        const dChips = (dp.derived || []).map(p => `${esc(p.label_zh)} ${esc(fmtProvVal2D(p))}${p.formula ? ` (${esc(p.formula)})` : ""}`).join(" · ") || "无";
        const mChips = (dp.unconfirmed_mating || []).map(p => `<strong style="color:#fbbf24;">${esc(p.label_zh)} ${esc(fmtProvVal2D(p))}</strong>`).join(" · ") || "<span style='color:#34d399;'>0 项（全部配合尺寸已确认）</span>";
        provLedgerHtml = `
          <div style="background:#08101f;border:1px solid #24385b;border-radius:7px;padding:8px 10px;margin-bottom:8px;font-size:11.5px;line-height:1.55;">
            <div style="font-weight:700;color:#38bdf8;margin-bottom:3px;">📏 尺寸来源三分类溯源账本（${dp.readiness === 'schematic_only' ? '当前：示意图' : dp.readiness === 'fit_ready' ? '当前：配合图就绪' : '当前：待核对'}）</div>
            <div><span style="color:#34d399;">● 用户指定：</span>${uChips}</div>
            <div><span style="color:#38bdf8;">● 公式推导：</span>${dChips}</div>
            <div><span style="color:#fbbf24;">● 待确认配合默认：</span>${mChips}</div>
          </div>
        `;
      }

      const backendBadge = acc.delivery_evidence?.verification_backend
        ? ` · 验证引擎：<code>${esc(acc.delivery_evidence.verification_backend)}</code>`
        : "";
      body.innerHTML = `
        <div style="background:#0b1220;border:1px solid var(--border);border-radius:7px;padding:8px 10px;margin-bottom:8px;">
          <div style="font-size:11.5px;color:#bae6fd;margin-bottom:3px;">
            当前对象：<strong>${esc(boundFile)}</strong> · 版本：<strong>${esc(boundVer)}</strong> · 验收级别：<strong>${esc(tierText)}</strong>
          </div>
          <div>综合结论：<strong style="color:${stCol};">${stLabel}</strong> · 档位：<code>${esc(tierCode)}</code>${backendBadge}</div>
          <div style="color:${approved ? "#34d399" : "#fbbf24"};">${sourceLabel} · ${approved ? "已通过正式交付验收" : "仅供审阅，尚未通过正式交付验收"}</div>
          <div style="font-size:11px;color:var(--muted);margin-top:2px;">
            图纸 SHA-256: <code>${esc(String(acc.target_dxf?.sha256 || acc._bound?.sha256 || "").slice(0, 16))}...</code> ·
            通过 ${esc(sm.passed_count ?? 0)} / 失败 ${esc(sm.failed_count ?? 0)} / 待确认 ${esc(sm.pending_confirmation_count ?? 0)}
          </div>
        </div>
        ${provLedgerHtml}
        ${rowsHtml}
      `;
    }

    async function runStudioUnifiedAcceptance(tierOverride = null) {
      const activeSnap = typeof getActiveVersionBinding2D === "function"
        ? getActiveVersionBinding2D()
        : {
            dxfPath: revState.dxfPath || cadScene?.dxf_path || null,
            sha256: revState.sha256 || cadScene?.sha256 || null,
            taskId: lastTaskData?.task_id || null,
            artifactName: "drawing.dxf",
            displayName: "drawing.dxf",
            shortVersionLabel: "v0 原图"
          };
      let dxfPath = activeSnap.dxfPath || revState.dxfPath || cadScene?.dxf_path || null;
      let taskId = activeSnap.taskId || null;
      let artName = activeSnap.artifactName || "drawing.dxf";
      if (!dxfPath && lastTaskData?.task_id) {
        const dxfArt = (lastTaskData.artifacts || []).find(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
        if (dxfArt) { taskId = lastTaskData.task_id; artName = dxfArt.name; }
      }
      if (!dxfPath && !taskId) { setAlert("请先生成或上传一份 2D DXF 图纸再执行统一分级验收", "warn"); return; }
      const tier = tierOverride || document.getElementById("selAcceptanceTier")?.value || "light";
      const driverPref = document.getElementById("selAcceptanceDriver")?.value || "opensource";
      const ctbPath = document.getElementById("selAcceptanceCtb")?.value || null;
      const baselinePath = (versionStack2D.length > 1 && versionCursor2D > 0) ? versionStack2D[0].dxfPath : null;
      // A previously selected delivery driver must never promote a light check.
      const runNative = tier === "light" ? false : (driverPref === "opensource" ? true : null);
      const reqToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken("acceptance") : 0;
      const r = await fetch("/api/v1/tasks/acceptance", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({
          dxf_path: dxfPath,
          task_id: dxfPath ? null : taskId,
          artifact_name: artName,
          tier,
          driver_preference: driverPref,
          ctb_path: ctbPath || null,
          run_native_delivery: runNative,
          baseline_dxf_path: (baselinePath && baselinePath !== dxfPath) ? baselinePath : null
        })
      });
      const acc = typeof readJsonSafe === "function" ? await readJsonSafe(r) : await r.json();
      if (typeof isStudioReqCurrent === "function" && !isStudioReqCurrent("acceptance", reqToken)) return;
      const nowActive = typeof getActiveVersionBinding2D === "function" ? getActiveVersionBinding2D() : activeSnap;
      if (
        (!nowActive.dxfPath && !nowActive.taskId) ||
        (activeSnap.dxfPath && nowActive.dxfPath !== activeSnap.dxfPath) ||
        (activeSnap.sha256 && nowActive.sha256 && nowActive.sha256 !== activeSnap.sha256) ||
        (nowActive.sha256 && acc?.target_dxf?.sha256 && String(acc.target_dxf.sha256).toLowerCase() !== String(nowActive.sha256).toLowerCase())
      ) {
        return;
      }
      if (!r.ok) { setAlert(typeof apiErrorText === "function" ? apiErrorText(acc, r.status) : (acc.error || acc.detail || JSON.stringify(acc)), "error"); return; }
      if (typeof bindAcceptanceToActive2D === "function") bindAcceptanceToActive2D(acc, nowActive);
      else currentAcceptance2D = acc;
      renderAcceptancePanel2D(acc);
      const panel = document.getElementById("acceptancePanel2D");
      if (panel?.style) panel.style.display = "block";
    }

    function toggleOrRunActiveAcceptance2D() {
      const panel = document.getElementById("acceptancePanel2D");
      if (panel && panel.style.display === "block") { panel.style.display = "none"; return; }
      const isFresh = typeof doesAcceptanceMatchActive2D === "function"
        ? doesAcceptanceMatchActive2D(currentAcceptance2D)
        : Boolean(currentAcceptance2D);
      if (currentAcceptance2D && isFresh) {
        renderAcceptancePanel2D(currentAcceptance2D);
        if (panel?.style) panel.style.display = "block";
      } else {
        currentAcceptance2D = null;
        runStudioUnifiedAcceptance();
      }
    }

    document.getElementById("btnUnifiedAcceptance2D").onclick = toggleOrRunActiveAcceptance2D;
    const _topAccBadgeEl = document.getElementById("activeAcceptanceBadge2D");
    if (_topAccBadgeEl) {
      _topAccBadgeEl.onclick = toggleOrRunActiveAcceptance2D;
      _topAccBadgeEl.addEventListener?.("keydown", e => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggleOrRunActiveAcceptance2D(); }
      });
    }
    document.getElementById("btnRunAcceptanceNow").onclick = () => runStudioUnifiedAcceptance();
    document.getElementById("selAcceptanceTier").onchange = e => runStudioUnifiedAcceptance(e.target.value);
    const selAccDrv = document.getElementById("selAcceptanceDriver");
    if (selAccDrv) selAccDrv.onchange = () => {
      if (document.getElementById("selAcceptanceTier")?.value === "delivery") {
        return runStudioUnifiedAcceptance("delivery");
      }
    };
    const selAccCtb = document.getElementById("selAcceptanceCtb");
    if (selAccCtb) selAccCtb.onchange = () => {
      if (typeof plotPreviewMode2D !== "undefined" && plotPreviewMode2D) draw2DScene();
      runStudioUnifiedAcceptance();
    };
    document.getElementById("btnCaptureAcceptanceReg").onclick = async () => {
      if (!currentAcceptance2D) return;
      const dxfPath = currentAcceptance2D.target_dxf?.path || revState.dxfPath || cadScene?.dxf_path;
      if (!dxfPath) return;
      const r = await fetch("/api/v1/regressions", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({
          action: "capture_acceptance",
          dxf_path: dxfPath,
          acceptance_tier: currentAcceptance2D.tier || "light",
          title: "Studio 审图沉淀反例"
        })
      });
      const res = await r.json();
      if (r.ok || res.case_id) {
        setAlert(`📥 已沉淀为可自动复跑回归案例 [${res.case_id}]（目录: ${res.bundle_dir}）！`, "ok");
      } else {
        setAlert(res.error || JSON.stringify(res), "error");
      }
    };

    // ===================== Industrial Crease-Edge 3D Viewer =====================
    function parseOBJWithCreaseEdges(txt) {
      const rawV = [], faces = [];
      for (const line of txt.split("\n")) {
        const p = line.trim().split(/\s+/);
        if (p[0] === "v") rawV.push([+p[1], +p[2], +p[3]]);
        else if (p[0] === "f") {
          // OBJ indices are 1-based; negative indices are relative to the vertices read so far.
          const idx = p.slice(1).map(t => {
            const n = parseInt(t.split("/")[0], 10);
            return n < 0 ? rawV.length + n : n - 1;
          }).filter(n => Number.isInteger(n) && n >= 0 && n < rawV.length);
          // Fan-triangulate quads / n-gons instead of dropping everything past the first triangle.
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

      // Compute face normals & extract sharp feature/crease edges (angle > 26 deg)
      const fNormals = [];
      const edgeAdj = new Map();
      faces.forEach(([a, b, c], fi) => {
        const va = verts[a], vb = verts[b], vc = verts[c];
        const ux = vb[0]-va[0], uy = vb[1]-va[1], uz = vb[2]-va[2];
        const vx = vc[0]-va[0], vy = vc[1]-va[1], vz = vc[2]-va[2];
        let nx = uy*vz - uz*vy, ny = uz*vx - ux*vz, nz = ux*vy - uy*vx;
        const nl = Math.hypot(nx, ny, nz) || 1;
        fNormals.push([nx/nl, ny/nl, nz/nl]);
        for (const [u, v] of [[a,b],[b,c],[c,a]]) {
          const key = u < v ? `${u}_${v}` : `${v}_${u}`;
          if (!edgeAdj.has(key)) edgeAdj.set(key, { u: Math.min(u,v), v: Math.max(u,v), faces: [] });
          edgeAdj.get(key).faces.push(fi);
        }
      });

      const creaseEdges = [];
      for (const item of edgeAdj.values()) {
        if (item.faces.length === 1) {
          creaseEdges.push([item.u, item.v]);
        } else if (item.faces.length >= 2) {
          const n1 = fNormals[item.faces[0]], n2 = fNormals[item.faces[1]];
          const dot = n1[0]*n2[0] + n1[1]*n2[1] + n1[2]*n2[2];
          if (dot < 0.898) creaseEdges.push([item.u, item.v]); // > ~26 deg sharp CAD edge!
        }
      }
      return { verts, faces, creaseEdges, minZNorm: (minZ - cz) / span };
    }

    function set3DView(rx, ry) { rotX = rx; rotY = ry; requestDraw3D(); }
    let pan3DX = 0, pan3DY = 0, pan3D = false, draw3DFrame = 0;
    function requestDraw3D() {
      if (draw3DFrame) return;
      const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (cb => setTimeout(cb, 16));
      draw3DFrame = raf(() => { draw3DFrame = 0; draw3D(); });
    }
    function reset3DView() {
      rotX = -0.58; rotY = 0.68; zoom3d = 1.0; pan3DX = 0; pan3DY = 0;
      requestDraw3D();
    }
    function parseSTLWithCreaseEdges(buffer) {
      if (!buffer || buffer.byteLength < 84) return null;
      const bytes = new Uint8Array(buffer);
      const dv = new DataView(buffer);
      const triCountBin = dv.getUint32(80, true);
      const isBinary = buffer.byteLength === 84 + triCountBin * 50 && triCountBin > 0;
      const rawV = [], faces = [];
      const vertMap = new Map();
      const addVert = (x, y, z) => {
        const key = `${Math.round(x * 1e4)},${Math.round(y * 1e4)},${Math.round(z * 1e4)}`;
        let idx = vertMap.get(key);
        if (idx === undefined) {
          idx = rawV.length;
          rawV.push([x, y, z]);
          vertMap.set(key, idx);
        }
        return idx;
      };
      if (isBinary) {
        const maxTris = Math.min(triCountBin, 60000);
        for (let i = 0; i < maxTris; i++) {
          const off = 84 + i * 50 + 12;
          const a = addVert(dv.getFloat32(off, true), dv.getFloat32(off + 4, true), dv.getFloat32(off + 8, true));
          const b = addVert(dv.getFloat32(off + 12, true), dv.getFloat32(off + 16, true), dv.getFloat32(off + 20, true));
          const c = addVert(dv.getFloat32(off + 24, true), dv.getFloat32(off + 28, true), dv.getFloat32(off + 32, true));
          if (a !== b && b !== c && c !== a) faces.push([a, b, c]);
        }
      } else {
        const text = new TextDecoder("utf-8", { fatal: false }).decode(bytes);
        const cur = [];
        for (const line of text.split(/\r?\n/)) {
          const m = line.trim().match(/^vertex\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)/i);
          if (m) {
            cur.push(addVert(Number(m[1]), Number(m[2]), Number(m[3])));
            if (cur.length === 3) {
              if (cur[0] !== cur[1] && cur[1] !== cur[2] && cur[2] !== cur[0]) faces.push([cur[0], cur[1], cur[2]]);
              cur.length = 0;
              if (faces.length >= 60000) break;
            }
          }
        }
      }
      if (!rawV.length || !faces.length) return null;
      let minX = 1e9, minY = 1e9, minZ = 1e9, maxX = -1e9, maxY = -1e9, maxZ = -1e9;
      for (const [x, y, z] of rawV) {
        if (x < minX) minX = x; if (y < minY) minY = y; if (z < minZ) minZ = z;
        if (x > maxX) maxX = x; if (y > maxY) maxY = y; if (z > maxZ) maxZ = z;
      }
      const cx = (minX + maxX) / 2, cy = (minY + maxY) / 2, cz = (minZ + maxZ) / 2;
      const span = Math.max(maxX - minX, maxY - minY, maxZ - minZ, 1);
      const verts = rawV.map(([x, y, z]) => [(x - cx) / span, (y - cy) / span, (z - cz) / span]);
      const fNormals = [];
      const edgeAdj = new Map();
      faces.forEach(([a, b, c], fi) => {
        const va = verts[a], vb = verts[b], vc = verts[c];
        const ux = vb[0] - va[0], uy = vb[1] - va[1], uz = vb[2] - va[2];
        const vx = vc[0] - va[0], vy = vc[1] - va[1], vz = vc[2] - va[2];
        const nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
        const nl = Math.hypot(nx, ny, nz) || 1;
        fNormals.push([nx / nl, ny / nl, nz / nl]);
        for (const [u, v] of [[a, b], [b, c], [c, a]]) {
          const key = u < v ? `${u}_${v}` : `${v}_${u}`;
          if (!edgeAdj.has(key)) edgeAdj.set(key, { u: Math.min(u, v), v: Math.max(u, v), faces: [] });
          edgeAdj.get(key).faces.push(fi);
        }
      });
      const creaseEdges = [];
      for (const item of edgeAdj.values()) {
        if (item.faces.length === 1) creaseEdges.push([item.u, item.v]);
        else if (item.faces.length >= 2) {
          const n1 = fNormals[item.faces[0]], n2 = fNormals[item.faces[1]];
          if (n1[0] * n2[0] + n1[1] * n2[1] + n1[2] * n2[2] < 0.898) creaseEdges.push([item.u, item.v]);
        }
      }
      return { verts, faces, creaseEdges, minZNorm: (minZ - cz) / span };
    }
    function cycle3DMode() {
      renderMode3D = (renderMode3D + 1) % 3;
      document.getElementById("btnRenderMode3D").textContent = ["实体+棱线", "X-Ray 半透明", "工程线框"][renderMode3D];
      requestDraw3D();
    }

    function rotPt3D([x, y, z]) {
      // Z-up CAD world -> rotate around Z by rotY, then tilt by rotX
      const cz = Math.cos(rotY), sz = Math.sin(rotY);
      const x1 = x * cz - y * sz;
      const y1 = x * sz + y * cz;
      const cx = Math.cos(rotX), sx = Math.sin(rotX);
      const y2 = y1 * cx - z * sx;
      const z2 = y1 * sx + z * cx;
      return [x1, z2, y2]; // screen X, screen Y (up), depth
    }

    function draw3D() {
      const cv = document.getElementById("viewer3d");
      if (!cv || cv.parentElement.style.display === "none") return;
      const ctx = cv.getContext("2d");
      const dpr = window.devicePixelRatio || 1;
      const W = cv.width / dpr, H = cv.height / dpr;
      ctx.save();
      ctx.scale(dpr, dpr);

      const grad = ctx.createLinearGradient(0, 0, 0, H);
      grad.addColorStop(0, "#0b1324");
      grad.addColorStop(1, "#132038");
      ctx.fillStyle = grad;
      ctx.fillRect(0, 0, W, H);

      if (!mesh3d) { ctx.restore(); return; }
      const cx = W / 2 + pan3DX, cy = H / 2 + 10 + pan3DY;
      const sc = Math.min(W, H) * 0.68 * zoom3d;

      // 1. Draw XY Reference Grid on floor z = minZNorm
      ctx.strokeStyle = "rgba(56,189,248,0.13)";
      ctx.lineWidth = 0.7;
      ctx.beginPath();
      const gz = mesh3d.minZNorm;
      for (let g = -0.6; g <= 0.601; g += 0.2) {
        const a1 = rotPt3D([g, -0.6, gz]), a2 = rotPt3D([g, 0.6, gz]);
        ctx.moveTo(cx + a1[0]*sc, cy - a1[1]*sc); ctx.lineTo(cx + a2[0]*sc, cy - a2[1]*sc);
        const b1 = rotPt3D([-0.6, g, gz]), b2 = rotPt3D([0.6, g, gz]);
        ctx.moveTo(cx + b1[0]*sc, cy - b1[1]*sc); ctx.lineTo(cx + b2[0]*sc, cy - b2[1]*sc);
      }
      ctx.stroke();

      // 2. Project vertices
      const proj = mesh3d.verts.map(v => {
        const [rx, ry, rz] = rotPt3D(v);
        return [cx + rx * sc, cy - ry * sc, rz, rx, ry];
      });

      // 3. Draw shaded triangles (if not wireframe)
      if (renderMode3D !== 2) {
        const tris = mesh3d.faces.map(([a, b, c]) => {
          const pa = proj[a], pb = proj[b], pc = proj[c];
          const ux = pb[3]-pa[3], uy = pb[4]-pa[4], uz = pb[2]-pa[2];
          const vx = pc[3]-pa[3], vy = pc[4]-pa[4], vz = pc[2]-pa[2];
          let nx = uy*vz - uz*vy, ny = uz*vx - ux*vz, nz = ux*vy - uy*vx;
          const nl = Math.hypot(nx, ny, nz) || 1;
          nx/=nl; ny/=nl; nz/=nl;
          const diff = Math.max(0, Math.abs(nx * 0.35 + ny * 0.52 + nz * 0.78));
          const spec = Math.pow(Math.max(0, Math.abs(nz)), 12) * 0.28;
          return { pa, pb, pc, depth: (pa[2]+pb[2]+pc[2])/3, lum: Math.min(1, 0.24 + diff * 0.65 + spec) };
        }).sort((m, n) => m.depth - n.depth);

        const alpha = renderMode3D === 1 ? 0.42 : 1.0;
        for (const t of tris) {
          const r = Math.round(52 + t.lum * 135);
          const g = Math.round(92 + t.lum * 142);
          const b = Math.round(135 + t.lum * 115);
          ctx.fillStyle = `rgba(${r},${g},${b},${alpha})`;
          ctx.beginPath();
          ctx.moveTo(t.pa[0], t.pa[1]);
          ctx.lineTo(t.pb[0], t.pb[1]);
          ctx.lineTo(t.pc[0], t.pc[1]);
          ctx.closePath();
          ctx.fill();
        }
      }

      // 4. Crisp CAD Feature / Crease Edges
      ctx.strokeStyle = renderMode3D === 0 ? "#09101d" : "#38bdf8";
      ctx.lineWidth = renderMode3D === 0 ? 1.15 : 0.85;
      ctx.beginPath();
      for (const [u, v] of mesh3d.creaseEdges) {
        ctx.moveTo(proj[u][0], proj[u][1]);
        ctx.lineTo(proj[v][0], proj[v][1]);
      }
      ctx.stroke();

      // 5. RGB XYZ Axis Triad in bottom-left
      const ox = 42, oy = H - 38, alen = 26;
      for (const [vec, col, lbl] of [[[1,0,0],"#ef4444","X"], [[0,1,0],"#22c55e","Y"], [[0,0,1],"#38bdf8","Z"]]) {
        const [ax, ay] = rotPt3D(vec);
        ctx.strokeStyle = col; ctx.fillStyle = col; ctx.lineWidth = 2;
        ctx.beginPath(); ctx.moveTo(ox, oy); ctx.lineTo(ox + ax*alen, oy - ay*alen); ctx.stroke();
        ctx.font = "bold 11px Consolas";
        ctx.fillText(lbl, ox + ax*(alen+9) - 3, oy - ay*(alen+9) + 4);
      }
      ctx.restore();
    }

    const cv3d = document.getElementById("viewer3d");
    cv3d.addEventListener("contextmenu", e => e.preventDefault());
    cv3d.addEventListener("mousedown", e => {
      if (e.button === 2 || e.button === 1 || e.shiftKey) {
        pan3D = true;
      } else {
        drag3D = true;
      }
      last3DX = e.clientX;
      last3DY = e.clientY;
    });
    cv3d.addEventListener("mousemove", e => {
      if (pan3D) {
        pan3DX += e.clientX - last3DX;
        pan3DY += e.clientY - last3DY;
        last3DX = e.clientX;
        last3DY = e.clientY;
        requestDraw3D();
        return;
      }
      if (!drag3D) return;
      rotY += (e.clientX - last3DX) * 0.011;
      rotX = Math.max(-3.0, Math.min(0.4, rotX + (e.clientY - last3DY) * 0.011));
      last3DX = e.clientX; last3DY = e.clientY;
      requestDraw3D();
    });
    cv3d.addEventListener("wheel", e => {
      e.preventDefault();
      const dy = e.deltaMode === 1 ? e.deltaY * 16 : (e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY);
      const factor = Math.exp(-Math.max(-300, Math.min(300, dy)) * 0.0014);
      zoom3d = Math.max(0.35, Math.min(4.5, zoom3d * factor));
      requestDraw3D();
    }, { passive: false });
    cv3d.addEventListener("dblclick", reset3DView);
    let touchState3D = null;
    cv3d.addEventListener("touchstart", e => {
      if (!mesh3d || !e.touches?.length) return;
      if (e.touches.length === 1) {
        touchState3D = { mode: "orbit", x: e.touches[0].clientX, y: e.touches[0].clientY };
      } else if (e.touches.length >= 2) {
        e.preventDefault();
        const [a, b] = [e.touches[0], e.touches[1]];
        touchState3D = { mode: "pinch", dist: Math.max(10, Math.hypot(b.clientX - a.clientX, b.clientY - a.clientY)), zoom: zoom3d };
      }
    }, { passive: false });
    cv3d.addEventListener("touchmove", e => {
      if (!touchState3D || !mesh3d || !e.touches?.length) return;
      e.preventDefault();
      if (touchState3D.mode === "orbit" && e.touches.length === 1) {
        const t = e.touches[0];
        rotY += (t.clientX - touchState3D.x) * 0.011;
        rotX = Math.max(-3.0, Math.min(0.4, rotX + (t.clientY - touchState3D.y) * 0.011));
        touchState3D.x = t.clientX; touchState3D.y = t.clientY;
        requestDraw3D();
      } else if (e.touches.length >= 2) {
        const [a, b] = [e.touches[0], e.touches[1]];
        const d = Math.max(10, Math.hypot(b.clientX - a.clientX, b.clientY - a.clientY));
        if (touchState3D.mode !== "pinch") touchState3D = { mode: "pinch", dist: d, zoom: zoom3d };
        zoom3d = Math.max(0.35, Math.min(4.5, touchState3D.zoom * (d / touchState3D.dist)));
        requestDraw3D();
      }
    }, { passive: false });
    cv3d.addEventListener("touchend", e => { if (!e.touches?.length) touchState3D = null; });

    // ===================== Display Generated Task Result =====================
    function appendRubricBadge(rubric, container) {
      if (!rubric || typeof rubric.total_score !== "number") return;
      const bRub = document.createElement("span");
      bRub.className = "badge " + (rubric.total_score >= 82 ? "ok" : "warn");
      bRub.style.cursor = "pointer";
      bRub.textContent = `🏆 图纸评分: ${rubric.total_score}/100 (${rubric.grade}级·${rubric.grade_label_zh || ""})`;
      bRub.title = "点击查看五维 100 分制工程审图明细";
      bRub.onclick = () => {
        const dims = (rubric.dimensions || []).map(x => `• ${x.title_zh}: ${x.score}/${x.max_score}`).join("\n");
        const recs = (rubric.recommendations || []).length ? `\n优化建议：${rubric.recommendations.join("；")}` : "\n结论：工程制图各项指标卓越！";
        setAlert(`🏆 Rubric 百分制审图报告：总分 ${rubric.total_score}/100 (${rubric.grade}级)\n${dims}${recs}`, rubric.total_score >= 82 ? "ok" : "warn");
      };
      container.appendChild(bRub);
    }

    function appendAcceptanceBadge(acc, container) {
      if (!acc || !acc.status) return;
      const bAcc = document.createElement("span");
      const cls = acc.status === "passed" ? "ok" : "warn";
      const lbl = acc.status === "passed" ? "通过" : (acc.status === "failed" ? "失败" : "待确认");
      const pendCnt = acc.summary?.pending_confirmation_count || 0;
      bAcc.className = "badge " + cls;
      bAcc.style.cursor = "pointer";
      bAcc.textContent = `🛡️ 分级验收(${acc.tier}): ${lbl}${pendCnt ? ` · 待确认${pendCnt}项` : ""}`;
      bAcc.title = "点击查看同一份统一分级验收明细（通过 / 失败 / 待确认及缺失证据）";
      bAcc.onclick = () => {
        if (typeof doesAcceptanceMatchActive2D === "function" && !doesAcceptanceMatchActive2D(acc)) {
          runStudioUnifiedAcceptance();
          return;
        }
        renderAcceptancePanel2D(acc);
        document.getElementById("acceptancePanel2D").style.display = "block";
      };
      container.appendChild(bAcc);
    }

    // ===================== Drafting Process: replay · live stream · pinned checks =====================
    function procEsc(s) {
      return String(s ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
    }

    function procOverlayActive() {
      return !!(procJournal && cadScene && procSceneRef === cadScene);
    }

    function procStages() {
      return (procJournal && procJournal.stages) || [];
    }

    function procStopTimer() {
      if (procTimer) { clearInterval(procTimer); procTimer = null; }
      const b = document.getElementById("procPlay");
      if (b) b.textContent = "▶ 回放";
    }

    function procIndexMaps() {
      procHandleStage = new Map();
      procStageIndexById = new Map();
      procStages().forEach((st, i) => {
        procStageIndexById.set(st.id, i);
        for (const h of (st.handles || [])) procHandleStage.set(String(h).toUpperCase(), i);
      });
    }

    function clearProcess(hideBar = true) {
      procStopTimer();
      procJournal = null;
      procChecks = null;
      procSceneRef = null;
      procHandleStage = new Map();
      procStageIndexById = new Map();
      procStep = -1;
      procLive = false;
      procFocusMarkerId = null;
      procTaskId = null;
      if (hideBar) {
        document.getElementById("procBar").style.display = "none";
        document.getElementById("procPanel").style.display = "none";
      }
    }

    function setProcess(journal, checks, taskId = null) {
      procStopTimer();
      procJournal = journal;
      procChecks = checks || null;
      procSceneRef = cadScene;
      procLive = false;
      procTaskId = taskId;
      procFocusMarkerId = null;
      procIndexMaps();
      procStep = -1;
      syncProcessUI();
      draw2DScene();
    }

    async function loadProcessForTask(taskId) {
      clearProcess();
      if (!taskId || !cadScene) return;
      const scene0 = cadScene;
      try {
        const r = await fetch(`/api/v1/tasks/${encodeURIComponent(taskId)}/process`, { headers: authHeaders() });
        if (!r.ok || cadScene !== scene0) return;
        const d = await r.json();
        if (cadScene !== scene0) return; // journal belongs to a drawing that is no longer shown
        if (d && d.journal && (d.journal.stages || []).length) setProcess(d.journal, d.checks, taskId);
      } catch (err) {
        console.warn("process load failed", err);
      }
    }

    function procStageVisible(stageId) {
      if (procStep < 0 || !stageId) return true;
      const si = procStageIndexById.get(stageId);
      return si === undefined || si <= procStep;
    }

    function procBasisHtml(basis) {
      const entries = Object.entries(basis || {}).filter(([, v]) => v !== "" && v !== null && v !== undefined);
      return entries.slice(0, 7).map(([k, v]) => {
        const val = typeof v === "boolean" ? (v ? "是" : "否") : (typeof v === "object" ? JSON.stringify(v) : v);
        return `<b>${procEsc(k)}</b> ${procEsc(val)}`;
      }).join(" · ");
    }

    function syncProcessUI() {
      const bar = document.getElementById("procBar");
      const stages = procStages();
      if (!procJournal || (!stages.length && !procLive)) {
        bar.style.display = "none";
        document.getElementById("procPanel").style.display = "none";
        return;
      }
      bar.style.display = "block";
      const n = stages.length;
      const slider = document.getElementById("procSlider");
      const tag = document.getElementById("procTag");
      const titleEl = document.getElementById("procTitle");
      const basisEl = document.getElementById("procBasis");

      if (procLive && n === 0) {
        slider.max = "0";
        slider.value = "0";
        document.getElementById("procCounter").textContent = "准备中";
        tag.className = "proc-tag inf";
        tag.textContent = "⏳ 正在生成";
        tag.title = "服务端正在编译几何与标准约束，返回阶段后将自动展示";
        titleEl.textContent = "正在生成图纸几何与图层结构...";
        basisEl.textContent = "待阶段数据返回后自动在画布逐步展示";
        document.getElementById("procLiveDraw").style.display = "none";
        return;
      }

      slider.max = String(Math.max(0, n - 1));
      slider.value = String(procStep < 0 ? n - 1 : procStep);
      document.getElementById("procCounter").textContent = procStep < 0 ? `全图 ${n}步` : `${procStep + 1}/${n}`;

      const isReplayStream = procJournal.streamMode === "replay" || Boolean(procJournal.inferred);
      if (procLive) {
        if (isReplayStream) {
          tag.className = "proc-tag inf";
          tag.textContent = procJournal.inferred ? "成图回放 · 按图层重建" : "成图回放";
          tag.title = procJournal.inferred ? "成图后按图层顺序重建回放（非生成时实时逐步记录）" : "成图后按阶段日志逐步回放";
        } else {
          tag.className = "proc-tag live";
          tag.textContent = "● 实时绘制";
          tag.title = "生成器正在实时逐阶段输出几何图元";
        }
      } else if (procJournal.inferred) {
        tag.className = "proc-tag inf";
        tag.textContent = "成图回放 · 按图层重建";
        tag.title = procJournal.meta?.note_zh || "该图没有生成时记录的步骤日志，阶段按图层顺序重建";
      } else {
        tag.className = "proc-tag rec";
        tag.textContent = "生成实录";
        tag.title = "生成器绘图时逐步记录的阶段";
      }

      if (procStep < 0) {
        const cs = procChecks?.summary;
        const total = procJournal.total_elapsed_ms;
        titleEl.textContent = `完整图纸 · ${n} 个制图阶段`;
        basisEl.innerHTML = [
          procJournal.inferred ? `<b>来源</b> 按图层重建` : "",
          procJournal.entity_count ? `<b>图元</b> ${procJournal.entity_count}` : "",
          total ? `<b>生成耗时</b> ${Number(total).toFixed(1)} ms` : "",
          cs ? `<b>检查</b> 错误 ${cs.error || 0} · 警告 ${cs.warn || 0} · 通过 ${cs.passed || 0}` : "",
          "点 ▶ 回放 从第一步看起",
        ].filter(Boolean).join(" · ");
      } else {
        const st = stages[procStep];
        const stageInferred = Boolean(procJournal.inferred || st.inferred || st.basis?.source === "inferred");
        titleEl.textContent = `第 ${procStep + 1} 步：${st.title}`;
        const extra = [
          stageInferred ? `<b>阶段来源</b> 按图层重建` : "",
          st.group ? `<b>分组</b> ${procEsc(st.group)}` : "",
          `<b>新增图元</b> ${st.entity_count ?? (st.handles || []).length}`,
          (typeof st.elapsed_ms === "number") ? `<b>耗时</b> ${st.elapsed_ms.toFixed(2)} ms` : "",
        ].filter(Boolean).join(" · ");
        const basis = procBasisHtml(st.basis);
        basisEl.innerHTML = basis ? `${basis} · ${extra}` : extra;
      }
      document.getElementById("procChecksToggle").classList.toggle("active", procShowChecks);
      document.getElementById("procLiveDraw").style.display = procLive ? "none" : "inline-block";
      renderProcessPanel();
    }

    function renderProcessPanel() {
      const panel = document.getElementById("procPanel");
      if (panel.style.display === "none" || !procJournal) return;
      const stages = procStages();
      const markerCountByStage = new Map();
      for (const m of (procChecks?.markers || [])) {
        if (!m.stage_id) continue;
        markerCountByStage.set(m.stage_id, (markerCountByStage.get(m.stage_id) || 0) + 1);
      }
      let html = `<h4>制图步骤（${stages.length}）${procJournal.inferred ? " · 按图层重建" : ""}</h4>`;
      stages.forEach((st, i) => {
        const cls = procStep < 0 || i < procStep ? "done" : (i === procStep ? "cur" : "todo");
        const mc = markerCountByStage.get(st.id);
        html += `<div class="proc-step ${cls}" data-step="${i}"><span class="n">${String(i + 1).padStart(2, "0")}</span>`
          + `<span>${procEsc(st.title)}${mc ? ` <span style="color:#fbbf24;">⚠${mc}</span>` : ""}</span>`
          + `<span class="g">${st.entity_count ?? (st.handles || []).length} 图元</span></div>`;
      });
      if (procChecks) {
        const markers = procChecks.markers || [];
        html += `<h4>检查发现（${markers.length}）</h4>`;
        if (!markers.length) html += `<div class="proc-ok">✓ 没有需要标注的问题</div>`;
        for (const m of markers) {
          const icon = m.severity === "error" ? "✖" : (m.severity === "warn" ? "⚠" : "ℹ");
          html += `<div class="proc-chk ${procEsc(m.severity)}" data-marker="${procEsc(m.id)}"><span class="i">${icon}</span>`
            + `<span>${procEsc(m.message_zh)}${m.stage_title ? `<br/><span style="color:#64748b;">出现于：${procEsc(m.stage_title)}</span>` : ""}${m.box ? "" : ` <span style="color:#64748b;">（无坐标）</span>`}</span></div>`;
        }
        const passed = procChecks.passed || [];
        if (passed.length) {
          html += `<h4>已检查通过（${passed.length}）</h4>`;
          for (const p of passed) html += `<div class="proc-ok">✓ ${procEsc(p.item)}：${procEsc(p.detail)}</div>`;
        }
        const nc = procChecks.not_checked || [];
        if (nc.length) {
          html += `<h4>没有检查的内容（${nc.length}）</h4>`;
          for (const c of nc) html += `<div class="proc-nc">○ <b>${procEsc(c.item)}</b>：${procEsc(c.reason)}</div>`;
        }
      }
      panel.innerHTML = html;
      panel.querySelectorAll("[data-step]").forEach(el => {
        el.onclick = () => { procStopTimer(); procGoto(Number(el.dataset.step)); };
      });
      panel.querySelectorAll("[data-marker]").forEach(el => {
        el.onclick = () => procFocusMarker(el.dataset.marker);
      });
      const cur = panel.querySelector(".proc-step.cur");
      if (cur) cur.scrollIntoView({ block: "nearest" });
    }

    function procGoto(i) {
      const n = procStages().length;
      if (!n) return;
      procStep = Math.max(0, Math.min(n - 1, i));
      syncProcessUI();
      draw2DScene();
    }

    function procShowAll() {
      procStopTimer();
      procStep = -1;
      syncProcessUI();
      draw2DScene();
    }

    function procPlayToggle() {
      if (procTimer) { procStopTimer(); return; }
      const n = procStages().length;
      if (!n || procLive) return;
      if (procStep < 0 || procStep >= n - 1) procStep = -1;
      document.getElementById("procPlay").textContent = "⏸ 暂停";
      const tick = () => {
        if (procStep >= n - 1) {
          procStopTimer();
          procShowAll();
          return;
        }
        procGoto(procStep + 1);
      };
      tick();
      procTimer = setInterval(tick, Number(document.getElementById("procSpeed").value || 550));
    }

    function zoom2DToBox(box, padFactor = 3.0) {
      const cv = document.getElementById("canvas2d");
      const dpr = (typeof window !== "undefined" && window.devicePixelRatio) || 1;
      const w = (cv?.width || 960) / dpr, h = (cv?.height || 640) / dpr;
      const [x0, y0, x1, y1] = box;
      const cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
      const span = Math.max(x1 - x0, y1 - y0, 6) * padFactor;
      camScale = clampCamScale2D(Math.min(w / span, h / span));
      camPanX = w / 2 - cx * camScale;
      camPanY = h / 2 + cy * camScale;
    }

    let _zoomAnimSeq2D = 0;
    function animateZoom2DToBox(box, padFactor = 2.6, durationMs = 220) {
      if (!Array.isArray(box) || box.length < 4) return;
      const animId = ++_zoomAnimSeq2D;
      const cv = document.getElementById("canvas2d");
      const dpr = (typeof window !== "undefined" && window.devicePixelRatio) || 1;
      const w = (cv?.width || 960) / dpr, h = (cv?.height || 640) / dpr;
      const [x0, y0, x1, y1] = box;
      const cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
      const span = Math.max(x1 - x0, y1 - y0, 6) * padFactor;
      const endScale = clampCamScale2D(Math.min(w / span, h / span));
      const endPanX = w / 2 - cx * endScale;
      const endPanY = h / 2 + cy * endScale;

      const raf = (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function")
        ? window.requestAnimationFrame.bind(window)
        : null;
      if (!raf || durationMs <= 0) {
        camScale = endScale;
        camPanX = endPanX;
        camPanY = endPanY;
        draw2DScene();
        return;
      }
      const startScale = camScale, startPanX = camPanX, startPanY = camPanY;
      const t0 = (typeof performance !== "undefined" && typeof performance.now === "function") ? performance.now() : Date.now();
      const step = nowTs => {
        if (animId !== _zoomAnimSeq2D) return;
        const now = typeof nowTs === "number" ? nowTs : Date.now();
        const rawT = Math.max(0, Math.min(1, (now - t0) / durationMs));
        const ease = 1 - Math.pow(1 - rawT, 3);
        camScale = startScale + (endScale - startScale) * ease;
        camPanX = startPanX + (endPanX - startPanX) * ease;
        camPanY = startPanY + (endPanY - startPanY) * ease;
        draw2DScene();
        if (rawT < 1) raf(step);
      };
      raf(step);
    }

    function procFocusMarker(markerId) {
      const m = (procChecks?.markers || []).find(x => x.id === markerId);
      if (!m) return;
      procStopTimer();
      procFocusMarkerId = markerId;
      procShowChecks = true;
      if (m.stage_id && procStageIndexById.has(m.stage_id)) {
        procStep = procStageIndexById.get(m.stage_id);
      }
      if (m.box) zoom2DToBox(m.box);
      if (m.handles && m.handles.length) highlightedHandleSet = new Set(m.handles.map(h => String(h).toUpperCase()));
      syncProcessUI();
      draw2DScene();
    }

    function drawProcessOverlay2D(ctx) {
      if (procJournal) {
        // The journal belongs to one scene object; revisions/uploads swap cadScene, which hides it.
        const want = procLive || procOverlayActive();
        const bar = document.getElementById("procBar");
        const disp = want ? "block" : "none";
        if (bar.style.display !== disp) {
          bar.style.display = disp;
          if (!want) document.getElementById("procPanel").style.display = "none";
        }
      }
      if (!procOverlayActive()) return;
      const toSx = x => camPanX + x * camScale;
      const toSy = y => camPanY - y * camScale;
      // Current stage extents
      if (procStep >= 0) {
        const st = procStages()[procStep];
        const box = st && st.bbox;
        if (box) {
          const sx0 = toSx(box[0]) - 6, sy0 = toSy(box[3]) - 6, sx1 = toSx(box[2]) + 6, sy1 = toSy(box[1]) + 6;
          ctx.save();
          ctx.strokeStyle = "rgba(249, 115, 22, 0.9)";
          ctx.fillStyle = "rgba(249, 115, 22, 0.05)";
          ctx.lineWidth = 1.4;
          ctx.setLineDash([6, 4]);
          ctx.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
          ctx.strokeRect(sx0, sy0, sx1 - sx0, sy1 - sy0);
          ctx.setLineDash([]);
          const label = `${procStep + 1}. ${st.title}`;
          ctx.font = "bold 11.5px 'Microsoft YaHei', sans-serif";
          const tw = ctx.measureText(label).width + 12;
          ctx.fillStyle = "rgba(249, 115, 22, 0.94)";
          ctx.fillRect(sx0, sy0 - 20, tw, 18);
          ctx.fillStyle = "#fff";
          ctx.textBaseline = "middle";
          ctx.fillText(label, sx0 + 6, sy0 - 11);
          ctx.restore();
        }
      }
      // Pinned check markers (revealed once their stage is drawn)
      if (!procShowChecks || !procChecks) return;
      let n = 0;
      for (const m of (procChecks.markers || [])) {
        if (!m.box) continue;
        n += 1;
        if (!procStageVisible(m.stage_id)) continue;
        const col = m.severity === "error" ? "#ef4444" : (m.severity === "warn" ? "#f59e0b" : "#3b82f6");
        const sx0 = toSx(m.box[0]) - 3, sy0 = toSy(m.box[3]) - 3, sx1 = toSx(m.box[2]) + 3, sy1 = toSy(m.box[1]) + 3;
        const focused = m.id === procFocusMarkerId;
        ctx.save();
        ctx.strokeStyle = col;
        ctx.lineWidth = focused ? 2.6 : 1.5;
        ctx.setLineDash(focused ? [] : [3, 3]);
        ctx.strokeRect(sx0, sy0, Math.max(sx1 - sx0, 6), Math.max(sy1 - sy0, 6));
        ctx.setLineDash([]);
        ctx.fillStyle = col;
        ctx.beginPath();
        ctx.arc(sx1 + 7, sy0 - 7, focused ? 10 : 8.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = "#fff";
        ctx.font = "bold 9.5px sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(String(n), sx1 + 7, sy0 - 6.5);
        if (focused) {
          ctx.font = "bold 11px 'Microsoft YaHei', sans-serif";
          ctx.textAlign = "left";
          const tw = ctx.measureText(m.message_zh).width + 12;
          ctx.fillStyle = "rgba(15, 23, 42, 0.92)";
          ctx.fillRect(sx1 + 18, sy0 - 17, tw, 20);
          ctx.fillStyle = "#f8fafc";
          ctx.fillText(m.message_zh, sx1 + 24, sy0 - 7);
        }
        ctx.restore();
      }
    }

    // ----- Live stream: generate and draw each stage as it is produced (SSE over fetch) -----
    function procBoxOfPrims(prims) {
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      const add = (x, y) => { if (x < x0) x0 = x; if (y < y0) y0 = y; if (x > x1) x1 = x; if (y > y1) y1 = y; };
      for (const p of prims) {
        if (p.k === "seg") { add(p.d[0], p.d[1]); add(p.d[2], p.d[3]); }
        else if (p.k === "circle" || p.k === "arc") { add(p.d[0] - p.d[2], p.d[1] - p.d[2]); add(p.d[0] + p.d[2], p.d[1] + p.d[2]); }
        else if (p.k === "poly" || p.k === "solid") { for (const [x, y] of p.pts) add(x, y); }
        else if (p.k === "text") { add(p.x, p.y); }
      }
      return Number.isFinite(x0) ? [x0, y0, x1, y1] : null;
    }

    function handleStreamStage(evt) {
      if (!procLive || !procJournal) return;
      // The user opened / undid / uploaded another drawing mid-stream: never overwrite it.
      if (procSceneRef !== null && procSceneRef !== cadScene) { streamDetached2D = true; return; }
      if (procSceneRef === null) {
        if (typeof resetRedlineCloseoutState2D === "function") resetRedlineCloseoutState2D();
        if (typeof dismissDryRunPreview2D === "function") dismissDryRunPreview2D(true);
        cadScene = {
          dxf_name: "live",
          active_layout: "Model",
          bounds_mm: evt.sheet_bounds || [0, 0, 420, 297],
          layers: (evt.layers || []).map(n => ({ name: n, hex_dark: "#e2e8f0", hex_light: "#1e293b", linetype: "CONTINUOUS", count: 0 })),
          entities_meta: {},
          primitives: [],
          primitive_count: 0,
        };
        procSceneRef = cadScene;
        hiddenLayers.clear();
        document.getElementById("vpEnvSample").style.display = "none";
        document.getElementById("vpDiff").style.display = "none";
        document.getElementById("vp2d").style.display = "block";
        resizeCanvases();
        fit2DCamera();
      }
      const prims = evt.primitives || [];
      for (const p of prims) {
        cadScene.primitives.push(p);
        procHandleStage.set(String(p.h).toUpperCase(), evt.index);
      }
      cadScene.primitive_count = cadScene.primitives.length;
      const isStageInferred = Boolean(evt.inferred || evt.source === "inferred" || evt.basis?.source === "inferred");
      const isStageReplay = Boolean(evt.replay || evt.live === false || evt.mode === "replay" || isStageInferred);
      const st = {
        id: evt.id, index: evt.index, key: evt.key, title: evt.title, group: evt.group,
        basis: evt.basis, entity_count: evt.entity_count, elapsed_ms: evt.elapsed_ms,
        inferred: isStageInferred, replay: isStageReplay,
        bbox: procBoxOfPrims(prims), handles: [],
      };
      procJournal.stages.push(st);
      procJournal.inferred = Boolean(procJournal.inferred || isStageInferred);
      procJournal.streamMode = isStageReplay ? "replay" : (procJournal.streamMode || "live");
      procStageIndexById.set(st.id, procJournal.stages.length - 1);
      procStep = procJournal.stages.length - 1;
      syncProcessUI();
      draw2DScene();
    }

    let streamCtl2D = null;
    let streamDetached2D = false;
    async function runGenerateStream() {
      let payload;
      try { payload = buildGeneratePayload(); } catch (err) { setAlert(apiErrorText(err), "error"); return; }
      // Only one live stream at a time: a second click aborts the previous reader.
      if (streamCtl2D) streamCtl2D.abort();
      const ctl = typeof AbortController === "function" ? new AbortController() : null;
      streamCtl2D = ctl;
      streamDetached2D = false;
      clearProcess(false);
      procLive = true;
      procJournal = { schema: "live", stages: [], inferred: false, streamMode: "generating" };
      procSceneRef = null;
      document.getElementById("procBar").style.display = "block";
      syncProcessUI();
      setAlert("⏳ 正在生成图纸并准备分阶段展示...");
      let finalProcess = null;
      let finalResult = null;
      try {
        const r = await fetch("/api/v1/tasks/generate-stream", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({ ...payload, pace_ms: Number(document.getElementById("procSpeed").value || 550) }),
          signal: ctl ? ctl.signal : undefined,
        });
        if (!r.ok || !r.body) {
          const d = await readJsonSafe(r);
          procLive = false;
          setAlert(apiErrorText(d, r.status), "error");
          syncProcessUI();
          return;
        }
        const reader = r.body.getReader();
        const dec = new TextDecoder();
        let buf = "";
        const handleBlock = (raw) => {
          let ev = "message", data = "";
          for (const line of raw.split("\n")) {
            if (line.startsWith("event:")) ev = line.slice(6).trim();
            else if (line.startsWith("data:")) data += line.slice(5).trim();
          }
          if (!data) return;
          let obj;
          try { obj = JSON.parse(data); }
          catch (_) { console.warn("[studio] skipped malformed stream event", ev); return; }
          if (streamCtl2D !== ctl) return; // superseded by a newer stream
          if (ev === "stage") handleStreamStage(obj);
          else if (ev === "process") finalProcess = obj;
          else if (ev === "result") finalResult = obj;
          else if (ev === "error") setAlert(obj.error || "生成失败", "error");
        };
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let idx;
          while ((idx = buf.indexOf("\n\n")) >= 0) {
            const raw = buf.slice(0, idx);
            buf = buf.slice(idx + 2);
            handleBlock(raw);
          }
        }
        buf += dec.decode();
        if (buf.trim()) handleBlock(buf);
      } catch (err) {
        if (err && err.name === "AbortError") return; // replaced by a newer stream
        setAlert(`边画边看连接中断：${apiErrorText(err)}`, "error");
      }
      if (streamCtl2D !== ctl) return;
      streamCtl2D = null;
      procLive = false;
      if (streamDetached2D) {
        const tid = finalResult?.payload?.task_id;
        setAlert(`边画边看已完成${tid ? `（任务 ${tid}）` : ""}。你在生成过程中切换了图纸，为避免覆盖当前画布，结果未自动载入。`, "warn");
        syncProcessUI();
        return;
      }
      if (!finalResult) {
        setAlert("边画边看提前结束：服务器未返回最终结果，请重试或改用“立即生成”。", "error");
      }
      if (finalResult && finalResult.payload) {
        if (!finalResult.ok) {
          setAlert(apiErrorText(finalResult.payload), "error");
          syncProcessUI();
          return;
        }
        if (finalResult.payload.mode === "storm_routing") {
          clearProcess(false);
          showStormResult2D(finalResult.payload);
          return;
        }
        setAlert("");
        await displayTaskResult(finalResult.payload, finalProcess);
      } else {
        syncProcessUI();
      }
    }

    async function runLiveDrawInCad() {
      const taskId = procTaskId || lastTaskData?.task_id;
      if (!taskId) { setAlert("请先生成或打开一张图纸", "warn"); return; }
      setAlert("🖥️ 正在连接运行中的 AutoCAD / 中望 / 浩辰，按步骤重画到新文档...");
      const call = async (mode) => {
        const r = await fetch("/api/v1/live-draw", {
          method: "POST", headers: authHeaders(),
          body: JSON.stringify({ task_id: taskId, mode, pace_ms: Number(document.getElementById("procSpeed").value || 550) }),
        });
        return [r.status, await r.json()];
      };
      try {
        let [code, d] = await call("auto");
        if (d?.scene_patch && typeof cadScene !== "undefined" && cadScene && typeof applyScenePatch2D === "function") {
          try { cadScene = applyScenePatch2D(d.scene_patch, cadScene); } catch (_e) {}
        }
        if (d.status === "completed") {
          setAlert(`✅ 已在 ${d.prog_id || d.mode} 中逐步重画 ${d.stages_completed ?? d.stages} 步（${d.entities_drawn ?? ""} 个图元）`, "ok");
          return;
        }
        if (d.status === "not_connected" || d.status === "unsupported_platform") {
          [code, d] = await call("script_only");
        }
        if (d.status === "script_written") {
          const art = (d.artifacts || []).find(a => a.name === "live_draw.ps1");
          const skipped = Object.entries(d.skipped_by_type || {}).map(([k, v]) => `${k}×${v}`).join("、");
          setAlert(`本机没有可连接的 CAD（COM 只支持 Windows）。已生成逐步重画脚本 live_draw.ps1（${d.stages} 步，${d.entities_drawn} 个图元${skipped ? `，跳过 ${skipped}` : ""}），可在装有 AutoCAD/中望/浩辰 的 Windows 上运行。`, "warn");
          if (art) {
            const rr = await fetch(art.download_url, { headers: authHeaders() });
            if (rr.ok) {
              const u = URL.createObjectURL(await rr.blob());
              const link = document.createElement("a");
              link.href = u; link.download = "live_draw.ps1"; link.click();
              setTimeout(() => URL.revokeObjectURL(u), 1000);
            }
          }
          return;
        }
        setAlert(d.error || d.hint_zh || JSON.stringify(d), "error");
      } catch (err) {
        setAlert(apiErrorText(err), "error");
      }
    }

    function bindProcessControls() {
      document.getElementById("procPrev").onclick = () => { procStopTimer(); procGoto(procStep < 0 ? procStages().length - 2 : procStep - 1); };
      document.getElementById("procNext").onclick = () => { procStopTimer(); if (procStep >= 0) procGoto(procStep + 1); else procGoto(0); };
      document.getElementById("procPlay").onclick = procPlayToggle;
      document.getElementById("procAll").onclick = procShowAll;
      document.getElementById("procSlider").oninput = (e) => { procStopTimer(); procGoto(Number(e.target.value)); };
      document.getElementById("procChecksToggle").onclick = () => { procShowChecks = !procShowChecks; syncProcessUI(); draw2DScene(); };
      document.getElementById("procListToggle").onclick = () => {
        const p = document.getElementById("procPanel");
        p.style.display = p.style.display === "none" ? "block" : "none";
        renderProcessPanel();
      };
      document.getElementById("procLiveDraw").onclick = runLiveDrawInCad;
      document.getElementById("procClose").onclick = () => { clearProcess(); draw2DScene(); };
      document.getElementById("btnRunStream").onclick = runGenerateStream;
    }

    // Monotonic token attached to the function so standalone test slices don't need an outer let.
    async function displayTaskResult(data, preloadedProcess = null) {
      const displayToken = (displayTaskResult._seq = (displayTaskResult._seq || 0) + 1);
      lastTaskData = data;
      if (!data?._preserveRedlineCloseout && typeof resetRedlineCloseoutState2D === "function") {
        resetRedlineCloseoutState2D();
      }
      if (typeof dismissDryRunPreview2D === "function") {
        dismissDryRunPreview2D(true);
      }
      const dxfArtInit = (data.artifacts || []).find(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
      if (activeTab !== "revise") {
        revState = {
          dxfPath: dxfArtInit?.path || null,
          taskId: data.task_id || null,
          artifactName: dxfArtInit?.name || "drawing.dxf",
          sha256: dxfArtInit?.sha256 || null,
          units: "mm",
          entities: [],
          selectedEntity: null
        };
        lastNlDiffPair = null;
        document.getElementById("btnQuickDiff2D").style.display = "none";
      }
      highlightedHandle = null;
      highlightedHandleSet = null;
      savedRegionPins2D = [];
      editingPinIndex2D = null;
      renderPinChipsBar2D();
      closePromptPill2D();
      savedStageStateBeforeEnv = null;
      document.getElementById("vpEnvSample").style.display = "none";
      document.getElementById("vpDiff").style.display = "none";
      document.getElementById("vp2d").style.display = "block";

      const badges = document.getElementById("auditBadges");
      badges.innerHTML = "";
      const bMain = document.createElement("span");
      const projectionReview = data.status === "partial" || data.source_import?.review_required;
      bMain.className = "badge " + (!projectionReview && ["passed","complete"].includes(data.status) ? "ok" : "warn");
      bMain.textContent = `状态: ${data.status}${projectionReview ? "（待复核）" : ""} · ${data.task_id || ""}`;
      badges.appendChild(bMain);
      if (data.artifact_role === "working_copy") {
        const copyBadge = document.createElement("span");
        copyBadge.className = "badge warn";
        copyBadge.textContent = "工作副本 · 正式交付须另行验收";
        badges.appendChild(copyBadge);
      }

      if (data.drawing_readiness === "schematic_only") {
        const bSchem = document.createElement("span");
        bSchem.className = "badge warn";
        bSchem.style.cursor = "pointer";
        const uncCnt = (data.unconfirmed_mating_params || []).length;
        bSchem.textContent = `📐 示意图: ${uncCnt}项配合尺寸待确认（点此查看/补齐）`;
        bSchem.onclick = () => {
          const pf = document.getElementById("preflightCard2D");
          if (pf && pf.style.display !== "none") pf.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
          if (currentAcceptance2D) {
            renderAcceptancePanel2D(currentAcceptance2D);
            document.getElementById("acceptancePanel2D").style.display = "block";
          }
        };
        badges.appendChild(bSchem);
      } else if (data.drawing_readiness === "fit_ready" && (data.parameter_provenance || []).length > 0) {
        const bFit = document.createElement("span");
        bFit.className = "badge ok";
        bFit.style.cursor = "pointer";
        bFit.textContent = `🎯 配合图就绪: 尺寸100%可追溯`;
        bFit.onclick = () => {
          if (currentAcceptance2D) {
            renderAcceptancePanel2D(currentAcceptance2D);
            document.getElementById("acceptancePanel2D").style.display = "block";
          }
        };
        badges.appendChild(bFit);
      }
      if (data.rubric_score) {
        appendRubricBadge(data.rubric_score, badges);
      }
      const accPanelEl = document.getElementById("acceptancePanel2D");
      if (accPanelEl?.style) accPanelEl.style.display = "none";
      if (typeof nextStudioReqToken === "function") {
        nextStudioReqToken("acceptance");
        nextStudioReqToken("diff");
      }
      if (data.unified_acceptance) {
        data.unified_acceptance._bound = {
          dxfPath: dxfArtInit?.path || data.unified_acceptance.target_dxf?.path || null,
          sha256: dxfArtInit?.sha256 || data.unified_acceptance.target_dxf?.sha256 || null,
          fileName: dxfArtInit?.name || "drawing.dxf",
          versionLabel: "v0 原图",
          tier: data.unified_acceptance.tier || "light"
        };
        currentAcceptance2D = data.unified_acceptance;
        appendAcceptanceBadge(data.unified_acceptance, badges);
      } else {
        currentAcceptance2D = null;
      }

      if (data.audit_3d) {
        const b3 = document.createElement("span");
        b3.className = "badge ok";
        b3.textContent = `3D水密流形: ${data.audit_3d.watertight ? "通过" : "异常"} · 体积 ${Math.round(data.audit_3d.actual_volume_mm3)} mm³`;
        badges.appendChild(b3);
      }
      const s2d = data.audit_summary || data.sheet_2d?.audit_summary;
      if (s2d) {
        const b2 = document.createElement("span");
        b2.className = "badge " + ((s2d.errors || 0) === 0 ? "ok" : "warn");
        b2.textContent = `2D审计: 错误 ${s2d.errors ?? 0} / 警告 ${s2d.warnings ?? 0}`;
        badges.appendChild(b2);
      }

      const arts = data.artifacts || [];
      const has2DDxf = arts.some(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
      document.getElementById("btnSendToRevise").style.display = has2DDxf ? "inline-block" : "none";

      // Download chips (bound to active version state)
      renderArtifactBar2D(arts, dxfArtInit?.sha256 || null);

      // Load 2D Vector CAD Scene if task has a 2D DXF
      clearProcess();
      let sceneLoaded = false;
      if (has2DDxf && data.task_id) {
        const sr = await fetch(`/api/v1/tasks/${encodeURIComponent(data.task_id)}/cad-scene`, { headers: authHeaders() });
        if (displayToken !== displayTaskResult._seq) return;
        if (!sr.ok) {
          const errBody = typeof readJsonSafe === "function" ? await readJsonSafe(sr) : await sr.json().catch(() => ({}));
          const errMsg = typeof apiErrorText === "function" ? apiErrorText(errBody, sr.status) : `HTTP ${sr.status}`;
          setAlert(`图纸已生成，但矢量预览加载失败：${errMsg}（可直接在下方下载产物）`, "warn");
        }
        if (sr.ok) {
          const rawSceneData = await sr.json();
          const sceneData = (typeof unpackColumnarScene2D === "function") ? unpackColumnarScene2D(rawSceneData) : rawSceneData;
          if (displayToken !== displayTaskResult._seq) return;
          sceneLoaded = true;
          cadScene = sceneData;
          initVersionStack2D(cadScene.dxf_path, cadScene, cadScene.sha256, "v0 原图", arts, data.task_id);
          hiddenLayers.clear();
          renderLayerPanel();
          resizeCanvases();
          fit2DCamera();
          if (preloadedProcess && preloadedProcess.journal && (preloadedProcess.journal.stages || []).length) {
            setProcess(preloadedProcess.journal, preloadedProcess.checks, data.task_id);
          } else {
            await loadProcessForTask(data.task_id);
          }
        }
      }
      if (!sceneLoaded) {
        // Never leave the previous drawing on the canvas under the new task's badges / downloads:
        // the user could otherwise revise the wrong file.
        cadScene = null;
        versionStack2D = [];
        versionCursor2D = -1;
        currentVectorDiff2D = null;
        vectorDiffActive2D = false;
        legacyAuditIssues2D = [];
        syncVersionButtons2D();
        renderLayerPanel();
        draw2DScene();
      }
      if (displayToken !== displayTaskResult._seq) return;

      // Load 3D Crease-Edge Mesh if task has .obj
      const objArt = arts.find(a => a.name.endsWith(".obj"));
      const vp3d = document.getElementById("vp3d");
      const stage = document.getElementById("stage");
      if (objArt) {
        vp3d.style.display = "block";
        stage.classList.add("split");
        if (!has2DDxf) {
          document.getElementById("vp2d").style.display = "none";
          stage.classList.remove("split");
        }
        try {
          const objResp = await fetch(objArt.download_url, { headers: authHeaders() });
          if (!objResp.ok) throw new Error(`HTTP ${objResp.status}`);
          const objTxt = await objResp.text();
          if (displayToken !== displayTaskResult._seq) return;
          mesh3d = parseOBJWithCreaseEdges(objTxt);
        } catch (err) {
          mesh3d = null;
          setAlert(`三维模型预览加载失败：${typeof apiErrorText === "function" ? apiErrorText(err) : String(err)}`, "warn");
        }
        resizeCanvases();
      } else {
        vp3d.style.display = "none";
        stage.classList.remove("split");
        resizeCanvases();
      }
    }

