# IMA 整理工作区索引

更新：2026-12-26（CI 单测与票面校验落地；并入本地术语统一措辞）

## 目录

| 路径 | 内容 |
|---|---|
| `scripts/monitor/` | 公众号监控与回补脚本副本（config.json、ima_sync.js、generate_dashboard.js、sync_from_wemp.py、refresh_skey.py、manual_backfill.js、pull_history.js） |
| `scripts/reorganize/` | reorganize.py 副本 |
| `scripts/tools/` | _tools_1111.py 副本 |
| `scripts/check_archive_conflicts.py` | 归档冲突检查脚本 |
| `scripts/inventory_uncategorized.py` | 未分类解析状态盘点脚本 |
| `scripts/repair_bad_urls.py` | 两条历史坏链修复（执行前备份 DB） |
| `scripts/list_remaining_bad_urls.py` | 剩余坏链人工确认清单导出 |
| `data/monitor/` | state.json 快照 + history_reports 进度快照 |
| `data/reorganize/` | .ima_reorg.state.json 快照 + 归类映射 CSV |
| `data/tools/` | _tools_1111/state.json 快照 |
| `_automation_runs/<日期>/` | 每日自动任务日志与 run.md 汇总；启动即写 start.md |
| `outputs/` | 报告与清单产物 |
| `docs/微信读书-2012排查手册.md` | `-2012` 同码语义（登录态失效 vs 配额/风控）、6 步排查流程、凭据双源同步、历史案例速查与反模式 |
| `_automation_runs/2026-12-26_new_accounts_continuation/README.md` | 新号历史缺口补齐运行目录索引：入口脚本、状态文件、方案 B 与监控；排查 `-2012`/`-2041`、配额冷却或续跑新号时先读它 |
| `docs/CI单测与票面校验手册.md` | CI 单测 job 与触发分支、issue 模板与 `check_ticket_body.py` 判定项、POSIX 进程组超时修复等复用要点 |

副本用于归档和检索。自动任务执行仍使用原绝对路径，避免脚本相对路径依赖失效。原文件不移动、不删除。源文件更新时按需刷新副本。
归档副本会滞后于原文件（2026-12-10 实测副本 date=2026-12-09 / daily_used=140 / moved_ids=38991，主文件 date=2026-12-10 / 38 / 39139）。判定状态一律以原路径主文件为准，副本只用于检索。

## 自动任务分工（当前唯一权威口径）

| 任务 | ID | 状态 | 调度 | cwds | 职责 |
|---|---|---|---|---|---|
| IMA 知识库统一日任务（整合版 v4 · 单入口） | f3bd8d15-b5c5-4c5d-8fb2-1216a6b8105f | ACTIVE | 每日 08:30 | `D:\IMA整理` | 唯一 IMA 写入口：阶段 0 采集（8001 we-mp-rss + URL 入库）→ 阶段 A 归档预检 → 阶段 1-5 拆分/归集/归位/工具层/update，全串行 |
| 公众号历史 URL 回补（已归档·只读确认） | 52dfba83-9856-4fc7-85e1-a2cbece08437 | PAUSED | 原每日 06:30 | `D:\IMA整理` | URL 导入已完成 4712/4712；已归档只读，不启动采集服务、不改 IMA state、不纳入统一任务 |
| 生成昨日 AI 重点资讯总结（非 IMA 独立任务） | cloud:11289581 | PAUSED | 每日 09:00 | 云端任务不接受 cwds，靠 prompt 内绝对路径 | 非 IMA 资讯摘要，独立调度，不写 IMA state、不占调用预算、不纳入统一任务 |

当前 3 个 automation：1 个 ACTIVE（v4 单入口）、2 个 PAUSED（06:30 回补、cloud 资讯摘要）。**IMA 采集与归并只有一个写入口**，不再有 08:00 独立监控任务，也不再需要靠时间错开。v4 调度为每日 08:30（rrule FREQ=DAILY;BYHOUR=8;BYMINUTE=30），与【启动】记录一致；早期文档里的 08:00 指已删除的旧监控任务，不是当前调度。

2026-11-29 13:02 口径统一（未删除任何任务）：用户提出把 `52dfba83` 与 `cloud:11289581` 也一起改。因删除 ACTIVE 任务属不可逆操作且未获明确确认，本轮选择「只统一口径、不删除」。两个任务都已重写 prompt 并改名：`52dfba83` 改为只读归档态，kb_id 从 config.json 读取、修正 `refresh_skey.py` 禁令措辞、明确不启动采集服务、不碰 IMA state；`cloud:11289581` 补上非 IMA 边界声明（不写 state、不调 OpenAPI、不占调用预算、不参与阶段顺序）与绝对输出路径。两者 cwds 目标统一为 `D:\IMA整理`，但云端任务 `cloud:11289581` 平台侧不接受 cwds 字段（两次设置均返回空数组），已改用 prompt 内绝对路径保证落盘位置，不影响执行。

