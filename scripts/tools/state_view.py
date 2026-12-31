#!/usr/bin/env python3
"""只读状态视图（S1）：汇总事实源与未分类库现状，输出三类分布加终态清单。

不建表、不写业务状态、不改 IMA。按 Q6，只对可解析出四元组的历史键算
article_id，无法派生的保留原键并标注，不猜测不填补。

数据访问走 ima module（内部 reader）：未分类库按 config.json 的 kb_name 从
Ima.knowledge_bases() 解析内部编号；请求头来自一次性抓包日志（--capture 或
环境变量 IMA_CAPTURE，要求 x-ima-cookie 含 IMA-TOKEN）；归位事实源路径由
环境变量 IMA_STATE 指定。

用法：python state_view.py [--out report.json] [--run-dir DIR] --capture /path/requests.log
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(r'<repo_root>')
STATE_MONITOR = Path(r'<session_dir>\monitor\state.json')
CONFIG = Path(os.environ.get('IMA_CONFIG', r'<repo_root>/scripts/monitor/config.json'))

sys.path.insert(0, str(Path(__file__).parent))
from ima import Ima, ImaError  # noqa: E402
import build_mapping as bm  # noqa: E402


def article_id(url):
    """从完整长链派生稳定主键；短链/读书 reviewId 返回 None。"""
    m = re.search(r'__biz=([^&]+).*?mid=(\d+).*?idx=(\d+).*?sn=([0-9a-f]+)', url or '')
    if not m:
        return None
    return hashlib.sha1('|'.join(m.groups()).encode('utf-8')).hexdigest()[:16]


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


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default='', help='可选，把报告写成 JSON 文件')
    ap.add_argument('--run-dir', default='', help='当日运行目录')
    ap.add_argument('--capture', default=os.environ.get('IMA_CAPTURE'),
                    help='一次性抓包日志 requests.log（或设 IMA_CAPTURE）')
    a = ap.parse_args(argv)
    if not a.capture:
        raise SystemExit('缺少抓包日志：用 --capture PATH 或环境变量 IMA_CAPTURE 指定 requests.log')

    today = time.strftime('%Y-%m-%d')
    run_dir = a.run_dir or str(ROOT / '_automation_runs' / today)

    mon = json.loads(STATE_MONITOR.read_text(encoding='utf-8')) if STATE_MONITOR.exists() else {}
    imported = mon.get('imported') or {}
    derivable = sum(1 for u in imported if article_id(u))
    underivable = len(imported) - derivable

    sp = state_path()
    st = json.loads(sp.read_text(encoding='utf-8'))
    cfg = bm.load_rules()
    ima = Ima.from_capture(a.capture)
    kb = resolve_uncat_kb(ima)
    items, err = list_uncat_root(ima, kb)
    imp_times = bm.import_time_index()
    prog_times = bm.progress_time_index(run_dir)
    ready, waiting, too_young, unknown = bm.classify(
        items, cfg, int(cfg.get('min_age_seconds', 900)), imp_times, prog_times)

    report = {
        'date': today,
        'uncat_kb': kb,
        'err': err,
        '采集事实源': {
            'path': str(STATE_MONITOR),
            'imported': len(imported),
            '可派生article_id': derivable,
            '无法派生_保留原键': underivable,
            'fingerprints': len(mon.get('fingerprints') or {}),
            'runs': len(mon.get('runs') or []),
        },
        '归位事实源': {
            'path': str(sp),
            'kbs': len(st.get('kbs') or {}),
            'folders': len(st.get('folders') or {}),
            'moved_ids': len(st.get('moved_ids') or []),
            'failed_ids': len(st.get('failed_ids') or []),
            'poison_ids': len(st.get('poison_ids') or []),
            'daily_used': st.get('daily_used'),
            'date': st.get('date'),
        },
        '未分类库三类分布': {
            '总数': len(items),
            '已解析可搬': len(ready),
            '未解析': len(waiting),
            '解析中_未满观察窗口': len(too_young),
            '时间未知': unknown,
        },
        '终态清单': {
            'failed_ids': (st.get('failed_ids') or [])[:20],
            'poison_ids': (st.get('poison_ids') or [])[:20],
        },
        '完成判定_Q2': {
            '未分类库根目录平铺0': len(items) == 0,
            '说明': '七库根目录平铺需由阶段 A 结构铁律核查结果补充；报表与主事实源不一致时按主事实源判定未完成',
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print('报告 -> %s' % a.out, flush=True)


if __name__ == '__main__':
    main()
