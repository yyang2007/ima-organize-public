#!/usr/bin/env python3
"""只读：列某库全部一级夹，在夹内按关键词筛标题，用于回答"某系列到底在不在库"。

比 search_knowledge 可靠（不依赖相关性召回），比全递归快（只看一级夹，
库的组织约定是条目落在一级/二级夹内，根层只有文件夹）。

数据访问走 ima module（内部 reader）：库按名称前缀（如 ④）从
Ima.knowledge_bases() 解析内部编号；请求头来自一次性抓包日志（--capture 或
环境变量 IMA_CAPTURE）。

用法：python scan_kb_titles.py ④ kafka,零拷贝 --capture /path/requests.log
"""
import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ima import Ima, ImaError  # noqa: E402


def resolve_kb(ima, mark):
    """按库名前缀解析内部编号。"""
    hits = [k for k in ima.knowledge_bases() if k.name.startswith(mark)]
    if not hits:
        raise ImaError('知识库列表里找不到以 %s 开头的库' % mark)
    return hits[0].internal_id


def layer(ima, kb, folder):
    """列一个文件夹（folder='' 为根）的全部条目，返回 (raw_items, pages, err)。"""
    try:
        listing = ima.list_folder(kb, folder)
    except ImaError as e:
        return [], 0, str(e)
    return [it.raw for it in listing.items], listing.pages, None


def main(argv=None):
    ap = argparse.ArgumentParser(description='列某库一级夹并按关键词筛标题（只读）')
    ap.add_argument('mark', help='库序号，如 ④')
    ap.add_argument('kws', help='关键词，任一命中即打印，逗号分隔')
    ap.add_argument('--capture', default=os.environ.get('IMA_CAPTURE'),
                    help='一次性抓包日志 requests.log（或设 IMA_CAPTURE）')
    a = ap.parse_args(argv)
    if not a.capture:
        raise SystemExit('缺少抓包日志：用 --capture PATH 或环境变量 IMA_CAPTURE 指定 requests.log')
    mark = a.mark
    kws = a.kws.split(',')
    ima = Ima.from_capture(a.capture)
    kb = resolve_kb(ima, mark)
    root, pgs, err = layer(ima, kb, '')
    folders = [(it.get('media_id'), it.get('title')) for it in root
               if str(it.get('media_type')) == '99']
    print('库 %s 根层：%d 项（夹 %d），err=%s' % (mark, len(root), len(folders), err))
    total, hit = 0, []
    for fid, fname in folders:
        items, p, e = layer(ima, kb, fid)
        total += len(items)
        for it in items:
            t = it.get('title') or ''
            if any(k.lower() in t.lower() for k in kws):
                hit.append((fname, t, it.get('media_id')))
        print('  %-28s items=%4d pages=%2d %s' % ((fname or '')[:28], len(items), p, e or ''),
              flush=True)
        time.sleep(0.3)
    print('合计条目 %d，关键词 %s 命中 %d：' % (total, kws, len(hit)))
    for f, t, m in hit:
        print('   [%s] %s | %s' % (f, t[:50], (m or '')[:28]))


if __name__ == '__main__':
    main()