## 已退役 / 已删除任务

已删除的 5 个 PAUSED IMA 旧任务：

- 0a684de1 公众号历史回补断点续跑
- 4ae239bb 公众号历史回补续跑
- 1156817c IMA ① 工具层全量重扫
- 0e00499d IMA 每日批次四阶段
- 80307124 IMA 归并续跑 update

删除前已审计，理由见 `outputs/IMA任务审计_2026-11-28.md`。

2026-11-29 12:36 合并退役：

- `a06764ba-5fcd-4805-ba57-ec6a6985202a`「公众号文章监控入库（修复版）」原 08:00 ACTIVE 任务已删除，其采集逻辑（8001 we-mp-rss 鉴权 / skey / mps/update / 坏链修复 / sync_from_wemp.py --days 2 / WebSearch 回退 / import_urls）整体并入 v4 阶段 0。删除原因：与统一任务双生产者写同一 state.json、同一未分类库，且 cwds 分散（原为 `D:\WorkBuddy\automation-2026-11-27-10-55-39`）。

## 关键变更

1. 当前未分类库 ID 为 `ima_kb_Mxs0ZWG3`（config.json knowledge_base.kb_id，2026-12-09 删除重建后复核）。旧 `ima_kb_Fldwio6c` 已随删除失效，**任何阶段不得写死**；阶段 0、阶段 3 第一条、阶段 5 均从 config.json 读取。
2. 整合任务 v4 已把阶段 A、阶段 3 源库统一为 `ima_kb_Mxs0ZWG3`，并合并原 08:00 监控为阶段 0。旧 v3 的「阶段 3 → 阶段 5」前置链路描述已作废。
3. **8765 collector 服务已彻底下线**：2026-11-29 12:36 终止残留 uvicorn 进程（PID 16900，命令 `service.main:app --port 8765`），端口无监听、health 不可达。wechat-article-collector 的 run.py 与 md 全文采集链路全面禁止，不得再启动。
4. 端口分工：**8001 仅归 v4 阶段 0 的 we-mp-rss 采集使用**（服务不通时按宿主后台任务启动，config.yaml `redis.server.enabled: True`）；阶段 1-5 不启动任何采集服务。
5. 固定顺序改为**单任务内串行**：阶段 0 采集 → A 预检 → 阶段 1 → 2 → 3 → 4 → 5。其中「监控 → 阶段 3 → 阶段 5」相对顺序不变，靠 `monitor/state.json` 的 imported 与 `.ima_reorg.state.json` 的 moved_ids 双重去重。不再依赖 06:30 / 08:00 / 08:30 三个时间窗错开。
6. `.ima_reorg.state.json` 控制阶段 1/2/3/5 的当日调用预算，`_tools_1111/state.json` 控制阶段 4。每阶段前复查 `daily_used`，date 为今天且 >= 400 即跳过剩余归位阶段并写 run.md 说明。
7. `--rescan` 会清空 33 夹缓存，已退役，任何阶段不得调用。
8. 06:30 回补已改用 URL 且已完成（fix_bad_urls ok=4712，batch_import_urls_done=4712），任务 PAUSED。禁止 md 全文链路（extract_full_md.py、upload_full_md.js）。**增量监控的 `sync_from_wemp.py` → `ima_sync.js --url-mode` 属 URL 入库链路，允许**；`refresh_skey.py` 仅用于 skey 检查，允许。
9. 2026-11-29 03:00 用户要求暂停所有任务；10:00 要求开启所有任务；11:50 公众号监控修复（鉴权带 token、skey 无新值降级 WARN、2 条坏链写回 og:url）；12:05 坏链与 URL 入库三轮修复；12:28 剩余 115 条坏链导出人工确认清单（110 组）。详见 `outputs/手动整理_2026-11-29/`。
10. **2026-11-29 12:36 方案 A + B 一起落地**：先停 8765，再把 08:00 监控并入 v3 得到 v4 单入口，删除 a06764ba，统一 cwds 为 `D:\IMA整理`、统一知识库编号从 config.json 读取。`_automation_runs/2026-11-28/run.md` 顶部已追加「阶段 0 已废弃」标注，其 8765 与旧 kb_id 内容仅作历史留存，不作为后续执行依据。
11. **2026-11-29 13:02 外围任务口径统一**：`52dfba83`、`cloud:11289581` 均改名并重写 prompt，状态与调度不变。三处旧冲突已消除：写死知识库编号改为从 config.json 读取；`refresh_skey.py` 禁令收窄为「禁止用于 md 全文回补」，v4 阶段 0 的 skey 检查允许；cloud 补上非 IMA 边界声明。云端任务 cwds 字段平台侧不生效，用 prompt 绝对路径兜底。本轮**未删除任何任务**。
12. **2026-11-29 14:05 坏链清零**：13:57 用户再次要求修复坏链。诊断发现 skey 返回 -2012 登录超时，刷新后恢复。用 `repair_bad_urls.py --all` 修复剩余 115 条，DB 校验 `remaining_bad=0`。随后 URL 入库 pending 0、增量 scan 23 / pending 0 / failed 0，看板 8317 articles / 10 accounts / 39 runs。人工确认清单失效，无需回填。报告 `outputs/手动整理_2026-11-29/坏链与URL入库报告.md`。
13. **2026-11-29 16:14 结构铁律：仅未分类库允许根目录平铺**：用户明确「除未分类允许平铺文件，其他目录不允许平铺」。即 ①-⑦ 七个目标库的根目录只能放二级夹，**不得有任何平铺散文件（`media_type != 99` 的条目）**；未分类库 `ima_kb_Mxs0ZWG3` 根目录允许平铺（2026-12-09 删除重建后为 0 条）。16:13 实测七库根目录 `media_type != 99` 条目均为 0（子夹 9/7/6/6/4/6/6），全部条目已在二级夹内，约束当前满足。脚本侧 sort/update 的目标 `folder_id` 均取 `state.folders[一级||二级]`，缺映射即 SKIP，不会平铺到根目录；唯一前提是 `classify()` 的 `sub` 非空。新增/归位条目必须落到已存在的二级夹（必要时先 `ensure_one_folder` 建夹），**禁止把任何条目直接搬进 ①-⑦ 库根目录**。核查脚本见本次 run 汇总。
14. **2026-11-29 21:36 书架新增 2 个公众号**：某公众号 #1（MP_WXS_3637853253）、某公众号 #2（MP_WXS_3538306517）。已加入 we-mp-rss 订阅与 monitor/config.json，账号数 12。其中 1 号 20 条坏链已修复。增量首轮 imported 2、failed 0，复测 pending 0。看板 8319 articles / 12 accounts / 40 runs。当日 daily_used=480，阶段 1-5 归位跳过。报告 `outputs/手动整理_2026-11-29/新增公众号增量监控报告.md`。
15. **2026-12-01 22:14 WorkBuddy 任务整理**：用户选择方案 A。保留 v4 单入口 ACTIVE；历史 URL 回补保持 PAUSED；cloud AI 资讯因无今日产物，按确认设为 PAUSED。清理 11 个 completed 会话任务。新增 `outputs/WorkBuddy任务总表.md` 作为统一任务口径。
16. **2026-12-02 20:17 某公众号历史 URL 回补**：书架新增账号 `某公众号`（MP_WXS_3906631122），加入 we-mp-rss 订阅与 `monitor/config.json`（账号 12→13，副本已同步）。`wemp_history.py` 抓历史 536 篇（complete=true）；`fix_bad_urls.py` 取 og:url 成功 412 条，124 条为微信读书「失效的验证页面」无原文链接，不可回补；`batch_import_urls.py` 412/412 入库未分类库，失败 0；state imported 8317→8755，看板 8755 articles / 13 accounts / 44 runs。IMA 抽样确认未分类库 442 条，新条目 create_time=20:17。报告 `outputs/某公众号_历史URL回补报告.md`。
17. **2026-12-08 12:10 书架新增 1 个公众号的历史 URL 回补**：用户要求对该号开启历史采集。书架按 MP_WXS_3939346200 定位该号。skey <REDACTED> 修复书架 -2012 后列出 14 本；weread/collect 建订阅（首屏 20 篇）；`wemp_history.py` 抓 242 篇（complete=true）；`fix_bad_urls.py` 237 ok / 5 no_og；`batch_import_urls.py` 新号 237/237 入库，另补提旧遗留 118 条；state imported 8789→9144，看板 9144 articles / 14 accounts / 49 runs。config.json 账号 13→14，副本已同步。备份时间戳 20261208_114528。报告 `outputs/某公众号_历史URL回补报告.md`。
18. **2026-12-08 12:36 双公众号历史 URL 回补**：用户要求对 `某公众号`（MP_WXS_3871567316）与 `某公众号`（MP_WXS_3293268739）做历史抓取。书架 16 本确认两号未订阅；weread/collect 建订阅各首屏 20 篇；`wemp_history.py` 分别抓 192 篇（9 页）与 185 篇（11 页），均 complete=true；`fix_bad_urls.py` 159 ok / 33 no_og 与 185 ok / 0 no_og；`batch_import_urls.py` 344/344 入库未分类库，净增精确匹配无旧遗留补提；state imported 9144→9488，看板 9488 articles / 16 accounts / 50 runs。config.json 账号 14→16，副本已同步。备份时间戳 20261208_121228。报告 `outputs/双公众号历史URL回补报告_2026-12-08.md`。
19. **2026-12-08 19:55 新增双公众号日常增量监控**：书架新增 `某公众号`（MP_WXS_3088390985）与 `某公众号`（MP_WXS_3694027467），用户要求只开日常增量、不做历史回补。书架探测 -2012 后刷 skey <REDACTED> 恢复，书架 18 本；weread/collect 建订阅两号（content_incomplete 正文限流，但订阅与 URL 列表正常落库，feeds 16→18）；mps/update 验证文章数增至 13/13；sync_from_wemp.py --days 2 → scanned 34 / pending 7 / skipped_ima 7 / failed 0（去重生效）。config.json 账号 16→18，看板 9488 articles / 18 accounts / 51 runs，副本已同步。备份时间戳 20261208_195601。报告 `outputs/新增双公众号日常增量监控开通报告.md`。

