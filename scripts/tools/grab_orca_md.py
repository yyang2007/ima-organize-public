# -*- coding: utf-8 -*-
"""批量抓微信永久链正文，清洗成 md 文件。真实标题+正文+公众号+日期。不写 IMA。
输入：候选永久链（原池 + 本轮新搜）。与专题夹现有标题去重。
输出：outputs/orca_md/*.md + _automation_runs/2026-12-12/orca_md_manifest.json
"""
import subprocess, re, html, json, os, time

RUN = '<repo_root>/_automation_runs/2026-12-12'
MD_DIR = '<repo_root>/outputs/orca_md'
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

# 候选永久链：原 final.csv 11 条 + build 脚本内其余有效链 + 本轮新搜 5 条
urls = [
    # 原 final.csv 11 条
    ("一个人开5个AI写代码我反而更累了17万星Orca为什么突然火了", "https://mp.weixin.qq.com/s?__biz=MzU5NjYyODkyNw==&mid=2247484053&idx=1&sn=ee6984320741f4eab71d94dffe500af3&chksm=ff133a3520d4d4e0d650defa3dcdc06ec9ab9c31d40a35da69d22226964ac09ecfb28d71a6cc#rd"),
    ("ORCA开源舰队编排器发布并行多编码Agent择优范式", "https://mp.weixin.qq.com/s?__biz=MzcwOTMwNjAxMQ==&mid=2247485014&idx=1&sn=c87a78329d82131d7b70fc2b410c11f0&chksm=f4a1aba585d2a1a2e2599896c156a84b68a794c64224ff03429913864d5f881d5e29a537733c#rd"),
    ("吐血推荐开源工具Orca让并行开发和代码评审变简单", "https://mp.weixin.qq.com/s?__biz=MzI0OTYzMDIwMg==&mid=2247484173&idx=1&sn=5b395e857e094f880fb4a4697b769520&chksm=e80f2e9c30f3b50ef6bf7bf1c7cff62e4fdcff49ca337915c7a155479b42a256f76162a796ee#rd"),
    ("终于有桌面版了ClaudeCodexCursor一个窗口全搞定", "https://mp.weixin.qq.com/s?__biz=Mzg2MDM4OTcxNg==&mid=2247581803&idx=2&sn=a00e1a59268a6b09a1de5f9596255a29&chksm=cfa66cf681281fdd3d9b2452f13a49b8f0fa3763a20583b875cb9f446606982f3a7a8e24fece#rd"),
    ("一个人带一支AI编程队Orca上手指南", "https://mp.weixin.qq.com/s?__biz=MzYzOTc2MTk1OA==&mid=2247483687&idx=1&sn=072e408276f6f5f31ea858d884f0cb69&chksm=f15bb13f39d44e8ae7b2bedd175a418ddc937c80859b052f9a9a63ea7e1f02d0b0728b61269d#rd"),
    ("GitHub30日涨4万星开源舰队让5个AI代理并行写代码", "https://mp.weixin.qq.com/s?__biz=MzA4NTQ1MDIxMg==&mid=2451931667&idx=1&sn=2d5bf2dd94e0761a1a68c7cf6568b19d&chksm=89f0dcae2c77062a8ea6cb2d80055c55667ef4ab47e009ab1b354503292cf4e622bcaffb9e7f#rd"),
    ("终于有桌面版了59kStar一个窗口全搞定短链", "https://mp.weixin.qq.com/s/NWLbrJ0cUas5JPNSJk8NfQ"),
    ("Orca和T3Code实测你到底该用哪个", "https://mp.weixin.qq.com/s?__biz=Mzg5MTIwMjA0NQ==&mid=2247485342&idx=1&sn=a30beeb39adca92d3997972a30843d17&chksm=ce0ef21e4f730bea0a8e23877bad26bfc072d1d37b6de7888fbe2232134f2e0e9f2178fe9009#rd"),
    ("Neon出方案Astra写代码三台电脑怎么管Agent深拆T3Code和Orca", "https://mp.weixin.qq.com/s?__biz=MzkwMDMwMzU4NA==&mid=2247484514&idx=1&sn=26dc28d8c2e3c928f0d5cc35a1a2f74c&chksm=c12abe80680e6e1fcabe85b36b7b01cdabb9fdea20f595b34c62ce43e46f7998fef6a543c4ef#rd"),
    ("从零搭一个多智能体编排器拆开T3Code和Orca的四层架构", "https://mp.weixin.qq.com/s?__biz=MzUzMzM5MjkyOA==&mid=2247485407&idx=1&sn=bdef6720adbc44111536a5a4f1bb3818&chksm=fb6ac9c44a40521998a7cdb0c7dfeeb7d759c5a33f226f8146f8f53294e52634bc3302bd4464#rd"),
    ("ADE智能体开发环境正在成为AI编程最热新战场", "https://mp.weixin.qq.com/s?__biz=MzIzMTgxNjg1Ng==&mid=2247483930&idx=1&sn=8869f22877fb42d4e4d87f56757a9369&chksm=e9d55a0f6c929a34b1c8d881435954e76ed9b85bf4467fe1865826065d502f639809eaaf8f2a#rd"),
    # 本轮新搜 5 条
    ("Orca小白向详细教程云电脑装好用自己的订阅并行跑编程智能体", "https://mp.weixin.qq.com/s?__biz=MzA4Nzc3NzkzNQ==&mid=2247486504&idx=1&sn=f57dfa1728ed154a1ed863a722bb6bb4&chksm=9188d1570b0c9911fda67ae7b5add4749e83525f7b5d689e125dc67f8446de281b9c58c97953#rd"),
    ("Github星标近10wOrca多智能体编程神器完整使用教程", "https://mp.weixin.qq.com/s?__biz=MzA5Mzc2NjI1Ng==&mid=2247485258&idx=1&sn=68785a8224c0822853f1b085fb5e4cbd&chksm=917ecae53fbb5b73b6beca82489744848a24eff48f439a3c51f578cb6c14682f3fe4ead8ffea#rd"),
    ("Orca多智能体工作台只当高级黑框6步配置从窗口调度员变指挥官", "https://mp.weixin.qq.com/s?__biz=MzIwNjQ3NzIwOA==&mid=2247486520&idx=1&sn=15cc26afd00aface627671ad0f7e292b&chksm=96bc67c8a1182e4a2c585b1c3d2f240940557f2ef7d8d5b2ab4115ca3cf683a0af9d78dd131e#rd"),
    ("一个人指挥一支AI程序员舰队11万星Orca重新定义写代码", "https://mp.weixin.qq.com/s?__biz=MzIwNjc2OTQyOQ==&mid=2247484227&idx=1&sn=42ab09080a02f7fcad677e761322086d&chksm=96604d0264467c4a2371d8119197fc853ec3a2f09b7687aa4c647c8237fe4dbf66d90362d94f#rd"),
    ("放弃传统IDE吧大厂都在用的ADE到底有多强", "https://mp.weixin.qq.com/s?__biz=MzkwNjcwNTIwOA==&mid=2247492766&idx=1&sn=8d26eea7865e04eff6c77d1a1a233fde&chksm=c13d135c109f6711781cd7d9d2fdc2bce5f3cacb576b980bdfc534705ee59183a59450511d01#rd"),
    ("Orca保姆级实战Worktree隔离Bots编排豆包ACP接入改装全流程", "https://mp.weixin.qq.com/s?__biz=MzkzNDY1NzQ0Mg==&mid=2247491386&idx=1&sn=d49254aac8c5b92bca96ec7b73bad438&chksm=c30de27aad07022a8808dab391dfb5911f152251302c68d1095424e86dcf3b29fc188056b5e8#rd"),
]

