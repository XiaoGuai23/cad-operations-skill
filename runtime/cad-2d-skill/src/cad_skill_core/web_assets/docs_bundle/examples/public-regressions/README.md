# 公开可复现审图与分级验收回归案例集 (`examples/public-regressions/`)

本目录包含三组**输入公开、运行命令固定、预期结果明确、附带完整核验报告**的最小可复现工程审图反例与修复对照案例，专门验证统一分级验收入口（`cad-unified-acceptance/v1`）对三类高危工程错误的拦截能力：

| 案例目录 | 覆盖高危场景 | 核心输入 (`inputs/`) | 预期命中的失败检查项 | 对照正例（以各自 `bundle.json` 为准） |
| :--- | :--- | :--- | :--- | :--- |
| [`case-01-fake-dim-wrong-geometry`](./case-01-fake-dim-wrong-geometry/README.md) | **标注数字正确但实际几何错误** | `faulty_plate.dxf`（文字标称 `100` / `⌀20`，真实轮廓 `85`、圆孔 `⌀16`）+ `mating_shaft.dxf` + `drawing-set.json` | `geometry_and_dimension_truth`、`cross_drawing_set_consistency` | `fixed-mm.dxf` 实测和图块显示均为 `100` / `⌀20`，保留原生测量占位符 `<>` |
| [`case-02-collateral-entity-damage`](./case-02-collateral-entity-damage/README.md) | **局部修改误伤其他图元** | `baseline.dxf` + `faulty_collateral.dxf`（授权扩孔同时误移右侧销孔、误删中心线） | `modification_scope_untouched` | 仅授权圆孔半径变更、范围外图元零改动 -> `passed` |
| [`case-03-stale-acceptance-after-edit`](./case-03-stale-acceptance-after-edit/README.md) | **图纸改了却沿用旧验收结果** | `faulty_mutated_after_signoff.dxf` + 绑定旧版哈希的 `prior-acceptance-report.json` & `comment-ledger.json` | `artifact_hash_freshness`、`comment_ledger_verification` | 哈希未篡改的原签发版（或重跑核验并更新账本后） -> `passed` |

---

## 1. 一键复现全部公开案例

在仓库根目录下运行：

```bash
# 直接校验仓库内已公开提交的三组案例（不重生成输入文件）
python examples/public-regressions/build_and_verify_cases.py --verify-only

# 从零重新生成全部输入 DXF、预期结果与核验报告并执行断言
python examples/public-regressions/build_and_verify_cases.py
```

---

## 2. 使用 CLI 单独运行任意案例

```bash
# 案例 01：拦截篡改标注文字与跨图配合实测失配（预期退出码 1，status="failed"）
cd examples/public-regressions/case-01-fake-dim-wrong-geometry
python -m cad_skill_core.cli acceptance inputs/faulty_plate.dxf --tier light --manifest inputs/drawing-set.json --json

# 案例 02：拦截局部修改越界误伤邻近图元（预期退出码 1，status="failed"）
cd ../case-02-collateral-entity-damage
# 具体授权句柄见该目录 README.md 与 bundle.json
python -m cad_skill_core.cli acceptance inputs/faulty_collateral.dxf --tier light --baseline inputs/baseline.dxf --authorized-handle $(python -c "import json;print(json.load(open('bundle.json'))['authorized_handles'][0])") --json

# 案例 03：拦截改图后沿用过期验收报告与批注账本（预期退出码 1，status="failed"）
cd ../case-03-stale-acceptance-after-edit
python -m cad_skill_core.cli acceptance inputs/faulty_mutated_after_signoff.dxf --tier light --ledger inputs/comment-ledger.json --prior-acceptance inputs/prior-acceptance-report.json --json
```

---

## 3. 将日常审图新发现的问题自动沉淀为回归案例

每次在 CLI、MCP 或 Studio 审图发现新问题时，都可直接沉淀为与上述格式完全一致的可自动复跑检查包：

```bash
# CLI 自动沉淀失败案例到回归目录
python -m cad_skill_core.cli acceptance path/to/drawing.dxf \
  --tier light \
  --record-regression-dir .cad-memory/acceptance-regressions \
  --case-id my-audit-finding \
  --json
```

在 Studio 2.0（`/studio`）中点击右上角 **「🛡️ 分级验收」**，若存在失败项，点击面板上的 **「📥 沉淀回归」** 即可一键归档至 `.cad-memory/acceptance-regressions/`，后续通过 `cad_manage_regressions(action="replay_acceptance_bundle", case_id=...)` 或 pytest 自动复跑。
