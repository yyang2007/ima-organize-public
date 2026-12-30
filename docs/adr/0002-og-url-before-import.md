# 入库前必须持有 og:url，token 链进 pending 不写 IMA

**决策**：阶段 0 每条新增文章，先用 `reviewId → weread /web/mp/content → og:url` 解析；成功才 `import_urls`，失败写入 `_automation_runs/<date>/pending_urls.jsonl` 并跳过，不写 IMA。

**理由**：IMA 无删除 API（`_index.md` 人工通道），且 `import_urls` 按 URL 去重、同 URL 重导不重抓（能力契约 L99）——坏链一旦写入只能客户端手工删。2026-12-09 一次写入 816 条空壳，手工删除至今未完成。判据必须是「解析出 `__biz` 长链」，不能是 `ret_code=0`（只表示任务受理）。

**成本**：每日新增 16–50 条 × 1 次调用 × 3s ≈ 1–3 min；12-09 触发 captcha 是因为单日突发 1158 篇，日常增量不构成同等风险。

**放弃方案**：先写后修。代价为 57 min 重跑 + 748 条不可逆脏数据。

**验收**：连续 3 日日任务后 `verify_pipeline.py` 的 `I2_token_url_new` 恒 PASS；`pending_urls.jsonl` 非空时 run.md 必须逐条列出标题与失败原因。

## 灰度落地记录（2026-12-12）

**已落地（记账层，不含写入）**：阶段 0.5 接入日任务 prompt，位于阶段 0 之后、阶段 1 之前。

- 脚本：`scripts/tools/pending_url_resolve.py`
- 台账：`_automation_runs/ledger/pending_urls.jsonl`（**跨日累积单文件**，非按日分文件）
- 日任务命令：`we-mp-rss/.venv/Scripts/python.exe -u scripts/tools/pending_url_resolve.py`

三处与上文原始表述的差异，均为实现时的有意修正：

1. **台账路径改为 `ledger/` 单文件**。原方案按日写 `_automation_runs/<date>/pending_urls.jsonl`，会导致同一 URL 跨天重复解析、无法看趋势。改为 append-only 单台账，一条 URL 只解析一次。
2. **解释器必须为 we-mp-rss venv**（依赖 `requests`/`pyyaml`/`we-mp-rss core`）。脚本内置 re-exec 自愈：被其他 python 启动且缺依赖时自动切到 venv，故调用方写错路径也不致失败。
3. **灰度期 resolved 也不写入**。原方案是「og:url 已解析即 import」，灰度期降级为只记录，避免在未验证 pending 率之前引入新的不可逆写入。

**灰度基线（2026-12-12 21:2x 建立，11 条）**

| status | 数量 | error_type 分布 |
|---|---|---|
| resolved | 1 | —（「某公众号」00:42 条目，取到 `__biz` 长链） |
| pending | 10 | `http_200_len_0`×8（Kafka 系列）、`http_200_len_64`×1（Orca 第3期）、`no_og`×1（银行卡查询） |

分类结果与前次独立诊断（`outputs/坏链与回填失败诊断报告_2026-12-12.md`）逐条吻合，说明台账分类可信。

**灰度判定条件**：连续观测 12-12 / 12-13 / 12-14 三天，若 `pending` 占当日新增 token 链的比例稳定低于 20%，且 `error_type` 不出现成规模的 `skey_expired`，则把解析前移为写入前拦截（即真正落地本 ADR 的写入侧）；否则先治理 pending 来源。

判定不由人判断，由 `scripts/tools/pending_trend.py` 输出四种结论之一：

| verdict | 含义 |
|---|---|
| `INSUFFICIENT_DAYS` | 有效天数 < 3，继续观察 |
| `GO` | 各日 pending < 20%，可前移 |
| `HOLD` | 有日 pending ≥ 20%，先治理来源 |
| `BLOCKED_BY_SKEY` | 某日 `skey_expired` ≥ 10%，属凭证问题，前移会造成大面积误拦 |

**一个必须记住的日期语义陷阱**：台账的 `at` 是**记账时间**，不是条目入库时间。用 `--since` 回填历史失败条目时，`at` 全是今天，若按 `at` 分组会把 10 条 12-09 的历史 pending 算成「今日新增」，当日 pending 占比虚高到 91%。实测确认后已修：台账新增 `item_date` 字段（取自 `state.imported[url].date`），趋势脚本按 `item_date` 分组，缺失时反查 state，最后才退回 `at` 并告警。

同时把灰度起点设为 `guards.json` 的 `token_url_cutoff`：早于该日的记录列为「基线」单独展示、不参与判定。否则 12-09 那天 100% pending 会永久拉黑连续三天的门槛。`--all` 可关闭该隔离，仅用于对照。

**仍未落地**：写入路径未改。`weread_mp.py:96 build_mp_url()` 仍直接拼 token 链，`sync_from_wemp.py` / `ima_sync.js` 仍先写后判。灰度期结束后再动。
