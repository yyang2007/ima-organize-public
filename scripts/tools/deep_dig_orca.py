# -*- coding: utf-8 -*-
import sqlite3, json, re, html as H

RUN = '<repo_root>/_automation_runs/2026-12-12'

def norm(s):
    s = re.sub(r'https?://\S+', '', (s or '').lower())
    return re.sub(r'[\s\xa0\W_]+', '', s)

def clean(h):
    if not h:
        return ''
    h = re.sub(r'<script.*?</script>', '', h, flags=re.S)
    h = re.sub(r'<style.*?</style>', '', h, flags=re.S)
    h = re.sub(r'<br\s*/?>', '\n', h)
    h = re.sub(r'</(p|section|div|h\d|li)>', '\n', h)
    h = re.sub(r'<[^>]+>', '', h)
    h = H.unescape(h)
    return re.sub(r'\n{3,}', '\n\n', h).strip()

have = set(json.load(open(RUN + '/orca_have_norm.json', encoding='utf-8')))
db = '<session_dir>/we-mp-rss/data/db.db'
con = sqlite3.connect(db)
rows = con.execute("select title,content_html,content,url,publish_time from articles").fetchall()

cands = []
for title, ch, ct, url, pt in rows:
    if not title:
        continue
    body = clean(ch) or clean(ct) or ''
    low = (title + ' ' + body).lower()
    norca = low.count('orca')
    in_title = ('orca' in title.lower() or 'worktree' in title.lower()
                or ('豆包' in title and 'acp' in title.lower()))
    if not (in_title or norca >= 3):
        continue
    if len(body) < 500:
        continue
    k = norm(title)
    if not k or k in have:
        continue
    cands.append({'title': title, 'body': body, 'norca': norca,
                  'inTitle': in_title, 'url': url or '', 'pub': pt or ''})

print('本地强相关+带正文+未入库=', len(cands))
best = {}
for c in cands:
    k = norm(c['title'])
    if k not in best or len(c['body']) > len(best[k]['body']):
        best[k] = c
print('批内去重后=', len(best))
for c in sorted(best.values(), key=lambda x: -x['norca'])[:80]:
    print('  orca=%-3d len=%-6d %s' % (c['norca'], len(c['body']), c['title'][:50]))
json.dump(list(best.values()), open(RUN + '/orca_deep_candidates.json', 'w', encoding='utf-8'),
          ensure_ascii=False)
