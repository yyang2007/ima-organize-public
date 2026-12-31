#!/usr/bin/env python3
"""轮询微信读书扫码登录状态，成功后退出。"""
import json, os, subprocess, time, urllib.request, urllib.parse

BASE = 'http://127.0.0.1:8001'

def login():
    data = urllib.parse.urlencode({'username': os.environ.get('WEMP_ADMIN_USER', ''), 'password': os.environ.get('WEMP_ADMIN_PASS', '')}).encode()
    req = urllib.request.Request(BASE + '/api/v1/wx/auth/login', data=data,
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'}, method='POST')
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())['data']['access_token']

def status(token):
    req = urllib.request.Request(BASE + '/api/v1/wx/weread/qr/status',
                                 headers={'Authorization': 'Bearer ' + token}, method='GET')
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())

token = login()
print('login ok', flush=True)
deadline = time.time() + 300
last_msg = ''
while time.time() < deadline:
    try:
        d = status(token)
        data = d.get('data', {})
        login_ok = data.get('login_status')
        msg = data.get('msg', '')
        if msg != last_msg:
            print(f'status: login_status={login_ok} msg={msg}', flush=True)
            last_msg = msg
        if login_ok:
            print('LOGIN_SUCCESS data=' + json.dumps(data.get('data', {}), ensure_ascii=False)[:500], flush=True)
            with open('<repo_root>/_automation_runs/2026-12-09/weread_login_result.json', 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            break
    except Exception as e:
        print('poll err:', str(e)[:100], flush=True)
    time.sleep(3)
else:
    print('TIMEOUT 5min, no login', flush=True)
