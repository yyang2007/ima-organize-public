# AGENTS.md

## How we work

Read `bible.md` at the start of every session and update it after every decision. These rules are the standing workflow for this project; the engineering rules and guards below still apply.

Personal skills (call by name, stored in `.workbuddy/skills/`): `rewrite`, `prototypes`, `match-reference`, `video-notes`, `tweak-panel`, `lessons`. Together with the rules in this section they are the user's own stack.

1. **Core first.** Build the part that makes it fun or useful first, polish later, skip anything the core doesn't need. (tips 22, 29)
2. **Fast loop.** Get the user something tryable as soon as possible; they try it, react, we fix. After every working version ask one question: is it fun to use? (tip 40, bonus)
3. **Brainstorm first.** Before a new feature, give 3 ways to make the core better and let the user pick. (tip 28)
4. **Same picture.** If a request is vague, restate it as a well-known example we would both picture ("like X, but Y") and confirm before you build. (tip 06)
5. **Keep my words.** A long or angry message from the user is information, not noise. Never flatten it; use the `rewrite` skill. (tips 07, 16, 17)
6. **Pro words.** When the user describes something vaguely, give the term a pro would use in one line and add it to `bible.md` → `glossary`. Tell them what they're missing that they don't know to ask. (tips 05, 08, 36, 37)
7. **References.** Anything visual starts from a reference; use the `match-reference` skill. A screenshot, link or image the user pastes is the target: replicate it exactly unless they say otherwise. (tips 01, 02, 03, 19)
8. **Misses.** When the user says a result is wrong, first write back what they wanted versus what you built, then fix it. (tip 04)
9. **My taste decides.** When the user reacts to something, love or hate, save it to `bible.md` → `taste` and follow it. (tips 10, 38)
10. **Live numbers.** Any number that changes how it feels goes into the `tweak-panel`. (tip 20)
11. **Video.** When the user sends a screen recording or a video of something real, use the `video-notes` skill. (tips 09, 34)
12. **Swarm only what splits.** Use subagents only for tasks that don't depend on each other, like separate prototypes, and only a few at a time. Dependent work stays in order. (tips 21, 25, 26, 27)
13. **Honest limits.** Work in styles you can pull off well. If asked for something you can't do well yet, like faces or photorealism, say so and offer the closest version you do well or a ready-made asset. (tips 31, 32)
14. **Polish passes.** Once the core is fun, polish details in many small passes, one thing at a time. (tip 24)
15. **Own tools.** When a task repeats, build the user a small visual tool that shows options they can pick from. (tip 15)
16. **Open door.** Keep the project easy for others to help: a clear README and small tasks anyone can pick up. (tip 30)
17. **New models.** Keep one test task in `bible.md`. When the user switches to a new model, run it and show the difference. (tip 35)
18. **Effort.** Reasoning effort: extra high, not ultra. (tip 33; remind the user once)

## Agent skills

### Issue tracker

Issues 存于本仓库的 GitHub Issues（`yyang2007/ima-organize-public`），通过 `gh` CLI 读写。See `docs/agents/issue-tracker.md`.

### Triage labels

沿用默认 canonical labels：`needs-triage`、`needs-info`、`ready-for-agent`、`ready-for-human`、`wontfix`。See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout：repo 根 `GLOSSARY.md` + `docs/adr/`。See `docs/agents/domain.md`.

### 临时脚本目录约定

一次性脚本（诊断、探针、analyze/apply 中间版本等，命名以 probe_/diag/diagnose/analyze/apply/deep_dig/dump_/fetch_/_tools_ 开头）不得新增到 `scripts/tools/` 顶层。合法落点：`_automation_runs/<日期>/` 或 `scripts/tools/_scratch/`。`file_guard.py` 的 `SCRATCH_LOCATION` 类别对新增违规判 FAIL，历史已跟踪者只报 WARN（欠账）。前缀白名单在 `config/file_guard.json` 的 `scratch_script_prefixes`，为该判定的唯一来源。

### 本机运行约定

Windows / Git Bash 临时路径、Python 调 bash 拦截、后台任务轮询与本地单测注意事项见 `docs/agents/local-run-notes.md`。查后台状态用 `python scripts/tools/run_status.py`（只读聚合）；排查 `-2012`/`-2041`、配额冷却、方案 B 补录或续跑新号时先读 `_automation_runs/2026-12-26_new_accounts_continuation/README.md`。

### 项目级技能

项目运维与验收约定见 `.workbuddy/skills/ima-ops/SKILL.md`（线上验收门槛、外部接口 silent-success 测试、固定 CLI 运维入口、长跑监控与自动修复、通用技能只读边界）。`~/.workbuddy/skills` 下的通用插件技能保持原样。

## 规则与强制手段

