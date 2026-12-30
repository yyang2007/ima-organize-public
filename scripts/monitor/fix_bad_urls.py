#!/usr/bin/env python3
"""
修复历史回补中的坏链：把 /s/<75字符token> 换成 og:url 标准带参链接。

背景：we-mp-rss 的 mpInfo.originalId 生成 75 字符 token 短链，
微信返回"参数错误"，ima 抓不到元数据，标题留 URL、正文为空。
正确链接来自 /web/mp/content?reviewId=<aid> 的 og:url。

用法：
  python fix_bad_urls.py --limit 50      # 先小批量验证
  python fix_bad_urls.py                 # 全量
环境变量：
  FIX_DELAY       每篇间隔秒（默认 3）
"""
import argparse
import glob
import json
import os
import re
import time
from pathlib import Path

import requests
import yaml

MONITOR = Path(r"<session_dir>\monitor")
SRC = MONITOR / "wemp_history_exports"
OUT = MONITOR / "wemp_fixed_exports"
PROGRESS = MONITOR / "history_reports" / "fix_bad_urls_progress.json"
SESSION = Path.home().joinpath(".wechat-article-collector/weread_session.yaml")
TOKEN_RE = re.compile(r"^/s/[A-Za-z0-9_-]{40,}$")

DELAY = float(os.getenv("FIX_DELAY", "3"))


def load_progress():
    if PROGRESS.exists():
        try:
            return json.loads(PROGRESS.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_progress(p):
    PROGRESS.parent.mkdir(parents=True, exist_ok=True)
    PROGRESS.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")


def load_session():
    s = yaml.safe_load(SESSION.read_text(encoding="utf-8"))
    jar = {k: str(v) for k, v in (s.get("cookies") or {}).items()
           if str(v).lower() not in ("nan", "", "none")}
    sess = requests.Session()
    sess.headers.update({"User-Agent": s.get("user_agent", ""), "Referer": "https://weread.qq.com/"})
    sess.cookies.update(jar)
    return sess


def refresh_skey(sess):
    """用 cover 接口拿新 skey，写回 session。"""
    jar = sess.cookies.get_dict()
    r = sess.get("https://weread.qq.com/api/mp/cover",
                 params={"bookId": "MP_WXS_3931319086"}, timeout=30)
    m = re.search(r"wr_skey=([^;]+)", r.headers.get("set-cookie", ""))
    if m:
        sess.cookies.set("wr_skey", m.group(1), domain=".weread.qq.com")
        return m.group(1)
    return ""


def fetch_og_url(sess, aid):
    r = sess.get("https://weread.qq.com/web/mp/content",
                 params={"reviewId": aid}, timeout=(8, 60))
    if r.status_code != 200 or len(r.text) < 1000:
        return "", f"http_{r.status_code}_len_{len(r.text)}"
    m = re.search(r'<meta property="og:url" content="([^"]+)"', r.text)
    if not m:
        if "-2012" in r.text:
            return "", "skey_expired"
        return "", "no_og"
    url = m.group(1).replace("&amp;", "&")
    if "/s?" not in url:
        return "", "bad_og"
    return url, "ok"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    progress = load_progress()
    sess = load_session()
    OUT.mkdir(parents=True, exist_ok=True)

    files = sorted(glob.glob(str(SRC / "*" / "*.json")))
    bad_files = []
    for f in files:
        try:
            d = json.loads(Path(f).read_text(encoding="utf-8"))
        except Exception:
            continue
        from urllib.parse import urlparse
        u = d.get("url", "")
        # 坏 token 短链，或采集阶段故意留空的 url，都需要用 reviewId 补 og:url
        if TOKEN_RE.match(urlparse(u).path) or not u:
            bad_files.append((f, d))
    print(f"total={len(files)} bad_token={len(bad_files)}", flush=True)

    fixed = 0
    skipped = 0
    stop = ""
    for f, d in bad_files:
        aid = d.get("aid", "")
        if aid in progress and progress[aid].get("status") == "ok":
            skipped += 1
            continue
        if args.limit and fixed >= args.limit:
            stop = "limit"
            break
        url, status = fetch_og_url(sess, aid)
        if status == "skey_expired":
            new = refresh_skey(sess)
            print(f"skey refreshed -> {new}", flush=True)
            url, status = fetch_og_url(sess, aid)
        if status != "ok":
            progress[aid] = {"status": status, "title": d.get("title", ""), "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            save_progress(progress)
            if status in ("skey_expired", "auth_failed"):
                stop = status
                break
            continue

        title = " ".join(str(d.get("title", "")).split())
        account = Path(f).parent.name
        name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", title).strip()[:90]
        content = (f"# {title}\n\n- 公众号：{account}\n- 原文：{url}\n\n"
                   f"（修复坏链，正文由 ima 服务端抓取）\n")
        (OUT / f"{account}_{name}.md").write_text(content, encoding="utf-8")
        progress[aid] = {"status": "ok", "url": url, "title": title,
                         "account": account, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        save_progress(progress)
        fixed += 1
        if fixed % 50 == 0:
            print(f"fixed={fixed}", flush=True)
        time.sleep(DELAY)

    summary = {
        "total": len(files), "bad_token": len(bad_files),
        "fixed_this_run": fixed, "skipped_cached": skipped,
        "total_fixed": sum(1 for v in progress.values() if v.get("status") == "ok"),
        "stop": stop or "done", "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    (MONITOR / "history_reports" / "fix_bad_urls_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
