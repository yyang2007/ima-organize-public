#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
用途：把标注台里的标签落成 gold_60_blind.csv（绕开被预览面板拦截的下载）
只读：剪贴板（或 --text 指定文件）、data/gold/gold_60_blind.csv（取序号→标题对应）
写入：data/gold/gold_60_blind.csv（先备份 .bak_<时间>）
用法：
  python scripts/tools/gold_from_clip.py                 # 从剪贴板读
  python scripts/tools/gold_from_clip.py --text x.txt    # 从文件读（测试用）
  python scripts/tools/gold_from_clip.py --verify        # 只看当前表填了几条
支持两种输入，自动识别：
  ① 标注台「复制到剪贴板」给的 CSV 文本（表头含 序号）
  ② 浏览器控制台 copy(JSON.stringify(localStorage...)) 的 JSON（{"G001":{"l1":...}}）
"""
import argparse, csv, io, json, re, subprocess, sys, time
from pathlib import Path

ROOT = Path(r'<repo_root>')
BLIND = ROOT / 'data' / 'gold' / 'gold_60_blind.csv'
HEAD = ['序号', '标题', '一级夹(填①-⑦)', '二级夹(可留空/写不确定)', '备注']
CODES = set('①②③④⑤⑥⑦')


def clip_text():
    """读 Windows 剪贴板（PowerShell Get-Clipboard，UTF-8）。"""
    p = subprocess.run(['powershell', '-NoProfile', '-Command', 'Get-Clipboard -Raw'],
                       capture_output=True)
    if p.returncode != 0:
        raise SystemExit('读剪贴板失败：' + p.stderr.decode('utf-8', 'replace')[:200])
    for enc in ('utf-8-sig', 'utf-8', 'gbk'):
        try:
            return p.stdout.decode(enc)
        except UnicodeDecodeError:
            continue
    return p.stdout.decode('utf-8', 'replace')


def code_of(l1: str) -> str:
    """把「① AI编程与开发工具」或「①」归一成单字符代号；无法识别记 ?。"""
    s = (l1 or '').strip()
    if not s:
        return ''
    return s[0] if s[0] in CODES else '?'


def parse_csv_text(txt):
    rows = list(csv.DictReader(io.StringIO(txt)))
    out = {}
    for r in rows:
        no = (r.get('序号') or '').strip()
        if not no:
            continue
        out[no] = {'l1': code_of(r.get('一级夹(填①-⑦)')),
                   'l2': (r.get('二级夹(可留空/写不确定)') or '').strip(),
                   'note': (r.get('备注') or '').strip()}
    return out


def parse_json_text(txt):
    m = re.search(r'\{\s*"G\d', txt)
    i = m.start() if m else txt.find('{')
    j = txt.rfind('}')
    d = json.loads(txt[i:j + 1])
    out = {}
    for no, v in d.items():
        if not isinstance(v, dict):
            continue
        out[no] = {'l1': code_of(v.get('l1')), 'l2': (v.get('l2') or '').strip(),
                   'note': (v.get('note') or '').strip()}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--text', help='从文件读，不读剪贴板')
    ap.add_argument('--verify', action='store_true', help='只统计当前表填写情况')
    a = ap.parse_args()

    base = list(csv.DictReader(open(BLIND, encoding='utf-8-sig')))
    if a.verify:
        f = [r for r in base if (r.get('一级夹(填①-⑦)') or '').strip()]
        q = [r for r in f if r['一级夹(填①-⑦)'].strip().startswith('?')]
        print(f'已填 {len(f)}/{len(base)}，其中 ? {len(q)} 条')
        return

    txt = Path(a.text).read_text(encoding='utf-8-sig') if a.text else clip_text()
    txt = (txt or '').strip()
    if not txt:
        raise SystemExit('剪贴板是空的：先在标注台点「复制到剪贴板」，或导出后复制文件内容')

    try:
        # 判定：有「序号」列头走 CSV；否则若出现 {"G001":{"l1"... 形态走 JSON
        if '序号' in txt and txt.count(',') > txt.count(':'):
            got = parse_csv_text(txt)
            src = 'CSV 文本'
        elif txt.lstrip().startswith('{') or '"l1"' in txt:
            got = parse_json_text(txt)
            src = 'JSON(localStorage)'
        else:
            got = parse_csv_text(txt)
            src = 'CSV 文本(推断)'
    except Exception as e:
        raise SystemExit(f'解析失败（{e}）：开头 80 字 = {txt[:80]!r}')

    filled = {k: v for k, v in got.items() if v['l1']}
    if not filled:
        raise SystemExit(f'解析出 {len(got)} 行但没有一条有标签，检查列名是否被改动')

    # 序号必须对得上，否则拒绝写（防止串行）
    known = {r['序号'] for r in base}
    unknown = sorted(set(filled) - known)
    if unknown:
        raise SystemExit(f'序号不在盲标表内：{unknown[:8]}，疑似粘贴了别的表，已拒绝写入')

    bak = BLIND.with_suffix(f'.csv.bak_{time.strftime("%Y%m%d_%H%M%S")}')
    bak.write_bytes(BLIND.read_bytes())

    for r in base:
        v = filled.get(r['序号'])
        if v:
            r['一级夹(填①-⑦)'] = v['l1']
            r['二级夹(可留空/写不确定)'] = v['l2']
            r['备注'] = v['note']
    with open(BLIND, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=HEAD)
        w.writeheader()
        w.writerows(base)

    from collections import Counter
    c = Counter(r['一级夹(填①-⑦)'] for r in base if r['一级夹(填①-⑦)'])
    print(f'来源 {src}：解析 {len(got)} 行、有标签 {len(filled)} 行 → 已写入 {BLIND.name}')
    print(f'备份 {bak.name}')
    print('分布', dict(sorted(c.items(), key=lambda x: -x[1])))
    miss = [r['序号'] for r in base if not r['一级夹(填①-⑦)']]
    print(f'仍空 {len(miss)} 条' + (f'：{miss[:10]}' if miss else ''))


if __name__ == '__main__':
    main()
