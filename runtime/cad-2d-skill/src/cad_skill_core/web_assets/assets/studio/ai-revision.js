    // Model output is a proposal only. Only the local IR endpoint receives a drawing path.
    (() => {
      const el = id => document.getElementById(id);
      const dialog = el("studioAi");
      if (!dialog?.showModal) return;
      const api = "/api/studio/ai/";
      const mcp = window.location.origin + api + "mcp";
      const urls = {
        openai: "https://api.openai.com/v1", responses: "https://api.openai.com/v1",
        anthropic: "https://api.anthropic.com/v1", gemini: "https://generativelanguage.googleapis.com/v1beta",
        ollama: "http://127.0.0.1:11434/api"
      };
      let independent = false, source, controller, timer, proposal;

      function status(message, error = false) {
        el("aiStatus").textContent = message;
        el("aiStatus").dataset.error = String(error);
      }

      function selection() {
        const selected = revState.boxSelectedHandles?.length ? revState.boxSelectedHandles :
          (revState.selectedEntity?.handle ? [revState.selectedEntity.handle] : []);
        return [...new Set(selected.map(h => String(h).toUpperCase()))].sort();
      }

      function current(binding) {
        return binding && cadScene === binding.scene && revState.sha256 === binding.sha &&
          revState.dxfPath === binding.path && revState.taskId === binding.task &&
          (!cadScene?.sha256 || cadScene.sha256 === binding.sha) &&
          !isPaperSpaceLayoutActive2D() && selection().join() === binding.handles.join();
      }

      function cancel() {
        controller?.abort();
        clearTimeout(timer);
        proposal = null;
        el("aiGenerate").disabled = el("aiCopy").disabled = el("aiImport").disabled = el("aiPreview").disabled = false;
        el("aiResult").hidden = el("aiHandoff").hidden = true;
        el("aiTaskText").value = "";
        status("");
      }

      function mode(useApi) {
        cancel();
        independent = useApi;
        el("aiSecret").value = "";
        el("aiCodex").setAttribute("aria-pressed", String(!useApi));
        el("aiIndependent").setAttribute("aria-pressed", String(useApi));
        el("aiProviderFields").hidden = !useApi;
        el("aiMcpNotice").hidden = useApi;
        el("aiGenerate").textContent = useApi ? "发送至模型，生成方案" : "创建 Codex 任务";
      }

      async function request(path, payload, signal) {
        const response = await fetch(path, {
          method: payload ? "POST" : "GET", headers: authHeaders(), signal,
          body: payload ? JSON.stringify(payload) : undefined, redirect: "error", cache: "no-store"
        });
        const result = await readJsonSafe(response);
        if (!response.ok) {
          // Do not echo validation traces, request data, or model provider errors.
          throw new Error(typeof result?.error === "string" && path.startsWith(api) ?
            result.error : "工作台请求失败 (" + response.status + ")，请检查连接、服务权限或选区。");
        }
        return result;
      }

      function describe(op) {
        const text = {
          resize_hole: "孔径改为 " + op.new_diameter,
          resize_linear: "长度改为 " + op.new_length + " (" + (op.axis || "auto") + ")",
          move_entities: "平移 ΔX " + op.dx + " / ΔY " + op.dy,
          update_text: "文字改为「" + op.new_text + "」",
          chamfer_corner: "倒角 " + op.distance1 + " × " + (op.distance2 ?? op.distance1),
          fillet_corner: "圆角 R" + op.radius
        };
        return op.handles.map(h => "#" + h).join("、") + " · " + text[op.op];
      }

      function review(plan) {
        if (!current(source) || plan?.baseline_sha256 !== source.sha || !plan.operations?.length ||
            plan.operations.some(op => !op.handles?.length || op.handles.some(h => !source.handles.includes(h)))) {
          throw new Error("选区或图纸与方案不一致，请重新选择。");
        }
        proposal = plan;
        el("aiOperations").replaceChildren(...plan.operations.map(op => {
          const row = document.createElement("li");
          row.textContent = describe(op);
          return row;
        }));
        el("aiResult").hidden = false;
        status("请逐项核对目标、单位和数值。");
        el("aiResult").scrollIntoView({block: "nearest"});
      }

      async function copy(field) {
        try {
          await navigator.clipboard.writeText(field.value);
          status("已复制，请发送给模型。");
        } catch {
          field.select();
          status("浏览器未允许复制，请手动复制选中内容。");
        }
      }

      async function preview(signal) {
        const binding = source;
        const body = {
          dxf_path: binding.path, task_id: binding.path ? null : binding.task,
          artifact_name: revState.artifactName || "drawing.dxf",
          expected_sha256: binding.sha, authorized_handles: binding.handles, ir: proposal,
          dry_run: true
        };
        const endpoint = "/api/v1/tasks/revise-ir";
        const result = await request(endpoint, body, signal);
        if (signal.aborted) return;
        const diff = result.preview_vector_diff;
        if (!current(binding) || result.status !== "simulated" || result.baseline_sha256 !== binding.sha ||
            !diff?.summary?.total_changed || !diff.preview_after_primitives?.length) {
          throw new Error("无法生成有效的图形预演。请核对图元类型和指令，原图未修改。");
        }
        const snapshot = _freezePayloadSnapshot2D({
          kind: "revise-ir", aiReview: true, endpoint, sourceSha256: binding.sha, body: { ...body, dry_run: false }
        });
        dialog.close();
        if (!el("studioParameterDrawer").hidden) el("studioDrawerClose").click();
        openDryRunPreview2D(diff, "AI 改图 · " + body.ir.operations.map(describe).join("；"), snap => {
          if (!current(binding)) return setAlert("选区或图纸已变更，请重新预演。", "warn");
          return executeRevision(false, snap);
        }, snapshot);
      }

      async function act(action) {
        if (action !== "preview") cancel();
        if (!source || !current(source)) return status("请先在模型空间选择 1 至 64 个图元。", true);
        if (action === "preview" && !proposal) return;
        const instruction = el("aiInstruction").value.trim();
        if (!instruction && ["generate","copy"].includes(action)) return status("请输入改图要求。", true);
        const context = {handles: source.handles, baseline_sha256: source.sha};
        if (["mm","in","ft","m","cm","unitless"].includes(revState.units)) context.unit = revState.units;
        controller?.abort();
        controller = new AbortController();
        const {signal} = controller;
        const fail = err => {
          if (!signal.aborted) status(err instanceof TypeError ? "无法连接本机 Studio，请确认服务已启动。" : err.message, true);
        };
        try {
          el("aiGenerate").disabled = el("aiCopy").disabled = el("aiImport").disabled = el("aiPreview").disabled = true;
          status(action === "preview" ? "正在本机模拟改图…" : "正在获取方案…");
          if (action === "preview") return await preview(signal);
          if (action === "import") {
            let plan;
            try { plan = JSON.parse(el("aiPaste").value); }
            catch { throw new Error("请粘贴有效的 JSON 对象，去掉代码框。"); }
            const result = await request(api + "validate", {plan, context}, signal);
            if (!signal.aborted) review(result.plan);
            return;
          }
          if (independent && action === "generate") {
            const model = el("aiModel").value.trim();
            if (!model) throw new Error("请填写模型 ID。");
            const provider = el("aiProvider").value;
            const base_url = el("aiUrl").value.trim() || urls[provider];
            const api_key = el("aiSecret").value.trim();
            el("aiSecret").value = "";
            const result = await request(api + "plan", {provider, base_url, model, api_key, instruction, context}, signal);
            if (!signal.aborted) review(result.plan);
            return;
          }
          const {task_id, prompt} = await request(api + "tasks", {instruction, context}, signal);
          if (signal.aborted) return;
          el("aiHandoff").hidden = false;
          el("aiTaskText").value = action === "copy" ? prompt :
            "请通过 " + mcp + " 调用 cad_studio_get_task 获取 task_id=" + task_id +
            "，按要求生成方案并调用 cad_studio_submit_plan 提交同一 task_id 和 plan。仅提交方案，等待我在 Studio 核对。";
          if (action === "copy") return await copy(el("aiTaskText"));
          status("等待 Codex 提交方案，请保持此窗口打开。");
          let attempts = 0;
          async function poll() {
            try {
              if (signal.aborted) return;
              const result = await request(api + "tasks/" + encodeURIComponent(task_id), null, signal);
              if (signal.aborted) return;
              if (result.status === "ready") return review(result.plan);
              if (result.status !== "pending" || ++attempts >= 300) throw new Error("等待已结束，请重新创建任务。");
              timer = setTimeout(poll, 2000);
            } catch (err) { fail(err); }
          }
          timer = setTimeout(poll, 2000);
        } catch (err) { fail(err); }
        finally {
          if (!signal.aborted) el("aiGenerate").disabled = el("aiCopy").disabled = el("aiImport").disabled = el("aiPreview").disabled = false;
        }
      }

      el("studioAiOpen").onclick = () => {
        invalidateDryRunIfMutated2D("已打开 AI 改图");
        if (activeTab !== "revise") switchTab("revise");
        cancel();
        const handles = selection();
        const sha = revState.sha256;
        source = handles.length && handles.length <= 64 && /^[0-9a-f]{64}$/i.test(sha) &&
          (revState.dxfPath || revState.taskId) && !isPaperSpaceLayoutActive2D() ?
          {handles, sha, path: revState.dxfPath, task: revState.taskId, scene: cadScene} : null;
        el("aiScope").textContent = source ? "选中 " + handles.length + " 个图元 · #" + handles.join("、#") :
          "请先导入 DXF / DWG，在模型空间点选或框选 1 至 64 个图元。";
        el("aiSelect").hidden = Boolean(source);
        dialog.showModal();
      };
      el("aiSelect").onclick = () => {
        dialog.close();
        if (el("studioParameterDrawer").hidden) el("studioDrawerToggle").click();
      };
      el("aiMcpUrl").textContent = mcp;
      el("aiUrl").value = urls.openai;
      el("aiProvider").onchange = () => {
        el("aiUrl").value = urls[el("aiProvider").value];
        el("aiSecret").value = "";
        el("aiModel").value = "";
      };
      el("aiCodex").onclick = () => mode(false);
      el("aiIndependent").onclick = () => mode(true);
      el("aiClose").onclick = () => dialog.close();
      dialog.addEventListener("close", () => {
        cancel();
        el("aiSecret").value = el("aiPaste").value = "";
      });
      dialog.addEventListener("keydown", e => e.stopPropagation());
      dialog.addEventListener("input", e => {
        cancel();
        if (e.target === el("aiUrl")) el("aiSecret").value = "";
      });
      el("aiGenerate").onclick = () => act("generate");
      el("aiImport").onclick = () => act("import");
      el("aiCopy").onclick = () => act("copy");
      el("aiCopyTask").onclick = () => copy(el("aiTaskText"));
      el("aiPreview").onclick = () => act("preview");
    })();
