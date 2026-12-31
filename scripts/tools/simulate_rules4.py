#!/usr/bin/env python3
"""只读模拟：在 v3 规则基础上继续补 ③⑦ 与 ④ 并发类关键词，评估对剩余残留的影响。

不改文件。输出：兜底桶变化、改判条数、抽样。
"""
import argparse
import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(r'<repo_root>')
RULES = ROOT / 'scripts' / 'monitor' / 'classify_rules.json'
CONFIG = Path(os.environ.get('IMA_CONFIG', str(ROOT / 'scripts' / 'monitor' / 'config.json'))).expanduser()
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ima import Ima, ImaError  # noqa: E402
import rule_router as rr  # noqa: E402


def uncat_kb_name():
    try:
        return json.loads(CONFIG.read_text(encoding='utf-8'))['knowledge_base']['kb_name']
    except Exception:
        return '未分类'


def resolve_uncat_kb(ima):
    name = uncat_kb_name()
    kbs = {k.name: k.internal_id for k in ima.knowledge_bases()}
    if name not in kbs:
        raise ImaError('知识库列表里找不到: %s；可用: %s' % (name, ', '.join(kbs)))
    return kbs[name]


def current_items(ima):
    """未分类库根层散文件（raw dict 列表）。"""
    listing = ima.list_folder(resolve_uncat_kb(ima), '')
    return [it.raw for it in listing.items if not it.is_folder]

K3 = '③ 机器学习与数据科学||'
K4 = '④ 后端架构与基础设施||'
K7 = '⑦ 政府审计与财务合规||'
K1 = '① AI编程与开发工具||'

NEW = [
    # ④ 并发/Java 专题（此前完全没有关键词，AQS/JUC/Synchronized 全落兜底）
    (K4 + '④.4 高并发与中间件',
     ['juc', 'aqs', 'synchronized', 'volatile', 'reentrantlock', 'java并发', 'java 并发',
      '多线程', '线程池', '死锁', '并发编程', '线程安全', '锁优化', 'cas']),
    (K4 + '④.3 微服务与分布式', ['规则引擎', '设计模式', '领域建模', 'ddd']),
    # ③ 机器学习与数据科学（此前零规则）
    (K3 + '③.2 传统ML算法',
     ['机器学习', 'xgboost', 'lightgbm', '随机森林', 'svm', '逻辑回归', '特征工程',
      '交叉验证', '模型评估', '决策树', '集成学习', '过拟合']),
    (K3 + '③.1 Python与数据科学基础', ['pandas', 'numpy', 'jupyter', 'anaconda', 'dataframe']),
    (K3 + '③.3 可视化与数据分析', ['数据可视化', 'matplotlib', 'seaborn', 'tableau', '数据看板']),
    (K3 + '③.4 数据采集与爬虫', ['爬虫', 'scrapy', '数据采集', '反爬']),
    (K3 + '③.5 推荐与风控', ['推荐系统', '风控模型', '评分卡', '用户画像']),
    # ⑦ 政府审计与财务合规（此前零规则）
    (K7 + '⑦.5 财会税务与内控管理', ['财务', '会计', '税务', '内控', '成本核算', '报表合并', '预算管理']),
    (K7 + '⑦.2 审计业务类型与方法论', ['审计', '取证', '审计方案', '审计程序']),
    (K7 + '⑦.4 法规依据与问题清单整改', ['法规', '条例', '合规检查', '整改']),
    # ① 补开发流程类
    (K1 + '①.4 提示词工程与方法论', ['单测', '覆盖率', '代码审查', 'prd', '需求拆解', 'ai ppt']),
]


def insert(rules, rule):
    """同 一级 的规则之后插入；无同 一级 则插到第一条 ⑥ 通用规则之前。"""
    top = rule['target'].split('||')[0]
    idxs = [i for i, r in enumerate(rules) if r['target'].startswith(top)]
    if idxs:
        at = max(idxs) + 1
    else:
        at = next((i for i, r in enumerate(rules)
                   if r['target'].startswith('⑥')), len(rules))
    return rules[:at] + [rule] + rules[at:]


def main(argv=None):
    ap = argparse.ArgumentParser(description='只读模拟：补 ③⑦ 与并发类关键词对残留的影响')
    ap.add_argument('--capture', default=os.environ.get('IMA_CAPTURE'),
                    help='一次性抓包日志 requests.log（或设 IMA_CAPTURE）')
    a = ap.parse_args(argv)
    if not a.capture:
        raise SystemExit('缺少抓包日志：用 --capture PATH 或环境变量 IMA_CAPTURE 指定 requests.log')
    cfg = json.loads(RULES.read_text(encoding='utf-8'))
    cur = cfg['rules']
    default = cfg['default_target']
    new = list(cur)
    for t, kw in NEW:
        new = insert(new, {'target': t, 'keywords': kw})

    # 只评估「当前仍在未分类库根目录」的条目
    ima = Ima.from_capture(a.capture)
    ids = {x.get('media_id') for x in current_items(ima)}
    rows = [r for r in csv.DictReader(
        (ROOT / 'outputs' / '未分类_残留归位_2026-12-12_v3.csv').open(encoding='utf-8-sig'))
        if r['media_id'] in ids]

    before, after, moved = Counter(), Counter(), []
    for r in rows:
        t = r['标题'] or ''
        b = rr.route(t, {'rules': cur, 'default_target': default}, norm_fn=str.lower)
        a = rr.route(t, {'rules': new, 'default_target': default}, norm_fn=str.lower)
        before[b] += 1
        after[a] += 1
        if b != a:
            moved.append((t, b, a))

    print('评估范围：仍在未分类库根目录的 %d 条' % len(rows))
    print('规则数 %d -> %d' % (len(cur), len(new)))
    print('\n兜底桶 ⑥.4.6：%d -> %d（%+d）'
          % (before[default], after[default], after[default] - before[default]))
    print('改判 =', len(moved))
    print('\n--- 改后 Top8 ---')
    for k, v in after.most_common(8):
        print('  %-38s %d' % (k.split('||')[-1][:30], v))
    print('\n--- 改判抽样 12 ---')
    for t, b, a in moved[:12]:
        print('  %-34s %s -> %s' % (t[:34], b.split('||')[-1][:10], a.split('||')[-1][:12]))
    return 0


if __name__ == '__main__':
    sys.exit(main())
