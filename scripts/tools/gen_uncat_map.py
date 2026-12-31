#!/usr/bin/env python3
"""为未分类库根目录平铺条目生成归位映射 CSV（按账号+标题关键词规则）。"""
import csv, json, sys
from pathlib import Path

RUN = Path(r'<repo_root>\_automation_runs\2026-12-10')
LIST = Path(sys.argv[1]) if len(sys.argv) > 1 else RUN / 'uncat_now.json'
OUT = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(r'<repo_root>\outputs\未分类_长token修复归位_2026-12-10.csv')

QUANT_KW = ['量化', '策略', '因子', '回测', '模型', '信号', '择时', '仓位', '风控', '统计', '规律', '期望值', '胜率']
MIND_KW = ['心法', '认知', '情绪', '心态', '纪律', '亏损', '盈利', '交易者', '人性']
ONE = {'①.1.1': '① AI编程与开发工具', '①.1.3': '① AI编程与开发工具', '①.1.4': '① AI编程与开发工具',
       '①.2': '① AI编程与开发工具', '①.4': '① AI编程与开发工具',
       '⑤.1': '⑤ 投资量化与 AI 金融', '⑤.1.2': '⑤ 投资量化与 AI 金融',
       '⑤.1.6': '⑤ 投资量化与 AI 金融', '⑤.2': '⑤ 投资量化与 AI 金融'}
TWO = {'①.1.1': '①.1.1 工具实测与开源项目', '①.1.3': '①.1.3 工程实践与代码质量',
       '①.1.4': '①.1.4 方法论与工作流', '①.2': '①.2 MCP与开发工具链',
       '①.4': '①.4 提示词工程与方法论', '⑤.1': '⑤.1 量化策略与回测',
       '⑤.1.2': '⑤.1.2 交易认知与心法', '⑤.1.6': '⑤.1.6 政策与行业分析',
       '⑤.2': '⑤.2 市场与行情'}


def route(account, title):
    t = title or ''
    if account == '示例号01':
        return '①.1.3'
    if account == '示例号02':
        if '提示词' in t or 'prompt' in t.lower():
            return '①.4'
        if 'MCP' in t:
            return '①.2'
        return '①.1.1'
    if account in ('示例号03', '示例号04'):
        return '①.1.1'
    if '示例号05' in account:
        return '①.1.4'
    if account == '示例号06':
        if any(k in t for k in MIND_KW):
            return '⑤.1.2'
        if any(k in t for k in ['政策', '行业', '产业', '监管']):
            return '⑤.1.6'
        if any(k in t for k in QUANT_KW):
            return '⑤.1'
        return '⑤.2'
    return '①.1.1'


# URL -> 真标题/账号（来自 fetch 进度）
src = json.loads(Path(r'<repo_root>\outputs\longtoken_url_progress.json').read_text(encoding='utf-8'))
by_url = {}
for k, v in src.items():
    if v.get('url'):
        by_url[v['url']] = v

items = json.loads(LIST.read_text(encoding='utf-8'))['items']
rows, skipped = [], []
for x in items:
    title, account = x['title'], ''
    if title.startswith('http'):
        meta = by_url.get(title)
        if meta:
            title, account = meta.get('title', title), meta.get('account', '')
        else:
            skipped.append((x['media_id'], title[:60]))
            continue
    key = route(account, title)
    rows.append([x['media_id'], ONE[key], TWO[key], title])

with open(OUT, 'w', newline='', encoding='utf-8-sig') as f:
    w = csv.writer(f)
    w.writerow(['media_id', '建议归入(一级)', '建议二级目录', '标题'])
    w.writerows(rows)

print(f'条目={len(items)} 映射={len(rows)} 跳过={len(skipped)} -> {OUT}')
from collections import Counter
print('目标分布', dict(Counter(r[2] for r in rows)))
for s in skipped[:10]:
    print('  SKIP', s)
