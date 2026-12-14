# 反例 01：标注数字正确但实际几何错误 (`case-01-fake-dim-wrong-geometry`)

底板零件图上的尺寸文字被人工强行覆写为 `100` 与 `⌀20`，看似与轴零件图（`⌀20` 配合轴颈）一致，但底板真实多段线跨度仅为 `85 mm`、真实圆孔直径仅为 `16 mm`。统一验收同时拦截『标注文字与真实几何不符』与『跨图配合实测不一致』。

## 输入文件 (`inputs/`)
- 待检反例图纸: `inputs/faulty_plate.dxf`
- 跨图尺寸实测清单: `inputs/drawing-set.json`
- 毫米制正例图纸为 `inputs/fixed-mm.dxf`，标注图块实际显示 `100` 和 `⌀20`。
- 保留早期样图 `inputs/fixed.dxf` 作为出图比例反例。其几何正确，标注比例为 100，图块显示 `10000` 和 `⌀2000`。正式交付验收应拦截，轻量检查保留原有兼容行为。

## 复现运行命令
在当前案例目录下运行：
```bash
python -m cad_skill_core.cli acceptance inputs/faulty_plate.dxf --tier light --manifest inputs/drawing-set.json --json
```

## 预期结果 (`expected.json`)
- 反例图纸 `inputs/faulty_plate.dxf` 验收结论必须为 `failed`（进程退出码 `1`），且精准命中失败项：`['geometry_and_dimension_truth', 'cross_drawing_set_consistency']`。
- 修复后正例 `inputs/fixed-mm.dxf` 的轻量验收结论必须为 `passed`（进程退出码 `0`）。
- 完整机器核验输出见同目录 `check-report.json`。
