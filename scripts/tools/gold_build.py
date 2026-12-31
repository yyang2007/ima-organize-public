#!/usr/bin/env python3
"""P0-1/P0-2：搭金标准（盲标表 + 隐藏 key + 目录树快照）。

只读。抽样框 = 历史「未分类流入」映射 CSV（去重后按一级夹分层），
③ 与 ⑦ 在历史 CSV 中近乎为 0，故各取若干二级夹首页少量条目补入，
并在 frame_stats.json 里标明「仅首页、非全量」。

用法：
  python gold_build.py                 # 抽样 60，生成盲标表
  python gold_build.py --n 200 --seed 20261214
  python gold_build.py --no-live       # 不补 ③⑦（零 API 模式）
"""
import argparse
import csv
import hashlib
import json
import os
import random
import sys
from pathlib import Path

ROOT = Path(r'<repo_root>')
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ima import Ima, ImaError  # noqa: E402
import build_mapping as bm        # noqa: E402

GOLD = ROOT / 'data' / 'gold'
KBS = ['① AI编程与开发工具', '② 大模型与深度学习', '③ 机器学习与数据科学',
       '④ 后端架构与基础设施', '⑤ 投资量化与 AI 金融', '⑥ 个人笔记与思维方法',
       '⑦ 政府审计与财务合规']
FRAMES = [
    ('outputs/未分类_重分类映射.csv', 'batch1_1130'),
    ('outputs/未分类_每日残留归位_2026-12-09.csv', 'residual_1209'),
    ('outputs/未分类_每日残留归位_2026-12-12.csv', 'residual_1212'),
    ('outputs/未分类_残留归位_2026-12-12_v4.csv', 'residual_1212_v4'),
    ('outputs/兜底改判_搬移清单_有效ID_2026-12-13.csv', 'v5_move_1213'),
]


def norm(s):
    return ''.join(str(s or '').split()).lower()


def state_path():
    raw = os.environ.get('IMA_STATE')
    if not raw:
        raise RuntimeError('IMA_STATE is required for online checks; see config/credentials.example.env')
    return Path(raw).expanduser()


def load_state():
    return json.loads(state_path().read_text(encoding='utf-8'))


def kb_id_map(ima):
    return {k.name: k.internal_id for k in ima.knowledge_bases()}


def snapshot_folders():
    st = load_state()
    folders = st['folders']
    payload = {k: folders[k] for k in sorted(folders)}
    h = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    out = GOLD / 'folders_20261213.json'
    out.write_text(json.dumps({'folders_hash': h, 'count': len(folders),
                               'folders': payload}, ensure_ascii=False, indent=1), encoding='utf-8')
    return h, folders


def write_folder_list(folders):
    lines = ['# 目录树（标注用，155 个二级夹）', '',
             '> 只列名称，不含 folder_id。一级夹代号：① AI编程与开发工具 / ② 大模型与深度学习 /',
             '> ③ 机器学习与数据科学 / ④ 后端架构与基础设施 / ⑤ 投资量化与 AI 金融 /',
             '> ⑥ 个人笔记与思维方法 / ⑦ 政府审计与财务合规', '']
    for kb in KBS:
        subs = [k.split('||', 1)[1] for k in folders if k.startswith(kb + '||')]
        lines.append(f'## {kb}（{len(subs)}）')
        for s in sorted(subs):
            lines.append(f'- {s}')
        lines.append('')
    (GOLD / '目录树_标注用.md').write_text('\n'.join(lines), encoding='utf-8')


def load_frame():
    frame, seen, stats = [], set(), {}
    for rel, tag in FRAMES:
        p = ROOT / rel
        if not p.exists():
            stats[rel] = {'rows': 0, 'note': 'missing'}
            continue
        rows = list(csv.DictReader(open(p, encoding='utf-8-sig')))
        keep = 0
        for r in rows:
            kb = (r.get('建议归入(一级)') or '').strip()
            title = (r.get('标题') or '').strip()
            if kb not in KBS or not title or len(title) < 6:
                continue
            k = (norm(title), kb)
            if k in seen:
                continue
            seen.add(k)
            frame.append({'kb': kb, 'title': title, 'media_id': (r.get('media_id') or '').strip(),
                          'sub': (r.get('建议二级目录') or '').strip(), 'src': tag})
            keep += 1
        stats[rel] = {'rows': len(rows), 'kept': keep}
    return frame, stats


