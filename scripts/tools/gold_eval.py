#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
用途：用金标准 60 条给任意规则表打分（零 API 调用）
只读：data/gold/gold_60_key.csv、gold_60_blind.csv、label_revision.json、指定规则 JSON
写入：无（--json 时只打印）
用法：
  python scripts/tools/gold_eval.py                        # 评当前 classify_rules.json，原始标签
  python scripts/tools/gold_eval.py --labels revised       # 用修订标签
  python scripts/tools/gold_eval.py --rules data/gold/candidate_rules_v6.json
  python scripts/tools/gold_eval.py --backlog              # 追加：历史 384 条兜底率变化
说明：匹配口径经规则路由 module（rule_router）取得，不再保留自有归一化与匹配。
"""
import argparse, csv, json, math, sys
import rule_router as rr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GOLD = ROOT / 'data' / 'gold'
DEF_RULES = ROOT / 'scripts' / 'monitor' / 'classify_rules.json'


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - h) / d, (c + h) / d)


def load_labels(which, gold_dir):
    bl = {r['序号']: r for r in csv.DictReader(open(gold_dir / 'gold_60_blind.csv', encoding='utf-8-sig'))}
    lab = {no: (r['一级夹(填①-⑦)'] or '').strip()[:1] for no, r in bl.items()}
    if which == 'revised':
        rev = json.loads((gold_dir / 'label_revision.json').read_text(encoding='utf-8'))
        for x in rev['revisions']:
            if x['id'] in lab:
                lab[x['id']] = x['to']
    return bl, lab


def fixture_error(message):
    print(f'GOLD_FIXTURE_ERROR: {message}', file=sys.stderr)
    return 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', default=str(ROOT), help='仓库根目录（默认按脚本位置解析）')
    ap.add_argument('--rules', default='scripts/monitor/classify_rules.json')
    ap.add_argument('--gold', default='data/gold', help='金标准目录')
    ap.add_argument('--labels', choices=['raw', 'revised'], default='raw')
    ap.add_argument('--backlog', action='store_true')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args()

    root = Path(a.root).resolve()
    gold_dir = Path(a.gold)
    if not gold_dir.is_absolute():
        gold_dir = root / gold_dir
    rules_path = Path(a.rules)
    if not rules_path.is_absolute():
        rules_path = root / rules_path

    for path, label in ((rules_path, 'rules'), (gold_dir / 'gold_60_key.csv', 'gold key'),
                        (gold_dir / 'gold_60_blind.csv', 'gold blind')):
        if not path.exists():
            return fixture_error(f'{label} missing: {path}')
    try:
        cfg = rr.load_rules(rules_path)
    except Exception as exc:
        return fixture_error(f'rules unreadable: {rules_path}: {exc}')
    if not isinstance(cfg, dict) or not isinstance(cfg.get('rules'), list) or not cfg['rules']:
        return fixture_error(f'rules EMPTY: {rules_path}')
    try:
        bl, lab = load_labels(a.labels, gold_dir)
        key = {r['序号']: r for r in csv.DictReader(open(gold_dir / 'gold_60_key.csv', encoding='utf-8-sig'))}
    except Exception as exc:
        return fixture_error(f'gold unreadable: {gold_dir}: {exc}')
    if not bl or not key:
        return fixture_error(f'gold EMPTY: {gold_dir}')

    rows, hit = [], 0
    for no in sorted(key):
        pred, kw = rr.route(bl[no]['标题'], cfg, with_kw=True)
        p = pred.split('||')[0].strip()[:1]
        rows.append({'id': no, 'title': bl[no]['标题'], 'label': lab[no], 'pred': p,
                     'target': pred, 'kw': kw})
        hit += (p == lab[no])

    n = len(rows)
    fb = sum(1 for r in rows if r['target'] == cfg['default_target'])
    fb_bad = sum(1 for r in rows if r['target'] == cfg['default_target'] and r['label'] != '⑥')
    per = {}
    for r in rows:
        d = per.setdefault(r['label'], {'n': 0, 'hit': 0})
        d['n'] += 1
        d['hit'] += (r['pred'] == r['label'])

    res = {
        'rules': rules_path.name, 'rules_version': cfg.get('version'), 'labels': a.labels,
        'n': n, 'hit': hit, 'acc': round(hit / n, 3),
        'acc_ci95': [round(x, 3) for x in wilson(hit, n)],
        'fallback_n': fb, 'fallback_ratio': round(fb / n, 3),
        'fallback_wrong': fb_bad,
        'per_label': {k: {'n': v['n'], 'hit': v['hit'], 'acc': round(v['hit'] / v['n'], 3)}
                      for k, v in sorted(per.items())},
    }
    if a.backlog:
        bk = root / 'outputs' / '未分类_残留归位_2026-12-12_v4.csv'
        if bk.exists():
            rb = list(csv.DictReader(open(bk, encoding='utf-8-sig')))
            f = sum(1 for r in rb if rr.route(r['标题'], cfg, with_kw=True)[0] == cfg['default_target'])
            res['backlog'] = {'n': len(rb), 'fallback_n': f, 'fallback_ratio': round(f / len(rb), 3)}

    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return

    print(f"规则 {res['rules']} v{res['rules_version']} / 标签 {a.labels}")
    print(f"精度 {hit}/{n} = {res['acc']}  CI95 [{res['acc_ci95'][0]}, {res['acc_ci95'][1]}]")
    print(f"落兜底 {fb} 条（{res['fallback_ratio']}），其中误收 {fb_bad} 条")
    if 'backlog' in res:
        b = res['backlog']
        print(f"历史 backlog {b['n']} 条：兜底 {b['fallback_n']}（{b['fallback_ratio']}）")
    print('分夹：', ' '.join(f"{k} {v['hit']}/{v['n']}" for k, v in res['per_label'].items()))
    bad = [r for r in rows if r['pred'] != r['label']]
    print(f'\n错判 {len(bad)} 条：')
    for r in bad:
        print(f"  {r['id']} 真{r['label']} 判{r['pred']}  ←{r['kw'] or '兜底'}  {r['title'][:46]}")


if __name__ == '__main__':
    sys.exit(main())
