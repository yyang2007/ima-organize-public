#!/usr/bin/env python3
"""只读模拟：在 v3+③⑦ 的基础上，把匹配改为「忽略空白」。

现状：route() 用小写子串匹配，但标题常把 AI 与中文用空格隔开（「AI 编程」「AI 生成
的单测」），而关键词写的是「ai编程」，空格直接导致漏匹配。

本脚本对比三种口径对当前残留的影响，不改任何文件。
"""
import argparse
import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(r'<repo_root>')
RULES = ROOT / 'scripts' / 'monitor' / 'classify_rules.json'
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ima import Ima  # noqa: E402
import simulate_rules4 as s4  # noqa: E402
import rule_router as rr  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description='只读模拟：匹配忽略空白对残留的影响')
    ap.add_argument('--capture', default=os.environ.get('IMA_CAPTURE'),
                    help='一次性抓包日志 requests.log（或设 IMA_CAPTURE）')
    a = ap.parse_args(argv)
    if not a.capture:
        raise SystemExit('缺少抓包日志：用 --capture PATH 或环境变量 IMA_CAPTURE 指定 requests.log')
    cfg = json.loads(RULES.read_text(encoding='utf-8'))
    cur, default = cfg['rules'], cfg['default_target']
    new = list(cur)
    for t, kw in s4.NEW:
        new = s4.insert(new, {'target': t, 'keywords': kw})

    ima = Ima.from_capture(a.capture)
    ids = {x.get('media_id') for x in s4.current_items(ima)}
    rows = [r for r in csv.DictReader(
        (ROOT / 'outputs' / '未分类_残留归位_2026-12-12_v3.csv').open(encoding='utf-8-sig'))
        if r['media_id'] in ids]

    plans = [
        ('A 现口径 v3', cur, False),
        ('B 补③⑦+并发', new, False),
        ('C 补③⑦+并发+忽略空格', new, True),
    ]
    base = None
    for name, rules, ig in plans:
        c = Counter(rr.route(r['标题'] or '', {'rules': rules, 'default_target': default},
                             norm_fn=None if ig else str.lower) for r in rows)
        if base is None:
            base = c
        print('%-28s 兜底=%3d  库数=%d' % (name, c[default], len([k for k in c])))
    print()

    # C 相对 B 的增量
    delta = []
    for r in rows:
        t = r['标题'] or ''
        b = rr.route(t, {'rules': new, 'default_target': default}, norm_fn=str.lower)
        c = rr.route(t, {'rules': new, 'default_target': default})
        if b != c:
            delta.append((t, b, c))
    print('忽略空格带来的额外改判 =', len(delta))
    for t, b, c in delta[:15]:
        print('  %-36s %s -> %s' % (t[:36], b.split('||')[-1][:10], c.split('||')[-1][:12]))

    final = Counter(rr.route(r['标题'] or '', {'rules': new, 'default_target': default}) for r in rows)
    print('\n--- C 口径分布 Top10 ---')
    for k, v in final.most_common(10):
        print('  %-36s %d' % (k.split('||')[-1][:30], v))
    return 0


if __name__ == '__main__':
    sys.exit(main())
