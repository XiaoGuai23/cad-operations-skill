    const cv2d = document.getElementById("canvas2d");
    installDimensionDrag(cv2d, () => Boolean(measure2D.mode || gripEditMode2D));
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
    window.addEventListener("blur", () => {
      spaceHeld2D = false;
      isPanning2D = false;
      if (activeGripDrag2D) { activeGripDrag2D = null; requestDraw2D(); }
    });

    const measureCamera2D = () => ({panX:camPanX, panY:camPanY, scale:camScale});
    function syncMeasureUI2D() {
      const mode = measure2D.mode;
      const overlay = document.getElementById("measureOverlay2D");
      const readout = document.getElementById("measureReadout2D");
      const copyBtn = document.getElementById("btnCopyMeasure2D");
      overlay.style.display = mode ? "block" : "none";
      readout.style.display = mode ? "" : "none";
      if (copyBtn) copyBtn.style.display = (mode && measure2D.complete) ? "inline-block" : "none";
      document.getElementById("coordReadout").style.display = mode ? "none" : "";
      for (const [id, name] of [["btnDistance2D","distance"], ["btnAngle2D","angle"]]) {
        const button = document.getElementById(id);
        button.classList.toggle("active", name === mode);
        button.setAttribute?.("aria-pressed", String(name === mode));
      }
      document.getElementById("btnMarquee2D").classList.toggle("active", !mode && !gripEditMode2D && marqueeMode2D);
      cv2d.style.cursor = mode ? "crosshair" : (gripEditMode2D ? "grab" : "");
      if (mode) paintMeasure2D();
    }
    function paintMeasure2D() {
      document.getElementById("measureReadout2D").textContent = measure2D.readout();
      const copyBtn = document.getElementById("btnCopyMeasure2D");
      if (copyBtn) copyBtn.style.display = (measure2D.mode && measure2D.complete) ? "inline-block" : "none";
      measure2D.paint(document.getElementById("measureOverlay2D"), measureCamera2D());
    }
    function setMeasureMode2D(mode) {
      if (mode && (!cadScene || !cv2d.clientWidth)) return;
      if (mode && gripEditMode2D) setGripEditMode2D(false);
      measure2D.start(mode, mode ? cadScene : null);
      syncMeasureUI2D();
    }
    for (const [id, mode] of [["btnDistance2D","distance"], ["btnAngle2D","angle"]]) {
      document.getElementById(id).onclick = () => setMeasureMode2D(measure2D.mode === mode ? null : mode);
    }
    const copyMeasureBtn2D = document.getElementById("btnCopyMeasure2D");
    if (copyMeasureBtn2D) {
      copyMeasureBtn2D.onclick = async () => {
        const txt = measure2D.copyText?.() || "";
        if (!txt) return;
        try {
          await navigator.clipboard?.writeText?.(txt);
          setAlert(`📋 已复制测量结果：${txt}`, "ok");
        } catch (_) {
          setAlert(`测量结果：${txt}`, "ok");
        }
      };
    }

    // ---- Generic Annotation Grip Dragging (`DIMENSION`, `LEADER`, `TEXT`, `MTEXT` via `/api/v1/tasks/grip-edit`) ----
    let gripSaving2D = false;
    function setGripEditMode2D(enabled) {
      const want = Boolean(enabled);
      if (want && (!cadScene || (cadScene.active_layout && cadScene.active_layout !== "Model"))) {
        setAlert("夹点微调仅适用于模型空间 (Model) 图纸，请先加载或切回 Model 布局。", "warn");
        return;
      }
      if (want && measure2D.mode) setMeasureMode2D(null);
      gripEditMode2D = want;
      activeGripDrag2D = null;
      const btn = document.getElementById("btnGripEdit2D");
      if (btn) {
        btn.classList.toggle("active", want);
        btn.setAttribute?.("aria-pressed", String(want));
      }
      const mqBtn = document.getElementById("btnMarquee2D");
      if (mqBtn) mqBtn.classList.toggle("active", !want && !measure2D.mode && marqueeMode2D);
      cv2d.style.cursor = want ? "grab" : "";
      if (want) {
        closePromptPill2D();
        setAlert("✋ 夹点微调模式已开启：拖动青色夹点平滑移动标注、引线或文字（红框提示碰撞，松手自动保存且不改变标称尺寸，Esc 退出）。", "ok");
      }
      draw2DScene();
    }
    const gripEditBtnEl = document.getElementById("btnGripEdit2D");
    if (gripEditBtnEl) gripEditBtnEl.onclick = () => setGripEditMode2D(!gripEditMode2D);

    async function commitGripDrag2D(drag) {
      const srcScene = drag.scene;
      if (!srcScene?.dxf_path || gripSaving2D) return;
      gripSaving2D = true;
      const reqToken = nextStudioReqToken("grip");
      setAlert(`正在保存 ${drag.kind} #${drag.handle} 夹点位置...`);
      try {
        const r = await fetch("/api/v1/tasks/grip-edit", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({
            dxf_path: srcScene.dxf_path,
            handle: drag.handle,
            target_xy: [Number(drag.curWx.toFixed(4)), Number(drag.curWy.toFixed(4))],
            expected_sha256: srcScene.sha256 || null,
          }),
        });
        const res = await readJsonSafe(r);
        if (!isStudioReqCurrent("grip", reqToken) || cadScene !== srcScene) return;
        if (!r.ok) {
          setAlert(`夹点微调失败：${apiErrorText(res, r.status)}`, "error");
          return;
        }
        if (res.output_path && res.scene) {
          selectRevisedDrawing2D(res, "夹点微调");
          syncActiveVersionExports2D();
          renderLayerPanel();
          draw2DScene();
          setAlert(`✅ ${res.summary_zh || `已更新 #${drag.handle} 夹点位置（可撤销或下载）。`}`, "ok");
        }
      } catch (err) {
        if (isStudioReqCurrent("grip", reqToken)) setAlert(`夹点微调失败：${apiErrorText(err)}`, "error");
      } finally {
        gripSaving2D = false;
      }
    }

    // ---- PaperSpace / ModelSpace Layout Switcher ----
    const selLayoutEl2D = document.getElementById("selLayout2D");
    if (selLayoutEl2D) {
      selLayoutEl2D.onchange = e => switchLayout2D(e.target.value);
    }

    // ---- Version History Badge Popover ----
    const verBadgeEl = document.getElementById("versionBadge2D");
    if (verBadgeEl) {
      verBadgeEl.onclick = () => toggleVersionHistoryPanel2D();
      verBadgeEl.addEventListener("keydown", e => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggleVersionHistoryPanel2D(); }
      });
    }

    // ---- Shortcuts Help Modal ----
    function toggleShortcutsModal2D(forceState) {
      const modal = document.getElementById("shortcutsModal2D");
      if (!modal) return;
      const open = typeof forceState === "boolean" ? forceState : modal.style.display !== "block";
      modal.style.display = open ? "block" : "none";
      document.getElementById("btnShortcutsHelp")?.setAttribute?.("aria-pressed", String(open));
      if (open) {
        const items = [
          ["F", "适应窗口 (Fit View)"],
          ["P", "线宽 / 黑白打印预检 (LWT)"],
          ["G", "切换坐标网格"],
          ["L", "打开 / 关闭图层面板"],
          ["M / A", "OSNAP 测距 / 三点测角 (Shift 取自由点)"],
          ["H", "标注/引线/文字夹点微调模式"],
          ["左→右 / 右→左 拉框", "蓝实线 Window 全包含 / 绿虚线 Crossing 相交"],
          ["Shift + 点选/框选", "增减当前图元选集 (Add / Subtract)"],
          ["Space / 右键", "临时拖拽平移画布"],
          ["Alt + 拖动", "直接移动线性/对齐尺寸线"],
          ["Ctrl/⌘ + Z", "撤销上一版修改"],
          ["Ctrl/⌘ + Shift + Z", "重做下一版修改"],
          ["Enter / Esc (预演态)", "确认应用 Dry-Run 预演 / 取消预演"],
          ["Esc", "退出当前工具 / 关闭浮层"],
          ["?", "打开 / 关闭本快捷键速查"],
        ];
        modal.innerHTML = `
          <div class="popover-head">
            <strong style="color:var(--accent);">⌨ Studio 快捷键速查</strong>
            <button type="button" class="ghost" data-action="close-popover" data-target="shortcutsModal2D">✕</button>
          </div>
          ${items.map(([k, d]) => `<div class="popover-row"><span>${esc(d)}</span><span class="kbd">${esc(k)}</span></div>`).join("")}
        `;
      }
    }
    const shortcutsBtnEl = document.getElementById("btnShortcutsHelp");
    if (shortcutsBtnEl) shortcutsBtnEl.onclick = () => toggleShortcutsModal2D();

    window.addEventListener("keydown", e => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape") {
        if (typeof activeDryRunPreview2D !== "undefined" && activeDryRunPreview2D) {
          e.preventDefault();
          dismissDryRunPreview2D(false);
          return;
        }
        if (activeGripDrag2D) { activeGripDrag2D = null; draw2DScene(); return; }
        if (measure2D.mode) { setMeasureMode2D(null); return; }
        if (gripEditMode2D) { setGripEditMode2D(false); return; }
        for (const id of ["shortcutsModal2D", "versionHistoryPanel2D", "jobsPanel2D", "acceptancePanel2D"]) {
          const el = document.getElementById(id);
          if (el && el.style.display === "block") {
            el.style.display = "none";
            if (id === "shortcutsModal2D") document.getElementById("btnShortcutsHelp")?.setAttribute?.("aria-pressed", "false");
            if (id === "jobsPanel2D") document.getElementById("btnJobsDrawer")?.setAttribute?.("aria-pressed", "false");
            return;
          }
        }
        if (document.getElementById("promptPill2D")?.style?.display === "flex") closePromptPill2D();
        return;
      }
      if (e.key === "Enter" && typeof activeDryRunPreview2D !== "undefined" && activeDryRunPreview2D && !isTextEntryTarget2D(e.target)) {
        e.preventDefault();
        if (!e.repeat) confirmDryRunPreview2D();
        return;
      }
      if (isTextEntryTarget2D(e.target) || e.ctrlKey || e.metaKey || e.altKey) return;
      if (e.key === "?" || (e.shiftKey && e.key === "/")) { e.preventDefault(); toggleShortcutsModal2D(); return; }
      if (e.shiftKey) return;
      const k = String(e.key || "").toLowerCase();
      if (k === "f" && cadScene) { e.preventDefault(); fit2DCamera(); }
      else if (k === "p") { e.preventDefault(); setPlotPreviewMode2D(!plotPreviewMode2D); }
      else if (k === "g") { e.preventDefault(); document.getElementById("btnGrid2D")?.click(); }
      else if (k === "l") { e.preventDefault(); document.getElementById("btnToggleLayers")?.click(); }
      else if (k === "m" && cadScene) { e.preventDefault(); setMeasureMode2D(measure2D.mode === "distance" ? null : "distance"); }
      else if (k === "a" && cadScene) { e.preventDefault(); setMeasureMode2D(measure2D.mode === "angle" ? null : "angle"); }
      else if (k === "h" && cadScene) { e.preventDefault(); setGripEditMode2D(!gripEditMode2D); }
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

    // ---- Touch Gestures on 2D Canvas (1-finger pan, 2-finger pinch zoom & pan) ----
    let touchState2D = null;
    cv2d.addEventListener("touchstart", e => {
      if (!cadScene || !e.touches?.length) return;
      if (e.touches.length === 1) {
        const t = e.touches[0];
        touchState2D = { mode: "pan", x: t.clientX, y: t.clientY, panX: camPanX, panY: camPanY };
      } else if (e.touches.length >= 2) {
        e.preventDefault();
        const [a, b] = [e.touches[0], e.touches[1]];
        const rect = cv2d.getBoundingClientRect();
        const cx = (a.clientX + b.clientX) * 0.5 - rect.left;
        const cy = (a.clientY + b.clientY) * 0.5 - rect.top;
        touchState2D = {
          mode: "pinch",
          dist: Math.max(10, Math.hypot(b.clientX - a.clientX, b.clientY - a.clientY)),
          scale: camScale,
          wx: (cx - camPanX) / camScale,
          wy: (camPanY - cy) / camScale,
        };
      }
    }, { passive: false });
    cv2d.addEventListener("touchmove", e => {
      if (!touchState2D || !cadScene || !e.touches?.length) return;
      e.preventDefault();
      if (touchState2D.mode === "pan" && e.touches.length === 1) {
        const t = e.touches[0];
        camPanX = touchState2D.panX + (t.clientX - touchState2D.x);
        camPanY = touchState2D.panY + (t.clientY - touchState2D.y);
        requestDraw2D();
      } else if (e.touches.length >= 2) {
        const [a, b] = [e.touches[0], e.touches[1]];
        const rect = cv2d.getBoundingClientRect();
        const cx = (a.clientX + b.clientX) * 0.5 - rect.left;
        const cy = (a.clientY + b.clientY) * 0.5 - rect.top;
        const d = Math.max(10, Math.hypot(b.clientX - a.clientX, b.clientY - a.clientY));
        if (touchState2D.mode !== "pinch") {
          touchState2D = {
            mode: "pinch", dist: d, scale: camScale,
            wx: (cx - camPanX) / camScale, wy: (camPanY - cy) / camScale,
          };
        }
        camScale = clampCamScale2D(touchState2D.scale * (d / touchState2D.dist));
        camPanX = cx - touchState2D.wx * camScale;
        camPanY = cy + touchState2D.wy * camScale;
        requestDraw2D();
      }
    }, { passive: false });
    cv2d.addEventListener("touchend", e => {
      if (!e.touches?.length) touchState2D = null;
    });

    cv2d.addEventListener("mousedown", e => {
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      if (gripEditMode2D && e.button === 0 && !spaceHeld2D && cadScene && typeof StudioCadTools2D !== "undefined") {
        const hitGrip = StudioCadTools2D.findClickedGrip2D(currentGrips2D, mx, my, camPanX, camPanY, camScale);
        if (hitGrip) {
          activeGripDrag2D = {
            scene: cadScene,
            handle: hitGrip.handle,
            kind: hitGrip.kind,
            origWx: hitGrip.wx,
            origWy: hitGrip.wy,
            curWx: hitGrip.wx,
            curWy: hitGrip.wy,
            bounds: hitGrip.bounds,
            startX: e.clientX,
            startY: e.clientY,
          };
          cv2d.style.cursor = "grabbing";
          draw2DScene();
          return;
        }
      }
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
      if (e.button === 0 && !spaceHeld2D && !gripEditMode2D) {
        const hitPin = findClickedPinIndex2D(mx, my);
        if (hitPin >= 0) {
          reopenSavedPin2D(hitPin);
          return;
        }
      }
      if (procTimer && procOverlayActive() && e.button === 0 && !spaceHeld2D) procStopTimer();
      const wantMarquee = !gripEditMode2D && (marqueeMode2D || e.shiftKey) && !spaceHeld2D && e.button === 0 && cadScene;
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
      const shiftBase = (e.shiftKey && highlightedHandleSet && highlightedHandleSet.size)
        ? Array.from(highlightedHandleSet)
        : null;
      activeMarquee2D = {
        wx0: wx,
        wy0: wy,
        wx1: wx,
        wy1: wy,
        mode: "window",
        shiftBaseHandles: shiftBase,
        handles: shiftBase ? [...shiftBase] : []
      };
      draw2DScene();
    });

    window.addEventListener("mouseup", (ev) => {
      isPanning2D = false;
      drag3D = false;
      if (typeof pan3D !== "undefined") pan3D = false;
      if (activeGripDrag2D) {
        const finished = activeGripDrag2D;
        activeGripDrag2D = null;
        cv2d.style.cursor = gripEditMode2D ? "grab" : "";
        draw2DScene();
        if (Math.hypot(ev.clientX - finished.startX, ev.clientY - finished.startY) >= 3) {
          commitGripDrag2D(finished);
        }
        return;
      }
      if (isSelectingBox2D) {
        isSelectingBox2D = false;
        if (activeMarquee2D) {
          const sx0 = camPanX + activeMarquee2D.wx0 * camScale, sy1 = camPanY - activeMarquee2D.wy0 * camScale;
          const sx1 = camPanX + activeMarquee2D.wx1 * camScale, sy0 = camPanY - activeMarquee2D.wy1 * camScale;
          const shiftHeld = Boolean(ev.shiftKey || ev.ctrlKey || ev.altKey || ev.metaKey || activeMarquee2D.shiftBaseHandles);
          const baseHandles = shiftHeld
            ? (activeMarquee2D.shiftBaseHandles || (highlightedHandleSet ? Array.from(highlightedHandleSet) : []))
            : null;
          if (Math.abs(sx1 - sx0) < 9 && Math.abs(sy1 - sy0) < 9) {
            // Single-click entity point-selection mode (+ Shift/Ctrl add/remove)!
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
              const picked = baseHandles
                ? mergeShiftSelection2D(baseHandles, [clickedHandle])
                : [clickedHandle];
              if (!picked.length) {
                highlightedHandleSet = null;
                syncCanvasSelectionToReviseSidebar2D([]);
                closePromptPill2D();
                return;
              }
              const hb = computeHandlesBounds2D(picked, { x: wx, y: wy }) || { wx0: wx - 5, wy0: wy - 5, wx1: wx + 5, wy1: wy + 5 };
              activeMarquee2D = { ...hb, mode: "window", handles: picked };
              highlightedHandleSet = new Set(picked);
              syncCanvasSelectionToReviseSidebar2D(picked);
              draw2DScene();
              openPromptPill2D();
              const meta = cadScene.entities_meta?.[clickedHandle];
              if (meta) {
                document.getElementById("pillInput2D").placeholder = `已点选 #${picked.join(",#")} (${meta.desc})：如 改成Ø18 / 倒角C5 / 倒圆角R6`;
              }
            } else if (!shiftHeld) {
              highlightedHandleSet = null;
              syncCanvasSelectionToReviseSidebar2D([]);
              closePromptPill2D();
            } else if (baseHandles && baseHandles.length) {
              const hb = computeHandlesBounds2D(baseHandles) || { wx0: wx - 5, wy0: wy - 5, wx1: wx + 5, wy1: wy + 5 };
              activeMarquee2D = { ...hb, mode: "window", handles: [...baseHandles] };
              highlightedHandleSet = new Set(baseHandles);
              draw2DScene();
            }
          } else {
            const dragMode = activeMarquee2D.mode === "crossing" ? "crossing" : "window";
            const rawHits = hitTestMarquee2D(activeMarquee2D.wx0, activeMarquee2D.wy0, activeMarquee2D.wx1, activeMarquee2D.wy1, dragMode);
            const finalHandles = baseHandles ? mergeShiftSelection2D(baseHandles, rawHits) : rawHits;
            activeMarquee2D.handles = finalHandles;
            activeMarquee2D.shiftBaseHandles = null;
            if (!finalHandles.length && baseHandles && baseHandles.length) {
              highlightedHandleSet = null;
              syncCanvasSelectionToReviseSidebar2D([]);
              closePromptPill2D();
              return;
            }
            highlightedHandleSet = new Set(finalHandles);
            syncCanvasSelectionToReviseSidebar2D(finalHandles);
            draw2DScene();
            openPromptPill2D();
            if (!finalHandles.length) {
              document.getElementById("pillInput2D").placeholder = dragMode === "crossing"
                ? "绿虚线 Crossing 框未触碰任何图元（请拉框触碰或包住目标）"
                : "蓝实线 Window 框内无完整图元（可从右向左拉绿虚线 Crossing 相交选中，或单击点选）";
            }
          }
        }
      }
    });

    cv2d.addEventListener("mousemove", e => {
      const rect = cv2d.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const wx = (mx - camPanX) / camScale, wy = (camPanY - my) / camScale;
      if (activeGripDrag2D) {
        activeGripDrag2D.curWx = wx;
        activeGripDrag2D.curWy = wy;
        document.getElementById("coordReadout").textContent = `✋ 拖拽 ${activeGripDrag2D.kind} #${activeGripDrag2D.handle} → (${wx.toFixed(2)}, ${wy.toFixed(2)}) ${StudioMeasurement.unit(cadScene?.units)} · 松开保存，Esc 取消`;
        requestDraw2D();
        return;
      }
      if (measure2D.mode && !isPanning2D) {
        measure2D.hover = measure2D.nearest(mx, my, measureCamera2D(), { free: e.shiftKey });
        paintMeasure2D();
        return;
      }
      if (gripEditMode2D && !isPanning2D && typeof StudioCadTools2D !== "undefined") {
        const hg = StudioCadTools2D.findClickedGrip2D(currentGrips2D, mx, my, camPanX, camPanY, camScale);
        cv2d.style.cursor = hg ? "grab" : "";
        document.getElementById("coordReadout").textContent = hg
          ? `✋ 命中夹点 ${hg.kind} #${hg.handle} · 按住左键拖拽避让`
          : `✋ 夹点微调模式 (${currentGrips2D.length} 个标注/引线/文字夹点) · Esc 退出`;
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
        const dragMode = (mx < selStartScreen2D[0] - 0.5 || (Math.abs(mx - selStartScreen2D[0]) <= 0.5 && wx < wStartX))
          ? "crossing"
          : "window";
        const bx0 = Math.min(wStartX, wx), by0 = Math.min(wStartY, wy);
        const bx1 = Math.max(wStartX, wx), by1 = Math.max(wStartY, wy);
        const rawHits = hitTestMarquee2D(bx0, by0, bx1, by1, dragMode);
        const shiftBase = activeMarquee2D?.shiftBaseHandles || (e.shiftKey && highlightedHandleSet && !activeMarquee2D ? Array.from(highlightedHandleSet) : null);
        const liveHits = shiftBase ? mergeShiftSelection2D(shiftBase, rawHits) : rawHits;
        activeMarquee2D = {
          wx0: bx0,
          wy0: by0,
          wx1: bx1,
          wy1: by1,
          mode: dragMode,
          shiftBaseHandles: shiftBase,
          handles: liveHits
        };
        highlightedHandleSet = new Set(liveHits);
        document.getElementById("coordReadout").textContent = dragMode === "crossing"
          ? `🟩 Crossing 相交框选（右→左绿虚线）：已命中 ${liveHits.length} 个相交/框内图元${shiftBase ? " (Shift 增减选集)" : ""}`
          : `🟦 Window 全包含框选（左→右蓝实线）：已完整框住 ${liveHits.length} 个图元${shiftBase ? " (Shift 增减选集)" : ""}`;
        requestDraw2D();
      }
    });
    cv2d.addEventListener("mouseleave", () => {
      if (!measure2D.mode) return;
      measure2D.hover = null;
      paintMeasure2D();
    });
    cv2d.addEventListener("dblclick", () => { if (!measure2D.mode && !gripEditMode2D) fit2DCamera(); });
    const clearCanvasBtnEl = document.getElementById("btnClearCanvas2D");
    if (clearCanvasBtnEl) {
      clearCanvasBtnEl.addEventListener("mousedown", ev => ev.stopPropagation());
      clearCanvasBtnEl.addEventListener("mouseup", ev => ev.stopPropagation());
      clearCanvasBtnEl.onclick = clearCurrentDrawingStudio;
    }

    document.getElementById("btnMarquee2D").onclick = e => {
      if (gripEditMode2D) setGripEditMode2D(false);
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
      if (typeof studioWritePref === "function") studioWritePref("darkTheme", darkCadTheme);
      e.currentTarget.textContent = darkCadTheme ? "🌙 黑底彩线" : "☀️ 白纸蓝图";
      renderLayerPanel();
      draw2DScene();
    };
    const _plotPreviewBtn2D = document.getElementById("btnPlotPreview2D");
    if (_plotPreviewBtn2D) {
      _plotPreviewBtn2D.onclick = () => setPlotPreviewMode2D(!plotPreviewMode2D);
    }
    document.getElementById("btnGrid2D").onclick = e => {
      showCadGrid = !showCadGrid;
      if (typeof studioWritePref === "function") studioWritePref("showGrid", showCadGrid);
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
      const active = getActiveVersionBinding2D();
      const dxfPath = active.dxfPath || null;
      const taskId = dxfPath ? null : (active.taskId || null);
      const artName = active.artifactName || "drawing.dxf";
      if (!dxfPath && !taskId) { setAlert("请先生成或上传一份 2D DXF 图纸再执行存量体检", "warn"); return; }
      const sourceScene = cadScene;
      setAlert("正在执行独立存量图纸健康度与防篡改体检...");
      const r = await fetch("/api/v1/tasks/legacy-audit", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ dxf_path: dxfPath, task_id: taskId, artifact_name: artName })
      });
      const rep = await readJsonSafe(r);
      if (!r.ok) { setAlert(apiErrorText(rep, r.status), "error"); return; }
      if (cadScene !== sourceScene) return;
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
      const active = getActiveVersionBinding2D();
      const dxfPath = active.dxfPath || null;
      const taskId = dxfPath ? null : (active.taskId || null);
      const artName = active.artifactName || "drawing.dxf";
      if (!dxfPath && !taskId) return;
      setAlert("正在自动清理退化图元、重叠图元并吸附闭合轮廓微缝...");
      const sourceScene = cadScene;
      const reqToken = typeof nextStudioReqToken === "function" ? nextStudioReqToken("legacy-clean") : 0;
      const r = await fetch("/api/v1/tasks/legacy-audit", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ dxf_path: dxfPath, task_id: taskId, artifact_name: artName, auto_clean: true })
      });
      const res = await readJsonSafe(r);
      if (typeof isStudioReqCurrent === "function" && !isStudioReqCurrent("legacy-clean", reqToken)) return;
      if (!r.ok) { setAlert(apiErrorText(res, r.status), "error"); return; }
      if (cadScene !== sourceScene) {
        setAlert("自动清洗已完成，但你已切换到其他图纸，结果未载入当前画布。", "warn");
        return;
      }
      if (res.scene) {
        const cleanedArts = Array.isArray(res.artifacts) ? res.artifacts : [];
        const cleanedDxfArt = cleanedArts.find(a => String(a.name || "").toLowerCase().endsWith(".dxf")) || null;
        const afterSha = res.after_sha256 || cleanedDxfArt?.sha256 || res.scene.sha256 || null;
        if (afterSha && !res.scene.sha256) res.scene.sha256 = afterSha;
        cadScene = res.scene;
        lastTaskData = res;
        // Replace (not mutate) revState so stale-request guards comparing revState identity keep working,
        // and drop the pre-clean entity inventory that may list deleted handles.
        revState = {
          ...revState,
          dxfPath: res.output_path,
          taskId: res.task_id || null,
          artifactName: cleanedDxfArt?.name || "cleaned.dxf",
          sha256: afterSha,
          entities: res.inventory?.entities || [],
          selectedEntity: null
        };
        legacyAuditIssues2D = res.after_audit?.issues || [];
        document.getElementById("btnLegacyClean2D").style.display = "none";
        pushVersionNode2D(res.output_path, res.scene, res.vector_diff || null, "清洗", {
          taskId: res.task_id || null,
          artifactName: cleanedDxfArt?.name || "cleaned.dxf",
          artifacts: cleanedArts
        });
        syncActiveVersionExports2D();
        if (activeTab === "revise" && typeof renderReviseSidebar === "function") renderReviseSidebar();
        renderLayerPanel();
        draw2DScene();
        setAlert(`🧹 自动清洗完成：健康分 ${res.before_health_score} → ${res.after_health_score} (${res.after_grade}级) · 移除退化 ${(res.removed_degenerate_handles || []).length} 项 / 重线 ${(res.removed_duplicate_handles || []).length} 项 / 闭合微缝 ${(res.snapped_gap_handles || []).length} 处！`, "ok");
      }
    };
