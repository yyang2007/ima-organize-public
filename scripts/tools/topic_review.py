#!/usr/bin/env python3
"""增量复核清单：公众号搜索结果 -> 按主题词分类 -> 两份待确认 CSV。

不写 IMA。产品经理扫 CSV 勾选后，再用 import_urls 定向入库到对应子文件夹。

输入：wechat_search_multi.js / wechat_search_headed.js 产出的 JSON
      {articles:[{title,url,summary,account,date}]}
去重：① 已迁移清单（outputs/专题迁移_*.csv）标题 ② 本批内标题。
      IMA 目标夹标题去重留给入库前 --ima-dedup（复核阶段不联网打 IMA，省配额）。

用法:
  python topic_review.py <搜索结果.json>
  产出 outputs/增量复核_Orca_<date>.csv 与 增量复核_土豆姐_<date>.csv
"""
import argparse
import csv
import json
import re
import sys
from datetime import datetime
from pathlib import Path

OUTDIR = Path(r'<repo_root>\outputs')
DATE = datetime.now().strftime('%Y-%m-%d')

# 主题词（标题/摘要匹配，小写）
TOPICS = {
    'Orca': {
        'kw': ['orca', 'worktree', 'orca bots', 'orca acp', '豆包 acp'],
        'excl': ['虎鲸', '格陵兰鲨', 'greenland', '小头睡鲨', 'shark', 'whale', '海兽', '鲨'],
        'folder_id': 'folder_7537212321197693',
        'folder_name': 'Orca 实战',
    },
    '土豆姐': {
        'kw': ['土豆姐', '土豆女神', 'lauren tan', '劳伦', 'poteto', 'pstack', 'grok bot', 'grokbot'],
        'excl': [],
        'folder_id': 'folder_7537212325381536',
        'folder_name': '土豆姐方法论',
    },
}


def norm(t):
    return re.sub(r'[\s\W_]+', '', (t or '').lower())[:70]


def matched(text, kw, excl):
    t = (text or '').lower()
    if any(k.lower() in t for k in excl):
        return False
    return any(k.lower() in t for k in kw)


def load_existing():
    """已迁移清单标题集合。"""
    out = set()
    for name in ['专题迁移_Orca_2026-12-12.csv', '专题迁移_土豆姐_2026-12-12.csv']:
        p = OUTDIR / name
        if p.exists():
            for r in csv.DictReader(open(p, encoding='utf-8-sig')):
                out.add(norm(r['title']))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('json_path')
    args = ap.parse_args()

    data = json.load(open(args.json_path, encoding='utf-8'))
    arts = data.get('articles') or []
    existing = load_existing()
    print(f'input articles={len(arts)} existing_titles={len(existing)}', flush=True)

    seen = set(existing)
    result = {k: [] for k in TOPICS}
    for a in arts:
        title = (a.get('title') or '').strip()
        url = (a.get('url') or '').strip()
        if not title or not url:
            continue
        nt = norm(title)
        if nt in seen:
            continue
        text = title + ' ' + (a.get('summary') or '')
        for topic, cfg in TOPICS.items():
            if matched(text, cfg['kw'], cfg['excl']):
                result[topic].append({
                    'title': title,
                    'url': url,
                    'account': a.get('account', ''),
                    'date': a.get('date', ''),
                    'topic': topic,
                    'target_folder': cfg['folder_name'],
                    'target_folder_id': cfg['folder_id'],
                    'confirm': '',  # 人工填 Y 表示确认入库
                })
                seen.add(nt)
                break

    for topic, rows in result.items():
        p = OUTDIR / f'增量复核_{topic}_{DATE}.csv'
        cols = ['title', 'url', 'account', 'date', 'topic', 'target_folder', 'target_folder_id', 'confirm']
        with p.open('w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
        print(f'{topic}: 候选 {len(rows)} -> {p.name}', flush=True)


if __name__ == '__main__':
    main()
