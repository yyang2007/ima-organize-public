# -*- coding: utf-8 -*-
"""第二批 Orca 补链：本地库带正文 8 条（清洗 html）+ WebSearch 新链 2 条（抓正文）。
与现有 179 条标题去重，生成 md。不写 IMA。
"""
import json, re, html as H, subprocess, time, datetime, os

RUN = '<repo_root>/_automation_runs/2026-12-12'
MD_DIR = '<repo_root>/outputs/orca_md'
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

def norm(s):
    s = re.sub(r'https?://\S+', '', s or '')
    s = re.sub(r'[\s\xa0\W_]+', '', s.lower())
    return s

def clean(raw):
    t = re.sub(r'<script.*?</script>', '', raw or '', flags=re.S)
    t = re.sub(r'<style.*?</style>', '', t, flags=re.S)
    t = re.sub(r'<br\s*/?>', '\n', t)
    t = re.sub(r'</(p|section|div|h\d|li|blockquote)>', '\n', t)
    t = re.sub(r'<[^>]+>', '', t)
    t = H.unescape(t)
    t = re.sub(r'[ \t\xa0]+', ' ', t)
    t = re.sub(r'\n{3,}', '\n\n', t).strip()
    return t

def fetch(url):
    p = subprocess.run(['curl', '-s', '-L', '-o', '-', '-w', '\n__CODE__%{http_code}', '-A', UA, '--max-time', '30', url],
                       capture_output=True, text=True, encoding='utf-8', errors='replace')
    out = p.stdout or ''
    body = out.split('\n__CODE__')[0]
    expired = any(k in body for k in ['链接已过期', '环境异常', '参数错误', '该内容已被发布者删除', '此内容因违规无法查看'])
    mt = re.search(r'var msg_title\s*=\s*[\'"]([^\'"]+)', body) or re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)', body)
    title = mt.group(1).strip() if mt else ''
    mn = re.search(r'var nickname\s*=\s*[\'"]([^\'"]+)', body) or re.search(r'<meta[^>]+property="og:article:author"[^>]+content="([^"]+)', body)
    nickname = mn.group(1).strip() if mn else ''
    mc = re.search(r'id="js_content"[^>]*>(.*?)</div>\s*<(?:script|div class="rich_media_tool")', body, re.S)
    if not mc:
        mc = re.search(r'id="js_content"[^>]*>(.*)', body, re.S)
    content = clean(mc.group(1)) if mc else ''
    return title, nickname, content, expired

# 现有标题（含刚入库14条）
after = json.load(open(RUN + '/orca_folder_titles_after.json', encoding='utf-8'))['titles']
have = set(norm(t) for t in after)

cands = []
# 本地 8 条
local = json.load(open(RUN + '/orca_local_text_candidates.json', encoding='utf-8'))
for r in local:
    content = clean(r['html'] or r['content'])
    pub = r['pub'] or ''
    try:
        pub = datetime.datetime.fromtimestamp(int(pub)).strftime('%Y-%m-%d') if pub and str(pub).isdigit() else pub
    except Exception:
        pub = ''
    cands.append({'title': r['title'], 'url': r['url'], 'nickname': '', 'content': content,
                  'pub': pub, 'src': 'local'})
# 新搜 2 条
web = [
    ("https://mp.weixin.qq.com/s?__biz=MzU0MjAxNDkzMA==&mid=2247485438&idx=1&sn=b5fc22dfa072ca92d13eeb0cc15e1ba3&chksm=fadc6fa9185efda29229d800d57f80708f7dc059c26550cf664965667303f62644be1d21da29#rd", "Orca6步搭建跨模型AIAgent战队实战手册"),
    ("https://mp.weixin.qq.com/s?__biz=MzkxMDc1OTU3OQ==&mid=2247483889&idx=1&sn=3cbb9ea5dc223d81a23305b3b8197fc3&chksm=c06af84454c1cb59c6dd7b7a00df567007b4df8f2f4e2a7aff4446e52edbf9c997eb629f3a41#rd", "Orca实战多智能体并行的worktree隔离术"),
]
for url, src in web:
    t, nick, content, expired = fetch(url)
    print('  web %s: title=%s content=%d expired=%s' % (src[:12], (t or '')[:30], len(content), expired))
    cands.append({'title': t or src, 'url': url, 'nickname': nick, 'content': content,
                  'pub': '', 'src': 'web', 'expired': expired})
    time.sleep(1.5)

# 去重 + 过滤
seen, final = set(), []
for c in cands:
    c['title'] = re.sub(r'\s+', ' ', c['title']).strip()
    if c.get('expired'): continue
    if len(c['content']) < 300: continue
    k = norm(c['title'])
    if not k or k in have or k in seen: continue
    seen.add(k)
    final.append(c)

os.makedirs(MD_DIR, exist_ok=True)
manifest = []
for n, c in enumerate(final, 15):
    safe = re.sub(r'[\\/:*?"<>|\r\n]+', '_', c['title'])[:80]
    fname = '%02d_%s.md' % (n, safe)
    fpath = os.path.join(MD_DIR, fname)
    lines = ['# ' + c['title'], '', '- 原文：' + c['url'], '- 公众号：' + (c['nickname'] or '未知'), '']
    if c['pub']:
        lines += ['- 发布时间：' + c['pub'], '']
    lines += [c['content'], '']
    with open(fpath, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))
    c['md_file'] = fpath
    c['content_len'] = len(c['content'])
    manifest.append(c)

json.dump(manifest, open(RUN + '/orca_md_batch2_manifest.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print('批次2：候选 %d -> 去重过滤后 %d' % (len(cands), len(manifest)))
for c in manifest:
    print('  [%s] %-55s %d字' % (c['src'], c['title'][:50], c['content_len']))
