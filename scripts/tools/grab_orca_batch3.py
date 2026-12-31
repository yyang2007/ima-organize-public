# -*- coding: utf-8 -*-
"""第三批 Orca 补链：本地库深挖强相关 9 条 + 本轮新搜微信永久链。
与现有 188 条标题去重，生成 md。不写 IMA。"""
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

after = json.load(open(RUN + '/orca_folder_titles_after.json', encoding='utf-8'))['titles']
have = set(norm(t) for t in after)

cands = []
# 本地库深挖 9 条（正文现成）
local = json.load(open(RUN + '/orca_deep_candidates.json', encoding='utf-8'))
for r in local:
    content = clean(r['body'])
    pub = r.get('pub') or ''
    try:
        pub = datetime.datetime.fromtimestamp(int(pub)).strftime('%Y-%m-%d') if pub and str(pub).isdigit() else pub
    except Exception:
        pub = ''
    cands.append({'title': r['title'], 'url': r.get('url', ''), 'nickname': '', 'content': content,
                  'pub': pub, 'src': 'local'})

# 本轮新搜微信永久链（池外）
web = [
    ("https://mp.weixin.qq.com/s?__biz=MzcwODEyMjc1NA==&mid=2247484127&idx=1&sn=27f095e657361162558a80e79e52ce69&chksm=f474e78377c0da266c08aae56f08e38239074f48a12878912d52d98c34ad57f3ddf5a35d1210#rd", "一份订阅跑一队机器人Orca让编码智能体各干各的"),
    ("https://mp.weixin.qq.com/s?__biz=MzA3MDkzNjM3MA==&mid=2455679394&idx=1&sn=f6fc9f04c52fd6703fc3dffc20134519&chksm=8947bb96247a83eae19f99b6ff2f00012a61b6c1cddacb400abb7eb0104acf69dc932a18a3a4#rd", "Orca多AiCodingAgent并行开发"),
    ("https://mp.weixin.qq.com/s?__biz=MzI0OTYzMDIwMg==&mid=2247484173&idx=1&sn=5b395e857e094f880fb4a4697b769520&chksm=e80f2e9c30f3b50ef6bf7bf1c7cff62e4fdcff49ca337915c7a155479b42a256f76162a796ee#rd", "吐血推荐开源工具Orca让并行开发和代码评审变简单"),
    ("https://mp.weixin.qq.com/s?__biz=MzcwOTMwNjAxMQ==&mid=2247485014&idx=1&sn=c87a78329d82131d7b70fc2b410c11f0&chksm=f4a1aba585d2a1a2e2599896c156a84b68a794c64224ff03429913864d5f881d5e29a537733c#rd", "ORCA开源舰队编排器发布"),
    ("https://mp.weixin.qq.com/s?__biz=MzYzODYxMzUyNg==&mid=2247484661&idx=1&sn=b53281a5da09bb2b7dedde6f636673d3&chksm=f1bf705628f0bcee4b301b47e8580e550e9839bba371c05555e34ac34626ede10fa6d451aac7#rd", "多智能体协作开发工具ORCA"),
]
for url, src in web:
    t, nick, content, expired, code = fetch(url)
    print('  web %s: code=%s title=%s content=%d expired=%s' % (src[:14], code, (t or '')[:30], len(content), expired))
    cands.append({'title': t or src, 'url': url, 'nickname': nick, 'content': content,
                  'pub': '', 'src': 'web', 'expired': expired})
    time.sleep(1.5)

# 去重 + 过滤
seen, final = set(), []
for c in cands:
    c['title'] = re.sub(r'\s+', ' ', c['title']).strip()
    if c.get('expired'):
        continue
    # 标题里混大段正文的截断处理
    if len(c['title']) > 120:
        c['title'] = c['title'][:80]
    if len(c['content']) < 500:
        continue
    k = norm(c['title'])
    if not k or k in have or k in seen:
        continue
    seen.add(k)
    final.append(c)

os.makedirs(MD_DIR, exist_ok=True)
manifest = []
for n, c in enumerate(final, 24):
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

json.dump(manifest, open(RUN + '/orca_md_batch3_manifest.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print('批次3：候选 %d -> 去重过滤后 %d' % (len(cands), len(manifest)))
for c in manifest:
    print('  [%s] %-55s %d字' % (c['src'], c['title'][:50], c['content_len']))
