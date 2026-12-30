# Ticket #24：建立统一离线检查与 Linux CI — 证据

日期：2026-12-14。关联：[spec #20](https://github.com/yyang2007/ima-organize/issues/20)、[ticket #24](https://github.com/yyang2007/ima-organize/issues/24)、[决策 #17](https://github.com/yyang2007/ima-organize/issues/17)、[决策 #19](https://github.com/yyang2007/ima-organize/issues/19)。

## 结论

已建立单一离线门禁入口 `scripts/tools/check_all.py`（配置 `config/check_all.json`），用退出码判定结果；并新增 GitHub-hosted Linux 离线工作流 `.github/workflows/offline-check.yml`。在线门只保留配置说明与人工审批边界，未启用、未上线、未调用 IMA API、未上传凭据、未执行外发。

## 统一入口与复用关系

`python scripts/tools/check_all.py` 从仓库任意工作目录执行，默认读取 `config/check_all.json`。顺序与职责如下：

| 类别 | 执行内容 | 是否复用已有判定逻辑 |
|---|---|---|
| `SYNTAX` | 对配置列出的文件调用 `compile()`（不写 `.pyc`，不生成 `__pycache__`） | 新增最小语法门，不复制其他脚本逻辑 |
| `IMPORT` | 隔离 Python 子进程导入配置列出的检查模块；`PYTHONDONTWRITEBYTECODE=1` | 新增最小导入门，模块内既有自检保持唯一事实源 |
| `CHECK_CHAIN` | 调用 `scripts/tools/check_chain.py --config config/check_chain.json` | 复用 #23 的可移植检查链：PORTABILITY、必需夹具、`rule_router.py` 自检、`verify_pipeline.py --offline --self-test`、`verify_pipeline.py --offline`、`gold_eval.py` |
| `FILE_GUARD` | 调用 `scripts/tools/file_guard.py --check-head --repo <root>` | 复用 #21 文件守卫与 `config/file_guard.json`；不重新实现大小阈值、denylist 或缓存判定 |
| `DOC_CONSISTENCY` | 按 `config/check_all.json` 的声明式 `docs.checks` 核对文档中必须存在的事实字符串 | 新增最小声明式文档门；规则版本、条数与字段漂移的完整核对由 #27 扩展 |

退出码：`0`=全部通过；`1`=任一检查失败；`2`=配置或输入错误（例如配置损坏、目标列表为空、文件守卫输入错误）。与 #23 的 `check_chain.py` 退出码语义保持一致。

## 安全边界与只读性

- 统一检查不调用 IMA API、不执行外发；所有子进程环境会移除 `IMA_*` 变量，并设置 `PYTHONDONTWRITEBYTECODE=1`。
- 语法检查使用 `compile()` 而非 `py_compile`，不会向仓库写入字节码或缓存目录。
- 只调用仓库内只读脚本：`check_chain.py`、`file_guard.py`、`rule_router.py`、`verify_pipeline.py --offline`、`gold_eval.py`。
- 不写业务状态；单元测试 `test_check_does_not_change_working_tree` 断言执行前后 `git status --short` 完全一致。
- 新增失败类别仅为票面要求的语法、导入、文档一致性与统一门汇总；没有修改规则路由业务逻辑或新增业务 WARN。文件守卫对 HEAD 历史欠账仍按其既有规则输出 `WARN`，原因明确为“历史欠账（HEAD 已跟踪，非新增）”。

## Linux CI 与在线门边界

- `.github/workflows/offline-check.yml`：触发 `push`（`integration/**`、`ticket/**`、`acceptance/**`）、`pull_request`、`workflow_dispatch`；`runs-on: ubuntu-latest`；`permissions: contents: read`；checkout 使用 `persist-credentials: false`。工作流不引用任何 secrets，不包含在线参数，不调用 self-hosted runner。
- 2026-12-26（retro #1 补强）：新增 `unit-tests` job，安装测试依赖 `requests` 与 `pyyaml` 后运行 `python -m unittest discover -s scripts/tests -p "test_*.py"`，使 `scripts/tests/` 下的守卫测试（如 `test_weread_auth.py`、`test_check_ticket_body.py`）在 CI 自动执行；原有 `offline` job 仍只运行 `python scripts/tools/check_all.py`。
- 不可信 PR 只得到只读令牌；无法访问在线凭据，因为离线工作流没有凭据引用，也不会调度到在线 Windows runner。
- 在线门**未启用**：没有在线 workflow 文件，未配置 environment、runner group 或真实凭据。配置示例、分支限制（`integration/env-governance-spec20`）、手动/定时触发边界与待人工确认项见 `docs/evidence/ticket24-online-gate-plan.md`。本票未执行任何在线触发或 API 调用。

## TDD RED → GREEN

| 阶段 | 命令 | 结果 |
|---|---|---|
| 初始 RED | `python -m unittest scripts.tests.test_check_all -v` | 1 test，失败：`check_all.py` 尚不存在；输出见 `ticket24-red-tracer-output.txt` |
| Workflow 契约 RED | 同上（扩展到 9 tests） | 7 passed，2 failed：离线工作流与在线门文档尚不存在；输出见 `ticket24-red-workflow-output.txt` |
| 空配置 fail-closed RED | 单测 `test_empty_check_targets_fail_closed_as_config_error` | 实际返回 `exit=0`，测试断言失败；输出见 `ticket24-red-empty-config-output.txt` |
| 最终 GREEN | `python -m unittest scripts.tests.test_check_all -v` | 10 tests OK，见 `ticket24-test-output.txt` |

负向故障注入实际输出见 `ticket24-negative-output.txt`：语法破坏 → `SYNTAX_FAIL` + 文件与行列；导入破坏 → `IMPORT_FAIL` + 模块与异常；文件守卫超限声明 → `SIZE_LIMIT`；文档事实漂移 → `DOC_CONSISTENCY_FAIL` + 缺失字符串；空目标与坏配置 → `CONFIG_ERROR` exit 2。

## 干净克隆验证

- 成功样例：在合并集成分支后的提交 `6a75d10` 上执行 `git clone --local --no-hardlinks --branch ticket/24 <t24-worktree> <clean-clone-dir>`，随后在无关工作目录执行 `python <clean-clone-dir>/scripts/tools/check_all.py`，退出 0；在克隆内运行 `python -m unittest scripts.tests.test_check_all -v`，10 tests OK，退出 0；两次执行后 `git status --short --untracked-files=all` 均为空。完整命令、clone SHA、实际输出与退出码见 `ticket24-clean-clone-output.txt`。
- 失败样例：见 `ticket24-negative-output.txt` 中语法、导入、文件守卫、文档漂移与配置错误的退出码 1/2 输出；这些用例均在临时目录注入故障，不修改仓库已跟踪文件。

## 验收项对照

| #24 验收项 | 实现与证据 |
|---|---|
| 干净克隆执行一个统一命令完成全部离线检查，退出码可作门禁 | `python scripts/tools/check_all.py`；`ticket24-clean-clone-output.txt` 退出 0；退出码 0/1/2 约定 |
| 语法破坏和导入破坏分别失败并输出可定位失败类别 | `SYNTAX`、`IMPORT` 独立类别；单测 2 项 + `ticket24-negative-output.txt` 实际输出 |
| 复用现有 rule router、pipeline 自检与离线守卫，不重复实现判定逻辑 | `CHECK_CHAIN` 调用 #23 `check_chain.py`；`FILE_GUARD` 调用 #21 `file_guard.py`；未改 `rule_router.py`、`verify_pipeline.py` 判定逻辑 |
| 统一检查不写业务状态、不调用 IMA API、不执行外发 | 环境移除 `IMA_*`、禁用字节码、只读子进程；`test_check_does_not_change_working_tree`；未执行在线命令 |
| 标准 Linux runner 自动执行离线检查，不可信 PR 不能访问在线凭据 | `.github/workflows/offline-check.yml` 仅 Ubuntu、只读权限、无 secrets；workflow 契约测试通过 |
| 在线门仅保留手动或定时触发证据，限定受保护分支和专用 Windows runner | `docs/evidence/ticket24-online-gate-plan.md` 记录未启用配置示例、`workflow_dispatch`/`schedule`、`integration/env-governance-spec20`、`[self-hosted, windows, ima-online]`、审批清单；无在线 workflow 文件 |
| clean clone 成功与失败样例、注入故障负向测试、回滚步骤、实际输出 | 本文件、`ticket24-clean-clone-output.txt`、`ticket24-negative-output.txt`、`ticket24-test-output.txt` 及 RED 输出文件 |
| 文件守卫之外不新增 FAIL，新增 WARN 必须说明原因 | 新增 FAIL 仅为票面要求的语法/导入/文档/汇总门禁及复用守卫失败；未新增业务 WARN；守卫历史欠账 WARN 保留原因文本 |

## 回滚步骤

1. 本票改动均已提交且未推送；如需整体回滚，在集成分支或合并后的分支使用新的 `git revert` 提交回滚本票提交及其证据提交，不重写 Git 历史。
2. 回滚将移除 `scripts/tools/check_all.py`、`config/check_all.json`、`.github/workflows/offline-check.yml`、`scripts/tests/test_check_all.py`、相关证据和配置中的文档条目；不会删除或修改任何业务状态、真实凭据、本地文件或归档副本。
3. 仅需停用 Linux 离线门时，回滚 `.github/workflows/offline-check.yml` 对应提交即可；既有 `check_chain.py`、`file_guard.py`、`rule_router.py` 与 `verify_pipeline.py` 仍可独立使用。
4. 不要使用 `git checkout .`、`git clean`、`git rm`、`git stash` 或批量暂存来执行回滚；本票也未执行任何推送、上线 CI、在线触发或外发动作。

## 待人工确认

- [ ] 是否批准将 `.github/workflows/offline-check.yml` 推送到远程并由 GitHub-hosted Linux runner 首次真实运行；本票未 push、未触发 CI。
- [ ] 是否批准在线门模板、`environment: ima-online` 审查人、专用 runner group 与受保护分支设置；本票未创建、未启用。
- [ ] 在线门启用前确认专用最小权限凭据来源、配额预算、telemetry/API 日报核对责任人与 runner 维护人。
- [ ] #27 扩展文档一致性检查时，基于 `config/check_all.json` 的声明式 `docs.checks` 增加规则版本、条数与字段名的权威核对。
