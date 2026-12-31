#!/usr/bin/env python3
"""合并 Orca 候选池（本地真链 + WebSearch 永久链），与专题夹现有标题去重，输出可补入清单。"""
import json
import re
import csv

RUN = '<repo_root>/_automation_runs/2026-12-12'


def norm(s):
    s = re.sub(r'https?://\S+', '', s or '')
    s = re.sub(r'[\s\W_]+', '', s.lower())
    return s


local = json.load(open(RUN + '/local_orca_candidates.json', encoding='utf-8'))
websearch = [
    {"title": "终于有桌面版了！Claude/Codex/Cursor一个窗口全搞定", "url": "https://mp.weixin.qq.com/s?__biz=Mzg2MDM4OTcxNg==&mid=2247581803&idx=2&sn=a00e1a59268a6b09a1de5f9596255a29&chksm=cfa66cf681281fdd3d9b2452f13a49b8f0fa3763a20583b875cb9f446606982f3a7a8e24fece#rd", "date": ""},
    {"title": "一个人带一支AI编程队：Orca 上手指南，让 Claude Code、Codex、Cursor 同时替你干活", "url": "https://mp.weixin.qq.com/s?__biz=MzYzOTc2MTk1OA==&mid=2247483687&idx=1&sn=072e408276f6f5f31ea858d884f0cb69&chksm=f15bb13f39d44e8ae7b2bedd175a418ddc937c80859b052f9a9a63ea7e1f02d0b0728b61269d#rd", "date": ""},
    {"title": "GitHub 30 日涨 4 万星！这个开源舰队让 5 个 AI 代理并行写代码", "url": "https://mp.weixin.qq.com/s?__biz=MzA4NTQ1MDIxMg==&mid=2451931667&idx=1&sn=2d5bf2dd94e0761a1a68c7cf6568b19d&chksm=89f0dcae2c77062a8ea6cb2d80055c55667ef4ab47e009ab1b354503292cf4e622bcaffb9e7f#rd", "date": ""},
    {"title": "Orca保姆级实战：Worktree隔离+Bots编排+豆包ACP接入改装全流程", "url": "https://mp.weixin.qq.com/s?__biz=MzkzNDY1NzQ0Mg==&mid=2247491386&idx=1&sn=d49254aac8c5b92bca96ec7b73bad438&chksm=c30de27aad07022a8808dab391dfb5911f152251302c68d1095424e86dcf3b29fc188056b5e8#rd", "date": ""},
]

pool = local + websearch
existing = json.load(open(RUN + '/orca_folder_titles.json', encoding='utf-8'))['titles']
enorm = set(norm(t) for t in existing)
seen = set()
cand = []
skip_dup = 0
skip_exist = 0
for x in pool:
    n = norm(x['title'])
    if not n:
        continue
    u = x['url']
    if 'signature=' in u:  # 排除搜狗中间链
        continue
    if n in seen:
        skip_dup += 1
        continue
    seen.add(n)
    if n in enorm:
        skip_exist += 1
        continue
    cand.append(x)

# 清洗：标题去掉换行/正文混入；同一 URL 只保留标题最完整的一条（截断版剔除）
for x in cand:
    x['title'] = re.sub(r'\s*\n+.*$', '', x['title']).strip()

by_url = {}
for x in cand:
    k = x['url'].split('#')[0]
    if k not in by_url or len(x['title']) > len(by_url[k]['title']):
        by_url[k] = x
clean = list(by_url.values())

print('候选池', len(pool), '批内重复', skip_dup, '已存在标题', skip_exist,
      '初筛', len(cand), 'URL去重后', len(clean))
for x in clean:
    print('  NEW', x['title'][:55], '|', x['url'][:50])

json.dump(clean, open(RUN + '/orca_new_candidates.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
cand = clean

# 输出 CSV 供 import_urls/核验
with open('<repo_root>/outputs/Orca真链补入清单_2026-12-12.csv', 'w', encoding='utf-8-sig', newline='') as f:
    w = csv.writer(f)
    w.writerow(['title', 'url', 'date', 'source'])
    for x in cand:
        w.writerow([x['title'], x['url'], x.get('date', ''), x.get('source', 'local_or_websearch')])
print('CSV saved')