20. **2026-12-10 20:05 需求对准落地**：用本地 grill-with-docs 技能做两轮拷问，Q1 至 Q9 全部按推荐答案敲定。v4 prompt 清掉 9+2 处旧 kb_id 改为 KB_UNC 占位、3.5-B 的 12 条规则移入规则表 `scripts/monitor/classify_rules.json`、补 Q2 完成定义 / Q4 已解析判定 / Q5 术语与优先级断言，并写明「禁止 `--min-age 0`」「CSV 由 `build_mapping.py` 产出」。新建规则表、映射脚本、状态视图、API 客户端、`GLOSSARY.md` 与 ADR 0001；`classify_settle.py` 删 `route()` 与硬编码 KB/F/日期，改读规则表与主 state（原文件备份为 `classify_settle.py.bak_20261210`）。两份架构评估报告与两轮访谈记录按 Q1 存档不回写。明天 08:30 为新流程首跑。

21. **2026-12-26 04:05 CI 单测与票面校验落地**：把「规则与强制手段」从 `AGENTS.md` 文本落成可执行的三件套（详见 `docs/CI单测与票面校验手册.md`，提交 `2bb2c14`、`b0257f7`、`b6dc67f`、`5af0006`）。CI（`.github/workflows/offline-check.yml`）在原有 `check_all.py` 之外新增 `unit-tests` job，安装 `requests`、`pyyaml` 后运行 `python -m unittest discover -s scripts/tests -p "test_*.py"`，push 触发分支扩为 `integration/**`、`ticket/**`、`acceptance/**`；`test_check_all.py::TestWorkflowContract` 锁住工作流必备 token。票面侧新增 `.github/ISSUE_TEMPLATE/{ticket,spec}.md` 与 `scripts/tools/check_ticket_body.py`，发布前校验必备小节、守卫指针、唯一 owner、防空转断言（空集合、全 SKIP、`UNVERIFIED`、分母不可得）、认领≠授权、禁用措辞（`可立即开始`、`无须逐号确认`）以及标题硬编码账号数。CI 首跑暴露并修复一个真实缺陷：POSIX 下 `online_acceptance._run` 超时只杀直接子进程，导致孙进程残留；改为 `Popen(start_new_session=True)` + `os.killpg(proc.pid, SIGKILL)`，Windows 保持 `taskkill /T /F`。复推后两个 job 全绿，`Unit tests` 417 tests / 63s。复用要点：新模块要同步进 `config/check_all.json`，改 workflow 要同步契约测试，本地全量单测会被沙箱 safe-delete 拖慢，结果以 Linux CI 为准。

