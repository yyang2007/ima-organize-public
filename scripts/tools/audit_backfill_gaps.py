#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读核对：各公众号历史回填覆盖情况。归并多个进度源 + state 入库统计。"""
import json
import collections

M = '<session_dir>/monitor'
RUN = '<repo_root>/_automation_runs/2026-12-10'

cfg = json.load(open(M + '/config.json', encoding='utf-8'))
accs = [a['name'] for a in cfg['accounts']]

# 第一批历史回填进度（wemp_history.py）
hist = json.load(open(M + '/history_reports/wemp_history_progress.json', encoding='utf-8'))
h1 = {v['name']: v for v in hist.values() if isinstance(v, dict)}

# B 组历史回填（报告实数）
b2 = {'样例号01': 583, '样例号02': 412, '样例号03': 121, '样例号04': 104, '样例号05': 54}

# state 入库按账号
s = json.load(open(M + '/state.json', encoding='utf-8'))
ima = collections.Counter()
for v in s.get('imported', {}).values():
    ima[v.get('account') or '未知'] += 1

# 历史发现数按账号
found = {}
for name, hv in h1.items():
    found[name] = hv.get('articles', 0)
for name, n in b2.items():
    found[name] = found.get(name, 0) + n

print('%-24s %9s %9s %9s %s' % ('账号', '历史发现', 'ima入库', '差额', '回填来源'))
print('-' * 72)
rows = []
for name in accs:
    f = found.get(name, 0)
    i = ima.get(name, 0)
    src = []
    if name in h1:
        src.append('第一批')
    if name in b2:
        src.append('B组')
    if f > 0:
        rows.append((name, f, i, f - i, '+'.join(src) or '?', '有进度'))
    else:
        rows.append((name, 0, i, 0, '-', '无历史回填进度'))
for r in rows:
    if r[1] > 0:
        print('%-24s %9d %9d %+9d %s' % (r[0], r[1], r[2], r[3], r[4]))
    else:
        print('%-24s %9s %9d %9s %s' % (r[0], '-', r[2], '-', r[5]))

json.dump(
    [{'account': r[0], 'history_found': r[1], 'ima': r[2], 'gap': r[3], 'source': r[4], 'status': r[5]}
     for r in rows],
    open('<repo_root>/_automation_runs/2026-12-12/backfill_audit.json', 'w', encoding='utf-8'),
    ensure_ascii=False, indent=1,
)
print('\n有历史发现记录账号数=', sum(1 for r in rows if r[1] > 0))
print('无历史发现记录账号数=', sum(1 for r in rows if r[1] == 0))
