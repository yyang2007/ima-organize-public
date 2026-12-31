# -*- coding: utf-8 -*-
"""第四批 Orca 实战教程补链：旧池22条 + 本轮新搜5条微信永久链。
严格去重：基线用当前夹内真实标题，两边剥掉 md 序号前缀后比对。
新 md 文件名不带序号，杜绝重复源头。不写 IMA。"""
import json, re, html as H, subprocess, time, os

RUN = '<repo_root>/_automation_runs/2026-12-12'
MD_DIR = '<repo_root>/outputs/orca_md'
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

def norm(s):
    s = re.sub(r'https?://\S+', '', s or '')
    s = re.sub(r'^\d+_', '', s.strip())          # 剥 md 序号前缀
    s = re.sub(r'\.md$', '', s)
    return re.sub(r'[\s\xa0\W_]+', '', s.lower())

def clean(raw):
    t = re.sub(r'<script.*?</script>', '', raw or '', flags=re.S)
    t = re.sub(r'<style.*?</style>', '', t, flags=re.S)
    t = re.sub(r'<br\s*/?>', '\n', t)
    t = re.sub(r'</(p|section|div|h\d|li|blockquote)>', '\n', t)
    t = re.sub(r'<[^>]+>', '', t)
    t = H.unescape(t)
    t = re.sub(r'[ \t\xa0]+', ' ', t)
    return re.sub(r'\n{3,}', '\n\n', t).strip()

def fetch(url):
    p = subprocess.run(['curl', '-s', '-L', '-o', '-', '-w', '\n__CODE__%{http_code}', '-A', UA, '--max-time', '30', url],
                       capture_output=True, text=True, encoding='utf-8', errors='replace')
    out = p.stdout or ''
    body = out.split('\n__CODE__')[0]
    code = out[out.find('__CODE__') + 8:].strip() if '__CODE__' in out else ''
    expired = any(k in body for k in ['链接已过期', '环境异常', '参数错误', '该内容已被发布者删除', '此内容因违规无法查看'])
    mt = re.search(r'var msg_title\s*=\s*[\'"]([^\'"]+)', body) or re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)', body)
    title = mt.group(1).strip() if mt else ''
    mn = re.search(r'var nickname\s*=\s*[\'"]([^\'"]+)', body) or re.search(r'<meta[^>]+property="og:article:author"[^>]+content="([^"]+)', body)
    nickname = mn.group(1).strip() if mn else ''
    mc = re.search(r'id="js_content"[^>]*>(.*?)</div>\s*<(?:script|div class="rich_media_tool")', body, re.S)
    if not mc:
        mc = re.search(r'id="js_content"[^>]*>(.*)', body, re.S)
    content = clean(mc.group(1)) if mc else ''
    return title, nickname, content, expired, code

# 当前夹内真实标题（第三批后，142条）
cur_titles = json.load(open(RUN + '/orca_folder_titles_final3.json', encoding='utf-8'))['titles']
have = set(norm(t) for t in cur_titles)
print('夹内基线=', len(cur_titles), '归一化唯一=', len(have))

# 旧池22条
import importlib.util
spec = importlib.util.spec_from_file_location('bwc', '<repo_root>/scripts/tools/build_websearch_candidates.py')
bwc = importlib.util.module_from_spec(spec)
# 只取 candidates 常量，不执行主逻辑：手动解析
src = open('<repo_root>/scripts/tools/build_websearch_candidates.py', encoding='utf-8').read()
m = re.search(r'candidates = \[(.*?)\n\]', src, re.S)
old_urls = re.findall(r'"url":\s*"([^"]+)"', m.group(1))
print('旧池URL=', len(old_urls))

# 本轮新搜5条
new_urls = [
    "https://mp.weixin.qq.com/s?__biz=MzkzNDY1NzQ0Mg==&mid=2247491399&idx=1&sn=9bfdfc510d5578335c1f60bfae52d678&chksm=c301499cfcdc9ce6e04d6fb0a0812690adfb199473381c03d8cae4ad8d89a10a601475d5a925#rd",
    "https://mp.weixin.qq.com/s?__biz=MzY4NzMyNzUzNg==&mid=2247486521&idx=1&sn=6c0be2ba9ef44315061ec95f9e68e1bd&chksm=f2ccc5d68f6e907b8d226fcc589145cdc0ae6d1eb2d59397026d2dbe5ac81b96b2da391646bf#rd",
    "https://mp.weixin.qq.com/s?__biz=MzIwOTAwMzg3NA==&mid=2457440707&idx=1&sn=d5104a143f77818cb1ec1e79c916493e&chksm=81ca89d588401e7fc29137bc886648ece024785a473f4c4b8e44676bbc8af62a44021ab0b29b#rd",
    "https://mp.weixin.qq.com/s?__biz=MzU3NTA4MjQzNg==&mid=2247484384&idx=1&sn=c6a6af1f627af9832bbd2259c6ffed8a&chksm=fcd5ca8408e9ae390802c44b5898679bce9d419a10c39087d97c5b6cb9476eff3ebe9ebcaaf8#rd",
    "https://mp.weixin.qq.com/s?__biz=MzU5NzM0MTAzOA==&mid=2247485499&idx=1&sn=2207270be8f9c6f29a0f64a4c5229433&chksm=ff89bf8c9b5d3ddc94a1a47e8cf4c73e2cc61659d3ade6d64101c27b99717c5c698069f46183#rd",
]
# 合并去重URL
all_urls = []
seen_url = set()
for u in old_urls + new_urls:
    key = re.search(r'sn=([0-9a-f]+)', u)
    k = key.group(1) if key else u
    if k in seen_url: continue
    seen_url.add(k)
    all_urls.append(u)
print('合并去重URL=', len(all_urls))

cands = []
for i, url in enumerate(all_urls, 1):
    t, nick, content, expired, code = fetch(url)
    print('%2d code=%-3s %-5s len=%-6d %s' % (i, code, 'EXP' if expired else 'OK', len(content), (t or '')[:40]))
    if expired or len(content) < 800 or not t:
        time.sleep(1.2); continue
    cands.append({'title': t, 'url': url, 'nickname': nick, 'content': content})
    time.sleep(1.2)

# 严格去重：与夹内 + 批内
seen, final = set(), []
for c in cands:
    c['title'] = re.sub(r'\s+', ' ', c['title']).strip()
    k = norm(c['title'])
    if not k or k in have or k in seen:
        continue
    seen.add(k)
    final.append(c)

os.makedirs(MD_DIR, exist_ok=True)
manifest = []
for c in final:
    safe = re.sub(r'[\\/:*?"<>|\r\n]+', '_', c['title'])[:80]
    fname = safe + '.md'             # 不带序号
    fpath = os.path.join(MD_DIR, fname)
    lines = ['# ' + c['title'], '', '- 原文：' + c['url'], '- 公众号：' + (c['nickname'] or '未知'), '', c['content'], '']
    with open(fpath, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))
    c['md_file'] = fpath
    c['content_len'] = len(c['content'])
    manifest.append(c)

json.dump(manifest, open(RUN + '/orca_md_batch4_manifest.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print('=' * 60)
print('候选可抓=%d -> 严格去重后 %d' % (len(cands), len(manifest)))
for c in manifest:
    print('  NEW %-58s %d字' % (c['title'][:52], c['content_len']))
