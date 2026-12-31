#!/usr/bin/env python3
"""ADR-0005 holdout 验收：抽样脚本（独立于已用于调参的 60 条）。

为什么需要它：v5→v6 的规则是在 gold_60 上改出来的，60 条上的 0.917 是
**乐观估计**（同一批数据既调参又评分）。holdout 必须是「规则冻结之后才流进来」
的条目，且预测在抽样瞬间写死（封存），之后不许重跑规则。

抽样框（三路并集，按可信度排序）：
  1) seed_file   ：显式清单 CSV（主动投喂的新文章，最干净、规模可控）
  2) uncat_live  ：当前未分类库里还没被搬走的条目（数量少，但零假设）
  3) base_diff   ：freeze --full 记下的全库快照 vs 现在的全库快照之差（无偏主力）
  4) ledger      ：搬移账本里 baseline 之后、from=未分类 的记录（补充）

排除：gold_60 全部条目（调参污染）、历史 holdout 批次、标题<6 字、
      http 开头、bad_titles、同标题重复（按 norm 去重）。

分层：7 个预测一级 + 「兜底」单列共 8 层，近似等额（理由同 ADR-0005：
      需要每夹都有可判样本；总体率用抽样框比例做后分层，不靠抽样比例）。

用法：
  python gold_holdout.py freeze                 # 冻基线（未分类库 + 账本偏移）
  python gold_holdout.py freeze --full          # 另记 7 库全量快照（约 20 分钟，无偏主力）
  python gold_holdout.py status                 # 只读：当前池够不够 35
  python gold_holdout.py build --n 40           # 抽样，产盲标表 + 冻结 key
  python gold_holdout.py build --seed-file data/gold/inject_1214.csv
  python gold_holdout.py guard                  # 标注完成后结算（达标/回退）
"""
import argparse
import csv
import hashlib
import json
import math
import os
import random
import re
import sys
import time
from collections import Counter, OrderedDict
from pathlib import Path

ROOT = Path(r'<repo_root>')
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ima import Ima, ImaError  # noqa: E402
import build_mapping as bm        # noqa: E402
import rule_router as rr          # noqa: E402  规则口径唯一来源（ticket #4 / #8）

GOLD = ROOT / 'data' / 'gold'
LEDGER = ROOT / '_automation_runs' / 'ledger' / 'moves_derived.jsonl'
RULES = ROOT / 'scripts' / 'monitor' / 'classify_rules.json'
BASE = GOLD / 'holdout_baseline.json'
BASE_FULL = GOLD / 'holdout_baseline_full.json'
KEYF = GOLD / 'holdout_key.csv'
BLINDF = GOLD / 'holdout_blind.csv'
META = GOLD / 'holdout_meta.json'
BATCHES = GOLD / 'holdout_batches.jsonl'

KBS = ['① AI编程与开发工具', '② 大模型与深度学习', '③ 机器学习与数据科学',
       '④ 后端架构与基础设施', '⑤ 投资量化与 AI 金融', '⑥ 个人笔记与思维方法',
       '⑦ 政府审计与财务合规']
CODE = [k[:1] for k in KBS]
FB_LAYER = 'FB'          # 兜底层：落 ⑥.4.6 的条目单独一层，避免被 ⑥ 配额吞掉
MIN_N = 35               # ADR-0005：零失败时 Wilson 下界到 0.90 需要 n≥35
BLIND_HEAD = ['序号', '标题', '一级夹(填①-⑦)', '二级夹(可留空/写不确定)', '备注']
KEY_HEAD = ['序号', 'media_id', '抽样一级', '规则预测一级', '规则预测二级',
            '是否兜底', '命中关键词', '来源', '批次', '规则版本', '规则sha']


CONFIG = Path(os.environ.get('IMA_CONFIG', str(ROOT / 'scripts' / 'monitor' / 'config.json'))).expanduser()


# ---------- 基础 ----------
def norm(s):
    return re.sub(r'\s+', '', s or '').lower()


def state_path():
    raw = os.environ.get('IMA_STATE')
    if not raw:
        raise RuntimeError('IMA_STATE is required for online checks; see config/credentials.example.env')
    return Path(raw).expanduser()


def load_state():
    return json.loads(state_path().read_text(encoding='utf-8'))


