# -*- coding: utf-8 -*-
"""对比两条标题雷同的候选正文首段，判断是否同一篇。只读。"""
import json, re, subprocess, hashlib

RUN = '<repo_root>/_automation_runs/2026-12-12'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
final = json.load(open(RUN + '/orca_websearch_final.json', encoding='utf-8'))

def get_text(url):
    p = subprocess.run(['curl', '-s', '-L', '-A', UA, '--max-time', '25', url],
                       capture_output=True, text=True, encoding='utf-8', errors='replace')
    body = p.stdout or ''
    m = re.search(r'id="js_content"[^>]*>(.*?)</div>\s*</div>', body, re.S)
    seg = m.group(1) if m else body
    seg = re.sub(r'<script.*?</script>', '', seg, flags=re.S)
    seg = re.sub(r'<style.*?</style>', '', seg, flags=re.S)
    seg = re.sub(r'<[^>]+>', '', seg)
    seg = re.sub(r'&nbsp;|\s+', '', seg)
    return seg[:1200]

# 找标题含"终于有桌面版"的两条
pair = [r for r in final if '终于有桌面版' in r['title']]
print('雷同候选数=', len(pair))
texts = []
for r in pair:
    t = get_text(r['url'])
    h = hashlib.md5(t.encode('utf-8')).hexdigest()[:12]
    texts.append(t)
    print('idx=%d md5=%s len=%d' % (r['idx'], h, len(t)))
    print('  首80字:', t[:80])
if len(texts) == 2:
    a, b = texts
    # 最长公共前缀
    n = 0
    for x, y in zip(a, b):
        if x == y: n += 1
        else: break
    print('共同前缀长度=', n, '/', min(len(a), len(b)))
    print('结论=', '同一篇(前缀>200)' if n > 200 else '不同篇')
