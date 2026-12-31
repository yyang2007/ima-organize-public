#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
用途：标注台的本地落盘接收端（绕开被沙箱拦截的下载与剪贴板）
监听：http://127.0.0.1:52100  POST /save（body = CSV 文本）  GET /health
写入：data/gold/gold_60_blind.csv（写前 .bak_<时间>）
用法：python scripts/tools/gold_sink.py [--port 52100]
说明：只接受本机回环连接；序号越界拒绝写入；只校验不猜值。
`--blind` 指定目标表（默认金标准 60 条），holdout 批次用另一个端口指向自己的表：
  python scripts/tools/gold_sink.py --port 18081 --blind holdout_blind.csv
"""
import argparse, csv, io, json, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(r'<repo_root>')
BLIND = ROOT / 'data' / 'gold' / 'gold_60_blind.csv'  # 可被 --blind 覆盖
HEAD = ['序号', '标题', '一级夹(填①-⑦)', '二级夹(可留空/写不确定)', '备注']
CODES = set('①②③④⑤⑥⑦')


def save_csv(txt: str):
    rows = list(csv.DictReader(io.StringIO(txt)))
    if not rows:
        return {'ok': False, 'error': '空内容'}
    base = list(csv.DictReader(open(BLIND, encoding='utf-8-sig')))
    known = {r['序号'] for r in base}
    got = {}
    for r in rows:
        no = (r.get('序号') or '').strip()
        if not no:
            continue
        l1 = (r.get('一级夹(填①-⑦)') or '').strip()
        got[no] = {
            'l1': l1[0] if l1 and l1[0] in CODES else ('?' if l1 else ''),
            'l2': (r.get('二级夹(可留空/写不确定)') or '').strip(),
            'note': (r.get('备注') or '').strip(),
        }
    unknown = sorted(set(got) - known)
    if unknown:
        return {'ok': False, 'error': f'序号越界：{unknown[:5]}'}
    filled = sum(1 for v in got.values() if v['l1'])
    if not filled:
        return {'ok': False, 'error': '没有一条有标签'}

    bak = BLIND.with_suffix(f'.csv.bak_{time.strftime("%Y%m%d_%H%M%S")}')
    bak.write_bytes(BLIND.read_bytes())
    for r in base:
        v = got.get(r['序号'])
        if v:
            r['一级夹(填①-⑦)'] = v['l1']
            r['二级夹(可留空/写不确定)'] = v['l2']
            r['备注'] = v['note']
    with open(BLIND, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=HEAD)
        w.writeheader()
        w.writerows(base)
    return {'ok': True, 'rows': filled, 'path': str(BLIND), 'backup': bak.name}


class H(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'POST, GET, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')

    def do_OPTIONS(self):
        self.send_response(204); self._cors(); self.end_headers()

    def do_GET(self):
        body = json.dumps({'ok': True, 'endpoint': 'save'}).encode()
        self.send_response(200); self._cors()
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(n)
        try:
            txt = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            txt = raw.decode('utf-8', 'replace')
        try:
            res = save_csv(txt) if self.path.startswith('/save') else {'ok': False, 'error': 'unknown path'}
        except Exception as e:
            res = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
        body = json.dumps(res, ensure_ascii=False).encode()
        self.send_response(200); self._cors()
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers(); self.wfile.write(body)
        print(f'[sink] {res}', flush=True)

    def log_message(self, *a):
        pass


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=18080)
    ap.add_argument('--blind', default='gold_60_blind.csv',
                    help='目标表文件名（data/gold/ 下），越界序号按该表校验')
    a = ap.parse_args()
    BLIND = ROOT / 'data' / 'gold' / a.blind
    if not BLIND.exists():
        raise SystemExit(f'目标表不存在: {BLIND}')
    srv = ThreadingHTTPServer(('127.0.0.1', a.port), H)
    print(f'[sink] listening http://127.0.0.1:{a.port}  ->  {BLIND}', flush=True)
    srv.serve_forever()
