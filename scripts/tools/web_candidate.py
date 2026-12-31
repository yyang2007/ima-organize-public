#!/usr/bin/env python3
"""公网选题候选清单（定位一：人在回路的选题发现）。

设计：公网源产元数据 + 原始链接。实测 IMA 可直接吃搜狗中间链
（s?src=11&timestamp=...）并正确解析真标题，故中间链也可直接入库，
无需本地还原。人通过候选清单筛选要不要入库，确认的条目填进 confirmed_url。

两个子命令：
  make    公网搜索结果 JSON -> 候选清单 CSV（confirmed_url 默认已填原始链接）
  import  人工核对过的 CSV -> 复用四层去重 + 原子写入库

用法：
  python wechat_search_adapter.py Orca -n 30 -o wx_orca.json
  python web_candidate.py make wx_orca.json
  # 人工打开 CSV，把文章真链填入 confirmed_url 列
  python web_candidate.py import outputs/公网候选清单_Orca_<date>.csv         # 预览
  python web_candidate.py import outputs/公网候选清单_Orca_<date>.csv --apply  # 入库

入库完全复用 search_import_urls.py，不重复实现去重与锁写。
"""
import argparse
import csv
import json
import re
import subprocess
import sys
import time
from pathlib import Path

OUT_DIR = Path(r"<repo_root>\outputs")
ROOT = Path(r"<repo_root>\scripts\tools")
IMPORT_TOOL = ROOT / "search_import_urls.py"


def url_type(url):
    """判定链接形态。三类均可入库（IMA 实测能解析中间链真标题）。"""
    q = str(url or "").lower()
    if "mp.weixin.qq.com" not in q:
        return "invalid"
    if "src=11" in q or "timestamp=" in q:
        return "web_redirect"
    if re.search(r"mp\.weixin\.qq\.com/s/[a-z0-9_-]+", q):
        return "real_short"
    if "__biz=" in q:
        return "real_param"
    return "unknown"


def is_real(t):
    return t in ("real_short", "real_param", "web_redirect")


def tag_of(name):
    return re.sub(r"[^\w\u4e00-\u9fff]+", "_", name)[:40]


def make(args):
    data = json.loads(Path(args.json).read_text(encoding="utf-8"))
    arts = data.get("articles", [])
    tag = tag_of(data.get("query") or Path(args.json).stem)
    day = time.strftime("%Y-%m-%d")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"公网候选清单_{tag}_{day}.csv"
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["no", "title", "account", "date", "search_url", "url_type",
                    "confirmed_url", "status"])
        for i, a in enumerate(arts, 1):
            u = a.get("url") or ""
            t = url_type(u)
            status = "可入库（已预填，删除不想要的条目即可）" if is_real(t) else "无效链接"
            # confirmed_url 默认预填原始链接；IMA 能直接解析，无需人工还原。
            # 人只需删除不想要的整行，或改填别的 URL。
            w.writerow([i, a.get("title", ""), a.get("account", ""),
                        a.get("date", ""), u, t, u if is_real(t) else "", status])
    n_real = sum(1 for a in arts if is_real(url_type(a.get("url"))))
    n_inter = sum(1 for a in arts if url_type(a.get("url")) == "intermediate")
    print(f"saved {out} total={len(arts)} real={n_real} intermediate={n_inter}", flush=True)


def do_import(args):
    src = Path(args.csv)
    rows = list(csv.DictReader(src.open(encoding="utf-8-sig")))
    confirmed, skipped = [], []
    for r in rows:
        cu = (r.get("confirmed_url") or "").strip()
        if not cu:
            continue
        t = url_type(cu)
        if not is_real(t):
            skipped.append((cu[:60], t))
            continue
        confirmed.append({"title": r.get("title", ""), "account": r.get("account", ""),
                          "date": r.get("date", ""), "url": cu})
    print(f"confirmed_real={len(confirmed)} skipped_invalid={len(skipped)}", flush=True)
    for cu, t in skipped:
        print(f"  skip {t}: {cu}", flush=True)
    if not confirmed:
        print("no confirmed real URLs, abort", flush=True)
        return

    tag = tag_of(src.stem.replace("公网候选清单_", ""))
    day = time.strftime("%Y-%m-%d")
    tmp = OUT_DIR / f"公网确认_{tag}_{day}.json"
    tmp.write_text(json.dumps({
        "query": tag, "total": len(confirmed), "source": "manual_confirmed",
        "articles": confirmed,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    cmd = [sys.executable, str(IMPORT_TOOL), "--urls-file", str(tmp),
           "--ima-dedup", "--batch", "10"]
    if args.apply:
        cmd.append("--apply")
    print("RUN " + " ".join(cmd), flush=True)
    subprocess.run(cmd, check=False)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("make", help="公网搜索 JSON -> 候选清单 CSV")
    p1.add_argument("json", help="wechat_search_adapter 输出的 JSON")
    p1.set_defaults(fn=make)
    p2 = sub.add_parser("import", help="人工确认后的 CSV -> 入库流水线")
    p2.add_argument("csv", help="填好 confirmed_url 的候选清单 CSV")
    p2.add_argument("--apply", action="store_true", help="真正入库；默认 dry-run")
    p2.set_defaults(fn=do_import)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
