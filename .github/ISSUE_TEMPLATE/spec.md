---
name: Spec
about: 父规格，记录已敲定口径、强制手段、实证基线与拆分
title: "[SPEC] "
labels: ready-for-agent
---

## 背景

<为什么做、当前问题是什么。>

## 已敲定口径

- <逐条列出用户确认的决策；运行态口径与授权边界分开写。>

## 强制手段与单一 owner

- 唯一 owner / 唯一入口：`scripts/tools/<owner>.py`
- 守卫：`scripts/tools/check_all.py`（含 `--self-test`）、`scripts/tools/check_write_bypass.py`、`scripts/tools/file_guard.py`、`scripts/tools/check_hardcoded_kb.py`
- 一次性脚本落点：`_automation_runs/<日期>/` 或 `scripts/tools/_scratch/`

## 防空转 / 负向门禁

任何 `unaccounted=0`、`检查链无 FAIL` 不得单独作为通过依据：必须同时满足有效分母 > 0、非零实际处理，`UNVERIFIED` / 全 SKIP 不判绿；分母不可得账号单列且不计入完成率，不反推总数。

## 实证基线（YYYY-MM-DD）

<实测数据、耗时、命中与未命中；标明哪些步骤已产生真实写入。>

## 拆分

1. <子票标题>
2. <子票标题>（依赖 1）
3. <子票标题>（依赖 2）

## 授权边界

`ready-for-agent` 仅表示可认领；确认本规格或「全部 yes」不等于授权认领、写代码或执行生产链路，只有明确「开始实现 / 执行 #N」才进入实现流程。
