# 反例 03：图纸改了却沿用旧验收结果 (`case-03-stale-acceptance-after-edit`)

图纸 `verified_v1.dxf` 通过审查并生成了绑定文件 SHA-256 的 `prior-acceptance-report.json` 与 `comment-ledger.json`。随后图纸几何被改动（主孔半径由 `12 mm` 变为 `9.5 mm`，文件哈希改变），却试图继续沿用旧验收报告与旧批注账本出图。统一验收立即触发哈希失效保护，同时拦截过期验收报告与过期批注账本。

## 输入文件 (`inputs/`)
- 待检反例图纸: `inputs/faulty_mutated_after_signoff.dxf`
- 哈希绑定批注账本: `inputs/comment-ledger.json`
- 历史验收记录: `inputs/prior-acceptance-report.json`
- 修复后对照正例图纸: `inputs/fixed.dxf`

## 复现运行命令
在当前案例目录下运行：
```bash
python -m cad_skill_core.cli acceptance inputs/faulty_mutated_after_signoff.dxf --tier light --ledger inputs/comment-ledger.json --prior-acceptance inputs/prior-acceptance-report.json --json
```

## 预期结果 (`expected.json`)
- 反例图纸 `inputs/faulty_mutated_after_signoff.dxf` 验收结论必须为 `failed`（进程退出码 `1`），且精准命中失败项：`['artifact_hash_freshness', 'comment_ledger_verification']`。
- 修复后正例 `inputs/fixed.dxf` 验收结论必须为 `passed`（进程退出码 `0`）。
- 完整机器核验输出见同目录 `check-report.json`。