def make_ima(capture=None):
    capture = capture or os.environ.get('IMA_CAPTURE')
    if not capture:
        raise SystemExit('缺少抓包日志：用 --capture PATH 或环境变量 IMA_CAPTURE 指定 requests.log')
    return Ima.from_capture(capture)


def kb_id_map(ima):
    return {k.name: k.internal_id for k in ima.knowledge_bases()}


def uncat_kb_name():
    try:
        return json.loads(CONFIG.read_text(encoding='utf-8'))['knowledge_base']['kb_name']
    except Exception:
        return '未分类'


def resolve_uncat_kb(ima):
    name = uncat_kb_name()
    kbs = kb_id_map(ima)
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


def rules_sha():
    raw = RULES.read_bytes()
    return hashlib.sha256(raw).hexdigest()[:12]


def wilson(k, n, z=1.96):
    if not n:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - h) / d, (c + h) / d)


def folders_hash():
    st = load_state()
    payload = {k: st['folders'][k] for k in sorted(st['folders'])}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False,
                                     sort_keys=True).encode()).hexdigest()[:16]


def ledger_rows(offset=0):
    if not LEDGER.exists():
        return []
    out = []
    with open(LEDGER, encoding='utf-8') as f:
        for i, line in enumerate(f):
            if i < offset:
                continue
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    return out


def ledger_lines():
    if not LEDGER.exists():
        return 0
    with open(LEDGER, encoding='utf-8') as f:
        return sum(1 for _ in f)


def known_ids():
    """已用于调参 / 已进过 holdout 的条目，全部剔除。

    **必须按标题排除，不能只按 media_id**：`move_knowledge` 会重写 media_id
    （前后缀都变），历史 CSV 里存的是搬移前的旧 ID。2026-12-13 实测：12-10 的
    搬移记录与 gold_60 按 ID 比对是 0 重叠，按标题比对却有 12 条。
    """
    ids, titles = set(), set()
    gk = GOLD / 'gold_60_key.csv'
    if gk.exists():
        for r in csv.DictReader(open(gk, encoding='utf-8-sig')):
            if r.get('media_id'):
                ids.add(r['media_id'].strip())
    gb = GOLD / 'gold_60_blind.csv'
    if gb.exists():
        for r in csv.DictReader(open(gb, encoding='utf-8-sig')):
            if r.get('标题'):
                titles.add(norm(r['标题']))
    # 历次 holdout 批次
    if KEYF.exists():
        for r in csv.DictReader(open(KEYF, encoding='utf-8-sig')):
            if r.get('media_id'):
                ids.add(r['media_id'].strip())
    if BLINDF.exists():
        for r in csv.DictReader(open(BLINDF, encoding='utf-8-sig')):
            if r.get('标题'):
                titles.add(norm(r['标题']))
    # v4 backlog：v6 用 `gold_eval --backlog` 做过对比 → 参与过调参
    for rel, col in (('outputs/未分类_残留归位_2026-12-12_v4.csv', '标题'),):
        p = ROOT / rel
        if p.exists():
            for r in csv.DictReader(open(p, encoding='utf-8-sig')):
                if r.get(col):
                    titles.add(norm(r[col]))
    # v5 改判对象（兜底误收修复）：逐条看过标题
    if LEDGER.exists():
        for r in ledger_rows():
            if r.get('title'):
                titles.add(norm(r['title']))
            if r.get('media_id'):
                ids.add(r['media_id'])
    return ids, titles


def bad_titles(cfg):
    return {norm(x) for x in (cfg.get('bad_titles') or [])}


def usable(title, cfg_bad):
    t = (title or '').strip()
    if len(t) < 6 or t.lower().startswith('http') or norm(t) in cfg_bad:
        return False
    # 微信壳标题 / 平台名：不可判，进样本只会污染分母
    if t in ('微信公众平台', '微信', '知乎', 'CSDN'):
        return False
    return True


