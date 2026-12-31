# 本机运行约定（Windows / Git Bash / 后台任务）

1. **跨 Bash/Python 传临时文件路径**：Git Bash 的 `/tmp` 是 `%TEMP%`（`C://Users//<user>//AppData//Local//Temp`），Windows Python 的 `open('/tmp/x')` 却落到当前盘根 `D://tmp//x`（或 `C://tmp//x`）。不要写 `/tmp/...` 字面量：用 `python scripts/tools/tmp_path.py <name>` 取两边一致的绝对路径，或直接放仓库内相对目录（如 `_automation_runs/<日期>/`）。`scripts/tools/check_all.py` 的 `TMP_LITERALS` 守卫禁止 `scripts/**/*.py` 出现 `/tmp` 字面量。本机已把 `C://tmp`、`D://tmp` 建成指向 `%TEMP%` 的目录联接（2026-12-26），Bash 与 Python 从 C/D 盘访问 `/tmp` 已落到同一目录；守卫继续保留，换机器或换盘仍会拦住字面量写法。
2. **不要从 Python `subprocess` 再调用 `bash`**：本机沙箱会拦截（`PROGRAM BLOCKED BY SECURITY POLICY - wsl.exe`）。直接用终端工具/管道执行。
3. **后台任务只读增量进度**：脚本把进度写成一行 JSONL / checkpoint 文件（已有 `--progress-file` 之类参数），读时取最后一行；不要反复整段拉 `TaskOutput` 快照，读大笔记用 grep / offset+limit。
4. **本地单测只跑受影响模块**：全量 `python -m unittest discover -s scripts/tests` 在 Windows 本机会被 sandbox safe-delete 拦截（`state lock timeout`）并残留 `tmp*` 目录，且明显慢于 Linux；完整结果以 CI `Unit tests (Ubuntu)` 为准。
5. **查流水线状态用只读命令**：`python scripts/tools/pipeline_status.py --run-root <repo_root>`，一次输出 state.imported_count、url_ledger 会计（identified/ok/fail/unaccounted）、pending 数、inventory 行数与最近 run，不写文件。
6. **根工作区实时验收**：夹具 state 不参与 I5 台账顺序校验（`WARN SKIPPED`）；需要按真实 state 判定时显式传 `python scripts/tools/check_all.py --state data/monitor/state.json --reorg data/reorganize/.ima_reorg.state.json`。
7. **查后台运行态走统一只读入口**：`python scripts/tools/run_status.py`（加 `--json` 输出结构化），一次给出冷却剩余、等待器心跳、限流窗口、manifest、进程与流水线计数，不写任何文件。查进程避免从 Bash 调 `powershell`（安全策略拦截）与 PowerShell `Get-CimInstance`（沙箱解析易超时/CLIXML）；需要单查进程时用 `psutil` 一行 Python。
8. **本机解释器固定**：PATH 上的 `python` 缺 `psutil`，长跑、等待器、单测统一用 `"D:/Program Files/Python311/python.exe"`；CI 是 Python 3.13 + `requests`/`pyyaml`，差异以 CI 为准。
9. **慢速离线集成测试用分组入口**：`python scripts/tools/run_tests.py slow`（或 `guards` / `spec46` / `all`），Windows 上禁止全量 `unittest discover`（会被 safe-delete 拦截并残留 `tmp*` 目录）。实测耗时：`test_daily_run_default_chain` ≈115s、`test_daily_run` ≈404s、`test_write_gateway` ≈84s；直接调 unittest 时前台 timeout 给 600000ms 或直接放后台，避免误判卡死。
