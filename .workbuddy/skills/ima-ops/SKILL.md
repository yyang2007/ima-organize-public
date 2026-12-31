---
name: ima-ops
description: "IMA 知识库整理项目（<repo_root>）的运维与验收约定：线上验收门槛、外部接口 silent-success 测试、固定 CLI 运维入口、长跑批处理监控与自动修复、通用技能只读边界。用于该项目的 ticket 实现与验收、批量补入、凭据/台账修复和后台监控。"
---

# IMA 运维与验收约定

适用仓库：`<repo_root>`（`yyang2007/ima-organize-public`）。本技能只记录项目约定；`~/.workbuddy/skills` 下的通用插件技能保持原样，不要直接把项目经验写进去。

## 1. Ticket 与线上验收门槛

- 确认票/规格不等于授权执行或写代码；`ready-for-agent` 仅表示可认领，只有明确「开始实现 / 执行 #N」才进入实现流程。
- 若 spec/ticket 要求线上验收、人工授权或 `network_confirmed=true`：离线检查全绿后不要关闭 ticket/spec。
- 在 issue 评论集成 branch tip、验证退出码、`network_confirmed=false` 与需用户授权的线上步骤，保持 OPEN 直到真实验收通过；最终报告明确列出待授权项。
- 操作者已明确范围与交付口径后执行到位，不再重复询问确认；长跑所需检查点、状态与脚本先落盘为文件再启动，检查点固定写 `runner_checkpoint.json` + `checkpoints/`。

## 2. 外部依赖测试（RED 证据）

- 包装外部 CLI/API 的代码，回归测试必须包含 silent-success 用例：子进程返回码 0、哨兵行正常，但解析条数为 0 或 payload 为空，断言必须判失败或可重试，不能只覆盖异常分支。
- 微信读书接口在风控/配额下可能静默返回空列表或错误码：`-2012`、`-2041`、`-2957` 视为 auth-like 可重试；空回填（如 `DONE seen=0`）不得记为 `backfill_done=True`，也不得据此把账号标为已完成或无候选阻塞。
- 解析真实凭据/数据文件的代码，测试要覆盖实际扩展名与格式变体（例如 `wx.lic` 内容为 YAML 但后缀是 `.lic`），不要只用绕过真实入口的夹具。

## 3. 反复内联的运维流程：唯一 CLI 入口

同一组命令在对话、临时脚本或不同跑批里被内联重写两次以上时，做成唯一可运行的 CLI 入口，规则表、排查手册和监控说明只指向它：

- 放在 `scripts/tools/<name>.py` 等固定位置，名称说明用途；同步登记 `config/check_all.json` 的语法/导入/模块清单。
- 路径、凭据位置全部参数注入，不写死库 ID、主机名、日期；缺必备参数时失败关闭，不猜生产默认值。
- 默认安全：查询类默认只读；写入类默认展示计划，显式 `--apply` / `repair` 才落盘；写前自动备份台账/凭据并输出备份路径。
- 幂等、只增不删、失败可续跑；证据不足时明确报 `needs_review` 并以非 0 退出，不擅自改业务数据。
- 不打印凭据、token、skey 明文；提供 `--json` 与简短摘要（状态、动作、计数或会计前后对比、备份与日志路径）。
- 每次调用追加审计记录；被监控或定时任务调用时约定稳定退出码（0 成功或无需动作，1 需人工处理，2 异常），日志写明确状态。
- 测试先 RED 后 GREEN：正常路径、幂等重跑、缺参数/输入损坏失败关闭、写前备份、证据不足人工分支、外部命令返回码 0 但结果为空判失败。
- 现有固定入口：凭据探测/续期为 `scripts/tools/weread_credentials.py`（`probe` / `refresh`）；未闭合 intent 修复为 `scripts/tools/ledger_repair.py`（`scan` / `repair`），长跑运行目录内的 `auto_repair.py` 是它的自动调用包装。

## 4. 长跑批处理与监控

- 启动前把检查点、状态、脚本落盘到固定路径（`runner_checkpoint.json` 与 `checkpoints/`）；支持中断续跑。
- 逐号失败/阻塞状态增量写盘，不要等整批结束才写 `blocked`，否则监控看到的状态会滞后数小时。
- 监控阈值必须大于心跳或探测周期（例如 supervisor 每 10 分钟写 `WAIT` 时，idle 阈值取 25 分钟）；台账在途写入（只有 intent 没有终态行）给宽限，不按单次快照判失败。
- 自动修复要识别在途写进程：`op_id` 形如 `op-<ts>-<pid>-<seq>-<rand>`，PID 仍存活时不要抢写终态行；写前备份、只追加不删旧行、每次调用写审计日志。
- `--assume-not-imported` 这类强制关闭开关只能让账目闭合，不能证明文章未入库；若进程死在 IMA 导入成功之后、state 写入之前，重试可能重复导入。默认开启必须在文档写明残余风险，必要时先做 IMA 只读确认。
- 监控异常退出后要修复根因再重启监控；全量跑完后产出三份对账清单、例外清单、验收报告与最终台账/state 快照。
- 微信读书恢复：`/web/shelf/sync` 正常但 `/web/mp/articles` 返回 `-2041`、`/web/mp/content` 返回 `-2957` 属于风控/配额，不要当登录失效反复刷新；由 supervisor 每 10 分钟探测恢复后自动续跑，只有 shelf 失效或拿到新 skey 时才做双源续期。
- 任何探测都先走 `scripts/tools/weread_probe_guard.py:probe_shelf_first`（只读 shelf 判 skey，再最多发 1 次目标接口）；`check_all.py` 的 `SHELF_FIRST_PROBE` 会阻止绕过，不得在脚本里复制第二份 shelf 前置。
- 长驻等待/运行进程用 `scripts/tools/longrun_code_guard.py` 每轮比对 watched 脚本指纹，代码变更即自动重载；禁止让持有旧代码的进程继续探测或写冷却。
- `quota_state.json` 的读改写与原子写统一经 `weread_quota_guard.py:state_lock` 跨进程互斥；并发探测不得直接 `atomic_write_json`，以免 Windows `os.replace` 撞锁或丢计数。
- 响应码表、分类与冷却决策只在 `scripts/tools/weread_response.py`（`classify` → 闭集 outcome，`policy` → cooldown/refresh/backoff）；配额状态按 scope（content 8h / articles 6h）共用 `quota_state.json` 一把锁，articles 窗口探测走 `weread_probe_guard.probe_articles_guarded`，清冷却只走 `QuotaGuard.clear_cooldown`；禁止各脚本自行扫描响应文本或内联改写状态字段。
- 历史记录与重复行只增不删：清理数据行必须先获操作者明确授权；未授权不得删除 db、台账或 IMA 行。

## 5. 通用技能只读边界

- `~/.workbuddy/skills` 下的插件技能是符号链接到共享 marketplace 源文件的已写好技能，除非用户明确要求并确认回滚，不得直接编辑。
- 项目经验写本项目技能（`.workbuddy/skills/ima-ops/SKILL.md`）或 `docs/agents/`、`AGENTS.md`；确需回馈通用原则时另走上游 PR/issue，不直接改本机插件源文件。
- 若已误改通用技能，先用编辑前快照比对差异，确认只含本次新增后再恢复，不能用更早的备份覆盖已有定制。
