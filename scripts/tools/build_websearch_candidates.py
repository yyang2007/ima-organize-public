# -*- coding: utf-8 -*-
"""汇总 WebSearch 命中的微信永久链，抓真实标题验证，与专题夹现有标题去重，产出候选清单。不写 IMA。"""
import json, re, subprocess, time, csv

RUN = '<repo_root>/_automation_runs/2026-12-12'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'

# WebSearch 命中的微信永久链（带参链 __biz&mid&idx&sn 或短链 s/xxxx）
candidates = [
    {"src_title": "一个人开5个AI写代码我反而更累了17万星的Orca为什么突然火了", "url": "https://mp.weixin.qq.com/s?__biz=MzU5NjYyODkyNw==&mid=2247484053&idx=1&sn=ee6984320741f4eab71d94dffe500af3&chksm=ff133a3520d4d4e0d650defa3dcdc06ec9ab9c31d40a35da69d22226964ac09ecfb28d71a6cc#rd"},
    {"src_title": "一个窗口并排跑30个AI编码智能体Orca开源", "url": "https://mp.weixin.qq.com/s?__biz=MzE5ODYxMzc2Mg==&mid=2247501076&idx=1&sn=f483a8bbc9f1454330f849d2645c46e5&chksm=970e5ecc3eb81ec817662b1eaace29876d73eefd2ce1a38338f522cd4e582b22798c5d5013a9#rd"},
    {"src_title": "ORCA开源舰队编排器发布并行多编码Agent择优范式落地", "url": "https://mp.weixin.qq.com/s?__biz=MzcwOTMwNjAxMQ==&mid=2247485014&idx=1&sn=c87a78329d82131d7b70fc2b410c11f0&chksm=f4a1aba585d2a1a2e2599896c156a84b68a794c64224ff03429913864d5f881d5e29a537733c#rd"},
    {"src_title": "一个人指挥一群AI写代码169万Star的Orca到底强在哪", "url": "https://mp.weixin.qq.com/s?__biz=MzI0NTMwMjg5NA==&mid=2247485075&idx=1&sn=0febca6534ab8a9975eb76282e7c87b3&chksm=e85ff999e4d983425a35863a6ab23794f7572126800a16f1dcde616b9ce44d54bc4ff0a4519d#rd"},
    {"src_title": "吐血推荐开源工具Orca让并行开发和代码评审变得简单", "url": "https://mp.weixin.qq.com/s?__biz=MzI0OTYzMDIwMg==&mid=2247484173&idx=1&sn=5b395e857e094f880fb4a4697b769520&chksm=e80f2e9c30f3b50ef6bf7bf1c7cff62e4fdcff49ca337915c7a155479b42a256f76162a796ee#rd"},
    {"src_title": "Orca上手全流程自带订阅进去三十分钟让几个agent并排写代码", "url": "https://mp.weixin.qq.com/s?__biz=MzcwMTI5NTA2NA==&mid=2247487136&idx=1&sn=0f9a0197e92c87c620e4f18f9e9af067&chksm=f580964dea23bdc08f5ed662946e88dd3a555b465c58080f7c3eaee40fe173ac22d47ff353d6#rd"},
    {"src_title": "Orca上手指南把ClaudeCodeCodex和网页预览放进同一个工作台", "url": "https://mp.weixin.qq.com/s?__biz=Mzk4ODA5ODkzNQ==&mid=2247485600&idx=1&sn=58793f682a165419f704703a293b446a&chksm=c468d11ab5feedb3e0db09c06907a19566356304b4462299402fd17b9f3fc234ca396d522e69#rd"},
    {"src_title": "终于有桌面版了ClaudeCodexCursor一个窗口全搞定", "url": "https://mp.weixin.qq.com/s?__biz=Mzg2MDM4OTcxNg==&mid=2247581803&idx=2&sn=a00e1a59268a6b09a1de5f9596255a29&chksm=cfa66cf681281fdd3d9b2452f13a49b8f0fa3763a20583b875cb9f446606982f3a7a8e24fece#rd"},
    {"src_title": "一个人带一支AI编程队Orca上手指南", "url": "https://mp.weixin.qq.com/s?__biz=MzYzOTc2MTk1OA==&mid=2247483687&idx=1&sn=072e408276f6f5f31ea858d884f0cb69&chksm=f15bb13f39d44e8ae7b2bedd175a418ddc937c80859b052f9a9a63ea7e1f02d0b0728b61269d#rd"},
    {"src_title": "GitHub30日涨4万星这个开源舰队让5个AI代理并行写代码", "url": "https://mp.weixin.qq.com/s?__biz=MzA4NTQ1MDIxMg==&mid=2451931667&idx=1&sn=2d5bf2dd94e0761a1a68c7cf6568b19d&chksm=89f0dcae2c77062a8ea6cb2d80055c55667ef4ab47e009ab1b354503292cf4e622bcaffb9e7f#rd"},
    {"src_title": "Orca保姆级实战Worktree隔离Bots编排豆包ACP接入改装全流程", "url": "https://mp.weixin.qq.com/s?__biz=MzkzNDY1NzQ0Mg==&mid=2247491386&idx=1&sn=d49254aac8c5b92bca96ec7b73bad438&chksm=c30de27aad07022a8808dab391dfb5911f152251302c68d1095424e86dcf3b29fc188056b5e8#rd"},
    {"src_title": "终于有桌面版了59kStarClaudeCodexCursor一个窗口全搞定短链", "url": "https://mp.weixin.qq.com/s/NWLbrJ0cUas5JPNSJk8NfQ"},
    {"src_title": "Orca6步搭建跨模型AIAgent战队实战手册5项必改避坑配置多Bot架构", "url": "https://mp.weixin.qq.com/s?__biz=MzU0MjAxNDkzMA==&mid=2247485438&idx=1&sn=b5fc22dfa072ca92d13eeb0cc15e1ba3&chksm=fadc6fa9185efda29229d800d57f80708f7dc059c26550cf664965667303f62644be1d21da29#rd"},
    {"src_title": "Orca多AiCodingAgent并行开发", "url": "https://mp.weixin.qq.com/s?__biz=MzA3MDkzNjM3MA==&mid=2455679394&idx=1&sn=f6fc9f04c52fd6703fc3dffc20134519&chksm=8947bb96247a83eae19f99b6ff2f00012a61b6c1cddacb400abb7eb0104acf69dc932a18a3a4#rd"},
    {"src_title": "Orca和T3Code实测你到底该用哪个", "url": "https://mp.weixin.qq.com/s?__biz=Mzg5MTIwMjA0NQ==&mid=2247485342&idx=1&sn=a30beeb39adca92d3997972a30843d17&chksm=ce0ef21e4f730bea0a8e23877bad26bfc072d1d37b6de7888fbe2232134f2e0e9f2178fe9009#rd"},
    {"src_title": "Neon出方案Astra写代码三台电脑怎么管Agent深拆T3Code和Orca", "url": "https://mp.weixin.qq.com/s?__biz=MzkwMDMwMzU4NA==&mid=2247484514&idx=1&sn=26dc28d8c2e3c928f0d5cc35a1a2f74c&chksm=c12abe80680e6e1fcabe85b36b7b01cdabb9fdea20f595b34c62ce43e46f7998fef6a543c4ef#rd"},
    {"src_title": "从零搭一个多智能体编排器拆开T3Code和Orca的四层架构", "url": "https://mp.weixin.qq.com/s?__biz=MzUzMzM5MjkyOA==&mid=2247485407&idx=1&sn=bdef6720adbc44111536a5a4f1bb3818&chksm=fb6ac9c44a40521998a7cdb0c7dfeeb7d759c5a33f226f8146f8f53294e52634bc3302bd4464#rd"},
    {"src_title": "ADE智能体开发环境正在成为AI编程最热的新战场", "url": "https://mp.weixin.qq.com/s?__biz=MzIzMTgxNjg1Ng==&mid=2247483930&idx=1&sn=8869f22877fb42d4e4d87f56757a9369&chksm=e9d55a0f6c929a34b1c8d881435954e76ed9b85bf4467fe1865826065d502f639809eaaf8f2a#rd"},
    {"src_title": "Orca真好用啊可以把ClaudeCode和Codex装进一个Agent联动", "url": "https://mp.weixin.qq.com/s?__biz=MzUxNzAzMTU4OQ==&mid=2247489278&idx=1&sn=a820af099e66c2fe14b3c0a92eb00f38&chksm=f807e7467d80d0bcc3956a1771b0f2f7946fe0dc612d46398997429ae1345370218abab58650#rd"},
    {"src_title": "把ClaudeCodex和Gemini放进同一个免费工作台Orca从0到1实战指南", "url": "https://mp.weixin.qq.com/s?__biz=Mzg3MjkwMzM3NA==&mid=2247492376&idx=1&sn=00ea875271add03ebf2167b29ba5124f&chksm=cffed16a3146f010ec8b2d34e02551eb0923466eece023070c39e44e632feb65e5c45422ac4e#rd"},
    {"src_title": "把ClaudeCodexCursor全收编14万星MIT开源AgentIDEOrca全解析", "url": "https://mp.weixin.qq.com/s?__biz=MzcwODUyODI1OQ==&mid=2247483681&idx=1&sn=06097e6422f947bf2c0ca74a3640a9c9&chksm=f4d96ebbf48e2dd3e4ab5d52db797383f01002d4e67e3ceb8c76b886cc4ffcfc24723972e2e9#rd"},
]