## 需求载体与产物登记

| 载体 | 路径 | 职责 |
|---|---|---|
| 权威需求 | v4 automation prompt `f3bd8d15…` | 编排顺序与业务口径的唯一执行依据 |
| 契约附件 | `_index.md` | 结构铁律、能力边界、人工通道 |
| 术语表 | `GLOSSARY.md` | 44 个项目专用术语与 `_Avoid_` 列表（含三元组/四元组、写入网关、drop/keep 与跨源对账、幂等写入、增量变化三组共 11 个国际术语的本项目口径） |
| 架构决策 | `docs/adr/0001-parsed-by-title.md` | 已解析判定口径 |
| 规则表 | `scripts/monitor/classify_rules.json` | 3.5-B 的语义规则（v6：31 条规则 + default 兜底，7 个库全覆盖）。演进：v2 只 12 条且仅覆盖 ①⑤⑥，②③④⑦ 零规则 → 700 条里 576 条落 ⑥.4.6；v3 补 ②④；v4 补 ③⑦ 与 Java 并发/DDD/单测关键词；**v5（2026-12-13）补 106 条技术文与 AI 工具词**——v4 的兜底 167 条中 106 条实为技术文（JVM 27、Orca/OpenClaw/WorkBuddy 等工具 30、MySQL 7、MQ 7、Linux·git·排查 15、提示词 3、② 2），原因是表内无 `jvm`/`innodb`/`orca` 等词，静默落 default；v5 只用指向明确的词，未加裸 `ai`/`代码`/`教程` 以免误吞职场情感类。改规则必须先 `simulate_rules_v5.py` 零成本模拟、人工审核改判清单，再 `apply_rules_v5.py`（幂等）；prompt 只引用不复制文本 |
| 规则匹配口径 | `scripts/tools/rule_router.py`（`build_mapping` 仅 re-export） | **匹配忽略空白**（2026-12-12 起）。标题常写「AI 编程」而关键词是「ai编程」，直接子串匹配会静默漏掉；归一化后同时提升召回并纠正误判（「AI 编程…上下文网关」曾被"网关"抢到 ④.3，现正确落 ①.1） |
| 平铺核查 | `scripts/tools/check_root_flat.py` | 只读。**原版用 `offset` 分页而 API 是 `cursor` 分页，服务端忽略 offset → 每页重复同一批、`is_end` 永不为真 → 死循环且零输出**，历史「平铺 0」由此得来是假绿。已重写为 cursor 分页 + `max_pages` 上限 + 非零 `exit 1`；2026-12-12 二改：7 库 ID 从重组 state 的 `kbs` 读（不再硬编码）、抽出 `audit()` 供守卫复用、目标库发现首条散文件即停。2026-12-12 实测：7 个目标库全 0，未分类 3。2026-12-25 三改：迁到 `ima` 包（内部 reader），抓包走 `--capture`/`IMA_CAPTURE`，库名取自 state `kbs` 键 + config `kb_name`、内部编号由 `Ima.knowledge_bases()` 解析；`count()` 改用 `Ima.list_folder` 自动翻完根目录（不再提前退出）；`audit()` 可注入 `ima`，守卫调用方式不变 |
| 映射生成 | `scripts/tools/build_mapping.py` | 产出四列 CSV，禁止模型现场判断语义或手写 |
| 状态视图 | `scripts/tools/state_view.py` | 只读，出三类分布、终态清单与对账差异 |
| API 客户端 | `scripts/tools/ima_client.py` | 旧轻量 OpenAPI 客户端（cursor 分页与限频重试）。**存量脚本已全部迁至 `ima` 包**，仅保留兼容与旧测试引用；新脚本一律用 `scripts/tools/ima/` |
| IMA 访问 module | `scripts/tools/ima/` | 统一访问层：`Ima` 提供列库/列文件夹/搜索/删除/查在线态/通用 OpenAPI 调用；内部 reader+writer 走抓包请求头，OpenAPI adapter 走 node `ima_api.cjs`。`search()` 走 `search_knowledge` 自动翻页（只检标题/片段，不能据此判正文），需 `openapi_ids={库名: ima_kb_*}` 换算；`openapi_call()` 是含写方法（`move_knowledge`/`import_urls` 等）的通用透传：单次不重试、返回原始响应、不写台账，写操作仅限 `write_gateway` 统一编排。2026-12-25 新增 search 与通用 OpenAPI 调用，并补 `OpenApi.opts_json()` 与限流 telemetry 回调；探针/快照/验收/写入网关全部迁入 |
| 回填探针 | `scripts/tools/probe_failed10.py` / `probe_content_readable.py` | 只读。前者按标题依次搜 8 个库定位回填失败条目（`Ima.search`，命中即停）；后者用正文独有句复搜判断正文是否被索引（对照组为空壳条目）。库映射为「库名 -> ima_kb_*」，未分类库编号读 config，均经 `Ima(openapi_ids=...)` 换算 |
| 微信读书新号发现 | `scripts/tools/weread_new_accounts.py` | 只读。以书架 `/web/shelf/sync` 的 `MP_WXS_*` 为订阅事实源，与 `config.json accounts` / `db.db feeds` 做单向差集（只增不删）；提供 `aid_index_from_rows` 与 `resolve_review_id`——db.db `articles.id` 的 `_WR` 后缀被截断到约 64 字符，reviewId 必须从 `/web/mp/articles` 的 `aid` 取。2026-12-25 实测书架 85 号、feeds 31 号，发现 54 个未入链路新号 |
| 一次性探针归档 | `scripts/tools/_scratch/` | 2026-12-25 归档 20 个历史一次性 probe/diag/diagnose 脚本（风控/坏链/短链/og 调查），依 `file_guard.py` 允许落点移入子目录，不删历史、不计 SCRATCH_LOCATION 违规。顶层仅留活跃的 `probe_failed10.py`/`probe_content_readable.py` 与受 `LegacyEntriesTest` 保护的退役桩 `probe_final12.py` |
| 只读快照 | `scripts/tools/enumerate_ima_snapshot.py` | 只读。按重组 state 的 `kbs`/`folders` 翻全量目录并补 `get_media_info`，写 jsonl + report（sha256、errors、重复页行）。走 `OpenApi.call`（白名单只放行 list/media_info，写方法在调用 adapter 前拒绝），保留 1.2s 调用间隔与限流 telemetry 埋点 |
| 在线验收 | `scripts/tools/online_acceptance.py` | 实网验收：`probe` 只读探活（IMA 只读走 `OpenApi.raw_call`，白名单 + 凭据只判存在性）→ `plan` 零写入生成阶段令牌 → `stage` 逐阶段 fail-closed 放写（写阶段委托 `write_gateway`/`backfill_weread_gaps`/`relocation`） |
| 写入网关 | `scripts/tools/write_gateway.py` | 唯一 IMA / state 写入口：gate → dedup → intent 台账 → IMA（`OpenApi.raw_call` 单次不重试，预算/退避/台账由网关编排）→ state → 终态台账；`--self-test` 可离线自检 |
| 管线守卫 | `scripts/tools/verify_pipeline.py` | 只读。阶段 A 末尾**必跑**（默认含结构铁律，`--offline` 跳过）。FAIL 管回归、WARN 报欠账。`--self-test` 回放注入合成空壳断言 I2 必须拦截。**I8_rule_coverage**（2026-12-12 新增）：任一库规则数为 0 即 FAIL——规则表缺整库不会报错，只会静默全落 default_target，本次 576 条误判即由此而来。**I1 拆两条**（同日二次修订）：`I1_archive_flat` 归档 7 库平铺 >0 即 FAIL；`I1_uncat_inflight` 未分类在途 > 容忍基线（3 条终态）只 WARN——设 FAIL 会让阶段 A 红、流程中止，永远进不到清积压的步骤 |
| 守卫配置 | `config/guards.json` | `token_url_cutoff`（棘轮起点）/ `budget_protect` / `max_token_urls_hist` / `root_flat_uncat_tolerate`（3，未分类在途容忍基线，含 3 条「微信公众平台」未解析终态说明） |
| 硬编码门禁 | `scripts/tools/check_hardcoded_kb.py` + `kb_baseline.json` | AST 扫描（非 grep），比对基线只报新增；`--strict` 用于整改验收，`--update-baseline` 需人工确认 |
| token 链解析记账 | `scripts/tools/pending_url_resolve.py` | 阶段 0.5（阶段 0 后、阶段 1 前）。只读记账：不调 `import_urls`、不写 state。台账 `_automation_runs/ledger/pending_urls.jsonl` 跨日累积，一 URL 只解析一次。`--report` 只读汇总，`--since` 回溯，`--limit` 小批，`--self-test` 离线校验台账逻辑。须用 we-mp-rss venv（内置 re-exec 自愈） |
| 灰度台账 | `_automation_runs/ledger/pending_urls.jsonl` | append-only，字段 `at/old_url/title/account/item_date/status/good_url/error_type`；`status` 仅 `resolved`/`pending`。灰度期 resolved 也不写入 IMA（ADR-0002） |
| 灰度趋势 | `scripts/tools/pending_trend.py` | 只读。按**条目日期**（`item_date` → state 反查 → `at` 兜底）分组，输出 GO/HOLD/BLOCKED_BY_SKEY/INSUFFICIENT_DAYS。默认从 `guards.json` 的 `token_url_cutoff` 起算，早于该日的记录列为基线不参与判定 |
| 金标准抽样 | `scripts/tools/gold_build.py` | 只读。抽样框=历史未分类流入 CSV（去重后 2804 条），按一级夹**近似等额**分 60 条（③⑦ 历史样本近 0，各取 3 个二级夹首页补入，`frame_stats.json` 标明"仅首页非全量"）。产出盲标表（**无规则预测、序号已打乱**——按夹排序会把答案泄漏给标注者）、隐藏 key、155 目录清单、`folders_hash`。历史框偏难 → `P(可判)` 被低估，属保守方向 |
| 标注台 | `scripts/tools/gold_ui.py` → `data/gold/标注台.html` | 只读源表、覆盖生成 HTML。单文件离线标注界面：内嵌**只有序号+标题+155 目录名**，不含规则预测；<kbd>1–7</kbd>/<kbd>0</kbd> 快捷键、二级夹按一级过滤、进度存 localStorage 可续填、导出 CSV 头与原表逐字一致（BOM+CRLF，可直接覆盖 `gold_60_blind.csv`）。与 `gold_build.py` 同步失效：重抽样后须重新生成。`--blind/--out/--store/--download` 可复用同一套界面生成 holdout 批次（store 不同则 localStorage 进度互不覆盖） |
| 标签落盘 | `scripts/tools/gold_from_clip.py` | 读剪贴板（或 `--text 文件`）→ 写 `gold_60_blind.csv`，自动识别两种输入：标注台「复制到剪贴板」的 CSV 文本、控制台 `copy(JSON.stringify(localStorage...))` 的 JSON。**序号越界即拒绝写入**（防粘错表）、写前自动 `.bak_<时间>`、写完打印分布与仍空条数。存在原因：预览面板的沙箱 iframe 拦截下载，`a.download` 点了不出文件 |
| 落盘接收端 | `scripts/tools/gold_sink.py`（127.0.0.1:18080） | 标注台的 `POST /save` 接收端，直接把 CSV 写进 `gold_60_blind.csv`（写前 `.bak_<时间>`、序号越界拒写）。**存在原因**：预览面板是沙箱 iframe，`a.download` 被拦、`navigator.clipboard` 需授权、`alert/confirm` 被静默吞掉——三者叠加表现为"点了没反应"。**注意 52100 在本机被占（WinError 10013），固定用 18080**；服务未启动时页面会退化为"展开文本框手动复制" |
| 金标准打分器 | `scripts/tools/gold_eval.py` | 只读。用 60 条金标准给**任意规则表**打分（`--rules`），匹配口径经规则匹配模块（`scripts/tools/rule_router.py`）取得。`--labels raw/revised` 切换原始/修订标签；`--backlog` 附历史 384 条兜底率。2026-12-13 实测：v5 0.483 → v6 0.917，兜底误收 23 → 3 |
| 规则生成 | `scripts/tools/rules_v6.py` | 由 v5 生成 v6 候选到 `data/gold/`，**不直接改生产**。带硬校验：ADD / DROP / NEW_RULES 三类里的 target 写错、或一个词都没加进去就 `SystemExit`——此前两次因为 `str.replace` / target 拼写不匹配而**静默丢弃**关键词，导致精度虚低 |
| 金标准结算 | `scripts/tools/gold_score.py` | 只读。算 `P(标题可判)`+Wilson 区间、规则一级精度、分夹明细、混淆矩阵；带 `--body` 时算 A/B 轮 κ。**按 ADR-0005 预注册阈值直接输出决策**（<0.60 换架构 / 0.60–0.85 目标 0.75 / >0.85 目标 0.90；规则差距 >0.20 先改规则而非改架构） |
| holdout 抽样 | `scripts/tools/gold_holdout.py` | 60 条已被用于调参（0.917 是**乐观值**），验收必须换一批「规则冻结后才流入」的条目。四路池并集：`seed_file`（主动投喂清单）> `uncat_live`（未分类现存）> `base_diff`（`freeze --full` 全库快照差，唯一无偏主力）> `ledger`（from=未分类 的新归位）。硬排除 gold_60 与历次 holdout 的 `media_id`/同标题；8 层分（兜底单列，防被 ⑥ 的抽样配额吞掉）近似等额；**预测在抽样时写进 key 并记 `rules_sha`，之后不重跑规则**。子命令 `freeze / status / build / guard`；`n<35` 时 `build` 返回 3 并算缺口下界，`guard` 按冻结预测出 PASS/WARN/FAIL/HOLD |
| moves 推导 | `scripts/tools/derive_moves.py` + `_automation_runs/ledger/moves_derived.jsonl` | 只读 + append。`state.json` **只有 `moved_ids`，无 from→to**，故从「计划 CSV ∩ `moved_ids`」推导 from→to（2026-12-13 实测 105/105）；`--snapshot` 每轮拍快照到 `state_snapshots.jsonl`，用「快照差 − 计划行数」算缺口。**`--mode update` 无计划文件**，历史 41327/41432 条不可推导——这是"账外写入"的真正规模，需前向埋点而非回溯 |
| 官方限流埋点 | `data/telemetry/ratelimit.jsonl` | 只观测。`OpenApi` 的 telemetry 回调（或旧 `ima_client.call()`）记录 220021/200001/`retry_exhausted`/`empty_response` 事件，14 天后用「日调用量 vs 事件数」定 `budget_protect`。**实测发现**：apiPath 不存在时 `ima_api.cjs` 打印空 body 且 **rc=0**，旧实现重试 4 次后压成 `retry_exhausted`；现返回 `empty_response` 并 1.9s 失败 |
| 度量决策记录 | `docs/adr/0005-measurement-integrity.md` | 预注册：判据单位（一级硬/二级白名单软）、`P(可判)` 与规则精度分开、七条阈值表、`budget_protect=400` 是**自设预算非平台约束**（`api.md` 598 行无限流数值）、完成定义四"且" |
| 在库判定 | `scripts/tools/scan_kb_titles.py` / `enum_kb.py` | 只读，回答"某篇到底在不在库、落哪个夹"。`scan_kb_titles.py <库序号> <关键词,...>` 列一级夹后夹内筛标题，单库约 2 分钟，**首选**；`enum_kb.py` 递归含三级夹但 ④ 库会超时（>9 分钟），仅适合小库。二者取代 `search_knowledge` 做身份判定（后者按相关性召回，5 个不同标题会返回同一 `media_id`） |

