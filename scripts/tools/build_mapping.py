#!/usr/bin/env python3
"""阶段 3.5-B：产出未分类库每日残留归位映射 CSV（只读 IMA，不搬移）。

替代原来「模型每天现场判断语义手写 CSV」的做法。语义规则固化在
scripts/monitor/classify_rules.json，库与夹映射读主 .ima_reorg.state.json。
输出四列 media_id, 建议归入(一级), 建议二级目录, 标题，
直接供 reorganize.py --mode sort --map 使用。
"""
import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(r'<repo_root>')
RULES = ROOT / 'scripts' / 'monitor' / 'classify_rules.json'
OUT_DIR = ROOT / 'outputs'
STATE_MONITOR = Path(r'<session_dir>\monitor\state.json')
PROGRESS_NAMES = ('ingest_progress.json', 'apply2_progress.json', 'longtoken_url_progress.json')
CONFIG = Path(os.environ.get('IMA_CONFIG', str(ROOT / 'scripts' / 'monitor' / 'config.json'))).expanduser()

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ima import Ima, ImaError  # noqa: E402
import rule_router as rr  # noqa: E402  同目录模块：唯一规则口径

# 薄壳 re-export（Spec #8 / ticket #3）：对外名字不变，调用方 import 行不改。
load_rules = rr.load_rules
_norm = rr.norm
route_by_rules = rr.route_by_rules
resolve_target = rr.resolve_target


def state_path():
    raw = os.environ.get('IMA_STATE')
    if not raw:
        raise RuntimeError('IMA_STATE is required for online checks; see config/credentials.example.env')
    return Path(raw).expanduser()


def load_folders():
    return json.loads(state_path().read_text(encoding='utf-8')).get('folders', {})


def uncat_kb_name():
    try:
        return json.loads(CONFIG.read_text(encoding='utf-8'))['knowledge_base']['kb_name']
    except Exception:
        return '未分类'


def resolve_uncat_kb(ima):
    """按库名从知识库列表解析未分类库内部编号。"""
    name = uncat_kb_name()
    kbs = {k.name: k.internal_id for k in ima.knowledge_bases()}
    if name not in kbs:
        raise ImaError('知识库列表里找不到: %s；可用: %s' % (name, ', '.join(kbs)))
    return kbs[name]


def list_uncat_root(ima, kb):
    """列未分类库根层条目（跳过文件夹），返回 (raw_items, err)。"""
    try:
        listing = ima.list_folder(kb, '')
    except ImaError as e:
        return [], str(e)
    return [it.raw for it in listing.items if not it.is_folder], None


def parse_time(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace('Z', '+00:00')).timestamp()
    except Exception:
        return None


def import_time_index(path=None):
    """标题 -> 入库时间。monitor/state.json 的 imported 值含真标题与 date。

    path 可注入（spec #34 / #36 离线快照/测试）；缺省仍读 STATE_MONITOR，
    旧调用行为逐字节不变。
    """
    source = Path(path) if path else STATE_MONITOR
    if not source.exists():
        return {}
    d = json.loads(source.read_text(encoding='utf-8'))
    out = {}
    for v in (d.get('imported') or {}).values():
        if not isinstance(v, dict):
            continue
        t = (v.get('title') or '').strip()
        ts = v.get('date') or v.get('at') or v.get('time')
        if t and ts:
            out.setdefault(t, ts)
    return out


def progress_time_index(run_dir):
    """media_id -> at，取当日运行目录下的修复类进度文件。"""
    out = {}
    for name in PROGRESS_NAMES:
        p = Path(run_dir) / name
        if not p.exists():
            continue
        try:
            d = json.loads(p.read_text(encoding='utf-8'))
        except Exception:
            continue
        for v in d.values():
            if isinstance(v, dict) and v.get('media_id') and v.get('at'):
                out.setdefault(v['media_id'], v['at'])
    return out


