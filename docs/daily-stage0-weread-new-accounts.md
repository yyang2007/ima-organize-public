# f3bd8d15 阶段 0.0 升级片段（spec #46 / #49，待 PAUSED 试跑与用户确认）

> 本文件仅提供**可直接粘贴到 `f3bd8d15-b5c5-4c5d-8fb2-1216a6b8105f` prompt 的阶段 0.0 片段**。
> 当前自动化保持 `PAUSED`：**不得**由 agent 修改 automation DB 或把状态改为 `ACTIVE`；
> 试跑通过并报用户确认后，由用户决定是否启用。

## 1. 运行态参数（由上层 prompt 注入，代码中不写死路径或库 ID）

| 参数 | 用途 | 运行态取值约定 |
| --- | --- | --- |
| `--config` | 运行态 `config.json`，`kb_id` 唯一来源 | 运行态订阅配置路径（无写死库 ID） |
| `--exclude-config` | 新号排除名单（默认 `{"exclude": []}`） | `config/weread_new_account_exclude.json` |
| `--inventory-keys` | IMA 库存三元组判重第三源（运行态） | 运行态 `ima_inventory_keys_*.jsonl`，参考 `f3bd8d15_upgrade_draft.md` |
| `--state` | IMA 状态记录事实源（运行态） | 运行态 `data/monitor/state.json` |
| `--ledger-dir` | 统一写入台账目录（运行态） | 运行态 `_automation_runs/ledger` |
| `--articles-jsonl` | `reviewId` 唯一权威来源 `aid` 清单 | 运行态 `new_account_articles.jsonl`，禁止由 `db.db articles.id` 截断构造 |
| `--db` | `we-mp-rss` 只读 feeds 与待拉清单 | 运行态 `db.db` |
| `--session-path` / `--lic-path` | `-2012` 时 `weread_auth` 双源写回目标 | 运行态两处凭据文件，写前备份、不打印 skey 明文 |

## 2. 可粘贴的 prompt 片段

```text
阶段 0.0（书架新号自动发现与持续增量；仅增不删；当前保持 PAUSED）：
1. 只读发现：执行
   python scripts/tools/weread_stage0.py discover \
     --config <运行态 config.json> \
     --exclude-config <运行态 config/weread_new_account_exclude.json> \
     --db <运行态 db.db> [--shelf-online --cookie-file <运行态凭据文件>] \
     --report <run_dir>/stage0_0/discovery_report.json
   书架 MP_WXS_* 订阅与既有 feeds/config 做单向差集，只增不删；命中排除名单的号跳过并记录。
2. 写阶段（复用 #47 有界切片 <=30 篇 / <=5 分钟 与 #48 分页续跑，唯一写入口为 WriteGateway）：
   python scripts/tools/weread_stage0.py run \
     --config <运行态 config.json> \
     --state <运行态 state.json> \
     --ledger-dir <运行态 ledger 目录> \
     --inventory-keys <运行态 ima_inventory_keys_*.jsonl> \
     --exclude-config <运行态 config/weread_new_account_exclude.json> \
     --articles-jsonl <运行态 new_account_articles.jsonl> \
     --db <运行态 db.db> \
     --api-cjs <运行态 ima_api.cjs> \
     --run-dir <run_dir> \
     --session-path <运行态 weread_session.yaml> \
     --lic-path <运行态 wx.lic> \
     --report <run_dir>/stage0_0/stage0_report.json
   等价地，由统一日任务入口执行：
   python scripts/tools/daily_run.py run --mode auto \
     --config <运行态 config.json> --run-dir <run_dir> \
     --state <运行态 state.json> --ledger-dir <运行态 ledger 目录> \
     --inventory-keys <运行态 ima_inventory_keys_*.jsonl> \
     --exclude-config <运行态 config/weread_new_account_exclude.json> \
     --articles-jsonl <运行态 new_account_articles.jsonl> \
     --weread-db <运行态 db.db> \
     --api-cjs <运行态 ima_api.cjs> \
     [--dry-run] [--pause-path <运行态 pause.json>]
   daily_run 默认链**只执行 stage0_0_discover（只读）**；stage0_0_write 默认关闭，
   仅在以下任一条件下进入，且必须带匹配当前 plan_sha256 的确认票：
     a) 运行态 config.json 显式设置 "weread_new_accounts": {"stage0_write_enabled": true}；或
     b) CLI 传 --enable-stage0-write --confirm-token <plan_sha256>（无票记为
        SKIPPED_PENDING_CONFIRM，不执行写阶段）。
   单个新号试跑（PAUSED 下允许，仅经网关，上限 <= TRIAL_MAX_ARTICLES=5 篇 / 1 片）：
   python scripts/tools/weread_stage0.py run --paused --trial --trial-mp-id <mp_id> \
     --network-confirmed --checks-no-fail [--checks-output <检查链输出文件>] \
     --config <...> --state <...> --ledger-dir <...> --inventory-keys <...> ...
   PAUSED 且未传 --trial 时自动降级为只读 dry-run（隔离到 run_dir/stage0_0_dry，绝不写真实状态）。
3. 口径与门禁：
   - 所有 IMA/state 写入经 write_gateway.py；付费仅留公开试读并加标注，og:url 不全进
     pending_urls.jsonl，单篇失败写死信台账不阻塞同批；unaccounted=0。
   - 凭据 -2012 全走 scripts/tools/weread_auth.py（weread_headers 与
     sync_dual_source_skey 双源写回），连续失败熔断并写运行报告；exception_policy
     口径一致：不自动刷新凭据、不自动恢复写入。
   - 检查链：check_all.py（含 --self-test）、check_write_bypass.py --json、
     check_hardcoded_kb.py、verify_pipeline.py --offline --json，FAIL=0。
   - 防空转：仅 dry-run 且 0 发现 / 0 写入时报告 verification_status=UNVERIFIED，
     不得判绿；须 PAUSED 下完成 dry-run 与单号小规模试跑、实际入库 >=1 篇且检查链无 FAIL
     （checks_output 含 FAIL/SKIP/UNVERIFIED 标记一律判失败），才进入报用户确认。
4. 人工门槛：试跑结果报用户；仅用户明确同意后才由用户/授权流程把 f3bd8d15 改为 ACTIVE。
   离线验证一律标注 network_confirmed=false，禁止声称线上试跑已完成。
```

## 3. 启用门槛（不可跳过）

- 自动化 `f3bd8d15` 保持 `PAUSED`；本票不修改 automation prompt 或状态。
- 试跑核对：`verification_status=VERIFIED_PENDING_USER_CONFIRMATION`（需实际入库 >=1 篇、
  `network_confirmed=true` 且检查链无 FAIL）、台账 `unaccounted=0`、检查链无 FAIL。
- 报用户确认后，由用户决定是否改 `ACTIVE`；确认 ticket #49 不等于授权启用。
