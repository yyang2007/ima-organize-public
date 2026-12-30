#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""已退役（spec #34 / issue #36）：专题存量搬移统一由归位编排层执行。

旧入口直调 OpenAPI 搬移且无台账/old→new 映射；本票起不再保留任何账外写入
通道。改用：
  python scripts/tools/relocation.py plan --kind topic --snapshot <ima-snapshot.jsonl> --out-dir <dir>
  python scripts/tools/relocation.py execute --plan <relocation_plan.json> --confirm-token <sha> \
      --ledger-dir <dir> --reorg <reorg.json>

新入口经 V1 写入网关 move_item 执行（move_ledger intent→ok + media_id_mapping），
核验用 new_media_id；历史 seam 计划/核验仍由 move_topics.py 只读保留。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import write_gateway as wg  # noqa: E402  (退役提示共享 helper，无副作用)


def main(argv=None):
    return wg.retired_entry(
        "scripts/tools/topic_move.py",
        "python scripts/tools/relocation.py plan --kind topic")


if __name__ == "__main__":
    sys.exit(main())
