#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""spec28 #30：从 v6 候选规则生成「专题词优先」候选规则（只产 candidate）。

唯一改动：在 rules 头部前置两条 ``priority=10`` 的专题规则，让专题词先于通用词命中：
  - Orca   -> ① AI编程与开发工具||①.1.1 工具实测与开源项目（带 Orca 动物义排除词）
  - 土豆姐 -> ① AI编程与开发工具||①.4 提示词工程与方法论
既有 31 条规则对象与相对顺序原样保留（无 priority -> 缺省 0；同值按数组顺序首中）。

硬约束：只写 --out 候选文件，绝不改生产表 scripts/monitor/classify_rules.json，
不改冻结的 holdout key/blind。输出确定性（无时间戳），同输入重跑字节一致。

只读：--src（默认 data/gold/candidate_rules_v6.json）
写入：--out（默认 data/gold/spec28_topic_rules_candidate.json）
用法：
  python scripts/tools/rules_spec28_topics.py \
    --src data/gold/candidate_rules_v6.json \
    --out data/gold/spec28_topic_rules_candidate.json
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts' / 'tools'))
import rule_router as rr  # noqa: E402
from _spec28_io import rules_sha  # noqa: E402

TOPIC_PRIORITY = 10

# 被专题规则接管后须从既有规则摘除的关键词（同 rules_v6.py 的 DROP 机制）：
# v6 的 ①.1.1 规则含裸 'orca' 且无排除词，若保留会让动物义（虎鲸 Orca…）绕过
# 专题规则的 exclude_keywords 仍被截获 → 摘除，由 priority=10 的 Orca 专题规则独占。
DROP = {('① AI编程与开发工具||①.1.1 工具实测与开源项目', 'orca')}

# 专题词表与排除词来自 scripts/tools/topic_review.py:27-40 与
# scripts/tools/topic_folder_inventory.py:26-30（仓库既有唯一口径）。
# 目标二级夹沿用 v6 已存在的 folder key（一级均为 ①，与专题目标 folder 所在库一致）。
TOPIC_RULES = [
    {
        'priority': TOPIC_PRIORITY,
        'topic': 'Orca',
        'target': '① AI编程与开发工具||①.1.1 工具实测与开源项目',
        'keywords': ['orca', 'orca bots', 'orca acp', '豆包 acp', 'worktree'],
        'exclude_keywords': ['虎鲸', '格陵兰鲨', 'greenland', '小头睡鲨', 'shark',
                             'whale', '海兽', '鲨'],
    },
    {
        'priority': TOPIC_PRIORITY,
        'topic': '土豆姐',
        'target': '① AI编程与开发工具||①.4 提示词工程与方法论',
        'keywords': ['土豆姐', '土豆女神', 'lauren tan', '劳伦', 'poteto', 'pstack',
                     'grok bot', 'grokbot'],
        'exclude_keywords': [],
    },
]

# 生成后必须命中的构造标题（烟雾断言，防止专题规则写错顺序/被通用词截获）。
ROUTE_SMOKE = [
    ('7 个神级 Grok Bot 副业焚诀，带你做成人生第一笔生意',
     '① AI编程与开发工具||①.4 提示词工程与方法论'),
    ('poteto 姐分享了 2 套工程治理的焚决',
     '① AI编程与开发工具||①.4 提示词工程与方法论'),
    ('Orca 实测：5 个免费 AI 同时改一个项目',
     '① AI编程与开发工具||①.1.1 工具实测与开源项目'),
    ('用 Orca 管理 MCP 工具链',
     '① AI编程与开发工具||①.1.1 工具实测与开源项目'),
    ('豆包 ACP 客户端上手', '① AI编程与开发工具||①.1.1 工具实测与开源项目'),
    # 动物义排除：orca 被排除词拦下、且 v6 裸 orca 已 DROP，不得误入专题
    ('虎鲸 Orca 的海洋生活', '⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感'),
    ('格陵兰鲨 Orca 研究笔记', '⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感'),
]


def _apply_drop(src_rules):
    """从源规则摘除 DROP 关键词（大小写无关），返回 (cleaned_rules, dropped)。"""
    dropped, cleaned = [], []
    for r in src_rules:
        kws, hit = [], False
        for k in r['keywords']:
            if (r['target'], k) in DROP or (r['target'], k.lower()) in DROP:
                dropped.append((r['target'], k))
                hit = True
                continue
            kws.append(k)
        cleaned.append({**r, 'keywords': kws} if hit else dict(r))
    return cleaned, dropped


