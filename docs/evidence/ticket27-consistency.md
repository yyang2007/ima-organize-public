# Ticket #27：文档与运行产物一致性检查

日期：2026-12-14。关联：spec #20、ticket #27、地图 #9。只扩展 #24 的统一入口 `scripts/tools/check_all.py`，不新增独立检查链。

## 权威事实与自动核对

1. **规则事实源**：`scripts/monitor/classify_rules.json`。冻结依据是 `docs/迁移记录_规则路由收敛_2026-12-14.md` §1：版本 **v6**、**31 条** `rules`；顶层字段为 `version / updated / min_age_seconds / unknown_time_policy / unknown_time_note / default_target / bad_titles / rules / changelog`；每条规则字段为 `target / keywords`。`min_age_seconds=900`、`unknown_time_policy=allow_with_warning` 同步核对。数字来自该迁移记录，不是估计值。
2. **文档声明**：同一迁移记录与 `_index.md` 必须保留上述版本、条数、字段名；缺失或改写即失败。
3. **环境治理决策**：共 5 项决策，编号集合必须为 `{15,16,17,18,19}`，每项带 `id` 与 `source`（issue URL）。离线快照 `ticket27-governance-decisions.json` 带 `captured_at=2026-12-14T00:00:00+08:00`，标题仅作抓取快照证据，不再与手写期望互比。研究票 #10–#14 不计入决策。配置冻结数量、编号集合、来源 URL 集合与研究票排除范围，避免依赖人工记忆。
4. 可选在线刷新：`python scripts/tools/refresh_governance_decisions.py --check` 用 `gh issue view` 核对当前编号、标题、URL，发现 `ID_SET_DRIFT` / `NUMBER_DRIFT` / `SOURCE_DRIFT` / `TITLE_DRIFT` 即以退出 1 报出；`--write` 才重写快照并更新 `captured_at`。本次 review-fix 未联网、未调用真实 `gh`，只用离线桩验证漂移检测。
5. 任一版本、条数、顶层/规则字段名、决策数量/编号集合/来源 URL 集合不一致时，`DOC_CONSISTENCY` 退出 1，并输出 `JSON_DIFF` 的 expected/actual 或 `MISSING_TOKEN`。其他检查仍运行；没有在文件守卫之外新增 WARN 或 FAIL 类别。

## 决策来源

| # | 原始标题 | 来源 |
|---|---|---|
| 15 | 数据库备份保留决策 | https://github.com/yyang2007/ima-organize/issues/15 |
| 16 | 日志保留决策 | https://github.com/yyang2007/ima-organize/issues/16 |
| 17 | CI runner 选择决策 | https://github.com/yyang2007/ima-organize/issues/17 |
| 18 | Playwright 正式依赖决策 | https://github.com/yyang2007/ima-organize/issues/18 |
| 19 | 环境治理实施顺序与验收标准 | https://github.com/yyang2007/ima-organize/issues/19 |

研究票 #10–#14 是上述决策的输入，不是额外决策，不计入 5 项。

## 缓存与运行产物保留/停止跟踪清单（仅清单，未执行）

| 范围 | 当前处置 | 依据与数量 | 执行前人工确认 |
|---|---|---|---|
| `data/monitor/backups/*.db` | 保留本地；停止跟踪候选 | #22 清单 14 个 DB、9 份唯一内容 | 逐路径确认；先批准加密私有归档、保留期限与敏感数据边界 |
| `_automation_runs/**/*.log` | 分级保留；仅 6 个候选停止跟踪 | #25 清单 239 个日志；3 服务原始 + 3 已迁移消费者 | 逐路径确认；先处理两个服务日志的凭据核验/轮换与敏感审查 |
| `_pw_probe/node_modules/` | 本地可再生成；停止跟踪候选 | #26 dry-run 567 个文件 | 逐项确认稳定版兼容验证；保留 `package.json`/lockfile，另行决定 alpha 探针退役 |
| `scripts/tools/__pycache__/` 等字节码 | 本地缓存；历史 HEAD 跟踪项仅 WARN | #21 文件守卫按 HEAD 增量判定 | 不把历史缓存当新增 FAIL；任何停止跟踪仍须逐路径批准 |
| `data/`、`outputs/`、`_automation_runs/` 的日常状态与报告 | 保留本地运行产物 | `_index.md`：主文件才是运行事实源，归档副本仅供检索 | 不批量删除；未来按 #22/#25 的引用和保留规则逐项审批 |

本票没有执行 `git rm --cached`、删除、移动、归档、历史重写或缓存清理。上述清单合并引用已批准的前置票产物，不重新生成或扩大候选范围。

## 复现与证据

- 正向：`python scripts/tools/check_all.py`
- 单元/CLI 负向：`python -m unittest scripts.tests.test_check_all -v`
- 可选联网核对（本环境未执行）：`python scripts/tools/refresh_governance_decisions.py --check`
- 既有链路：`python scripts/tools/rule_router.py`、`python scripts/tools/verify_pipeline.py --self-test`、`python scripts/tools/verify_pipeline.py --offline`
- 真实输出：`ticket27-test-output.txt`、`ticket27-negative-output.txt`、`ticket27-clean-clone-output.txt`。
- 当前合法 HEAD 的文件守卫预期 `FAIL=0`；历史字节码等只产生既有 WARN，不阻塞。统一检查只读取文件，不修改工作树。
- clean clone 实测（提交 `3f292bb`；review-fix 后重跑计数已同步）：`check_all.py` 的 36 项文档事实全部通过，`FILE_GUARD CHECKED=3233 FAIL=0 WARN=596 VIOLATIONS=0`，统一入口退出 0，汇总为 `FAIL=0 WARN=600`（历史 WARN 带原因，不计新增 FAIL）；`rule_router.py` 29 checks / 9 ROUTE_CASES 通过；`verify_pipeline.py --self-test` 与 `--offline` 均退出 0（后者既有 `FAIL=0 WARN=4`）。

## 回滚步骤

1. 按明确文件列表 revert 本票提交；不要使用 `git checkout .`、`git clean` 或历史重写。
2. 本票没有改 Git 索引或删除文件，无需恢复索引。未来若人工执行停止跟踪，发现问题时仅对获批路径执行 `git restore --staged -- <逐项路径>`，本地文件必须保留。
3. 若文档契约需调整，先更新权威事实与迁移记录，再更新 `config/check_all.json` 和本票证据；不得用删除断言的方式掩盖漂移。