# ---------- 全库枚举（freeze --full 与 build --full 共用，避免两套实现漂移） ----------
def enumerate_all(ima, verbose=True):
    """返回 (snap, errs)：snap[media_id] = {kb, folder, title}。"""
    st = load_state()
    folders = st['folders']
    idmap = kb_id_map(ima)
    snap, errs = {}, {}
    t0 = time.time()
    for kb in KBS:
        if kb not in idmap:
            raise ImaError('知识库列表里找不到: %s' % kb)
        kb_id = idmap[kb]
        subs = sorted([(k.split('||', 1)[1], v) for k, v in folders.items()
                       if k.startswith(kb + '||')])
        n_kb, e_kb = 0, 0
        for name, fid in subs:
            try:
                its = [it.raw for it in ima.list_folder(kb_id, fid).items if not it.is_folder]
                e = None
            except ImaError as exc:
                its, e = [], str(exc)
            if e:
                errs[kb + '||' + name] = e
                e_kb += 1
            for it in its:
                mid = it.get('media_id')
                if mid:
                    snap[mid] = {'kb': kb, 'folder': name,
                                 'title': (it.get('title') or '').strip()}
                    n_kb += 1
            if verbose:
                print(f'    {kb[:1]} {name}: {len(its)} (累计 {n_kb})', flush=True)
        if verbose:
            print(f'  {kb}: {n_kb} 条, 失败夹 {e_kb}/{len(subs)}, 用时 {time.time()-t0:.0f}s',
                  flush=True)
    return snap, errs