def norm(s):
    s = re.sub(r'https?://\S+', '', s or '')
    s = re.sub(r'[\s\W_]+', '', s.lower())
    return s

def fingerprint(url):
    m = re.search(r'__biz=([^&]+).*?mid=(\d+).*?sn=([0-9a-f]+)', url)
    if m:
        return '|'.join([m.group(1), m.group(2), m.group(3)])
    m2 = re.search(r'/s/([A-Za-z0-9_-]+)', url)
    return 'SHORT|' + (m2.group(1) if m2 else url)

def fetch(url):
    p = subprocess.run(['curl', '-s', '-L', '-o', '-', '-w', '\n__CODE__%{http_code}', '-A', UA, '--max-time', '25', url],
                       capture_output=True, text=True, encoding='utf-8', errors='replace')
    out = p.stdout or ''
    body = out.split('\n__CODE__')[0]
    code = out[out.find('__CODE__') + 8:].strip() if '__CODE__' in out else ''
    m = re.search(r"var msg_title\s*=\s*['\"]([^'\"]+)", body) or re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)', body)
    title = m.group(1).strip() if m else ''
    expired = any(k in body for k in ['链接已过期', '环境异常', '参数错误', '该内容已被发布者删除', '此内容因违规无法查看'])
    return title, expired, code, len(body)