def live_supplement(ima, folders, want=(('③ 机器学习与数据科学', 3), ('⑦ 政府审计与财务合规', 3)),
                    per_folder=6):
    """为样本稀缺的库补少量条目：每库取 3 个二级夹，各取前 per_folder 条。"""
    added = []
    idmap = kb_id_map(ima)
    for kb, n_sub in want:
        subs = sorted([(k.split('||', 1)[1], v) for k, v in folders.items() if k.startswith(kb + '||')])
        if not subs:
            continue
        idx = sorted({0, len(subs) // 2, len(subs) - 1})[:n_sub]
        if kb not in idmap:
            raise ImaError('知识库列表里找不到: %s' % kb)
        kb_id = idmap[kb]
        for i in idx:
            name, fid = subs[i]
            try:
                items = [it.raw for it in ima.list_folder(kb_id, fid).items if not it.is_folder]
                err = None
            except ImaError as e:
                items, err = [], str(e)
            for it in items[:per_folder]:
                t = (it.get('title') or '').strip()
                if t and len(t) >= 6:
                    added.append({'kb': kb, 'title': t, 'media_id': it.get('media_id', ''),
                                  'sub': name, 'src': 'live_home1'})
            print(f'  live {kb} / {name}: {len(items)} 条 (err={err})', flush=True)
    return added


def quota_alloc(frame, n):
    """近似等额分配（每夹 n//7，余数给容量最大的夹）。

    等额而非按比例：ADR-0005 的「任一夹 P<0.40」分支需要每夹有可用样本量；
    总体 P 在分析时用抽样框比例做后分层加权还原，不靠抽样比例。
    """
    cap = {k: sum(1 for x in frame if x['kb'] == k) for k in KBS}
    base = n // len(KBS)
    q = {k: min(base, cap[k]) for k in KBS}
    left = n - sum(q.values())
    while left > 0:
        cand = [k for k in KBS if q[k] < cap[k]]
        if not cand:
            break
        cand.sort(key=lambda k: cap[k] - q[k], reverse=True)
        q[cand[0]] += 1
        left -= 1
    return q, cap


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--n', type=int, default=60)
    ap.add_argument('--seed', type=int, default=20261213)
    ap.add_argument('--no-live', action='store_true')
    ap.add_argument('--capture', default=os.environ.get('IMA_CAPTURE'),
                    help='一次性抓包日志 requests.log（或设 IMA_CAPTURE）')
    a = ap.parse_args()
    ima = None
    if not a.no_live:
        if not a.capture:
            raise SystemExit('缺少抓包日志：用 --capture PATH 或环境变量 IMA_CAPTURE 指定 requests.log')
        ima = Ima.from_capture(a.capture)

    GOLD.mkdir(parents=True, exist_ok=True)
    h, folders = snapshot_folders()
    write_folder_list(folders)
    print(f'folders_hash={h} count={len(folders)}')

    frame, stats = load_frame()
    if not a.no_live:
        frame += live_supplement(ima, folders)

    q, cap = quota_alloc(frame, a.n)
    rnd = random.Random(a.seed)
    picked = []
    for kb in KBS:
        pool = sorted([x for x in frame if x['kb'] == kb], key=lambda x: (x['src'], x['title']))
        picked += rnd.sample(pool, min(q[kb], len(pool)))

    cfg = bm.load_rules()
    blind, key = [], []
    # 打乱顺序：否则条目按一级夹连续排列，序号本身就把答案泄漏给标注者
    rnd.shuffle(picked)
    for i, x in enumerate(picked, 1):
        rid = f'G{i:03d}'
        pred = bm.route_by_rules(x['title'], cfg)
        p1, p2 = (pred.split('||', 1) + [''])[:2]
        blind.append([rid, x['title'], '', '', ''])
        key.append([rid, x['media_id'], x['kb'], p1, p2, '1' if pred == cfg['default_target'] else '0', x['src']])

    with open(GOLD / 'gold_60_blind.csv', 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(['序号', '标题', '一级夹(填①-⑦)', '二级夹(可留空/写不确定)', '备注'])
        w.writerows(blind)

    with open(GOLD / 'gold_60_key.csv', 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(['序号', 'media_id', '抽样一级', '规则预测一级', '规则预测二级', '是否兜底', '来源'])
        w.writerows(key)

    (GOLD / 'frame_stats.json').write_text(json.dumps({
        'ts': '2026-12-13', 'seed': a.seed, 'n': a.n, 'folders_hash': h,
        'frame_rows': len(frame), 'capacity': cap, 'quota': q,
        'sources': stats,
        'bias_note': '抽样框为历史未分类流入，偏难，P(可判) 被低估（保守方向）；'
                     'live_home1 仅每个二级夹首页，非全量。',
    }, ensure_ascii=False, indent=1), encoding='utf-8')

    print('frame', len(frame), 'cap', cap, 'quota', q, 'sum', sum(q.values()))
    print('-> gold_60_blind.csv / gold_60_key.csv / 目录树_标注用.md / frame_stats.json')


if __name__ == '__main__':
    main()
