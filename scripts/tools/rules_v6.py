#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
用途：基于 v5 生成候选规则 v6（只加"类级"关键词，不动规则顺序）
只读：scripts/monitor/classify_rules.json
写入：data/gold/candidate_rules_v6.json（不触碰生产文件）
用法：python scripts/tools/rules_v6.py && python scripts/tools/gold_eval.py --rules data/gold/candidate_rules_v6.json --labels revised
设计约束（防过拟合）：
  - 只加术语/产品名/固定搭配，不加"教程/实战/详解"这类泛词
  - 单书/单项目词（pumpkin、flaml）单独列出并计入"单点修复"，便于事后审计
  - 每加一个词都要能说出它覆盖哪一类标题，而不是哪一条标题
"""
import json
import sys
from pathlib import Path

ROOT = Path(r'<repo_root>')
sys.path.insert(0, str(ROOT / 'scripts' / 'tools'))
import rule_router as rr  # noqa: E402

SRC = ROOT / 'scripts' / 'monitor' / 'classify_rules.json'
OUT = ROOT / 'data' / 'gold' / 'candidate_rules_v6.json'

# 需要摘掉的误伤词：'ade' 会命中 dataloader / shade / parade 等
DROP = {('① AI编程与开发工具||①.1.1 工具实测与开源项目', 'ade')}

# target -> 追加关键词（按"类"来写）
ADD = {
    # ⑤ 行情/盘面：均线系、量能系、买卖法 —— 一类技术分析词
    '⑤ 投资量化与 AI 金融||⑤.2 市场与行情': [
        '均线', '换手率', '成交额', '成交量', '缩量', '放量', '洗盘', '量价',
        '盘口', '买入法', '主力资金', 'k线', '技术形态',
        '日线', '周线', '月线', '三线'],
    # ② LLM 工程框架/平台
    '② 大模型与深度学习||②.1 LLM基础与RAG': [
        'langgraph', 'langchain', 'openrlhf', 'maxkb', 'rlhf', '智能体平台',
        'agent 框架'],
    # ③ AutoML / ML 工具库
    '③ 机器学习与数据科学||③.2 传统ML算法': [
        'flaml', 'automl', 'ml库', '模型调参', '超参数'],
    # ⑦ 审计/财务固定搭配
    '⑦ 政府审计与财务合规||⑦.4 法规依据与问题清单整改': [
        '中央八项规定', '八项规定', '巡察', '疑点', '虚列', '套取资金'],
    '⑦ 政府审计与财务合规||⑦.5 财会税务与内控管理': [
        '银行存款', '费用科目', '社保基金', '预算编制', '收支结构', '记账凭证'],
    # ① 前端/语言生态评论
    '④ 后端架构与基础设施||④.2 数据库与存储': [
        'elasticsearch', 'es聚合', 'es字段'],
}

# 新增规则（顺序敏感：插到"兜底"类规则之前，避免被 ⑥.4.x 抢走）
NEW_RULES = [
    {'target': '① AI编程与开发工具||①.8 开源项目文档',
     'keywords': ['pumpkin', '南瓜书']},
    # 前端/语言生态评论：原先没有 ①.1.5 规则，ADD 到不存在的 target 会被静默丢弃
    {'target': '① AI编程与开发工具||①.1.5 行业动态与人物观点',
     'keywords': ['typescript', '前端框架', '前端圈', 'javascript', 'react', 'vue']},
]


def main():
    cfg = rr.load_rules()
    rules = []
    dropped, added = [], []
    for r in cfg['rules']:
        kws = []
        for k in r['keywords']:
            if (r['target'], k) in DROP or (r['target'], k.lower()) in DROP:
                dropped.append((r['target'], k))
                continue
            kws.append(k)
        for t, add in ADD.items():
            if r['target'] == t:
                for k in add:
                    if k not in kws:
                        kws.append(k)
                        added.append((t, k))
        rules.append({**r, 'keywords': kws})

    # 新增规则插在 ⑥.4.1 之前（保持"具体 → 泛化"顺序）
    idx = next((i for i, r in enumerate(rules) if r['target'].startswith('⑥.4')), len(rules))
    rules[idx:idx] = NEW_RULES
    for nr in NEW_RULES:
        added.extend((nr['target'], k) for k in nr['keywords'])

    # 硬校验：ADD / DROP / NEW_RULES 三类写错名字会被静默丢弃或静默残留（已踩过两次），必须报错
    src_targets = {r['target'] for r in cfg['rules']}
    existing = src_targets | {nr['target'] for nr in NEW_RULES}

    # ADD：target 必须存在于源规则或 NEW_RULES；每个 target 至少一个词真的加进去
    missing = sorted(set(ADD) - existing)
    if missing:
        raise SystemExit('ADD 里的 target 在规则表和新规则里都不存在，会被静默丢弃：\n  '
                         + '\n  '.join(missing))
    applied = {t for t, _ in added}
    never = sorted(set(ADD) - applied)
    if never:
        raise SystemExit('这些 target 一个词都没加进去（关键词已存在？）：\n  ' + '\n  '.join(never))

    # DROP：每个 target 必须存在于源规则；生成后该 target 下不得再出现 DROP 的关键词
    bad_drop = sorted({t for t, _ in DROP} - src_targets)
    if bad_drop:
        raise SystemExit('DROP 里的 target 在源规则表里不存在，会被静默丢弃：\n  '
                         + '\n  '.join(bad_drop))
    out_kws = {}
    for r in rules:
        out_kws.setdefault(r['target'], []).extend(k.lower() for k in r['keywords'])
    residue = sorted({(t, k) for t, k in DROP if k.lower() in out_kws.get(t, [])})
    if residue:
        raise SystemExit('DROP 的关键词在生成后仍残留于 target：\n  '
                         + '\n  '.join(f'{t}: {k}' for t, k in residue))

    # NEW_RULES：结构合法、不与源规则重复、内部无重复；生成后每条都出现在输出 rules 中
    invalid, seen_new = [], set()
    for nr in NEW_RULES:
        t, kws = nr.get('target', ''), nr.get('keywords', [])
        if '||' not in t:
            invalid.append(f'target 缺 ||: {t}')
        if not kws:
            invalid.append(f'keywords 为空: {t}')
        if t in src_targets:
            invalid.append(f'target 与源规则重复: {t}')
        if t in seen_new:
            invalid.append(f'NEW_RULES 内部 target 重复: {t}')
        seen_new.add(t)
    if invalid:
        raise SystemExit('NEW_RULES 非法：\n  ' + '\n  '.join(invalid))
    out_targets = {r['target'] for r in rules}
    not_landed = sorted({nr['target'] for nr in NEW_RULES} - out_targets)
    if not_landed:
        raise SystemExit('NEW_RULES 未全部出现在输出 rules 中：\n  ' + '\n  '.join(not_landed))

    out = {
        'version': 6,
        'updated': '2026-12-13',
        'default_target': cfg['default_target'],
        'bad_titles': cfg.get('bad_titles', []),
        'min_age_seconds': cfg.get('min_age_seconds', 900),
        'unknown_time_policy': cfg.get('unknown_time_policy', 'allow_with_warning'),
        'unknown_time_note': cfg.get('unknown_time_note', ''),
        'rules': rules,
        'changelog': cfg.get('changelog', []) + [
            'v6 2026-12-13：以金标准 60 条（gold_eval.py）为唯一判据，补 ⑤行情/②LLM框架/③AutoML/⑦审计财务/①前端 五类关键词；'
            f'摘掉误伤词 {len(dropped)} 个（ade 会命中 dataloader）；新增 ①.8 开源项目文档（pumpkin 系列）。'
            f'共 +{len(added)} 词、{len(NEW_RULES)} 条规则。'
        ],
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'写出 {OUT.name}：规则 {len(rules)} 条（+{len(NEW_RULES)}），关键词 +{len(added)}，摘 {len(dropped)}')
    for t, k in dropped:
        print(f'  摘 {t.split("||")[1]}: {k}')


if __name__ == '__main__':
    main()
