#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""spec28 #30 证据产物：混淆矩阵 + 错分清单（可复算，带 事实/推断/无法确认 标注）。

只读 --rules / --gold / --holdout；写入 --out 目录（默认 data/gold/spec28_evidence）。
不写 IMA / state / 生产规则表；不改冻结的 holdout_key.csv / holdout_blind.csv。

产物（同输入重跑字节一致）：
  - confusion_matrix_60.json / .csv   一级夹混淆矩阵（行=盲标一级，列=预测一级）
  - misclassification_60.csv          错分清单（逐条带来源文件与位置、证据等级）
  - holdout_status.json               正式 holdout 可得性与结算状态（未填盲标→无法确认）
  - spec28_gold_report.json / .md     汇总：门槛判定 + 事实/推断/无法确认

复算：
  python scripts/tools/spec28_gold_report.py --root "<worktree>" \
      --rules data/gold/spec28_topic_rules_candidate.json
"""
import argparse
import csv
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts' / 'tools'))
import rule_router as rr  # noqa: E402
from _spec28_io import rules_sha as _rules_sha  # noqa: E402
from _spec28_gates import self_test as gate_self_test, summarize  # noqa: E402

CODES = ['①', '②', '③', '④', '⑤', '⑥', '⑦']


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - h) / d, (c + h) / d)


def _resolve(root, p):
    path = Path(p)
    return path if path.is_absolute() else root / path


def _rel_posix(path, root):
    """来源文件相对仓库根的 posix 路径（便于跨机复算）。"""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except Exception:
        return path.as_posix()


def _first_key_rules_sha(key_index):
    """从冻结 key 首行取规则 sha；拆开链式取值，缺行时返回空串。"""
    first_row = next(iter(key_index.values()), None)
    if not first_row:
        return ''
    return first_row.get('规则sha', '')


def _csv_rows_with_line(path):
    """返回 [(行号, dict)]；行号=文件物理行号(header 为第 1 行，数据从 2 开始)。"""
    with open(path, encoding='utf-8-sig', newline='') as f:
        rdr = csv.DictReader(f)
        return [(i + 2, r) for i, r in enumerate(rdr)]


def compute_60(rules_path, gold_dir, labels='revised'):
    cfg = rr.load_rules(rules_path)
    blind_path = gold_dir / 'gold_60_blind.csv'
    key_path = gold_dir / 'gold_60_key.csv'
    rev_path = gold_dir / 'label_revision.json'

    blind = _csv_rows_with_line(blind_path)
    key_rows = _csv_rows_with_line(key_path)
    key = {r['序号']: r for _, r in key_rows}
    key_line = {r['序号']: ln for ln, r in key_rows}
    blind_line = {r['序号']: ln for ln, r in blind}

    raw_lab = {r['序号']: (r.get('一级夹(填①-⑦)') or '').strip()[:1] for _, r in blind}
    lab = dict(raw_lab)
    revised_from = {}
    if labels == 'revised' and rev_path.exists():
        rev = json.loads(rev_path.read_text(encoding='utf-8'))
        for x in rev.get('revisions', []):
            if x['id'] in lab:
                revised_from[x['id']] = raw_lab.get(x['id'], '')
                lab[x['id']] = x['to']

    topic_targets = {r['target'] for r in cfg.get('rules', [])
                     if int(r.get('priority', 0) or 0) > 0}

    rows = []
    for _ln, bl in blind:
        no = bl['序号']
        title = bl['标题']
        # 单次路由同时拿到 target / 命中词 / 命中规则，避免 route + _matched_rule 两遍遍历
        pred, kw, rule = rr.route_detail(title, cfg)
        p_l1 = pred.split('||')[0].strip()[:1]
        p_l2 = pred.split('||', 1)[1].strip() if '||' in pred else ''
        label = lab.get(no, '')
        is_topic_hit = bool(rule) and rule['target'] in topic_targets \
            and int(rule.get('priority', 0) or 0) > 0
        rows.append({
            'id': no, 'title': title, 'label': label if label in CODES else '?',
            'raw_label': raw_lab.get(no, ''), 'revised_from': revised_from.get(no, ''),
            'pred_l1': p_l1, 'pred_l2': p_l2, 'pred_target': pred, 'kw': kw or '',
            'is_topic_hit': is_topic_hit,
            'is_default': bool(cfg.get('default_target') and pred == cfg['default_target']),
            'media_id': key.get(no, {}).get('media_id', ''),
            'key_source': key.get(no, {}).get('来源', ''),
            'blind_file': _rel_posix(blind_path, ROOT_ROOT[0]),
            'blind_line': blind_line.get(no, ''),
            'key_file': _rel_posix(key_path, ROOT_ROOT[0]),
            'key_line': key_line.get(no, ''),
        })
    return cfg, rows


ROOT_ROOT = [ROOT]  # 由 main 覆盖为 --root，供来源路径相对化


def confusion(rows):
    dec = [r for r in rows if r['label'] in CODES]
    m = {a: {b: 0 for b in CODES} for a in CODES}
    for r in dec:
        if r['pred_l1'] in CODES:
            m[r['label']][r['pred_l1']] += 1
    return m, dec


def score_block(rows):
    m, dec = confusion(rows)
    n = len(dec)
    hit = sum(1 for r in dec if r['pred_l1'] == r['label'])
    lo, hi = wilson(hit, n)
    return {
        'n': n, 'hit': hit, 'acc': round(hit / n, 3) if n else None,
        'wilson95': [round(lo, 3), round(hi, 3)],
        'wilson_lower': round(lo, 3),
        'confusion': m,
    }


def self_test():
    """自检：共享四类故障探针 + 三门槛汇总的领域探针。"""
    honest = summarize([
        {'code': 'A', 'verdict': 'PASS'},
        {'code': 'B', 'verdict': '无法确认'},
        {'code': 'C', 'verdict': 'PASS'},
    ])
    extra = [
        ('GOLD_HONEST_INCOMPLETE_PRESERVED',
         honest['verdict'] == 'INCOMPLETE', f"verdict={honest['verdict']}"),
        ('GOLD_GATE_A_FAIL_IS_RED',
         summarize([{'code': 'A', 'verdict': 'FAIL'}])['verdict'] == 'FAIL', 'gate A FAIL'),
        ('GOLD_WARN_FAITHFUL',
         summarize([{'code': 'A', 'verdict': 'PASS', 'output': 'WARN=596'}])['warn_count'] == 596,
         'WARN=596 reaches summary'),
        ('GOLD_SKIP_NOT_GREEN',
         summarize([{'code': 'B', 'verdict': 'SKIP'}])['verdict'] == 'FAIL', 'SKIP is red'),
    ]
    return gate_self_test(extra)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--self-test', action='store_true',
                    help='内置故障注入自检（正常绿、四类故障红）')
    ap.add_argument('--root', default=str(ROOT), help='仓库根目录')
    ap.add_argument('--rules', default='data/gold/spec28_topic_rules_candidate.json')
    ap.add_argument('--gold', default='data/gold')
    ap.add_argument('--holdout', default='data/gold')
    ap.add_argument('--out', default='data/gold/spec28_evidence')
    ap.add_argument('--labels', choices=['raw', 'revised'], default='revised')
    a = ap.parse_args()
    if a.self_test:
        return self_test()

    root = Path(a.root).resolve()
    ROOT_ROOT[0] = root
    rules_path = _resolve(root, a.rules)
    gold_dir = _resolve(root, a.gold)
    hold_dir = _resolve(root, a.holdout)
    out_dir = _resolve(root, a.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    rules_sha = _rules_sha(rules_path)
    cfg, rows = compute_60(rules_path, gold_dir, a.labels)
    sc = score_block(rows)
    # 基线对照：v6 候选（若存在）同口径复算
    v6_path = gold_dir / 'candidate_rules_v6.json'
    base = None
    if v6_path.exists():
        _, rows_v6 = compute_60(v6_path, gold_dir, a.labels)
        base = score_block(rows_v6)
        base['rules_sha'] = _rules_sha(v6_path)

    topic_hits = sum(1 for r in rows if r['is_topic_hit'])
    bad = [r for r in rows if r['label'] in CODES and r['pred_l1'] != r['label']]

    # ---------- 门槛判定（阈值来自预注册，不在这里改） ----------
    # 来源：docs/adr/0005-measurement-integrity.md:72-88「实测结果」表——
    # 规则一级精度 v6 = 0.917，Wilson 95% [0.819, 0.964]，n=60（55/60）；
    # 该表同时写明「达到 0.90 目标，但属调参集，需新样本验收」。55 为 60 条中
    # 与 0.917 同口径的命中数下界（55/60=0.9167，四舍五入 0.917）。
    THRESHOLD_SOURCE = 'docs/adr/0005-measurement-integrity.md:72-88'
    thresh_a_acc = 0.917
    thresh_a_hit = 55
    gate_a = {
        'name': 'A. 回归不退化（gold_60 盲标 revised）',
        'rule': f'acc >= {thresh_a_acc} 且 hit >= {thresh_a_hit} (n=60)',
        'observed': {'n': sc['n'], 'hit': sc['hit'], 'acc': sc['acc']},
        'verdict': 'PASS' if (sc['acc'] is not None and sc['acc'] >= thresh_a_acc
                              and sc['hit'] >= thresh_a_hit) else 'FAIL',
        'evidence_level': '事实',
        'threshold_source': THRESHOLD_SOURCE,
    }

    # ---------- holdout 结算（未填盲标 → 无法确认） ----------
    h_blind = hold_dir / 'holdout_blind.csv'
    h_key = hold_dir / 'holdout_key.csv'
    h_meta = hold_dir / 'holdout_meta.json'
    hold = {'evidence_level': '无法确认', 'status': 'unavailable'}
    if h_blind.exists() and h_key.exists():
        hb = list(csv.DictReader(open(h_blind, encoding='utf-8-sig')))
        hk = {r['序号']: r for r in csv.DictReader(open(h_key, encoding='utf-8-sig'))}
        filled = [r for r in hb if (r.get('一级夹(填①-⑦)') or '').strip()]
        meta = json.loads(h_meta.read_text(encoding='utf-8')) if h_meta.exists() else {}
        hold.update({
            'batch': meta.get('batch', ''),
            'frame_type': meta.get('frame_type', ''),
            'n_total': len(hb),
            'n_labeled': len(filled),
            'key_rules_sha': _first_key_rules_sha(hk),
            'current_rules_sha': rules_sha,
            'is_transition_batch': meta.get('frame_type') == 'history_moves',
            'bias_note': meta.get('bias_note', ''),
        })
        if filled:
            hrows = []
            for r in filled:
                lab = (r.get('一级夹(填①-⑦)') or '').strip()[:1]
                k = hk.get(r['序号'], {})
                hrows.append({'label': lab if lab in CODES else '?',
                              'pred_l1': (k.get('规则预测一级') or '').strip()[:1]})
            hsc = score_block(hrows)
            hold['scored'] = hsc
            hold['status'] = 'scored_but_check_frame'
            hold['evidence_level'] = '事实'
        else:
            hold['status'] = 'unscored_blind_empty'
            hold['reason'] = ('holdout_blind.csv 一级夹列全空（盲标未完成）；'
                              '盲标须由不知规则表的标注者完成，实现者不得自标。')
    else:
        hold['status'] = 'missing_files'
        hold['reason'] = '缺 holdout_blind.csv / holdout_key.csv'

    # 门槛 B：只有「非过渡批次 + 盲标已填 + 冻结 key 的 sha 与候选一致 + n>=35 + Wilson 下界>=0.90」才 PASS
    hsc = hold.get('scored') if hold.get('status') == 'scored_but_check_frame' else None
    if not hsc:
        b_verdict, b_level = '无法确认', '无法确认'
        b_why = ('无合规 holdout：现有 H01 盲标未填且为过渡批次（history_moves），'
                 '不得当正式验收样本，也不得伪造达标。')
    else:
        b_reasons = []
        if hold.get('is_transition_batch'):
            b_reasons.append('过渡批次（history_moves）非正式 holdout')
        if hold.get('key_rules_sha') != rules_sha:
            b_reasons.append(f"冻结 key 的规则sha({hold.get('key_rules_sha')}) ≠ 候选({rules_sha})")
        if hsc['n'] < 35:
            b_reasons.append(f"有效 n={hsc['n']} < 35")
        if hsc['wilson_lower'] < 0.90:
            b_reasons.append(f"Wilson 下界 {hsc['wilson_lower']} < 0.90")
        if b_reasons:
            b_verdict, b_level = '无法确认', '无法确认'
            b_why = '；'.join(b_reasons) + ' → 不得判 PASS。'
        else:
            b_verdict, b_level = 'PASS', '事实'
            b_why = f"合规 holdout：n={hsc['n']}, acc={hsc['acc']}, Wilson 下界={hsc['wilson_lower']}"
    gate_b = {
        'name': 'B. 正式验收（ADR-0005 决策七：新冻结 holdout，n>=35 且 Wilson 下界>=0.90）',
        'rule': '有效 n >= 35 且 Wilson 95% 下界 >= 0.90（正式批次，非过渡，sha 一致）',
        'observed': {
            'status': hold['status'], 'n_labeled': hold.get('n_labeled', 0),
            'batch': hold.get('batch', ''), 'is_transition_batch': hold.get('is_transition_batch'),
            'key_rules_sha': hold.get('key_rules_sha'),
        },
        'verdict': b_verdict,
        'evidence_level': b_level,
        'why': b_why,
    }

    # 门槛 C：专题优先专项（构造标题 + gold_60 无专题命中）
    gate_c = {
        'name': 'C. 专题优先专项',
        'observed': {'gold_60_topic_hits': topic_hits,
                     'topic_rules': [{'topic': r.get('topic'), 'target': r.get('target'),
                                      'priority': r.get('priority'),
                                      'exclude_keywords': r.get('exclude_keywords', [])}
                                     for r in cfg.get('rules', []) if 'topic' in r]},
        'verdict': 'PASS' if topic_hits == 0 else 'CHECK',
        'evidence_level': '事实',
        'note': '构造标题路由断言由 scripts/tests/test_topic_priority.py 覆盖；'
                'gold_60 无专题词标题（topic_hits=0），故候选与 v6 在 60 条上逐条一致。',
    }

    # 三门槛收口：A/B/C 合成一个总体结论。B 的「无法确认」如实保留为
    # INCOMPLETE（不判 PASS，也不伪造达标）；SKIP/UNVERIFIED 一律判红。
    gate_summary = summarize([
        {'code': 'A', 'verdict': gate_a['verdict']},
        {'code': 'B', 'verdict': gate_b['verdict']},
        {'code': 'C', 'verdict': gate_c['verdict']},
    ])

    # ---------- 写混淆矩阵 ----------
    cm_json = {
        'scope': f'gold_60 blind ({a.labels} labels), 一级夹 only; 二级夹多解只统计不判错',
        'rules': _rel_posix(rules_path, root), 'rules_sha': rules_sha,
        'rules_version': cfg.get('version'),
        'axes': {'rows': '盲标一级(label)', 'cols': '预测一级(pred)'},
        'codes': CODES,
        **sc,
        'baseline_v6': {'rules_sha': base['rules_sha'], 'n': base['n'], 'hit': base['hit'],
                        'acc': base['acc'], 'wilson95': base['wilson95']} if base else None,
    }
    (out_dir / 'confusion_matrix_60.json').write_text(
        json.dumps(cm_json, ensure_ascii=False, indent=1), encoding='utf-8')
    with open(out_dir / 'confusion_matrix_60.csv', 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(['标签一级\\预测一级'] + CODES + ['合计'])
        for lab in CODES:
            row = sc['confusion'][lab]
            w.writerow([lab] + [row[c] for c in CODES] + [sum(row.values())])

    # ---------- 写错分清单 ----------
    mis_cols = ['序号', 'media_id', '标题', '标签一级', '预测一级', '预测二级', '命中词',
                '规则sha', '来源文件', '来源位置', '来源线索', '证据等级', '说明']
    with open(out_dir / 'misclassification_60.csv', 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=mis_cols)
        w.writeheader()
        for r in bad:
            src_files = f"{r['blind_file']};{r['key_file']}"
            # 若盲标表格是 utf-8-sig，物理行号以数据行顺序计（header=1，数据从 2 起）
            pos = f"{r['blind_file']}:L{r['blind_line']} (序号 {r['id']}); " \
                  f"{r['key_file']}:L{r['key_line']}"
            note = '盲标一级 ≠ 规则预测一级；由 gold_60_blind.csv 原始盲标与候选规则 route 直接比对。'
            if r['revised_from']:
                note += f" 标签经 label_revision.json 修订：{r['revised_from']}→{r['label']}。"
            else:
                note += ' 标签取盲标原始值（未修订）。'
            w.writerow({
                '序号': r['id'], 'media_id': r['media_id'], '标题': r['title'],
                '标签一级': r['label'], '预测一级': r['pred_l1'], '预测二级': r['pred_l2'],
                '命中词': r['kw'], '规则sha': rules_sha,
                '来源文件': src_files, '来源位置': pos, '来源线索': r['key_source'],
                '证据等级': '事实', '说明': note,
            })

    # ---------- holdout 状态 ----------
    (out_dir / 'holdout_status.json').write_text(
        json.dumps(hold, ensure_ascii=False, indent=1), encoding='utf-8')

    # ---------- 汇总 ----------
    report = {
        'ticket': 'spec28 #30',
        'rules': _rel_posix(rules_path, root), 'rules_sha': rules_sha,
        'rules_version': cfg.get('version'), 'labels': a.labels,
        'gold_60': {'n': sc['n'], 'hit': sc['hit'], 'acc': sc['acc'],
                    'wilson95': sc['wilson95'], 'wilson_lower': sc['wilson_lower'],
                    'n_misclassified': len(bad)},
        'baseline_v6': {'n': base['n'], 'hit': base['hit'], 'acc': base['acc'],
                        'wilson95': base['wilson95']} if base else None,
        'gates': [gate_a, gate_b, gate_c],
        'overall': gate_summary['verdict'],
        'summary_reasons': gate_summary['reasons'],
        'evidence_levels': {
            'gold_60_accuracy_and_wilson': '事实（可复算：盲标 CSV + 候选规则 route）',
            'confusion_matrix_60': '事实（可由 gold_60_blind.csv + 规则 sha 重算）',
            'misclassification_60': '事实（逐条带来源文件与物理行号）',
            'regression_gate_A': '事实',
            'topic_priority_on_constructed_titles': '事实（scripts/tests/test_topic_priority.py）',
            'generalization_to_fresh_stream': '推断（仅构造样例 + 60 条回归，无真实新流入样本）',
            'formal_holdout_accuracy_and_wilson_lower': '无法确认（H01 盲标未填且为过渡批次）',
        },
        'artifacts': {
            'confusion_matrix_json': _rel_posix(out_dir / 'confusion_matrix_60.json', root),
            'confusion_matrix_csv': _rel_posix(out_dir / 'confusion_matrix_60.csv', root),
            'misclassification_csv': _rel_posix(out_dir / 'misclassification_60.csv', root),
            'holdout_status_json': _rel_posix(out_dir / 'holdout_status.json', root),
        },
    }
    (out_dir / 'spec28_gold_report.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')

    # markdown 摘要
    lines = []
    lines.append(f"# spec28 #30 金标准回归证据（rules_sha={rules_sha}，版本 {cfg.get('version')}）\n")
    lines.append(f"- 规则：`{report['rules']}`；标签口径：`{a.labels}`；只锁一级夹。")
    lines.append(f"- 三门槛总体：{gate_summary['verdict']}（B 未确认如实标注，不伪造达标）。")
    lines.append(f"- **gold_60 盲标一级精度（事实）**：{sc['hit']}/{sc['n']} = {sc['acc']}，"
                 f"Wilson 95% [{sc['wilson95'][0]}, {sc['wilson95'][1]}]（下界 {sc['wilson_lower']}）。")
    if base:
        lines.append(f"- v6 基线同口径复算：{base['hit']}/{base['n']} = {base['acc']}，"
                     f"Wilson 95% {base['wilson95']}。")
    lines.append('')
    lines.append('## 门槛判定\n')
    lines.append('| 门槛 | 观测 | 判定 | 证据等级 |')
    lines.append('|---|---|---|---|')
    lines.append(f"| {gate_a['name']} | hit={sc['hit']}, acc={sc['acc']}, n={sc['n']} "
                 f"| **{gate_a['verdict']}** | {gate_a['evidence_level']} |")
    lines.append(f"| {gate_b['name']} | status={hold['status']}, n_labeled={hold.get('n_labeled',0)}, "
                 f"batch={hold.get('batch','')}, transition={hold.get('is_transition_batch')} "
                 f"| **{gate_b['verdict']}** | {gate_b['evidence_level']} |")
    lines.append(f"| {gate_c['name']} | gold_60_topic_hits={topic_hits} "
                 f"| **{gate_c['verdict']}** | {gate_c['evidence_level']} |")
    lines.append('')
    lines.append('## 一级夹混淆矩阵（行=盲标，列=预测，事实）\n')
    lines.append('| 标签\\预测 | ' + ' | '.join(CODES) + ' | 合计 |')
    lines.append('|' + '---|' * (len(CODES) + 2))
    for lab in CODES:
        row = sc['confusion'][lab]
        lines.append(f"| {lab} | " + ' | '.join(str(row[c]) for c in CODES)
                     + f" | {sum(row.values())} |")
    lines.append('')
    lines.append(f"## 错分清单（{len(bad)} 条，事实；逐条来源见 misclassification_60.csv）\n")
    lines.append('| 序号 | 标签 | 预测 | 命中词 | 来源位置 | 标题 |')
    lines.append('|---|---|---|---|---|---|')
    for r in bad:
        pos = f"{r['blind_file']}:L{r['blind_line']}; {r['key_file']}:L{r['key_line']}"
        lines.append(f"| {r['id']} | {r['label']} | {r['pred_l1']}（{r['pred_l2']}） | {r['kw']} "
                     f"| {pos} | {r['title'][:34]} |")
    lines.append('')
    lines.append('## 证据等级总览\n')
    for k, v in report['evidence_levels'].items():
        lines.append(f'- `{k}` → {v}')
    lines.append('')
    lines.append('## 无法确认项（不得伪造达标）\n')
    lines.append(f"- 正式 holdout：{gate_b['why']}")
    if hold.get('bias_note'):
        lines.append(f"- H01 bias_note：{hold['bias_note']}")
    (out_dir / 'spec28_gold_report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    print(json.dumps({
        'rules_sha': rules_sha,
        'gold_60': report['gold_60'],
        'baseline_v6': report['baseline_v6'],
        'gate_A': gate_a['verdict'], 'gate_B': gate_b['verdict'], 'gate_C': gate_c['verdict'],
        'misclassified_ids': [r['id'] for r in bad],
        'out_dir': _rel_posix(out_dir, root),
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
