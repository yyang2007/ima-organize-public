#!/usr/bin/env python3
"""只读模拟：给 classify_rules 补 ② 规则后，700 条残留的归位分布会怎么变。
不改任何文件，只为决策提供数字。
"""
import csv
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(r'<repo_root>')
CSV = ROOT / 'outputs' / '未分类_残留归位_2026-12-12_补跑.csv'
RULES = ROOT / 'scripts' / 'monitor' / 'classify_rules.json'
sys.path.insert(0, str(ROOT / 'scripts' / 'tools'))
import rule_router as rr  # noqa: E402

KB2 = '② 大模型与深度学习||'
KB4 = '④ 后端架构与基础设施||'
PROPOSED = [
    (KB2 + '②.6 DEEPSEEK', ['deepseek']),
    (KB2 + '②.2 计算机视觉', ['视觉模型', '多模态', '图像生成', '文生图', 'diffusion']),
    (KB2 + '②.1 LLM基础与RAG',
     ['rag', 'embedding', '向量检索', '微调', '预训练', '蒸馏', '推理模型', '上下文窗口', 'token 计费']),
    (KB2 + '②.5 AI 行业动态与人物',
     ['大模型', 'llm', 'gpt', 'gemini', 'qwen', '开源模型', '模型选型', '模型评测',
      '模型能力', '榜单', 'benchmark', '推理成本']),
    (KB4 + '④.1 缓存与消息队列',
     ['redis', 'kafka', 'rabbitmq', '消息队列', '哨兵', '主从', '缓存']),
    (KB4 + '④.2 数据库与存储',
     ['mysql', 'postgres', 'mongodb', '索引', '事务', '慢查询', '分库分表', '存储引擎']),
    (KB4 + '④.3 微服务与分布式',
     ['微服务', 'spring', '网关', '服务治理', '领域驱动', '架构设计', '分布式']),
    (KB4 + '④.4 高并发与中间件',
     ['高并发', '限流', '熔断', '集群', '分片', '负载均衡']),
    (KB4 + '④.6 运维与通用开发',
     ['docker', 'k8s', 'kubernetes', '容器', '运维', 'ci/cd', '部署', '压测',
      '性能优化', '基准测试', 'k6', 'jmeter', 'playwright', '自动化测试', '单元测试']),
]


def main():
    cfg = json.loads(RULES.read_text(encoding='utf-8'))
    cur_rules = cfg['rules']
    default = cfg['default_target']
    rows = list(csv.DictReader(CSV.open(encoding='utf-8-sig')))

    # 在 ① 规则之后、⑥ 通用规则之前插入 ② 规则
    idx = max(i for i, r in enumerate(cur_rules) if r['target'].startswith('①')) + 1
    new_rules = cur_rules[:idx] + [{'target': t, 'keywords': k} for t, k in PROPOSED] + cur_rules[idx:]

    before, after, moved = Counter(), Counter(), []
    for r in rows:
        t = r['标题'] or ''
        b = rr.route(t, {'rules': cur_rules, 'default_target': default}, norm_fn=str.lower)
        a = rr.route(t, {'rules': new_rules, 'default_target': default}, norm_fn=str.lower)
        before[b] += 1
        after[a] += 1
        if b != a:
            moved.append((t, b, a))

    print('条目数 =', len(rows))
    print('\n--- 改前 Top5 ---')
    for k, v in before.most_common(5):
        print('  %-40s %d' % (k, v))
    print('\n--- 改后 Top5 ---')
    for k, v in after.most_common(5):
        print('  %-40s %d' % (k, v))
    print('\n兜底桶 ⑥.4.6：%d -> %d（%+d）'
          % (before[default], after[default], after[default] - before[default]))
    print('将被改判的条目 =', len(moved))
    print('\n--- 改判抽样 10 条 ---')
    for t, b, a in moved[:10]:
        print('  %-38s %s -> %s' % (t[:38], b.split('||')[-1][:12], a.split('||')[-1][:14]))
    return 0


if __name__ == '__main__':
    sys.exit(main())
