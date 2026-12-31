#!/usr/bin/env python3
"""微信读书公众号全量历史回填：直接翻页 articles 列表，绕过「遇已入库即停」。

用法:
  cd <session_dir>/we-mp-rss
  .venv/Scripts/python.exe <repo_root>/scripts/tools/backfill_weread_full.py MP_WXS_xxx "公众号名" [max_pages]

依赖 we-mp-rss venv（requests 等）。以 DB.add_article(check_exist=True) 去重。
"""
import os, sys, time, json

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEMP = r"<session_dir>\we-mp-rss"
sys.path.insert(0, WEMP)
os.chdir(WEMP)

from core.wx.model.weread_mp import (
    MpsWereadMP, parse_mp_articles, build_mp_link_from_review_id,
)
from jobs.article import UpdateArticle
from core.print import print_info

mp_id = sys.argv[1] if len(sys.argv) > 1 else ""
mp_name = sys.argv[2] if len(sys.argv) > 2 else mp_id
max_pages = int(sys.argv[3]) if len(sys.argv) > 3 else 300
if not mp_id.startswith("MP_WXS_"):
    print("ERROR: mp_id 必须以 MP_WXS_ 开头")
    sys.exit(1)

wx = MpsWereadMP()
wx._load_weread_auth()
if not wx._weread_cookies:
    print("ERROR: 微信读书 Cookie 未配置")
    sys.exit(1)

page_interval = max(float(wx._get_page_interval() or 0), 0.5)
print(f"START {mp_name} ({mp_id}) max_pages={max_pages} interval={page_interval}", flush=True)

offset = 0
total_seen = 0
total_new = 0
pages = 0
empty_streak = 0
for page in range(max_pages):
    if page > 0 and page_interval:
        time.sleep(page_interval)
    try:
        payload = wx._get_mp_articles_page(mp_id, offset=offset)
    except Exception as exc:
        print(f"PAGE_ERR page={page} offset={offset} err={exc}", flush=True)
        break
    try:
        articles, group_count = parse_mp_articles(payload)
    except Exception as exc:
        print(f"PARSE_ERR page={page} err={exc}", flush=True)
        break
    pages += 1
    total_seen += len(articles)
    page_new = 0
    for art in articles:
        art["mp_id"] = mp_id
        before = len(wx.articles)
        # 与 mps/update 入库路径完全一致：FillBack 清洗字段 -> UpdateArticle 去重入库
        wx.FillBack(CallBack=UpdateArticle, data=art,
                    Ext_Data={"mp_title": mp_name, "mp_id": mp_id})
        if len(wx.articles) > before:
            page_new += 1
            total_new += 1
    print(f"PAGE page={page} offset={offset} groups={group_count} articles={len(articles)} new={page_new}", flush=True)
    if group_count == 0 or not articles:
        empty_streak += 1
        if empty_streak >= 1:
            break
    else:
        empty_streak = 0
    offset += group_count

print(f"DONE {mp_name} pages={pages} seen={total_seen} new={total_new} final_offset={offset}", flush=True)
