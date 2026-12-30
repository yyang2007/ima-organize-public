#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规则路由 deep module（Spec #8 / ticket #2；spec28 #30 扩 priority / exclude）。

唯一收口「加载规则表主事实源 + 标题归一化 + 按序首中 + 全名 target 解析」。
口径与旧实现 ``build_mapping.route_by_rules`` / ``gold_eval.route`` 完全一致；
旧实现本 ticket 不删，调用方不改，兼容别名供后续薄壳 re-export。
spec28 #30：规则可带 ``priority``（降序，缺省 0，同值保持数组顺序）与
``exclude_keywords``（命中任一即跳过该规则）；无 priority 时行为与 v6 完全一致。

import 期无副作用：只构造 Path 常量，不读文件、不写文件、不联网。
默认自检只用内存 ROUTE_FIXTURE 与 tempfile 临时目录，不碰主事实源与 holdout 冻结 key；
显式传 --rules <path> 时才只读外部规则表做 9 条 ROUTE_CASES parity。
"""
import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / 'scripts' / 'monitor' / 'classify_rules.json'


def load_rules(path=None) -> dict:
    """只读加载规则表；默认读 RULES，可用 path 覆盖（自检用临时文件）。"""
    return json.loads((path or RULES).read_text(encoding='utf-8'))


def norm(s) -> str:
    """去所有空白 + 小写，与旧 build_mapping._norm / gold_eval._norm 同口径。"""
    return re.sub(r'\s+', '', s or '').lower()


def ordered_rules(cfg) -> list:
    """按 priority 降序（缺省 0），同 priority 保持原数组顺序（稳定排序）。

    仅在存在 priority 字段时才排序，无 priority 时原样返回，确保 v6 及以前
    规则表「顺序首中」语义逐字节不变（spec28 #30 专题词优先）。
    """
    rules = cfg.get('rules', [])
    if not any('priority' in r for r in rules):
        return rules
    return sorted(rules, key=lambda r: -int(r.get('priority', 0) or 0))


def route_detail(title, cfg, norm_fn=None):
    """单次遍历返回 (target, 原始命中词, 命中的 rule)；未命中 rule 为 None。

    这是唯一路由实现：route / matched_rule 都是它的薄壳，避免调用方为了拿
    命中规则再遍历一遍配置（spec28 code review：Feature Envy + 双遍路由）。
    """
    nf = norm if norm_fn is None else norm_fn
    t = nf(title if title is not None else '')
    for r in ordered_rules(cfg):
        excl = r.get('exclude_keywords') or []
        if excl:
            ex = [nf(x) for x in excl]
            if any(x and x in t for x in ex):
                continue
        for k in r.get('keywords', []):
            nk = nf(k)
            if nk and nk in t:
                return r['target'], k, r
    return cfg['default_target'], None, None


def matches_all(title, cfg, norm_fn=None):
    """只读收集全部命中规则 [(target, 原始命中词, rule)]，按 ordered_rules 顺序。

    与 route 共用 ordered_rules / exclude_keywords / norm 口径，但**不改变首中
    路由语义**：route/route_detail 仍只返回第一条命中。本函数仅供 MULTI_MATCH
    审计分桶（spec #34 / #36；ADR-0005 决策一：一级夹不同才算真多解，二级夹
    差异仅记录不判错），不得用于选择搬移目标。
    """
    nf = norm if norm_fn is None else norm_fn
    t = nf(title if title is not None else '')
    found = []
    for r in ordered_rules(cfg):
        excl = r.get('exclude_keywords') or []
        if excl:
            ex = [nf(x) for x in excl]
            if any(x and x in t for x in ex):
                continue
        for k in r.get('keywords', []):
            nk = nf(k)
            if nk and nk in t:
                found.append((r['target'], k, r))
                break  # 单条规则内只记首个命中词，与 route_detail 同口径
    return found


def route(title, cfg, with_kw=False, norm_fn=None):
    """按 priority 降序、同 priority 按 cfg['rules'] 顺序首中；返回全名 target。

    可选附原始命中关键词。规则若带 exclude_keywords 且标题命中任一排除词，
    则跳过该规则（如 Orca 动物义排除，spec28 #30）。
    norm_fn 缺省为 norm。命中返回 r['target']；with_kw=True 返回
    (r['target'], 原始关键词 k)。未命中返回 default_target /
    (default_target, None)。
    """
    target, keyword, _ = route_detail(title, cfg, norm_fn)
    return (target, keyword) if with_kw else target


def matched_rule(title, cfg, norm_fn=None):
    """返回 (首个命中的 rule, 原始命中词)，口径与 route 完全一致。"""
    _, keyword, rule = route_detail(title, cfg, norm_fn)
    return rule, keyword


def resolve(full_key, folders):
    """校验 folders 中键存在且含 '||'，返回 (一级.strip(), 二级.strip(), fid)。

    缺键 / 空 fid / 无分隔符一律返回 None（SKIP），不回退到库根目录。
    """
    fid = folders.get(full_key)
    if not fid or '||' not in full_key:
        return None
    tgt, sub = full_key.split('||', 1)
    return tgt.strip(), sub.strip(), fid


# 兼容别名：薄壳 re-export 时调用方 import 行不变，返回纯 target 与旧实现一致。
route_by_rules = lambda title, cfg: route(title, cfg)
resolve_target = resolve


# 抄自 _automation_runs/2026-12-10/_verify_round4_offline.py:43-62（v2 快照）。
# 该快照 import 期有副作用（读主 state、跑分类），故内嵌字面量而不 import。
ROUTE_CASES = [
    ('T3 Code 使用与架构走读 第3期：线程与权限',
     '① AI编程与开发工具||①.1.1 工具实测与开源项目'),
    ('58k星 OpenSpec 管规划，Superpowers 实战',
     '① AI编程与开发工具||①.4 提示词工程与方法论'),
    ('量化多因子策略回测：择时与仓位风控',
     '⑤ 投资量化与 AI 金融||⑤.1 量化策略与回测'),
    ('A股复盘：大盘涨停板与板块轮动',
     '⑤ 投资量化与 AI 金融||⑤.2 市场与行情'),
    ('初中数学几何简便运算与拆和凑',
     '⑥ 个人笔记与思维方法||⑥.6.2 数学与思维训练'),
    ('Claude Code 与 MCP 工具链实践',
     '① AI编程与开发工具||①.2 MCP与开发工具链'),
    ('MCP 插件 sdk 接入 实战',
     '① AI编程与开发工具||①.2 MCP与开发工具链'),
    ('趋势占比与信号更新',
     '⑥ 个人笔记与思维方法||⑥.4.2 科技与产业观察'),
    ('随手记一则',
     '⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感'),
]

# 默认自检专用：仅覆盖 9 条 ROUTE_CASES 的最小内联规则，零生产表读取。
# 每条用例一个独特关键词；命中同一 ①.2 的第 6/7 条合并为同一 rule 的两个关键词。
ROUTE_FIXTURE = {
    'rules': [
        {'target': '① AI编程与开发工具||①.1.1 工具实测与开源项目', 'keywords': ['t3code']},
        {'target': '① AI编程与开发工具||①.4 提示词工程与方法论', 'keywords': ['openspec']},
        {'target': '⑤ 投资量化与 AI 金融||⑤.1 量化策略与回测', 'keywords': ['多因子']},
        {'target': '⑤ 投资量化与 AI 金融||⑤.2 市场与行情', 'keywords': ['涨停板']},
        {'target': '⑥ 个人笔记与思维方法||⑥.6.2 数学与思维训练', 'keywords': ['初中数学']},
        {'target': '① AI编程与开发工具||①.2 MCP与开发工具链',
         'keywords': ['claudecode', 'mcp插件']},
        {'target': '⑥ 个人笔记与思维方法||⑥.4.2 科技与产业观察', 'keywords': ['趋势占比']},
    ],
    'default_target': '⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感',
}


def _self_test(rules_path=None):
    checks = []

    def check(name, ok, detail=''):
        checks.append((name, bool(ok), detail))

    # 1) 默认内存 ROUTE_FIXTURE（--rules 时为显式外部表）+ 9 条真实路由用例
    cfg = ROUTE_FIXTURE if rules_path is None else load_rules(Path(rules_path))
    source = '内存 ROUTE_FIXTURE' if rules_path is None else str(rules_path)
    check('规则表只读加载（%s）' % source,
          isinstance(cfg, dict) and len(cfg.get('rules', [])) > 0,
          'rules=%d' % len(cfg.get('rules', [])))
    for i, (title, expect) in enumerate(ROUTE_CASES, 1):
        got = route(title, cfg)
        check('ROUTE_CASES[%d] %s' % (i, title[:16]), got == expect,
              'got=%r expect=%r' % (got, expect))

    # 2) 合成 cfg：去空白、小写、顺序首中、全名 target、with_kw、兜底
    c = {'rules': [{'target': 'T||S', 'keywords': ['ai编程']}],
         'default_target': 'D||E'}
    c_upper = {'rules': [{'target': 'T||S', 'keywords': ['AI编程']}],
               'default_target': 'D||E'}
    c_order = {'rules': [
        {'target': 'FIRST||1', 'keywords': ['共享词']},
        {'target': 'SECOND||2', 'keywords': ['共享词', '更具体']},
    ], 'default_target': 'D||E'}

    check('去空白「AI 编程」vs「ai编程」', route('AI  编程 实战', c) == 'T||S',
          'got=%r' % (route('AI  编程 实战', c),))
    check('小写（关键词大写/标题小写）', route('ai编程实战', c_upper) == 'T||S',
          'got=%r' % (route('ai编程实战', c_upper),))
    check('小写（关键词小写/标题大写）', route('AI编程实战', c) == 'T||S',
          'got=%r' % (route('AI编程实战', c),))
    check('顺序首中', route('共享词 更具体', c_order) == 'FIRST||1',
          'got=%r' % (route('共享词 更具体', c_order),))
    got = route('共享词', c_order)
    check('返回全名 target', got == 'FIRST||1' and '||' in got, 'got=%r' % (got,))
    got = route('AI 编程 实战', c, with_kw=True)
    check('with_kw=True 返回原始命中词', got == ('T||S', 'ai编程'), 'got=%r' % (got,))
    got = route('共享词 更具体', c_order, with_kw=True)
    check('with_kw=True 顺序首中命中词', got == ('FIRST||1', '共享词'), 'got=%r' % (got,))
    check('兜底 target', route('完全不相干的标题', c) == 'D||E',
          'got=%r' % (route('完全不相干的标题', c),))
    got = route('完全不相干的标题', c, with_kw=True)
    check('兜底 with_kw=(default,None)', got == ('D||E', None), 'got=%r' % (got,))
    check('norm_fn 自定义生效',
          route('AbC', {'rules': [{'target': 'X||Y', 'keywords': ['ABC']}],
                        'default_target': 'D||E'}, norm_fn=lambda s: (s or '').lower()) == 'X||Y')

    # 2b) priority 优先于数组顺序；同 priority 保持顺序首中（spec28 #30）
    c_prio = {'rules': [
        {'target': 'GENERIC||0', 'keywords': ['agent']},
        {'target': 'TOPIC||10', 'keywords': ['土豆姐'], 'priority': 10},
    ], 'default_target': 'D||E'}
    check('priority 高的规则优先于数组靠前的通用规则',
          route('土豆姐调教 agent', c_prio) == 'TOPIC||10',
          'got=%r' % (route('土豆姐调教 agent', c_prio),))
    c_same = {'rules': [
        {'target': 'FIRST||1', 'keywords': ['共享词'], 'priority': 5},
        {'target': 'SECOND||2', 'keywords': ['共享词', '更具体'], 'priority': 5},
    ], 'default_target': 'D||E'}
    check('同 priority 保持数组顺序首中',
          route('共享词 更具体', c_same) == 'FIRST||1',
          'got=%r' % (route('共享词 更具体', c_same),))

    # 2c) exclude_keywords 命中即跳过该规则（Orca 动物义不被专题截获）
    c_excl = {'rules': [
        {'target': 'TOPIC||10', 'keywords': ['orca'], 'priority': 10,
         'exclude_keywords': ['虎鲸', '格陵兰鲨', '鲨']},
    ], 'default_target': 'D||E'}
    check('exclude_keywords 命中跳过专题规则',
          route('虎鲸 Orca 的海洋生活', c_excl) == 'D||E',
          'got=%r' % (route('虎鲸 Orca 的海洋生活', c_excl),))
    check('exclude_keywords 未命中时专题规则仍命中',
          route('Orca 实测上手', c_excl) == 'TOPIC||10',
          'got=%r' % (route('Orca 实测上手', c_excl),))

    # 3) resolve：命中、缺键、无分隔符、空 fid；绝不回退库根目录
    folders = {'T||S': 'folder-123', '  SP||ACED  ': 'folder-9'}
    check('resolve 命中并 strip', resolve('T||S', folders) == ('T', 'S', 'folder-123'),
          'got=%r' % (resolve('T||S', folders),))
    check('resolve strip 键', resolve('SP||ACED', {'  SP||ACED  ': 'folder-9'}) is None)
    check('resolve 命中 strip 后键可解',
          resolve('  SP||ACED  ', folders) == ('SP', 'ACED', 'folder-9'),
          'got=%r' % (resolve('  SP||ACED  ', folders),))
    check('resolve 缺键返回 None（不回退库根目录）',
          resolve('MISSING||SUB', folders) is None,
          'got=%r' % (resolve('MISSING||SUB', folders),))
    check('resolve 无 || 返回 None', resolve('NOSEP', {'NOSEP': 'fid'}) is None)
    check('resolve 空 fid 返回 None', resolve('T||S', {'T||S': ''}) is None)

    # 4) 兼容别名返回纯 target，与旧 build_mapping 一致
    check('别名 route_by_rules 返回纯 target',
          route_by_rules('AI 编程 实战', c) == 'T||S',
          'got=%r' % (route_by_rules('AI 编程 实战', c),))
    check('别名 resolve_target 等同 resolve', resolve_target is resolve)

    # 4b) matches_all：只读多解审计，不改首中语义（spec #34 / #36，ADR-0005）
    all_hits = matches_all('共享词 更具体', c_order)
    check('matches_all 收集全部命中且 rule_router 首中不变',
          [h[0] for h in all_hits] == ['FIRST||1', 'SECOND||2']
          and route('共享词 更具体', c_order) == 'FIRST||1'
          and [h[1] for h in all_hits] == ['共享词', '共享词'])
    check('matches_all 遵守 exclude_keywords（动物义不截获）',
          matches_all('虎鲸 Orca 的海洋生活', c_excl) == []
          and [h[0] for h in matches_all('Orca 实测上手', c_excl)] == ['TOPIC||10'])
    check('matches_all 未命中返回空列表', matches_all('完全不相干', c) == [])

    # 5) 仅用 tempfile 验证显式 path 加载，不写主事实源 / holdout
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'rules.json'
        p.write_text(json.dumps(c, ensure_ascii=False), encoding='utf-8')
        loaded = load_rules(p)
        check('load_rules(path) 临时文件只读', loaded == c and route('AI 编程', loaded) == 'T||S',
              'loaded=%r' % (loaded,))

    failed = [(n, d) for n, ok, d in checks if not ok]
    if failed:
        for name, detail in failed:
            print('SELFTEST FAIL: %s | %s' % (name, detail), file=sys.stderr)
        print('SELFTEST FAIL: %d/%d checks failed' % (len(failed), len(checks)), file=sys.stderr)
        return 1
    print('SELFTEST PASS (%d checks, %d ROUTE_CASES)' % (len(checks), len(ROUTE_CASES)))
    return 0


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--rules', default=None,
                    help='显式只读外部规则表做 9 条 ROUTE_CASES parity；默认只用内存 ROUTE_FIXTURE')
    a = ap.parse_args()
    sys.exit(_self_test(a.rules))
