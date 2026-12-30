#!/usr/bin/env python3
"""微信公众号搜索适配器（搜狗新页 iweixin）。

背景：wechat-article-search 技能底层 weixin.sogou.com/weixin 已 302 迁到
www.sogou.com/iweixin，旧解析器失效（连续 total=0）。本适配器不改动已安装
技能脚本，直接请求新页并按 data-log=linkid 结构解析，输出统一 JSON。

输出 JSON 供 search_import_urls.py --urls-file 读取入库。

用法：
  python wechat_search_adapter.py "Orca" -n 20
  python wechat_search_adapter.py "Orca" -n 20 -d 365
  python wechat_search_adapter.py "Orca" -n 20 -r -o wx_orca.json
  python wechat_search_adapter.py "Orca" -n 20 --page 2

字段：title / url / summary / account / date
"""
import argparse
import html
import json
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from datetime import datetime, timedelta

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
BASE = "https://www.sogou.com/iweixin"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def fetch(url):
    # 实测：加 page=1 或多余 header 会触发搜狗验证码；用与直连探测一致的精简 header。
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html", "Host": "www.sogou.com",
    })
    with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
        raw = r.read()
        return raw.decode("utf-8", errors="ignore"), r.geturl()


def clean(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


def parse_page(body):
    """按 data-log linkid 分组解析。返回 [{title,url,summary,account,date}]。

    在原始 HTML 上匹配（data-log 用 &quot; 转义），逐段 unescape，避免整体
    unescape 把属性内引号破坏导致正则失配。
    """
    pat = re.compile(
        r'<a\s+href="([^"]+)"[^>]*?data-log="\{&quot;linkid&quot;:&quot;(\w+)&quot;\}"[^>]*>(.*?)</a>',
        re.S,
    )
    items = OrderedDict()
    for m in pat.finditer(body):
        url, kind, inner = m.group(1), m.group(2), m.group(3)
        url = html.unescape(url)
        if "mp.weixin.qq.com" not in url:
            continue
        inner = html.unescape(inner)
        item = items.setdefault(url, {"title": "", "summary": "", "account": "", "date": ""})
        txt = clean(inner)
        if kind == "title" and not item["title"]:
            item["title"] = txt
        elif kind == "summary" and not item["summary"]:
            item["summary"] = txt
        elif kind == "metainfo":
            spans = re.findall(r"<span[^>]*>(.*?)</span>", inner, re.S)
            vals = [clean(x) for x in spans if clean(x)]
            if vals:
                item["account"] = vals[0]
            for v in vals[1:]:
                if re.match(r"^\d{4}-\d{2}-\d{2}", v):
                    item["date"] = v[:10]
    return [{"url": u, **v} for u, v in items.items() if v["title"]]


def resolve_real_url(url):
    """把 s?src=11&timestamp=... 跳转链解成 /s/<token> 真链，失败返回原链。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
            final = r.geturl()
        return final if "mp.weixin.qq.com" in final else url
    except Exception:
        return url


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("query")
    ap.add_argument("-n", "--num", type=int, default=10, help="最多返回条数，最大 50")
    ap.add_argument("-d", "--days", type=int, default=0, help="只保留最近 N 天（按返回日期过滤）")
    ap.add_argument("-r", "--resolve", action="store_true", help="解析跳转链为真链")
    ap.add_argument("--page", type=int, default=1)
    ap.add_argument("-o", "--output", default="")
    args = ap.parse_args()

    qs = [("tab", "weixin_vertical"), ("query", args.query), ("s_from", "input")]
    if args.page > 1:
        qs.append(("page", str(args.page)))
    url = f"{BASE}?{urllib.parse.urlencode(qs)}"
    try:
        body, final = fetch(url)
    except Exception as e:
        print(json.dumps({"query": args.query, "total": 0, "error": "fetch:" + str(e)[:200]}, ensure_ascii=False))
        return

    items = parse_page(body)
    # 过滤日期窗口
    if args.days:
        cutoff = (datetime.now() - timedelta(days=args.days)).date()
        kept = []
        for it in items:
            if not it["date"]:
                continue
            try:
                d = datetime.strptime(it["date"], "%Y-%m-%d").date()
                if d >= cutoff:
                    kept.append(it)
            except ValueError:
                continue
        items = kept

    items = items[:max(1, min(50, args.num))]
    if args.resolve:
        for it in items:
            if "timestamp=" in it["url"] or "src=11" in it["url"]:
                it["url"] = resolve_real_url(it["url"])
                time.sleep(0.15)

    out = {"query": args.query, "total": len(items), "source": "sogou_iweixin",
           "at": datetime.now().astimezone().isoformat(timespec="seconds"), "articles": items}
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"saved {args.output} total={len(items)}", flush=True)
    else:
        print(text)


if __name__ == "__main__":
    main()
