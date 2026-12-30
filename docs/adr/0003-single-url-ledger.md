# 修复动作单一 append-only 台账

**决策**：任何改写 `state.imported` 键的操作，先写 `_automation_runs/<date>/url_ledger.jsonl`（字段 `at / actor / channel / old_url / new_url / status`），再改 state。四条通道统一：`fix_long_token_urls.py`、`ima_sync.js`、`sync_weread_bulk.py`、`sync_from_wemp.py`。

**理由**：本次 748→660 差 88 条无法用工单解释，逐条定位为 79 条「某公众号」被台账外通道改写（标题已以 `__biz` 形式存在于 state），清单见 `outputs/账外消失条目_2026-12-12.csv`。多通道记账导致任何总数都无法从单一文件复算，返工的根因在此。

**成本**：每条约 200 字节；需改 4 处写入点，按「先记账后写 state」顺序。

**放弃方案**：沿用 `long_token_fix_progress.json` 单文件。它只覆盖一条通道，已证伪。

**验收**：`verify_pipeline.py` 的 `I5` 由 WARN 转 PASS；任意时刻满足 `identified == ok + fail + unaccounted`，且 `unaccounted == 0`。
