#!/usr/bin/env python3
"""P0-1 结算：读回盲标表，算 P(标题可判)、规则一级精度、混淆矩阵，并按 ADR-0005 出决策。

用法：
  python gold_score.py                      # 只跑 A 轮（标题）
  python gold_score.py --body data/gold/gold_60_body.csv   # 附 B 轮（标题+正文），算 κ
"""
import argparse
import csv
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(r'<repo_root>')
GOLD = ROOT / 'data' / 'gold'
KBS = ['①', '②', '③', '④', '⑤', '⑥', '⑦']


def wilson(k, n, z=1.96):
    if not n:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - h) / d, (c + h) / d)


def kappa(pairs):
    """pairs: [(a, b)]，类别为一级夹代号或 '?'。"""
    n = len(pairs)
    if not n:
        return None
    po = sum(1 for a, b in pairs if a == b) / n
    ca = Counter(a for a, _ in pairs)
    cb = Counter(b for _, b in pairs)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / (n * n)
    return None if pe == 1 else (po - pe) / (1 - pe)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--blind', default=str(GOLD / 'gold_60_blind.csv'))
    ap.add_argument('--key', default=str(GOLD / 'gold_60_key.csv'))
    ap.add_argument('--body', default='')
    a = ap.parse_args()

    blind = list(csv.DictReader(open(a.blind, encoding='utf-8-sig')))
    key = {r['序号']: r for r in csv.DictReader(open(a.key, encoding='utf-8-sig'))}
    filled = [r for r in blind if (r.get('一级夹(填①-⑦)') or '').strip()]
    if not filled:
        raise SystemExit('盲标表还没填：一级夹列全空。填完再跑。')

    rows = []
    for r in filled:
        lab = r['一级夹(填①-⑦)'].strip()[:1]
        k = key.get(r['序号'], {})
        rows.append({'id': r['序号'], 'label': lab if lab in KBS else '?',
                     'pred': (k.get('规则预测一级') or '').strip()[:1],
                     'is_default': k.get('是否兜底') == '1', 'stratum': k.get('抽样一级', '')[:1]})

    n = len(rows)
    decidable = [x for x in rows if x['label'] != '?']
    p_dec = len(decidable) / n
    lo, hi = wilson(len(decidable), n)
    acc_n = len(decidable)
    acc_hit = sum(1 for x in decidable if x['pred'] == x['label'])
    acc = acc_hit / acc_n if acc_n else 0.0
    alo, ahi = wilson(acc_hit, acc_n)

    per = defaultdict(lambda: {'n': 0, 'dec': 0, 'hit': 0})
    for x in rows:
        s = x['stratum'] or '?'
        per[s]['n'] += 1
        if x['label'] != '?':
            per[s]['dec'] += 1
            per[s]['hit'] += 1 if x['pred'] == x['label'] else 0

    conf = Counter((x['label'], x['pred']) for x in decidable)

    out = {'n': n, 'decidable': len(decidable), 'p_decidable': round(p_dec, 3),
           'p_ci95': [round(lo, 3), round(hi, 3)],
           'rule_acc_on_decidable': round(acc, 3), 'acc_ci95': [round(alo, 3), round(ahi, 3)],
           'per_stratum': {k: v for k, v in sorted(per.items())},
           'confusion': {f'{k[0]}->{k[1]}': v for k, v in conf.most_common()}}

    if a.body:
        body = {r['序号']: (r.get('一级夹(填①-⑦)') or '').strip()[:1]
                for r in csv.DictReader(open(a.body, encoding='utf-8-sig'))}
        pairs = [(x['label'], body.get(x['id'], '?')) for x in rows if x['label'] != '?']
        out['kappa_AB'] = None if not pairs else round(kappa(pairs) or 0, 3)
        out['n_body'] = len(pairs)

    # ---- ADR-0005 决策 ----
    dec = []
    if out.get('kappa_AB') is not None and out['kappa_AB'] < 0.6:
        dec.append('STOP：κ<0.6，先修判据定义，不进入精度验收')
    else:
        if p_dec < 0.60:
            dec.append('架构分支：P(可判)<0.60 → 关键词不适配，转正文/向量方案，本轮只保留兜底+人工')
        elif p_dec <= 0.85:
            dec.append('目标 0.75：P(可判) 在 0.60–0.85，一级精度目标 75%，样本扩到 200 收紧区间')
        else:
            dec.append('目标 0.90：P(可判)>0.85，一级精度目标 90%，验收 n≥35')
        gap = p_dec - acc
        dec.append('规则差距 %+0.3f → %s' % (gap, '先改规则表达（覆盖/歧义），架构不动'
                                             if gap > 0.20 else '已接近信息上限，继续加词的边际收益低'))
        low = [k for k, v in per.items() if v['dec'] and v['dec'] / v['n'] < 0.40]
        if low:
            dec.append('分夹告警：%s 可判率 <0.40，按 ADR 单列处理（多为需正文才知归属）' % '/'.join(low))
    out['decision'] = dec

    (GOLD / 'gold_report.json').write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps({k: v for k, v in out.items() if k != 'confusion'}, ensure_ascii=False, indent=1))
    print('混淆矩阵（标签->预测）:', dict(conf.most_common(10)))
    print('决策:')
    for d in dec:
        print('  -', d)


if __name__ == '__main__':
    main()
