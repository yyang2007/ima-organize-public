#!/usr/bin/env python3
"""核查各库根目录平铺散文件数（media_type != 99）。

历史两次修复：
1) 2026-12-12：原版用 `offset` 分页，而 get_knowledge_list 是 cursor 分页，
   服务端忽略 offset → 每页重复同一批、is_end 永不为真 → 死循环且无输出，
   历史「根目录平铺 0」全是假绿。改 cursor 分页 + 页数上限。
2) 2026-12-12（本轮）：① 7 个归档库 ID 不再硬编码，从重组 state 的 kbs 读；
   ② 抽出 audit() 供 verify_pipeline 直接调用（守卫不再自己写一套分页，
      避免两套实现再次分叉）；③ 归档库发现首条散文件即提前退出（只需判
      0/非 0），未分类库全量计数（用于积压阈值对比）。

数据访问走 ima module（内部 reader）：归档库名取自重组 state（IMA_STATE）的 kbs
键，未分类库名取自 config.json 的 kb_name，内部数值编号统一由
Ima.knowledge_bases() 解析；请求头来自一次性抓包日志（--capture 或环境变量
IMA_CAPTURE，要求 x-ima-cookie 含 IMA-TOKEN）。list_folder 自动翻完根目录全部
分页，因此这里不再需要 max_pages / stop_at 提前退出（归档库根目录通常只有
几十个文件夹）。

口径：
- 归档库 ①~⑦ 根平铺必须为 0（任何散文件都是漏归档）。
- 未分类库根平铺是"在途队列"，不要求 0；是否积压交给调用方按当日新增数判定。

用法：
  python check_root_flat.py --capture PATH    # 全量表格（含未分类）
  python check_root_flat.py --capture PATH --json  # 机器可读
  python check_root_flat.py --capture PATH ① ⑤    # 只查指定库
退出码：0 全部归档库平铺为 0；1 有归档库非零；2 有接口错误。
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from ima import Ima, ImaError  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT = Path(os.environ.get('IMA_ROOT_FLAT_OUT', str(REPO_ROOT / 'outputs/root_flat_audit.json'))).expanduser()
CONFIG = Path(os.environ.get('IMA_CONFIG', str(REPO_ROOT / 'scripts/monitor/config.json'))).expanduser()
ARCHIVE_ORDER = ('①', '②', '③', '④', '⑤', '⑥', '⑦')


def state_path():
    """归位事实源（.ima_reorg.state.json）路径；由 IMA_STATE 指定。"""
    raw = os.environ.get('IMA_STATE')
    if not raw:
        raise RuntimeError('IMA_STATE is required for online checks; see config/credentials.example.env')
    return Path(raw).expanduser()


def uncat_kb_name():
    try:
        return json.loads(CONFIG.read_text(encoding='utf-8'))['knowledge_base']['kb_name']
    except Exception:
        return '未分类'


def archive_names():
    """归档库名（按 ①~⑦ 排序）：唯一来源是重组 state 的 kbs 键。"""
    kbs = json.loads(state_path().read_text(encoding='utf-8')).get('kbs') or {}
    return sorted(kbs, key=lambda s: (ARCHIVE_ORDER.index(s[0])
                                      if s and s[0] in ARCHIVE_ORDER else 9, s))


def resolve_names(ima, names):
    """按库名解析内部数值编号；缺库直接报错，不猜测。"""
    avail = {k.name: k.internal_id for k in ima.knowledge_bases()}
    missing = [n for n in names if n not in avail]
    if missing:
        raise ImaError('知识库列表里找不到: %s；可用: %s' % (', '.join(missing), ', '.join(avail)))
    return {n: avail[n] for n in names}


def targets(ima):
    """归档库映射 {库名: 内部编号}，顺序与 ARCHIVE_ORDER 一致。"""
    return resolve_names(ima, archive_names())


def count(ima, kb):
    """统计根目录条目数（文件夹 vs 散文件）。

    返回 dict(flat, folders, pages, err, samples)。读失败不抛，写入 err。
    """
    try:
        listing = ima.list_folder(kb, '')
    except ImaError as e:
        return {'flat': 0, 'folders': 0, 'pages': 0, 'err': str(e), 'samples': []}
    flat = 0
    folders = 0
    samples = []
    for it in listing.items:
        if it.is_folder:
            folders += 1
        else:
            flat += 1
            if len(samples) < 5:
                samples.append({'media_id': it.media_id,
                                'title': (it.title or '')[:60]})
    return {'flat': flat, 'folders': folders, 'pages': listing.pages,
            'err': None, 'samples': samples}


def _selected(only, name, kb):
    """only 可写库名前缀（①）、全名或内部编号。"""
    return name in only or kb in only or any(o and name.startswith(o) for o in only)


def audit(only=None, stop_at_archive=1, pause=1.0, verbose=False, ima=None, capture=None):
    """返回 {'archive': {name: count_result}, 'uncat': count_result, 'ts': str}。

    stop_at_archive 仅为兼容 verify_pipeline 的既有调用保留：现在由
    ima.list_folder 一次翻完根目录，不再提前退出，计数因此更准确。
    """
    if ima is None:
        capture = capture or os.environ.get('IMA_CAPTURE')
        if not capture:
            raise RuntimeError('缺少抓包日志：用 --capture PATH 或环境变量 IMA_CAPTURE 指定 requests.log')
        ima = Ima.from_capture(capture)
    arch = targets(ima)
    res = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S'), 'archive': {}, 'uncat': None}
    for name, kb in arch.items():
        if only and not _selected(only, name, kb):
            continue
        r = count(ima, kb)
        r['kb'] = kb
        res['archive'][name] = r
        if verbose:
            print('%-22s flat=%4d folders=%4d pages=%2d %s %s'
                  % (name, r['flat'], r['folders'], r['pages'],
                     'OK' if not r['flat'] else 'FAIL', r['err'] or ''), flush=True)
        time.sleep(pause)
    if not only:
        name = uncat_kb_name()
        kb = resolve_names(ima, [name])[name]
        r = count(ima, kb)  # 全量，供阈值判定
        r['kb'] = kb
        res['uncat'] = r
        if verbose:
            print('%-22s flat=%4d folders=%4d pages=%2d %s %s'
                  % ('未分类', r['flat'], r['folders'], r['pages'],
                     'OK' if not r['flat'] else 'BUSY', r['err'] or ''), flush=True)
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description='核查 IMA 各库根目录平铺散文件数')
    ap.add_argument('only', nargs='*', help='只查指定库（库名或内部编号），如 ① ⑤')
    ap.add_argument('--json', action='store_true', dest='as_json', help='输出机器可读 JSON')
    ap.add_argument('--capture', default=os.environ.get('IMA_CAPTURE'),
                    help='一次性抓包日志 requests.log（或设 IMA_CAPTURE）')
    ap.add_argument('--pause', type=float, default=1.0, help='库间停顿秒数')
    ns = ap.parse_args(argv)
    if not ns.capture:
        raise SystemExit('缺少抓包日志：用 --capture PATH 或环境变量 IMA_CAPTURE 指定 requests.log')
    ima = Ima.from_capture(ns.capture)
    only = set(ns.only) or None
    res = audit(only=only, pause=ns.pause, verbose=not ns.as_json, ima=ima)

    if ns.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        bad = ['%s=%d' % (k, v['flat']) for k, v in res['archive'].items() if v['flat']]
        for k, v in res['archive'].items():
            if v['flat']:
                for s in v['samples'][:3]:
                    print('     - %s %s' % (s['media_id'], s['title']))
        if res['uncat']:
            print('未分类根在途 %d 条（非门禁，阈值由调用方判定）' % res['uncat']['flat'])
        print('\n非零归档库：' + (', '.join(bad) if bad else '无'))
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding='utf-8')
        print('SAVED %s' % OUT)

    errs = [v for v in res['archive'].values() if v['err']]
    if errs:
        return 2
    return 1 if any(v['flat'] for v in res['archive'].values()) else 0


if __name__ == '__main__':
    sys.exit(main())
