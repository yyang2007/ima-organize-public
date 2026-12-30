# Coding standards

本文件是 `/code-review` 的 Standards 轴在本仓库的权威标准来源。每条规则给出做法和理由，code review 按文件与 hunk 引用本文件。

## 汇总器必须有 RED 故障注入测试

任何把多个子检查结果汇总成一个 PASS/FAIL 结论的代码（例如 `scripts/tools/check_all.py`、`scripts/tools/_check_common.py` 的 `run_step`/`emit`），必须自带一组故障注入自检，且自检在正常状态下为绿、在故障注入下为红。

必须覆盖四类故障：

- 空集合。检查目标为空时拒绝，不得判为通过。
- 计数丢失。子进程输出 WARN=596 时，汇总层必须如实反映，不得归零。
- SKIP 判绿。核心项处于 SKIP 或 UNVERIFIED 时必须判失败，不得判为通过。
- 子进程 exit=0 但输出含 FAIL 标记时必须判失败。

理由：spec #20 的 code review 抓到四起假绿，全部拖到最终双轴审查才发现。汇总器是最容易静默吞掉失败的组件，因此它必须有可独立运行的 RED 自检入口（`check_all.py --self-test`），使机械错误变成确定性检查。来源：retro #1，本仓库 code review Standards 轴 #4。

## 共享 helper 优先于跨脚本复制

同一逻辑形状出现在两个及以上脚本时，抽出共享 helper，调用方不再各自复制。修改共享行为时只改 helper 一处。

理由：`check_all.py` 与 `check_chain.py` 曾各自实现 `resolve`/`emit`/`run_step`，被 code review 标为 Duplicated Code。已抽入 `_check_common.py`，本规则防止复发。来源：retro #3，本仓库 code review Standards 轴 smell baseline（Duplicated Code）。

## 只读检查不得写业务状态

标记只读的检查入口不得写业务状态、不得调用 IMA API、不得执行外发。子进程环境须移除 `IMA_*` 变量并禁用字节码写入。

理由：spec #20 的 ticket #24/#27 把这条列为验收标准与 out of scope。来源：`docs/adr/0005-measurement-integrity.md`、ticket #24/#27 正文。

## 事实类断言须标注来源

数字、版本、规则条数、决策数量的断言必须指向权威源（例如 `scripts/monitor/classify_rules.json`、带 issue URL 的决策清单），不得依赖手写快照互比或人工记忆。

理由：spec #20 的 code review 抓到决策核对是两份手写快照互比，无法发现改名或编号漂移。来源：retro #1、`docs/adr/0005-measurement-integrity.md`。