def norm(s):
    s = re.sub(r'https?://\S+', '', s or '')
    s = re.sub(r'[\s\xa0\W_]+', '', s.lower())
    return s

def fingerprint(url):
    m = re.search(r'__biz=([^&]+).*?mid=(\d+).*?sn=([0-9a-f]+)', url)
    if m:
        return '|'.join([m.group(1), m.group(2), m.group(3)])
    m2 = re.search(r'/s/([A-Za-z0-9_-]+)', url)
    return 'SHORT|' + (m2.group(1) if m2 else url)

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
    # 正文
    mc = re.search(r'id="js_content"[^>]*>(.*?)</div>\s*<(?:script|div class="rich_media_tool")', body, re.S)
    if not mc:
        mc = re.search(r'id="js_content"[^>]*>(.*)', body, re.S)
    content = ''
    if mc:
        raw = mc.group(1)
        txt = re.sub(r'<script.*?</script>', '', raw, flags=re.S)
        txt = re.sub(r'<style.*?</style>', '', txt, flags=re.S)
        txt = re.sub(r'<br\s*/?>', '\n', txt)
        txt = re.sub(r'</(p|section|div|h\d|li|blockquote)>', '\n', txt)
        txt = re.sub(r'<[^>]+>', '', txt)
        txt = html.unescape(txt)
        txt = re.sub(r'[ \t\xa0]+', ' ', txt)
        txt = re.sub(r'\n{3,}', '\n\n', txt).strip()
        content = txt
    # 发布时间
    mpt = re.search(r'var ct\s*=\s*["\']?(\d{10})', body) or re.search(r'var publish_time\s*=\s*["\']([^"\']+)', body)
    pub = mpt.group(1) if mpt else ''
    return title, nickname, content, expired, code, len(body), pub

