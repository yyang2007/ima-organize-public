#!/usr/bin/env python3
"""DEPRECATED：scripts/monitor/backfill_state_from_urls.py 已退役（spec #34 / issue #38）。

旧入口直接写 IMA / state，属账外通道（无 og:url 门禁、无 append-only 台账）。
所有 URL 入库统一经写入网关：
  python scripts/tools/write_gateway.py backfill --input <items.jsonl> --state <state.json> --ledger-dir <dir>
本文件仅保留退役提示并以 exit 2 拒绝执行；不要恢复旧实现。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from write_gateway import retired_entry  # noqa: E402


if __name__ == "__main__":
    sys.exit(retired_entry("scripts/monitor/backfill_state_from_urls.py"))
