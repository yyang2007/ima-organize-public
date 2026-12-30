#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""已退役（spec #34 / issue #36）：常规分类归位不再直调 IMA/直写 state。

旧入口在 import 期读凭据/主 state、先搬后记日志且无 old→new 映射；本票起
统一改用归位编排层 + V1 写入网关：
  python scripts/tools/relocation.py plan --kind regular --snapshot <ima-snapshot.jsonl> \
      --folders <reorg.json> --monitor-state <state.json> --out-dir <dir>
  python scripts/tools/relocation.py execute --plan <relocation_plan.json> --confirm-token <sha> \
      --ledger-dir <dir> --reorg <reorg.json>

「已解析」口径仍由 build_mapping.classify（ADR-0001）提供；单一规则口径仍由
rule_router 提供。本模块 import 期零副作用，仅打印退役提示并退出 2。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import write_gateway as wg  # noqa: E402  (退役提示共享 helper，无副作用)


def main(argv=None):
    return wg.retired_entry(
        "scripts/tools/classify_settle.py",
        "python scripts/tools/relocation.py plan --kind regular")


if __name__ == "__main__":
    sys.exit(main())
