#!/usr/bin/env python3
"""轮询微信读书扫码登录，成功后自动拉取书架公众号列表。"""
import json, os, time, urllib.request, urllib.parse

BASE = 'http://127.0.0.1:8001'
OUT = '<repo_root>/_automation_runs/2026-12-09'

def login():
    data = urllib.parse.urlencode({'username': os.environ.get('WEMP_ADMIN_USER', ''), 'password': os.environ.get('WEMP_ADMIN_PASS', '')}).encode()
    req = urllib.request.Request(BASE + '/api/v1/wx/auth/login', data=data,
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'}, method='POST')
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())['data']['access_token']

def get(path, token, post=False, body=None):
    headers = {'Authorization': 'Bearer ' + token}
    if post:
        headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(BASE + path, data=json.dumps(body or {}).encode(),
                                     headers=headers, method='POST')
    else:
        req = urllib.request.Request(BASE + path, headers=headers, method='GET')
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.loads(r.read().decode())

token = login()
print('login ok', flush=True)
deadline = time.time() + 290
last_msg = ''
success = False
while time.time() < deadline:
    try:
        d = get('/api/v1/wx/weread/qr/status', token)
        data = d.get('data', {})
        login_ok = data.get('login_status')
        msg = data.get('msg', '')
        if msg != last_msg:
            print(f'status: login_status={login_ok} msg={msg}', flush=True)
            last_msg = msg
        if login_ok:
            print('LOGIN_SUCCESS', flush=True)
            with open(OUT + '/weread_login_result.json', 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            success = True
            break
    except Exception as e:
        print('poll err:', str(e)[:120], flush=True)
    time.sleep(2)

if success:
    time.sleep(1)
    try:
        d = get('/api/v1/wx/weread/bookshelf', token, post=True, body={})
        with open(OUT + '/weread_bookshelf_after.json', 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        data = d.get('data', {})
        books = data.get('books', []) if isinstance(data, dict) else []
        mps = [b for b in books if str(b.get('bookId') or b.get('id') or '').startswith('MP_WXS_')]
        print(f'BOOKSHELF code={d.get("code")} books={len(books)} mp_count={len(mps)}', flush=True)
        for b in mps:
            print('  MP:', b.get('bookId') or b.get('id'), '|', b.get('title') or b.get('name'), flush=True)
    except Exception as e:
        print('bookshelf err:', str(e)[:200], flush=True)
else:
    print('TIMEOUT ~5min, no login', flush=True)
