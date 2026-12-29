    // ===================== Step B: Visual DXF / DWG Upload, Highlight & Revision Studio =====================
    let pendingDwgUploadFile = null;
    const dwgProbe = { phase: "idle", serial: 0, info: null };

    // A standalone install is an explicit opt-in. Unknown or old servers are
    // never interpreted as permission to download another copy.
    function canInstallDwg(info) {
      return info?.bundled === false && info.can_auto_install === true && info.ready === false
        && typeof info.import_ready === "boolean" && info.export_ready === false;
    }

    function dwgStatusCopy() {
      const info = dwgProbe.info;
      if (!info) {
        if (dwgProbe.phase === "idle") return ["离线 DWG 待检测", "", ""];
        if (dwgProbe.phase === "failed") return ["未能检测离线 DWG", "请检查 Studio 连接和访问密钥，或先使用 DXF。", "warn"];
        return [dwgProbe.phase === "installing" ? "正在配置 LibreDWG…" : "正在检测离线 DWG…", "", ""];
      }
      const prefix = info.bundled === true ? "内置离线 DWG" : "离线 DWG";
      const engines = ["libredwg", "libredwg-alt", "acadsharp"];
      const tools = direction => engines.filter(id => info.offline_engines?.[id]?.[direction] === true).map(dwgEngineName);
      const readers = tools("read"), writers = tools("write");
      if (!info.ready) {
        const title = info.import_ready ? "仅可导入" : "不可用";
        const why = info.import_ready ? "缺少写入程序，请先导出 DXF。"
          : writers.length ? "缺少读取程序，无法导入或回读，请先使用 DXF。" : "请先使用 DXF。";
        const action = info.bundled ? "重启后仍不可用时，请重新运行整合包修复。"
          : "如已安装整合包，请从对应目录打开 CAD Studio。";
        return [`${prefix} ${title}`, why + action, "warn"];
      }
      const reduced = info.bundled === true && (readers.length < engines.length || writers.length < engines.length);
      const defaults = Array.isArray(info.available_engines) ? info.available_engines.map(dwgEngineName).filter(Boolean) : [];
      const names = readers.length ? readers : defaults;
      let route;
      if (readers.length && writers.length && readers.join() !== writers.join()) {
        route = `读取用 ${readers[0]}，写出用 ${writers[0]}。`;
        if (readers.length > 1 || writers.length > 1) route += "失败时自动切换可用的备用程序。";
      } else if (names.length > 1) {
        route = `优先使用 ${names[0]}，失败时自动尝试 ${names.slice(1).join("、")}。`;
      } else {
        const name = names[0] || dwgEngineName(info.active_driver);
        route = name ? `当前使用 ${name}。` : "";
      }
      const hint = reduced ? "部分组件不可用，建议修复整合包。" : (info.bundled ? "无需联网。" : "");
      return [`${prefix} 可读写`, route + "导出须通过回读校验。" + hint, reduced ? "warn" : "ok"];
    }

    function paintDwgStatus(badge = document.getElementById("driverDwgBadge")) {
      const [title, note, tone] = dwgStatusCopy();
      if (badge) {
        badge.className = `badge ${tone}`;
        badge.textContent = [title, note].filter(Boolean).join(" · ");
      }
      const row = document.getElementById("revDwgStatusRow");
      if (!row) return;
      const busy = dwgProbe.phase === "checking" || dwgProbe.phase === "installing";
      const resume = pendingDwgUploadFile && (dwgProbe.info?.import_ready || dwgProbe.info?.ready);
      const file = pendingDwgUploadFile ? esc(pendingDwgUploadFile.name) : "";
      row.innerHTML = `
        <div class="studio-dwg-summary ${tone}" role="status" aria-live="polite">
          <strong>${esc(title)}</strong>
          ${note ? `<span>${esc(note)}</span>` : ""}
        </div>
        <button type="button" class="ghost" data-action="check-dwg" ${busy ? "disabled" : ""}>重新检测</button>
        ${resume ? `<button type="button" class="secondary" data-action="retry-dwg">重试打开 ${file}</button>` : ""}
        ${canInstallDwg(dwgProbe.info) ? `<button type="button" class="secondary" data-action="install-dwg">可选 · 联网安装 LibreDWG${file && !resume ? " 并重试 " + file : ""}</button>` : ""}`;
    }

    async function readDwgStatus() {
      const r = await fetch("/api/v1/drivers/dwg-status", {
        headers: authHeaders(), cache: "no-store", signal: globalThis.AbortSignal?.timeout?.(15000)
      });
      const info = await readJsonSafe(r);
      if (!r.ok || typeof info?.ready !== "boolean") throw Error("DWG status unavailable");
      return info;
    }

    function setDwgStatus(phase, info = null) {
      dwgProbe.phase = phase;
      dwgProbe.info = info;
      paintDwgStatus();
    }

    async function refreshDwgStatus() {
      if (dwgProbe.phase === "installing") return;
      const serial = ++dwgProbe.serial;
      setDwgStatus("checking");
      const info = await readDwgStatus().catch(() => null);
      if (serial === dwgProbe.serial) setDwgStatus(info ? "checked" : "failed", info);
    }

    // Only this explicit diagnostics action may probe desktop CAD.
    async function probeStudioDrivers() {
      const button = document.getElementById("btnProbeDrivers");
      const box = document.getElementById("driverResults");
      if (button.disabled) return;
      button.disabled = true;
      box.textContent = "正在检测…";
      try {
        const desktop = async () => {
          const r = await fetch("/api/v1/drivers", {
            headers: authHeaders(), signal: globalThis.AbortSignal?.timeout?.(30000)
          });
          const data = await readJsonSafe(r);
          if (!r.ok || !data?.drivers) throw Error("Desktop status unavailable");
          return data.drivers;
        };
        const [drivers] = await Promise.all([desktop().catch(() => null), refreshDwgStatus()]);
        box.textContent = "";
        const statusZh = { available: "可用", unavailable: "不可用", "not-installed": "未安装", not_installed: "未安装", unsupported_platform: "平台不支持" };
        for (const [id, info] of Object.entries(drivers || {})) {
          const span = document.createElement("span");
          span.className = "badge" + (info?.status === "available" ? " ok" : "");
          span.textContent = `${id.toUpperCase()} · ${statusZh[info?.status] || "未知"}`;
          span.title = info?.reason || "";
          box.appendChild(span);
        }
        if (!drivers) box.textContent = "未能检测桌面 CAD";
        const badge = document.createElement("span");
        badge.id = "driverDwgBadge";
        paintDwgStatus(badge);
        box.appendChild(badge);
      } finally {
        button.disabled = false;
      }
    }

    async function retryDwgUpload() {
      if (!pendingDwgUploadFile || !(dwgProbe.info?.import_ready || dwgProbe.info?.ready)) return;
      const file = pendingDwgUploadFile;
      pendingDwgUploadFile = null;
      paintDwgStatus();
      await loadStudioFile(file);
    }

    async function installDwgConverterStudio(autoResume = true) {
      if (!canInstallDwg(dwgProbe.info)) return;
      const serial = ++dwgProbe.serial;
      const file = pendingDwgUploadFile;
      const resume = autoResume && file && !dwgProbe.info.import_ready;
      const drawing = revState;
      const sameFile = () => file === pendingDwgUploadFile && activeTab === "revise" && revState === drawing;
      setDwgStatus("installing");
      try {
        // Recheck on click. The server may have been restarted from the bundle.
        let info = await readDwgStatus();
        if (serial !== dwgProbe.serial) return;
        if (canInstallDwg(info)) {
          const r = await fetch("/api/v1/drivers/setup-dwg", {
            method: "POST", headers: authHeaders(), body: "{}"
          });
          const result = await readJsonSafe(r);
          if (serial !== dwgProbe.serial) return;
          if (!r.ok || result?.ready !== true) {
            if (sameFile()) setAlert(result?.detail || "转换器尚未就绪。请重新检测，或先使用 DXF。", "warn");
            setDwgStatus("failed");
            await refreshDwgStatus();
            return;
          }
          info = await readDwgStatus();
        }
        if (serial !== dwgProbe.serial) return;
        setDwgStatus("checked", info);
      } catch {
        if (serial === dwgProbe.serial) {
          setDwgStatus("failed");
          if (sameFile()) setAlert("无法确认转换器状态。请重新检测，或先使用 DXF。", "warn");
        }
        return;
      }
      if (!sameFile()) return;
      if (!dwgProbe.info.ready) setAlert("转换器尚未就绪，请查看离线 DWG 检测结果。", "warn");
      else if (resume) await retryDwgUpload();
      else setAlert("离线 DWG 转换器已就绪。", "ok");
    }

    function renderReviseSidebar() {
      const body = document.getElementById("sidebarBody");
      const activeName = revState.originalFilename || (revState.dxfPath ? revState.dxfPath.split(/[\\/]/).pop() : "");
      const fmtTag = revState.sourceFormat !== "dwg" ? ""
        : revState.conversionDriver === "dxf-passthrough" ? "（扩展名为 DWG 的 DXF）"
        : `（${esc(revState.dwgVersion || "DWG")} → DXF · ${esc(revState.conversionSummary || "离线转换")}）`;
      const entering = !document.getElementById("revDwgStatusRow");
      const dwgStatusHtml = '<div id="revDwgStatusRow" class="studio-dwg-panel"></div>';
      const boxSet = new Set((revState.boxSelectedHandles || []).map(h => String(h).toUpperCase()));
      const boxMatchedCount = boxSet.size
        ? revState.entities.filter(e => boxSet.has(String(e.handle).toUpperCase())).length
        : 0;
      const boxOptionHtml = boxSet.size
        ? `<option value="BOX_SELECTED" selected>🟦 仅显示框选/点选图元 (${boxMatchedCount})</option>`
        : "";
      body.innerHTML = `
        <div class="sec-title">第 1 步：导入现有 DXF / DWG 图纸 或 审图红线 PDF</div>
        <button type="button" class="dropzone" data-action="trigger-upload" data-mode="dxf">📂 点击或拖拽上传本地 .dxf / .dwg 图纸进入改图台</button>
        <div class="row" style="gap:6px;margin-top:4px;flex-wrap:wrap;">
          <button type="button" class="secondary" style="flex:1;border-color:rgba(248,113,113,.45);color:#fca5a5;" data-action="trigger-upload" data-mode="redline-pdf">🔴 上传红线批注 PDF 自动销项改图</button>
          <button type="button" class="secondary" style="flex:1;" data-action="reconstruct-tianzheng">🏛️ 天正代理墙窗柱重建</button>
        </div>
        <div id="redlineCloseoutBox" style="display:none;font-size:11.5px;line-height:1.5;color:#cbd5e1;background:#080d18;border:1px solid var(--border);border-radius:6px;padding:8px 10px;margin-top:5px;"></div>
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
        <button type="button" id="aiRevisionEntry" class="secondary" aria-haspopup="dialog">AI 改图 · 使用选中图元规划修改</button>
        <div class="field full">
          <label>改图动作</label>
          <select id="revOpKind" data-change="render-rev-op-params">
            <option value="delete_entities">删除选中图元 (delete_entities)</option>
            <option value="set_length">修改选中直线长度 (set_length)</option>
            <option value="resize_fixed_edge">固定边调整轮廓跨度 (resize_fixed_edge)</option>
            <option value="dimension_move">平移选中尺寸文字位置 (dimension_move)</option>
            <option value="ir_add_circle_hole">➕ 新增定位/通孔 (StructuredIR · add_circle_hole)</option>
            <option value="ir_add_bolt_circle">⭕ 新增均布螺栓孔阵 (StructuredIR · add_bolt_circle)</option>
            <option value="ir_chamfer_corner">📐 轮廓倒角 (StructuredIR · chamfer_corner)</option>
            <option value="ir_fillet_corner">➰ 轮廓倒圆角 (StructuredIR · fillet_corner)</option>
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
          <button type="button" class="secondary" data-action="export-dwg" style="flex:1;">⬇ 导出当前图纸为 .dwg 工作副本</button>
        </div>
      `;
      if (dwgProbe.phase === "idle" || (entering && !["checking", "installing"].includes(dwgProbe.phase))) refreshDwgStatus();
      else paintDwgStatus();
      const aiEntry = document.getElementById("aiRevisionEntry");
      if (aiEntry) aiEntry.onclick = () => document.getElementById("studioAiOpen").click();
      renderEntityList();
      renderRevOpParams();
      if (typeof renderRedlineCloseoutCardsStudio === "function" && typeof redlineCloseoutItems2D !== "undefined" && Array.isArray(redlineCloseoutItems2D) && redlineCloseoutItems2D.length) {
        renderRedlineCloseoutCardsStudio();
      }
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
      const request = Symbol("dwg-export");
      exportCurrentDrawingAsDwg.latest = request;
      const isCurrent = () => {
        if (exportCurrentDrawingAsDwg.latest !== request) return false;
        const current = getActiveVersionBinding2D();
        return explicitDxfPath || (current.dxfPath === dxfPath && current.sha256 === expectedSha
          && (dxfPath || current.taskId === taskId));
      };
      setAlert("正在离线导出 DWG 并回读核对…");
      try {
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
        if (!isCurrent()) return;
        if (!r.ok) {
          const unavailable = d.status === "dwg_converter_unavailable";
          if (unavailable && typeof refreshDwgStatus === "function" && document.getElementById("revDwgStatusRow")) {
            refreshDwgStatus();
          }
          const message = unavailable ? "离线 DWG 转换器不可用，请先保存 DXF 并重新检测。" : apiErrorText(d, r.status);
          setAlert(message + dwgAttemptNote(d), "warn");
          return;
        }
        if (d?.status !== "exported" || d.roundtrip_verified !== true) {
          setAlert("未确认 DWG 回读校验通过，已停止下载。请保留 DXF 并重试。", "warn");
          return;
        }
        const dwgArt = d.artifacts?.[0];
        if (!/\.dwg$/i.test(dwgArt?.name) || !/^\/[^/\\\s]/.test(dwgArt?.download_url)) {
          setAlert("未生成可下载的 .dwg 产物", "error");
          return;
        }
        const dl = await fetch(dwgArt.download_url, { headers: authHeaders() });
        if (!isCurrent()) return;
        if (!dl.ok) { setAlert("DWG 文件下载失败，请重试", "warn"); return; }
        const blob = await dl.blob();
        if (!isCurrent()) return;
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = dwgArt.name;
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        setAlert(`已导出 ${dwgArt.name}（工作副本 · ${dwgConversionSummary(d)} · ${d.dwg_version || "DWG"}）。正式交付请运行交付级验收。`, "ok");
      } catch {
        if (isCurrent()) setAlert("DWG 导出或下载中断。请检查 Studio 连接，保留 DXF 并重试。", "warn");
      }
    }

    function dwgEngineName(id) {
      switch (String(id || "").toLowerCase()) {
        case "libredwg": return "LibreDWG";
        case "libredwg-alt": return "LibreDWG 备用程序";
        case "acadsharp": return "ACadSharp";
        default: return "";
      }
    }

    function dwgAttemptNote(result) {
      const steps = Array.isArray(result.engine_attempts) ? result.engine_attempts : [];
      const tried = steps.filter(step => step?.status !== "unavailable");
      const names = [...new Set(tried.map(step => dwgEngineName(step?.engine_id)).filter(Boolean))];
      return names.length ? `（已尝试 ${names.join("、")}）` : "";
    }

    function dwgConversionSummary(result) {
      if (result.conversion_driver === "dxf-passthrough") return "识别为 DXF，未执行 DWG 转换";
      const writer = dwgEngineName(result.engine_id || result.conversion_driver) || "离线转换";
      const reader = dwgEngineName(result.readback_engine_id || result.readback_driver_id);
      const labels = [reader ? `${writer} 写出` : writer];
      if (reader) labels.push(`${reader} 回读`);
      if (result.fallback_used) labels.push("已自动切换");
      if (result.roundtrip_verified) labels.push("回读校验通过");
      return labels.join(" · ");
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
      if (rollbackLatestStudioCheckpoint._inFlight) return;
      const dxfPath = revState.dxfPath || cadScene?.dxf_path;
      if (!dxfPath) { setAlert("请先加载一份图纸再回滚", "warn"); return; }
      rollbackLatestStudioCheckpoint._inFlight = true;
      const reqToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken("checkpoint-rollback") : 0;
      const isCurReq = () => (typeof isStudioReqCurrent !== "function" || isStudioReqCurrent("checkpoint-rollback", reqToken));
      const readRespJson = async resp => (typeof readJsonSafe === "function" ? await readJsonSafe(resp) : await resp.json());
      const sourceScene = cadScene;
      const sourceRevision = revState;
      try {
        // Each committed edit has its own DXF. A saved checkpoint can belong to an earlier version.
        const lineage = new Set([dxfPath]);
        if (versionStack2D[versionCursor2D]?.dxfPath === dxfPath) {
          for (const node of versionStack2D.slice(0, versionCursor2D + 1)) {
            if (node?.dxfPath) lineage.add(node.dxfPath);
          }
        }
        const lr = await fetch("/api/v1/checkpoints", {
          method: "POST", headers: authHeaders(), body: JSON.stringify({ action: "list" })
        });
        const ld = await readRespJson(lr);
        if (!isCurReq() || cadScene !== sourceScene || revState !== sourceRevision) return;
        if (!lr.ok) { setAlert(ld.error || ld.detail || JSON.stringify(ld), "error"); return; }
        const latest = (ld.checkpoints || []).find(cp => lineage.has(cp.source_dxf_path));
        if (!latest) { setAlert("当前图纸尚无可用检查点快照", "warn"); return; }

        // Roll back into a brand-new version artifact via /api/v1/tasks/revise-ir,
        // NEVER overwriting historical version files in place or clearing versionStack2D!
        const rr = await fetch("/api/v1/tasks/revise-ir", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({
            dxf_path: dxfPath,
            rollback_checkpoint_id: latest.checkpoint_id
          })
        });
        const rd = await readRespJson(rr);
        if (!isCurReq() || cadScene !== sourceScene || revState !== sourceRevision) return;
        if (!rr.ok) { setAlert(rd.detail || rd.error || JSON.stringify(rd), "error"); return; }

        const rbArts = Array.isArray(rd.artifacts) ? rd.artifacts : [];
        const rbDxfArt = rbArts.find(a => String(a.name || "").toLowerCase().endsWith(".dxf")) || null;
        const restoredPath = rd.output_path || rd.restored_dxf_path || rbDxfArt?.path || rd.scene?.dxf_path;
        const restoredSha = rd.restored_sha256 || rbDxfArt?.sha256 || rd.scene?.sha256 || rd.inventory?.sha256 || null;
        let nextSceneRb = null;
        if (rd.scene_patch && sourceScene && typeof applyScenePatch2D === "function") {
          try { nextSceneRb = applyScenePatch2D(rd.scene_patch, sourceScene); } catch (_e) { nextSceneRb = null; }
        }
        const unpackedRbScene = (typeof unpackColumnarScene2D === "function" && rd.scene) ? unpackColumnarScene2D(rd.scene) : rd.scene;
        cadScene = nextSceneRb || unpackedRbScene || cadScene;
        if (cadScene && restoredSha && !cadScene.sha256) cadScene.sha256 = restoredSha;
        if (cadScene && restoredPath && !cadScene.dxf_path) cadScene.dxf_path = restoredPath;
        revState = {
          ...sourceRevision,
          dxfPath: restoredPath,
          sha256: restoredSha,
          units: rd.inventory?.units || sourceRevision.units || "mm",
          entities: rd.inventory?.entities || [],
          selectedEntity: null,
          taskId: rd.task_id || null,
          artifactName: rbDxfArt?.name || "drawing.dxf"
        };
        lastTaskData = rd.task_id ? rd : null;
        lastNlDiffPair = (dxfPath && restoredPath && dxfPath !== restoredPath)
          ? { before: dxfPath, after: restoredPath }
          : null;
        currentAcceptance2D = null;
        legacyAuditIssues2D = [];
        highlightedHandle = null;
        highlightedHandleSet = null;
        if (typeof dismissDryRunPreview2D === "function") dismissDryRunPreview2D(true);
        clearProcess();
        closePromptPill2D();
        renderPinChipsBar2D();
        const vpDiffEl = document.getElementById("vpDiff");
        if (vpDiffEl?.style) vpDiffEl.style.display = "none";
        const vp2dEl = document.getElementById("vp2d");
        if (vp2dEl?.style) vp2dEl.style.display = "block";
        document.getElementById("auditBadges")?.replaceChildren?.();
        pushVersionNode2D(restoredPath, cadScene, rd.vector_diff || null, `回滚(${latest.checkpoint_id})`, {
          taskId: rd.task_id || null,
          artifactName: rbDxfArt?.name || "drawing.dxf",
          artifacts: rbArts,
          scenePatch: rd.scene_patch || null,
          inverseScenePatch: rd.redo_scene_patch || null
        });
        if (typeof syncActiveVersionExports2D === "function") syncActiveVersionExports2D();
        else renderArtifactBar2D(rbArts, restoredSha);
        renderLayerPanel();
        resizeCanvases();
        fit2DCamera();
        if (activeTab === "revise") renderReviseSidebar();
        setAlert(`⏪ 已回滚检查点 [${latest.checkpoint_id}] 并生成新版本节点 v${versionCursor2D}（历史版本栈完整保留，可随时 ↶ 撤销 / ↷ 重做）！`, "ok");
      } finally {
        rollbackLatestStudioCheckpoint._inFlight = false;
      }
    }

    function syncCanvasSelectionToReviseSidebar2D(handles) {
      const clean = Array.isArray(handles) ? handles.filter(Boolean).map(h => String(h).toUpperCase()) : [];
      const prevKey = Array.isArray(revState.boxSelectedHandles) ? revState.boxSelectedHandles.join(",") : "";
      if (clean.join(",") !== prevKey && typeof invalidateDryRunIfMutated2D === "function") {
        invalidateDryRunIfMutated2D("画布选中目标句柄已变更");
      }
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
          if (typeof invalidateDryRunIfMutated2D === "function") {
            invalidateDryRunIfMutated2D("目标图元已变更");
          }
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
      } else if (op === "ir_add_circle_hole") {
        box.innerHTML = `
          <div class="field"><label>圆心坐标 X,Y</label><input id="ro_center" value="80,60" /></div>
          <div class="field"><label>孔径 Φ (${esc(StudioMeasurement.unit(revState.units))})</label><input type="number" id="ro_hdia" value="14" step="0.5" /></div>
        `;
      } else if (op === "ir_add_bolt_circle") {
        box.innerHTML = `
          <div class="field"><label>节圆中心 X,Y</label><input id="ro_center" value="100,100" /></div>
          <div class="field"><label>节圆直径 PCD</label><input type="number" id="ro_pcd" value="110" /></div>
          <div class="field"><label>均布孔数 N</label><input type="number" id="ro_hcnt" value="6" min="2" max="64" /></div>
          <div class="field"><label>单孔直径 Φ</label><input type="number" id="ro_hdia" value="12" /></div>
        `;
      } else if (op === "ir_chamfer_corner") {
        box.innerHTML = `
          <div class="field"><label>目标轮廓 Handle</label><input id="ro_target" value="${esc(multiDelDefault)}" /></div>
          <div class="field"><label>倒角距离 C (${esc(StudioMeasurement.unit(revState.units))})</label><input type="number" id="ro_chamfer" value="5" step="0.5" /></div>
        `;
      } else if (op === "ir_fillet_corner") {
        box.innerHTML = `
          <div class="field"><label>目标轮廓 Handle</label><input id="ro_target" value="${esc(multiDelDefault)}" /></div>
          <div class="field"><label>圆角半径 R (${esc(StudioMeasurement.unit(revState.units))})</label><input type="number" id="ro_fillet" value="8" step="0.5" /></div>
        `;
      } else {
        box.innerHTML = `
          <div class="field"><label>标注 Handle</label><input id="ro_target" value="${esc(sel?.handle)}" /></div>
          <div class="field"><label>新位置 X,Y</label><input id="ro_pos" value="120,90" /></div>
        `;
      }
    }

    async function executeRevision(dryRun, frozenSnapshot = null) {
      if (executeRevision._inFlight) return;
      if (typeof activeDryRunPreview2D !== "undefined" && activeDryRunPreview2D?.snapshot?.aiReview) {
        setAlert("请先使用画布上的「确认应用 AI 方案」或「取消预演」。", "warn");
        return;
      }
      if (!revState.sha256) { setAlert("请先上传或导入一份 DXF 图纸", "error"); return; }
      if (typeof isPaperSpaceLayoutActive2D === "function" && isPaperSpaceLayoutActive2D()) {
        const ok = await switchLayout2D("Model");
        if (!ok) return;
      }
      const setRevButtonsBusy = busy => {
        for (const id of ["btnFooterRevDryRun", "btnFooterRevApply"]) {
          const b = document.getElementById(id);
          if (b) b.disabled = Boolean(busy);
        }
        if (typeof document.querySelectorAll === "function") {
          document.querySelectorAll('[data-action="exec-revision"]').forEach(btn => {
            btn.disabled = Boolean(busy);
          });
        }
      };
      const reqToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken("exec-revision") : 0;
      const isCurReq = () => (typeof isStudioReqCurrent !== "function" || isStudioReqCurrent("exec-revision", reqToken));
      const readRespJson = async resp => (typeof readJsonSafe === "function" ? await readJsonSafe(resp) : await resp.json());

      executeRevision._inFlight = true;
      setRevButtonsBusy(true);
      try {
        if (!dryRun && frozenSnapshot && frozenSnapshot.endpoint && frozenSnapshot.body) {
          if (frozenSnapshot.sourceSha256 && revState.sha256 && frozenSnapshot.sourceSha256 !== revState.sha256) {
            setAlert("⚠️ 当前图纸基线已变更，旧 Dry-Run 载荷快照已自动作废，请重新预演。", "warn");
            return;
          }
          const sourceRevision = revState;
          const sourceScene = cadScene;
          const r = await fetch(frozenSnapshot.endpoint, {
            method: "POST",
            headers: authHeaders(),
            body: JSON.stringify(frozenSnapshot.body)
          });
          const d = await readRespJson(r);
          if (!isCurReq()) return;
          if (!r.ok) { setAlert(typeof apiErrorText === "function" ? apiErrorText(d, r.status) : (d.error || d.detail || JSON.stringify(d)), "error"); return; }
          if (revState !== sourceRevision || cadScene !== sourceScene) return;
          if (typeof dismissDryRunPreview2D === "function") dismissDryRunPreview2D(true);
          const newDxfArt = (d.artifacts || []).find(a => a.name.endsWith(".dxf"));
          if (frozenSnapshot.kind === "revise-ir") {
            if (newDxfArt?.path && d.scene && d.inventory) {
              selectRevisedDrawing2D({ ...d, output_path: newDxfArt.path }, "特征IR改图");
              if (d.vector_diff) {
                currentVectorDiff2D = d.vector_diff;
                const vBtn = document.getElementById("btnVectorDiff2D");
                if (vBtn?.style) vBtn.style.display = "inline-block";
              }
              renderArtifactBar2D(d.artifacts, revState.sha256);
              renderLayerPanel();
              draw2DScene();
              setAlert("✅ 已按 Dry-Run 冻结快照完成特征改图！", "ok");
              return;
            }
            await displayTaskResult(d);
            return;
          }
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
              if (isCurReq() && (typeof isStudioReqCurrent !== "function" || isStudioReqCurrent("diff", diffToken)) && cadScene === d.scene && dr.ok) {
                const diffData = await readRespJson(dr);
                if (isCurReq() && (typeof isStudioReqCurrent !== "function" || isStudioReqCurrent("diff", diffToken)) && cadScene === d.scene) {
                  await showBeforeAfterDiff(diffData, d, d.scene);
                }
              }
            }
            return;
          }
          await displayTaskResult(d);
          return;
        }

        const opKind = document.getElementById("revOpKind").value;
        if (opKind.startsWith("ir_")) {
          const parseXY = raw => {
            const pts = String(raw || "").split(/\s*[,，]\s*/).map(Number);
            if (pts.length !== 2 || !pts.every(Number.isFinite)) throw new Error("坐标格式应为 X,Y（例如 80,60）");
            return pts;
          };
          let irOp;
          if (opKind === "ir_add_circle_hole") {
            irOp = { op: "add_circle_hole", center: parseXY(document.getElementById("ro_center")?.value), diameter: numField("ro_hdia"), with_centerlines: true };
          } else if (opKind === "ir_add_bolt_circle") {
            irOp = { op: "add_bolt_circle", center: parseXY(document.getElementById("ro_center")?.value), bolt_circle_diameter: numField("ro_pcd"), count: Math.round(numField("ro_hcnt")), hole_diameter: numField("ro_hdia"), with_pitch_circle: true };
          } else if (opKind === "ir_chamfer_corner") {
            const hs = String(document.getElementById("ro_target")?.value || "").split(/[\s,;，；]+/).map(s => s.replace(/^#/, "").trim()).filter(Boolean);
            if (!hs.length) { setAlert("请先选择要倒角的轮廓或多段线 Handle", "warn"); return; }
            irOp = { op: "chamfer_corner", handles: hs, distance1: numField("ro_chamfer"), all_corners_in_region: true };
          } else {
            const hs = String(document.getElementById("ro_target")?.value || "").split(/[\s,;，；]+/).map(s => s.replace(/^#/, "").trim()).filter(Boolean);
            if (!hs.length) { setAlert("请先选择要倒圆角的轮廓或多段线 Handle", "warn"); return; }
            irOp = { op: "fillet_corner", handles: hs, radius: numField("ro_fillet"), all_corners_in_region: true };
          }
          const irBaseBody = {
            dxf_path: revState.dxfPath,
            task_id: revState.dxfPath ? null : revState.taskId,
            artifact_name: revState.artifactName || "drawing.dxf",
            expected_sha256: revState.sha256,
            ir: { schema_version: "cad-revision-ir/v2", baseline_sha256: revState.sha256, operations: [irOp] }
          };
          const irSnap = dryRun && typeof _freezePayloadSnapshot2D === "function"
            ? _freezePayloadSnapshot2D({
                kind: "revise-ir",
                endpoint: "/api/v1/tasks/revise-ir",
                body: { ...irBaseBody, dry_run: false },
                opKind,
                sourceSha256: revState.sha256
              })
            : null;
          const sourceRevision = revState;
          const sourceScene = cadScene;
          const r = await fetch("/api/v1/tasks/revise-ir", {
            method: "POST", headers: authHeaders(),
            body: JSON.stringify({ ...irBaseBody, dry_run: dryRun })
          });
          const d = await readRespJson(r);
          if (!isCurReq()) return;
          if (!r.ok) { setAlert(typeof apiErrorText === "function" ? apiErrorText(d, r.status) : (d.error || d.detail || JSON.stringify(d)), "error"); return; }
          if (revState !== sourceRevision || cadScene !== sourceScene) return;
          if (dryRun) {
            if (typeof openDryRunPreview2D === "function") {
              openDryRunPreview2D(
                d.preview_vector_diff || null,
                d.summary_zh || opKind,
                snap => executeRevision(false, snap || irSnap),
                irSnap
              );
            }
            setAlert("✅ StructuredRevisionIR Dry-Run 几何影响域预演已叠加至画布（按 Enter 确认应用，按 Esc 取消预演）！", "ok");
            return;
          }
          if (typeof dismissDryRunPreview2D === "function") dismissDryRunPreview2D(true);
          const newDxfArt = (d.artifacts || []).find(a => a.name.endsWith(".dxf"));
          if (newDxfArt?.path && d.scene && d.inventory) {
            selectRevisedDrawing2D({ ...d, output_path: newDxfArt.path }, "特征IR改图");
            if (d.vector_diff) {
              currentVectorDiff2D = d.vector_diff;
              const vBtn = document.getElementById("btnVectorDiff2D");
              if (vBtn?.style) vBtn.style.display = "inline-block";
            }
            renderArtifactBar2D(d.artifacts, revState.sha256);
            renderLayerPanel();
            draw2DScene();
            setAlert("✅ StructuredRevisionIR 特征改图已完成！点击右上角「🔴🟢 红绿叠图 Diff」可原地审阅几何变化。", "ok");
            return;
          }
          await displayTaskResult(d);
          return;
        }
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
        const planSnap = dryRun && typeof _freezePayloadSnapshot2D === "function"
          ? _freezePayloadSnapshot2D({
              kind: "revise",
              endpoint: "/api/v1/tasks/revise",
              body: { ...reqBody, dry_run: false },
              opKind,
              sourceSha256: revState.sha256
            })
          : null;

        const sourceRevision = revState;
        const sourceScene = cadScene;
        const r = await fetch("/api/v1/tasks/revise", { method: "POST", headers: authHeaders(), body: JSON.stringify(reqBody) });
        const d = await readRespJson(r);
        if (!isCurReq()) return;
        if (!r.ok) { setAlert(d.error || d.detail || JSON.stringify(d), "error"); return; }
        if (revState !== sourceRevision || cadScene !== sourceScene) return;
        if (dryRun) {
          if (typeof openDryRunPreview2D === "function") {
            openDryRunPreview2D(
              d.preview_vector_diff || null,
              opKind,
              snap => executeRevision(false, snap || planSnap),
              planSnap
            );
          }
          setAlert("✅ Dry-Run 几何影响域预演已叠加至画布（青虚线=新几何，红虚线=原几何；按 Enter 确认应用，按 Esc 取消预演）！", "ok");
          return;
        }
        if (typeof dismissDryRunPreview2D === "function") dismissDryRunPreview2D(true);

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
            if (!isCurReq()) return;
            if (typeof isStudioReqCurrent === "function" && !isStudioReqCurrent("diff", diffToken)) return;
            if (cadScene !== d.scene) return;
            if (dr.ok) {
              const diffData = await readRespJson(dr);
              if (isCurReq() && (typeof isStudioReqCurrent !== "function" || isStudioReqCurrent("diff", diffToken)) && cadScene === d.scene) {
                await showBeforeAfterDiff(diffData, d, d.scene);
              }
            } else {
              setAlert("改图已保存，暂时无法显示对比图。", "warn");
            }
          }
          return;
        }
        await displayTaskResult(d);
      } catch (err) {
        if (isCurReq()) {
          setAlert(typeof apiErrorText === "function" ? apiErrorText(err) : String(err?.message || err), "error");
        }
      } finally {
        executeRevision._inFlight = false;
        setRevButtonsBusy(false);
        if (typeof syncActionFooterForMode2D === "function") syncActionFooterForMode2D();
      }
    }

    async function showBeforeAfterDiff(diffData, revTaskData, expectedSceneArg = null) {
      const sourceScene = expectedSceneArg || cadScene;
      if (sourceScene !== cadScene) return;

      if (typeof diffData === "string" && typeof revTaskData === "string") {
        const expectedSha = getActiveVersionBinding2D().sha256 || null;
        setAlert("正在渲染改图前后像素级对比图...");
        const dr = await fetch("/api/v1/tasks/diff", {
          method: "POST", headers: authHeaders(),
          body: JSON.stringify({ before_dxf_path: diffData, after_dxf_path: revTaskData })
        });
        if (sourceScene !== cadScene || (expectedSha && getActiveVersionBinding2D().sha256 !== expectedSha)) return;
        if (!dr.ok) return;
        const parsedDiff = await dr.json();
        if (sourceScene !== cadScene || (expectedSha && getActiveVersionBinding2D().sha256 !== expectedSha)) return;
        diffData = parsedDiff;
        revTaskData = null;
      }

      const arts = diffData?.artifacts || [];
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
      const [bUrl, aUrl] = await Promise.all([fetchImg(bArt), fetchImg(aArt)]);
      if (sourceScene !== cadScene) {
        for (const u of [bUrl, aUrl]) if (u) URL.revokeObjectURL(u);
        return;
      }

      savedStageStateBeforeEnv = null;
      document.getElementById("vpEnvSample").style.display = "none";
      document.getElementById("vp2d").style.display = "none";
      document.getElementById("vp3d").style.display = "none";
      document.getElementById("stage").classList.remove("split");
      const vpDiff = document.getElementById("vpDiff");
      vpDiff.style.display = "block";

      // Release the previous before/after images so repeated diffs don't leak blobs.
      for (const u of (globalThis.__studioDiffBlobUrls || [])) URL.revokeObjectURL(u);
      globalThis.__studioDiffBlobUrls = [bUrl, aUrl].filter(Boolean);
      document.getElementById("diffGrid").innerHTML = `
        <div class="diff-card"><div class="badge">修改前基线 (Before)</div>${bUrl ? `<img src="${bUrl}" />` : ""}</div>
        <div class="diff-card"><div class="badge ok">修改后结果 (After · 邻域问题 ${(diffData?.issues||[]).length} 项)</div>${aUrl ? `<img src="${aUrl}" />` : ""}</div>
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
      else if (mode === "redline-pdf") inp.accept = ".pdf";
      else if (mode === "cad-pack") inp.accept = ".zip";
      else if (mode === "ctb") inp.accept = ".ctb";
      else if (mode === "model3d") inp.accept = ".step,.stp,.catpart,.catproduct,.iges,.igs,.stl,.obj,.glb";
      else if (mode === "step-tool") inp.accept = ".step,.stp";
      else inp.accept = ".md,.txt,.csv,.tsv,.docx,.doc,.pdf";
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
      if (typeof resetRedlineCloseoutState2D === "function") resetRedlineCloseoutState2D();
      if (typeof dismissDryRunPreview2D === "function") dismissDryRunPreview2D(true);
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
      // A late setup response must never reopen a previous selection.
      if (typeof pendingDwgUploadFile !== "undefined" && pendingDwgUploadFile) {
        pendingDwgUploadFile = null;
        paintDwgStatus();
      }
      if (typeof file.size === "number" && file.size > MAX_STUDIO_UPLOAD_BYTES) {
        setAlert(`文件过大（${(file.size / (1024 * 1024)).toFixed(1)} MiB），单次上传上限为 32 MiB`, "error");
        return;
      }
      const lowerName = file.name.toLowerCase();
      const isCadFile = lowerName.endsWith(".dxf") || lowerName.endsWith(".dwg");
      const is3DModelFile = /\.(step|stp|catpart|catproduct|iges|igs|stl|obj|glb)$/.test(lowerName);
      const curUploadMode = typeof uploadMode !== "undefined" ? uploadMode : "doc";
      const reqChannel = (is3DModelFile && curUploadMode === "step-tool") ? "open-step-tool" : "open-file";
      const reqToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken(reqChannel) : 0;
      const isCurrentOpen = () => (typeof isStudioReqCurrent === "function" ? isStudioReqCurrent(reqChannel, reqToken) : true);
      if (!isCadFile && !is3DModelFile) clearBriefUploadStatus2D();

      setAlert(lowerName.endsWith(".dwg") ? `正在离线读取 ${file.name} 并转换为 DXF…` : `正在安全上传并解析 ${file.name}...`);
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
          if (dwgProbe.phase !== "installing") {
            ++dwgProbe.serial;
            setDwgStatus("idle");
          }
          if (activeTab === "revise" || showRevisionForm) {
            if (activeTab !== "revise") switchTab("revise");
            else renderReviseSidebar();
          }
          setAlert("离线 DWG 转换器不可用，本次未载入新图。请先导入 DXF 或重新检测后重试。" + dwgAttemptNote(d), "warn");
          return;
        }
        if (!isCadFile && !is3DModelFile) {
          renderBriefUploadFailure2D(file.name, "文件上传失败", apiErrorText(d, r.status));
        } else {
          const attempts = d.status === "dwg_conversion_failed" ? dwgAttemptNote(d) : "";
          setAlert(apiErrorText(d, r.status) + attempts, "error");
        }
        return;
      }
      pendingDwgUploadFile = null;

      if (isCadFile && d.inventory) {
        if (typeof resetRedlineCloseoutState2D === "function") resetRedlineCloseoutState2D();
        if (typeof dismissDryRunPreview2D === "function") dismissDryRunPreview2D(true);
        const srcFmt = d.source_format || (lowerName.endsWith(".dwg") ? "dwg" : "dxf");
        const directDxf = d.conversion_driver === "dxf-passthrough";
        const conversionSummary = srcFmt === "dwg" ? dwgConversionSummary(d) : "";
        revState = {
          dxfPath: d.uploaded_path,
          originalDwgPath: d.original_dwg_path || null,
          originalFilename: file.name,
          sourceFormat: srcFmt,
          dwgVersion: d.dwg_version || null,
          conversionDriver: d.conversion_driver || null,
          conversionSummary,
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
          const badgeLabel = srcFmt === "dwg" && !directDxf
            ? `${file.name} · ${d.dwg_version || "DWG"} → DXF · ${conversionSummary}`
            : `${file.name} · ${conversionSummary || "已加载本地 DXF"}`;
          badges.innerHTML = `<span class="badge ok">${esc(badgeLabel)}</span><span class="badge warn">外部图纸 · 工作副本</span>`;
          appendRubricBadge(d.rubric_score, badges);
          if (d.unified_acceptance) {
            if (typeof bindAcceptanceToActive2D === "function") bindAcceptanceToActive2D(d.unified_acceptance);
            else currentAcceptance2D = d.unified_acceptance;
            appendAcceptanceBadge(d.unified_acceptance, badges);
          }
        }
        if (showRevisionForm || activeTab === "revise") renderReviseSidebar();
        if (typeof syncActionFooterForMode2D === "function") syncActionFooterForMode2D();
        const origin = directDxf ? conversionSummary : srcFmt === "dwg"
          ? `${conversionSummary} 转为 DXF，原图等价性待核验` : srcFmt.toUpperCase();
        setAlert(`已加载 ${origin}。共 ${revState.entities.length} 个可编辑图元。`, "ok");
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
          const companion = document.getElementById("ext3dCompanion");
          if (companion) companion.value = "";
          const report = document.getElementById("ext3dPreflightResult");
          if (report) report.textContent = "";
          if (document.getElementById("ext3dAction")) syncProjectionFields();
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
        setAlert(`已上传 ${file.name}，生成投影时将检查模型能否读取。`, "ok");
        return d;
      } else if (uploadMode === "redline-pdf" && lowerName.endsWith(".pdf")) {
        uploadMode = "doc";
        return await runRedlineCloseoutFromUploadedPdf(d.uploaded_path, file.name);
      } else if (d.is_cad_pack || lowerName.endsWith(".zip")) {
        uploadMode = "doc";
        enterprisePackState = {
          packPath: d.uploaded_path,
          packName: file.name,
          manifest: d.cad_pack_manifest || null
        };
        const infoEl = document.getElementById("cadPackFileInfo");
        const orgLabel = d.cad_pack_manifest?.organization_name ? `（${d.cad_pack_manifest.organization_name}）` : "";
        if (infoEl) infoEl.textContent = `当前院标包：${file.name}${orgLabel}`;
        setAlert(`🏛️ 已加载企业院标包 ${file.name}${orgLabel}，点击「套用至当前图纸」即可注入图框与符号库！`, "ok");
        return d;
      } else if (d.is_ctb_style || lowerName.endsWith(".ctb")) {
        uploadMode = "doc";
        const selCtb = document.getElementById("selAcceptanceCtb");
        if (selCtb) {
          const opt = document.createElement("option");
          opt.value = d.uploaded_path;
          opt.textContent = file.name;
          selCtb.appendChild(opt);
          selCtb.value = d.uploaded_path;
        }
        setAlert(`🎨 已加载自定义打印样式表 ${file.name}，可在右上角「分级验收」中用于正式交付 PDF 出图。`, "ok");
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

    function syncProjectionFields() {
      const product = /\.catproduct$/i.test(external3DState.primaryPath);
      const analyticOption = document.getElementById("ext3dAnalyticOption");
      if (analyticOption) analyticOption.disabled = product;
      const action = document.getElementById("ext3dAction");
      if (product && action.value === "project_analytic_hlr") action.value = "project_hlr";
      const analytic = action.value === "project_analytic_hlr";
      const catia = /\.cat(part|product)$/i.test(external3DState.primaryPath);
      const companion = document.getElementById("ext3dCompanionGroup");
      if (companion) companion.hidden = !catia || analytic;
      const booleanGroup = document.getElementById("ext3dBooleanGroup");
      if (booleanGroup) booleanGroup.hidden = catia;
      const preflight = document.getElementById("ext3dPreflight");
      if (preflight) preflight.hidden = !catia;
      document.getElementById("ext3dSheet").disabled = analytic;
      document.getElementById("ext3dScale").disabled = analytic;
      document.getElementById("ext3dY").disabled = document.getElementById("ext3dSection").value === "none";
    }

    async function inspectCatiaProduct() {
      const model = external3DState.primaryPath;
      const result = document.getElementById("ext3dPreflightResult");
      if (!result || !/\.cat(part|product)$/i.test(model)) return;
      const part = /\.catpart$/i.test(model);
      const token = nextStudioReqToken("catiaPreflight");
      result.textContent = part ? "正在预检零件几何…" : "正在预检装配信息…";
      try {
        const r = await fetch("/api/v1/tasks/project-3d", {
          method: "POST", headers: authHeaders(),
          body: JSON.stringify({input_3d_path: model, action: part ? "inspect_catpart" : "read_xcaf_bom"}),
        });
        const d = await readJsonSafe(r);
        if (external3DState.primaryPath !== model || !isStudioReqCurrent("catiaPreflight", token)) return;
        if (!r.ok || !["partial", "passed"].includes(d.status)) throw new Error(apiErrorText(d, r.status));
        if (part) {
          const counts = d.entity_counts || {};
          const entities = Number.isInteger(counts.faces)
            ? `读取器报告 ${counts.bodies ?? "未知数量"} 个体、${counts.faces} 个面。` : "尚未确认几何数量。";
          const reason = d.conversion_status === "blocked" ? "存在缺失或冲突，请提供同版 STEP。"
            : d.conversion_status === "unknown" ? "读取器未能确认几何，请检查本地读取器或提供同版 STEP。"
            : "需要转换并回读后才能判断实体完整性。";
          result.textContent = `零件预检（${d.status}）· ${entities}${reason}`;
          return;
        }
        result.textContent = d.status === "partial"
          ? `部分识别（partial）· ${d.assembly_name || ""}。识别到 ${d.instance_count ?? "?"} 个实例名称、${d.reference_count ?? "?"} 个候选引用。装配位置和完整物料清单待复核。`
          : `预检完成（${d.status}）· ${d.assembly_name || d.root_name || ""}`;
      } catch (err) {
        if (external3DState.primaryPath === model && isStudioReqCurrent("catiaPreflight", token)) {
          result.textContent = `预检失败，${apiErrorText(err)}`;
        }
      }
    }

    async function runExternal3DProjectStudio() {
      if (!external3DState.primaryPath) {
        setAlert("请先上传 STEP、STP、CATPart、CATProduct 等三维模型。", "warn");
        return;
      }
      const btn = document.getElementById("btnProject3DNow");
      const model = external3DState.primaryPath;
      const reqToken = nextStudioReqToken("project3d");
      if (btn) btn.disabled = true;
      setAlert(`正在对 ${external3DState.primaryName} 执行消隐投影并生成工程图...`);
      try {
        const action = document.getElementById("ext3dAction")?.value || "project_hlr";
        const section = document.getElementById("ext3dSection")?.value || "none";
        const plane = document.getElementById("ext3dY");
        let yPlane = null;
        if (section !== "none" && plane) {
          yPlane = plane.value.trim() ? Number(plane.value) : null;
          if (plane.validity?.badInput || (yPlane !== null && !Number.isFinite(yPlane))) {
            setAlert("请输入有效的剖切面 Y 坐标，或留空取包围盒中点。", "warn");
            return;
          }
        }
        const file = action === "project_hlr" && /\.cat(part|product)$/i.test(model)
          ? document.getElementById("ext3dCompanion")?.files?.[0] : null;
        if (/\.catproduct$/i.test(model) && !file) {
          setAlert("请先选择同版本的装配 STEP。仅查看装配关系可点击原生文件预检。", "warn");
          return;
        }
        let companionPath;
        if (file) {
          if (!/\.st(e)?p$/i.test(file.name) || file.size > MAX_STUDIO_UPLOAD_BYTES) {
            setAlert("请选择 32 MiB 以内的配套 STEP / STP 文件。", "warn");
            return;
          }
          const upload = await fetch(`/api/v1/uploads/raw?filename=${encodeURIComponent(file.name)}`, {
            method: "POST", headers: {...authHeaders(), "Content-Type": "application/octet-stream"}, body: file,
          });
          const data = await readJsonSafe(upload);
          if (!isStudioReqCurrent("project3d", reqToken) || external3DState.primaryPath !== model) return;
          if (!upload.ok || !data.uploaded_path) throw new Error(apiErrorText(data, upload.status));
          companionPath = data.uploaded_path;
        }
        const r = await fetch("/api/v1/tasks/project-3d", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({
            input_3d_path: model,
            companion_step_path: companionPath,
            project_name: (document.getElementById("ext3dProjName")?.value || "").trim() || null,
            drawing_number: (document.getElementById("ext3dDrawNo")?.value || "HLR-01").trim(),
            action, section_mode: section, y_plane: yPlane,
            ...(action === "project_hlr" ? {
              sheet_size: document.getElementById("ext3dSheet")?.value || "A3",
              scale: document.getElementById("ext3dScale")?.value.trim() || "auto",
            } : {}),
          }),
        });
        const d = await readJsonSafe(r);
        if (!isStudioReqCurrent("project3d", reqToken) || external3DState.primaryPath !== model) return;
        if (!r.ok || d.status === "failed" || d.task_status === "failed") {
          setAlert(`外部 3D 投影失败：${apiErrorText(d, r.status)}`, "error");
          return;
        }
        if (!(d.artifacts || []).some(a => /\.dxf$/i.test(a.name))) {
          setAlert("投影未生成可下载的 DXF。", "error");
          return;
        }
        await displayTaskResult(d);
        if (!isStudioReqCurrent("project3d", reqToken)) return;
        const output = [d.sheet_size, d.scale, d.engine].filter(Boolean).join(" · ");
        const warnings = (d.warnings || []).join(" ");
        const review = d.status === "partial" || d.task_status === "partial" || d.source_import?.review_required;
        const note = review ? "待复核，请核对几何、装配位置和物料清单。" : "";
        setAlert(`已生成 ${external3DState.primaryName} 的 DXF（${output}）。${note}${warnings}`, warnings || review ? "warn" : "ok");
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
        if (d.mode === "storm_routing" && !d.artifacts?.length) {
          showStormResult2D(d);
          return;
        }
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

    function syncEnvModeFields() {
      const m = document.getElementById("envMode")?.value || "hydraulic_profile";
      const stormResult = document.getElementById("envStormResultBox");
      if (stormResult) stormResult.style.display = "none";
      const wrap = document.getElementById("envValveDnWrap");
      if (wrap) wrap.style.display = m === "valve_vault" ? "block" : "none";
      const titleEl = document.getElementById("envTitle");
      const capStr = typeof formatEnvCapWan2D === "function" ? formatEnvCapWan2D(optNumField("envCap", 2.5)) : "2.5";
      if (titleEl && !envTitleManualEdited2D) {
        if (m === "yard_piping" && titleEl.value.includes("水力及污泥")) {
          titleEl.value = `${capStr}×10⁴ m³/d 城镇污水处理厂综合管网平面及管井防碰撞图`;
        } else if (m === "valve_vault" && !titleEl.value.includes("阀门井")) {
          titleEl.value = "DN600 钢筋混凝土标准阀门井平剖面大样图";
        } else if (m === "hydraulic_profile" && !titleEl.value.includes("水力")) {
          titleEl.value = `${capStr}×10⁴ m³/d 城镇污水处理厂水力及污泥流程高程图`;
        }
      }
      if (typeof checkEnvScaleConflict2D === "function") checkEnvScaleConflict2D();
    }

    async function loadBuiltinStandardsStudio() {
      try {
        const r = await fetch("/api/v1/standards", { headers: authHeaders() });
        if (!r.ok) return;
        const d = await readJsonSafe(r);
        if (Array.isArray(d.standards) && d.standards.length) {
          cachedStudioStandards = d.standards;
          if (activeTab === "mech2d" && document.getElementById("m2dStdProfile")) {
            const cur = document.getElementById("m2dStdProfile").value;
            document.getElementById("m2dStdProfile").innerHTML = cachedStudioStandards
              .map(s => `<option value="${esc(s.name || s.id || s)}">${esc(s.description || s.label || s.name || s)}</option>`)
              .join("");
            if (cur && Array.from(document.getElementById("m2dStdProfile").options).some(o => o.value === cur)) {
              document.getElementById("m2dStdProfile").value = cur;
            }
          }
        }
      } catch (_) {}
    }

    async function runIsoFitStudio() {
      const box = document.getElementById("tolDfmResultBox");
      const callout = (document.getElementById("tolCallout")?.value || "Ø40 H7/g6").trim();
      if (!box || !callout) return;
      box.style.display = "block";
      box.textContent = "⏳ 正在查询 GB/T 1800.2 孔轴公差带与极值配合间隙/过盈...";
      const r = await fetch("/api/v1/mechanical/tolerance-dfm", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ mode: "iso_fit", callout })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { box.textContent = `❌ 查询失败：${apiErrorText(d, r.status)}`; return; }
      const res = d.result || {};
      const hole = res.hole || {}, shaft = res.shaft || {}, calls = res.synchronized_callouts || {};
      box.innerHTML = [
        `<strong style="color:#34d399;">📏 GB/T 1800 配合类型：${esc(res.fit_type_zh || res.fit_type)}（基本尺寸 Φ${esc(res.nominal_mm)} mm）</strong>`,
        `• 孔零件标注：<code>${esc(calls.hole_part_drawing)}</code> [${esc(hole.upper_um)} / ${esc(hole.lower_um)} μm]`,
        `• 轴零件标注：<code>${esc(calls.shaft_part_drawing)}</code> [${esc(shaft.upper_um)} / ${esc(shaft.lower_um)} μm]`,
        `• 配合极值（正=间隙，负=过盈）：${esc(res.min_clearance_mm)} mm ~ ${esc(res.max_clearance_mm)} mm`
      ].join("<br/>");
    }

    async function runStackupDemoStudio() {
      const box = document.getElementById("tolDfmResultBox");
      if (!box) return;
      box.style.display = "block";
      box.textContent = "⏳ 正在执行一维装配尺寸链极值法 (Worst-Case) 与均方根法 (RSS) 校核...";
      const r = await fetch("/api/v1/mechanical/tolerance-dfm", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({
          mode: "stackup_1d",
          target_min_mm: 0.05,
          target_max_mm: 0.55,
          chain: [
            { name: "轴承座腔深 L1", nominal_mm: 52.0, upper_dev_mm: 0.10, lower_dev_mm: 0.0, direction: 1 },
            { name: "轴承外圈宽 L2", nominal_mm: 32.0, upper_dev_mm: 0.0, lower_dev_mm: -0.12, direction: -1 },
            { name: "透盖止口深 L3", nominal_mm: 19.75, upper_dev_mm: 0.05, lower_dev_mm: -0.05, direction: -1 }
          ]
        })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { box.textContent = `❌ 尺寸链校核失败：${apiErrorText(d, r.status)}`; return; }
      const res = d.result || {};
      const wc = res.worst_case || {}, rss = res.rss_3sigma || {};
      box.innerHTML = [
        `<strong style="color:#38bdf8;">🔗 一维封闭环轴向游隙校核（目标 0.05 ~ 0.55 mm）</strong>`,
        `• 极值法 (Worst-Case)：[${esc(wc.min_mm)}, ${esc(wc.max_mm)}] mm · ${wc.passed ? '✅ 合格' : '⚠️ 超出极值容差'}`,
        `• 统计法 (3σ RSS)：[${esc(rss.min_mm)}, ${esc(rss.max_mm)}] mm · ${rss.passed ? '✅ 合格' : '⚠️ 超限'}`
      ].join("<br/>");
    }

    async function runDfmAuditStudio() {
      const box = document.getElementById("tolDfmResultBox");
      if (!box) return;
      box.style.display = "block";
      const dxfPath = revState.dxfPath || cadScene?.dxf_path || null;
      box.textContent = "⏳ 正在审查阶梯轴磨削退刀槽、盲孔深径比、薄壁与孔边距工艺性...";
      const body = dxfPath
        ? { mode: "dfm_audit", dxf_path: dxfPath }
        : { mode: "dfm_audit", spec_dict: { part_family: document.getElementById("m2dFamily")?.value || "stepped-shaft", steps: [[26, 32], [40, 50], [22, 28]], has_undercut: false, blind_holes: [{ diameter_mm: 6, depth_mm: 42 }] } };
      const r = await fetch("/api/v1/mechanical/tolerance-dfm", { method: "POST", headers: authHeaders(), body: JSON.stringify(body) });
      const d = await readJsonSafe(r);
      if (!r.ok) { box.textContent = `❌ DFM 审查失败：${apiErrorText(d, r.status)}`; return; }
      const res = d.result || {};
      const issues = res.issues || [];
      box.innerHTML = issues.length
        ? `<strong style="color:#fbbf24;">🔧 DFM 可制造性审查发现 ${issues.length} 项工艺建议：</strong><br/>` +
          issues.slice(0, 4).map(it => `• [${esc(it.severity)}] ${esc(it.message_zh || it.code)}`).join("<br/>")
        : `<strong style="color:#34d399;">✅ DFM 机加工工艺审查全部通过（无退刀干涉/超深盲孔/过薄壁厚）</strong>`;
    }

    async function createEnterprisePackStudio() {
      const orgName = (document.getElementById("cadPackOrg")?.value || "华东勘察设计研究院").trim();
      const orgCode = (document.getElementById("cadPackCode")?.value || "ECDI").trim();
      const sampleDxf = revState.dxfPath || cadScene?.dxf_path || null;
      setAlert(`正在打包「${orgName} (${orgCode})」自定义属性图签、会签栏、.ctb 与符号库...`);
      const r = await fetch("/api/v1/standards/enterprise-pack", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({
          action: "create",
          pack_id: `${orgCode.toLowerCase().replace(/[^a-z0-9_-]/g, "") || "inst"}-std-pack`,
          organization_name: orgName,
          org_code: orgCode,
          sample_dxf_path: sampleDxf
        })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { setAlert(`生成院标包失败：${apiErrorText(d, r.status)}`, "error"); return; }
      enterprisePackState = {
        packPath: d.pack_path,
        packName: String(d.pack_path || "").split(/[\\/]/).pop() || "enterprise.cad-pack.zip",
        manifest: d.manifest || null
      };
      const infoEl = document.getElementById("cadPackFileInfo");
      if (infoEl) infoEl.textContent = `已就绪院标包：${enterprisePackState.packName}（${orgName}）`;
      if (Array.isArray(d.artifacts) && d.artifacts.length) renderArtifactBar2D(d.artifacts, null);
      setAlert(`✅ 已生成院标包 ${enterprisePackState.packName}！可在底部产物栏下载 .cad-pack.zip，或点「套用至当前图纸」。`, "ok");
    }

    async function applyEnterprisePackStudio() {
      if (!enterprisePackState.packPath) {
        await createEnterprisePackStudio();
        if (!enterprisePackState.packPath) return;
      }
      const srcDxf = revState.dxfPath || cadScene?.dxf_path;
      if (!srcDxf) {
        setAlert("请先在画布生成或上传一份 2D DXF 图纸，再套用企业院标包。", "warn");
        return;
      }
      const orgName = (document.getElementById("cadPackOrg")?.value || "华东勘察设计研究院").trim();
      setAlert(`正在将院标包 ${enterprisePackState.packName} 套用至当前图纸...`);
      const r = await fetch("/api/v1/standards/enterprise-pack", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({
          action: "apply",
          pack_path: enterprisePackState.packPath,
          source_dxf_path: srcDxf,
          title_attributes: { "建设单位": orgName, "设计阶段": "施工图" },
          discipline: "MECH",
          sequence_no: 1
        })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { setAlert(`套用院标包失败：${apiErrorText(d, r.status)}`, "error"); return; }
      const appliedDxf = d.output_dxf || d.output_dxf_path;
      if (d.scene && d.inventory && appliedDxf) {
        selectRevisedDrawing2D({ ...d, output_path: appliedDxf }, "套用院标包");
        if (Array.isArray(d.artifacts)) renderArtifactBar2D(d.artifacts, revState.sha256);
        renderLayerPanel();
        fit2DCamera();
      } else {
        await displayTaskResult(d);
      }
      setAlert(`✨ 已套用企业院标图框、会签栏及标准图号（${d.encoded_drawing_no || d.generated_drawing_no || orgName}）！`, "ok");
    }

    async function runFeatureGraphStudio() {
      const brief = (document.getElementById("fgBriefInput")?.value || "").trim();
      if (!brief) { setAlert("请输入非标组合特征零件描述", "warn"); return; }
      setAlert("正在编译 FeatureGraph 非标特征图并生成三视图 DXF...");
      const r = await fetch("/api/v1/draft/feature-graph", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({
          markdown_brief: brief,
          standard_profile: document.getElementById("m2dStdProfile")?.value || "gb-mechanical",
          include_pro_symbols: true
        })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { setAlert(`非标特征图生成失败：${apiErrorText(d, r.status)}`, "error"); return; }
      await displayTaskResult(d);
      setAlert("✅ 非标组合特征图 (FeatureGraph) 三视图已生成！", "ok");
    }

    async function teachPreferenceStudio() {
      const txt = (document.getElementById("prefTeachInput")?.value || "").trim();
      const box = document.getElementById("prefResultBox");
      if (!txt) return;
      const r = await fetch("/api/v1/preferences", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ action: "teach", instruction_text: txt, confirm: true })
      });
      const d = typeof readJsonSafe === "function" ? await readJsonSafe(r) : await r.json();
      if (!r.ok) {
        setAlert(`记录偏好失败：${typeof apiErrorText === "function" ? apiErrorText(d, r.status) : (d.error || JSON.stringify(d))}`, "error");
        return;
      }
      const cnt = Array.isArray(d.entries) ? d.entries.length : 0;
      const persisted = d.persisted_to_project_memory !== false && cnt > 0;
      if (!persisted) {
        const warnMsg = d.persisted_to_project_memory === false
          ? `⚠️ 该指令仅识别为单任务范围（${d.scope || "task_only"}），未写入项目偏好记忆（持久化规则 0 条）。`
          : `⚠️ 未识别到可落盘的制图偏好规则（新增/更新 ${cnt} 条）。示例：「本项目所有法兰线性尺寸精度保留1位小数」或「轴孔标注优先使用 H7/g6」。`;
        if (box) {
          box.style.display = "block";
          box.style.color = "#fbbf24";
          box.style.borderColor = "rgba(245, 158, 11, 0.55)";
          box.style.background = "rgba(245, 158, 11, 0.10)";
          box.textContent = warnMsg;
        }
        setAlert(warnMsg, "warn");
        return;
      }
      const okMsg = `✅ 已写入项目制图偏好记忆（新增/更新 ${cnt} 条规则，作用域：${d.scope || "project"}）。`;
      if (box) {
        box.style.display = "block";
        box.style.color = "#34d399";
        box.style.borderColor = "rgba(52, 211, 153, 0.45)";
        box.style.background = "#080d18";
        box.textContent = okMsg;
      }
      setAlert(okMsg, "ok");
    }

    async function listPreferencesStudio() {
      const box = document.getElementById("prefResultBox");
      if (!box) return;
      const r = await fetch("/api/v1/preferences", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ action: "list" })
      });
      const d = await readJsonSafe(r);
      box.style.display = "block";
      if (!r.ok) { box.textContent = apiErrorText(d, r.status); return; }
      const rows = d.preferences || d.entries || [];
      box.innerHTML = rows.length
        ? rows.slice(0, 6).map(p => `• [${esc(p.status)}] ${esc(p.key || p.rule_key)}: <code>${esc(JSON.stringify(p.value))}</code>`).join("<br/>")
        : "当前项目暂无已保存的制图偏好记录。";
    }

    async function runElecShortCircuitStudio() {
      const box = document.getElementById("elecCalcResultBox");
      if (!box) return;
      box.style.display = "block";
      box.textContent = "⏳ 正在按 IEC 60909 / DL/T 5222 计算高压/低压母线三相短路电流与断路器动热稳定...";
      const parseKv = (raw, fb) => {
        const m = String(raw || "").match(/(\d+(?:\.\d+)?)/);
        return m ? parseFloat(m[1]) : fb;
      };
      const hvKv = parseKv(document.getElementById("sldHvName")?.value, 110);
      const lvKv = parseKv(document.getElementById("sldLvName")?.value, 35);
      const r = await fetch("/api/v1/electrical/analysis", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({
          mode: "short_circuit",
          spec: {
            hv_voltage_kv: hvKv,
            lv_voltage_kv: lvKv,
            system_short_circuit_mva: optNumField("sldSysSk", 3500),
            transformer_mva: optNumField("sldSnMva", 50),
            transformer_uk_pct: optNumField("sldUkPct", 10.5),
            parallel_transformers: Math.max(1, Math.round(optNumField("sldTrCount", 2))),
            lv_breaker: { rated_breaking_ka: optNumField("sldBrkIcu", 31.5) }
          }
        })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { box.textContent = `❌ 短路计算失败：${apiErrorText(d, r.status)}`; return; }
      const res = d.result || {};
      const k1 = res.hv_fault_k1 || {}, k2 = res.lv_fault_k2 || {}, lvChk = res.breaker_checks?.lv || {};
      const ok = res.status === "passed";
      box.innerHTML = [
        `<strong style="color:${ok ? '#34d399' : '#f87171'};">${ok ? '✅ IEC 60909 断路器动热稳定校验通过' : '❌ 断路器开断/动热稳定超限'}</strong>`,
        `• 高压侧 K1 (${esc(k1.voltage_kv)}kV)：Ik''=${esc(k1.ik_initial_ka)} kA · ip=${esc(k1.ip_peak_ka)} kA · Sk''=${esc(k1.sk_mva)} MVA`,
        `• 低压侧 K2 (${esc(k2.voltage_kv)}kV)：Ik''=${esc(k2.ik_initial_ka)} kA · ip=${esc(k2.ip_peak_ka)} kA · I²t=${esc(k2.thermal_i2t_ka2s)} kA²·s`,
        `• 低压断路器核验：需求 ${esc(lvChk.demand_ik_ka)} kA ≤ 额定 ${esc(lvChk.rated_breaking_ka)} kA (${lvChk.passed ? 'PASS' : 'FAIL'})`
      ].join("<br/>");
    }

    async function genElecSecondaryDxfStudio() {
      const hvName = (document.getElementById("sldHvName")?.value || "110kV").trim();
      setAlert(`正在生成 ${hvName} 断路器 DC220V 合闸/跳闸防跳二次控制原理图及端子排 DXF...`);
      const r = await fetch("/api/v1/electrical/analysis", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({
          mode: "secondary_schematic",
          spec: { bay_name: `${hvName} 出线1回断路器控制回路`, dc_voltage_v: 220, drawing_no: "ELEC-SEC-01" }
        })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { setAlert(`二次原理图生成失败：${apiErrorText(d, r.status)}`, "error"); return; }
      await displayTaskResult(d);
      setAlert(`✅ 已生成 ${hvName} 直流防跳二次控制原理图与端子排接线图 DXF！`, "ok");
    }

    async function runBridgeAdvancedCalcStudio() {
      const box = document.getElementById("brgCalcSummary");
      if (!box) return;
      const spanRaw = (document.getElementById("brgSpanExpr")?.value || "3×30").split(/[×xX*]/);
      const nSpans = Math.max(2, parseInt(spanRaw[0] || "3", 10) || 3);
      const stdSpan = Math.max(15, parseFloat(spanRaw[1] || "30") || 30);
      const curveR = optNumField("brgCurveR", 0);
      const skewDeg = optNumField("brgSkewDeg", 0);
      const pga = optNumField("brgE2Pga", 0.20);
      box.textContent = "⏳ 正在求解先简支后连续箱梁负弯矩包络、弯斜桥支座放样坐标与 JTG/T 2231-01 E1/E2 抗震延性...";
      const spans = Array.from({ length: nSpans }, () => stdSpan);
      const [contR, geomR, seisR] = await Promise.all([
        fetch("/api/v1/civil/calc", {
          method: "POST", headers: authHeaders(),
          body: JSON.stringify({ mode: "continuous_superstructure", params: { spans_m: spans } })
        }),
        fetch("/api/v1/civil/calc", {
          method: "POST", headers: authHeaders(),
          body: JSON.stringify({ mode: "curved_skew_layout", params: { spans_m: spans, curve_radius_m: curveR > 0 ? curveR : null, skew_angle_deg: skewDeg } })
        }),
        fetch("/api/v1/civil/calc", {
          method: "POST", headers: authHeaders(),
          body: JSON.stringify({ mode: "seismic_e1_e2", params: { pga_e2_g: pga, pier_clear_height_m: 9.5, column_diameter_m: 1.4 } })
        })
      ]);
      const [cd, gd, sd] = await Promise.all([readJsonSafe(contR), readJsonSafe(geomR), readJsonSafe(seisR)]);
      if (!contR.ok || !geomR.ok || !seisR.ok) {
        box.textContent = `❌ 高阶桥梁验算失败：${apiErrorText(cd.error ? cd : (gd.error ? gd : sd), 400)}`;
        return;
      }
      const cr = cd.result || {}, gr = gd.result || {}, sr = sd.result || {}, e2 = sr.e2_check || {};
      box.innerHTML = [
        `<b style="color:#34d399;">🌀 连续体系 · 弯斜放样 · JTG E1/E2 抗震联算完成</b>`,
        `• 连续梁控制弯矩：跨中正弯矩 ${esc(cr.max_sagging_uls_knm)} kN·m | 墩顶负弯矩 ${esc(cr.max_hogging_uls_knm)} kN·m`,
        `• 平曲线/斜交放样：钝角反力放大 ${esc(gr.obtuse_shear_amplification)} · 弯扭放大 ${esc(gr.curved_torsion_amplification)}（墩台放样 ${(gr.pier_stakeout || []).length} 排）`,
        `• E1/E2 抗震验算 (PGA=${esc(pga)}g)：需求延性 μd=${esc(e2.ductility_demand_mu)} ≤ 容许 μu=${esc(e2.allowable_ductility_mu)} (${sr.status === 'passed' ? 'PASS' : 'CHECK'})`
      ].join("<br/>");
    }

    async function exportBridgeThesisDocxStudio() {
      setAlert("📄 正在排布全桥计算公式、内力包络插图并导出 Word 毕业设计计算说明书 (.docx)...");
      const p = buildGeneratePayload();
      const r = await fetch("/api/v1/civil/calc", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ mode: "thesis_docx", params: p.spec || { preset: "wenchang" } })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { setAlert(`导出 Word 计算书失败：${apiErrorText(d, r.status)}`, "error"); return; }
      const arts = d.artifacts || d.result?.artifacts || [];
      if (arts.length) {
        renderArtifactBar2D(arts, null);
        const docxArt = arts[0];
        if (docxArt.download_url) {
          const dl = await fetch(docxArt.download_url, { headers: authHeaders() });
          if (dl.ok) {
            const url = URL.createObjectURL(await dl.blob());
            const a = document.createElement("a");
            a.href = url;
            a.download = docxArt.name || "graduation_thesis.docx";
            a.click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
          }
        }
      }
      setAlert("✅ 已生成并下载 Word 毕业设计计算说明书 (graduation_thesis.docx)！", "ok");
    }

    async function genHvacSheetStudio() {
      const sheetMode = document.getElementById("hvacSheetMode")?.value || "axonometric";
      const rfRaw = (document.getElementById("hvacRiserFloor")?.value || "4对 / 5层").split("/");
      const nRisers = Math.max(1, Math.min(24, parseInt((rfRaw[0] || "4").replace(/[^\d]/g, ""), 10) || 4));
      const nFloors = Math.max(1, Math.min(12, parseInt((rfRaw[1] || "5").replace(/[^\d]/g, ""), 10) || 5));
      setAlert(`🔥 正在按 GB/T 50114-2010 单一拓扑源生成暖通供热图纸 (${sheetMode === 'axonometric' ? '系统斜轴测图' : '设计说明与立管材料汇总表'})...`);
      const r = await fetch("/api/v1/hvac/generate", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ mode: sheetMode, riser_count: nRisers, floors: nFloors })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { setAlert(`暖通出图失败：${apiErrorText(d, r.status)}`, "error"); return; }
      closeEnvSamplePreview();
      await displayTaskResult(d);
      setAlert(`✅ 暖通供热图纸已生成（${nRisers} 对双管立管 · ${nFloors} 层 · 拓扑一致性校验通过）！`, "ok");
    }

    async function reconstructTianzhengStudio() {
      const dxfPath = revState.dxfPath || cadScene?.dxf_path;
      const taskId = (!dxfPath && lastTaskData?.task_id) ? lastTaskData.task_id : null;
      if (!dxfPath && !taskId) {
        setAlert("请先上传一份含有天正 TArch/T20 墙窗柱代理实体 (ACAD_PROXY_ENTITY) 的 .dxf/.dwg 图纸。", "warn");
        return;
      }
      setAlert("🏛️ 正在解码天正 TCH_* 二进制代理实体位流并重建标准双线墙、门窗弧与柱楼梯...");
      const r = await fetch("/api/v1/hvac/generate", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ mode: "reconstruct_tianzheng", dxf_path: dxfPath || null, task_id: taskId })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { setAlert(`天正代理实体重建失败：${apiErrorText(d, r.status)}`, "error"); return; }
      closeEnvSamplePreview();
      if (d.scene && d.inventory && d.dxf_path) {
        selectRevisedDrawing2D({ ...d, output_path: d.dxf_path }, "天正代理重建");
        if (Array.isArray(d.artifacts)) renderArtifactBar2D(d.artifacts, revState.sha256);
        renderLayerPanel();
        fit2DCamera();
      } else {
        await displayTaskResult(d);
      }
      const st = d.reconstruction || {};
      setAlert(`✅ 天正建筑底图解码完成：重建墙体 ${st.walls_reconstructed ?? 0} 段、门窗 ${st.openings_reconstructed ?? 0} 樘、柱 ${st.columns_reconstructed ?? 0} 根！`, "ok");
    }

    function normalizeRedlineCloseoutItems2D(d) {
      if (Array.isArray(d?.closeout_items) && d.closeout_items.length) {
        return d.closeout_items.map((it, idx) => ({
          id: String(it.id || `RL-${String(idx + 1).padStart(2, "0")}`),
          page: Number(it.page || 1),
          status: String(it.status || (it.executed ? "passed" : "pending_manual_review")),
          executed: Boolean(it.executed),
          text: String(it.text || ""),
          padded_box: Array.isArray(it.padded_box) && it.padded_box.length >= 4 ? it.padded_box.slice(0, 4).map(Number) : null,
          handles: Array.isArray(it.handles) ? it.handles.map(h => String(h).toUpperCase()) : [],
          action_summary: String(it.action_summary || "")
        }));
      }
      const execById = new Map((d?.execution_records || []).map(r => [String(r.id || ""), r]));
      const rawComments = d?.comment_report?.comments || d?.execution_records || [];
      return rawComments.map((cm, idx) => {
        const cid = String(cm.id || `RL-${String(idx + 1).padStart(2, "0")}`);
        const ex = execById.get(cid) || {};
        const tHandles = Array.isArray(cm.targets)
          ? cm.targets.map(t => String(typeof t === "object" ? t.handle : t || "").toUpperCase()).filter(Boolean)
          : [];
        const mHandles = Array.isArray(ex.modified_handles) ? ex.modified_handles.map(h => String(h).toUpperCase()) : [];
        const rawBox = cm.padded_box || cm.bounds || ex.bounds || null;
        return {
          id: cid,
          page: Number(ex.page || cm.source?.page || cm.page || 1),
          status: String(cm.status || (ex.executed ? "passed" : "pending_manual_review")),
          executed: Boolean(ex.executed),
          text: String(cm.text || ex.text || ""),
          padded_box: Array.isArray(rawBox) && rawBox.length >= 4 ? rawBox.slice(0, 4).map(Number) : null,
          handles: Array.from(new Set([...mHandles, ...tHandles])),
          action_summary: String(ex.action_summary || "")
        };
      });
    }

    function renderRedlineCloseoutCardsStudio(metaSummary = null) {
      const cBox = document.getElementById("redlineCloseoutBox");
      if (!cBox) return;
      const _esc = typeof esc === "function" ? esc : (s => String(s ?? ""));
      const items = Array.isArray(redlineCloseoutItems2D) ? redlineCloseoutItems2D : [];
      items.forEach((it, idx) => {
        const existingInp = document.getElementById(`rlSuppInput_${idx}`);
        if (existingInp && typeof existingInp.value === "string") {
          it.draft_supp_text = existingInp.value;
        }
      });
      if (!items.length && !metaSummary) {
        cBox.style.display = "none";
        cBox.innerHTML = "";
        return;
      }
      cBox.style.display = "block";
      const totalCnt = metaSummary?.total ?? items.length;
      const execCnt = items.filter(x => x.executed || x.status === "passed" || x.status === "checks_passed").length;
      const stInfo = status => {
        if (status === "passed" || status === "checks_passed") return ["✅ 已销项", "#34d399", "rgba(16,185,129,0.15)"];
        if (status === "preview_ready") return ["🔍 待确认执行", "#38bdf8", "rgba(56,189,248,0.16)"];
        if (status === "failed") return ["❌ 未通过", "#f87171", "rgba(239,68,68,0.16)"];
        return ["⏳ 待人工复核/补参", "#fbbf24", "rgba(245,158,11,0.16)"];
      };
      const cardsHtml = items.map((it, idx) => {
        const [stTxt, stCol, stBg] = stInfo(it.status);
        const isAct = activeRedlineCardId2D === it.id;
        const hSummary = it.handles?.length ? `句柄: #${it.handles.slice(0, 4).join(", #")}${it.handles.length > 4 ? "…" : ""}` : "区域配准";
        const draftVal = typeof it.draft_supp_text === "string" ? it.draft_supp_text : "";
        return `
          <div class="rl-card ${isAct ? "active" : ""}" data-action="focus-redline-item" data-rl-idx="${idx}" role="button" tabindex="0" aria-label="定位批注 ${_esc(it.id)}">
            <div class="rl-card-head">
              <div class="row" style="gap:5px;">
                <strong style="color:#38bdf8;">[${_esc(it.id)}]</strong>
                <span class="badge" style="padding:1px 6px;font-size:10.5px;">第 ${_esc(it.page)} 页</span>
                <span style="font-size:10.5px;color:var(--muted);">${_esc(hSummary)}</span>
              </div>
              <span style="font-size:10.5px;font-weight:700;padding:1px 7px;border-radius:999px;color:${stCol};background:${stBg};">${stTxt}</span>
            </div>
            <div style="color:#f1f5f9;font-size:11.5px;line-height:1.45;">${_esc(it.text || "（无审图文字）")}</div>
            ${it.action_summary ? `<div style="color:#94a3b8;font-size:10.5px;margin-top:2px;">↳ ${_esc(it.action_summary)}</div>` : ""}
            <div class="rl-supp-row">
              <input type="text" id="rlSuppInput_${idx}" data-input="rl-supp-input" data-rl-idx="${idx}" value="${_esc(draftVal)}" class="rl-supp-input" placeholder="补充指令（如：孔径改为Ø20）..." aria-label="${_esc(it.id)} 补充改图指令" />
              <button type="button" class="secondary" data-action="rerun-redline-item" data-rl-idx="${idx}" style="font-size:11px;padding:3px 8px;flex-shrink:0;">🔄 重跑该条</button>
            </div>
          </div>`;
      }).join("");
      cBox.innerHTML = [
        `<div><strong style="color:#34d399;">🔴 审图红线逐条销项台账（共 ${_esc(totalCnt)} 条 · 已核销 ${_esc(execCnt)} 条）</strong></div>`,
        `<div style="font-size:10.5px;color:var(--muted);margin-top:2px;">点击任一 [RL-xx] 卡片平滑定位并高亮关联图元；可填入补充指令单独重跑。</div>`,
        cardsHtml
      ].join("");
      items.forEach((it, idx) => {
        const inpEl = document.getElementById(`rlSuppInput_${idx}`);
        if (inpEl && typeof inpEl.addEventListener === "function") {
          inpEl.addEventListener("input", ev => {
            it.draft_supp_text = ev.target?.value ?? inpEl.value ?? "";
          });
        }
      });
    }

    async function focusRedlineCloseoutItemStudio(idx) {
      const items = Array.isArray(redlineCloseoutItems2D) ? redlineCloseoutItems2D : [];
      const item = items[idx];
      if (!item) return;
      if (typeof isPaperSpaceLayoutActive2D === "function" && isPaperSpaceLayoutActive2D()) {
        const ok = await switchLayout2D("Model");
        if (!ok) return;
      }
      activeRedlineCardId2D = item.id;
      const vpDiffEl = document.getElementById("vpDiff");
      if (vpDiffEl?.style && vpDiffEl.style.display === "block") {
        vpDiffEl.style.display = "none";
        const vp2dEl = document.getElementById("vp2d");
        if (vp2dEl?.style) vp2dEl.style.display = "block";
      }
      const cleanHandles = (item.handles || []).map(h => String(h).toUpperCase()).filter(Boolean);
      highlightedHandleSet = cleanHandles.length ? new Set(cleanHandles) : null;
      let targetBox = (Array.isArray(item.padded_box) && item.padded_box.length === 4) ? item.padded_box : null;
      if (!targetBox && cleanHandles.length && typeof computeHandlesBounds2D === "function") {
        const hb = computeHandlesBounds2D(cleanHandles);
        if (hb) targetBox = [hb.wx0, hb.wy0, hb.wx1, hb.wy1];
      }
      activeRedlineBox2D = targetBox;
      if (cleanHandles.length) {
        revState.boxSelectedHandles = cleanHandles;
      }
      // Update active card highlight in-place WITHOUT wiping innerHTML so <input id="rlSuppInput_*"> never loses typed text or focus!
      const cBox = document.getElementById("redlineCloseoutBox");
      const existingCards = cBox && typeof cBox.querySelectorAll === "function" ? Array.from(cBox.querySelectorAll(".rl-card")) : [];
      if (existingCards.length === items.length) {
        existingCards.forEach((card, cIdx) => {
          card.classList.toggle("active", cIdx === idx);
        });
      } else {
        renderRedlineCloseoutCardsStudio();
      }
      if (targetBox && typeof animateZoom2DToBox === "function") {
        animateZoom2DToBox(targetBox, 2.6, 220);
      } else if (targetBox && typeof zoom2DToBox === "function") {
        zoom2DToBox(targetBox, 2.6);
        draw2DScene();
      } else {
        draw2DScene();
      }
      setAlert(`🎯 已定位至审图批注 [${item.id}]（第 ${item.page} 页）：「${item.text}」`, "ok");
    }

    async function rerunSingleRedlineItemStudio(idx) {
      if (rerunSingleRedlineItemStudio._inFlight) return;
      const items = Array.isArray(redlineCloseoutItems2D) ? redlineCloseoutItems2D : [];
      const item = items[idx];
      if (!item) return;
      const suppInpEl = document.getElementById(`rlSuppInput_${idx}`);
      const suppTxt = String(suppInpEl?.value ?? item.draft_supp_text ?? "").trim();
      item.draft_supp_text = suppTxt;
      const promptText = suppTxt ? (item.text ? `${item.text}；${suppTxt}` : suppTxt) : item.text;
      if (!promptText) {
        setAlert(`请为 [${item.id}] 输入补充改图指令后再重跑。`, "warn");
        return;
      }
      if (typeof isPaperSpaceLayoutActive2D === "function" && isPaperSpaceLayoutActive2D()) {
        const ok = await switchLayout2D("Model");
        if (!ok) return;
      }
      const active = typeof getActiveVersionBinding2D === "function"
        ? getActiveVersionBinding2D()
        : { dxfPath: revState.dxfPath || cadScene?.dxf_path, sha256: revState.sha256 || cadScene?.sha256, taskId: revState.taskId || null, artifactName: revState.artifactName || "drawing.dxf" };
      const dxfPath = active.dxfPath || revState.dxfPath || cadScene?.dxf_path;
      const taskId = dxfPath ? null : (active.taskId || lastTaskData?.task_id || null);
      if (!dxfPath && !taskId) {
        setAlert("当前无活动 2D DXF 图纸，无法执行单条重跑。", "warn");
        return;
      }
      rerunSingleRedlineItemStudio._inFlight = true;
      const reqToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken("redline-rerun") : 0;
      const sourceScene = cadScene;
      if (typeof syncActiveVersionRedlineSnapshot2D === "function") syncActiveVersionRedlineSnapshot2D();
      setAlert(`🔄 正在按指令单独重跑 [${item.id}]：「${promptText}」...`);
      try {
        const candidateHandles = (Array.isArray(item.handles) && item.handles.length > 0) ? item.handles : null;
        const r = await fetch("/api/v1/tasks/revise-nl", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({
            dxf_path: dxfPath || null,
            task_id: taskId,
            artifact_name: active.artifactName || "drawing.dxf",
            prompt_text: promptText,
            expected_sha256: active.sha256 || null,
            region_box: Array.isArray(item.padded_box) && item.padded_box.length === 4 ? item.padded_box : null,
            candidate_handles: candidateHandles,
            block_edit_mode: "single_instance"
          })
        });
        const res = typeof readJsonSafe === "function" ? await readJsonSafe(r) : await r.json();
        if (typeof isStudioReqCurrent === "function" && !isStudioReqCurrent("redline-rerun", reqToken)) return;
        if (sourceScene !== cadScene) return;
        const hasBlockingMode = (
          res?.mode === "inspection"
          || res?.mode === "noop"
          || res?.mode === "block_scope_confirmation"
          || res?.mode === "blocked"
        );
        const hasSuccessStatus = (
          res?.status === "passed"
          || res?.status === "revised"
          || res?.status === "applied"
        );
        const hasRealEditEvidence = Boolean(
          res?.output_path
          || (Array.isArray(res?.modified_handles) && res.modified_handles.length > 0)
          || res?.mode === "revision"
          || res?.status === "revised"
        );
        const isRealRevision = Boolean(
          r.ok
          && res
          && !res.error
          && hasSuccessStatus
          && !hasBlockingMode
          && hasRealEditEvidence
          && res.scene
        );
        if (!isRealRevision) {
          item.executed = false;
          item.status = (!r.ok || res?.status === "failed" || Boolean(res?.error)) ? "failed" : "pending_manual_review";
          const detailMsg = res?.summary_zh
            || (typeof apiErrorText === "function" && !r.ok ? apiErrorText(res, r.status) : "")
            || "未能直接改图，请补充明确尺寸参数（如：孔径改为Ø20）或人工复核";
          item.action_summary = `需补充明确尺寸/人工复核：${detailMsg}`;
          activeRedlineCardId2D = item.id;
          renderRedlineCloseoutCardsStudio();
          if (typeof syncActiveVersionRedlineSnapshot2D === "function") syncActiveVersionRedlineSnapshot2D();
          setAlert(`⚠️ [${item.id}] 未自动销项（状态：${res?.status || res?.mode || "待复核"}）：请补充明确尺寸指令或人工复核。`, "warn");
          return;
        }
        res._preserveRedlineCloseout = true;
        if (typeof applyNlRevisionResultToStudio2D === "function") {
          applyNlRevisionResultToStudio2D(res, {
            defaultActionLabel: `${item.id}销项重跑`,
            expectedSourceScene: sourceScene
          });
        } else if (res.output_path) {
          selectRevisedDrawing2D(res, `${item.id}销项重跑`);
        }
        if (Array.isArray(res.modified_handles) && res.modified_handles.length) {
          item.handles = Array.from(new Set([...res.modified_handles.map(h => String(h).toUpperCase()), ...(item.handles || [])]));
        }
        item.status = "passed";
        item.executed = true;
        item.action_summary = res.summary_zh || (suppTxt ? `已按补充指令「${suppTxt}」重跑销项` : "已完成单条重跑销项");
        activeRedlineCardId2D = item.id;
        renderRedlineCloseoutCardsStudio();
        if (typeof syncActiveVersionRedlineSnapshot2D === "function") syncActiveVersionRedlineSnapshot2D();
        setAlert(`✅ [${item.id}] 已按指令单独重跑并生成新版本节点！`, "ok");
      } catch (err) {
        setAlert(`[${item.id}] 重跑请求失败：${typeof apiErrorText === "function" ? apiErrorText(err) : String(err)}`, "error");
      } finally {
        rerunSingleRedlineItemStudio._inFlight = false;
      }
    }

    async function runRedlineCloseoutFromUploadedPdf(pdfPath, pdfName, opts = null) {
      if (typeof isPaperSpaceLayoutActive2D === "function" && isPaperSpaceLayoutActive2D()) {
        const ok = await switchLayout2D("Model");
        if (!ok) return null;
      }
      const initialScene = typeof cadScene !== "undefined" ? cadScene : null;
      let expectedLiveScene = initialScene;
      const dxfPath = revState.dxfPath || initialScene?.dxf_path;
      let expectedSha256 = revState.sha256 || initialScene?.sha256 || null;
      const taskId = (!dxfPath && (revState.taskId || lastTaskData?.task_id)) ? (revState.taskId || lastTaskData?.task_id) : null;
      if (!dxfPath && !taskId) {
        setAlert("请先在画布加载或生成目标 DXF / DWG 原图，再上传审图红线批注 PDF 执行自动配准销项。", "warn");
        return null;
      }
      const reqToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken("redline-closeout") : 0;
      const isStaleCloseoutContext = () => {
        if (typeof isStudioReqCurrent === "function" && !isStudioReqCurrent("redline-closeout", reqToken)) return true;
        if (expectedLiveScene && typeof cadScene !== "undefined" && cadScene !== expectedLiveScene) return true;
        const curPath = revState?.dxfPath || (typeof cadScene !== "undefined" ? cadScene?.dxf_path : null) || null;
        if (dxfPath && expectedLiveScene === initialScene && curPath !== dxfPath) return true;
        const curSha = revState?.sha256 || (typeof cadScene !== "undefined" ? cadScene?.sha256 : null) || null;
        if (expectedSha256 && curSha && curSha !== expectedSha256) return true;
        return false;
      };
      setAlert(`🔴 正在配准审图红线 PDF「${pdfName}」坐标、自动执行改图并排版审查意见销项回复单 PDF...`);
      const reqBody = JSON.stringify({
        dxf_path: dxfPath || null,
        task_id: taskId,
        artifact_name: revState.artifactName || "drawing.dxf",
        redline_pdf_path: pdfPath,
        auto_execute: true
      });
      const canUseSse = (opts?.stream === true) || (opts?.stream !== false && typeof TextDecoder === "function" && typeof ReadableStream === "function");
      const endpoint = canUseSse ? "/api/v1/tasks/redline-closeout/stream" : "/api/v1/tasks/redline-closeout";
      const r = await fetch(endpoint, {
        method: "POST", headers: authHeaders(),
        body: reqBody
      });
      if (isStaleCloseoutContext()) return null;
      let d = null;
      const isEventStream = String(r.headers?.get?.("content-type") || "").includes("text/event-stream") && typeof r.body?.getReader === "function";
      if (r.ok && isEventStream) {
        const reader = r.body.getReader();
        const decoder = new TextDecoder();
        let sseBuf = "";
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          if (isStaleCloseoutContext()) { try { await reader.cancel(); } catch (_) {} return null; }
          sseBuf += decoder.decode(value, { stream: true });
          let sepIdx;
          while ((sepIdx = sseBuf.indexOf("\n\n")) !== -1) {
            const rawBlock = sseBuf.slice(0, sepIdx);
            sseBuf = sseBuf.slice(sepIdx + 2);
            let evType = "message", evData = "";
            for (const ln of rawBlock.split("\n")) {
              if (ln.startsWith("event:")) evType = ln.slice(6).trim();
              else if (ln.startsWith("data:")) evData += ln.slice(5).trim();
            }
            if (!evData) continue;
            let parsed = null;
            try { parsed = JSON.parse(evData); } catch (_) { continue; }
            if (evType === "scene_patch" && parsed?.schema === "cad-scene-patch/v1" && typeof applyScenePatch2D === "function" && cadScene) {
              try {
                const patched = applyScenePatch2D(parsed, cadScene);
                cadScene = patched;
                expectedLiveScene = patched;
                expectedSha256 = revState?.sha256 || patched?.sha256 || null;
                if (typeof draw2DScene === "function") draw2DScene();
              } catch (_) {}
            } else if (evType === "result" && parsed?.payload) {
              d = parsed.payload;
            } else if (evType === "error") {
              setAlert(`红线 PDF 流式销项失败：${parsed?.error || JSON.stringify(parsed)}`, "error");
              return null;
            }
          }
        }
        if (!d) return null;
      } else {
        d = await readJsonSafe(r);
        if (isStaleCloseoutContext()) return null;
        if (!r.ok) { setAlert(`红线 PDF 自动销项失败：${apiErrorText(d, r.status)}`, "error"); return null; }
      }
      d._preserveRedlineCloseout = true;
      redlineCloseoutItems2D = normalizeRedlineCloseoutItems2D(d);
      if (typeof redlineCloseoutMetaTotal2D !== "undefined") {
        redlineCloseoutMetaTotal2D = d.markup_count ?? d.extracted_count ?? redlineCloseoutItems2D.length;
      }
      activeRedlineCardId2D = redlineCloseoutItems2D[0]?.id || null;
      activeRedlineBox2D = redlineCloseoutItems2D[0]?.padded_box || null;
      const revDxf = d.revised_dxf || d.revised_dxf_path;
      if (d.scene && d.inventory && revDxf) {
        selectRevisedDrawing2D({ ...d, output_path: revDxf }, "红线PDF销项");
        if (d.vector_diff) {
          currentVectorDiff2D = d.vector_diff;
          vectorDiffActive2D = true;
          const vBtn = document.getElementById("btnVectorDiff2D");
          if (vBtn) { vBtn.style.display = "inline-block"; vBtn.classList.add("active"); }
        }
        if (Array.isArray(d.artifacts)) renderArtifactBar2D(d.artifacts, revState.sha256);
        renderLayerPanel();
        draw2DScene();
      } else {
        await displayTaskResult(d);
      }
      if (!document.getElementById("redlineCloseoutBox") && activeTab !== "revise" && typeof switchTab === "function") {
        switchTab("revise");
      }
      renderRedlineCloseoutCardsStudio({
        total: d.markup_count ?? d.extracted_count ?? redlineCloseoutItems2D.length
      });
      if (typeof syncActiveVersionRedlineSnapshot2D === "function") syncActiveVersionRedlineSnapshot2D();
      setAlert(`✅ 已完成红线 PDF「${pdfName}」自动改图与逐条销项，侧栏点击 [RL-01] 卡片可定位与单独重跑！`, "ok");
      return d;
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
        apiKeyEl.addEventListener("change", () => {
          studioWritePref("apiKey", apiKeyEl.value.trim(), true);
          if (document.getElementById("revDwgStatusRow")) refreshDwgStatus();
        });
        apiKeyEl.addEventListener("input", () => {
          studioWritePref("apiKey", apiKeyEl.value.trim(), true);
          ++dwgProbe.serial;
          setDwgStatus("idle");
        });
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
          else if (el.dataset.preset === "bridge220") applySldPreset("220kV/110kV 终端变电站内桥主接线图", "220kV", "内桥接线", 2, 2, "110kV", "单母分段", 4, 2);
          else if (el.dataset.preset === "breaker500") applySldPreset("500kV/220kV 枢纽变电站 3/2断路器主接线图", "500kV", "3/2断路器接线", 2, 2, "220kV", "双母线", 4, 2);
          else applySldPreset("110kV/35kV 变电站电气主接线图", "110kV", "双母线", 2, 2, "35kV", "单母分段", 4, 2);
        }
        else if (action === "run-iso-fit") runIsoFitStudio();
        else if (action === "run-stackup-demo") runStackupDemoStudio();
        else if (action === "run-dfm-audit") runDfmAuditStudio();
        else if (action === "create-cad-pack") createEnterprisePackStudio();
        else if (action === "apply-cad-pack") applyEnterprisePackStudio();
        else if (action === "run-feature-graph") runFeatureGraphStudio();
        else if (action === "teach-preference") teachPreferenceStudio();
        else if (action === "list-preferences") listPreferencesStudio();
        else if (action === "run-elec-sc") runElecShortCircuitStudio();
        else if (action === "gen-elec-secondary") genElecSecondaryDxfStudio();
        else if (action === "run-bridge-advanced") runBridgeAdvancedCalcStudio();
        else if (action === "export-bridge-thesis") exportBridgeThesisDocxStudio();
        else if (action === "gen-hvac-sheet") genHvacSheetStudio();
        else if (action === "reconstruct-tianzheng") reconstructTianzhengStudio();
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
        else if (action === "inspect-catia-product") inspectCatiaProduct();
        else if (action === "clear-companion-step") document.getElementById("ext3dCompanion").value = "";
        else if (action === "run-boolean-step") runStepBooleanStudio();
        else if (action === "check-dwg") refreshDwgStatus();
        else if (action === "retry-dwg") retryDwgUpload();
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
        else if (action === "confirm-dry-run") { if (typeof confirmDryRunPreview2D === "function") confirmDryRunPreview2D(); }
        else if (action === "cancel-dry-run") { if (typeof dismissDryRunPreview2D === "function") dismissDryRunPreview2D(false); }
        else if (action === "switch-layout-tab") { if (typeof switchLayout2D === "function") switchLayout2D(el.dataset.layout || "Model"); }
        else if (action === "isolate-layer") { if (typeof isolateSelectedLayers2D === "function") isolateSelectedLayers2D(); }
        else if (action === "unisolate-layer") { if (typeof unisolateLayers2D === "function") unisolateLayers2D(); }
        else if (action === "close-command-palette") { if (typeof closeCommandPalette2D === "function") closeCommandPalette2D(); }
        else if (action === "exec-palette-cmd") { if (typeof executeCommandPaletteItem2D === "function") executeCommandPaletteItem2D(Number(el.dataset.cmdIdx)); }
        else if (action === "rerun-redline-item") {
          ev.stopPropagation();
          rerunSingleRedlineItemStudio(Number(el.dataset.rlIdx));
        }
        else if (action === "focus-redline-item") {
          const rawTag = String(ev.target?.tagName || "").toUpperCase();
          if (rawTag === "INPUT" || rawTag === "TEXTAREA" || rawTag === "SELECT") return;
          focusRedlineCloseoutItemStudio(Number(el.dataset.rlIdx));
        }
      });
      document.addEventListener("input", ev => {
        if (ev.target?.closest?.("#revOpFields") && typeof invalidateDryRunIfMutated2D === "function") {
          invalidateDryRunIfMutated2D("改图表单参数已修改");
        }
        const el = ev.target?.closest?.("[data-input]");
        if (!el) return;
        const kind = el.dataset.input;
        if (kind === "env-cap-input" && typeof onEnvCapInput2D === "function") onEnvCapInput2D();
        else if (kind === "env-title-input" && typeof onEnvTitleInput2D === "function") onEnvTitleInput2D();
        else if (kind === "rl-supp-input") {
          const idx = Number(el.dataset.rlIdx);
          if (Array.isArray(redlineCloseoutItems2D) && redlineCloseoutItems2D[idx]) {
            redlineCloseoutItems2D[idx].draft_supp_text = el.value || "";
          }
        }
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
        if ((ev.target?.id === "revOpKind" || ev.target?.closest?.("#revOpFields")) && typeof invalidateDryRunIfMutated2D === "function") {
          invalidateDryRunIfMutated2D("改图动作或参数已变更");
        }
        const el = ev.target?.closest?.("[data-change]");
        if (!el) return;
        const kind = el.dataset.change;
        if (kind === "sync-m2d-form") syncM2DFormVisibility();
        else if (kind === "sync-m3d-fields") syncM3DFields();
        else if (kind === "sync-projection") syncProjectionFields();
        else if (kind === "sync-asm-presets") syncAsmFamilyPresets();
        else if (kind === "render-entity-list") { revEntityLimit2D = 120; renderEntityList(); }
        else if (kind === "render-rev-op-params") renderRevOpParams();
        else if (kind === "sync-env-fields") syncEnvModeFields();
      });
    }

    async function initStudio() {
      bindStudioDelegatedEvents();
      document.getElementById("btnProbeDrivers").onclick = probeStudioDrivers;
      loadBuiltinStandardsStudio();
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
      const savedPlotLwt = studioReadPref("plotPreviewLwt", null);
      if (typeof savedPlotLwt === "boolean") {
        plotPreviewMode2D = savedPlotLwt;
        const plotBtn = document.getElementById("btnPlotPreview2D");
        if (plotBtn) {
          plotBtn.classList.toggle("active", plotPreviewMode2D);
          plotBtn.setAttribute?.("aria-pressed", String(plotPreviewMode2D));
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
      await refreshJobsDrawer2D(true);
    }
    initStudio();
