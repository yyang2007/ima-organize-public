import sqlite3, csv, re

DB = r'<session_dir>\we-mp-rss\data\db.db'
conn = sqlite3.connect(DB)

rows = list(csv.DictReader(open(r'<repo_root>/outputs/微信公众平台空壳11条_URL清单.csv', encoding='utf-8-sig')))
bare_url = 'https://mp.weixin.qq.com/s?__biz=MzU2MTEzMjY4OQ==&mid=2247486982&idx=1'
targets = [(r['media_id'], r['url'], '空壳') for r in rows]
targets.append(('', bare_url, '裸URL'))

SEL = "select id,title,url,length(content),length(content_html),length(description),description from articles"
out = []
for mid, url, kind in targets:
    q = None
    sn = re.search(r'sn=([0-9a-f]+)', url)
    m = re.search(r'__biz=([^&]+).*?mid=(\d+)&idx=(\d+)', url)
    biz = m.group(1) if m else ''
    midx = m.group(2) if m else ''
    idx = m.group(3) if m else ''
    if sn:
        q = conn.execute(SEL + " where url like ? limit 1", ('%' + sn.group(1) + '%',)).fetchone()
    if not q and midx:
        q = conn.execute(SEL + " where url like ? limit 1", (f'%mid={midx}%idx={idx}%',)).fetchone()
    if not q and midx:
        q = conn.execute(SEL + " where url like ? limit 1", (f'%mid={midx}%',)).fetchone()
    if q:
        rec = {'kind': kind, 'ima_mid': mid[-24:], 'db_id': q[0], 'db_title': (q[1] or '')[:70],
               'db_url': (q[2] or '')[:140], 'content_len': q[3] or 0, 'html_len': q[4] or 0,
               'desc_len': q[5] or 0, 'desc': (q[6] or '')[:80]}
    else:
        rec = {'kind': kind, 'ima_mid': mid[-24:], 'db_id': None, 'db_title': '【DB无记录】',
               'db_url': url[:140], 'content_len': 0, 'html_len': 0, 'desc_len': 0, 'desc': ''}
    out.append(rec)
    print(f"[{kind}] {rec['ima_mid']} | DB标题={rec['db_title']} | 正文={rec['content_len']}/{rec['html_len']} 摘要={rec['desc_len']}")
    print(f"    DB url: {rec['db_url']}")

with open(r'<repo_root>/outputs/最终12条_DB对照_2026-12-10.csv', 'w', encoding='utf-8-sig', newline='') as f:
    w = csv.DictWriter(f, fieldnames=list(out[0].keys()))
    w.writeheader()
    w.writerows(out)
print('\n已导出 outputs/最终12条_DB对照_2026-12-10.csv')
conn.close()