existing = json.load(open(RUN + '/orca_folder_titles.json', encoding='utf-8'))['titles']
enorm = set(norm(t) for t in existing)

os.makedirs(MD_DIR, exist_ok=True)
results = []
for i, (src, url) in enumerate(urls, 1):
    title, nickname, content, expired, code, blen, pub = fetch(url)
    real = title or src
    status = 'OK' if (title and not expired and len(content) >= 300) else ('EXPIRED' if expired else ('THIN' if len(content) < 300 else 'NO_TITLE'))
    dup = 'DUP_FOLDER' if norm(real) in enorm else ''
    fp = fingerprint(url)
    results.append({'idx': i, 'src_title': src, 'title': real, 'nickname': nickname, 'url': url,
                    'status': status, 'dup': dup, 'fp': fp, 'body_len': blen, 'content_len': len(content),
                    'pub': pub, 'content': content})
    print('%2d %-8s %-11s content=%-6d %s' % (i, status, dup or '-', len(content), real[:40]))
    time.sleep(1.5)

# 批内去重 + 过滤
seen_fp, seen_title, final = set(), set(), []
for r in results:
    if r['status'] != 'OK' or r['dup']:
        continue
    if r['fp'] in seen_fp or norm(r['title']) in seen_title:
        r['status'] = 'DUP_BATCH'
        continue
    seen_fp.add(r['fp'])
    seen_title.add(norm(r['title']))
    final.append(r)

# 写 md 文件
manifest = []
for n, r in enumerate(final, 1):
    safe = re.sub(r'[\\/:*?"<>|\r\n]+', '_', r['title'])[:80]
    fname = '%02d_%s.md' % (n, safe)
    fpath = os.path.join(MD_DIR, fname)
    lines = ['# ' + r['title'], '', '- 原文：' + r['url'], '- 公众号：' + (r['nickname'] or '未知'), '']
    if r['pub']:
        lines += ['- 发布时间：' + r['pub'], '']
    lines += [r['content'], '']
    with open(fpath, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))
    r['md_file'] = fpath
    manifest.append(r)

json.dump(manifest, open(RUN + '/orca_md_manifest.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
json.dump(results, open(RUN + '/orca_md_all.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)

print('=' * 60)
print('候选 %d -> 可入库 %d，md目录 %s' % (len(urls), len(manifest), MD_DIR))
for r in manifest:
    print('  %-55s %d字' % (r['title'][:50], r['content_len']))