def build(src_cfg: dict) -> dict:
    """返回新的 candidate dict；不修改入参。"""
    src_rules = src_cfg.get('rules', [])
    if not src_rules:
        raise SystemExit('src 规则表为空，拒绝生成')
    src_targets = {r['target'] for r in src_rules}

    # --- 专题规则结构硬校验 ---
    errs = []
    seen_topic = set()
    for t in TOPIC_RULES:
        tgt, kws, excl = t.get('target', ''), t.get('keywords', []), t.get('exclude_keywords', [])
        if '||' not in tgt:
            errs.append(f'target 缺 ||: {tgt}')
        if tgt not in src_targets:
            errs.append(f'target 不在源规则表中（会导致 resolve 缺映射）: {tgt}')
        if not kws:
            errs.append(f'keywords 为空: {tgt}')
        if len(kws) != len(set(k.lower() for k in kws)):
            errs.append(f'keywords 重复: {tgt}')
        if not isinstance(t.get('priority'), int) or t['priority'] <= 0:
            errs.append(f'priority 必须为正整数: {t.get("priority")!r}')
        if not isinstance(excl, list):
            errs.append(f'exclude_keywords 必须为 list: {tgt}')
        if t.get('topic') in seen_topic:
            errs.append(f'topic 重复: {t.get("topic")}')
        seen_topic.add(t.get('topic'))
    if errs:
        raise SystemExit('专题规则非法：\n  ' + '\n  '.join(errs))

    # --- DROP 硬校验：target 必须存在；每个词确实被摘掉 ---
    bad_drop = sorted({t for t, _ in DROP} - src_targets)
    if bad_drop:
        raise SystemExit('DROP 的 target 在源规则表不存在：\n  ' + '\n  '.join(bad_drop))
    cleaned_src, dropped = _apply_drop(src_rules)
    if len(dropped) != len(DROP):
        raise SystemExit('DROP 有关键词未命中（写错词？）：期望摘 %d，实际 %d %r'
                         % (len(DROP), len(dropped), dropped))

    new_topic_rules = [{**t} for t in TOPIC_RULES]   # 保留 priority/exclude/topic 供审计
    out_rules = new_topic_rules + cleaned_src

    out = {
        'version': 7,
        'updated': '2026-12-15',
        'spec28_topic_priority': {
            'priority': TOPIC_PRIORITY,
            'scope': '只锁一级夹；二级夹多解只统计不判错（ADR-0005 决策一）',
            'note': '专题规则带 priority=10，router 按 priority 降序、同值按数组顺序首中；'
                    '既有规则缺省 priority=0，顺序不变。',
            'topics': [{'topic': t['topic'], 'target': t['target'], 'priority': t['priority'],
                        'keywords': t['keywords'], 'exclude_keywords': t['exclude_keywords']}
                       for t in TOPIC_RULES],
        },
        'default_target': src_cfg['default_target'],
        'bad_titles': src_cfg.get('bad_titles', []),
        'min_age_seconds': src_cfg.get('min_age_seconds', 900),
        'unknown_time_policy': src_cfg.get('unknown_time_policy', 'allow_with_warning'),
        'unknown_time_note': src_cfg.get('unknown_time_note', ''),
        'rules': out_rules,
        'changelog': list(src_cfg.get('changelog', [])) + [
            'spec28 #30 2026-12-15：前置 2 条 priority=10 专题规则（Orca / 土豆姐），'
            '让专题词先于通用词命中；Orca 专题规则带动物义排除词，并从 ①.1.1 摘除裸 '
            'orca（DROP）以免动物义绕过排除词。既有规则顺序不变。仅 candidate，未提升生产表。'
        ],
    }
    return out


def validate(out: dict, src_cfg: dict) -> None:
    """生成后硬校验：专题规则落地、源规则无丢失/无改写、烟雾路由命中。"""
    src_rules = src_cfg['rules']
    cleaned_src, dropped = _apply_drop(src_rules)
    got_rules = out['rules']
    if len(got_rules) != len(TOPIC_RULES) + len(cleaned_src):
        raise SystemExit('规则条数不符：期望 %d，实际 %d'
                         % (len(TOPIC_RULES) + len(cleaned_src), len(got_rules)))
    # 源规则相对顺序不变，除 DROP 关键词外内容逐条相等
    if got_rules[len(TOPIC_RULES):] != cleaned_src:
        raise SystemExit('既有规则被非预期改动或顺序改变，拒绝写出')
    # DROP 关键词不得残留在任何非专题规则中（否则动物义会被再次截获）
    tail_kws = {}
    for r in got_rules[len(TOPIC_RULES):]:
        tail_kws.setdefault(r['target'], set()).update(k.lower() for k in r['keywords'])
    residue = [(t, k) for t, k in DROP if k.lower() in tail_kws.get(t, set())]
    if residue:
        raise SystemExit('DROP 关键词残留：' + repr(residue))
    # 输出里每条专题规则都在，且带 priority/exclude
    head = got_rules[:len(TOPIC_RULES)]
    for t, r in zip(TOPIC_RULES, head):
        if r.get('target') != t['target'] or r.get('priority') != t['priority']:
            raise SystemExit(f'专题规则未落地: {t["target"]}')
    # 烟雾路由：构造标题必须落专题目标（或按排除词落兜底）
    for title, expect in ROUTE_SMOKE:
        got = rr.route(title, out)
        if got != expect:
            raise SystemExit(f'专题路由烟雾断言失败: {title!r} -> {got!r}, 期望 {expect!r}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', default=str(ROOT), help='仓库根目录（默认按脚本位置解析）')
    ap.add_argument('--src', default='data/gold/candidate_rules_v6.json')
    ap.add_argument('--out', default='data/gold/spec28_topic_rules_candidate.json')
    a = ap.parse_args()

    root = Path(a.root).resolve()
    src = Path(a.src)
    if not src.is_absolute():
        src = root / src
    out_path = Path(a.out)
    if not out_path.is_absolute():
        out_path = root / out_path

    if src.resolve() == out_path.resolve():
        raise SystemExit('--src 与 --out 不能相同（避免覆盖 v6 候选）')
    if 'classify_rules.json' in out_path.name:
        raise SystemExit('拒绝写生产规则表 classify_rules.json；本脚本只产 candidate')

    src_cfg = rr.load_rules(src)
    out = build(src_cfg)
    validate(out, src_cfg)

    payload = json.dumps(out, ensure_ascii=False, indent=1) + '\n'
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(payload, encoding='utf-8')
    sha = rules_sha(out_path)
    print(f'写出 {out_path}')
    print(f'规则 {len(out["rules"])} 条（+{len(TOPIC_RULES)} 专题），rules_sha={sha}')


if __name__ == '__main__':
    main()
