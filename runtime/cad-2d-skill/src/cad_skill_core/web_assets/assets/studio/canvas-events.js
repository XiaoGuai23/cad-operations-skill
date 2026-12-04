    const cv2d = document.getElementById("canvas2d");
    installDimensionDrag(cv2d, () => Boolean(measure2D.mode));
    // Space = temporary pan. Swallow the key outside text fields so a focused toolbar button
    // (e.g. Undo) is not re-activated when Space is released, and never leave it stuck on blur.
    const isTextEntryTarget2D = t => !!t && (/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName || "") || t.isContentEditable);
    window.addEventListener("keydown", e => {
      if (e.code !== "Space" || isTextEntryTarget2D(e.target)) return;
      spaceHeld2D = true;
      e.preventDefault();
    });
    window.addEventListener("keyup", e => {
      if (e.code !== "Space") return;
      spaceHeld2D = false;
      if (!isTextEntryTarget2D(e.target)) e.preventDefault();
    });
    window.addEventListener("blur", () => { spaceHeld2D = false; isPanning2D = false; });

    const measureCamera2D = () => ({panX:camPanX, panY:camPanY, scale:camScale});
    function syncMeasureUI2D() {
      const mode = measure2D.mode;
      const overlay = document.getElementById("measureOverlay2D");
      const readout = document.getElementById("measureReadout2D");
      overlay.style.display = mode ? "block" : "none";
      readout.style.display = mode ? "" : "none";
      document.getElementById("coordReadout").style.display = mode ? "none" : "";
      for (const [id, name] of [["btnDistance2D","distance"], ["btnAngle2D","angle"]]) {
        const button = document.getElementById(id);
        button.classList.toggle("active", name === mode);
        button.setAttribute?.("aria-pressed", String(name === mode));
      }
      document.getElementById("btnMarquee2D").classList.toggle("active", !mode && marqueeMode2D);
      cv2d.style.cursor = mode ? "crosshair" : "";
      if (mode) paintMeasure2D();
    }
    function paintMeasure2D() {
      document.getElementById("measureReadout2D").textContent = measure2D.readout();
      measure2D.paint(document.getElementById("measureOverlay2D"), measureCamera2D());
    }
    function setMeasureMode2D(mode) {
      if (mode && (!cadScene || !cv2d.clientWidth)) return;
      measure2D.start(mode, mode ? cadScene : null);
      syncMeasureUI2D();
    }
    for (const [id, mode] of [["btnDistance2D","distance"], ["btnAngle2D","angle"]]) {
      document.getElementById(id).onclick = () => setMeasureMode2D(measure2D.mode === mode ? null : mode);
    }
    window.addEventListener("keydown", e => {
      if (e.key === "Escape" && measure2D.mode) setMeasureMode2D(null);
    });

    cv2d.addEventListener("wheel", e => {
      e.preventDefault();
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const wx = (mx - camPanX) / camScale;
      const wy = (camPanY - my) / camScale;
      // Proportional zoom: a mouse notch (~100px) is ~16%, while trackpad / pinch events
      // (many small deltas) zoom smoothly instead of jumping 16% per event.
      const dy = e.deltaMode === 1 ? e.deltaY * 16 : (e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY);
      const factor = Math.exp(-Math.max(-300, Math.min(300, dy)) * (e.ctrlKey ? 0.01 : 0.0015));
      camScale = clampCamScale2D(camScale * factor);
      camPanX = mx - wx * camScale;
      camPanY = my + wy * camScale;
      requestDraw2D();
    }, { passive: false });
    // Right / middle drag pans; don't pop the browser context menu over the drawing.
    cv2d.addEventListener("contextmenu", e => e.preventDefault());

    cv2d.addEventListener("mousedown", e => {
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      if (measure2D.mode && e.button === 0 && !spaceHeld2D) {
        measure2D.pick(mx, my, measureCamera2D(), { free: e.shiftKey });
        paintMeasure2D();
        return;
      }
      if (holeScope && e.button === 0 && !spaceHeld2D) {
        const wx = (mx - camPanX) / camScale, wy = (camPanY - my) / camScale;
        const hit = holeScope.holes.find(p => Math.hypot(wx-p.d[0], wy-p.d[1]) <= Math.max(p.d[2], holeScope.diameter/2) + 4/camScale);
        if (hit) {
          if (holeScope.selected.has(hit.h)) holeScope.selected.delete(hit.h);
          else holeScope.selected.add(hit.h);
          syncScopeSelection();
        }
        return;
      }
      if (e.button === 0 && !spaceHeld2D) {
        const hitPin = findClickedPinIndex2D(mx, my);
        if (hitPin >= 0) {
          reopenSavedPin2D(hitPin);
          return;
        }
      }
      if (procTimer && procOverlayActive() && e.button === 0 && !spaceHeld2D) procStopTimer();
      const wantMarquee = (marqueeMode2D || e.shiftKey) && !spaceHeld2D && e.button === 0 && cadScene;
      if (!wantMarquee) {
        isPanning2D = true;
        panStartX = e.clientX - camPanX;
        panStartY = e.clientY - camPanY;
        return;
      }
      editingPinIndex2D = null;
      isSelectingBox2D = true;
      document.getElementById("promptPill2D").style.display = "none";
      selStartScreen2D = [mx, my];
      const wx = (mx - camPanX) / camScale, wy = (camPanY - my) / camScale;
      activeMarquee2D = { wx0: wx, wy0: wy, wx1: wx, wy1: wy, handles: [] };
      draw2DScene();
    });

    window.addEventListener("mouseup", (ev) => {
      isPanning2D = false;
      drag3D = false;
      if (isSelectingBox2D) {
        isSelectingBox2D = false;
        if (activeMarquee2D) {
          const sx0 = camPanX + activeMarquee2D.wx0 * camScale, sy1 = camPanY - activeMarquee2D.wy0 * camScale;
          const sx1 = camPanX + activeMarquee2D.wx1 * camScale, sy0 = camPanY - activeMarquee2D.wy1 * camScale;
          if (Math.abs(sx1 - sx0) < 9 && Math.abs(sy1 - sy0) < 9) {
            // Single-click entity point-selection mode!
            const rect = cv2d.getBoundingClientRect();
            const mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
            const hitLeg = findClickedLegacyPin2D(mx, my);
            if (hitLeg >= 0) {
              const iss = legacyAuditIssues2D[hitLeg];
              highlightedHandleSet = new Set(iss.handles || []);
              closePromptPill2D();
              setAlert(`🩺 [${iss.issue_id} · ${iss.code}] ${iss.message_zh}\n💡 建议：${iss.suggestion_zh || "请核查高亮图元"}`, iss.severity === "error" ? "error" : "warn");
              draw2DScene();
              return;
            }
            const wx = (mx - camPanX) / camScale, wy = (camPanY - my) / camScale;
            const clickedHandle = hitTestPoint2D(wx, wy, 7.5 / camScale);
            if (clickedHandle) {
              const prevHandles = (ev.ctrlKey || ev.altKey || ev.metaKey) && highlightedHandleSet ? Array.from(highlightedHandleSet) : [];
              const nextSet = new Set(prevHandles);
              if (nextSet.has(clickedHandle) && prevHandles.length > 1) nextSet.delete(clickedHandle);
              else nextSet.add(clickedHandle);
              const picked = Array.from(nextSet);
              const hb = computeHandlesBounds2D(picked, { x: wx, y: wy }) || { wx0: wx - 5, wy0: wy - 5, wx1: wx + 5, wy1: wy + 5 };
              activeMarquee2D = { ...hb, handles: picked };
              highlightedHandleSet = new Set(picked);
              syncCanvasSelectionToReviseSidebar2D(picked);
              draw2DScene();
              openPromptPill2D();
              const meta = cadScene.entities_meta?.[clickedHandle];
              if (meta) {
                document.getElementById("pillInput2D").placeholder = `已点选 #${picked.join(",#")} (${meta.desc})：如 改成Ø18 / 倒角C5 / 倒圆角R6`;
              }
            } else {
              highlightedHandleSet = null;
              syncCanvasSelectionToReviseSidebar2D([]);
              closePromptPill2D();
            }
          } else {
            activeMarquee2D.handles = hitTestMarquee2D(activeMarquee2D.wx0, activeMarquee2D.wy0, activeMarquee2D.wx1, activeMarquee2D.wy1);
            highlightedHandleSet = new Set(activeMarquee2D.handles);
            syncCanvasSelectionToReviseSidebar2D(activeMarquee2D.handles);
            draw2DScene();
            openPromptPill2D();
            if (!activeMarquee2D.handles.length) {
              document.getElementById("pillInput2D").placeholder = "框内无完整图元（请拉大虚线框完整包住目标，或单击点选单根长线）";
            }
          }
        }
      }
    });

    cv2d.addEventListener("mousemove", e => {
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const wx = (mx - camPanX) / camScale, wy = (camPanY - my) / camScale;
      if (measure2D.mode && !isPanning2D) {
        measure2D.hover = measure2D.nearest(mx, my, measureCamera2D(), { free: e.shiftKey });
        paintMeasure2D();
        return;
      }
      const hoverPin = !isPanning2D && !isSelectingBox2D ? findClickedPinIndex2D(mx, my) : -1;
      const hoverLeg = (!isPanning2D && !isSelectingBox2D && hoverPin < 0) ? findClickedLegacyPin2D(mx, my) : -1;
      const nextHoverH = (!isPanning2D && !isSelectingBox2D && hoverPin < 0 && hoverLeg < 0)
        ? hitTestPoint2D(wx, wy, 7.0 / camScale)
        : null;
      if (nextHoverH !== hoverHandle2D) {
        hoverHandle2D = nextHoverH;
        if (!isPanning2D && !isSelectingBox2D) requestDraw2D();
      }
      cv2d.style.cursor = (hoverPin >= 0 || hoverLeg >= 0 || hoverHandle2D) ? "pointer" : "";
      if (hoverPin >= 0) {
        document.getElementById("coordReadout").textContent = `点击批注角标 #${savedRegionPins2D[hoverPin].idx} 可二次修改指令或删除批注`;
      } else if (hoverLeg >= 0) {
        const iss = legacyAuditIssues2D[hoverLeg];
        document.getElementById("coordReadout").textContent = `⚠️ [${iss.code}] ${iss.message_zh}`;
      } else if (hoverHandle2D && cadScene?.entities_meta?.[hoverHandle2D]) {
        const meta = cadScene.entities_meta[hoverHandle2D];
        document.getElementById("coordReadout").textContent = `🎯 命中 #${hoverHandle2D} · ${meta.desc} [${meta.l}]  |  单击点选该图元（按住 Ctrl 可多选相邻边执行倒角/圆角）`;
      } else {
        document.getElementById("coordReadout").textContent = `光标坐标 X: ${wx.toFixed(2)}, Y: ${wy.toFixed(2)} ${StudioMeasurement.unit(cadScene?.units)}  |  左键框选仅识别框内完整图元 · 单击精准点选 · Space/右键拖拽平移`;
      }
      if (isPanning2D) {
        camPanX = e.clientX - panStartX;
        camPanY = e.clientY - panStartY;
        requestDraw2D();
        return;
      }
      if (isSelectingBox2D && selStartScreen2D) {
        const wStartX = (selStartScreen2D[0] - camPanX) / camScale;
        const wStartY = (camPanY - selStartScreen2D[1]) / camScale;
        const bx0 = Math.min(wStartX, wx), by0 = Math.min(wStartY, wy);
        const bx1 = Math.max(wStartX, wx), by1 = Math.max(wStartY, wy);
        const liveHits = hitTestMarquee2D(bx0, by0, bx1, by1);
        activeMarquee2D = {
          wx0: bx0,
          wy0: by0,
          wx1: bx1,
          wy1: by1,
          handles: liveHits
        };
        highlightedHandleSet = new Set(liveHits);
        document.getElementById("coordReadout").textContent = `🟦 框选预览：已完整框住 ${liveHits.length} 个图元（框外大面积填充与穿透长线自动排除）`;
        requestDraw2D();
      }
    });
    cv2d.addEventListener("mouseleave", () => {
      if (!measure2D.mode) return;
      measure2D.hover = null;
      paintMeasure2D();
    });
    cv2d.addEventListener("dblclick", () => { if (!measure2D.mode) fit2DCamera(); });
    const clearCanvasBtnEl = document.getElementById("btnClearCanvas2D");
    if (clearCanvasBtnEl) {
      clearCanvasBtnEl.addEventListener("mousedown", ev => ev.stopPropagation());
      clearCanvasBtnEl.addEventListener("mouseup", ev => ev.stopPropagation());
      clearCanvasBtnEl.onclick = clearCurrentDrawingStudio;
    }

    document.getElementById("btnMarquee2D").onclick = e => {
      if (measure2D.mode) {
        setMeasureMode2D(null);
        marqueeMode2D = true;
      } else {
        marqueeMode2D = !marqueeMode2D;
      }
      e.currentTarget.classList.toggle("active", marqueeMode2D);
      e.currentTarget?.setAttribute?.("aria-pressed", String(marqueeMode2D));
      cv2d.classList.toggle("marquee-mode", marqueeMode2D);
    };
    document.getElementById("btnFit2D").onclick = fit2DCamera;
    document.getElementById("btnTheme2D").onclick = e => {
      darkCadTheme = !darkCadTheme;
      e.currentTarget.textContent = darkCadTheme ? "🌙 黑底彩线" : "☀️ 白纸蓝图";
      renderLayerPanel();
      draw2DScene();
    };
    document.getElementById("btnGrid2D").onclick = e => {
      showCadGrid = !showCadGrid;
      e.currentTarget.classList.toggle("active", showCadGrid);
      e.currentTarget?.setAttribute?.("aria-pressed", String(showCadGrid));
      draw2DScene();
    };
    document.getElementById("btnToggleLayers").onclick = () => {
      const p = document.getElementById("layerPanel");
      p.style.display = p.style.display === "none" ? "block" : "none";
      document.getElementById("btnToggleLayers")?.setAttribute?.("aria-pressed", String(p.style.display === "block"));
      renderLayerPanel();
    };
    // Undo only moves the cursor; the feedback ledger is told "undone" when the branch is discarded
    // (see flushDiscardedVersionFeedback2D), so undo → redo keeps the edit recorded as accepted.
    document.getElementById("btnUndo2D").onclick = () => {
      if (versionCursor2D > 0) applyVersionNode2D(versionCursor2D - 1);
    };
    document.getElementById("btnRedo2D").onclick = () => {
      if (versionCursor2D < versionStack2D.length - 1) applyVersionNode2D(versionCursor2D + 1);
    };
    // Ctrl/⌘+Z undo, Ctrl/⌘+Shift+Z or Ctrl+Y redo (ignored while typing).
    window.addEventListener("keydown", e => {
      if (!(e.ctrlKey || e.metaKey) || e.altKey || isTextEntryTarget2D(e.target)) return;
      const k = String(e.key || "").toLowerCase();
      if (k === "z" && !e.shiftKey) { e.preventDefault(); document.getElementById("btnUndo2D").click(); }
      else if ((k === "z" && e.shiftKey) || k === "y") { e.preventDefault(); document.getElementById("btnRedo2D").click(); }
    });
    document.getElementById("btnVectorDiff2D").onclick = () => {
      if (!currentVectorDiff2D) return;
      vectorDiffActive2D = !vectorDiffActive2D;
      syncVersionButtons2D();
      draw2DScene();
    };
    document.getElementById("btnLegacyAudit2D").onclick = async () => {
      let dxfPath = revState.dxfPath || cadScene?.dxf_path || null;
      let taskId = null, artName = "drawing.dxf";
      if (!dxfPath && lastTaskData?.task_id) {
        const dxfArt = (lastTaskData.artifacts || []).find(a => String(a.name || "").toLowerCase().endsWith(".dxf") && a.name !== "model3d.dxf");
        if (dxfArt) { taskId = lastTaskData.task_id; artName = dxfArt.name; }
      }
      if (!dxfPath && !taskId) { setAlert("请先生成或上传一份 2D DXF 图纸再执行存量体检", "warn"); return; }
      setAlert("正在执行独立存量图纸健康度与防篡改体检...");
      const r = await fetch("/api/v1/tasks/legacy-audit", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ dxf_path: dxfPath, task_id: dxfPath ? null : taskId, artifact_name: artName })
      });
      const rep = await r.json();
      if (!r.ok) { setAlert(rep.error || rep.detail || JSON.stringify(rep), "error"); return; }
      legacyAuditIssues2D = rep.issues || [];
      const cleanable = (rep.summary?.degenerate_count || 0) + (rep.summary?.duplicate_count || 0) + (rep.summary?.topology_gap_count || 0);
      document.getElementById("btnLegacyClean2D").style.display = cleanable > 0 ? "inline-block" : "none";
      draw2DScene();
      if (!legacyAuditIssues2D.length) {
        setAlert(`✅ 存量体检通过：健康分 ${rep.health_score}/100 (${rep.grade}级)，未发现篡改尺寸、断口微缝或重线！`, "ok");
      } else {
        const topLines = legacyAuditIssues2D.slice(0, 4).map(x => `• [${x.code}] ${x.message_zh}`).join("\n");
        setAlert(`🩺 存量体检报告：健康分 ${rep.health_score}/100 (${rep.grade}级) · 检出错误 ${rep.summary.errors} 项 / 警告 ${rep.summary.warnings} 项（已在画布标出 !1..!${legacyAuditIssues2D.length} 定位角标）：\n${topLines}`, rep.summary.errors > 0 ? "error" : "warn");
      }
    };
    document.getElementById("btnLegacyClean2D").onclick = async () => {
      let dxfPath = revState.dxfPath || cadScene?.dxf_path || null;
      if (!dxfPath) return;
      setAlert("正在自动清理退化图元、重叠图元并吸附闭合轮廓微缝...");
      const sourceScene = cadScene;
      const r = await fetch("/api/v1/tasks/legacy-audit", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ dxf_path: dxfPath, auto_clean: true })
      });
      const res = await readJsonSafe(r);
      if (!r.ok) { setAlert(apiErrorText(res, r.status), "error"); return; }
      if (cadScene !== sourceScene) {
        setAlert("自动清洗已完成，但你已切换到其他图纸，结果未载入当前画布。", "warn");
        return;
      }
      if (res.scene) {
        cadScene = res.scene;
        // Replace (not mutate) revState so stale-request guards comparing revState identity keep working,
        // and drop the pre-clean entity inventory that may list deleted handles.
        revState = {
          ...revState,
          dxfPath: res.output_path,
          sha256: res.after_sha256,
          entities: res.inventory?.entities || [],
          selectedEntity: null
        };
        legacyAuditIssues2D = res.after_audit?.issues || [];
        document.getElementById("btnLegacyClean2D").style.display = "none";
        pushVersionNode2D(res.output_path, res.scene, res.vector_diff || null, "清洗");
        renderLayerPanel();
        draw2DScene();
        setAlert(`🧹 自动清洗完成：健康分 ${res.before_health_score} → ${res.after_health_score} (${res.after_grade}级) · 移除退化 ${(res.removed_degenerate_handles || []).length} 项 / 重线 ${(res.removed_duplicate_handles || []).length} 项 / 闭合微缝 ${(res.snapped_gap_handles || []).length} 处！`, "ok");
      }
    };