| 规则 | 强制手段 |
|---|---|
| 一次性脚本不得新增在 `scripts/tools/` 顶层 | `scripts/tools/file_guard.py` + `config/file_guard.json` 前缀清单（新增 FAIL） |
| 所有 IMA 写入经统一网关，禁止账外写入 | `scripts/tools/check_write_bypass.py` + `write_gateway.guarded_state_write` + `compute_accounting`（`unaccounted=0`） |
| 禁止写死知识库编号（`kb_id`） | `scripts/tools/check_hardcoded_kb.py`（新增 FAIL，基线欠账 WARN） |
| 汇总器必须自带 RED 故障注入自检 | `CODING_STANDARDS.md` + `scripts/tools/check_all.py --self-test` |
| 微信读书仅用完整请求头，凭据双源必须同步 | `scripts/tools/weread_auth.py`（唯一 HTTP/写回入口）+ `scripts/tests/test_weread_auth.py`；`docs/微信读书-2012排查手册.md` 仅作背景 |
| reviewId 不得由 `db.db` 截断的 `articles.id` 构造 | `scripts/tools/weread_new_accounts.py:resolve_review_id` + `scripts/tests/test_weread_new_accounts.py` |
| 发票/修票必须把强制手段与授权边界传导到票面：唯一 owner、守卫指针、防空转负向断言（有效分母 > 0、`UNVERIFIED`/全 SKIP 不判绿）、认领 ≠ 授权 | `.github/ISSUE_TEMPLATE/{ticket,spec}.md` + `scripts/tools/check_ticket_body.py`（发布前校验；`scripts/tests/test_check_ticket_body.py` 覆盖）；`docs/agents/issue-tracker.md` 写明用法 |
| 跨 Git Bash / Windows Python 的临时文件路径不得使用 POSIX `/tmp` 字面量 | `scripts/tools/check_all.py` 的 `TMP_LITERALS`（`scripts/**/*.py` 判 FAIL）+ `scripts/tools/tmp_path.py`（唯一取路径入口）+
  `scripts/tests/test_tmp_path.py`；`docs/agents/local-run-notes.md` |
| 核心规范文档不得使用 GLOSSARY 的 Avoid 叫法（现行 scope：`AGENTS.md`、`_index.md`、`docs/adr/*.md`、`docs/agents/*.md`、`docs/*.md`） | `scripts/tools/check_all.py` 的 `TERMS` + `config/terminology_rules.json`（行内代码与历史说明行豁免；`scripts/tests/test_check_terms.py` 覆盖） |
| 推送后必须核对本地分支与远端一致才能报完成 | `scripts/tools/verify_sync.py`（领先/落后/分叉退出 1 并给出 push/pull 修复命令；`scripts/tests/test_verify_sync.py` 覆盖）+ 本规则 |
| 新增 `scripts/tools/` 顶层模块必须同时登记 `config/check_all.json` 的 `syntax.files` 与 `imports.modules` | `scripts/tools/check_all.py` 的 `MODULE_REGISTRY`（新增未登记 FAIL，历史欠账 WARN，基线 `config/module_registry_baseline.json`；`scripts/tests/test_check_all.py::TestModuleRegistry` 覆盖） |
| 凭据续期/探测只用固定入口，禁止在对话或临时脚本里内联重写 | `scripts/tools/weread_credentials.py`（`probe` / `refresh`，备份+双源写回+不打印明文）+ `scripts/tests/test_weread_credentials.py`；`docs/微信读书-2012排查手册.md` Step 3 |
| 台账未闭合 intent（unaccounted）修复只用固定入口，禁止在对话或临时脚本里内联补行 | `scripts/tools/ledger_repair.py`（`scan` / `repair`，写前备份、只增不删、证据不足报 NEEDS_REVIEW）+ `scripts/tests/test_ledger_repair.py` |
| 探测必须先只读 shelf 判 skey 再探目标接口，shelf 前置只有唯一实现 | `scripts/tools/weread_probe_guard.py:probe_shelf_first`（唯一 owner）+ `scripts/tools/check_all.py:check_shelf_first_probes`（`SHELF_FIRST_PROBE` 判 FAIL 并指名改用 `probe_shelf_first`）+ `scripts/tests/test_weread_probe_guard.py`（11:51 旧代码 RED 证明） |
| 含 sleep 的 While 长驻脚本必须接入代码指纹重载 | `scripts/tools/longrun_code_guard.py`（`fingerprint`/`changed`/`should_reload`/`discover_watched`）+ `scripts/tools/check_all.py` 的 `LONGRUN_FINGERPRINT`（新增未接入 FAIL，历史欠账 WARN，基线 `config/longrun_fingerprint_baseline.json`）+ `scripts/tests/test_longrun_fingerprint.py`（PID 4280 同类 RED 证明） |
| 配额状态读改写与原子写必须跨进程互斥 | `scripts/tools/weread_quota_guard.py:state_lock`（Windows `msvcrt` / POSIX `flock`，超时 `QUOTA_STATE_BUSY` fail-closed，锁覆盖 `reserve`/`observe_text`/`save`）+ `scripts/tests/test_weread_quota_guard.py::QuotaGuardConcurrencyTest`（无锁丢计数 RED 证明与跨进程锁超时） |
| 响应分类、码表与冷却/凭据决策只在 weread_response，配额状态按 scope 共用一份文件 | `scripts/tools/weread_response.py`（`classify`/`policy`，scope=shelf/content/articles，闭集 outcome）+ `scripts/tools/weread_quota_guard.py`（scope=content/articles 同一 `quota_state.json` 与 `state_lock`，`clear_cooldown` 唯一入口）+ `scripts/tests/test_weread_response.py`、`test_weread_quota_guard.py::QuotaScopeTest` |
| 查后台运行态只用只读聚合入口，不跨文件手拼 | `scripts/tools/run_status.py`（`--json`，只读聚合冷却/心跳/限流/进程/流水线计数）+ `scripts/tests/test_run_status.py` |

判断类纪律（授权边界、线上验收与技能只读、只增不删、执行到位与检查点落盘）见项目级技能 `.workbuddy/skills/ima-ops/SKILL.md` 第 1 / 4 / 5 节。
