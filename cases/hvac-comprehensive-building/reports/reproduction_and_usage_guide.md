# 某综合楼供暖工程案例复现指南与通用 HVAC CLI 使用说明

---

## 一、案例目录结构总览

```text
cases/hvac-comprehensive-building/
├── input/                                      # 只读保护的三个原始项目输入文件（已加入 .gitignore）
│   ├── 1 任务书2026-2024级.doc
│   ├── 2某综合楼.dwg
│   └── 供热工程课程设计计算说明书-某综合楼供暖工程.docx
├── references/
│   └── docx_media/                             # 从计算说明书提取的 2 张内嵌系统/水力示意图
├── intermediate/
│   ├── extracted_data/
│   │   ├── task_book_structured.json           # 结构化设计任务书数据
│   │   └── calculation_book_structured.json    # 结构化计算说明书数据（含 33 张表、公式与设备表）
│   ├── building_model/
│   │   ├── 2某综合楼_converted.dxf             # LibreDWG 初步转换 DXF
│   │   ├── 2某综合楼_tianzheng_reconstructed.dxf # 天正 T20 二进制位流完整还原后的可编辑建筑底图
│   │   └── building_model.json                 # 结构化建筑模型（1F～5F及屋顶轴网、墙柱门窗、房间）
│   └── network_model/
│       └── heating_network_model.json          # 统一供暖管网拓扑模型（16 立管、95 节点/155 组/2049 片）
├── output/
│   ├── dwg/                                    # 暖施-01 ～ 暖施-05 可编辑 AC1032 DWG（全部回读校验通过）
│   ├── dxf/                                    # 暖施-01 ～ 暖施-05 可编辑 R2010 DXF
│   ├── pdf/                                    # 单张打印版矢量 PDF + 某综合楼供暖工程施工图册_全套合并.pdf
│   └── previews/                               # 全局彩色/黑白打印 PNG 预览图 + 3 张局部高倍率检查裁切图
├── validation/
│   ├── input_sha256.txt                        # 原始输入文件 SHA-256 指纹基线
│   ├── run_phase1_capability_probe.py          # 第一阶段环境与能力实测探针
│   ├── parse_and_validate_phase2.py            # 第二阶段文档解析、天正底图还原与差异核查脚本
│   ├── build_and_verify_hvac_case.py           # 第三～五阶段统一建模、全套出图、DWG转换与闭环审图主脚本
│   ├── data_consistency_report.json            # 数据一致性与 5 项工程差异结构化记录
│   ├── hvac_audit_report.json                  # 全套 5 张施工图自动审图结果（0 错误、0 警告、0 重叠）
│   └── pytest_results.txt                      # 165 项单元/集成/回归测试运行结果
├── reports/
│   ├── phase1_capability_matrix.md             # 需求与 Skill 优化前后能力评估对照矩阵
│   ├── data_discrepancy_report.md              # 工程资料数据差异、冲突与缺失参数核查报告
│   ├── drawing_quality_and_visual_audit_report.md # 图纸质量、视觉审查与闭环修复报告
│   ├── skill_gap_and_optimization_report.md    # Skill 短板根因与通用能力沉淀报告
│   └── reproduction_and_usage_guide.md         # 本复现与使用说明
└── tests/
    └── test_case_end_to_end.py                 # 案例端到端自动化验收测试
```

---

## 二、一键完整复现命令

在工作区根目录 `.` 下依次运行以下命令即可从原始输入文件 100% 重现全部中间模型、全套施工图及验证报告：

```bash
# 1. 检查 DWG 双向转换驱动状态（GNU LibreDWG 0.15）
./.venv/bin/cad-skill setup-dwg --check-only --json

# 2. 解析 DOC 任务书、DOCX 计算书及天正 AC1032 DWG 底图，输出结构化 JSON 与数据一致性报告
./.venv/bin/python cases/hvac-comprehensive-building/validation/parse_and_validate_phase2.py

# 3. 构建统一供暖管网拓扑模型，自动生成暖施-01～暖施-05 全套 DXF/DWG/PDF/PNG 并执行闭环审图
./.venv/bin/python cases/hvac-comprehensive-building/validation/build_and_verify_hvac_case.py

# 4. 运行全部 165 项核心单元测试、端到端工程验收测试与既有模块回归测试
./.venv/bin/pytest -v \
  runtime/cad-2d-skill/tests/unit/hvac/test_hvac_and_tianzheng.py \
  cases/hvac-comprehensive-building/tests/test_case_end_to_end.py \
  runtime/cad-2d-skill/tests/unit/documents \
  runtime/cad-2d-skill/tests/unit/fonts \
  runtime/cad-2d-skill/tests/unit/cad_drivers \
  runtime/cad-2d-skill/tests/unit/standards \
  runtime/cad-2d-skill/tests/unit/layout
```

---

## 三、沉淀后的通用 `cad-skill` CLI 调用示例（适用于任意其他项目）

通用暖通子技能说明详见 [cad-hvac-heating/SKILL.md](../../../companion-skills/cad-hvac-heating/SKILL.md) 与参考规范 [hvac-heating-cad.md](../../../references/hvac-heating-cad.md)。本次沉淀至 `cad_skill_core` 的能力已注册为标准 `cad-skill` 子命令，可在任意其他工程目录直接复用：

```bash
# 1. 在无天正插件环境下将任意天正建筑 DWG/DXF（含 PROXYGRAPHICS=0）还原为标准分层可编辑 DXF
./.venv/bin/cad-skill reconstruct-tianzheng path/to/tianzheng_arch.dwg --out output/arch_clean.dxf --json

# 2. 根据任意项目的 HeatingNetworkModel JSON 与建筑底图一键生成全套 GB/T 50114 供暖施工图 DXF
./.venv/bin/cad-skill generate-hvac \
  --model path/to/heating_network_model.json \
  --base-dxf output/arch_clean.dxf \
  --out output/hvac_dxf \
  --json

# 3. 对单张暖通 DXF 或全套供暖图纸目录执行拓扑守恒、立管完整性、字体覆盖与文字碰撞审计
./.venv/bin/cad-skill audit-hvac path/to/heating_network_model.json --dxf-dir output/hvac_dxf --json
```
