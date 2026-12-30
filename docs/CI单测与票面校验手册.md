# CI 单测与票面校验手册

- 适用：需要在 GitHub Actions 上跑 `scripts/tests/` 单测，或新建/修改 `ready-for-agent` ticket 时复用
- 一句话结论：把「规则与强制手段」从 `AGENTS.md` 文本落成可执行的模板 + 校验器 + CI job，避免同类问题再次只靠人工记忆。

## 1. 改动清单（2026-12-26）

| 改动 | 位置 | 作用 |
|---|---|---|
| CI 单测 job | `.github/workflows/offline-check.yml` | 新增 `unit-tests`：`setup-python 3.13` → `pip install requests pyyaml` → `python -m unittest discover -s scripts/tests -p "test_*.py"`，`timeout-minutes: 30` |
| CI 触发范围 | 同上 | push 分支改为 `integration/**`、`ticket/**`、`acceptance/**`；原有 `offline` job 仍只跑 `check_all.py` |
| 工作流契约测试 | `scripts/tests/test_check_all.py::TestWorkflowContract` | 断言 `unit-tests`、`unittest discover`、`scripts/tests`、`requests`、`pyyaml`、`acceptance/**`、`integration/**` 存在 |
| Issue 模板 | `.github/ISSUE_TEMPLATE/ticket.md`、`spec.md` | 固定必备小节：`What to build` / `强制手段与单一 owner` / `Acceptance criteria` / `Blocked by`，并写入防空转断言与授权边界 |
| 票面校验器 | `scripts/tools/check_ticket_body.py` | 校验模板必备项；退出码 0 通过 / 1 有缺失或禁用措辞 / 2 输入错误 |
| 校验器测试 | `scripts/tests/test_check_ticket_body.py` | 模板通过、历史 #47 票面判红、标题分母判红、CLI 退出码 |
| 文档与规则表 | `docs/agents/issue-tracker.md`、`AGENTS.md` | 写明发布前用法；规则表该行由「判断类，无自动检查」改为指向模板 + 校验器 |

对应提交（`acceptance/online-verification`）：`2bb2c14`（CI）、`b0257f7`（模板与校验器）、`b6dc67f`（POSIX 进程组修复）。

## 2. 票面校验器的判定项

`python scripts/tools/check_ticket_body.py --body-file body.md --title "[TICKET N] ..."`（`--kind spec` 校验父规格）：

- `MISSING_SECTION`：缺必备小节（含 `## 强制手段与单一 owner`）
- `MISSING_GUARD`：未出现任一守卫文件（`check_all.py`、`check_write_bypass.py`、`file_guard.py`、`check_hardcoded_kb.py`、`weread_auth.py`）
- `MISSING_OWNER`：未写唯一 owner / 唯一入口
- `MISSING_EMPTY_GREEN`：未写空集合 / 全 SKIP / `UNVERIFIED` / 分母不可得等防空转条件
- `MISSING_AUTH_BOUNDARY`：未同时写「认领」与「授权」
- `BANNED_PHRASE`：命中 `可立即开始`、`无须逐号确认`
- `TITLE_HARDCODED_DENOM`：标题出现 `54 新号` 这类硬编码账号数

## 3. 踩过的坑与修法（复用重点）

1. **CI 首跑唯一失败：POSIX 下超时只杀直接子进程。** `test_online_acceptance.py::test_run_timeout_kills_process_tree` 报 `grandchild still alive after timeout`。修 `scripts/tools/online_acceptance.py::_run`：POSIX 用 `Popen(start_new_session=True)`，超时 `os.killpg(proc.pid, signal.SIGKILL)`；Windows 保持 `taskkill /T /F /PID`。本地复验：`python -m unittest scripts.tests.test_online_acceptance` 10 tests OK、`online_acceptance.py --self-test` 12 checks PASS。
2. **CI 单测需要依赖 `requests` 与 `pyyaml`。** 仓库无 `requirements.txt`，workflow 里显式 `pip install`，否则 `test_weread_auth` 等报 `ModuleNotFoundError`。
3. **push 触发分支要覆盖实际工作分支。** 原触发只有 `integration/env-governance-spec20`、`ticket/**`，`acceptance/**` 上的提交不会自动跑 CI；已扩为 `integration/**`、`ticket/**`、`acceptance/**`。
4. **改 workflow 必须同步契约测试。** `test_check_all.py::TestWorkflowContract` 锁住了工作流必备 token 与禁止项（`secrets.`、`self-hosted`、`--online` 等），新增 job 时一起更新断言，否则单测会红。
5. **新增 `scripts/tools/` 模块要同时进 `config/check_all.json`。** 把 `check_ticket_body.py` 加进 `syntax.files`、`imports.modules`，测试文件加进 `syntax.files`，否则新模块绕过语法/导入检查。
6. **本地不要用 venv Python 跑全量单测做计时。** 本机会被沙箱 safe-delete 拦截（`state lock timeout`）并残留 `tmp*` 目录，看起来像「测试超慢」；以 GitHub Linux runner 的结果为准（本次 `417 tests / 63s`）。
7. **历史票面 #46–#49 早于模板**，已按手工复盘修过文字，但未按新模板重排；新票一律从模板出发并先跑校验器。

## 4. 复用步骤

1. 改完代码 push 到 `acceptance/**` 或 `ticket/**` 分支，GitHub 自动跑 `Offline checks`。
2. 看结果：`bash scripts/tools/gh.sh run list --limit 3`；等待：`bash scripts/tools/gh.sh run watch <run-id> --exit-status`。
3. 新建票：复制 `.github/ISSUE_TEMPLATE/ticket.md` 或 `spec.md` 填内容 → `python scripts/tools/check_ticket_body.py --body-file body.md --title "..."` 返回 `TICKET_BODY_OK` → 再 `gh issue create` / `gh issue edit`。
4. 改完门禁相关文件后本地复验：`python scripts/tools/check_all.py`（FAIL=0）与受影响模块的 `python -m unittest scripts.tests.<module>`。
