#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""审计错放候选二次复核：强审计域词 + 排除技术/投资主体词，剔除假阳性。"""
import csv, collections

SRC = '<repo_root>/_automation_runs/2026-12-07/audit_misplaced_miss.csv'
OUT = '<repo_root>/_automation_runs/2026-12-07'

# 明确的审计/侦查/财会强主体词（标题含其一且无排除词 → 高置信）
STRONG = ['审计', '内审', '经责', '经济责任', '稽查', '金税', '财税', '发票', '报销',
          '凭证', '账', '科目', '税务', '税收', '增值税', '个税', '采购', '招标', '投标',
          '中标', '框架协议', '询价', '工程审计', '竣工', '国资', '行政事业单位', '公立医院',
          '医保', '办案', '侦查', '质证', '资金分析', 'nodescope', '底稿', '舞弊', '违规',
          '违法', '八项规定', '三重一大', '固定资产', '内控', '反洗钱', 'kyc', 'kyb',
          '尽调', '尽职调查', '负面清单', '问题清单', '预算执行', '财务', '会计', '财务收支',
          '资本化', '费用化', '专项审计', '物业', '殡仪馆', '食堂', '套取', '履职']
# 明确技术/投资主体词（出现即排除，除非同时含多条强审计词）
BLOCK = ['gpu', '微调', 'token', 'mermaid', '架构图', '职业焦虑', '排产', '有色金属',
         '长债', '资本市场', '投研', '救市', '利率', '建模', '大模型底座', '模型部署',
         'skill预告', 'skill 预告', '编程这个话题']
rows = list(csv.DictReader(open(SRC, encoding='utf-8-sig')))
high, low = [], []
for r in rows:
    t = r['title'].lower()
    s = [w for w in STRONG if w in t]
    b = [w for w in BLOCK if w in t]
    # 至少 ≥2 个强词，或 1 个强词且无 block
    if (len(s) >= 2 or (len(s) >= 1 and not b)) and not (len(s) == 1 and b):
        r2 = dict(r); r2['复核强词'] = '|'.join(s[:8]); r2['复核级别'] = '高置信'
        high.append(r2)
    else:
        r2 = dict(r); r2['复核强词'] = '|'.join(s[:8]); r2['复核排除'] = '|'.join(b)
        low.append(r2)

cols = ['media_id','title','当前库','当前夹','建议目标夹','命中词','复核强词','复核级别']
with open(OUT + '/audit_misplaced_high.csv', 'w', encoding='utf-8-sig', newline='') as f:
    w = csv.DictWriter(f, fieldnames=cols, extrasaction='ignore'); w.writeheader(); w.writerows(high)
print('高置信审计错放 =', len(high))
for k, v in collections.Counter(r['建议目标夹'] for r in high).most_common():
    print('  %3d %s' % (v, k))
print('待人工复核/排除 =', len(low))
for r in low:
    print('  [%s] %s || 强:%s 排:%s' % (r['当前夹'][:16], r['title'][:52], r.get('复核强词','')[:24], r.get('复核排除','')[:24]))
