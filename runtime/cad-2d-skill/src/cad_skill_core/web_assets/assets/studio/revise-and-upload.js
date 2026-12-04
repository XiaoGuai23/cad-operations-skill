    // ===================== Step B: Visual DXF / DWG Upload, Highlight & Revision Studio =====================
    let dwgConverterStatus = { ready: false, active_driver: null, can_auto_install: true, hint_zh: "" };
    let pendingDwgUploadFile = null;

    async function refreshDwgConverterStatus() {
      try {
        const r = await fetch("/api/v1/drivers/dwg-status", { headers: authHeaders() });
        if (r.ok) {
          dwgConverterStatus = await r.json();
          let pill = document.getElementById("dwgConvBadge");
          const box = document.getElementById("driverBadges");
          if (box && !pill) {
            pill = document.createElement("span");
            pill.id = "dwgConvBadge";
            box.prepend(pill);
          }
          if (pill) {
            if (dwgConverterStatus.ready) {
              pill.className = "badge ok";
              pill.style.cursor = "default";
              pill.textContent = `DWG: ${dwgConverterStatus.active_driver}`;
              pill.title = dwgConverterStatus.hint_zh || "";
              pill.onclick = null;
            } else {
              pill.className = "badge";
              pill.style.cursor = "pointer";
              pill.style.borderColor = "var(--accent)";
              pill.style.color = "var(--accent)";
              pill.textContent = dwgConverterStatus.import_ready ? "DWG 可导入 · 配置导出"
                : dwgConverterStatus.export_ready ? "DWG 可导出 · 配置导入" : "⚡ 一键配置 DWG 转换器";
              pill.title = dwgConverterStatus.hint_zh || "点击自动下载配置免安装开源 LibreDWG 转换器";
              pill.onclick = () => installDwgConverterStudio(true);
            }
          }
          if (activeTab === "revise") renderReviseSidebar();
        }
      } catch (_) {}
    }

    async function installDwgConverterStudio(autoResume = true) {
      setAlert("⚡ 正在自动下载并校验开源 LibreDWG (dwg2dxf / dxf2dwg) 免安装转换组件，请稍候...");
      try {
        const r = await fetch("/api/v1/drivers/setup-dwg", {
          method: "POST",
          headers: authHeaders(),
          body: "{}"
        });
        const d = await r.json();
        if (!r.ok) {
          setAlert(d.detail || d.message_zh || JSON.stringify(d), "warn");
          return;
        }
        await refreshDwgConverterStatus();
        setAlert(`✅ ${d.message_zh || "DWG 转换器已就绪"}`, "ok");
        if (autoResume && pendingDwgUploadFile) {
          const resumeFile = pendingDwgUploadFile;
          pendingDwgUploadFile = null;
          await loadStudioFile(resumeFile);
        }
      } catch (err) {
        setAlert(`配置 DWG 转换器失败：${err}`, "error");
      }
    }

    function renderReviseSidebar() {
      const body = document.getElementById("sidebarBody");
      const activeName = revState.originalFilename || (revState.dxfPath ? revState.dxfPath.split(/[\\/]/).pop() : "");
      const fmtTag = revState.sourceFormat === "dwg"
        ? ` (DWG${revState.dwgVersion ? " " + esc(revState.dwgVersion) : ""} → DXF · ${esc(revState.conversionDriver || "auto")})`
        : "";
      const dwgStatusHtml = dwgConverterStatus.ready
        ? `<div id="revDwgStatusRow" style="font-size:11.5px;color:#34d399;margin-top:4px;">🟢 DWG 双向转译已就绪（当前引擎：${esc(dwgConverterStatus.active_driver)}）</div>`
        : `<div id="revDwgStatusRow" style="margin-top:6px;">
             <div>${dwgConverterStatus.import_ready ? "DWG 导入已就绪，导出待配置" : dwgConverterStatus.export_ready ? "DWG 导出已就绪，导入待配置" : ""}</div>
             <button type="button" class="secondary" data-action="install-dwg" style="width:100%;border-color:var(--accent);color:var(--accent);">
               ${pendingDwgUploadFile ? `⚡ 一键配置 DWG 转换器并打开 ${esc(pendingDwgUploadFile.name)}` : "⚡ 一键免安装配置开源 DWG 转换器 (LibreDWG)"}
             </button>
           </div>`;
      const boxSet = new Set((revState.boxSelectedHandles || []).map(h => String(h).toUpperCase()));
      const boxMatchedCount = boxSet.size
        ? revState.entities.filter(e => boxSet.has(String(e.handle).toUpperCase())).length
        : 0;
      const boxOptionHtml = boxSet.size
        ? `<option value="BOX_SELECTED" selected>🟦 仅显示框选/点选图元 (${boxMatchedCount})</option>`
        : "";
      body.innerHTML = `
        <div class="sec-title">第 1 步：导入现有 DXF / DWG 图纸</div>
        <button type="button" class="dropzone" data-action="trigger-upload" data-mode="dxf">📂 点击或拖拽上传本地 .dxf / .dwg 图纸进入改图台</button>
        <div style="font-size:11.5px;color:var(--muted);display:flex;justify-content:space-between;align-items:center;gap:6px;" id="revFileInfo">
          <span>${revState.dxfPath ? `当前基线：${esc(activeName)}${fmtTag} · SHA256: ${esc(String(revState.sha256 || "").slice(0,10))}...` : "尚未加载 DXF / DWG（也可在其他标签页生成后点右上角“送入局部改图台”）"}</span>
          ${revState.dxfPath ? `<button type="button" class="ghost" data-action="clear-drawing" style="padding:2px 7px;font-size:11px;color:#f87171;border-color:rgba(248,113,113,.35);flex-shrink:0;" title="移除当前已导入图纸">✕ 移除</button>` : ""}
        </div>
        ${dwgStatusHtml}

        <div class="sec-title">第 2 步：点击或框选图元（仅识别框内完整图元）</div>
        <div class="field full">
          <select id="revTypeFilter" data-change="render-entity-list">
            ${boxOptionHtml}
            <option value="ALL">全部可编辑图元 (${revState.entities.length})</option>
            <option value="LINE">直线 LINE</option>
            <option value="CIRCLE">圆孔 CIRCLE</option>
            <option value="LWPOLYLINE">多段线轮廓 LWPOLYLINE</option>
            <option value="DIMENSION">尺寸标注 DIMENSION</option>
          </select>
        </div>
        <div class="field full">
          <input type="text" id="revEntitySearch" data-input="rev-entity-search" value="${esc(typeof revEntitySearch2D === "string" ? revEntitySearch2D : "")}" placeholder="按句柄(#AF)、图层或类型搜索图元..." aria-label="按句柄、图层或类型搜索图元" />
        </div>
        <div id="revEntityCountInfo" style="font-size:11px;color:var(--muted);display:flex;justify-content:space-between;align-items:center;"></div>
        <div class="entity-list" id="revEntityList"></div>

        <div class="sec-title">第 3 步：零代码局部修改操作</div>
        <div class="field full">
          <label>改图动作</label>
          <select id="revOpKind" data-change="render-rev-op-params">
            <option value="delete_entities">删除选中图元 (delete_entities)</option>
            <option value="set_length">修改选中直线长度 (set_length)</option>
            <option value="resize_fixed_edge">固定边调整轮廓跨度 (resize_fixed_edge)</option>
            <option value="dimension_move">平移选中尺寸文字位置 (dimension_move)</option>
          </select>
        </div>
        <div id="revOpFields" class="form-grid"></div>
        <div class="row">
          <button type="button" class="secondary" data-action="exec-revision" data-dry-run="1" style="flex:1;">🔍 Dry-Run 预演</button>
          <button type="button" class="primary" data-action="exec-revision" data-dry-run="0" style="flex:1;">✅ 正式改图并对比</button>
        </div>

        <div class="sec-title" style="margin-top:6px;">第 4 步：检查点快照、回滚与 DWG 导出</div>
        <div class="row" style="gap:6px;">
          <button type="button" class="secondary" data-action="create-checkpoint" style="flex:1;">📸 保存检查点快照</button>
          <button type="button" class="secondary" data-action="rollback-checkpoint" style="flex:1;">⏪ 回滚最近快照</button>
        </div>
        <div class="row" style="gap:6px;margin-top:6px;">
          <button type="button" class="secondary" data-action="export-dwg" style="flex:1;">⬇ 导出当前图纸为 .dwg</button>
        </div>
      `;
      renderEntityList();
      renderRevOpParams();
      if (typeof syncActionFooterForMode2D === "function") syncActionFooterForMode2D();
    }

    async function exportCurrentDrawingAsDwg(explicitDxfPath = null, artifactSha = null) {
      const active = getActiveVersionBinding2D();
      const dxfPath = explicitDxfPath || active.dxfPath;
      const expectedSha = explicitDxfPath ? artifactSha : active.sha256;
      const taskId = (!dxfPath && active.taskId) ? active.taskId : null;
      if (!dxfPath && !taskId) {
        setAlert("请先加载或生成一份 DXF / DWG 图纸再导出 .dwg", "warn");
        return;
      }
      const baseStem = (active.originalFilename || (dxfPath ? dxfPath.split(/[\\/]/).pop() : "revised")).replace(/\.(dwg|dxf)$/i, "");
      setAlert("正在调用受信任 CAD / ODA / LibreDWG 驱动导出 .dwg...");
      const r = await fetch("/api/v1/tasks/export-dwg", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({
          dxf_path: dxfPath || null,
          task_id: taskId,
          artifact_name: active.artifactName || "drawing.dxf",
          expected_sha256: expectedSha || null,
          output_filename: `${baseStem}-revised.dwg`
        })
      });
      const d = await r.json();
      if (!r.ok) {
        setAlert(d.detail || d.error || JSON.stringify(d), "warn");
        return;
      }
      const dwgArt = (d.artifacts || [])[0];
      if (!dwgArt) {
        setAlert("未生成可下载的 .dwg 产物", "error");
        return;
      }
      const dl = await fetch(dwgArt.download_url, { headers: authHeaders() });
      if (!dl.ok) { setAlert("DWG 文件下载失败，请重试", "warn"); return; }
      const url = URL.createObjectURL(await dl.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = dwgArt.name;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setAlert(`✅ 已导出并下载 ${dwgArt.name}（驱动：${d.conversion_driver || "auto"} · ${d.dwg_version || "DWG"}）`, "ok");
    }

    async function createStudioCheckpoint() {
      const dxfPath = revState.dxfPath || cadScene?.dxf_path;
      if (!dxfPath) { setAlert("请先加载或生成一份 DXF 图纸再保存检查点", "warn"); return; }
      const r = await fetch("/api/v1/checkpoints", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ action: "create", dxf_path: dxfPath, label: "studio-manual" })
      });
      const d = await r.json();
      if (!r.ok) { setAlert(d.detail || d.error || JSON.stringify(d), "error"); return; }
      setAlert(`📸 已创建检查点 [${d.checkpoint_id}] · SHA256: ${(d.sha256 || "").slice(0, 12)}...`, "ok");
    }

    async function rollbackLatestStudioCheckpoint() {
      const dxfPath = revState.dxfPath || cadScene?.dxf_path;
      if (!dxfPath) { setAlert("请先加载一份图纸再回滚", "warn"); return; }
      const sourceScene = cadScene;
      const sourceRevision = revState;
      // Each committed edit has its own DXF. A saved checkpoint can belong to an earlier version.
      const lineage = new Set([dxfPath]);
      if (versionStack2D[versionCursor2D]?.dxfPath === dxfPath) {
        for (const node of versionStack2D.slice(0, versionCursor2D + 1)) lineage.add(node.dxfPath);
      }
      const lr = await fetch("/api/v1/checkpoints", {
        method: "POST", headers: authHeaders(), body: JSON.stringify({ action: "list" })
      });
      const ld = await lr.json();
      if (cadScene !== sourceScene || revState !== sourceRevision) return;
      if (!lr.ok) { setAlert(ld.error || ld.detail || JSON.stringify(ld), "error"); return; }
      const latest = (ld.checkpoints || []).find(cp => lineage.has(cp.source_dxf_path));
      if (!latest) { setAlert("当前图纸尚无可用检查点快照", "warn"); return; }
      const rr = await fetch("/api/v1/checkpoints", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ action: "rollback", checkpoint_id: latest.checkpoint_id, dxf_path: latest.source_dxf_path })
      });
      const rd = await rr.json();
      if (cadScene !== sourceScene || revState !== sourceRevision) return;
      if (!rr.ok) { setAlert(rd.detail || rd.error || JSON.stringify(rd), "error"); return; }
      cadScene = rd.scene;
      revState = {
        ...sourceRevision, dxfPath: rd.restored_dxf_path, sha256: rd.restored_sha256,
        units: rd.inventory.units, entities: rd.inventory.entities || [], selectedEntity: null,
        taskId: null, artifactName: null
      };
      lastTaskData = null;
      lastNlDiffPair = null;
      currentAcceptance2D = null;
      savedRegionPins2D = [];
      highlightedHandle = null;
      highlightedHandleSet = null;
      clearProcess();
      closePromptPill2D();
      renderPinChipsBar2D();
      document.getElementById("btnQuickDiff2D").style.display = "none";
      document.getElementById("vpDiff").style.display = "none";
      document.getElementById("vp2d").style.display = "block";
      document.getElementById("auditBadges").replaceChildren();
      renderArtifactBar2D([], rd.restored_sha256);
      initVersionStack2D(rd.restored_dxf_path, cadScene, rd.restored_sha256, "回滚快照", []);
      renderLayerPanel();
      resizeCanvases();
      fit2DCamera();
      if (activeTab === "revise") renderReviseSidebar();
      setAlert(`⏪ 已回滚至检查点 [${latest.checkpoint_id}]（原始哈希 ${(rd.restored_sha256 || "").slice(0, 12)}... 已恢复）！`, "ok");
    }

    function syncCanvasSelectionToReviseSidebar2D(handles) {
      const clean = Array.isArray(handles) ? handles.filter(Boolean).map(h => String(h).toUpperCase()) : [];
      revState.boxSelectedHandles = clean;
      if (clean.length && Array.isArray(revState.entities) && revState.entities.length) {
        const cset = new Set(clean);
        const matched = revState.entities.filter(e => cset.has(String(e.handle).toUpperCase()));
        revState.selectedEntity = matched[0] || null;
      } else if (!clean.length) {
        revState.selectedEntity = null;
      }
      if (activeTab === "revise") {
        renderReviseSidebar();
      }
    }

    let revEntitySearch2D = "";
    let revEntityLimit2D = 120;
    function _entityGeometryBox2D(ent) {
      const g = ent?.geometry;
      if (!g) return null;
      if (Array.isArray(g.bbox) && g.bbox.length === 4) return g.bbox;
      if (Array.isArray(g.center) && g.center.length >= 2) {
        const r = Math.max(Number(g.radius) || 5, 2);
        return [g.center[0] - r, g.center[1] - r, g.center[0] + r, g.center[1] + r];
      }
      if (Array.isArray(g.start) && Array.isArray(g.end)) {
        return [
          Math.min(g.start[0], g.end[0]),
          Math.min(g.start[1], g.end[1]),
          Math.max(g.start[0], g.end[0]),
          Math.max(g.start[1], g.end[1])
        ];
      }
      if (Array.isArray(g.points) && g.points.length) {
        let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
        for (const pt of g.points) {
          if (pt[0] < x0) x0 = pt[0];
          if (pt[1] < y0) y0 = pt[1];
          if (pt[0] > x1) x1 = pt[0];
          if (pt[1] > y1) y1 = pt[1];
        }
        if (Number.isFinite(x0)) return [x0, y0, x1, y1];
      }
      return null;
    }
    function focusEntityOnCanvas2D(ent) {
      if (!ent) return;
      let box = null;
      if (typeof computeHandlesBounds2D === "function") {
        const hb = computeHandlesBounds2D([ent.handle]);
        if (hb && Number.isFinite(hb.wx0)) box = [hb.wx0, hb.wy0, hb.wx1, hb.wy1];
      }
      if (!box) box = _entityGeometryBox2D(ent);
      if (box && typeof zoom2DToBox === "function") {
        zoom2DToBox(box, 3.2);
      }
    }
    function renderEntityList() {
      const box = document.getElementById("revEntityList");
      if (!box) return;
      const boxSet = new Set((revState.boxSelectedHandles || []).map(h => String(h).toUpperCase()));
      const flt = document.getElementById("revTypeFilter")?.value || (boxSet.size ? "BOX_SELECTED" : "ALL");
      const rawSearch = document.getElementById("revEntitySearch")?.value ?? (typeof revEntitySearch2D === "string" ? revEntitySearch2D : "");
      const q = String(rawSearch || "").trim().toLowerCase();
      const qHandle = q.replace(/^#/, "");
      const limit = typeof revEntityLimit2D === "number" && revEntityLimit2D > 0 ? revEntityLimit2D : 120;
      box.innerHTML = "";
      box.replaceChildren?.();
      const allEntities = Array.isArray(revState.entities) ? revState.entities : [];
      const list = allEntities.filter(e => {
        const typeOk = flt === "BOX_SELECTED"
          ? boxSet.has(String(e.handle).toUpperCase())
          : (flt === "ALL" || e.type === flt);
        if (!typeOk) return false;
        if (!q) return true;
        const hStr = String(e.handle || "").toLowerCase();
        const lStr = String(e.layer || "").toLowerCase();
        const tStr = String(e.type || "").toLowerCase();
        return (qHandle && hStr.includes(qHandle)) || lStr.includes(q) || tStr.includes(q);
      });
      const shown = list.slice(0, limit);
      const countEl = document.getElementById("revEntityCountInfo");
      if (countEl) {
        countEl.textContent = list.length
          ? `已列出 ${shown.length} / ${list.length}${allEntities.length !== list.length ? `（全图共 ${allEntities.length} 项）` : ""} · 点击行可在画布居中定位`
          : `已列出 0 / 0${allEntities.length ? `（全图共 ${allEntities.length} 项）` : ""}`;
      }
      if (!list.length) {
        box.innerHTML = `<div style="padding:10px;color:var(--muted);">${flt === "BOX_SELECTED" ? "框内无完整可编辑图元（已排除框外穿透图元）" : (q ? "未找到匹配搜索词的图元" : "无匹配图元")}</div>`;
        return;
      }
      shown.forEach(ent => {
        const row = document.createElement("div");
        const isSel = revState.selectedEntity?.handle === ent.handle
          || (flt === "BOX_SELECTED" && boxSet.has(String(ent.handle).toUpperCase()));
        row.className = "ent-row" + (isSel ? " selected" : "");
        let brief = "";
        if (ent.geometry?.radius) brief = `R=${ent.geometry.radius}`;
        else if (ent.geometry?.length) brief = `L=${ent.geometry.length}`;
        row.innerHTML = `<span>#${esc(ent.handle)} · ${esc(ent.type)} [${esc(ent.layer)}]</span><span>${esc(brief)}</span>`;
        row.onclick = () => {
          revState.selectedEntity = ent;
          revState.boxSelectedHandles = [String(ent.handle).toUpperCase()];
          highlightedHandle = ent.handle;
          highlightedHandleSet = new Set([ent.handle]);
          document.getElementById("vpDiff").style.display = "none";
          document.getElementById("vp2d").style.display = "block";
          focusEntityOnCanvas2D(ent);
          renderEntityList();
          renderRevOpParams();
          draw2DScene();
        };
        box.appendChild(row);
      });
      if (list.length > shown.length) {
        const moreWrap = document.createElement("div");
        moreWrap.style.padding = "6px 8px";
        const moreBtn = document.createElement("button");
        moreBtn.type = "button";
        moreBtn.className = "secondary";
        moreBtn.dataset.action = "load-more-entities";
        moreBtn.style.cssText = "width:100%;font-size:11.5px;padding:5px 8px;";
        moreBtn.textContent = `⬇ 加载更多图元（已列出 ${shown.length} / ${list.length}，剩余 ${list.length - shown.length} 项）`;
        moreWrap.appendChild(moreBtn);
        box.appendChild(moreWrap);
      }
    }

    function renderRevOpParams() {
      const box = document.getElementById("revOpFields");
      if (!box) return;
      const op = document.getElementById("revOpKind").value;
      const sel = revState.selectedEntity;
      const multiDelDefault = (Array.isArray(revState.boxSelectedHandles) && revState.boxSelectedHandles.length > 1)
        ? revState.boxSelectedHandles.join(",")
        : (sel?.handle || "");
      if (op === "delete_entities") {
        box.innerHTML = `<div class="field full"><label>目标图元 Handle（多选以逗号分隔）</label><input id="ro_target" value="${esc(multiDelDefault)}" /></div>`;
      } else if (op === "set_length") {
        box.innerHTML = `
          <div class="field"><label>直线 Handle</label><input id="ro_target" value="${esc(sel?.handle)}" /></div>
          <div class="field"><label>新长度 (${esc(StudioMeasurement.unit(revState.units))})</label><input type="number" id="ro_len" value="80" /></div>
          <div class="field full"><label>不动端点</label><select id="ro_fixed"><option value="start">固定起点 (start)</option><option value="end">固定终点 (end)</option></select></div>
        `;
      } else if (op === "resize_fixed_edge") {
        box.innerHTML = `
          <div class="field"><label>轮廓 Handle</label><input id="ro_target" value="${esc(sel?.handle)}" /></div>
          <div class="field"><label>新跨度尺寸 (${esc(StudioMeasurement.unit(revState.units))})</label><input type="number" id="ro_size" value="120" /></div>
          <div class="field"><label>方向轴</label><select id="ro_axis"><option value="x">水平 X 轴</option><option value="y">竖直 Y 轴</option></select></div>
          <div class="field"><label>固定侧</label><select id="ro_fixed"><option value="min">固定小坐标侧 (min)</option><option value="max">固定大坐标侧 (max)</option></select></div>
        `;
      } else {
        box.innerHTML = `
          <div class="field"><label>标注 Handle</label><input id="ro_target" value="${esc(sel?.handle)}" /></div>
          <div class="field"><label>新位置 X,Y</label><input id="ro_pos" value="120,90" /></div>
        `;
      }
    }

    async function executeRevision(dryRun) {
      if (!revState.sha256) { setAlert("请先上传或导入一份 DXF 图纸", "error"); return; }
      const opKind = document.getElementById("revOpKind").value;
      const target = document.getElementById("ro_target")?.value.trim();
      if (!target) { setAlert("请先在上方图元列表中点击或框选目标图元", "warn"); return; }

      let opObj = { id: "op-1", type: opKind };
      if (opKind === "delete_entities") {
        const targetHandles = target.split(/[\s,;，；]+/).map(s => s.replace(/^#/, "").trim()).filter(Boolean);
        opObj.targets = targetHandles.map(h => ({ handle: h }));
      }
      else if (opKind === "set_length") {
        opObj.target = { handle: target };
        opObj.length = numField("ro_len");
        opObj.fixed = document.getElementById("ro_fixed").value;
      } else if (opKind === "resize_fixed_edge") {
        opObj.targets = [{ handle: target }];
        opObj.axis = document.getElementById("ro_axis").value;
        opObj.fixed = document.getElementById("ro_fixed").value;
        opObj.size = numField("ro_size");
      } else {
        const [px, py] = String(document.getElementById("ro_pos").value || "").split(/\s*[,，]\s*/).map(Number);
        opObj.target = { handle: target };
        opObj.position = [px, py];
      }

      const reqBody = {
        dxf_path: revState.dxfPath,
        task_id: revState.dxfPath ? null : revState.taskId,
        artifact_name: revState.artifactName || "drawing.dxf",
        dry_run: dryRun,
        plan: {
          schema: "cad-revision/v1",
          baseline_sha256: revState.sha256,
          units: revState.units,
          tolerance: 1e-4,
          operations: [opObj]
        }
      };

      const sourceRevision = revState;
      const sourceScene = cadScene;
      const r = await fetch("/api/v1/tasks/revise", { method: "POST", headers: authHeaders(), body: JSON.stringify(reqBody) });
      const d = await r.json();
      if (!r.ok) { setAlert(d.error || d.detail || JSON.stringify(d), "error"); return; }
      if (revState !== sourceRevision || cadScene !== sourceScene) return;
      if (dryRun) {
        setAlert("✅ Dry-Run 安全预演验证通过！几何约束合法，可放心点击“正式改图并对比”。", "ok");
        return;
      }

      setAlert("✅ 改图已完成！正在生成修改前后分屏对比审阅图...", "ok");
      const newDxfArt = (d.artifacts || []).find(a => a.name.endsWith(".dxf"));
      if (newDxfArt?.path && d.scene && d.inventory) {
        const beforeP = sourceRevision.dxfPath || sourceScene?.dxf_path;
        selectRevisedDrawing2D({ ...d, output_path: newDxfArt.path }, "正式改图");
        renderArtifactBar2D(d.artifacts, revState.sha256);
        renderLayerPanel();
        draw2DScene();
        if (beforeP) {
          const diffToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken("diff") : 0;
          const dr = await fetch("/api/v1/tasks/diff", {
            method: "POST", headers: authHeaders(),
            body: JSON.stringify({ before_dxf_path: beforeP, after_dxf_path: newDxfArt.path })
          });
          if (typeof isStudioReqCurrent === "function" && !isStudioReqCurrent("diff", diffToken)) return;
          if (cadScene !== d.scene) return;
          if (dr.ok) {
            const diffData = await dr.json();
            if ((typeof isStudioReqCurrent !== "function" || isStudioReqCurrent("diff", diffToken)) && cadScene === d.scene) {
              await showBeforeAfterDiff(diffData, d);
            }
          } else {
            setAlert("改图已保存，暂时无法显示对比图。", "warn");
          }
        }
        return;
      }
      await displayTaskResult(d);
    }

    async function showBeforeAfterDiff(diffData, revTaskData) {
      const sourceScene = cadScene;
      savedStageStateBeforeEnv = null;
      document.getElementById("vpEnvSample").style.display = "none";
      document.getElementById("vp2d").style.display = "none";
      document.getElementById("vp3d").style.display = "none";
      document.getElementById("stage").classList.remove("split");
      const vpDiff = document.getElementById("vpDiff");
      vpDiff.style.display = "block";

      const arts = diffData.artifacts || [];
      const bArt = arts.find(a => a.name.includes("before") && a.name.endsWith(".png")) || arts[0];
      const aArt = arts.find(a => a.name.includes("after") && a.name.endsWith(".png")) || arts[1];

      const fetchImg = async art => {
        if (!art) return "";
        try {
          const res = await fetch(art.download_url, { headers: authHeaders() });
          if (!res.ok) return "";
          return URL.createObjectURL(await res.blob());
        } catch (_) { return ""; }
      };
      const bUrl = await fetchImg(bArt), aUrl = await fetchImg(aArt);
      if (sourceScene !== cadScene) {
        for (const u of [bUrl, aUrl]) if (u) URL.revokeObjectURL(u);
        return;
      }
      // Release the previous before/after images so repeated diffs don't leak blobs.
      for (const u of (globalThis.__studioDiffBlobUrls || [])) URL.revokeObjectURL(u);
      globalThis.__studioDiffBlobUrls = [bUrl, aUrl].filter(Boolean);
      document.getElementById("diffGrid").innerHTML = `
        <div class="diff-card"><div class="badge">修改前基线 (Before)</div>${bUrl ? `<img src="${bUrl}" />` : ""}</div>
        <div class="diff-card"><div class="badge ok">修改后结果 (After · 邻域问题 ${(diffData.issues||[]).length} 项)</div>${aUrl ? `<img src="${aUrl}" />` : ""}</div>
      `;

      // Always bind bottom download & DWG export chips strictly to the currently selected active version
      syncActiveVersionExports2D();
    }

    // Send generated drawing directly into Revision Studio
    document.getElementById("btnSendToRevise").onclick = async () => {
      if (!lastTaskData) return;
      const dxfArt = (lastTaskData.artifacts || []).find(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
      if (!dxfArt) return;
      const invResp = await fetch("/api/v1/tasks/inventory", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ task_id: lastTaskData.task_id, artifact_name: dxfArt.name })
      });
      if (invResp.ok) {
        const inv = await invResp.json();
        revState = {
          dxfPath: inv.path,
          taskId: lastTaskData.task_id,
          artifactName: dxfArt.name,
          sha256: inv.sha256,
          units: inv.units,
          entities: inv.entities || [],
          selectedEntity: null
        };
        const version = versionStack2D[versionCursor2D];
        if (version?.dxfPath === inv.path && version.sha256 === inv.sha256) version.revision = { ...revState };
        switchTab("revise");
      }
    };

    // ===================== Drag & Drop / File Upload (.dxf + .dwg + 3D + docs) =====================
    let uploadMode = "doc";
    function triggerUpload(mode) {
      uploadMode = mode;
      const inp = document.getElementById("hiddenFileInput");
      if (mode === "dxf") inp.accept = ".dxf,.dwg";
      else if (mode === "model3d") inp.accept = ".step,.stp,.iges,.igs,.stl,.obj,.glb";
      else if (mode === "step-tool") inp.accept = ".step,.stp";
      else inp.accept = ".md,.txt,.csv,.tsv,.docx,.pdf";
      inp.click();
    }

    document.getElementById("hiddenFileInput").onchange = async e => {
      const file = e.target.files[0];
      if (!file) return;
      try { await loadStudioFile(file); }
      catch (err) { setAlert(`上传文件失败：${apiErrorText(err)}`, "error"); }
      finally { e.target.value = ""; }
    };

    document.addEventListener("dragover", e => {
      const dz = e.target?.closest?.(".dropzone");
      const onStage = e.target?.closest?.("#stage");
      if (!dz && !onStage) return;
      e.preventDefault();
      if (dz) dz.classList.add("drag");
    });

    document.addEventListener("dragleave", e => {
      const dz = e.target?.closest?.(".dropzone");
      if (dz && !dz.contains(e.relatedTarget)) dz.classList.remove("drag");
    });

    document.addEventListener("drop", async e => {
      const dz = e.target?.closest?.(".dropzone");
      const onStage = e.target?.closest?.("#stage");
      if (!dz && !onStage) return;
      e.preventDefault();
      document.querySelectorAll(".dropzone.drag").forEach(el => el.classList.remove("drag"));
      const file = e.dataTransfer?.files?.[0];
      if (!file) return;
      try { await loadStudioFile(file); }
      catch (err) { setAlert(`拖拽上传失败：${apiErrorText(err)}`, "error"); }
    });

    async function loadFlangeRedline(button) {
      button.disabled = true;
      try {
        const root = "/assets/flange-redline/";
        const [drawing, journalFile] = await Promise.all([fetch(root+"flange.dxf"), fetch(root+"journal.json")]);
        if (!drawing.ok || !journalFile.ok) throw new Error("未能加载法兰案例");
        const journal = await journalFile.json();
        const scene = await loadStudioFile(new File([await drawing.blob()], "flange.dxf"), false);
        if (!scene || scene !== cadScene) return;
        if (scene.sha256 !== journal.dxf_sha256) throw new Error("制图记录与法兰样图版本不一致");
        flangeBaseline = scene;
        setProcess(journal, null);
        procPlayToggle();
        setAlert("可暂停回放。点选或框选一个安装孔，提交批注即可预览四孔的修改范围。", "ok");
      } catch (err) { setAlert(apiErrorText(err), "error"); }
      finally { button.disabled = false; }
    }

    const MAX_STUDIO_UPLOAD_BYTES = 32 * 1024 * 1024;
    function renderBriefUploadFailure2D(fileName, stageLabel, reasonText) {
      const _esc = typeof esc === "function" ? esc : (s => String(s ?? ""));
      const box = document.getElementById("briefUploadStatus2D");
      if (box?.style) {
        box.style.display = "block";
        box.className = "alert error";
        box.innerHTML =
          `<div><strong>❌ ${_esc(stageLabel)}</strong> · 文件：<code>${_esc(fileName)}</code></div>` +
          `<div style="margin-top:3px;font-size:11.5px;line-height:1.45;">原因：${_esc(reasonText)}</div>` +
          `<div class="row" style="margin-top:6px;gap:6px;">` +
          `<button type="button" class="secondary" data-action="trigger-upload" data-mode="doc" style="font-size:11.5px;">📂 重新选择文件</button>` +
          `</div>`;
      }
      setAlert(`❌ ${stageLabel}（${fileName}）：${reasonText}（可点击左侧“重新选择文件”重传）`, "error");
    }
    function clearBriefUploadStatus2D() {
      const box = document.getElementById("briefUploadStatus2D");
      if (box?.style) {
        box.style.display = "none";
        box.innerHTML = "";
      }
    }
    async function loadStudioFile(file, showRevisionForm = true) {
      if (typeof file.size === "number" && file.size > MAX_STUDIO_UPLOAD_BYTES) {
        setAlert(`文件过大（${(file.size / (1024 * 1024)).toFixed(1)} MiB），单次上传上限为 32 MiB`, "error");
        return;
      }
      const lowerName = file.name.toLowerCase();
      const isCadFile = lowerName.endsWith(".dxf") || lowerName.endsWith(".dwg");
      const is3DModelFile = /\.(step|stp|iges|igs|stl|obj|glb)$/.test(lowerName);
      const curUploadMode = typeof uploadMode !== "undefined" ? uploadMode : "doc";
      const reqChannel = (is3DModelFile && curUploadMode === "step-tool") ? "open-step-tool" : "open-file";
      const reqToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken(reqChannel) : 0;
      const isCurrentOpen = () => (typeof isStudioReqCurrent === "function" ? isStudioReqCurrent(reqChannel, reqToken) : true);
      if (!isCadFile && !is3DModelFile) clearBriefUploadStatus2D();

      setAlert(lowerName.endsWith(".dwg") ? `正在安全上传并自动转译 DWG 图纸 ${file.name}...` : `正在安全上传并解析 ${file.name}...`);
      const upHeaders = { ...authHeaders(), "Content-Type": "application/octet-stream" };
      const r = await fetch(`/api/v1/uploads/raw?filename=${encodeURIComponent(file.name)}`, {
        method: "POST",
        headers: upHeaders,
        body: file,
      });
      const d = await readJsonSafe(r);
      if (!isCurrentOpen()) return;
      if (!r.ok) {
        if (d.status === "dwg_converter_unavailable") {
          pendingDwgUploadFile = file;
          dwgConverterStatus = { ...dwgConverterStatus, import_ready: false, ready: false };
          if (activeTab === "revise" || showRevisionForm) {
            if (activeTab !== "revise") switchTab("revise");
            else renderReviseSidebar();
          }
          setAlert(`⚠️ 检测到尚未配置 DWG 转换器 —— 请点击左侧「⚡ 一键配置 DWG 转换器并打开 ${file.name}」自动完成免安装配置！`, "warn");
          return;
        }
        if (!isCadFile && !is3DModelFile) {
          renderBriefUploadFailure2D(file.name, "文件上传失败", apiErrorText(d, r.status));
        } else {
          setAlert(apiErrorText(d, r.status), "error");
        }
        return;
      }
      pendingDwgUploadFile = null;

      if (isCadFile && d.inventory) {
        const srcFmt = d.source_format || (lowerName.endsWith(".dwg") ? "dwg" : "dxf");
        revState = {
          dxfPath: d.uploaded_path,
          originalDwgPath: d.original_dwg_path || null,
          originalFilename: file.name,
          sourceFormat: srcFmt,
          dwgVersion: d.dwg_version || null,
          conversionDriver: d.conversion_driver || null,
          taskId: null,
          sha256: d.inventory.sha256,
          units: d.inventory.units,
          entities: d.inventory.entities || [],
          selectedEntity: null
        };
        if (d.unified_acceptance) {
          d.unified_acceptance._bound = {
            dxfPath: d.uploaded_path,
            sha256: d.inventory.sha256,
            fileName: file.name,
            versionLabel: srcFmt === "dwg" ? "v0 导入 DWG" : "v0 导入",
            tier: d.unified_acceptance.tier || "light"
          };
          currentAcceptance2D = d.unified_acceptance;
        } else {
          currentAcceptance2D = null;
        }
        if (d.scene) {
          clearProcess();
          lastTaskData = null;
          lastNlDiffPair = null;
          document.getElementById("btnQuickDiff2D").style.display = "none";
          document.getElementById("artifactBar").replaceChildren();
          savedRegionPins2D = [];
          highlightedHandleSet = null;
          highlightedHandle = null;
          renderPinChipsBar2D();
          closePromptPill2D();
          cadScene = d.scene;
          initVersionStack2D(d.uploaded_path, d.scene, d.inventory.sha256, srcFmt === "dwg" ? "v0 导入 DWG" : "v0 导入");
          if (d.legacy_audit?.issues?.length) {
            legacyAuditIssues2D = d.legacy_audit.issues;
            const cleanable = (d.legacy_audit.summary?.degenerate_count || 0) + (d.legacy_audit.summary?.duplicate_count || 0) + (d.legacy_audit.summary?.topology_gap_count || 0);
            document.getElementById("btnLegacyClean2D").style.display = cleanable > 0 ? "inline-block" : "none";
          }
          hiddenLayers.clear();
          savedStageStateBeforeEnv = null;
          document.getElementById("vpEnvSample").style.display = "none";
          document.getElementById("vpDiff").style.display = "none";
          document.getElementById("vp3d").style.display = "none";
          document.getElementById("vp2d").style.display = "block";
          document.getElementById("stage").classList.remove("split");
          renderLayerPanel();
          resizeCanvases();
          fit2DCamera();
        }
        if (d.rubric_score) {
          const badges = document.getElementById("auditBadges");
          const badgeLabel = srcFmt === "dwg"
            ? `已加载本地 DWG (${d.dwg_version || "DWG"} → DXF · ${d.conversion_driver || "auto"}): ${file.name}`
            : `已加载本地 DXF: ${file.name}`;
          badges.innerHTML = `<span class="badge ok">${esc(badgeLabel)}</span>`;
          appendRubricBadge(d.rubric_score, badges);
          if (d.unified_acceptance) {
            if (typeof bindAcceptanceToActive2D === "function") bindAcceptanceToActive2D(d.unified_acceptance);
            else currentAcceptance2D = d.unified_acceptance;
            appendAcceptanceBadge(d.unified_acceptance, badges);
          }
        }
        if (showRevisionForm || activeTab === "revise") renderReviseSidebar();
        if (typeof syncActionFooterForMode2D === "function") syncActionFooterForMode2D();
        const fmtUpper = srcFmt.toUpperCase();
        const convNote = srcFmt === "dwg" ? `（已通过 ${d.conversion_driver || "auto"} 转换为 DXF，原图等价性待核验）` : "";
        setAlert(`✅ 已加载 ${fmtUpper}${convNote}（共 ${revState.entities.length} 个可编辑图元），点击顶部徽章可查看 100 分制体检明细！`, "ok");
        return d.scene;
      } else if (is3DModelFile || d.is_3d_model) {
        if (curUploadMode === "step-tool") {
          external3DState.toolPath = d.uploaded_path;
          external3DState.toolName = file.name;
          if (typeof uploadMode !== "undefined") uploadMode = "model3d";
          const toolInfo = document.getElementById("ext3dToolInfo");
          if (toolInfo) toolInfo.textContent = `工具模型：${file.name}`;
          setAlert(`🧩 已加载工具 STEP 模型 ${file.name}，可点击「执行双 STEP 布尔运算」。`, "ok");
          return d;
        }
        external3DState.primaryPath = d.uploaded_path;
        external3DState.primaryName = file.name;
        if (activeTab !== "model3d") switchTab("model3d");
        const m3dSel = document.getElementById("m3dMode");
        if (m3dSel && m3dSel.value !== "external_3d_project") {
          m3dSel.value = "external_3d_project";
          syncM3DFields();
        } else {
          const infoEl = document.getElementById("ext3dFileInfo");
          if (infoEl) infoEl.textContent = `已加载主模型：${file.name}`;
        }
        // Local instant 3D preview for uploaded STL / OBJ files
        if ((lowerName.endsWith(".stl") || lowerName.endsWith(".obj")) && typeof file.arrayBuffer === "function") {
          try {
            let parsed = null;
            if (lowerName.endsWith(".obj")) {
              const txt = await file.text();
              if (!isCurrentOpen()) return;
              parsed = parseOBJWithCreaseEdges(txt);
            } else {
              const buf = await file.arrayBuffer();
              if (!isCurrentOpen()) return;
              parsed = parseSTLWithCreaseEdges(buf);
            }
            if (parsed) {
              mesh3d = parsed;
              reset3DView();
              document.getElementById("vpEnvSample").style.display = "none";
              document.getElementById("vpDiff").style.display = "none";
              document.getElementById("vp3d").style.display = "block";
              if (cadScene) {
                document.getElementById("vp2d").style.display = "block";
                document.getElementById("stage").classList.add("split");
              } else {
                document.getElementById("vp2d").style.display = "none";
                document.getElementById("stage").classList.remove("split");
              }
              resizeCanvases();
              draw3D();
            }
          } catch (_) {}
        }
        setAlert(`📦 已上传外部 3D 模型 ${file.name}，点击「生成消隐三视图 / 剖视 DXF」即可投影出图！`, "ok");
        return d;
      } else {
        const compResp = await fetch("/api/v1/tasks/compile", {
          method: "POST", headers: authHeaders(),
          body: JSON.stringify({ input_paths: [d.uploaded_path] })
        });
        const comp = await readJsonSafe(compResp);
        if (!isCurrentOpen()) return;
        if (!compResp.ok || !comp.spec) {
          const reason = comp.preflight_message_zh || apiErrorText(comp, compResp.status) || "无法从文档中解析出有效的工程制图规约";
          if (comp.validation && activeTab === "mech2d" && typeof renderPreflightCard2D === "function") {
            renderPreflightCard2D(comp);
          }
          renderBriefUploadFailure2D(file.name, "项目书解析失败", reason);
          return;
        }
        clearBriefUploadStatus2D();
        if (activeTab === "mech2d") renderPreflightCard2D(comp);
        if ((comp.readiness || comp.validation?.readiness) === "schematic_only") {
          setAlert(`⚠️ 已解析文档（${comp.spec.project.name}）：${comp.preflight_message_zh}`, "warn");
          return;
        }
        setAlert(`✅ 已从文档提取工程规约（图名：${comp.spec.project.name}），正在自动渲染图纸...`, "ok");
        const genR = await fetch("/api/v1/tasks/generate", {
          method: "POST", headers: authHeaders(),
          body: JSON.stringify({ domain: "mechanical_2d", spec: comp.spec })
        });
        const genData = await readJsonSafe(genR);
        if (!isCurrentOpen()) return;
        if (!genR.ok) {
          renderBriefUploadFailure2D(file.name, "自动出图失败", apiErrorText(genData, genR.status));
          return;
        }
        await displayTaskResult(genData);
      }
    }

    async function runExternal3DProjectStudio() {
      if (!external3DState.primaryPath) {
        setAlert("请先点击上方上传一个外部 .step / .stp / .iges / .stl / .obj 三维模型。", "warn");
        return;
      }
      const btn = document.getElementById("btnProject3DNow");
      const reqToken = nextStudioReqToken("project3d");
      if (btn) btn.disabled = true;
      setAlert(`正在对 ${external3DState.primaryName} 执行消隐投影并生成工程图...`);
      try {
        const r = await fetch("/api/v1/tasks/project-3d", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({
            input_3d_path: external3DState.primaryPath,
            project_name: (document.getElementById("ext3dProjName")?.value || "").trim() || null,
            drawing_number: (document.getElementById("ext3dDrawNo")?.value || "HLR-01").trim(),
            section_mode: document.getElementById("ext3dSection")?.value || "none",
            sheet_size: document.getElementById("ext3dSheet")?.value || "A3",
          }),
        });
        const d = await readJsonSafe(r);
        if (!isStudioReqCurrent("project3d", reqToken)) return;
        if (!r.ok) {
          setAlert(`外部 3D 投影失败：${apiErrorText(d, r.status)}`, "error");
          return;
        }
        await displayTaskResult(d);
        setAlert(`✅ 已完成 ${external3DState.primaryName} 消隐工程图投影（图幅 ${document.getElementById("ext3dSheet")?.value || "A3"}），可下载 DXF/SVG/PNG！`, "ok");
      } catch (err) {
        if (isStudioReqCurrent("project3d", reqToken)) setAlert(`外部 3D 投影失败：${apiErrorText(err)}`, "error");
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function runStepBooleanStudio() {
      if (!external3DState.primaryPath || !external3DState.toolPath) {
        setAlert("双 STEP 布尔运算需要先上传主 STEP 模型和第二个工具 STEP 模型。", "warn");
        return;
      }
      const btn = document.getElementById("btnBoolStepNow");
      const op = document.getElementById("ext3dBoolOp")?.value || "cut";
      const reqToken = nextStudioReqToken("boolstep");
      if (btn) btn.disabled = true;
      setAlert(`正在执行 STEP 布尔运算 (${op}) 并重开核对实体数量与体积...`);
      try {
        const r = await fetch("/api/v1/tasks/boolean-step", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({
            base_path: external3DState.primaryPath,
            tool_path: external3DState.toolPath,
            operation: op,
          }),
        });
        const d = await readJsonSafe(r);
        if (!isStudioReqCurrent("boolstep", reqToken)) return;
        if (!r.ok) {
          setAlert(`STEP 布尔运算失败：${apiErrorText(d, r.status)}`, "error");
          return;
        }
        if (d.output_path) {
          external3DState.primaryPath = d.output_path;
          external3DState.primaryName = d.output_path.split(/[\\/]/).pop();
          const infoEl = document.getElementById("ext3dFileInfo");
          if (infoEl) infoEl.textContent = `已更新主模型为布尔结果：${external3DState.primaryName}`;
        }
        if (Array.isArray(d.artifacts)) renderArtifactBar2D(d.artifacts, null);
        const rawVol = typeof d.volume_mm3 === "number" ? d.volume_mm3 : d.result_volume_mm3;
        const rawSolids = d.solid_count != null ? d.solid_count : d.result_solids;
        const vol = typeof rawVol === "number" ? ` · 体积 ${rawVol.toFixed(2)} mm³` : "";
        const solids = rawSolids != null ? ` · 实体数 ${rawSolids}` : "";
        setAlert(`✅ STEP 布尔运算 (${op}) 完成${solids}${vol}，已自动设为主模型，可直接投影三视图或点击下方下载 .step！`, "ok");
      } catch (err) {
        if (isStudioReqCurrent("boolstep", reqToken)) setAlert(`STEP 布尔运算失败：${apiErrorText(err)}`, "error");
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // ===================== Main Run Buttons & Tab Switching =====================
    let syncGenerateAbort2D = null;
    document.getElementById("btnRunSync").onclick = async () => {
      const btn = document.getElementById("btnRunSync");
      if (syncGenerateAbort2D) {
        syncGenerateAbort2D.abort();
        syncGenerateAbort2D = null;
        if (btn) btn.textContent = "⚡ 立即生成并交互预览";
        setAlert("已取消正在进行的出图请求。", "warn");
        return;
      }
      const ctrl = typeof AbortController === "function" ? new AbortController() : null;
      syncGenerateAbort2D = ctrl;
      const reqToken = nextStudioReqToken("syncGen");
      if (btn) btn.textContent = "⏹ 取消正在生成的请求";
      try {
        if (activeTab === "model3d" && document.getElementById("m3dMode")?.value === "assembly_coupled_3d") {
          const hasPrompt = Boolean((document.getElementById("asmChgPrompt")?.value || "").trim());
          await runCoupledAssemblyChangeStudio(!hasPrompt && !currentAssemblyChangeState.taskId);
          return;
        }
        if (activeTab === "model3d" && document.getElementById("m3dMode")?.value === "external_3d_project") {
          await runExternal3DProjectStudio();
          return;
        }
        const payload = buildGeneratePayload();
        if (activeTab === "mech2d" && payload.markdown_brief) {
          const cont = resolveEffectiveBriefWithContinuation2D(payload.markdown_brief);
          payload.markdown_brief = cont.markdown_text;
          if (cont.supplemental_text) {
            payload.supplemental_brief = cont.supplemental_text;
          }
          const compR = await fetch("/api/v1/tasks/compile", {
            method: "POST", headers: authHeaders(), signal: ctrl?.signal,
            body: JSON.stringify({ markdown_text: cont.markdown_text, supplemental_text: cont.supplemental_text })
          });
          if (!isStudioReqCurrent("syncGen", reqToken)) return;
          if (compR.ok) {
            const compD = await readJsonSafe(compR);
            renderPreflightCard2D(compD);
            if (cont.was_continued && document.getElementById("m2dBrief")) {
              document.getElementById("m2dBrief").value = cont.merged_brief_display;
            }
            const rd = compD.readiness || compD.validation?.readiness;
            if (rd === "incomplete") {
              setAlert(compD.preflight_message_zh || "参数缺失或存在冲突，请先修正后再生成。", "error");
              return;
            }
            if (rd === "schematic_only") {
              pendingSchematicContext2D = {
                baseBrief: cont.merged_brief_display,
                unconfirmedParams: compD.unconfirmed_mating_params || []
              };
              setAlert(`⚠️ 出图前发现未指定配合尺寸：${compD.preflight_message_zh}（可直接填左侧待补框，或在主输入框追补尺寸）`, "warn");
              const firstMiss = (compD.unconfirmed_mating_params || [])[0];
              if (firstMiss) document.getElementById("pfInput_" + firstMiss)?.focus?.();
              return;
            }
            pendingSchematicContext2D = null;
          }
        }
        setAlert("正在编译几何、核验字体防重叠并生成交互图纸...");
        const r = await fetch("/api/v1/tasks/generate", {
          method: "POST", headers: authHeaders(), signal: ctrl?.signal, body: JSON.stringify(payload)
        });
        if (!isStudioReqCurrent("syncGen", reqToken)) return;
        const d = await readJsonSafe(r);
        if (!r.ok) { setAlert(apiErrorText(d, r.status), "error"); return; }
        setAlert("");
        await displayTaskResult(d);
      } catch (err) {
        if (err && err.name === "AbortError") return;
        setAlert(apiErrorText(err), "error");
      } finally {
        if (syncGenerateAbort2D === ctrl) syncGenerateAbort2D = null;
        if (btn) btn.textContent = "⚡ 立即生成并交互预览";
      }
    };

    // One background job poller at a time; sequential setTimeout loop (no overlapping requests),
    // bounded retries on network errors, and a hard stop on HTTP errors or after 30 minutes.
    let asyncJobPoll2D = null;
    document.getElementById("btnRunAsync").onclick = async () => {
      const btn = document.getElementById("btnRunAsync");
      setAlert("正在提交独立子进程异步队列...");
      btn.disabled = true;
      try {
        const payload = buildGeneratePayload();
        const r = await fetch("/api/v1/jobs", {
          method: "POST", headers: authHeaders(), body: JSON.stringify(payload)
        });
        const d = await readJsonSafe(r);
        if (!r.ok) { setAlert(apiErrorText(d, r.status), "error"); return; }
        if (asyncJobPoll2D) asyncJobPoll2D.cancelled = true;
        const poll = { cancelled: false, jobId: d.job_id };
        asyncJobPoll2D = poll;
        setAlert(`⏳ 后台子进程任务 ${d.job_id} 运行中...`);
        refreshJobsDrawer2D(true);
        const startedAt = Date.now();
        let netErrors = 0;
        const tick = async () => {
          if (poll.cancelled) return;
          if (Date.now() - startedAt > 30 * 60 * 1000) {
            setAlert(`后台任务 ${poll.jobId} 超过 30 分钟仍未结束，已停止自动刷新`, "warn");
            return;
          }
          try {
            const resp = await fetch(`/api/v1/jobs/${encodeURIComponent(poll.jobId)}`, { headers: authHeaders() });
            const jr = await readJsonSafe(resp);
            if (poll.cancelled) return;
            if (!resp.ok) { setAlert(`查询后台任务失败：${apiErrorText(jr, resp.status)}`, "error"); return; }
            netErrors = 0;
            if (["completed", "failed", "cancelled"].includes(jr.status)) {
              refreshJobsDrawer2D(true);
              if (jr.status === "completed" && jr.result) { setAlert(""); await displayTaskResult(jr.result); }
              else setAlert(`后台任务结束: ${jr.status} ${jr.error || ""}`, "error");
              return;
            }
          } catch (err) {
            if (++netErrors >= 5) { setAlert(`后台任务状态查询连续失败：${apiErrorText(err)}`, "error"); return; }
          }
          setTimeout(tick, 700);
        };
        setTimeout(tick, 700);
      } catch (err) { setAlert(apiErrorText(err), "error"); }
      finally { btn.disabled = false; }
    };

    function applySldPreset(title, hvName, hvBus, hvIn, trCnt, lvName, lvBus, lvOut, cap) {
      document.getElementById("sldTitle").value = title;
      document.getElementById("sldHvName").value = hvName;
      document.getElementById("sldHvBus").value = hvBus;
      document.getElementById("sldHvIn").value = hvIn;
      document.getElementById("sldTrCount").value = trCnt;
      document.getElementById("sldLvName").value = lvName;
      document.getElementById("sldLvBus").value = lvBus;
      document.getElementById("sldLvOut").value = lvOut;
      document.getElementById("sldCap").value = cap;
    }

    function applyPavPreset(kind) {
      if (kind === "concrete") {
        document.getElementById("pavTitle").value = "重载道路水泥混凝土路面结构图";
        pavLayers = [
          { name: "水泥混凝土面层", material: "C40水泥混凝土", thickness: 260 },
          { name: "沥青封层", material: "乳化沥青下封层", thickness: 10 },
          { name: "水泥稳定碎石基层", material: "5%水泥稳定碎石", thickness: 200 },
          { name: "级配碎石底基层", material: "级配碎石", thickness: 180 }
        ];
      } else {
        document.getElementById("pavTitle").value = "主干路沥青混凝土路面结构图";
        pavLayers = [
          { name: "细粒式沥青混凝土", material: "AC-13C", thickness: 40 },
          { name: "中粒式沥青混凝土", material: "AC-20C", thickness: 60 },
          { name: "水泥稳定碎石基层", material: "5%水泥稳定碎石", thickness: 200 },
          { name: "级配碎石底基层", material: "级配碎石", thickness: 180 }
        ];
      }
      renderPavTable();
    }

    function previewEnvAsset(assetUrl, captionText) {
      const vpEnv = document.getElementById("vpEnvSample");
      const vp2d = document.getElementById("vp2d");
      const vp3d = document.getElementById("vp3d");
      const vpDiff = document.getElementById("vpDiff");
      const stage = document.getElementById("stage");
      if (vpEnv.style.display !== "block") {
        savedStageStateBeforeEnv = {
          vp2d: vp2d.style.display || "block",
          vp3d: vp3d.style.display || "none",
          vpDiff: vpDiff.style.display || "none",
          split: stage.classList.contains("split")
        };
      }
      vp2d.style.display = "none";
      vp3d.style.display = "none";
      vpDiff.style.display = "none";
      stage.classList.remove("split");
      vpEnv.style.display = "block";
      document.getElementById("envSampleGrid").innerHTML = `
        <div class="diff-card" style="grid-column: 1 / -1;">
          <div class="row" style="justify-content:space-between;margin-bottom:6px;">
            <span class="badge ok">${esc(captionText)}</span>
            <button type="button" class="ghost" data-action="close-env-preview">✕ 退出样图导览，返回当前图纸</button>
          </div>
          <div style="margin-top:6px;"><img src="${esc(assetUrl)}" style="max-height:520px;width:auto;" alt="${esc(captionText)}" /></div>
        </div>
      `;
    }

    function closeEnvSamplePreview() {
      const vpEnv = document.getElementById("vpEnvSample");
      if (!vpEnv || vpEnv.style.display !== "block") return;
      vpEnv.style.display = "none";
      const vp2d = document.getElementById("vp2d");
      const vp3d = document.getElementById("vp3d");
      const vpDiff = document.getElementById("vpDiff");
      const stage = document.getElementById("stage");
      if (savedStageStateBeforeEnv) {
        vp2d.style.display = savedStageStateBeforeEnv.vp2d;
        vp3d.style.display = savedStageStateBeforeEnv.vp3d;
        vpDiff.style.display = savedStageStateBeforeEnv.vpDiff;
        stage.classList.toggle("split", !!savedStageStateBeforeEnv.split);
        savedStageStateBeforeEnv = null;
      } else {
        vp2d.style.display = "block";
        vp3d.style.display = "none";
        vpDiff.style.display = "none";
        stage.classList.remove("split");
      }
      resizeCanvases();
    }

    function filterStudioZone(zone, specificTab = null) {
      // A deep link like ?zone=mech&tab=sld must not open a tab whose button is hidden:
      // follow the tab's own zone instead.
      if (specificTab && zone !== "all" && specificTab !== "revise") {
        const tabBtn = Array.from(document.querySelectorAll("#workbenchNavTabs .tab-btn")).find(b => b.dataset.tab === specificTab);
        if (tabBtn && tabBtn.dataset.zone && tabBtn.dataset.zone !== zone) zone = tabBtn.dataset.zone;
      }
      activeZone = zone;
      if (typeof studioWritePref === "function") studioWritePref("activeZone", zone);
      document.querySelectorAll("#zoneFilterStrip .zone-pill").forEach(b => {
        b.classList.toggle("active", b.dataset.zone === zone);
        b.setAttribute?.("aria-pressed", String(b.dataset.zone === zone));
      });
      const tabBtns = Array.from(document.querySelectorAll("#workbenchNavTabs .tab-btn"));
      tabBtns.forEach(b => {
        const match = (zone === "all") || (b.dataset.zone === zone) || (b.dataset.tab === "revise" && zone !== "all");
        b.style.display = match ? "block" : "none";
      });
      const firstMap = { all: "mech2d", mech: "mech2d", civil: "bridge", env: "envsci", elec: "sld" };
      const targetTab = specificTab || firstMap[zone] || "mech2d";
      switchTab(targetTab);
      if (targetTab === "envsci" && !lastTaskData && !cadScene) {
        previewEnvAsset("/assets/showcase/demo-environmental-tour.gif", "1.3×10⁴ m³/d 污水厂主水线与污泥线导览动图（样图导览）");
      }
    }

    async function ensureReviseInventorySynced2D() {
      const active = getActiveVersionBinding2D();
      if (!active.dxfPath && !active.taskId) return;
      const targetScene = cadScene;
      const needsSync = (
        revState.dxfPath !== active.dxfPath
        || (active.sha256 && revState.sha256 !== active.sha256)
      );
      if (needsSync) {
        revState = {
          dxfPath: active.dxfPath,
          taskId: active.taskId || null,
          artifactName: active.artifactName || "drawing.dxf",
          sha256: active.sha256 || null,
          units: revState?.units || "mm",
          entities: [],
          selectedEntity: null
        };
      }
      if (!revState.entities?.length && (active.dxfPath || active.taskId)) {
        try {
          const invBody = active.dxfPath
            ? { dxf_path: active.dxfPath }
            : { task_id: active.taskId, artifact_name: active.artifactName || "drawing.dxf" };
          const invResp = await fetch("/api/v1/tasks/inventory", {
            method: "POST",
            headers: authHeaders(),
            body: JSON.stringify(invBody)
          });
          if (invResp.ok && cadScene === targetScene) {
            const inv = await invResp.json();
            if (!active.sha256 || inv.sha256 === active.sha256) {
              revState = {
                ...revState,
                dxfPath: inv.path || active.dxfPath,
                sha256: inv.sha256 || active.sha256,
                units: inv.units || revState.units || "mm",
                entities: inv.entities || [],
                selectedEntity: null
              };
              const curNode = versionStack2D[versionCursor2D];
              if (curNode && curNode.dxfPath === revState.dxfPath && curNode.sha256 === revState.sha256) {
                curNode.revision = { ...revState };
              }
              if (activeTab === "revise") renderReviseSidebar();
            }
          }
        } catch (_) {}
      }
    }

    function syncActionFooterForMode2D() {
      const actRow = document.getElementById("actionRow");
      const revRow = document.getElementById("reviseActionRow");
      const btnSync = document.getElementById("btnRunSync");
      const btnStream = document.getElementById("btnRunStream");
      const btnAsync = document.getElementById("btnRunAsync");

      if (activeTab === "revise") {
        if (actRow?.style) actRow.style.display = "none";
        if (revRow?.style) revRow.style.display = "flex";
        const hasBase = Boolean(revState?.sha256 || revState?.dxfPath);
        const activeBind = typeof getActiveVersionBinding2D === "function" ? getActiveVersionBinding2D() : { diffPair: null };
        const btnDry = document.getElementById("btnFooterRevDryRun");
        const btnApp = document.getElementById("btnFooterRevApply");
        const btnDf = document.getElementById("btnFooterRevDiff");
        if (btnDry) btnDry.disabled = !hasBase;
        if (btnApp) btnApp.disabled = !hasBase;
        if (btnDf) btnDf.disabled = !activeBind.diffPair;
        return;
      }

      if (revRow?.style) revRow.style.display = "none";
      if (activeTab === "model3d") {
        const m3dMode = document.getElementById("m3dMode")?.value || "";
        if (m3dMode === "assembly_coupled_3d" || m3dMode === "external_3d_project") {
          if (actRow?.style) actRow.style.display = "none";
          return;
        }
        if (actRow?.style) actRow.style.display = "flex";
        if (btnSync?.style) btnSync.style.display = "inline-block";
        const with2d = document.getElementById("chk3DWith2D") ? Boolean(document.getElementById("chk3DWith2D").checked) : true;
        if (btnStream?.style) btnStream.style.display = with2d ? "inline-block" : "none";
        if (btnAsync?.style) btnAsync.style.display = "inline-block";
        return;
      }

      if (actRow?.style) actRow.style.display = "flex";
      if (btnSync?.style) btnSync.style.display = "inline-block";
      if (btnStream?.style) btnStream.style.display = "inline-block";
      // /api/v1/jobs only runs subprocess MCP tools (_GENERATE_DOMAIN_TOOLS), so hide async queue on envsci.
      if (btnAsync?.style) btnAsync.style.display = activeTab === "envsci" ? "none" : "inline-block";
    }

    function switchTab(t) {
      if (measure2D.mode && t !== activeTab) setMeasureMode2D(null);
      if (typeof snapshotSidebarForm2D === "function") snapshotSidebarForm2D(activeTab);
      activeTab = t;
      if (typeof studioWritePref === "function") studioWritePref("activeTab", t);
      document.querySelectorAll(".tab-btn").forEach(b => {
        b.classList.toggle("active", b.dataset.tab === t);
        b.setAttribute?.("role", "tab");
        b.setAttribute?.("aria-selected", String(b.dataset.tab === t));
      });
      if (t !== "envsci") {
        closeEnvSamplePreview();
      }
      if (t === "revise") {
        const active = getActiveVersionBinding2D();
        if ((active.dxfPath || active.taskId) && (revState.dxfPath !== active.dxfPath || revState.sha256 !== active.sha256)) {
          revState = {
            dxfPath: active.dxfPath,
            taskId: active.taskId || null,
            artifactName: active.artifactName || "drawing.dxf",
            sha256: active.sha256 || null,
            units: revState?.units || "mm",
            entities: active.node?.revision?.entities || [],
            selectedEntity: null
          };
        }
        renderReviseSidebar();
        syncActionFooterForMode2D();
        ensureReviseInventorySynced2D();
        return;
      }
      renderSidebar();
      if (typeof restoreSidebarForm2D === "function") restoreSidebarForm2D(t);
      syncActionFooterForMode2D();
    }
    document.querySelectorAll(".tab-btn").forEach(b => b.onclick = () => switchTab(b.dataset.tab));

    // ===================== Async Jobs Queue Drawer (list / cancel / recover) =====================
    let cachedJobs2D = [];
    async function refreshJobsDrawer2D(silent = false) {
      const panel = document.getElementById("jobsPanel2D");
      const btn = document.getElementById("btnJobsDrawer");
      try {
        const r = await fetch("/api/v1/jobs?limit=25", { headers: authHeaders() });
        const d = await readJsonSafe(r);
        if (!r.ok) {
          if (!silent && panel && panel.style.display === "block") {
            panel.innerHTML = `<div class="popover-head"><strong>⏳ 后台任务队列</strong><button type="button" class="ghost" data-action="close-popover" data-target="jobsPanel2D">✕</button></div><div style="color:#f87171;">${esc(apiErrorText(d, r.status))}</div>`;
          }
          return;
        }
        cachedJobs2D = Array.isArray(d.jobs) ? d.jobs : [];
        const activeCount = cachedJobs2D.filter(j => j.status === "queued" || j.status === "running").length;
        if (btn) btn.textContent = activeCount ? `⏳ 任务队列 (${activeCount})` : "⏳ 任务队列";
        if (!panel || panel.style.display !== "block") return;
        const rows = cachedJobs2D.length ? cachedJobs2D.map(j => {
          const stCls = j.status === "completed" ? "ok" : (j.status === "failed" || j.status === "cancelled" ? "err" : "warn");
          const canCancel = j.status === "queued" || j.status === "running";
          const canLoad = j.status === "completed" && j.result;
          const dur = typeof j.duration_seconds === "number" ? ` · ${j.duration_seconds}s` : "";
          return `
            <div class="popover-row">
              <div style="min-width:0;">
                <div style="font-weight:600;color:#f1f5f9;font-size:11.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(j.domain || j.tool_name || j.job_id)}</div>
                <div style="font-size:10.5px;color:var(--muted);">${esc(j.job_id)}${esc(dur)}</div>
                ${j.error ? `<div style="font-size:10.5px;color:#fca5a5;">${esc(String(j.error).slice(0, 90))}</div>` : ""}
              </div>
              <div class="row" style="gap:4px;flex-shrink:0;">
                <span class="badge ${stCls}">${esc(j.status)}</span>
                ${canLoad ? `<button type="button" class="ghost" data-action="load-job" data-job-id="${esc(j.job_id)}">载入</button>` : ""}
                ${canCancel ? `<button type="button" class="ghost" data-action="cancel-job" data-job-id="${esc(j.job_id)}">取消</button>` : ""}
              </div>
            </div>`;
        }).join("") : `<div style="color:var(--muted);padding:6px 2px;">当前工作区暂无后台队列任务。</div>`;
        panel.innerHTML = `
          <div class="popover-head">
            <strong style="color:var(--accent);">⏳ 后台子进程任务队列 (${cachedJobs2D.length})</strong>
            <div class="row" style="gap:4px;">
              <button type="button" class="ghost" data-action="refresh-jobs">刷新</button>
              <button type="button" class="ghost" data-action="close-popover" data-target="jobsPanel2D">✕</button>
            </div>
          </div>
          ${rows}
        `;
      } catch (_) {}
    }

    function toggleJobsDrawer2D() {
      const panel = document.getElementById("jobsPanel2D");
      if (!panel) return;
      const open = panel.style.display !== "block";
      panel.style.display = open ? "block" : "none";
      document.getElementById("btnJobsDrawer")?.setAttribute?.("aria-pressed", String(open));
      if (open) refreshJobsDrawer2D(false);
    }

    async function cancelStudioJob2D(jobId) {
      if (!jobId) return;
      const r = await fetch(`/api/v1/jobs/${encodeURIComponent(jobId)}/cancel`, { method: "POST", headers: authHeaders() });
      const d = await readJsonSafe(r);
      if (!r.ok) { setAlert(`取消任务失败：${apiErrorText(d, r.status)}`, "error"); return; }
      if (asyncJobPoll2D && asyncJobPoll2D.jobId === jobId) asyncJobPoll2D.cancelled = true;
      setAlert(`已取消后台任务 ${jobId}`, "warn");
      await refreshJobsDrawer2D(false);
    }

    async function loadStudioJobResult2D(jobId) {
      const rec = cachedJobs2D.find(j => j.job_id === jobId);
      let result = rec?.result || null;
      if (!result) {
        const r = await fetch(`/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: authHeaders() });
        const d = await readJsonSafe(r);
        if (r.ok) result = d.result;
      }
      if (!result) { setAlert(`任务 ${jobId} 暂无可载入的产物。`, "warn"); return; }
      const panel = document.getElementById("jobsPanel2D");
      if (panel) panel.style.display = "none";
      document.getElementById("btnJobsDrawer")?.setAttribute?.("aria-pressed", "false");
      await displayTaskResult(result);
      setAlert(`✅ 已载入后台任务 ${jobId} 的生成结果`, "ok");
    }

    // ===================== Delegated UI Action & Change Dispatch (Zero Inline Handlers -> Strict CSP) =====================
    function bindStudioDelegatedEvents() {
      document.querySelectorAll("#zoneFilterStrip .zone-pill").forEach(b => {
        b.onclick = () => filterStudioZone(b.dataset.zone);
      });
      const jobsBtn = document.getElementById("btnJobsDrawer");
      if (jobsBtn) jobsBtn.onclick = toggleJobsDrawer2D;
      const apiKeyEl = document.getElementById("apiKeyInput");
      if (apiKeyEl) {
        const savedKey = studioReadPref("apiKey", "", true);
        if (savedKey && !apiKeyEl.value) apiKeyEl.value = savedKey;
        apiKeyEl.addEventListener("change", () => studioWritePref("apiKey", apiKeyEl.value.trim(), true));
        apiKeyEl.addEventListener("input", () => studioWritePref("apiKey", apiKeyEl.value.trim(), true));
      }
      document.addEventListener("click", ev => {
        const el = ev.target?.closest?.("[data-action]");
        if (!el) return;
        const action = el.dataset.action;
        if (action === "trigger-upload") triggerUpload(el.dataset.mode || "doc");
        else if (action === "fill-m2d-brief") fillM2DBrief(el.dataset.brief || "");
        else if (action === "demo-missing-mating") { fillM2DBrief(el.dataset.brief || ""); checkCompile2D(); }
        else if (action === "load-flange-redline") loadFlangeRedline(el);
        else if (action === "fill-assembly-bom-demo") fillAssemblyBomDemo();
        else if (action === "check-compile-2d") checkCompile2D();
        else if (action === "apply-sld-preset") {
          if (el.dataset.preset === "area35") applySldPreset("35kV/10kV 区域配电变电站主接线图", "35kV", "单母分段", 2, 2, "10kV", "单母分段", 6, 2);
          else applySldPreset("110kV/35kV 变电站电气主接线图", "110kV", "双母线", 2, 2, "35kV", "单母分段", 4, 2);
        }
        else if (action === "apply-pav-preset") applyPavPreset(el.dataset.kind || "asphalt");
        else if (action === "add-pav-layer") addPavLayer();
        else if (action === "apply-bridge-preset") applyBridgePreset(el.dataset.kind || "3x30");
        else if (action === "run-bridge-calc") runBridgeLiveCalc();
        else if (action === "run-bridge-bar-lookup") runBridgeBarLookup();
        else if (action === "preview-env-asset") previewEnvAsset(el.dataset.url || "", el.dataset.caption || "");
        else if (action === "close-env-preview") closeEnvSamplePreview();
        else if (action === "run-coupled-asm") runCoupledAssemblyChangeStudio(el.dataset.baseline === "1");
        else if (action === "fill-asm-prompt") { const inp = document.getElementById("asmChgPrompt"); if (inp) inp.value = el.dataset.prompt || ""; }
        else if (action === "submit-mating-confirm") submitOneShotMatingConfirm2D();
        else if (action === "generate-schematic-now") generateSchematic2DNow();
        else if (action === "run-project-3d") runExternal3DProjectStudio();
        else if (action === "run-boolean-step") runStepBooleanStudio();
        else if (action === "install-dwg") installDwgConverterStudio(true);
        else if (action === "clear-drawing") clearCurrentDrawingStudio(ev);
        else if (action === "exec-revision") executeRevision(el.dataset.dryRun === "1");
        else if (action === "footer-open-diff") { document.getElementById("btnQuickDiff2D")?.onclick?.(); }
        else if (action === "download-active-dxf") { if (typeof downloadActiveVersionDxf2D === "function") downloadActiveVersionDxf2D(); }
        else if (action === "sync-env-title-scale") { if (typeof syncEnvTitleScale2D === "function") syncEnvTitleScale2D(); }
        else if (action === "load-more-entities") {
          revEntityLimit2D = (typeof revEntityLimit2D === "number" ? revEntityLimit2D : 120) + 120;
          renderEntityList();
        }
        else if (action === "create-checkpoint") createStudioCheckpoint();
        else if (action === "rollback-checkpoint") rollbackLatestStudioCheckpoint();
        else if (action === "export-dwg") exportCurrentDrawingAsDwg();
        else if (action === "close-acceptance") { const p = document.getElementById("acceptancePanel2D"); if (p) p.style.display = "none"; }
        else if (action === "close-popover") {
          const targetId = el.dataset.target;
          const p = targetId ? document.getElementById(targetId) : null;
          if (p) p.style.display = "none";
          if (targetId === "shortcutsModal2D") document.getElementById("btnShortcutsHelp")?.setAttribute?.("aria-pressed", "false");
          if (targetId === "jobsPanel2D") document.getElementById("btnJobsDrawer")?.setAttribute?.("aria-pressed", "false");
        }
        else if (action === "set3d-view") set3DView(Number(el.dataset.rx), Number(el.dataset.ry));
        else if (action === "reset-3d-view") reset3DView();
        else if (action === "cycle-3d-mode") cycle3DMode();
        else if (action === "jump-version") applyVersionNode2D(Number(el.dataset.verIdx));
        else if (action === "diff-version") {
          const idx = Number(el.dataset.verIdx);
          const a = versionStack2D[idx], b = versionStack2D[versionCursor2D];
          if (a?.dxfPath && b?.dxfPath) {
            const panel = document.getElementById("versionHistoryPanel2D");
            if (panel) panel.style.display = "none";
            if (typeof openStudioDiff2D === "function") openStudioDiff2D(a.dxfPath, b.dxfPath, b.sha256);
          }
        }
        else if (action === "refresh-jobs") refreshJobsDrawer2D(false);
        else if (action === "cancel-job") cancelStudioJob2D(el.dataset.jobId);
        else if (action === "load-job") loadStudioJobResult2D(el.dataset.jobId);
      });
      document.addEventListener("input", ev => {
        const el = ev.target?.closest?.("[data-input]");
        if (!el) return;
        const kind = el.dataset.input;
        if (kind === "env-cap-input" && typeof onEnvCapInput2D === "function") onEnvCapInput2D();
        else if (kind === "env-title-input" && typeof onEnvTitleInput2D === "function") onEnvTitleInput2D();
        else if (kind === "rev-entity-search") {
          revEntitySearch2D = el.value || "";
          revEntityLimit2D = 120;
          renderEntityList();
        }
      });
      document.addEventListener("change", ev => {
        if (ev.target?.id === "chk3DWith2D") {
          syncActionFooterForMode2D();
          return;
        }
        const el = ev.target?.closest?.("[data-change]");
        if (!el) return;
        const kind = el.dataset.change;
        if (kind === "sync-m2d-form") syncM2DFormVisibility();
        else if (kind === "sync-m3d-fields") syncM3DFields();
        else if (kind === "sync-asm-presets") syncAsmFamilyPresets();
        else if (kind === "render-entity-list") { revEntityLimit2D = 120; renderEntityList(); }
        else if (kind === "render-rev-op-params") renderRevOpParams();
      });
    }

    async function initStudio() {
      bindStudioDelegatedEvents();
      // Restore saved visual preferences (theme & grid)
      const savedDark = studioReadPref("darkTheme", null);
      if (typeof savedDark === "boolean") {
        darkCadTheme = savedDark;
        const themeBtn = document.getElementById("btnTheme2D");
        if (themeBtn) themeBtn.textContent = darkCadTheme ? "🌙 黑底彩线" : "☀️ 白纸蓝图";
      }
      const savedGrid = studioReadPref("showGrid", null);
      if (typeof savedGrid === "boolean") {
        showCadGrid = savedGrid;
        const gridBtn = document.getElementById("btnGrid2D");
        if (gridBtn) {
          gridBtn.classList.toggle("active", showCadGrid);
          gridBtn.setAttribute?.("aria-pressed", String(showCadGrid));
        }
      }

      const params = new URLSearchParams(window.location.search);
      const hasUrlZone = params.has("zone");
      const hasUrlTab = params.has("tab");
      const savedZone = (!hasUrlZone && !hasUrlTab && activeZone === "all") ? (studioReadPref("activeZone", null) || activeZone) : activeZone;
      const savedTab = (!hasUrlZone && !hasUrlTab && activeTab === "mech2d") ? (studioReadPref("activeTab", null) || activeTab) : activeTab;
      const qZone = (params.get("zone") || savedZone || "all").toLowerCase();
      const qTab = (params.get("tab") || (hasUrlZone ? "" : savedTab) || "").toLowerCase();
      const validZones = ["all", "mech", "civil", "env", "elec"];
      const validTabs = ["mech2d", "model3d", "sld", "pavement", "bridge", "envsci", "revise"];
      const resolvedZ = validZones.includes(qZone) ? qZone : "all";
      const resolvedT = validTabs.includes(qTab) ? qTab : null;
      filterStudioZone(resolvedZ, resolvedT);
      bindProcessControls();
      resizeCanvases();
      const hb = document.getElementById("healthBadge");
      try {
        const hr = await fetch("/api/v1/health");
        const h = await readJsonSafe(hr);
        if (!hr.ok) throw new Error(apiErrorText(h, hr.status));
        hb.textContent = `在线 · ${h.tool_count} MCP Tools`;
        hb.className = "badge ok";
      } catch (err) {
        hb.textContent = "离线 · 无法连接 Studio 服务";
        hb.className = "badge err";
        hb.title = apiErrorText(err);
      }
      try {
        const dr = await fetch("/api/v1/drivers", { headers: authHeaders() });
        if (dr.ok) {
          const d = await dr.json();
          const box = document.getElementById("driverBadges");
          for (const [id, info] of Object.entries(d.drivers || {})) {
            const sp = document.createElement("span");
            sp.className = "badge " + (info.status === "available" ? "ok" : "");
            const statusZh = { available: "可用", unavailable: "不可用", not_installed: "未安装", unsupported_platform: "平台不支持" }[info.status] || info.status;
            sp.textContent = `${id.toUpperCase()}: ${statusZh}`;
            sp.title = info.reason || "";
            box.appendChild(sp);
          }
        }
      } catch (_) {}
      await refreshDwgConverterStatus();
      await refreshJobsDrawer2D(true);
    }
    initStudio();
