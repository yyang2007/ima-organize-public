#!/usr/bin/env python3
"""验证 Orca 候选 URL 有效性，提取页面真实标题(msg_title/og:title)，过滤过期/验证页。"""
import json, subprocess, re, time, sys

RUN = '<repo_root>/_automation_runs/2026-12-12'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'

cands = json.load(open(RUN + '/orca_new_candidates.json', encoding='utf-8'))


def fetch(url):
    p = subprocess.run(
        ['curl', '-s', '-L', '-o', '-', '-w', '\n__CODE__%{http_code}', '-A', UA, '--max-time', '25', url],
        capture_output=True, text=True, encoding='utf-8', errors='replace')
    out = p.stdout or ''
    head = out.split('\n__CODE__')[0]
    code = out[out.find('__CODE__') + 8:].strip() if '__CODE__' in out else ''
    m = (re.search(r'var msg_title\s*=\s*[\'"]([^\'"]+)', head)
         or re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)', head)
         or re.search(r'<title>([^<]+)</title>', head))
    title = m.group(1).strip() if m else ''
    flags = [k for k in ['链接已过期', '环境异常', '参数错误', '该内容已被发布者删除', '验证'] if k in head]
    return title, code, flags, len(head)


results = []
for i, x in enumerate(cands, 1):
    title, code, flags, length = fetch(x['url'])
    ok = bool(title) and not flags and length > 5000
    rec = {'title_local': x['title'], 'title_real': title, 'url': x['url'],
           'code': code, 'flags': flags, 'length': length, 'ok': ok}
    results.append(rec)
    print(f"{i:2d}/{len(cands)} ok={ok} len={length} flags={flags} real={title[:45]}", flush=True)
    time.sleep(2)

json.dump(results, open(RUN + '/orca_verify_results.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print('SUMMARY ok=', sum(1 for r in results if r['ok']), '/', len(results), flush=True)