**不新建 SQLite `article_state` 表**：`monitor/state.json` 的 `imported` 11751 条与主 `.ima_reorg.state.json` 的 `moved_ids` 39139 / `folders` 155 / `kbs` 7 已是事实源，新建会产生第三个事实源。18 个 progress 里 11 个是历史备份快照，不合并。该决定容易反转，按 `ADR-FORMAT.md` L37 不单独建 ADR。

两份架构评估报告、两轮需求拷问记录属过程产物，按 Q1 保持原样存档，不再回写修订。

## 外部能力契约

- `api.md` 列 10 个 OpenAPI 方法；`reorganize.py` 另调 `create_knowledge_base`、`create_folder`、`move_knowledge`，属文档外能力，已在生产使用。
- **正文可读性**：MCP 方法 `fetch_media_content(media_id)` 返回结构化正文（保留段落 DOM 路径，实测 8,867 字全文）。它不在 OpenAPI 文档内、托管在 `https://ima.qq.com/mcp`、不可脚本化批量调用，**只能用于小样本对账抽检**（ADR-0001 修订）。
- **`search_knowledge` 对 media_type=6 只检索标题**：正文独有句查询返回空列表；`highlight_content` 对公众号条目恒为空字符串。故不能用「正文句能否搜到」判断正文是否入库，也不能用它做落点校验（同标题重复条目会返回错的那条，必须用 `parent_folder_id` 或列目录比 `media_id`）。**边界收紧（2026-12-12）**：它按相关性召回，实测 5 个不同标题返回同一个 `media_id`，因此只能用于发现线索，**禁止用于任何身份/存在性/落点判定**。判"某篇在不在库"用 `scripts/tools/scan_kb_titles.py <库序号> <关键词,...>`（列一级夹后夹内筛标题，单库约 2 分钟）；`scripts/tools/enum_kb.py` 虽递归更全，但在 ④ 库会超时（>9 分钟未完成），只适合小库。
- **本地 `articles.content=0` ≠ IMA 无正文**：两者是独立采集链路。已有一例 DB content 为 0、IMA 正文 8,867 字。任何"源站未采到 → 条目为空壳"的推论必须改用 `fetch_media_content` 验证。
- 分页强制 `limit ≤ 50`、`cursor` 必填；每次调用间隔 1.2 秒；`200001` 与 `220021` 重试 3 次。二者均属官方限流（`200001` 频率超限、`220021` 当日额度耗尽），与自定义 `--budget` 无关。
- `--budget 450` 是当日 IMA OpenAPI 逻辑调用次数的自定义上限（UTC 日滚动、跨进程 `daily_base` 累计），`400` 是保护阈值。术语见 `GLOSSARY.md`，禁止用「配额」单独指代。
- `import_urls` 按 URL 去重，同一 URL 重导返回原 `media_id`、不重新抓取；追加参数变体可绕过去重触发首次抓取。
- `move_knowledge` 会改变 `media_id`（前缀与后缀都变）。`classify_moves.jsonl` 记的是归位前旧 ID，不可用于后续 `get_media_info` 查询。
- `get_media_info` 对微信公众号文章（`media_type=6`）只返回 `url_info`，不含正文字段，API 层判不了正文是否已抓取。
- `get_knowledge_list` 不返回 `create_time`。观察窗口的入库时间从 `monitor/state.json` 的 `imported.date` 按标题反查，或取当日 progress 的 `at`。
- 微信无登录态请求文章 URL 会 302 到 `wappoc_appmsgcaptcha`「环境异常」拦截页；该页 JS 把 `document.title` 设为「微信公众平台」，IMA 抓到即为空壳条目。客户端有登录 cookie，不受此限。
- `state.folders` 的键为「一级||二级」完整名（155 个），`state.kbs` 为 7 个一级库名到知识库编号（OpenAPI）的映射。新增脚本一律读原路径主文件。
- `data/wx.lic` 是 **YAML**（`weread_data.accounts[]`，每项含 `vid` / `name` / `cookie`），不是 JSON。直接 `json.load` 会 `JSONDecodeError`；`wr_skey` 从 `cookie` 串内按 `;` 切分提取。

## 人工通道 runbook

| 动作 | 通道 | 说明 |
|---|---|---|
| 物理删除条目 | IMA 客户端 | OpenAPI 未见删除接口；2026-12-10 实测可用，12 条空壳与坏链由此清除 |
| 扫码重登 | 微信读书 / 客户端 | `wr_rt` 吊销后 `renewal` 返回 -2013，只能扫码。**`confirm` 链接服务端约数分钟过期，出码后须即刻扫；拉长轮询窗口无效**（2026-12-12 实测：5min→5min→30min 三轮，仅第 3 轮 31 秒内扫码才成功） |
| 客户端缓存刷新 | IMA 客户端 | 退出库重新进入或重启；归位后旧 `media_id` 失效会显示「当前内容已删除」 |
| 终态失败条目 | 人工确认 | `failed_ids` / `poison_ids` 不自动重试 |

OpenAPI 做不到的事写在这里，不再反复尝试无效路径。客户端删除与 OpenAPI 能力是两条通道，方案设计须分开处理。
