#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对无历史回填进度记录的账号，查入库时间分布与早期回填覆盖，判断数据来源。"""
import json
import collections
import os

M = '<session_dir>/monitor'
HR = M + '/history_reports'

# 无历史回填进度的13个号
no_prog = ['示例号01', '示例号02', '示例号03', '示例号04',
           '示例号05', '示例号06', '示例号07', '示例号08', '示例号09',
           '示例号10', '示例号11', '示例号12', '示例号13']

# state.imported 按账号的入库日期分布
s = json.load(open(M + '/state.json', encoding='utf-8'))
bymonth = collections.defaultdict(collections.Counter)
for url, v in s.get('imported', {}).values().__iter__() if False else s.get('imported', {}).items():
    if not isinstance(v, dict):
        continue
    acc = v.get('account') or '未知'
    d = (v.get('date') or '')[:7]  # YYYY-MM
    bymonth[acc][d] += 1

print('无历史回填进度账号的入库时间分布（YYYY-MM: 条数）')
print('-' * 90)
for acc in no_prog:
    dist = dict(sorted(bymonth.get(acc, {}).items()))
    print('%-22s %s' % (acc, dist))

# 早期回填数据源覆盖的账号
print('\n早期回填数据源覆盖检查')
print('-' * 90)
for fn in ['url_extract_progress.json', 'fix_bad_urls_progress.json',
           'batch_import_urls_done.json', 'wemp_history_progress.json',
           'full_history_progress.json']:
    p = HR + '/' + fn
    if not os.path.exists(p):
        print(fn, 'MISSING')
        continue
    try:
        d = json.load(open(p, encoding='utf-8'))
    except Exception as e:
        print(fn, 'PARSE_ERR', e)
        continue
    # 找账号字段
    accs = set()
    if isinstance(d, dict):
        for k, v in d.items():
            if isinstance(v, dict) and 'account' in v:
                accs.add(v['account'])
            if isinstance(v, dict) and 'name' in v:
                accs.add(v['name'])
    overlap = sorted(accs & set(no_prog))
    print('%-30s 记录账号数=%-4d 与13号重叠=%s' % (fn, len(accs), overlap[:12]))