# ---------- freeze ----------
def cmd_freeze(a):
    GOLD.mkdir(parents=True, exist_ok=True)
    cfg = bm.load_rules()
    t0 = time.time()
    ima = make_ima(a.capture)
    uncat = resolve_uncat_kb(ima)
    items, err = list_uncat_root(ima, uncat)
    if err:
        print(json.dumps({'error': err, 'stage': 'uncat'}, ensure_ascii=False))
        sys.exit(2)
    base = {
        'frozen_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'rules_version': cfg.get('version'),
        'rules_sha': rules_sha(),
        'folders_hash': folders_hash(),
        'uncat_kb': uncat,
        'uncat_n': len(items),
        'uncat_ids': sorted({x['media_id'] for x in items if x.get('media_id')}),
        'ledger_offset': ledger_lines(),
        'full': bool(a.full),
    }
    print(f'  uncat 现存 {len(items)} 条 (err={err})', flush=True)

    if a.full:
        # 全库快照：holdout 无偏主力的前提。新增条目即使已被流水线搬走也能被 diff 抓到。
        snap, errs = enumerate_all(ima)
        BASE_FULL.write_text(json.dumps({'frozen_at': base['frozen_at'], 'n': len(snap),
                                         'items': snap, 'errors': errs},
                                        ensure_ascii=False), encoding='utf-8')
        base['full_n'] = len(snap)
        base['full_errors'] = len(errs)
        print(f'  全库快照 {len(snap)} 条 -> {BASE_FULL.name}  ({time.time()-t0:.0f}s)', flush=True)

    BASE.write_text(json.dumps(base, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps({k: v for k, v in base.items() if k != 'uncat_ids'},
                     ensure_ascii=False, indent=1))
    print(f'-> {BASE.name}')


# ---------- 池 ----------
def pool_uncat_live(ima):
    uncat = resolve_uncat_kb(ima)
    items, err = list_uncat_root(ima, uncat)
    if err:
        print(f'  WARN uncat_live 失败: {err}', flush=True)
        return []
    return [{'media_id': x['media_id'], 'title': (x.get('title') or '').strip(),
             'folder': '', 'src': 'uncat_live'} for x in items if x.get('media_id')]


def pool_base_diff(base, ima):
    if not BASE_FULL.exists():
        print('  WARN base_diff 跳过：没跑过 freeze --full', flush=True)
        return [], {}
    old = json.loads(BASE_FULL.read_text(encoding='utf-8'))
    olds = old['items']
    print(f"  全库枚举中（基线快照 {len(olds)} 条，本步约需数分钟）...", flush=True)
    new_items, errs = enumerate_all(ima)
    added = [(mid, v) for mid, v in new_items.items() if mid not in olds]
    pool = [{'media_id': mid, 'title': v['title'],
             'folder': v['kb'][:1] + '||' + v['folder'], 'src': 'base_diff'}
            for mid, v in added]
    diag = {'old_n': len(olds), 'now_n': len(new_items), 'added': len(added),
            'removed': len([m for m in olds if m not in new_items]),
            'enum_errors': len(errs)}
    print(f"  base_diff: 新增 {diag['added']}，消失 {diag['removed']}，枚举失败夹 {len(errs)}",
          flush=True)
    return pool, diag


def pool_ledger(base):
    rows = ledger_rows(int(base.get('ledger_offset') or 0))
    uncat_name = '未分类'
    out = []
    for r in rows:
        fk = (r.get('from_kb') or '') + (r.get('from_folder') or '')
        if uncat_name not in fk:
            continue
        out.append({'media_id': r.get('media_id', ''), 'title': (r.get('title') or '').strip(),
                    'folder': r.get('to_folder') or '', 'src': 'ledger'})
    return out


def pool_history_moves(days):
    """过渡池：读 `_automation_runs/<day>/classify_moves.jsonl`（未分类→目标的真实搬移）。

    这批条目不是「基线之后新增」，独立性弱于 ADR 决策七定义的正式框：
    落点由 v3/v4 规则产生，且标题可能被 v5/v6 的失败案例分析间接看过。
    但已按 known_ids 剔除 gold_60 / v4 backlog / v5 改判对象后，仍可作为
    过渡批次先跑通验收链路（meta 里 frame_type=history_moves，不与正式批次合并）。
    """
    out = []
    for day in days:
        p = ROOT / '_automation_runs' / day / 'classify_moves.jsonl'
        if not p.exists():
            print(f'  WARN history_moves 缺文件: {p}', flush=True)
            continue
        n = 0
        for line in open(p, encoding='utf-8'):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            out.append({'media_id': r.get('media_id', ''),
                        'title': (r.get('title') or '').strip(),
                        'folder': r.get('target') or '', 'src': 'history_moves'})
            n += 1
        print(f'  history_moves {day}: {n} 条', flush=True)
    return out


def pool_seed(path):
    rows = list(csv.DictReader(open(path, encoding='utf-8-sig')))
    if not rows:
        return []
    cols = rows[0].keys()

    def pick(*names):
        for n in names:
            for c in cols:
                if norm(c) == norm(n):
                    return c
        return None

    c_mid = pick('media_id', 'mediaid', 'id')
    c_ttl = pick('标题', 'title')
    c_fld = pick('folder', '所在夹', '当前夹', '二级夹')
    out = []
    for r in rows:
        out.append({'media_id': (r.get(c_mid) or '').strip() if c_mid else '',
                    'title': (r.get(c_ttl) or '').strip() if c_ttl else '',
                    'folder': (r.get(c_fld) or '').strip() if c_fld else '',
                    'src': 'seed_file'})
    return out


def collect_pool(a, base, ima):
    pool, diag = [], {}
    if a.seed_file:
        p = pool_seed(a.seed_file)
        diag['seed_file'] = len(p)
        pool += p
    if a.history_moves:
        p = pool_history_moves([d.strip() for d in a.history_moves.split(',') if d.strip()])
        diag['history_moves'] = len(p)
        pool += p
    if not a.no_live:
        p = pool_uncat_live(ima)
        diag['uncat_live'] = len(p)
        pool += p
    if a.full or BASE_FULL.exists():
        p, d = pool_base_diff(base, ima)
        diag['base_diff'] = len(p)
        diag['base_diff_detail'] = d
        pool += p
    p = pool_ledger(base)
    diag['ledger'] = len(p)
    pool += p
    return pool, diag


# ---------- 分层配额 ----------
def layer_of(pred_full, default_target):
    if pred_full == default_target:
        return FB_LAYER
    return pred_full.split('||')[0].strip()[:1]


def quota_alloc(layers, n):
    """近似等额 + 兜底优先保底。兜底错收是主要风险，样本不能被 ⑥ 挤掉。"""
    cap = Counter(layers)
    all_layers = [FB_LAYER] + CODE
    q = OrderedDict((k, 0) for k in all_layers)
    fb_want = min(cap.get(FB_LAYER, 0), max(6, n // 5))
    q[FB_LAYER] = fb_want
    left = n - fb_want
    open_layers = [k for k in CODE if cap.get(k, 0) > 0]
    if open_layers and left > 0:
        # 先等额铺底，再补余量。只按「剩余容量最大」贪心会把 40 条全给容量最大的夹
        # （2026-12-13 实测：① 拿 32、其余 6 层全 0），分夹告警因此失效。
        base = left // len(open_layers)
        if base:
            for k in open_layers:
                q[k] = min(base, cap[k])
                left -= q[k]
        while left > 0:
            cand = [k for k in open_layers if q[k] < cap[k]]
            if not cand:
                break
            cand.sort(key=lambda k: (q[k], -cap[k]))
            q[cand[0]] += 1
            left -= 1
    return q, cap


# ---------- build ----------
def cmd_build(a):
    if not BASE.exists():
        print('没有基线：先跑 `python gold_holdout.py freeze`（建议带 --full）。')
        sys.exit(2)
    base = json.loads(BASE.read_text(encoding='utf-8'))
    cfg = rr.load_rules()
    cfg_bad = bad_titles(cfg)
    default_target = cfg['default_target']
    used_ids, used_titles = known_ids()
    old_batches = 0
    if BATCHES.exists():
        old_batches = sum(1 for _ in open(BATCHES, encoding='utf-8'))
    batch = 'H%02d' % (old_batches + 1)

    need_ima = (not a.no_live) or a.full or BASE_FULL.exists()
    ima = make_ima(a.capture) if need_ima else None
    pool, diag = collect_pool(a, base, ima)
    print('池:', json.dumps(diag, ensure_ascii=False))

    # 清洗
    excl = Counter()
    seen_mid, seen_ttl, clean = set(), set(), []
    for x in pool:
        mid, t = x['media_id'], x['title']
        if not mid:
            if x['src'] in ('seed_file', 'history_moves') and t:
                # 旧 media_id 搬移后已失效；用标题指纹占位，保证可追溯且不误撞 ID
                mid = 'title_' + hashlib.sha1(norm(t).encode()).hexdigest()[:12]
            else:
                excl['no_media_id'] += 1
                continue
        if mid in used_ids:
            excl['used_gold_or_prev_holdout'] += 1
            continue
        if not usable(t, cfg_bad):
            excl['unusable_title'] += 1
            continue
        if norm(t) in used_titles:
            excl['dup_with_labelled'] += 1
            continue
        if mid in seen_mid or norm(t) in seen_ttl:
            excl['dup_in_pool'] += 1
            continue
        seen_mid.add(mid)
        seen_ttl.add(norm(t))
        pred = rr.route(t, cfg)
        clean.append({**x, 'pred': pred, 'layer': layer_of(pred, default_target)})
    print('清洗后', len(clean), '排除', dict(excl))
    odd = Counter(x['layer'] for x in clean if x['layer'] not in set(CODE) | {FB_LAYER})
    if odd:
        print('WARN 分层键不在预期内（这些条目会进不了配额）:', dict(odd))

    if not clean:
        print('池为空：检查 freeze 是否带 --full、或先投喂 seed-file。')
        sys.exit(3)

    q, cap = quota_alloc([x['layer'] for x in clean], a.n)
    rnd = random.Random(a.seed)
    picked = []
    for layer in q:
        bucket = sorted([x for x in clean if x['layer'] == layer],
                        key=lambda x: (x['src'], x['title']))
        k = min(q[layer], len(bucket))
        if k:
            picked += rnd.sample(bucket, k)

    # 打乱：否则序号连续同层，标注者能从序号顺序反推
    rnd.shuffle(picked)
    rs, rv = rules_sha(), cfg.get('version')
    blind, key = [], []
    for i, x in enumerate(picked, 1):
        rid = 'H%03d' % i
        p1, p2 = (x['pred'].split('||', 1) + [''])[:2]
        blind.append([rid, x['title'], '', '', ''])
        key.append([rid, x['media_id'], x['layer'], p1, p2,
                    '1' if x['pred'] == default_target else '0',
                    '', x['src'], batch, rv, rs])

    with open(BLINDF, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(BLIND_HEAD)
        w.writerows(blind)
    with open(KEYF, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(KEY_HEAD)
        w.writerows(key)

    need = max(0, MIN_N - len(picked))
    meta = {
        'batch': batch,
        'frame_type': ('history_moves' if a.history_moves else
                       'seed_file' if a.seed_file else 'incremental'),
        'built_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'baseline_frozen_at': base.get('frozen_at'),
        'baseline_full': bool(base.get('full')),
        'n_requested': a.n, 'n_got': len(picked),
        'n_short_of_min': need,
        'sufficient_for_adr': len(picked) >= MIN_N,
        'seed': a.seed, 'rules_version': rv, 'rules_sha': rs,
        'folders_hash': base.get('folders_hash'),
        'pool_raw': len(pool), 'pool_clean': len(clean),
        'pool_sources': diag, 'excluded': dict(excl),
        'capacity': dict(cap), 'quota': dict(q),
        'bias_note': ('heldout = baseline 之后新出现；若 baseline 未带 --full，'
                      '只覆盖「当前未分类残留 + 账本」，会漏掉已被搬走的新条目。'
                      if not a.history_moves else
                      '过渡批次（history_moves）：池来自历史搬移记录，落点由 v3/v4 产生，'
                      '可能被 v5/v6 的失败案例分析间接看过。已剔除 gold_60 / v4 backlog / '
                      'v5 改判对象，但仍不构成 ADR 决策七的正式 holdout——结论不得与正式批次合并。'),
        'exclude_by_title_not_id': 'move_knowledge 会重写 media_id，排除一律按 norm(标题)',
    }
    META.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding='utf-8')
    with open(BATCHES, 'a', encoding='utf-8') as f:
        f.write(json.dumps({'batch': batch, 'ts': meta['built_at'], 'n': len(picked),
                            'rules_sha': rs, 'seed': a.seed,
                            'sources': {k: v for k, v in diag.items()
                                        if isinstance(v, int)}},
                           ensure_ascii=False) + '\n')

    print(f"批次 {batch}: 抽 {len(picked)} 条 (请求 {a.n}) → {BLINDF.name} / {KEYF.name}")
    print('配额', dict(q), '容量', dict(cap))
    if need:
        print(f'INSUFFICIENT：距 n>={MIN_N} 还差 {need} 条。等增量或补 seed-file。')
        print('  参考：零失败时 Wilson 下界≥0.90 需 n≥35；n=%d 时下界约 %.2f'
              % (len(picked), wilson(len(picked), len(picked))[0]))
        if not a.allow_partial:
            sys.exit(3)
    else:
        print('样本量达标（n>=%d），可开始盲标。' % MIN_N)


# ---------- status ----------
def cmd_status(a):
    base = json.loads(BASE.read_text(encoding='utf-8')) if BASE.exists() else None
    if not base:
        print('无基线。先 freeze（建议 --full）。')
        return
    ima = make_ima(a.capture)
    uncat = pool_uncat_live(ima)
    led = pool_ledger(base)
    used_ids, _ = known_ids()
    fresh = [x for x in uncat + led if x['media_id'] not in used_ids]
    print(json.dumps({
        'baseline_frozen_at': base.get('frozen_at'),
        'baseline_full': bool(base.get('full')),
        'uncat_live': len(uncat), 'ledger_new_moves_from_uncat': len(led),
        'usable_estimate': len(fresh), 'min_required': MIN_N,
        'gap': max(0, MIN_N - len(fresh)),
        'note': '不含 base_diff（需 --full 快照）；实际可用池可能更大。',
    }, ensure_ascii=False, indent=1))


# ---------- guard ----------
def cmd_guard(a):
    if not (BLINDF.exists() and KEYF.exists()):
        print('缺 holdout_blind.csv / holdout_key.csv，先 build。')
        sys.exit(2)
    blind = list(csv.DictReader(open(BLINDF, encoding='utf-8-sig')))
    key = {r['序号']: r for r in csv.DictReader(open(KEYF, encoding='utf-8-sig'))}
    filled = [r for r in blind if (r.get('一级夹(填①-⑦)') or '').strip()]
    if not filled:
        print('盲标表还没填：一级夹列全空。')
        sys.exit(2)

    rows = []
    for r in filled:
        lab = (r['一级夹(填①-⑦)'] or '').strip()[:1]
        k = key.get(r['序号'], {})
        rows.append({'id': r['序号'], 'label': lab if lab in CODE else '?',
                     'pred': (k.get('规则预测一级') or '').strip()[:1],
                     'target': (k.get('规则预测一级') or '') + '||' + (k.get('规则预测二级') or ''),
                     'is_fb': k.get('是否兜底') == '1',
                     'layer': k.get('抽样一级', '')})
    dec = [x for x in rows if x['label'] != '?']
    n, nd = len(rows), len(dec)
    hit = sum(1 for x in dec if x['pred'] == x['label'])
    acc = hit / nd if nd else 0.0
    lo, hi = wilson(hit, nd)
    fb_bad = sum(1 for x in dec if x['is_fb'] and x['label'] != '⑥')

    # 冻结校验：规则改过就不是同一批预测了
    shas = {(key[x['id']]['规则sha'] if x['id'] in key else '') for x in rows}
    cur = rules_sha()
    drift = [s for s in shas if s and s != cur]

    per = {}
    for x in dec:
        d = per.setdefault(x['layer'], {'n': 0, 'hit': 0})
        d['n'] += 1
        d['hit'] += (x['pred'] == x['label'])

    any_key = next(iter(key.values()), {})
    verdict, why = [], []
    if nd < MIN_N:
        verdict.append('HOLD：有效样本 %d < %d，不下结论（区间过宽，任何方向都可能）' % (nd, MIN_N))
    if acc < 0.60:
        verdict.append('FAIL-ARCH：精度 <0.60 → 按 ADR 换架构（正文/向量），规则不再加词')
    elif acc < 0.75:
        verdict.append('FAIL：精度 <0.75 → 回退重构（规则表达/覆盖问题），不发布')
    elif lo < 0.90:
        verdict.append('WARN：点估计 %.3f 但下界 %.3f <0.90 → 扩样后再判（未达标）' % (acc, lo))
    else:
        verdict.append('PASS：精度 %.3f，下界 %.3f ≥0.90 → 维持 v%s 架构'
                       % (acc, lo, any_key.get('规则版本', '?')))
    if drift:
        why.append('规则文件已改（key 记录 %s / 现在 %s）：本次预测是冻结值，仍可评，'
                   '但结论只对 key 里的版本成立' % ('/'.join(sorted(drift)), cur))
    if fb_bad:
        why.append('兜底误收 %d 条（兜底样本中错标到非 ⑥ 的）' % fb_bad)

    out = {'batch': any_key.get('批次', ''),
           'n': n, 'decidable': nd, 'hit': hit, 'acc': round(acc, 3),
           'acc_ci95': [round(lo, 3), round(hi, 3)],
           'fallback_wrong': fb_bad,
           'per_layer': {k: {**v, 'acc': round(v['hit'] / v['n'], 3)}
                         for k, v in sorted(per.items())},
           'rules_drift': drift, 'verdict': verdict, 'notes': why}
    (GOLD / 'holdout_report.json').write_text(json.dumps(out, ensure_ascii=False, indent=1),
                                             encoding='utf-8')
    print(json.dumps(out, ensure_ascii=False, indent=1))
    bad = [x for x in dec if x['pred'] != x['label']]
    if bad:
        print(f'\n错判 {len(bad)} 条：')
        for x in bad:
            t = next((r['标题'] for r in blind if r['序号'] == x['id']), '')
            print(f"  {x['id']} 真{x['label']} 判{x['pred']}  {t[:46]}")


def main():
    ap = argparse.ArgumentParser()
    cap = argparse.ArgumentParser(add_help=False)
    cap.add_argument('--capture', default=os.environ.get('IMA_CAPTURE'),
                     help='一次性抓包日志 requests.log（或设 IMA_CAPTURE）')
    sub = ap.add_subparsers(dest='cmd', required=True)

    f = sub.add_parser('freeze', parents=[cap], help='冻结基线（未分类库 + 账本偏移）')
    f.add_argument('--full', action='store_true', help='另记 7 库全量快照（约 20 分钟）')
    f.set_defaults(func=cmd_freeze)

    b = sub.add_parser('build', parents=[cap], help='抽样，产盲标表 + 冻结 key')
    b.add_argument('--n', type=int, default=40)
    b.add_argument('--seed', type=int, default=20261214)
    b.add_argument('--seed-file', default='', help='显式清单 CSV（media_id,标题[,所在夹]）')
    b.add_argument('--history-moves', default='',
                   help='过渡池：读指定日的 classify_moves.jsonl，多日逗号分隔（如 2026-12-10）')
    b.add_argument('--full', action='store_true', help='当前全库再枚举一次做 diff（慢）')
    b.add_argument('--no-live', action='store_true', help='不查未分类库（省调用）')
    b.add_argument('--allow-partial', action='store_true', help='不足 n 也返回 0')
    b.set_defaults(func=cmd_build)

    s = sub.add_parser('status', parents=[cap], help='只读：估算当前可用池')
    s.set_defaults(func=cmd_status)

    g = sub.add_parser('guard', help='标注后结算：达标/回退')
    g.set_defaults(func=cmd_guard)

    a = ap.parse_args()
    a.func(a)


if __name__ == '__main__':
    main()