def classify(items, cfg, min_age, imp_times, prog_times, now_fn=None):
    """三态基线（Q3）：ready / waiting / too_young。

    now_fn 可注入（spec #34 / #36 计划可复现）：不传时仍用 time.time()，
    「已解析」判定口径（ADR-0001）与旧 dry-run 统计行为完全不变。
    """
    bad = set(cfg.get('bad_titles', []))
    ready, waiting, too_young = [], [], []
    unknown = 0
    now = float(now_fn()) if now_fn is not None else time.time()
    for x in items:
        t = (x.get('title') or '').strip()
        if t.startswith('http') or t in bad:
            waiting.append(x)
            continue
        raw = prog_times.get(x.get('media_id')) or imp_times.get(t)
        ts = parse_time(raw)
        if ts is None:
            unknown += 1
            if cfg.get('unknown_time_policy') == 'skip':
                too_young.append(x)
                continue
        elif now - ts < min_age:
            too_young.append(x)
            continue
        ready.append(x)
    return ready, waiting, too_young, unknown


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true', help='只打印状态分布与路由样例，不写 CSV')
    ap.add_argument('--out', default='', help='映射 CSV 路径')
    ap.add_argument('--min-age', type=int, default=None, help='观察窗口秒数，默认取规则表')
    ap.add_argument('--run-dir', default='', help='当日运行目录，默认按今天日期')
    ap.add_argument('--capture', default=os.environ.get('IMA_CAPTURE'),
                    help='一次性抓包日志 requests.log（或设 IMA_CAPTURE）')
    a = ap.parse_args()
    if not a.capture:
        raise SystemExit('缺少抓包日志：用 --capture PATH 或环境变量 IMA_CAPTURE 指定 requests.log')

    today = time.strftime('%Y-%m-%d')
    run_dir = a.run_dir or str(ROOT / '_automation_runs' / today)
    out = Path(a.out) if a.out else OUT_DIR / ('未分类_每日残留归位_%s.csv' % today)

    cfg = load_rules()
    min_age = a.min_age if a.min_age is not None else int(cfg.get('min_age_seconds', 900))
    folders = load_folders()
    ima = Ima.from_capture(a.capture)
    kb = resolve_uncat_kb(ima)
    items, err = list_uncat_root(ima, kb)
    if err:
        print(json.dumps({'error': err, 'kb': kb}, ensure_ascii=False), flush=True)
        sys.exit(2)

    imp_times = import_time_index()
    prog_times = progress_time_index(run_dir)
    ready, waiting, too_young, unknown = classify(items, cfg, min_age, imp_times, prog_times)

    rows, skipped = [], []
    for x in ready:
        key = route_by_rules(x['title'], cfg)
        r = resolve_target(key, folders)
        if not r:
            skipped.append({'media_id': x['media_id'], 'key': key})
            continue
        tgt, sub, _fid = r
        rows.append([x['media_id'], tgt, sub, x['title']])

    # 兜底率：结构数（平铺=0）永远不能证明语义正确——2026-12-12 有 167 条技术文
    # 静默落 ⑥.4.6 而零报错。这里把「落 default_target 的比例」变成可观测指标。
    fb_key = cfg['default_target']
    fb_rows = [r for r in rows if (r[1] + '||' + r[2]) == fb_key]
    report = {
        'date': today,
        'kb': kb,
        'uncat_total': len(items),
        'ready': len(ready),
        'waiting': len(waiting),
        'too_young': len(too_young),
        'time_unknown': unknown,
        'min_age_seconds': min_age,
        'csv_rows': len(rows),
        'skipped_no_folder': len(skipped),
        'err': err,
        'rules_version': cfg.get('version'),
        'dry_run': bool(a.dry_run),
        'fallback_n': len(fb_rows),
        'fallback_ratio': round(len(fb_rows) / len(rows), 3) if rows else 0.0,
        'fallback_titles': [r[3] for r in fb_rows][:10],
    }
    try:
        sp = Path('<repo_root>/data/stats')
        sp.mkdir(parents=True, exist_ok=True)
        (sp / 'last_mapping.json').write_text(
            json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
        keep = ('date', 'rules_version', 'ready', 'csv_rows', 'fallback_n', 'fallback_ratio')
        with open(sp / 'mapping_history.jsonl', 'a', encoding='utf-8') as f:
            f.write(json.dumps({k: report.get(k) for k in keep}, ensure_ascii=False) + chr(10))
    except Exception as e:
        report['stats_write_err'] = str(e)
    print(json.dumps(report, ensure_ascii=False), flush=True)

    if a.dry_run:
        for x in ready[:15]:
            print('  READY', route_by_rules(x['title'], cfg), '|', x['title'][:50])
        if skipped:
            print('  SKIP样例', json.dumps(skipped[:3], ensure_ascii=False))
        return

    if out.exists():
        bak = out.with_name(out.name + '.bak_' + time.strftime('%H%M%S'))
        bak.write_bytes(out.read_bytes())
        print('已有 CSV 已备份 -> %s' % bak.name, flush=True)
    with open(out, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(['media_id', '建议归入(一级)', '建议二级目录', '标题'])
        w.writerows(rows)
    print('CSV -> %s (%d 行)' % (out, len(rows)), flush=True)


if __name__ == '__main__':
    main()
