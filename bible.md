# bible

每会话开始读本文件；每做完一个决定更新 `decisions` 与 `taste`。

## goal

以微信读书订阅里动态出现的公众号为源头，新增号做历史回填，老号做日常增量，统一导入 IMA 未分类库后按主题归位到专项分类，保证数据完整、不重复、不漏导。公众号数量不设上限，随订阅增长自动扩展。范围不含其他平台或本地文档。

来源：用户 2026-12-30 重述项目目标；`outputs/weread_baseline/2026-12-17-full/weread_baseline.jsonl`（基线 31 个号）；`_automation_runs/2026-12-26_new_accounts_continuation/finalize_status.json`（`new_accounts` 58 → 62，BOOKS 89 → 93）。

## core

新号发现与两段导入（历史回填、日常增量）全自动且可审计：台账 `unaccounted=0`，异常立即停写并通知，凭据过期立即通知手动更新。删除不自动，每月人工集中删一次。

发现口径：以微信读书 shelf/books 订阅快照 diff 为准，新的 `account_id` 登记为新号，先做一次性历史回填，再并入日常增量。沿用只读 shelf 前置探测 `scripts/tools/weread_probe_guard.py:probe_shelf_first` 与排除表 `config/weread_new_account_exclude.json`。

来源：用户 2026-12-30 确认；`AGENTS.md`「规则与强制手段」；`MEMORY.md`「自动化边界」「异常」「写入链改造」。

## references

尚未给定具体视觉参考图（截图、链接、图片）。当前视觉基准按周一 HTML 看板四块内容定义，来源 `MEMORY.md`「看板内容四块」。

贴入参考后作为 `match-reference` 的基准，先对齐再动手。

## style

推断，基于看板四块与项目既有报告风格，等具体视觉参考到位后替换。

四块分区：关键数字总览、规则匹配质量、待我处理清单、异常与运行状态。信息密度以能一眼定位待办和异常为准，统计口径为上周一 00:00 至周日 24:00。来源：`MEMORY.md`「节奏」「看板内容四块」。

## platform

本机 Windows 加 WorkBuddy 定时任务，电脑每天开着；不接云端。平台已定，无需额外推荐。

来源：`MEMORY.md`「长期运行需求」「运行环境」。

## taste

喜欢（推断，待确认）：

- 每条结论都能被独立验证。台账闭合、对账数字对得上、红线由守卫自动拦住，交付后不用再回头盯人。来源：`MEMORY.md`「实网验收」、`AGENTS.md`「规则与强制手段」。

讨厌（推断，待确认）：

- 长时间空转、反复问本来自己能查到的事、拿空结果或全 SKIP 报完成。来源：`.workbuddy\memory\2026-12-29.md`、`AGENTS.md`「防空转负向断言」。
- 公众号集合是动态源，禁止写死数量或固定名单。来源：用户 2026-12-30 纠正。

## decisions

- 2026-12-30：凭据与限流处置。固定入口 `weread_credentials.py refresh` 恢复 shelf 与双源一致；按 `weread_response.py` 唯一码表修复 `weread_bounded_slice.py`，让 `-2012/-2041/-2957` 与空返回走限流分流，仅「登录超时」走凭据刷新，避免限流误触发 cover 刷新与暂停。用户选择刷新凭据后显式解除 pause、不在限流期立即试跑，交由 08:30 定时任务执行。依据用户回复「先按你说的走，用 probe 更新凭据再人工确认写入」及后续选项确认。
- 2026-12-30：P0 接线完成。3 个自动化转 ACTIVE：日任务 `f3bd8d15` 走 `daily_run.py` 单入口（有界切片，每天 08:30）、周一看板与有界全量对账 `53a5ef3a`（09:00）、每月待删清单提醒 `a6dbcc68`（每月 1 日 10:00）。新号写入闸门由 `scripts/monitor/config.json` 的 `weread_new_accounts.stage0_write_enabled=true` 打开；凭据过期触发 `config/pause.json` fail-closed，2026-12-30 实跑已置 paused=true（resume_token `b384bfd2902e934e`），待人工更新凭据后显式恢复。依据用户「先做 P0 两项，接线后告诉我看结果」。

- 2026-12-30：动态源与专项分类口径。公众号以微信读书 shelf 订阅快照 diff 动态发现；K12 教育、土豆姐、Claude、Codex、量化分析复用现有 7 个目标库的专用二级夹，走「专题优先专项」既有模式，不新建一级库；完整性与去重沿用 og:url 三元组、写入网关台账与每周全量对账。依据用户回复「可以，按这段改 bible.md 并落盘」。

- 2026-12-30：确认 6 项 setup 答案并写入本文件。依据用户回复「可以，就按这套写进 bible.md」。
- 2026-12-30：优先级约定。40 条工作法管交互与交付方式，工程红线以 `AGENTS.md`「规则与强制手段」和 `check_all.py` 为准；`prototypes`、`fast loop`、`tweak-panel` 等探索型产出不得碰真实 IMA 数据。来源用户对建议的确认。
- 2026-12-30：安装 xQc / Thariq / Lauren Tan 40 条工作法到本项目，`AGENTS.md` 新增「How we work」，创建 6 个项目级技能。
- 模型切换测试任务（tip 35）：用一个固定的小任务做基准，例如「按 `references` 中的一张图做一个单页并对齐差异清单」，换模型时重跑同一任务，对比结果差异并记录在这里。

## glossary

| 用户说法 | 专业术语 | 一句话解释 |
|---|---|---|
| 新增号补历史、老号每天跟 | 变更数据捕获与回填（Change data capture / Backfill） | 识别源侧订阅集合的变化并交付增量，历史缺口另走一次性初始装载，两者分阶段执行、共用同一写入门禁。来源 `GLOSSARY.md:179-180` |
| 专项分类优先 | 专题优先专项 | 命中专题别名且不含排除词时优先进专题目标夹，同优先级保序。来源 `data/gold/spec28_topic_preregistration.md:53` |
| 待填写 | | 描述模糊时先给一行术语，再补进本表，并指出用户还缺哪个问题没问 |
- 2026-12-30：spec #50《微信读书接口限流根治》两处待确认项定稿。articles 限额采用先验初值 2s / 120 页/时 / 600 页/日 / 6h 冷却（上线首周按 quota_state hits 校准）；回填子进程被配额闸拒绝即输出 QUOTA_DENIED 并退出，不在同次运行内等冷却或重试；页偏移持久化列为可选改进。依据用户回复「可以，按你说的两处更新 spec #50」与回放脚本 `_automation_runs/2026-12-30/replay_quota_policy.py`。
