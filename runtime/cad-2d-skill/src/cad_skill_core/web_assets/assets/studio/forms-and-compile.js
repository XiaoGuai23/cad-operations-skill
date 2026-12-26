    // ===================== Global Studio State =====================
    let activeZone = "all";
    let activeTab = "mech2d";
    let savedStageStateBeforeEnv = null;
    let lastTaskData = null;
    let cadScene = null;
    let hiddenLayers = new Set();
    let darkCadTheme = true; // Blueprint preview; paper theme remains available.
    let showCadGrid = false;
    let marqueeMode2D = true;
    const measure2D = new StudioMeasurement(sceneCandidates2D, selectablePrimitive2D, { freePoint: true });
    let spaceHeld2D = false;
    let isSelectingBox2D = false;
    let selStartScreen2D = null;
    let activeMarquee2D = null; // { wx0, wy0, wx1, wy1, handles: [] }
    let savedRegionPins2D = []; // [{ idx, wx0, wy0, wx1, wy1, text, handles, applied }]
    let editingPinIndex2D = null; // index into savedRegionPins2D when re-editing an existing pin!
    let highlightedHandle = null;
    let highlightedHandleSet = null;
    let hoverHandle2D = null;
    let vectorDiffActive2D = false;
    let currentVectorDiff2D = null;
    let versionStack2D = [];
    let versionCursor2D = -1;
    let legacyAuditIssues2D = [];
    let currentAcceptance2D = null;
    let plotPreviewMode2D = false;
    let activeLayoutName2D = "Model";
    let activeDryRunPreview2D = null;
    let dryRunOverlay2D = null;
    let dryRunPayloadSnapshot2D = null;
    let redlineCloseoutItems2D = [];
    let activeRedlineCardId2D = null;
    let activeRedlineBox2D = null;
    let savedLayerIsolationSnapshot2D = null; // Set<string> | null for LAYISO / LAYUNISO
    let cmdPaletteOpen2D = false;
    let cmdPaletteActiveIdx2D = 0;
    let cmdPaletteFiltered2D = [];

    // Drafting process (journal replay / live stream / pinned checks)
    let procJournal = null;        // cad-process-journal/v1 (or live-accumulated stages)
    let procChecks = null;         // cad-process-checks/v1
    let procSceneRef = null;       // cadScene object the journal belongs to (overlay off when scene changes)
    let procHandleStage = new Map(); // handle -> stage index
    let procStageIndexById = new Map();
    let procStep = -1;             // -1 = complete drawing; otherwise drawing "after stage procStep"
    let procTimer = null;
    let procShowChecks = true;
    let procLive = false;
    let procFocusMarkerId = null;
    let procTaskId = null;

    // 2D Camera (world mm -> screen px: sx = camPanX + wx * camScale, sy = camPanY - wy * camScale)
    let camScale = 1.8, camPanX = 60, camPanY = 420;
    let isPanning2D = false, panStartX = 0, panStartY = 0;

    // 3D Camera & Crease-Edge Mesh
    let mesh3d = null;
    let rotX = -0.58, rotY = 0.68, zoom3d = 1.0, renderMode3D = 0; // 0=solid+edges, 1=xray, 2=wireframe
    let drag3D = false, last3DX = 0, last3DY = 0;

    // Revision Workspace State
    let revState = {
      dxfPath: null,
      taskId: null,
      sha256: null,
      units: "mm",
      entities: [],
      selectedEntity: null
    };
    let cachedStudioStandards = null;
    let enterprisePackState = { packPath: "", packName: "", manifest: null };

    // Pavement Dynamic Layers State
    let pavLayers = [
      { name: "细粒式沥青混凝土", material: "AC-13C", thickness: 40 },
      { name: "中粒式沥青混凝土", material: "AC-20C", thickness: 60 },
      { name: "水泥稳定碎石基层", material: "5%水泥稳定碎石", thickness: 200 },
      { name: "级配碎石底基层", material: "级配碎石", thickness: 180 }
    ];

    function authHeaders() {
      const k = document.getElementById("apiKeyInput").value.trim();
      const h = { "Content-Type": "application/json" };
      if (k) h["Authorization"] = "Bearer " + k;
      return h;
    }

    function setAlert(msg, kind = "warn") {
      const box = document.getElementById("alertBox");
      if (!msg) { box.style.display = "none"; return; }
      box.style.display = "block";
      box.className = "alert" + (kind === "error" ? " error" : (kind === "ok" ? " ok" : ""));
      box.textContent = typeof msg === "string" ? msg : apiErrorText(msg);
    }

    // ===================== Sidebar Form Templates =====================
    function renderSidebar() {
      const body = document.getElementById("sidebarBody");
      const actRow = document.getElementById("actionRow");
      if (typeof syncActionFooterForMode2D === "function") syncActionFooterForMode2D();
      else if (actRow?.style) actRow.style.display = activeTab === "revise" ? "none" : "flex";
      setAlert("");

      if (activeTab === "mech2d") {
        body.innerHTML = `
          <div class="sec-title">方式一：一句话口语描述 或 拖入项目书 (.docx/.pdf/.md)</div>
          <button type="button" class="dropzone" data-action="trigger-upload" data-mode="doc">📄 点击或拖拽上传项目需求文档 (.docx / .pdf / .csv / .md)</button>
          <div id="briefUploadStatus2D" style="display:none;"></div>
          <div class="field full">
            <label>自然语言工程描述（支持口语直接解析，留空则使用下方参数表单）</label>
            <textarea id="m2dBrief" placeholder="例如：画一个45钢直齿圆柱齿轮，模数3齿数28齿宽30轴孔24"></textarea>
          </div>
          <div class="tpl-grid">
            <button type="button" class="tpl-card" data-action="fill-m2d-brief" data-brief="设计一个45钢直齿圆柱齿轮，模数3齿数28齿宽30轴孔24">
              <strong>⚙️ 直齿圆柱齿轮</strong><span>m=3 · z=28 · 45钢</span>
            </button>
            <button type="button" class="tpl-card" data-action="fill-m2d-brief" data-brief="画一个HT200减速器轴承透盖，外径130止口直径90内孔42高度32厚12，在110节圆上均布6个9的孔">
              <strong>🔩 减速器轴承透盖</strong><span>Φ130 · 6×Φ9 · HT200</span>
            </button>
            <button type="button" class="tpl-card" data-action="fill-m2d-brief" data-brief="做一个Q235B带加强筋L型直角支座，底板长130底板宽84总高92厚14加强筋厚10轴承孔28安装孔径12">
              <strong>📐 带加强筋L型支座</strong><span>130×84×92 · Q235B</span>
            </button>
            <button type="button" class="tpl-card" data-action="fill-m2d-brief" data-brief="画个304不锈钢连接法兰，外径150内孔48厚20，在112的节圆上均布6个14的螺栓孔">
              <strong>⭕ 不锈钢连接法兰</strong><span>Φ150 · BCD112 · 6×Φ14</span>
            </button>
            <button type="button" class="tpl-card" data-action="fill-m2d-brief" data-brief="设计一根45钢三段阶梯轴，第一段直径26长32，第二段40长50，第三段22长28">
              <strong>📏 三段阶梯传动轴</strong><span>Φ26 / Φ40 / Φ22</span>
            </button>
            <button type="button" class="tpl-card" data-action="load-flange-redline">
              <strong>法兰制图与圈改</strong><span>播放制图 · 圈选安装孔 · 核对修改范围</span>
            </button>
            <button type="button" class="tpl-card" data-action="fill-assembly-bom-demo">
              <strong>📋 夹具总装图+明细表</strong><span>A2图幅 · 6件BOM表</span>
            </button>
          </div>

          <div class="sec-title" style="margin-top:4px;">方式二：可视化标准零件参数表单 & 行业制图标准</div>
          <div class="form-grid">
            <div class="field full">
              <label>制图标准风格预设 (GB/T · 重工 · 市政 · ISO)</label>
              <select id="m2dStdProfile">
                ${Array.isArray(cachedStudioStandards) && cachedStudioStandards.length
                  ? cachedStudioStandards.map(s => `<option value="${esc(s.name || s.id || s)}">${esc(s.description || s.label || s.name || s)}</option>`).join("")
                  : `<option value="gb-mechanical">GB/T 机械精加工默认标准 (0.70/0.35mm)</option>
                     <option value="gb-heavy-machinery">GB/T 重工装备与夹具总装标准 (高对比粗轮廓)</option>
                     <option value="gb-civil-construction">GB/T 市政与土建结构图标准</option>
                     <option value="iso-international">ISO 国际英文工程蓝图标准 (English Title Block)</option>`}
              </select>
            </div>
            <div class="field">
              <label>零件族 (共 6 类三视图标准件)</label>
              <select id="m2dFamily" data-change="sync-m2d-form">
                <option value="spur-gear">⚙ 直齿圆柱齿轮 (Spur Gear)</option>
                <option value="bearing-cap">🔩 减速器轴承透盖 (Bearing Cap)</option>
                <option value="ribbed-bracket">📐 带加强筋L型支座 (Ribbed Bracket)</option>
                <option value="flange">连接法兰盘 (Flange)</option>
                <option value="stepped-shaft">多阶梯传动轴 (Shaft)</option>
                <option value="slotted-bracket">圆角腰形槽支架板</option>
              </select>
            </div>
            <div class="field"><label>材料牌号</label><input id="m2dMat" value="45钢" /></div>
            <div class="field"><label>图纸名称</label><input id="m2dName" value="直齿圆柱齿轮" /></div>
            <div class="field"><label>图号</label><input id="m2dNo" value="GEAR-2026-01" /></div>
          </div>
          <div id="m2dParamFields" class="form-grid"></div>
          <div style="margin:3px 0 6px 0;display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="ghost" style="font-size:11px;" data-action="demo-missing-mating" data-brief="画一个直齿圆柱齿轮，模数 3，齿数 28">💡 体验出图前漏项提醒：仅输入 m=3, z=28</button>
          </div>
          <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:6px;margin:2px 0;">
            <input type="checkbox" id="chkProSymbols" checked /> ✨ 附加国标表面粗糙度 Ra 三角勾 + 基准 [A] + 形位公差框
          </label>
          <button type="button" class="secondary" data-action="check-compile-2d">🔍 预检尺寸来源与装配完整性 (区分已指定 / 已推导 / 待补尺寸)</button>
          <div id="preflightCard2D" style="display:none;"></div>

          <div class="sec-title" style="margin-top:8px;">方式三：GB/T 1800 公差配合 · 尺寸链 · DFM 工艺审查</div>
          <div class="form-grid">
            <div class="field full">
              <label>孔轴配合代号 (如 Ø40 H7/g6 · Ø50 H7/k6 · Ø30 H7/p6)</label>
              <input id="tolCallout" value="Ø40 H7/g6" placeholder="例如：Ø40 H7/g6" />
            </div>
          </div>
          <div class="row" style="gap:6px;flex-wrap:wrap;">
            <button type="button" class="secondary" style="flex:1;" data-action="run-iso-fit">📏 查孔轴公差配合</button>
            <button type="button" class="secondary" style="flex:1;" data-action="run-stackup-demo">🔗 1D尺寸链校核</button>
            <button type="button" class="secondary" style="flex:1;" data-action="run-dfm-audit">🔧 DFM工艺审查</button>
          </div>
          <div id="tolDfmResultBox" style="display:none;font-size:11.5px;line-height:1.5;color:#cbd5e1;background:#080d18;border:1px solid var(--border);border-radius:6px;padding:8px 10px;margin-top:5px;"></div>

          <div class="sec-title" style="margin-top:8px;">方式四：企业院标包 (.cad-pack.zip) 热插拔与图框套用</div>
          <div class="form-grid">
            <div class="field"><label>设计院/企业名称</label><input id="cadPackOrg" value="华东勘察设计研究院" /></div>
            <div class="field"><label>院标代号</label><input id="cadPackCode" value="ECDI" /></div>
          </div>
          <div class="row" style="gap:6px;flex-wrap:wrap;">
            <button type="button" class="secondary" style="flex:1;" data-action="create-cad-pack">📦 生成院标包</button>
            <button type="button" class="secondary" style="flex:1;" data-action="trigger-upload" data-mode="cad-pack">📂 上传 .cad-pack.zip</button>
            <button type="button" class="primary" style="flex:1;" data-action="apply-cad-pack">✨ 套用至当前图纸</button>
          </div>
          <div id="cadPackFileInfo" style="font-size:11px;color:var(--muted);margin-top:4px;">
            ${enterprisePackState.packPath ? `当前院标包：${esc(enterprisePackState.packName)}` : "可一键打包自定义属性图签/会签栏/.ctb 与标准件库，或套用至画布当前 DXF"}
          </div>

          <div class="sec-title" style="margin-top:8px;">方式五：非标组合特征图 (FeatureGraph) 与制图偏好记忆</div>
          <div class="field full">
            <label>非标板件特征描述 (自动编译外轮廓+通孔+孔阵+槽特征图)</label>
            <input id="fgBriefInput" value="一块160×100厚14的Q235B矩形安装板，四角R8圆角，中心Φ36通孔，四角4×Φ11安装孔" />
          </div>
          <button type="button" class="secondary" style="width:100%;margin-bottom:6px;" data-action="run-feature-graph">🧩 非标 FeatureGraph 组合特征出图</button>
          <div class="field full">
            <label>项目级制图偏好记忆 (.cad-memory · 跨任务持久生效)</label>
            <input id="prefTeachInput" value="本项目所有法兰线性尺寸精度保留1位小数" />
          </div>
          <div class="row" style="gap:6px;">
            <button type="button" class="secondary" style="flex:1;" data-action="teach-preference">🧠 记住制图偏好</button>
            <button type="button" class="ghost" data-action="list-preferences">📋 查看已记偏好</button>
          </div>
          <div id="prefResultBox" style="display:none;font-size:11px;line-height:1.45;color:#cbd5e1;background:#080d18;border:1px solid var(--border);border-radius:6px;padding:7px 9px;margin-top:5px;"></div>
        `;
        syncM2DFormVisibility();
      } else if (activeTab === "model3d") {
        body.innerHTML = `
          <a class="mode-btn" href="/solidworks" target="_blank" rel="noopener" style="display:block;padding:10px;text-decoration:none">SOLIDWORKS 工作树 · 编辑草图与特征 ↗</a>
          <div class="sec-title">三维参数化水密实体 (.STEP/.GLB/.STL) + 3D→2D 国标工程图联动</div>
          <div class="field full">
            <label>三维零件族 (与二维 1:1 全对齐，自动导出工业 .STEP)</label>
            <select id="m3dMode" data-change="sync-m3d-fields">
              <option value="assembly_coupled_3d">🔗 多零件装配工程变更联动 (夹具 / 对夹法兰 / 轴承透盖 · 3D+剖视+BOM+拍板)</option>
              <option value="external_3d_project">📦 外部 3D 模型投影与布尔（STEP / CATIA 等）</option>
              <option value="spur_gear_3d">⚙ 直齿圆柱齿轮三维实体 (Spur Gear 3D · 真实轮齿+键槽)</option>
              <option value="bearing_cap_3d">🔩 减速器轴承透盖三维实体 (Bearing Cap 3D · 止口+双腔)</option>
              <option value="ribbed_bracket_3d">📐 带三角形加强筋 L 型支座 (Ribbed Bracket 3D)</option>
              <option value="compound_3d">✨ 多特征组合实体 (底座 + 凸台 + 沉头孔 + 通孔)</option>
              <option value="loft_3d">🌀 多截面放样实体 (Loft 3D · 圆-方过渡接管)</option>
              <option value="sweep_3d">➰ 空间扫掠弯管实体 (Sweep 3D · 90°空心导流弯管)</option>
              <option value="shell_3d">📦 等壁厚抽壳箱体 (Shell 3D · 圆角仪器壳体抽壳)</option>
              <option value="boolean_csg_3d">⚡ 组合布尔 CSG 实体 (Boolean CSG · 正交三通阀腔)</option>
              <option value="flange_3d">带颈螺栓连接法兰 (Flange 3D)</option>
              <option value="stepped_shaft_3d">空心/实心多阶梯轴 (Shaft 3D)</option>
              <option value="brief_3d">口语一句话直出三维模型 + .STEP</option>
            </select>
          </div>
          <div id="m3dDynamic"></div>
          <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:6px;">
            <input type="checkbox" id="chk3DWith2D" checked /> 同时正交投影生成二维国标三视图（双视口同屏检视）
          </label>
        `;
        syncM3DFields();
      } else if (activeTab === "sld") {
        body.innerHTML = `
          <div class="sec-title" style="color:var(--z-elec);">⚡ 典型变电站拓扑预设（点击一键载入）</div>
          <div class="tpl-grid">
            <button type="button" class="tpl-card" data-action="apply-sld-preset" data-preset="hub110">
              <strong>⚡ 110/35kV 枢纽站</strong><span>双母线 · 2主变 · 4出线</span>
            </button>
            <button type="button" class="tpl-card" data-action="apply-sld-preset" data-preset="area35">
              <strong>🔌 35/10kV 区域站</strong><span>单母分段 · 2主变 · 6出线</span>
            </button>
            <button type="button" class="tpl-card" data-action="apply-sld-preset" data-preset="bridge220">
              <strong>🌉 220/110kV 终端站</strong><span>内桥接线 · 2主变 · 桥断路器</span>
            </button>
            <button type="button" class="tpl-card" data-action="apply-sld-preset" data-preset="breaker500">
              <strong>🏭 500/220kV 超高压站</strong><span>3/2断路器 · 2串 · 高可靠</span>
            </button>
          </div>
          <div class="sec-title" style="margin-top:4px;">变电站电气主接线图可视化配置（6 大拓扑制式）</div>
          <div class="form-grid">
            <div class="field full"><label>工程图名</label><input id="sldTitle" value="110kV/35kV 变电站电气主接线图" /></div>
            <div class="field"><label>高压侧电压等级</label><input id="sldHvName" value="110kV" /></div>
            <div class="field">
              <label>高压侧母线制式</label>
              <select id="sldHvBus">
                <option value="双母线" selected>双母线 (含母联间隔)</option>
                <option value="单母分段">单母线分段</option>
                <option value="单母线">单母线</option>
                <option value="内桥接线">内桥接线 (Inner Bridge)</option>
                <option value="外桥接线">外桥接线 (Outer Bridge)</option>
                <option value="3/2断路器接线">3/2断路器接线 (One-and-a-Half)</option>
              </select>
            </div>
            <div class="field"><label>高压进线回路数</label><input type="number" id="sldHvIn" value="2" min="1" max="6" /></div>
            <div class="field"><label>主变压器台数</label><input type="number" id="sldTrCount" value="2" min="1" max="4" /></div>
            <div class="field"><label>低压侧电压等级</label><input id="sldLvName" value="35kV" /></div>
            <div class="field">
              <label>低压侧母线制式</label>
              <select id="sldLvBus">
                <option value="单母分段" selected>单母线分段</option>
                <option value="单母线">单母线</option>
                <option value="双母线">双母线</option>
                <option value="内桥接线">内桥接线</option>
                <option value="外桥接线">外桥接线</option>
              </select>
            </div>
            <div class="field"><label>低压出线回路数</label><input type="number" id="sldLvOut" value="4" min="1" max="8" /></div>
            <div class="field"><label>无功补偿电容组数</label><input type="number" id="sldCap" value="2" min="0" max="4" /></div>
          </div>

          <div class="sec-title" style="margin-top:8px;">IEC 60909 三相短路动热稳定校验 & 二次防跳控制图</div>
          <div class="form-grid">
            <div class="field"><label>系统短路容量 Sk(MVA)</label><input type="number" id="sldSysSk" value="3500" step="100" /></div>
            <div class="field"><label>单台主变容量 Sn(MVA)</label><input type="number" id="sldSnMva" value="50" step="5" /></div>
            <div class="field"><label>主变阻抗电压 Uk(%)</label><input type="number" id="sldUkPct" value="10.5" step="0.5" /></div>
            <div class="field"><label>低压断路器开断(kA)</label><input type="number" id="sldBrkIcu" value="31.5" step="0.5" /></div>
          </div>
          <div class="row" style="gap:6px;flex-wrap:wrap;">
            <button type="button" class="secondary" style="flex:1;" data-action="run-elec-sc">🧮 IEC 60909 短路校验</button>
            <button type="button" class="secondary" style="flex:1;" data-action="gen-elec-secondary">📐 生成防跳二次及端子排 DXF</button>
          </div>
          <div id="elecCalcResultBox" style="display:none;font-size:11.5px;line-height:1.5;color:#cbd5e1;background:#080d18;border:1px solid var(--border);border-radius:6px;padding:8px 10px;margin-top:5px;"></div>
        `;
      } else if (activeTab === "pavement") {
        body.innerHTML = `
          <div class="sec-title" style="color:var(--z-civil);">🛣️ 道路路面结构层可视化设计表</div>
          <div class="tpl-grid">
            <button type="button" class="tpl-card" data-action="apply-pav-preset" data-kind="asphalt">
              <strong>🛣️ 城市主干路沥青路面</strong><span>AC-13C/AC-20C · 总厚 480mm</span>
            </button>
            <button type="button" class="tpl-card" data-action="apply-pav-preset" data-kind="concrete">
              <strong>🚛 重载水泥混凝土路面</strong><span>C40面板260 · 水稳基层200</span>
            </button>
          </div>
          <div class="form-grid">
            <div class="field full"><label>图纸标题</label><input id="pavTitle" value="主干路沥青混凝土路面结构图" /></div>
            <div class="field"><label>路面示意总宽 (mm)</label><input type="number" id="pavWidth" value="10000" step="500" /></div>
            <div class="field"><label>竖向厚度放大倍数</label><input type="number" id="pavExag" value="5" min="1" max="15" /></div>
          </div>
          <div class="row" style="justify-content:space-between;">
            <span style="font-size:11.5px;color:var(--muted);">自上而下结构层（单位 mm）：</span>
            <button type="button" class="ghost" data-action="add-pav-layer">+ 新增结构层</button>
          </div>
          <table class="layer-table">
            <thead><tr><th>结构层名称</th><th>材料</th><th style="width:68px;">厚(mm)</th><th></th></tr></thead>
            <tbody id="pavTableBody"></tbody>
          </table>
        `;
        renderPavTable();
      } else if (activeTab === "bridge") {
        body.innerHTML = `
          <div class="sec-title" style="color:var(--z-civil);">🌉 公路桥梁结构验算 & 22 张毕业设计施工图册 (JTG 3362/3363)</div>
          <div class="tpl-grid">
            <button type="button" class="tpl-card" data-action="apply-bridge-preset" data-kind="3x30">
              <strong>🌉 3×30m 独立跨河大桥</strong><span>6片T梁 · 12.0m桥宽 · 非示范预设</span>
            </button>
            <button type="button" class="tpl-card" data-action="apply-bridge-preset" data-kind="wenchang">
              <strong>📐 4×25m 示范标准桥</strong><span>5片T梁 · 9.0m桥宽 · 22张图册</span>
            </button>
            <button type="button" class="tpl-card" data-action="apply-bridge-preset" data-kind="cont3x30">
              <strong>🌀 3×30m 弯斜连续箱梁</strong><span>小箱梁 · R=450m · 斜交15° · E2抗震</span>
            </button>
          </div>
          <div style="font-size:11px;line-height:1.45;color:#fde68a;background:rgba(245,158,11,0.12);border:1px solid rgba(245,158,11,0.42);border-radius:6px;padding:7px 9px;margin-bottom:4px;">
            ⚠️ <strong>工程计算免责声明：</strong>本模块验算成果仅供教学演示、毕业设计或方案初估对账参考，<strong>不可直接作为正式施工图设计依据</strong>；正式工程出图须经注册结构工程师采用独立商业有限元软件复核签章。
          </div>
          <div class="form-grid">
            <div class="field full">
              <label>施工图图种（与 22 张毕业设计图册 & Word 说明书同源联动）</label>
              <select id="brgSheetRole">
                <option value="05_cross">图 05 · 主梁标准横断面及 2% 双向横坡铺装构造图</option>
                <option value="03_elev">图 03 · 桥型总体布置图（立面图 1:400）</option>
                <option value="06_girder">图 06 · 预制 T 梁一般构造图（含 480+40+480 支承链）</option>
                <option value="08_tendon">图 08 · 预制 T 梁预应力钢束构造及张拉布置图</option>
                <option value="09_coords">图 09 · 预应力钢束三维束心坐标及定位钢筋图 (DW1)</option>
                <option value="10_webrebar">图 10 · 主梁梁肋普通钢筋构造图 (@100/@150 实画箍筋)</option>
                <option value="13_bearing">图 13 · 板式橡胶支座及 C40 垫石构造图 (1.87m³)</option>
                <option value="15_pier">图 15 · 双柱式桥墩一般构造图 (480+40+480=1000mm)</option>
                <option value="18_capsec">图 18 · 桥墩盖梁弯起筋及抗震挡块构造图 (DK1/DK2)</option>
                <option value="19_1_tie">图 19-1 · 桩顶横系梁钢筋构造及节点详图 (XL1/XL2)</option>
                <option value="21_earwall">图 21 · 桥台耳墙及背墙钢筋展开图 (EB1~EB3)</option>
                <option value="mech_env">力学计算图 · 横向分布影响线与弯矩/剪力组合包络图</option>
              </select>
            </div>
            <div class="field full"><label>工程项目名称</label><input id="brgProj" value="4×25m 装配式预应力混凝土简支T梁桥" /></div>
            <div class="field"><label>跨数 × 标准跨径 (m)</label><input id="brgSpanExpr" value="4×25" /></div>
            <div class="field"><label>主梁片数 / 单幅桥宽(m)</label><input id="brgDeckExpr" value="5片 / 9.0" /></div>
            <div class="field"><label>桥墩桩长 (m, 独立推导)</label><input type="number" id="brgPierPile" value="21" step="1" /></div>
            <div class="field"><label>桥台桩长 (m, 独立推导)</label><input type="number" id="brgAbutPile" value="15" step="1" /></div>
            <div class="field"><label>预应力钢束数 (束)</label><input type="number" id="brgTendons" value="5" min="2" max="8" /></div>
            <div class="field"><label>钢筋/钢束溯源查询</label><input id="brgBarLookup" value="EB1" placeholder="如 N4 / GJ1 / GL3 / EB1" /></div>
            <div class="field">
              <label>上部结构体系</label>
              <select id="brgSuperType">
                <option value="t_girder" selected>简支预制 T 梁</option>
                <option value="box_girder">先简支后连续小箱梁</option>
              </select>
            </div>
            <div class="field"><label>平曲线半径 R (m, 0=直桥)</label><input type="number" id="brgCurveR" value="0" step="50" min="0" /></div>
            <div class="field"><label>斜交角 θ (°)</label><input type="number" id="brgSkewDeg" value="0" step="5" min="0" max="45" /></div>
            <div class="field"><label>E2 罕遇地震 PGA (g)</label><input type="number" id="brgE2Pga" value="0.20" step="0.05" min="0.05" max="0.60" /></div>
          </div>
          <div class="row" style="gap:6px;flex-wrap:wrap;">
            <button type="button" class="secondary" style="flex:1;" data-action="run-bridge-calc">🧮 全桥 ULS/SLS 验算</button>
            <button type="button" class="secondary" style="flex:1;" data-action="run-bridge-advanced">🌊 连续梁/弯斜/E2抗震</button>
            <button type="button" class="secondary" data-action="run-bridge-bar-lookup">🔎 查选筋</button>
            <button type="button" class="secondary" style="width:100%;margin-top:2px;" data-action="export-bridge-thesis">📄 一键导出毕业设计 Word 计算说明书 (.docx)</button>
          </div>
          <div id="brgCalcSummary" style="font-size:11.5px;line-height:1.5;color:#cbd5e1;background:#080d18;border:1px solid var(--border);border-radius:6px;padding:8px 10px;">
            💡 支持一键切换 3×30m 独立跨河大桥或 4×25m 示范桥，验算抗弯/抗剪/抗裂、三维钢束净距及墩台桩长，并直接渲染 A3 矢量蓝图。
          </div>
        `;
      } else if (activeTab === "envsci") {
        body.innerHTML = `
          <div class="sec-title" style="color:var(--z-env);">💧 环境工程 & 暖通市政 · 污水厂高程/综合管网/暴雨调蓄与天正重建</div>
          <div style="font-size:12px;line-height:1.52;color:#cbd5e1;background:#080d18;border:1px solid var(--border);border-radius:7px;padding:9px 11px;">
            <div><strong style="color:#34d399;">● 污水处理厂全流程出图：水力高程 + 厂区综合管网防碰撞 + 阀门井大样 + 暴雨调蓄</strong></div>
            <div style="color:var(--muted);font-size:11.5px;margin-top:2px;">选择下方出图/演算模式，点击底部「⚡ 立即生成并交互预览」即可一键直出可编辑 DXF 与管井交叉净距校核报告。</div>
          </div>

          <div class="sec-title">污水处理厂参数化出图与水力演算 (.dxf + GB 50014 净距校核)</div>
          <div class="form-grid">
            <div class="field full">
              <label>环境工程出图 / 模拟模式</label>
              <select id="envMode" data-change="sync-env-fields">
                <option value="hydraulic_profile" selected>🌊 全厂水力及污泥流程高程图 (A3 DXF + 重力流防倒坡校核)</option>
                <option value="yard_piping">🕳️ 厂区综合管网平面、管井坐标表与三维交叉防碰撞 (A3 DXF)</option>
                <option value="valve_vault">🔧 标准钢筋混凝土圆形/矩形阀门井平剖面大样图 (DXF)</option>
                <option value="storm_routing">🌧️ 暴雨峰值进水与外江潮位顶托动态调蓄溢流演算</option>
              </select>
            </div>
            <div class="field full"><label>工程图名</label><input id="envTitle" data-input="env-title-input" value="2.5×10⁴ m³/d 城镇污水处理厂水力及污泥流程高程图" /></div>
            <div class="field"><label>设计规模 (×10⁴ m³/d)</label><input type="number" id="envCap" data-input="env-cap-input" value="2.5" step="0.5" min="0.2" /></div>
            <div class="field">
              <label>核心生化与深度工艺</label>
              <select id="envProc">
                <option value="AAO" selected>A²/O + 高效沉淀 + 精密滤布 + 紫外</option>
                <option value="SBR">改良 SBR + 混凝过滤 + 紫外消毒</option>
              </select>
            </div>
            <div class="field"><label>尾水排放设计水位 (m)</label><input type="number" id="envOutWl" value="1.85" step="0.05" /></div>
            <div class="field"><label>受纳水体 50年洪水位 (m)</label><input type="number" id="envFlood" value="1.45" step="0.05" /></div>
            <div class="field full" id="envValveDnWrap" style="display:none;">
              <label>阀门井公称管径 DN (mm)</label>
              <input type="number" id="envValveDn" value="600" step="100" min="100" max="2400" />
            </div>
          </div>
          <div id="envStormResultBox" style="display:none;font-size:11.5px;line-height:1.5;color:#cbd5e1;background:#080d18;border:1px solid var(--border);border-radius:6px;padding:8px 10px;"></div>

          <div class="sec-title">暖通供热施工图 (GB/T 50114) & 天正建筑代理实体解码重建</div>
          <div class="form-grid">
            <div class="field">
              <label>暖通施工图图种</label>
              <select id="hvacSheetMode">
                <option value="axonometric" selected>采暖系统斜轴测图</option>
                <option value="schedule">设计说明·图例·立管材料表</option>
              </select>
            </div>
            <div class="field"><label>双管立管对数 / 楼层数</label><input id="hvacRiserFloor" value="4对 / 5层" /></div>
          </div>
          <div class="row" style="gap:6px;flex-wrap:wrap;">
            <button type="button" class="secondary" style="flex:1;" data-action="gen-hvac-sheet">🔥 生成暖通采暖图 DXF</button>
            <button type="button" class="secondary" style="flex:1;" data-action="reconstruct-tianzheng">🏛️ 重建当前天正代理墙窗柱</button>
          </div>
          <div id="envScaleConflictBox" class="alert error" style="display:none;margin-top:4px;"></div>

          <div class="sec-title">公开污水厂样图导览（1.3×10⁴ m³/d 静态样图与动图）</div>
          <div class="row" style="gap:6px;">
            <button type="button" class="secondary" style="flex:1;" data-action="preview-env-asset" data-url="/assets/showcase/demo-environmental-tour.gif" data-caption="1.3×10⁴ m³/d 污水厂主水线与污泥线导览动图（样图导览）">▶ 播放水线/泥线导览动图</button>
            <button type="button" class="secondary" data-action="preview-env-asset" data-url="/assets/showcase/municipal-elevation-2d.png" data-caption="1.3×10⁴ m³/d 污水处理厂水力及污泥流程高程布置样图（静态全图）">🔍 高清静态全图</button>
          </div>
          <div class="tpl-grid">
            <button type="button" class="tpl-card" data-action="preview-env-asset" data-url="/assets/showcase/demo-environmental-tour.gif" data-caption="① 格栅及提升泵房 → 一次提升进重力流构筑物 (地面 ±0.00m)">
              <strong>① 格栅及提升泵房</strong><span>地面 ±0.00m · 潜污泵提升</span>
            </button>
            <button type="button" class="tpl-card" data-action="preview-env-asset" data-url="/assets/showcase/demo-environmental-tour.gif" data-caption="③ 改良 SBR 生化反应池 → 最高水位 +2.70m / 最低水位 +1.20m">
              <strong>③ 改良 SBR 反应池</strong><span>+2.70m / +1.20m · 核心生化</span>
            </button>
            <button type="button" class="tpl-card" data-action="preview-env-asset" data-url="/assets/showcase/municipal-elevation-2d.png" data-caption="④ 混凝沉淀过滤与紫外消毒 → 设计水面 +1.95m 达标尾水排放">
              <strong>④ 深度过滤与消毒</strong><span>水面 +1.95m · 尾水达标</span>
            </button>
            <button type="button" class="tpl-card" data-action="preview-env-asset" data-url="/assets/showcase/municipal-elevation-2d.png" data-caption="⑤ 污泥重力浓缩与脱水机房 → 独立污泥线与上清液回流闭环">
              <strong>⑤ 污泥浓缩脱水线</strong><span>泥线独立高程 · 回流闭环</span>
            </button>
          </div>

          <div class="sec-title">导入给排水/厂区管网或天正建筑 DXF / DWG 底图</div>
          <button type="button" class="dropzone" data-action="trigger-upload" data-mode="dxf">📂 上传现有总平管网 / 天正建筑 .dxf / .dwg 底图进入画布点选改图或代理重建</button>
        `;
        syncEnvModeFields();
        if (typeof checkEnvScaleConflict2D === "function") checkEnvScaleConflict2D();
      } else if (activeTab === "revise") {
        renderReviseSidebar();
      }
      if (typeof syncActionFooterForMode2D === "function") syncActionFooterForMode2D();
    }

    function fillAssemblyBomDemo() {
      document.getElementById("m2dBrief").value = [
        "# 导向支架钻孔夹具总装",
        "图号：JZ-03-00",
        "图幅：A2",
        "类型：装配图",
        "外径：160 mm",
        "内孔：52 mm",
        "节圆直径：116 mm",
        "安装孔：6×Φ14",
        "厚度：24 mm",
        "技术要求：1. 装配前所有配合面去毛刺并清洗干净。",
        "技术要求：2. 紧固螺钉按对角顺序均匀拧紧。",
        "",
        "序号 | 零件名称 | 数量 | 材料",
        "1 | 夹具体 | 1 | 45钢",
        "2 | 定位套 | 1 | 40Cr",
        "3 | 导向支架 | 1 | HT150",
        "4 | 法兰压紧螺栓 | 1 | 45钢",
        "5 | 定向挡销 | 1 | GCr15",
        "6 | 可换钻模板 | 2 | 45钢"
      ].join("\n");
    }

    function syncM2DFormVisibility() {
      const fam = document.getElementById("m2dFamily").value;
      const box = document.getElementById("m2dParamFields");
      if (fam === "spur-gear") {
        document.getElementById("m2dName").value = "直齿圆柱齿轮";
        document.getElementById("m2dNo").value = "GEAR-2026-01";
        document.getElementById("m2dMat").value = "45钢";
        box.innerHTML = `
          <div class="field"><label>模数 m (mm)</label><input type="number" id="g_m" value="3" step="0.5" /></div>
          <div class="field"><label>齿数 z</label><input type="number" id="g_z" value="28" /></div>
          <div class="field"><label>齿宽 b (mm)</label><input type="number" id="g_b" value="30" /></div>
          <div class="field"><label>轴孔径 d0 (mm)</label><input type="number" id="g_bore" value="24" /></div>
        `;
      } else if (fam === "bearing-cap") {
        document.getElementById("m2dName").value = "减速器轴承透盖";
        document.getElementById("m2dNo").value = "CAP-2026-02";
        document.getElementById("m2dMat").value = "HT200";
        box.innerHTML = `
          <div class="field"><label>凸缘外径 (mm)</label><input type="number" id="bc_od" value="130" /></div>
          <div class="field"><label>止口外径 (mm)</label><input type="number" id="bc_sp" value="90" /></div>
          <div class="field"><label>轴通孔径 (mm)</label><input type="number" id="bc_id" value="42" /></div>
          <div class="field"><label>总高度 (mm)</label><input type="number" id="bc_h" value="32" /></div>
          <div class="field"><label>凸缘厚度 (mm)</label><input type="number" id="bc_ft" value="12" /></div>
          <div class="field"><label>螺钉节圆 BCD</label><input type="number" id="bc_bcd" value="110" /></div>
          <div class="field"><label>螺钉孔数</label><input type="number" id="bc_hc" value="6" /></div>
          <div class="field"><label>螺钉孔径 (mm)</label><input type="number" id="bc_hd" value="9" /></div>
        `;
      } else if (fam === "ribbed-bracket") {
        document.getElementById("m2dName").value = "带加强筋L型支座";
        document.getElementById("m2dNo").value = "BRK-RIB-03";
        document.getElementById("m2dMat").value = "Q235B";
        box.innerHTML = `
          <div class="field"><label>底板长 L (mm)</label><input type="number" id="rb_l" value="130" /></div>
          <div class="field"><label>底板宽 W (mm)</label><input type="number" id="rb_w" value="84" /></div>
          <div class="field"><label>支座总高 H (mm)</label><input type="number" id="rb_h" value="92" /></div>
          <div class="field"><label>底板/立板厚 (mm)</label><input type="number" id="rb_t" value="14" /></div>
          <div class="field"><label>加强筋厚 (mm)</label><input type="number" id="rb_rt" value="10" /></div>
          <div class="field"><label>立板轴承孔 (mm)</label><input type="number" id="rb_bd" value="28" /></div>
          <div class="field"><label>底板安装孔径 (mm)</label><input type="number" id="rb_hd" value="12" /></div>
        `;
      } else if (fam === "flange") {
        document.getElementById("m2dName").value = "连接法兰盘";
        document.getElementById("m2dNo").value = "FLG-2026-01";
        box.innerHTML = `
          <div class="field"><label>外径 OD (mm)</label><input type="number" id="f_od" value="140" /></div>
          <div class="field"><label>内孔 ID (mm)</label><input type="number" id="f_id" value="48" /></div>
          <div class="field"><label>厚度 T (mm)</label><input type="number" id="f_th" value="20" /></div>
          <div class="field"><label>节圆直径 BCD (mm)</label><input type="number" id="f_bcd" value="102" /></div>
          <div class="field"><label>螺栓孔数</label><input type="number" id="f_hc" value="4" /></div>
          <div class="field"><label>螺栓孔径 (mm)</label><input type="number" id="f_hd" value="14" /></div>
        `;
      } else if (fam === "stepped-shaft") {
        document.getElementById("m2dName").value = "阶梯传动轴";
        box.innerHTML = `
          <div class="field"><label>轴段1 直径×长度</label><input id="s_1" value="26×32" /></div>
          <div class="field"><label>轴段2 直径×长度</label><input id="s_2" value="40×50" /></div>
          <div class="field"><label>轴段3 直径×长度</label><input id="s_3" value="22×28" /></div>
        `;
      } else {
        document.getElementById("m2dName").value = "圆角腰形槽安装板";
        box.innerHTML = `
          <div class="field"><label>板宽 W (mm)</label><input type="number" id="b_w" value="140" /></div>
          <div class="field"><label>板高 H (mm)</label><input type="number" id="b_h" value="80" /></div>
          <div class="field"><label>板厚 T (mm)</label><input type="number" id="b_t" value="12" /></div>
          <div class="field"><label>圆角 R (mm)</label><input type="number" id="b_r" value="8" /></div>
          <div class="field"><label>腰形槽长 (mm)</label><input type="number" id="b_sl" value="46" /></div>
          <div class="field"><label>腰形槽宽 (mm)</label><input type="number" id="b_sw" value="14" /></div>
        `;
      }
    }

    let external3DState = { primaryPath: "", primaryName: "", toolPath: "", toolName: "" };

    function syncM3DFields() {
      const m = document.getElementById("m3dMode").value;
      const box = document.getElementById("m3dDynamic");
      if (m === "assembly_coupled_3d") {
        box.innerHTML = `
          <div class="field full">
            <label>装配体模板族 (声明式 AssemblyMateSpec · 同轴/贴合配合 + 国标紧固件选长)</label>
            <select id="asmChgFamily" data-change="sync-asm-presets">
              <option value="drilling_jig">🛠 导向支架钻孔夹具总装 (JZ-03-00 · 底板+钻套+GB/T 70.1沉头螺钉)</option>
              <option value="flange_bolted_joint">⭕ 对夹螺栓连接带颈法兰总装 (FLJ-01-00 · 双法兰+缠绕垫+GB/T 5782螺栓)</option>
              <option value="bearing_cap_assembly">🔩 减速器轴承座透盖总装 (BCA-02-00 · 止口透盖+调整垫片+GB/T 70.1螺钉)</option>
            </select>
          </div>
          <div id="asmPresetChips" class="tpl-grid" style="margin-bottom:6px;"></div>
          <div class="field full">
            <label>工程变更指令 (基于上一轮基线增量重算；留空则生成 v0 基线总装)</label>
            <input id="asmChgPrompt" placeholder="例如：把这套夹具的底板加厚 5 mm" />
          </div>
          <div class="row" style="gap:6px;margin:6px 0;">
            <button type="button" class="secondary" id="btnAsmInitBaseline" style="flex:1;font-size:12px;" data-action="run-coupled-asm" data-baseline="1">🏗 生成 v0 装配基线</button>
            <button type="button" class="primary" id="btnAsmPropagateChange" style="flex:1.25;font-size:12px;" data-action="run-coupled-asm" data-baseline="0">⚡ 执行工程变更联动</button>
          </div>
          <div id="asmCoupledImpactCard" style="display:none;margin-top:8px;"></div>
        `;
        syncAsmFamilyPresets();
      } else if (m === "external_3d_project") {
        box.innerHTML = `
          <button type="button" class="dropzone" data-action="trigger-upload" data-mode="model3d">📦 上传 STEP / STP / CATPart / CATProduct 等三维模型</button>
          <div class="hint">可直接上传 CATIA 导出的 STEP / STP，或先上传原始文件再选择配套 STEP。</div>
          <div id="ext3dFileInfo" style="font-size:11.5px;color:var(--muted);margin:5px 0;">
            ${external3DState.primaryPath ? `已加载主模型：${esc(external3DState.primaryName)}` : "尚未上传外部 3D 模型（上传 .stl/.obj 即可在右侧实时 3D 交互预览）"}
          </div>
          <div id="ext3dPreflight" hidden>
            <button type="button" class="secondary" data-action="inspect-catia-product">预检原生文件（只读）</button>
            <div class="hint" role="status" id="ext3dPreflightResult"></div>
          </div>
          <div id="ext3dCompanionGroup" hidden>
            <label for="ext3dCompanion">配套几何 STEP / STP（可选）</label>
            <input id="ext3dCompanion" type="file" accept=".step,.stp" />
            <button type="button" class="secondary" data-action="clear-companion-step">清除配套文件</button>
            <div class="hint">选择后将用 STEP 的几何出图。CATProduct 需要同版完整装配 STEP，生成后请复核位置。要做原尺寸解析投影，请直接加载已转换的装配 STEP。</div>
          </div>
          <div class="form-grid">
            <div class="field full"><label>工程图名</label><input id="ext3dProjName" value="${esc(external3DState.primaryName ? external3DState.primaryName.replace(/\.[^.]+$/, "") : "外部三维零件消隐三视图")}" /></div>
            <div class="field"><label>图号</label><input id="ext3dDrawNo" value="HLR-01" /></div>
            <div class="field"><label for="ext3dAction">投影输出</label>
              <select id="ext3dAction" data-change="sync-projection">
                <option value="project_hlr">带图框工程图</option>
                <option id="ext3dAnalyticOption" value="project_analytic_hlr">解析投影 DXF（原尺寸）</option>
              </select>
            </div>
            <div class="field">
              <label>剖视方式</label>
              <select id="ext3dSection" data-change="sync-projection">
                <option value="none" selected>三视图（主/俯/左消隐）</option>
                <option value="full">全剖视图 (Full Section)</option>
                <option value="half">半剖视图 (Half Section)</option>
              </select>
            </div>
            <div class="field"><label for="ext3dY">模型 Y 坐标 (mm)</label>
              <input id="ext3dY" type="number" step="any" disabled placeholder="默认取包围盒中点" />
            </div>
            <div class="field">
              <label>图幅规格</label>
              <select id="ext3dSheet">
                <option value="A3" selected>A3</option>
                <option value="A2">A2</option>
                <option value="A1">A1</option>
                <option value="A4">A4</option>
                <option value="A0">A0</option>
              </select>
            </div>
            <div class="field"><label for="ext3dScale">图纸比例</label>
              <input id="ext3dScale" placeholder="自动，例如 1:2" />
            </div>
          </div>
          <div class="row" style="gap:6px;margin-top:6px;">
            <button type="button" class="primary" id="btnProject3DNow" style="flex:1;font-size:12px;" data-action="run-project-3d">📐 生成消隐三视图 / 剖视 DXF</button>
          </div>
          <div id="ext3dBooleanGroup">
          <div class="sec-title" style="margin-top:8px;">可选：双 STEP 实体布尔运算 (cut / fuse / common)</div>
          <div class="row" style="gap:6px;margin:4px 0;">
            <button type="button" class="secondary" style="flex:1;font-size:11.5px;" data-action="trigger-upload" data-mode="step-tool">🧩 上传第二个工具 STEP</button>
            <select id="ext3dBoolOp" aria-label="布尔运算类型" style="background:#080d18;border:1px solid var(--border);color:#f1f5f9;border-radius:6px;padding:5px 8px;font-size:12px;">
              <option value="cut">差集 (cut)</option>
              <option value="fuse">并集 (fuse)</option>
              <option value="common">交集 (common)</option>
            </select>
          </div>
          <div id="ext3dToolInfo" style="font-size:11px;color:var(--muted);margin-bottom:5px;">
            ${external3DState.toolPath ? `工具模型：${esc(external3DState.toolName)}` : "如需对两个 STEP 模型做布尔运算，请再上传工具 STEP"}
          </div>
          <button type="button" class="secondary" id="btnBoolStepNow" style="width:100%;font-size:12px;" data-action="run-boolean-step">⚡ 执行双 STEP 布尔运算并核对体积</button>
          </div>
        `;
        syncProjectionFields();
      } else if (m === "spur_gear_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>模数 m (mm)</label><input type="number" id="g3_m" value="3" step="0.5" /></div>
            <div class="field"><label>齿数 z</label><input type="number" id="g3_z" value="28" /></div>
            <div class="field"><label>齿宽 b (mm)</label><input type="number" id="g3_b" value="30" /></div>
            <div class="field"><label>轴孔径 d0 (mm)</label><input type="number" id="g3_bore" value="24" /></div>
          </div>
        `;
      } else if (m === "bearing_cap_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>凸缘外径 (mm)</label><input type="number" id="bc3_od" value="130" /></div>
            <div class="field"><label>止口外径 (mm)</label><input type="number" id="bc3_sp" value="90" /></div>
            <div class="field"><label>轴通孔径 (mm)</label><input type="number" id="bc3_id" value="42" /></div>
            <div class="field"><label>总高度 (mm)</label><input type="number" id="bc3_h" value="32" /></div>
            <div class="field"><label>凸缘厚度 (mm)</label><input type="number" id="bc3_ft" value="12" /></div>
            <div class="field"><label>螺钉节圆 BCD</label><input type="number" id="bc3_bcd" value="110" /></div>
            <div class="field"><label>螺钉孔数</label><input type="number" id="bc3_hc" value="6" /></div>
            <div class="field"><label>螺钉孔径 (mm)</label><input type="number" id="bc3_hd" value="9" /></div>
          </div>
        `;
      } else if (m === "ribbed_bracket_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>底板长 L (mm)</label><input type="number" id="rb3_l" value="130" /></div>
            <div class="field"><label>底板宽 W (mm)</label><input type="number" id="rb3_w" value="84" /></div>
            <div class="field"><label>支座总高 H (mm)</label><input type="number" id="rb3_h" value="92" /></div>
            <div class="field"><label>底板/立板厚 (mm)</label><input type="number" id="rb3_t" value="14" /></div>
            <div class="field"><label>加强筋厚 (mm)</label><input type="number" id="rb3_rt" value="10" /></div>
            <div class="field"><label>立板轴承孔 (mm)</label><input type="number" id="rb3_bd" value="28" /></div>
            <div class="field"><label>底板安装孔径 (mm)</label><input type="number" id="rb3_hd" value="12" /></div>
          </div>
        `;
      } else if (m === "compound_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>底板长度 W (mm)</label><input type="number" id="c3_w" value="150" /></div>
            <div class="field"><label>底板宽度 D (mm)</label><input type="number" id="c3_d" value="96" /></div>
            <div class="field"><label>底板厚度 H (mm)</label><input type="number" id="c3_h" value="18" /></div>
            <div class="field"><label>底板圆角 R (mm)</label><input type="number" id="c3_r" value="8" /></div>
            <div class="field"><label>中心圆柱凸台外径</label><input type="number" id="c3_bd" value="54" /></div>
            <div class="field"><label>中心凸台高度</label><input type="number" id="c3_bh" value="24" /></div>
            <div class="field"><label>中心轴承通孔径</label><input type="number" id="c3_bbore" value="26" /></div>
            <div class="field"><label>四角沉头孔 M8/Φ9×Φ15</label><input type="number" id="c3_cb" value="4" disabled /></div>
          </div>
        `;
      } else if (m === "loft_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>底截面矩形宽 W (mm)</label><input type="number" id="lf3_w" value="120" /></div>
            <div class="field"><label>底截面矩形深 D (mm)</label><input type="number" id="lf3_d" value="84" /></div>
            <div class="field"><label>顶截面圆外径 (mm)</label><input type="number" id="lf3_topd" value="64" /></div>
            <div class="field"><label>放样总高 H (mm)</label><input type="number" id="lf3_h" value="90" /></div>
            <div class="field"><label>底面圆角 R (mm)</label><input type="number" id="lf3_cr" value="10" /></div>
            <div class="field"><label>空心壁厚 (0=实心, mm)</label><input type="number" id="lf3_wt" value="5" min="0" /></div>
          </div>
        `;
      } else if (m === "sweep_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>管外径 OD (mm)</label><input type="number" id="sw3_od" value="42" /></div>
            <div class="field"><label>内通孔径 ID (0=实心)</label><input type="number" id="sw3_id" value="30" min="0" /></div>
            <div class="field"><label>入口直段长 L1 (mm)</label><input type="number" id="sw3_l1" value="85" /></div>
            <div class="field"><label>出口折向长 L2 (mm)</label><input type="number" id="sw3_l2" value="85" /></div>
            <div class="field"><label>弯头中心曲率半径 R</label><input type="number" id="sw3_r" value="48" /></div>
          </div>
        `;
      } else if (m === "shell_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>壳体外长 W (mm)</label><input type="number" id="shl3_w" value="140" /></div>
            <div class="field"><label>壳体外宽 D (mm)</label><input type="number" id="shl3_d" value="96" /></div>
            <div class="field"><label>壳体外高 H (mm)</label><input type="number" id="shl3_h" value="56" /></div>
            <div class="field"><label>均匀抽壳壁厚 t (mm)</label><input type="number" id="shl3_t" value="4" /></div>
            <div class="field"><label>外侧圆角 R (mm)</label><input type="number" id="shl3_r" value="10" /></div>
            <div class="field">
              <label>开口面</label>
              <select id="shl3_open">
                <option value="top" selected>顶面敞口 (top)</option>
                <option value="bottom">底面敞口 (bottom)</option>
              </select>
            </div>
          </div>
        `;
      } else if (m === "boolean_csg_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>阀体底座长 W (mm)</label><input type="number" id="csg3_w" value="110" /></div>
            <div class="field"><label>阀体底座宽 D (mm)</label><input type="number" id="csg3_d" value="80" /></div>
            <div class="field"><label>底座高度 H (mm)</label><input type="number" id="csg3_h" value="48" /></div>
            <div class="field"><label>正交圆筒外径 (mm)</label><input type="number" id="csg3_bd" value="58" /></div>
            <div class="field"><label>竖向通流内孔 (mm)</label><input type="number" id="csg3_id" value="32" /></div>
            <div class="field"><label>相贯过渡圆角 R (mm)</label><input type="number" id="csg3_fr" value="4" min="0" /></div>
          </div>
        `;
      } else if (m === "flange_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>法兰外径 (mm)</label><input type="number" id="f3_od" value="145" /></div>
            <div class="field"><label>中心通孔 (mm)</label><input type="number" id="f3_id" value="46" /></div>
            <div class="field"><label>底盘厚度 (mm)</label><input type="number" id="f3_th" value="18" /></div>
            <div class="field"><label>法兰颈外径 (mm)</label><input type="number" id="f3_hdia" value="74" /></div>
            <div class="field"><label>法兰颈高度 (mm)</label><input type="number" id="f3_hh" value="22" /></div>
            <div class="field"><label>节圆直径 BCD</label><input type="number" id="f3_bcd" value="108" /></div>
            <div class="field"><label>螺栓孔数</label><input type="number" id="f3_hc" value="6" /></div>
            <div class="field"><label>螺栓孔径 (mm)</label><input type="number" id="f3_hd" value="12" /></div>
          </div>
        `;
      } else if (m === "stepped_shaft_3d") {
        box.innerHTML = `
          <div class="form-grid">
            <div class="field"><label>第1段 长度,直径</label><input id="sh3_1" value="30,26" /></div>
            <div class="field"><label>第2段 长度,直径</label><input id="sh3_2" value="46,42" /></div>
            <div class="field"><label>第3段 长度,直径</label><input id="sh3_3" value="28,22" /></div>
            <div class="field"><label>轴向中心通孔 (mm)</label><input type="number" id="sh3_bore" value="10" /></div>
          </div>
        `;
      } else {
        box.innerHTML = `
          <div class="field full">
            <label>一句口语描述三维零件</label>
            <textarea id="m3dBriefTxt">做一个304不锈钢带颈法兰，外径150内孔48底盘厚18颈径76颈高24，在112的分布圆上均布6个12的孔</textarea>
          </div>
        `;
      }
      if (typeof syncActionFooterForMode2D === "function") syncActionFooterForMode2D();
    }

    function renderPavTable() {
      const tb = document.getElementById("pavTableBody");
      if (!tb) return;
      tb.innerHTML = "";
      pavLayers.forEach((l, i) => {
        const tr = document.createElement("tr");
        const cell = (field, type) => {
          const td = document.createElement("td");
          const inp = document.createElement("input");
          if (type) inp.type = type;
          inp.value = l[field] ?? "";
          inp.onchange = () => { pavLayers[i][field] = type === "number" ? +inp.value : inp.value; };
          td.appendChild(inp);
          return td;
        };
        tr.append(cell("name"), cell("material"), cell("thickness", "number"));
        const tdDel = document.createElement("td");
        const del = document.createElement("button");
        del.className = "ghost";
        del.type = "button";
        del.textContent = "×";
        del.setAttribute("aria-label", "删除该结构层");
        del.onclick = () => { pavLayers.splice(i, 1); renderPavTable(); };
        tdDel.appendChild(del);
        tr.appendChild(tdDel);
        tb.appendChild(tr);
      });
    }
    function addPavLayer() { pavLayers.push({ name: "结构层", material: "级配碎石", thickness: 150 }); renderPavTable(); }

    // ===================== Build Request Payload from Visual Forms =====================
    // Required numeric field: an empty / non-numeric value is an input error, never a silent 0.
    function numField(id) {
      const el = document.getElementById(id);
      const raw = String(el?.value ?? "").trim();
      const v = Number(raw);
      if (!el || raw === "" || !Number.isFinite(v)) {
        const lbl = el?.closest?.(".field")?.querySelector?.("label")?.textContent?.trim() || id;
        el?.focus?.();
        throw new Error(`请填写有效数值：${lbl}`);
      }
      return v;
    }
    // Optional numeric field: fall back when empty or invalid.
    function optNumField(id, fallback) {
      const raw = String(document.getElementById(id)?.value ?? "").trim();
      const v = Number(raw);
      return raw !== "" && Number.isFinite(v) ? v : fallback;
    }

    // Keep each tab's form values when switching tabs (the sidebar is re-rendered per tab),
    // and persist drafts in sessionStorage so accidental page refreshes do not wipe parameters.
    const sidebarFormState2D = (typeof studioReadPref === "function" && studioReadPref("sidebarForms", null, true)) || {};
    function snapshotSidebarForm2D(tab) {
      const body = document.getElementById("sidebarBody");
      if (!tab || tab === "revise" || !body?.querySelectorAll) return;
      const vals = {};
      body.querySelectorAll("input[id], select[id], textarea[id]").forEach(el => {
        if (el.type === "file" || el.type === "password") return;
        vals[el.id] = (el.type === "checkbox" || el.type === "radio") ? { c: el.checked } : { v: el.value };
      });
      if (Object.keys(vals).length) {
        sidebarFormState2D[tab] = vals;
        if (typeof studioWritePref === "function") studioWritePref("sidebarForms", sidebarFormState2D, true);
      }
    }
    function restoreSidebarForm2D(tab) {
      const vals = sidebarFormState2D[tab];
      const body = document.getElementById("sidebarBody");
      if (!vals || !body?.querySelectorAll) return;
      const fields = () => Array.from(body.querySelectorAll("input[id], select[id], textarea[id]"));
      // Selects first (they may rebuild dependent fields via onchange), then the free-form fields.
      for (const el of fields().filter(e => e.tagName === "SELECT")) {
        const st = vals[el.id];
        if (st && "v" in st && el.value !== st.v && Array.from(el.options || []).some(o => o.value === st.v)) {
          el.value = st.v;
          el.dispatchEvent(new Event("change", { bubbles: true }));
        }
      }
      for (const el of fields().filter(e => e.tagName !== "SELECT")) {
        const st = vals[el.id];
        if (!st || el.type === "file" || el.type === "password") continue;
        if ("c" in st) el.checked = st.c; else el.value = st.v;
      }
      if (tab === "envsci" && typeof checkEnvScaleConflict2D === "function") checkEnvScaleConflict2D();
      if (typeof syncActionFooterForMode2D === "function") syncActionFooterForMode2D();
    }

    let envTitleManualEdited2D = false;
    function formatEnvCapWan2D(capWan) {
      const n = Number(capWan);
      if (!Number.isFinite(n)) return "2.5";
      return String(Number(n.toFixed(4)));
    }
    function defaultEnvTitleForCap2D(capWan) {
      return `${formatEnvCapWan2D(capWan)}×10⁴ m³/d 城镇污水处理厂水力及污泥流程高程图`;
    }
    function _isAutoGeneratedEnvTitle2D(txt) {
      const t = String(txt || "").trim();
      if (!t) return true;
      return /^\d+(?:\.\d+)?\s*[×xX*]\s*10(?:\^4|⁴)\s*m³\/d\s*城镇污水处理厂水力及污泥流程高程图$/i.test(t);
    }
    function parseEnvTitleScaleM3d2D(titleText) {
      const t = String(titleText || "").trim();
      if (!t) return null;
      const mSci = t.match(/(\d+(?:\.\d+)?)\s*[×xX*]\s*10(?:\^4|⁴)\s*(?:m³\/d|m3\/d|立方米\/日|吨\/日|t\/d)?/i);
      if (mSci) {
        const wan = Number(mSci[1]);
        if (Number.isFinite(wan) && wan > 0) return { m3d: Math.round(wan * 10000), matchedText: mSci[0].trim() };
      }
      const mWan = t.match(/(\d+(?:\.\d+)?)\s*万\s*(?:m³\/d|m3\/d|立方米\/日|吨\/日|t\/d|方\/天|方)/i);
      if (mWan) {
        const wan = Number(mWan[1]);
        if (Number.isFinite(wan) && wan > 0) return { m3d: Math.round(wan * 10000), matchedText: mWan[0].trim() };
      }
      const mRaw = t.match(/(?:^|[^0-9.^⁴])(\d{3,9}(?:\.\d+)?)\s*(?:m³\/d|m3\/d|立方米\/日|吨\/日|t\/d)/i);
      if (mRaw) {
        const v = Number(mRaw[1]);
        if (Number.isFinite(v) && v > 0) return { m3d: Math.round(v), matchedText: `${mRaw[1]} m³/d` };
      }
      return null;
    }
    function checkEnvScaleConflict2D() {
      const titleEl = document.getElementById("envTitle");
      const capEl = document.getElementById("envCap");
      const boxEl = document.getElementById("envScaleConflictBox");
      const capWan = Math.max(0.2, optNumField("envCap", 2.5));
      const paramM3d = Math.round(capWan * 10000);
      const titleVal = String(titleEl?.value ?? "").trim();
      const parsed = parseEnvTitleScaleM3d2D(titleVal);
      const _esc = typeof esc === "function" ? esc : (s => String(s ?? ""));
      if (parsed && Math.abs(parsed.m3d - paramM3d) >= 1) {
        titleEl?.classList?.add?.("input-conflict");
        capEl?.classList?.add?.("input-conflict");
        if (boxEl) {
          boxEl.style.display = "block";
          boxEl.innerHTML =
            `<div><strong>⚠️ 图名规模与设计规模不一致</strong></div>` +
            `<div style="margin-top:3px;">• 工程图名标称规模：<strong>${_esc(parsed.m3d)} m³/d</strong>（${_esc(parsed.matchedText)}）</div>` +
            `<div>• 设计规模参数输入：<strong>${_esc(paramM3d)} m³/d</strong>（${_esc(formatEnvCapWan2D(capWan))}×10⁴ m³/d）</div>` +
            `<button type="button" class="secondary" data-action="sync-env-title-scale" style="margin-top:6px;font-size:11.5px;">🔄 一键同步图名为 ${_esc(formatEnvCapWan2D(capWan))}×10⁴ m³/d</button>`;
        }
        return { conflict: true, titleM3d: parsed.m3d, paramM3d, capWan, matchedText: parsed.matchedText };
      }
      titleEl?.classList?.remove?.("input-conflict");
      capEl?.classList?.remove?.("input-conflict");
      if (boxEl?.style) {
        boxEl.style.display = "none";
        boxEl.innerHTML = "";
      }
      return { conflict: false, titleM3d: parsed?.m3d ?? null, paramM3d, capWan };
    }
    function onEnvCapInput2D() {
      const titleEl = document.getElementById("envTitle");
      const capWan = Math.max(0.2, optNumField("envCap", 2.5));
      if (titleEl && (!envTitleManualEdited2D || _isAutoGeneratedEnvTitle2D(titleEl.value))) {
        titleEl.value = defaultEnvTitleForCap2D(capWan);
        envTitleManualEdited2D = false;
      }
      checkEnvScaleConflict2D();
    }
    function onEnvTitleInput2D() {
      const titleEl = document.getElementById("envTitle");
      const capWan = Math.max(0.2, optNumField("envCap", 2.5));
      const curVal = String(titleEl?.value ?? "").trim();
      envTitleManualEdited2D = Boolean(curVal) && !_isAutoGeneratedEnvTitle2D(curVal) && curVal !== defaultEnvTitleForCap2D(capWan);
      checkEnvScaleConflict2D();
    }
    function syncEnvTitleScale2D() {
      const titleEl = document.getElementById("envTitle");
      const capWan = Math.max(0.2, optNumField("envCap", 2.5));
      envTitleManualEdited2D = false;
      if (titleEl) titleEl.value = defaultEnvTitleForCap2D(capWan);
      checkEnvScaleConflict2D();
      setAlert(`✅ 已将工程图名与设计规模统一为 ${formatEnvCapWan2D(capWan)}×10⁴ m³/d（${Math.round(capWan * 10000)} m³/d）`, "ok");
    }

    function buildGeneratePayload() {
      if (activeTab === "revise") {
        throw new Error("当前处于局部精改模式，请先加载图纸并使用改图操作按钮");
      }
      if (activeTab === "mech2d") {
        const stdProf = document.getElementById("m2dStdProfile")?.value || "gb-mechanical";
        const proSym = document.getElementById("chkProSymbols") ? document.getElementById("chkProSymbols").checked : true;
        const brief = document.getElementById("m2dBrief").value.trim();
        if (brief) return { domain: "mechanical_2d", markdown_brief: brief, standard_profile: stdProf, include_pro_symbols: proSym };
        const fam = document.getElementById("m2dFamily").value;
        const name = document.getElementById("m2dName").value.trim() || "机械零件";
        const dno = document.getElementById("m2dNo").value.trim() || "MECH-01";
        const mat = document.getElementById("m2dMat").value.trim() || "45钢";
        let md = `# ${name}\n图号：${dno}\n材料：${mat}\n`;
        if (fam === "spur-gear") {
          md += `模数：${numField("g_m")} mm\n齿数：${numField("g_z")}\n齿宽：${numField("g_b")} mm\n轴孔：${numField("g_bore")} mm\n`;
        } else if (fam === "bearing-cap") {
          md += `轴承透盖\n外径：${numField("bc_od")} mm\n止口直径：${numField("bc_sp")} mm\n内孔：${numField("bc_id")} mm\n高度：${numField("bc_h")} mm\n厚度：${numField("bc_ft")} mm\n节圆直径：${numField("bc_bcd")} mm\n安装孔：${numField("bc_hc")}×Φ${numField("bc_hd")}\n`;
        } else if (fam === "ribbed-bracket") {
          md += `加强筋直角支座\n底板长：${numField("rb_l")} mm\n底板宽：${numField("rb_w")} mm\n总高：${numField("rb_h")} mm\n厚度：${numField("rb_t")} mm\n加强筋厚：${numField("rb_rt")} mm\n轴承孔：${numField("rb_bd")} mm\n安装孔径：${numField("rb_hd")} mm\n`;
        } else if (fam === "flange") {
          md += `外径：${numField("f_od")} mm\n内孔：${numField("f_id")} mm\n厚度：${numField("f_th")} mm\n`;
          const hc = numField("f_hc");
          if (hc > 0) md += `节圆直径：${numField("f_bcd")} mm\n安装孔：${hc}×Φ${numField("f_hd")}\n`;
        } else if (fam === "stepped-shaft") {
          ["s_1", "s_2", "s_3"].forEach((id, idx) => {
            const v = document.getElementById(id).value.trim();
            if (v) md += `轴段${idx + 1}：Φ${v}\n`;
          });
        } else {
          md += `宽度：${numField("b_w")} mm\n高度：${numField("b_h")} mm\n厚度：${numField("b_t")} mm\n圆角：R${numField("b_r")}\n腰形槽长：${numField("b_sl")} mm\n腰形槽宽：${numField("b_sw")} mm\n`;
        }
        return { domain: "mechanical_2d", markdown_brief: md, standard_profile: stdProf, include_pro_symbols: proSym };
      }

      if (activeTab === "model3d") {
        const m = document.getElementById("m3dMode").value;
        if (m === "assembly_coupled_3d") {
          throw new Error("当前装配变更联动模式请点击表单内的「生成 v0 装配基线」或「执行工程变更联动」按钮");
        }
        if (m === "external_3d_project") {
          throw new Error("当前外部 3D 模型投影模式请点击表单内的「生成消隐三视图 / 剖视 DXF」按钮");
        }
        const with2d = document.getElementById("chk3DWith2D").checked;
        if (m === "brief_3d") {
          return { domain: "model_3d", markdown_brief: document.getElementById("m3dBriefTxt").value.trim(), with_2d_sheet: with2d, run_native_cad: false };
        }
        let bodyObj;
        let pName = "三维参数化零件";
        let mat3d = "45钢";
        if (m === "spur_gear_3d") {
          pName = "直齿圆柱齿轮";
          bodyObj = {
            kind: "spur_gear_3d",
            module_mm: numField("g3_m"),
            teeth: numField("g3_z"),
            face_width: numField("g3_b"),
            bore_diameter: numField("g3_bore"),
            source_id: "src"
          };
        } else if (m === "bearing_cap_3d") {
          pName = "减速器轴承透盖";
          mat3d = "HT200";
          bodyObj = {
            kind: "bearing_cap_3d",
            flange_diameter: numField("bc3_od"),
            spigot_diameter: numField("bc3_sp"),
            bore_diameter: numField("bc3_id"),
            total_height: numField("bc3_h"),
            flange_thickness: numField("bc3_ft"),
            bolt_circle_diameter: numField("bc3_bcd"),
            hole_count: numField("bc3_hc"),
            hole_diameter: numField("bc3_hd"),
            source_id: "src"
          };
        } else if (m === "ribbed_bracket_3d") {
          pName = "带加强筋L型直角支座";
          mat3d = "Q235B";
          bodyObj = {
            kind: "ribbed_bracket_3d",
            base_length: numField("rb3_l"),
            base_width: numField("rb3_w"),
            total_height: numField("rb3_h"),
            base_thickness: numField("rb3_t"),
            wall_thickness: numField("rb3_t"),
            rib_thickness: numField("rb3_rt"),
            boss_hole_diameter: numField("rb3_bd"),
            mount_hole_diameter: numField("rb3_hd"),
            source_id: "src"
          };
        } else if (m === "compound_3d") {
          pName = "轴承凸台沉孔安装座";
          const w = numField("c3_w"), d = numField("c3_d"), h = numField("c3_h");
          const cx = w / 2 - 18, cy = d / 2 - 16;
          bodyObj = {
            kind: "compound_3d",
            base_shape: "box",
            width: w, depth: d, base_height: h,
            corner_radius: numField("c3_r"),
            bosses: [{
              kind: "cylinder_boss", x: 0, y: 0,
              diameter: numField("c3_bd"),
              height: numField("c3_bh"),
              bore_diameter: numField("c3_bbore")
            }],
            through_holes: [],
            counterbores: [
              { x: -cx, y: -cy, through_diameter: 9.0, cbore_diameter: 15.0, cbore_depth: 6.0 },
              { x: cx, y: -cy, through_diameter: 9.0, cbore_diameter: 15.0, cbore_depth: 6.0 },
              { x: cx, y: cy, through_diameter: 9.0, cbore_diameter: 15.0, cbore_depth: 6.0 },
              { x: -cx, y: cy, through_diameter: 9.0, cbore_diameter: 15.0, cbore_depth: 6.0 }
            ],
            source_id: "src"
          };
        } else if (m === "loft_3d") {
          pName = "圆-方过渡放样接管";
          mat3d = "304不锈钢";
          bodyObj = {
            kind: "loft_3d",
            sections: [
              { z: 0, shape: "rect", width: numField("lf3_w"), depth: numField("lf3_d"), corner_radius: optNumField("lf3_cr", 8) },
              { z: numField("lf3_h"), shape: "circle", diameter: numField("lf3_topd") }
            ],
            wall_thickness: optNumField("lf3_wt", 0),
            slices_per_span: 20,
            source_id: "src"
          };
        } else if (m === "sweep_3d") {
          pName = "空间90°导流弯管";
          mat3d = "304不锈钢";
          const l1 = numField("sw3_l1"), l2 = numField("sw3_l2");
          bodyObj = {
            kind: "sweep_3d",
            profile_shape: "circle",
            outer_diameter: numField("sw3_od"),
            bore_diameter: optNumField("sw3_id", 0),
            path_points: [[0, 0, 0], [l1, 0, 0], [l1, l2, 0]],
            bend_radius: optNumField("sw3_r", 40),
            source_id: "src"
          };
        } else if (m === "shell_3d") {
          pName = "圆角抽壳仪器箱体";
          mat3d = "ADC12铝合金";
          const wt = numField("shl3_t");
          bodyObj = {
            kind: "shell_3d",
            outer_width: numField("shl3_w"),
            outer_depth: numField("shl3_d"),
            outer_height: numField("shl3_h"),
            wall_thickness: wt,
            corner_radius: optNumField("shl3_r", 8),
            bottom_fillet_radius: Math.min(2.5, Math.max(0.5, wt * 0.6)),
            open_face: document.getElementById("shl3_open")?.value || "top",
            source_id: "src"
          };
        } else if (m === "boolean_csg_3d") {
          pName = "正交三通布尔阀体";
          mat3d = "QT450-10";
          const w = numField("csg3_w"), d = numField("csg3_d"), h = numField("csg3_h");
          const bd = numField("csg3_bd"), id = numField("csg3_id");
          bodyObj = {
            kind: "boolean_csg_3d",
            primitives: [
              { shape: "box", mode: "add", center: [0, 0, h / 2], width: w, depth: d, height: h },
              { shape: "cylinder", mode: "add", center: [0, 0, h / 2 + 16], axis: "z", diameter: bd, height: h + 32 },
              { shape: "cylinder", mode: "subtract", center: [0, 0, h / 2 + 16], axis: "z", diameter: id, height: h + 44 },
              { shape: "cylinder", mode: "subtract", center: [0, 0, h / 2], axis: "x", diameter: Math.max(10, id * 0.8), height: w + 20 }
            ],
            fillet_radius: optNumField("csg3_fr", 0),
            grid_resolution: 44,
            source_id: "src"
          };
        } else if (m === "flange_3d") {
          pName = "带颈连接法兰";
          bodyObj = {
            kind: "flange_3d",
            outer_diameter: numField("f3_od"),
            bore_diameter: numField("f3_id"),
            thickness: numField("f3_th"),
            hub_diameter: numField("f3_hdia"),
            hub_height: numField("f3_hh"),
            bolt_circle_diameter: numField("f3_bcd"),
            hole_count: numField("f3_hc"),
            hole_diameter: numField("f3_hd"),
            source_id: "src"
          };
        } else {
          pName = "空心多阶梯传动轴";
          // Accept full-width commas (Chinese IME) and validate each "长度,直径" pair before sending.
          const steps = ["sh3_1", "sh3_2", "sh3_3"].map(id => {
            const pair = String(document.getElementById(id).value || "").trim().split(/\s*[,，、\s]\s*/).filter(Boolean).map(Number);
            if (pair.length !== 2 || !pair.every(v => Number.isFinite(v) && v > 0)) {
              throw new Error(`阶梯轴分段格式应为「长度,直径」，例如 30,26（当前：${document.getElementById(id).value || "空"}）`);
            }
            return pair;
          });
          bodyObj = { kind: "stepped_shaft_3d", steps, bore_diameter: numField("sh3_bore"), source_id: "src" };
        }
        return {
          domain: "model_3d",
          with_2d_sheet: with2d,
          run_native_cad: false,
          spec: {
            schema_version: "1.0",
            project: { name: pName, drawing_number: "CAD3D-2026-01" },
            material: { text: mat3d, source_id: "src" },
            technical_notes: [{ text: "未注倒角 C1.5，去毛刺。", source_id: "src" }],
            body: bodyObj,
            provenance: [{ id: "src", file: "studio-form", locator: "form", confidence: 1.0 }]
          }
        };
      }

      if (activeTab === "sld") {
        const hvName = document.getElementById("sldHvName").value.trim();
        const lvName = document.getElementById("sldLvName").value.trim();
        const hvIn = numField("sldHvIn");
        const trCnt = numField("sldTrCount");
        const lvOut = numField("sldLvOut");
        return {
          domain: "electrical_sld",
          spec: {
            title: document.getElementById("sldTitle").value.trim(),
            sheet: { width_mm: 440, height_mm: 317 },
            title_block: { "专业": "电气", "比例": "示意", "图号": "SLD-01" },
            voltage_levels: [
              {
                name: hvName,
                bus: document.getElementById("sldHvBus").value,
                feeders: Array.from({ length: hvIn }, (_, i) => `${hvName}进线${i + 1}`),
                transformers: Array.from({ length: trCnt }, (_, i) => `${i + 1}#主变`),
                pt: 2
              },
              {
                name: lvName,
                bus: document.getElementById("sldLvBus").value,
                feeders: Array.from({ length: lvOut }, (_, i) => `${lvName}出线${i + 1}`),
                pt: 2,
                capacitors: numField("sldCap")
              }
            ]
          }
        };
      }

      if (activeTab === "bridge") {
        const role = document.getElementById("brgSheetRole")?.value || "05_cross";
        const proj = document.getElementById("brgProj")?.value.trim() || "4×25m 装配式预应力混凝土简支T梁桥";
        const spanRaw = (document.getElementById("brgSpanExpr")?.value || "4×25").split(/[×xX*]/);
        const nSpans = Math.max(1, parseInt(spanRaw[0] || "4", 10) || 4);
        const stdSpan = Math.max(10, parseFloat(spanRaw[1] || "25") || 25);
        const deckRaw = (document.getElementById("brgDeckExpr")?.value || "5片 / 9.0").split("/");
        const nGirders = Math.max(3, parseInt((deckRaw[0] || "5").replace(/[^\d]/g, ""), 10) || 5);
        const deckWidthM = Math.max(6.0, parseFloat(deckRaw[1] || "9.0") || 9.0);
        const pierPile = +(document.getElementById("brgPierPile")?.value || 21);
        const abutPile = +(document.getElementById("brgAbutPile")?.value || 15);
        const nTendons = +(document.getElementById("brgTendons")?.value || 5);
        const useWenchang = (nSpans === 4 && Math.abs(stdSpan - 25) < 0.01 && nGirders === 5);
        const baseSpec = {
          preset: useWenchang ? "wenchang" : "",
          project: proj,
          n_spans: nSpans,
          standard_span_m: stdSpan,
          n_girders: nGirders,
          deck_width_m: deckWidthM,
          pile_length_m: pierPile,
          abutment_pile_length_m: abutPile,
          n_tendons: nTendons
        };
        const mapRole = {
          "05_cross": ["t_girder_section", { ...baseSpec, drawing_no: "05", title: "主梁标准横断面及桥面铺装构造图" }],
          "03_elev": ["bridge_elevation", { ...baseSpec, drawing_no: "03", n_spans: nSpans, span_cm: stdSpan * 100, pile_length_cm: pierPile * 100, abutment_pile_length_cm: abutPile * 100 }],
          "06_girder": ["t_girder_general", { ...baseSpec, variant: "longitudinal", drawing_no: "06" }],
          "08_tendon": ["tendon_layout", { ...baseSpec, variant: "layout", drawing_no: "08" }],
          "09_coords": ["tendon_layout", { ...baseSpec, variant: "coordinates", drawing_no: "09" }],
          "10_webrebar": ["rebar_detail", { ...baseSpec, component: "t_girder_web", drawing_no: "10" }],
          "13_bearing": ["bearing_layout", { ...baseSpec, drawing_no: "13" }],
          "15_pier": ["pier_and_abutment", { ...baseSpec, variant: "pier", drawing_no: "15" }],
          "18_capsec": ["rebar_detail", { ...baseSpec, component: "pier_cap_secondary", drawing_no: "18" }],
          "19_1_tie": ["rebar_detail", { ...baseSpec, component: "tie_beam_joint", drawing_no: "19-1" }],
          "21_earwall": ["rebar_detail", { ...baseSpec, component: "abutment_ear_backwall", drawing_no: "21" }],
          "mech_env": ["mechanics_diagrams", { ...baseSpec, drawing_no: "MECH-01" }]
        };
        const [dtype, spec] = mapRole[role] || mapRole["05_cross"];
        return { domain: "civil_bridge", drawing_type: dtype, spec };
      }

      if (activeTab === "envsci") {
        const envMode = document.getElementById("envMode")?.value || "hydraulic_profile";
        const capWan = document.getElementById("envCap") ? Math.max(0.2, numField("envCap")) : Math.max(0.2, optNumField("envCap", 2.5));
        if (envMode !== "valve_vault" && typeof checkEnvScaleConflict2D === "function") {
          const scaleChk = checkEnvScaleConflict2D();
          if (scaleChk.conflict) {
            throw new Error(
              `工程图名标称规模（${scaleChk.titleM3d} m³/d，${scaleChk.matchedText}）与设计规模参数（${scaleChk.paramM3d} m³/d，即 ${formatEnvCapWan2D(capWan)}×10⁴ m³/d）不一致，请先点击“一键同步图名”或修改一致后再生成`
            );
          }
        }
        const proc = document.getElementById("envProc")?.value || "AAO";
        const outWl = optNumField("envOutWl", 1.85);
        const floodWl = optNumField("envFlood", 1.45);
        const valveDn = Math.round(optNumField("envValveDn", 600));
        const bioName = proc === "SBR" ? "改良SBR反应池" : "A2/O生物反应池";
        const procDesc = proc === "SBR" ? "改良SBR生化 + 混凝过滤 + 紫外消毒" : "A2/O生化 + 高效沉淀滤池 + 紫外消毒";
        const baseOut = outWl;
        if (envMode === "yard_piping") {
          return {
            domain: "environmental_wwtp",
            wwtp_mode: "yard_piping",
            dn_mm: valveDn,
            spec: {
              title: document.getElementById("envTitle")?.value.trim() || `${capWan}×10⁴ m³/d 污水处理厂综合管网平面及交叉净距图`,
              min_vertical_clearance_m: 0.15
            }
          };
        }
        if (envMode === "valve_vault") {
          return {
            domain: "environmental_wwtp",
            wwtp_mode: "valve_vault",
            dn_mm: valveDn,
            spec: { title: `DN${valveDn} 钢筋混凝土圆形/矩形标准阀门井大样图` }
          };
        }
        if (envMode === "storm_routing") {
          return {
            domain: "environmental_wwtp",
            wwtp_mode: "storm_routing",
            dn_mm: valveDn,
            spec: {
              design_flow_m3_d: Math.round(capWan * 10000),
              storm_peak_factor: 2.6,
              receiving_high_tide_m: floodWl + 0.65,
              normal_tailwater_m: outWl
            }
          };
        }
        return {
          domain: "environmental_wwtp",
          wwtp_mode: "hydraulic_profile",
          dn_mm: valveDn,
          spec: {
            title: document.getElementById("envTitle")?.value.trim() || defaultEnvTitleForCap2D(capWan),
            capacity_m3_d: Math.round(capWan * 10000),
            process_type: procDesc,
            ground_elevation_m: 0.0,
            receiving_flood_level_m: floodWl,
            units: [
              { id: "U01", name: "粗格栅及进水提升泵房", water_level_m: -3.20, bottom_level_m: -5.40, width_mm: 36.0, lift_pump: true },
              { id: "U02", name: "细格栅及旋流沉砂池", water_level_m: +(baseOut + 2.45).toFixed(2), bottom_level_m: +(baseOut - 0.40).toFixed(2), width_mm: 36.0, lift_pump: false },
              { id: "U03", name: bioName, water_level_m: +(baseOut + 1.95).toFixed(2), bottom_level_m: +(baseOut - 3.55).toFixed(2), width_mm: 56.0, lift_pump: false },
              { id: "U04", name: "幅流式二次沉淀池", water_level_m: +(baseOut + 1.35).toFixed(2), bottom_level_m: +(baseOut - 2.65).toFixed(2), width_mm: 42.0, lift_pump: false },
              { id: "U05", name: "高效沉淀及精密滤池", water_level_m: +(baseOut + 0.65).toFixed(2), bottom_level_m: +(baseOut - 1.85).toFixed(2), width_mm: 38.0, lift_pump: false },
              { id: "U06", name: "紫外消毒渠及计量槽", water_level_m: +baseOut.toFixed(2), bottom_level_m: +(baseOut - 1.40).toFixed(2), width_mm: 32.0, lift_pump: false }
            ],
            sludge_units: [
              { id: "S01", name: "回流及剩余污泥泵房", elevation_m: -1.20 },
              { id: "S02", name: "重力污泥浓缩池", elevation_m: 2.60 },
              { id: "S03", name: "储泥池及离心脱水机房", elevation_m: 0.00 }
            ]
          }
        };
      }

      return {
        domain: "pavement",
        spec: {
          title: document.getElementById("pavTitle").value.trim(),
          width: numField("pavWidth"),
          vertical_exaggeration: numField("pavExag"),
          scale_note: `水平按实际尺寸，竖向放大${numField("pavExag")}倍示意`,
          layers: pavLayers,
          annotations: ["未注明单位均为 mm", "结构层厚度以施工图为准"]
        }
      };
    }

    function applyBridgePreset(kind) {
      if (kind === "cont3x30") {
        document.getElementById("brgProj").value = "3×30m 先简支后连续预应力小箱梁弯斜跨线桥";
        document.getElementById("brgSpanExpr").value = "3×30";
        document.getElementById("brgDeckExpr").value = "4片 / 12.5";
        document.getElementById("brgPierPile").value = 24;
        document.getElementById("brgAbutPile").value = 18;
        document.getElementById("brgTendons").value = 5;
        if (document.getElementById("brgSuperType")) document.getElementById("brgSuperType").value = "box_girder";
        if (document.getElementById("brgCurveR")) document.getElementById("brgCurveR").value = 450;
        if (document.getElementById("brgSkewDeg")) document.getElementById("brgSkewDeg").value = 15;
        if (document.getElementById("brgE2Pga")) document.getElementById("brgE2Pga").value = 0.25;
        runBridgeAdvancedCalcStudio();
        return;
      }
      if (document.getElementById("brgSuperType")) document.getElementById("brgSuperType").value = "t_girder";
      if (document.getElementById("brgCurveR")) document.getElementById("brgCurveR").value = 0;
      if (document.getElementById("brgSkewDeg")) document.getElementById("brgSkewDeg").value = 0;
      if (kind === "3x30") {
        document.getElementById("brgProj").value = "3×30m 跨河预应力混凝土简支T梁桥";
        document.getElementById("brgSpanExpr").value = "3×30";
        document.getElementById("brgDeckExpr").value = "6片 / 12.0";
        document.getElementById("brgPierPile").value = 24;
        document.getElementById("brgAbutPile").value = 18;
        document.getElementById("brgTendons").value = 6;
      } else {
        document.getElementById("brgProj").value = "4×25m 装配式预应力混凝土简支T梁桥";
        document.getElementById("brgSpanExpr").value = "4×25";
        document.getElementById("brgDeckExpr").value = "5片 / 9.0";
        document.getElementById("brgPierPile").value = 21;
        document.getElementById("brgAbutPile").value = 15;
        document.getElementById("brgTendons").value = 5;
      }
      runBridgeLiveCalc();
    }

    async function runBridgeLiveCalc() {
      const box = document.getElementById("brgCalcSummary");
      if (!box) return;
      box.textContent = "⏳ 正在执行全桥水文、横向分布、预应力、三维钢束净距及双柱墩/桥台桩基验算...";
      const p = buildGeneratePayload();
      const calcMode = p.spec?.preset === "wenchang" ? "wenchang" : "full";
      const r = await fetch("/api/v1/civil/calc", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ mode: calcMode, params: p.spec || {} })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { box.textContent = `❌ 验算请求失败：${apiErrorText(d, r.status)}`; return; }
      const rep = d.result || {};
      const gc = rep.girder_checks || {};
      const tca = rep.tendon_clearance_audit || {};
      const sup = rep.support_layout || {};
      const ok = rep.calculation_status === "passed";
      box.innerHTML = [
        `<b style="color:${ok ? '#34d399' : '#f87171'};">${ok ? '✅ 全桥结构验算通过 (PASSED)' : '❌ 存在超限项 (' + (rep.failed_checks || []).length + '项)'}</b>`,
        `• 1#边梁抗弯：Md=${esc(gc.uls_flexure?.demand_md_knm)} ≤ Mu=${esc(gc.uls_flexure?.capacity_mu_knm)} kN·m | 抗剪：Vd=${esc(gc.uls_shear?.demand_vd_kn)} ≤ Vu=${esc(gc.uls_shear?.capacity_vu_kn)} kN`,
        `• 三维钢束轮廓核查：${tca.status === 'passed' ? 'PASS (全里程束心及波纹管保护层合规)' : 'FAIL'} | 支承链：${esc(sup.pier_chain_expression || '480+40+480=1000')} mm`,
        `• 独立桩长核定：中墩桩 ${esc(rep.project_summary?.pier_pile_length_m)} m / 桥台桩 ${esc(rep.project_summary?.abutment_pile_length_m)} m | ⚠️ 非正式施工图依据`
      ].join("<br/>");
    }

    async function runBridgeBarLookup() {
      const box = document.getElementById("brgCalcSummary");
      const bid = (document.getElementById("brgBarLookup")?.value || "EB1").trim();
      if (!box || !bid) return;
      const r = await fetch("/api/v1/civil/calc", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ mode: "lookup_bar", bar_id: bid, params: { preset: "wenchang" } })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) { box.textContent = `❌ 查询失败：${apiErrorText(d, r.status)}`; return; }
      const rec = d.result || {};
      if (!rec.selection_basis) {
        box.textContent = `未找到编号 ${bid}`;
        return;
      }
      const gf = rec.governing_forces || {};
      box.innerHTML = [
        `<b style="color:#38bdf8;">🔎 钢筋/钢束溯源 [${esc(rec.bar_id || rec.tendon_id)}]（所在图号：${esc(rec.sheet_drawing_no)}）</b>`,
        `• 统计口径：${esc(rec.quantity_scope?.counting_scope)} = ${esc(rec.quantity_scope?.count_per_member)}（全桥共 ${esc(rec.quantity_scope?.bridge_total_weight_kg)} kg）`,
        `• 选筋依据：${esc(rec.selection_basis?.code_clause)} · ${esc(rec.selection_basis?.material_spec)}`,
        `• 控制内力：${esc(gf.control_section)} ${esc(gf.demand_symbol)}=${esc(gf.demand_value)} vs ${esc(gf.capacity_symbol)}=${esc(gf.capacity_value)} ${esc(gf.unit)}`
      ].join("<br/>");
    }

    let lastPreflightCompile2D = null;
    let pendingSchematicContext2D = null;
    let currentAssemblyChangeState = { taskId: null, family: null, lastReport: null };

    const _NEW_PART_NOUN_RE = /(?:齿轮|法兰|支座|透盖|端盖|阶梯轴|传动轴|支架|夹具|主接线|桥梁|污水|spur|gear|flange|shaft|bracket|cap)/i;

    function fillM2DBrief(txt) {
      pendingSchematicContext2D = null;
      document.getElementById("m2dBrief").value = txt;
    }

    function resolveEffectiveBriefWithContinuation2D(rawBrief) {
      const cur = String(rawBrief || "").trim();
      if (!cur) return { markdown_text: "", supplemental_text: null, merged_brief_display: "", was_continued: false };
      if (
        pendingSchematicContext2D &&
        pendingSchematicContext2D.baseBrief &&
        cur !== pendingSchematicContext2D.baseBrief &&
        !cur.includes(pendingSchematicContext2D.baseBrief) &&
        !_NEW_PART_NOUN_RE.test(cur)
      ) {
        const merged = `${pendingSchematicContext2D.baseBrief}，${cur}`;
        return {
          markdown_text: pendingSchematicContext2D.baseBrief,
          supplemental_text: cur,
          merged_brief_display: merged,
          was_continued: true
        };
      }
      return { markdown_text: cur, supplemental_text: null, merged_brief_display: cur, was_continued: false };
    }

    function syncAsmFamilyPresets() {
      const famEl = document.getElementById("asmChgFamily");
      const chipsEl = document.getElementById("asmPresetChips");
      const inpEl = document.getElementById("asmChgPrompt");
      if (!famEl || !chipsEl) return;
      const fam = famEl.value;
      if (currentAssemblyChangeState.family !== fam) {
        currentAssemblyChangeState = { taskId: null, family: fam, lastReport: null };
      }
      const map = {
        drilling_jig: [
          ["➕ 底板加厚 5 mm", "把这套夹具的底板加厚 5 mm"],
          ["📐 孔距改为 112×64", "把安装孔孔距改为 112×64 mm"],
          ["🔩 紧固件升 M10", "把紧固件规格升级为 M10"]
        ],
        flange_bolted_joint: [
          ["➕ 法兰各加厚 4 mm", "把法兰盘加厚 4 mm"],
          ["⭕ 节圆扩到 170 mm", "把节圆直径改为 170 mm"],
          ["🔩 螺栓升级 M16", "把连接螺栓升级为 M16"]
        ],
        bearing_cap_assembly: [
          ["➕ 透盖凸缘加厚 5 mm", "把轴承透盖凸缘加厚 5 mm"],
          ["⭕ 节圆改为 124 mm", "把节圆直径改为 124 mm"],
          ["🔩 螺钉升级 M10", "把紧固螺钉升级为 M10"]
        ]
      };
      const items = map[fam] || map.drilling_jig;
      chipsEl.innerHTML = items.map(([lbl, p]) =>
        `<button type="button" class="tpl-card" data-action="fill-asm-prompt" data-prompt="${esc(p)}"><strong>${esc(lbl)}</strong><span>${esc(p)}</span></button>`
      ).join("");
      if (inpEl && !inpEl.value.trim()) inpEl.value = items[0][1];
    }

    function renderCoupledAssemblyImpactCard(res) {
      const card = document.getElementById("asmCoupledImpactCard");
      if (!card || !res) return;
      card.style.display = "block";
      const isFailed = res.status !== "passed";
      card.className = "pf-card " + (isFailed ? "err" : "ok");
      const rebuilt = res.rebuilt_steps || [];
      const reused = res.reused_steps || [];
      const autoItems = res.auto_updated_items || [];
      const confItems = res.engineer_confirmation_required || [];
      const failReasons = res.failure_reasons || [];
      const fSpec = res.solved_state?.fastener_spec_str || "";
      const totH = res.solved_state?.total_assembled_height_mm ?? "";
      const mateSummary = res.solved_state?.mate_verification?.summary_zh || "";

      const failHtml = isFailed
        ? `<div class="pf-bucket" style="border:1px solid rgba(239,68,68,0.5);background:rgba(239,68,68,0.12);padding:6px 8px;border-radius:6px;margin-bottom:6px;">
             <div class="pf-bucket-title" style="color:#fca5a5;">⛔ 验收未通过（已拦截不合格规格交付）</div>
             ${failReasons.map(fr => `<div style="font-size:11.5px;color:#fecaca;line-height:1.45;">• ${esc(fr)}</div>`).join("")}
           </div>`
        : "";

      const dagHtml = `
        <div class="pf-bucket">
          <div class="pf-bucket-title">🧭 特征依赖图增量求解 · 紧固件 <strong>${esc(fSpec)}</strong> · 总高 <strong>${esc(totH)} mm</strong></div>
          ${mateSummary ? `<div style="font-size:11px;color:#93c5fd;margin:3px 0 5px;">📐 ${esc(mateSummary)}</div>` : ""}
          <div class="pf-chips">
            ${rebuilt.map(s => `<span class="pf-chip derived">🔄 重算: ${esc(s)}</span>`).join("")}
            ${reused.map(s => `<span class="pf-chip user">♻️ 复用未变: ${esc(s)}</span>`).join("")}
          </div>
        </div>
      `;
      const autoHtml = autoItems.length
        ? `<div class="pf-bucket"><div class="pf-bucket-title">🟢 系统已自动联动更新（共 ${autoItems.length} 项 · 多体3D + A-A全剖 + 标注 + BOM）</div>` +
          autoItems.map(it => `<div style="font-size:11.5px;line-height:1.45;margin:4px 0;color:#e2e8f0;">• <strong>${esc(it.before)} → ${esc(it.after)}</strong>：${esc(it.detail_zh)}</div>`).join("") +
          `</div>`
        : `<div class="pf-bucket"><div class="pf-bucket-title">🏗 已生成 v0 装配基线（输入变更指令即可触发跨表/跨视图联动）</div></div>`;

      const confHtml = confItems.length
        ? `<div class="pf-bucket"><div class="pf-bucket-title" style="color:#fcd34d;">🟡 需工程师确认与拍板（共 ${confItems.length} 项）</div>` +
          confItems.map((ci, idx) => {
            const opts = (ci.decision_options || []).map((opt, j) =>
              `<button type="button" class="secondary" style="font-size:11px;padding:3px 8px;" data-ci="${idx}" data-opt="${j}">👉 ${esc(opt.label_zh)}</button>`
            ).join("");
            return `
              <div style="font-size:11.5px;line-height:1.45;margin:5px 0;padding:6px 8px;background:rgba(245,158,11,0.1);border:1px solid rgba(245,158,11,0.35);border-radius:6px;">
                <div><strong style="color:#fde68a;">[${idx + 1}] ${esc(ci.affected_feature)}</strong> · <span style="color:#94a3b8;">${esc(ci.current_handling_zh)}</span></div>
                <div style="color:#f8fafc;margin-top:2px;">❓ ${esc(ci.engineer_question_zh)}</div>
                ${opts ? `<div class="row" style="gap:6px;flex-wrap:wrap;margin-top:5px;">${opts}</div>` : ""}
              </div>
            `;
          }).join("") +
          `</div>`
        : "";

      card.innerHTML = `${failHtml}${dagHtml}${autoHtml}${confHtml}`;
      // Bind decision buttons with closures instead of serialising JSON into inline handlers.
      card.querySelectorAll("button[data-ci][data-opt]").forEach(btn => {
        const opt = confItems[+btn.dataset.ci]?.decision_options?.[+btn.dataset.opt];
        if (opt) btn.onclick = () => applyEngineerDecisionOverride(opt.parameter_updates || {}, opt.label_zh || "");
      });
    }

    async function runCoupledAssemblyChangeStudio(forceBaseline = false, explicitOverrides = null, overrideLabel = "") {
      const fam = document.getElementById("asmChgFamily")?.value || "drilling_jig";
      const rawPrompt = forceBaseline ? "" : (document.getElementById("asmChgPrompt")?.value || "").trim();
      const baseTaskId = forceBaseline ? null : (currentAssemblyChangeState.family === fam ? currentAssemblyChangeState.taskId : null);
      setAlert(
        forceBaseline
          ? "正在构建装配体三维水密多体 STEP/GLB 与二维 A-A 全剖总装图..."
          : `正在求解配合约束、国标紧固件选长并重绘 3D + 2D 全剖 + 明细表${overrideLabel ? "（拍板：" + overrideLabel + "）" : ""}...`
      );
      const r = await fetch("/api/v1/fixture/propagate-change", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({
          mode: "propagate",
          assembly_family: fam,
          baseline_task_id: baseTaskId,
          change_prompt: explicitOverrides ? "" : rawPrompt,
          parameter_updates: explicitOverrides || {}
        })
      });
      const d = await r.json();
      if (!r.ok) {
        setAlert(d.error || d.detail || JSON.stringify(d), "error");
        return d;
      }
      currentAssemblyChangeState = { taskId: d.task_id, family: fam, lastReport: d };
      renderCoupledAssemblyImpactCard(d);
      if (d.status !== "passed") {
        setAlert(`⛔ 工程验收未通过：${(d.failure_reasons || []).join("；") || "紧固件长度或装配配合校验未通过"}`, "error");
      } else {
        setAlert(
          overrideLabel
            ? `✅ 已按工程师拍板方案「${overrideLabel}」重算并同步 3D 实体、2D 剖视图与 BOM！`
            : `✅ 装配联动完成：紧固件 ${d.solved_state?.fastener_spec_str || ""} · 自动更新 ${(d.auto_updated_items || []).length} 项 · 待确认 ${(d.engineer_confirmation_required || []).length} 项`,
          "ok"
        );
      }
      await displayTaskResult(d);
      return d;
    }

    async function applyEngineerDecisionOverride(paramUpdates, labelZh) {
      return await runCoupledAssemblyChangeStudio(false, paramUpdates, labelZh);
    }

    function fmtProvVal2D(p) {
      if (typeof p.value === "number") {
        if (!p.unit || p.name === "module_mm") return String(p.value);
        return `${p.value} ${p.unit}`;
      }
      return String(p.value ?? "");
    }

    function renderPreflightCard2D(comp) {
      lastPreflightCompile2D = comp;
      const card = document.getElementById("preflightCard2D");
      if (!card || !comp) return;
      const val = comp.validation || {};
      const readiness = comp.readiness || val.readiness || "incomplete";
      const msgZh = comp.preflight_message_zh || val.preflight_message_zh || "";
      const provList = comp.parameter_provenance || val.parameter_provenance || [];
      const userItems = provList.filter(p => p.origin === "user_specified");
      const derivedItems = provList.filter(p => p.origin === "derived");
      const matingAssumed = provList.filter(p => p.origin === "system_assumed" && p.affects_mating);
      const nonMatingAssumed = provList.filter(p => p.origin === "system_assumed" && !p.affects_mating);

      card.style.display = "block";
      card.className = "pf-card " + (readiness === "incomplete" ? "err" : (readiness === "schematic_only" ? "warn" : "ok"));

      const userHtml = userItems.length
        ? `<div class="pf-bucket"><div class="pf-bucket-title">🟢 用户已指定（直接溯源至输入）</div><div class="pf-chips">${userItems.map(p => `<span class="pf-chip user" title="${esc(p.source_file)} · ${esc(p.source_locator)}">${esc(p.label_zh)} <strong>${esc(fmtProvVal2D(p))}</strong></span>`).join("")}</div></div>`
        : "";
      const drvHtml = derivedItems.length
        ? `<div class="pf-bucket"><div class="pf-bucket-title">🔵 由输入自动算得（无需重复确认）</div><div class="pf-chips">${derivedItems.map(p => `<span class="pf-chip derived" title="${esc(p.formula)}">${esc(p.label_zh)} <strong>${esc(fmtProvVal2D(p))}</strong>${p.formula ? ` <span style="opacity:.75;">(${esc(String(p.formula).split('=')[0].trim())})</span>` : ""}</span>`).join("")}</div></div>`
        : "";
      const nonMatingHtml = nonMatingAssumed.length
        ? `<div class="pf-bucket"><div class="pf-bucket-title">⚪ 次要构造经验默认（不影响主配合）</div><div class="pf-chips">${nonMatingAssumed.map(p => `<span class="pf-chip">${esc(p.label_zh)} ${esc(fmtProvVal2D(p))}</span>`).join("")}</div></div>`
        : "";

      let actionHtml = "";
      if (readiness === "schematic_only" && matingAssumed.length) {
        const inputsHtml = matingAssumed.map(p => `
          <div class="pf-miss-item">
            <label for="pfInput_${esc(p.name)}">🟡 ${esc(p.label_zh)}${p.unit ? ` (${esc(p.unit)})` : ""} · 待补配合尺寸</label>
            <input type="number" step="any" id="pfInput_${esc(p.name)}" placeholder="示意暂按 ${esc(fmtProvVal2D(p))}" />
          </div>
        `).join("");
        actionHtml = `
          <div class="pf-bucket">
            <div class="pf-bucket-title" style="color:#fcd34d;">⚠️ 尚未指定且影响装配配合的尺寸（共 ${matingAssumed.length} 项，一次补齐即可出配合图）</div>
            <div class="pf-miss-grid">${inputsHtml}</div>
            <div class="row" style="gap:6px;margin-top:8px;">
              <button type="button" class="primary" id="btnConfirmAndGenerateFit2D" style="flex:1.25;font-size:12px;" data-action="submit-mating-confirm">✅ 补齐以上尺寸并出配合图</button>
              <button type="button" class="secondary" id="btnGenerateSchematic2D" style="flex:1;font-size:12px;" data-action="generate-schematic-now">📐 先按默认值出示意图</button>
            </div>
          </div>
        `;
      }

      const headBadge = readiness === "fit_ready"
        ? `<span class="badge ok" style="margin-bottom:5px;display:inline-block;">✅ 配合图就绪 (fit_ready)</span>`
        : (readiness === "schematic_only"
          ? `<span class="badge warn" style="margin-bottom:5px;display:inline-block;">📐 可先出示意图 · 待补配合尺寸 (schematic_only)</span>`
          : `<span class="badge warn" style="margin-bottom:5px;display:inline-block;">⛔ 基础参数缺失或冲突</span>`);

      card.innerHTML = `${headBadge}<div class="pf-msg">${esc(msgZh)}</div>${userHtml}${drvHtml}${actionHtml}${nonMatingHtml}`;
    }

    async function submitOneShotMatingConfirm2D() {
      const comp = lastPreflightCompile2D;
      if (!comp) return;
      const provList = comp.parameter_provenance || comp.validation?.parameter_provenance || [];
      const matingAssumed = provList.filter(p => p.origin === "system_assumed" && p.affects_mating);
      const confirmed = {};
      const missingLabels = [];
      for (const p of matingAssumed) {
        const inp = document.getElementById("pfInput_" + p.name);
        const raw = inp ? String(inp.value || "").trim() : "";
        if (!raw || Number.isNaN(Number(raw))) {
          missingLabels.push(p.label_zh);
        } else {
          confirmed[p.name] = Number(raw);
        }
      }
      if (missingLabels.length) {
        setAlert(`请先填写待补配合尺寸：${missingLabels.join("、")}（如果暂不确定，可点右侧“先按默认值出示意图”）`, "warn");
        return;
      }
      setAlert("正在绑定补答配合尺寸并生成可追溯配合图...");
      const basePayload = buildGeneratePayload();
      basePayload.confirmed_parameters = confirmed;
      const compResp = await fetch("/api/v1/tasks/compile", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ markdown_text: basePayload.markdown_brief, confirmed_parameters: confirmed })
      });
      if (compResp.ok) {
        renderPreflightCard2D(await compResp.json());
      }
      const r = await fetch("/api/v1/tasks/generate", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify(basePayload)
      });
      const d = await r.json();
      if (!r.ok) { setAlert(d.error || d.detail || JSON.stringify(d), "error"); return; }
      setAlert(`✅ 已按补答尺寸生成正式配合图，成图与统一验收报告均已溯源至本次输入！`, "ok");
      await displayTaskResult(d);
    }

    async function generateSchematic2DNow() {
      setAlert("正在按经验默认尺寸生成示意图（图纸与验收报告将保留待确认标记）...");
      const payload = buildGeneratePayload();
      const r = await fetch("/api/v1/tasks/generate", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify(payload)
      });
      const d = await r.json();
      if (!r.ok) { setAlert(d.error || d.detail || JSON.stringify(d), "error"); return; }
      setAlert(`📐 已生成示意图。${d.preflight_message_zh || "如需升级为配合图，可在左侧卡片一次补齐待确认尺寸。"}`, "warn");
      await displayTaskResult(d);
    }

    async function checkCompile2D() {
      const p = buildGeneratePayload();
      const cont = resolveEffectiveBriefWithContinuation2D(p.markdown_brief);
      const r = await fetch("/api/v1/tasks/compile", {
        method: "POST", headers: authHeaders(),
        body: JSON.stringify({ markdown_text: cont.markdown_text, supplemental_text: cont.supplemental_text })
      });
      const d = await readJsonSafe(r);
      if (!r.ok) {
        setAlert(`❌ 语义编译检查失败：${apiErrorText(d, r.status)}`, "error");
        return null;
      }
      renderPreflightCard2D(d);
      const miss = d.validation?.missing || [], conf = d.validation?.conflicts || [];
      const readiness = d.readiness || d.validation?.readiness || "incomplete";
      if (cont.was_continued && document.getElementById("m2dBrief")) {
        document.getElementById("m2dBrief").value = cont.merged_brief_display;
      }
      if (miss.length || conf.length || readiness === "incomplete") {
        setAlert(d.preflight_message_zh || `检测到参数缺失或冲突：\n缺失：${miss.join(", ") || "无"}\n冲突：${conf.join(", ") || "无"}`, "warn");
      } else if (readiness === "schematic_only") {
        pendingSchematicContext2D = {
          baseBrief: cont.merged_brief_display,
          unconfirmedParams: d.unconfirmed_mating_params || []
        };
        setAlert(`⚠️ ${d.preflight_message_zh}（可直接填下方待补框，或在主输入框直接追补尺寸）`, "warn");
      } else {
        pendingSchematicContext2D = null;
        const scaleTxt = d.spec?.sheet?.scale ? `（自动比例 ${d.spec.sheet.scale}）` : "";
        setAlert(`✅ ${d.preflight_message_zh || `语义编译检查通过！识别零件族：${d.spec?.geometry?.parameters?.part_family || "已就绪"}`}${scaleTxt}`, "ok");
      }
      return d;
    }

