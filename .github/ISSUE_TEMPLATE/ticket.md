---
name: Ticket
about: 竖切实现票，含强制手段、防空转断言与授权边界
title: "[TICKET N] "
labels: ready-for-agent
---

Part of #<parent>

## What to build

<这张票端到端交付什么；交付物是固化的能力与代码，不是手工再跑一次实证。>

## 强制手段与单一 owner

- 唯一 owner / 唯一入口：`scripts/tools/<owner>.py`（不得另起第二套实现）
- 守卫：`scripts/tools/check_all.py`（含 `--self-test`）、`scripts/tools/check_write_bypass.py`、`scripts/tools/file_guard.py`、`scripts/tools/check_hardcoded_kb.py`
- 一次性脚本落点：`_automation_runs/<日期>/` 或 `scripts/tools/_scratch/`

## Acceptance criteria

- [ ] <可独立验证的交付断言>
- [ ] 防空转断言：有效分母 > 0 且实际处理 ≥ 1 篇才判通过；空集合、全 SKIP、`UNVERIFIED` 不判绿；分母不可得单列且不计入完成率，不反推总数。
- [ ] 复用既有门禁，不另造校验器。
- [ ] 授权边界：`ready-for-agent` 仅表示可认领；认领或确认本票不等于授权写代码、执行生产链路或改 ACTIVE。

## Blocked by

- <只写编号：#N；不复制标题>