existing = json.load(open(RUN + '/orca_folder_titles.json', encoding='utf-8'))['titles']
enorm = set(norm(t) for t in existing)

results = []
for i, c in enumerate(candidates, 1):
    title, expired, code, blen = fetch(c['url'])
    real = title or c['src_title']
    status = 'OK' if (title and not expired) else ('EXPIRED' if expired else ('NO_TITLE' if not title else 'BLOCKED'))
    dup = 'DUP_FOLDER' if norm(real) in enorm else ''
    results.append({'idx': i, 'title': real, 'src_title': c['src_title'], 'url': c['url'],
                    'status': status, 'code': code, 'body_len': blen, 'dup': dup, 'fp': fingerprint(c['url'])})
    print('%2d %-9s %-11s len=%-8d %s' % (i, status, dup or '-', blen, real[:42]))
    time.sleep(2)

# 批内去重：先按有效性+未在夹内过滤，再按指纹/标题去重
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

json.dump(results, open(RUN + '/orca_websearch_all.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
json.dump(final, open(RUN + '/orca_websearch_final.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
with open(RUN + '/orca_websearch_final.csv', 'w', encoding='utf-8-sig', newline='') as f:
    w = csv.DictWriter(f, fieldnames=['title', 'url'])
    w.writeheader()
    for r in final:
        w.writerow({'title': r['title'], 'url': r['url']})

print('=' * 60)
print('候选 %d 条 -> 可补入 %d 条' % (len(candidates), len(final)))
for r in final:
    print('  NEW', r['title'][:50])
