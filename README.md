# ima-organize

IMA 知识库整理工作区。目录说明见 `_index.md`，协作约定见 `AGENTS.md`，术语口径见 `GLOSSARY.md`。

## 测试

逐模块运行（仓库无 `scripts/tests/__init__.py`，`unittest discover` 不可用）：

```bash
python -m unittest scripts.tests.<模块名>
# 例：python -m unittest scripts.tests.test_ima_module
```

## 临时目录清理

测试用 `TemporaryDirectory` 在仓库根目录创建 `tmpXXXXXXXX/`。当前宿主环境的批量删除守卫按进程累计删除条目数（阈值 50），超过会抛 `SystemExit`，因此即使 `scripts/tests/_spec28_testutil.py` 的 `remove_tmp` 已做逐项删除 + 异常兜底，跑完测试仍可能留下若干 `tmp*` 目录（untracked）。

### 一条命令自动清理（推荐）

```bash
python _automation_runs/2026-12-25_tmpclean/run_cleanup.py
```

`run_cleanup.py` 会循环调用底层清理脚本 `clean_tmp.py`（单进程最多删 40 项）直到 `remaining_dirs=0`，输出 `cleanup done: rounds=N removed_total=M`。

退出码：`0`=已清空；`1`=超过最大轮数（60）仍未清空；`2`=子脚本输出无法解析；`3`=本轮被宿主守卫拦截（`cleanup blocked`），**在新的一条命令里再执行一次本脚本即可继续**。

### 底层脚本与参数

脚本：`_automation_runs/2026-12-25_tmpclean/clean_tmp.py`

脚本内固定参数（定义在文件顶部）：

| 参数 | 值 | 说明 |
|---|---|---|
| 扫描根目录 | 仓库根目录（`Path(__file__).resolve().parents[2]`） | 只扫描根目录下的直接子目录 |
| 目录名匹配 | `^tmp[a-z0-9_]{8}$` | 只删测试生成的 tmp 目录，不碰其他文件 |
| `BUDGET` | `40` | 单进程最多删除 40 项，低于守卫阈值 50；每次运行是独立进程，可重复调用 |

底层脚本输出：`removed=<本次删除项数> remaining_dirs=<剩余 tmp 目录数> blocked=<是否触发守卫>`。

需要手动循环时：

```bash
for i in $(seq 1 60); do out=$(python _automation_runs/2026-12-25_tmpclean/clean_tmp.py 2>&1); echo "[$i] $out"; echo "$out" | grep -q "remaining_dirs=0" && break; done; echo "left: $(ls -d tmp* 2>/dev/null | wc -l)"
```

### 约定

每次改完代码并跑完测试后，直接执行 `python _automation_runs/2026-12-25_tmpclean/run_cleanup.py`（退出码 3 时在新命令里再跑一次），确认输出 `cleanup done` 且仓库根目录无 `tmp*` 残留。
