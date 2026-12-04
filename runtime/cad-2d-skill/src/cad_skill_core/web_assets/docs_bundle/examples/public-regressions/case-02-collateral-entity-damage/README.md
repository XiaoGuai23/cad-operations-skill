# 反例 02：局部修改误伤其他图元 (`case-02-collateral-entity-damage`)

改图任务仅授权把左侧安装孔 `#8E` 从 `⌀12` 扩孔至 `⌀16`。错误改图结果在扩孔同时误将右侧定位销孔 `#8F` 平移了 `6 mm` 并误删了中心基准线 `#90`，被 `modification_scope_untouched` 非目标图元快照比对精准拦截。

## 输入文件 (`inputs/`)
- 待检反例图纸: `inputs/faulty_collateral.dxf`
- 改图前基线图纸: `inputs/baseline.dxf`（授权修改句柄: `['8E']`）
- 修复后对照正例图纸: `inputs/fixed.dxf`

## 复现运行命令
在当前案例目录下运行：
```bash
python -m cad_skill_core.cli acceptance inputs/faulty_collateral.dxf --tier light --baseline inputs/baseline.dxf --authorized-handle 8E --json
```

## 预期结果 (`expected.json`)
- 反例图纸 `inputs/faulty_collateral.dxf` 验收结论必须为 `failed`（进程退出码 `1`），且精准命中失败项：`['modification_scope_untouched']`。
- 修复后正例 `inputs/fixed.dxf` 验收结论必须为 `passed`（进程退出码 `0`）。
- 完整机器核验输出见同目录 `check-report.json`。
