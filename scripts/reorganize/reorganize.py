#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IMA 16→6 归并执行器：建库 + 建夹 + 跨库搬入 + 增量更新 + 校验。

设计目标：可复用、断点续传、配额保护（撞 220021 即停、次日续跑）、幂等。

三种用法：
  reorg  （默认）读取 classify.py 产出的 ima分类映射.csv，把条目跨库搬入对应目标库二级夹
  update          增量更新：扫描所有「非目标库」，对剩余/新增条目分类后搬入 6 库体系，维持整洁
  verify          回读校验每个二级夹的实际条数

参数：
  --workdir  工作目录（state / 日志 / CSV 所在，默认当前目录）
  --budget  当日「搬入调用」上限（默认 400；一次调用搬 --batch 条）
  --batch   每批条数（默认 10）
  --pilot   只搬前 N 条做端到端验证（默认 0=不限制）
  --no-verify  关闭 move 后置回读校验（默认开启，杜绝幽灵滞留）
  --mode    reorg | update | verify | sort
"""
import os
import sys
import csv
import json
import re
import time
import argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import ima_api
    import classify as CL
    TARGETS = list(CL.TARGETS.keys())
except ImportError:
    # spec #34 / #36：本仓库只保留只读 verify；写模式已退役，历史外部依赖可缺失。
    ima_api = None
    CL = None
    TARGETS = []


def log(workdir, *a):
    s = '[' + time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()) + '] ' + ' '.join(map(str, a))
    open(os.path.join(workdir, '.ima_reorg.run.log'), 'a', encoding='utf-8').write(s + '\n')


def load_state(workdir):
    p = os.path.join(workdir, '.ima_reorg.state.json')
    if os.path.exists(p):
        return json.load(open(p, encoding='utf-8'))
    return {}


def save_state(workdir, state):
    json.dump(state, open(os.path.join(workdir, '.ima_reorg.state.json'), 'w', encoding='utf-8'),
              ensure_ascii=False)


def ensure_kbs(workdir, state):
    lst = ima_api.list_knowledge_bases()  # {id: name}
    for t in TARGETS:
        if state['kbs'].get(t):
            continue
        hit = [k for k, v in lst.items() if v == t]
        if hit:
            state['kbs'][t] = hit[0]
            log(workdir, 'KB 复用(同名已存在):', t, hit[0])
            save_state(workdir, state)
            continue
        r = ima_api.call('openapi/wiki/v1/create_knowledge_base',
                         {'name': t, 'description': 'IMA 归并重组目标库', 'type': 1001})
        state['kbs'][t] = r['data']['id']
        log(workdir, 'KB 新建:', t, r['data']['id'])
        save_state(workdir, state)


def remap_kb_ids(workdir, state, live=None):
    """2026-10-22 加：IMA 服务端把知识库 id 从长 base64 换成了 ima_kb_XXXX 短 id。

    state 里沉淀的旧 id 随之全部失效，任何带旧 id 的调用都会返回
    220004 invalid knowledge_base_id 并直接崩溃（ensure_folders 首当其冲）。
    此处按「库名」把 state['kbs'] 重映射到线上最新 id；库名不变，映射稳定。
    """
    if live is None:
        live = ima_api.list_knowledge_bases_full()
    by_name = {v['name']: k for k, v in live.items()}
    changed = []
    for t in TARGETS:
        cur = state['kbs'].get(t)
        if cur and cur in live:
            continue
        new = by_name.get(t)
        if new and new != cur:
            state['kbs'][t] = new
            changed.append((t, cur, new))
    if changed:
        for t, old, new in changed:
            log(workdir, 'KB id 重映射(服务端 id 迁移):', t, (old or '')[:16] + '…', '->', new)
        save_state(workdir, state)
    return bool(changed)


def ensure_folders(workdir, state):
    for t in TARGETS:
        kb = state['kbs'][t]
        needed = state.get('subsOf', {}).get(t) or list(CL.SUB.get(t, {}).keys())
        # 夹 id 已全部缓存时不再打 API：6 个库每轮白烧 6 次调用，且旧 id 会触发 220004 崩溃。
        if all(state['folders'].get(t + '||' + s) for s in needed):
            continue
        root = ima_api.call('openapi/wiki/v1/get_knowledge_list',
                            {'knowledge_base_id': kb, 'folder_id': '', 'limit': 50})
        have = {it['title']: it.get('media_id')
                for it in root['data'].get('knowledge_list', []) if it.get('title')}
        for sub in needed:
            key = t + '||' + sub
            if state['folders'].get(key):
                continue
            if sub in have:
                state['folders'][key] = have[sub]
                save_state(workdir, state)
                continue
            r = ima_api.call('openapi/wiki/v1/create_folder',
                             {'knowledge_base_id': kb, 'kb_name': t, 'name': sub, 'folder_id': ''})
            state['folders'][key] = r['data']['media_id']
            log(workdir, 'Folder 新建:', t, '/', sub, '=', r['data']['media_id'])
            save_state(workdir, state)


def _poison_from_msg(msg):
    """从 move 报错里揪出真正的坏条目 id。

    2026-10-21 加：批量 move（batch=10）只要夹带一条坏条目（典型 220001「获取知识失败」），
    整批 10 条一起失败并记入 failed_ids —— 9 条无辜条目被连坐，且坏条目每轮都拖累新的一批。
    报错文本形如「IMA API code 220001 获取知识失败, id: wechatarticle_xxx」，据此提取元凶。
    """
    return re.findall(r'id[:：]\s*([A-Za-z0-9_\-]{16,})', msg or '')


def move_once(workdir, state, src_kb, dst_kb, dst_folder, batch_mids):
    """搬一批；返回 (成功条数, 失败列表)。无论成败都把 media_id 记入 moved_ids，避免反复重试失败项。"""
    try:
        j = ima_api.call('openapi/wiki/v1/move_knowledge', {
            'src_knowledge_base_id': src_kb, 'dst_knowledge_base_id': dst_kb,
            'dst_folder_id': dst_folder, 'infos': [{'media_id': m} for m in batch_mids]})
    except RuntimeError as e:
        if '220021' in str(e):
            raise
        msg = str(e)
        log(workdir, 'MOVE ERROR batch:', msg)
        fails = [(m, msg) for m in batch_mids]
        cul = _poison_from_msg(msg)
        if cul:
            ps = set(state.get('poison_ids', []))
            new = [c for c in cul if c not in ps]
            ps.update(cul)
            state['poison_ids'] = sorted(ps)
            for c in cul:
                if all(c != m for m, _ in fails):
                    fails.append((c, msg))
            log(workdir, '坏条目熔断(整批连坐元凶): %s' % [c[:28] for c in new or cul])
        return 0, fails
    mr = (j.get('data') or {}).get('move_results') or {}
    fails = []
    ok = 0
    for m in batch_mids:
        r = mr.get(m)
        if r and r.get('ret_code') != 0:
            fails.append((m, r.get('err_msg', '')))
        else:
            ok += 1
    return ok, fails


def verify_moved_gone(workdir, src_kb, mids):
    """回读源库，返回 [仍在源库的 media_id]（即 move 报成功但未真移走的幽灵滞留）。

    读取失败（含 220021 配额耗尽）时返回 []，即「信任 move 结果、不误伤」——
    幽灵滞留会由下次扫描(未命中 moved_ids 仍物理在源库)兜底补搬，不会永久丢失。
    """
    if not mids:
        return []
    try:
        cur = ima_api.list_items(src_kb)
    except RuntimeError as e:
        log(workdir, 'VERIFY 读源库失败(跳过校验, 信任move): ' + str(e)[:80])
        return []
    have = {it.get('media_id') for it in cur if it.get('media_id')}
    return [m for m in mids if m in have]


def _init_daily(state):
    """按 UTC 日期滚动预算：新的一天清零 daily_base；同日内保留累计（并把上轮显示的 daily_used 并入，防丢失）。
    重置本次会话计数。

    预算统计 ALL IMA 调用（读 get_knowledge_list / search_knowledge_base、搬 move_knowledge、建 create_*），
    不再只数搬入调用——这样 400 才真实代表“今天对 IMA 的用量”，也不会被手动清零欺骗。
    """
    today = time.strftime('%Y-%m-%d', time.gmtime())
    if state.get('date') != today:
        state['date'] = today
        # 2026-10-22 修：清零必须同时清 daily_used。
        # daily_used 是 daily_base 的展示镜像；进程若在 _persist 前崩溃（如撞 220004），
        # 它会停留在昨天的 495，下一轮 else 分支的 max(base, daily_used) 就把昨天用量
        # 复活成今日基数 —— 实测导致新的一天开局即「预算到达」，一条都搬不动。
        state['daily_base'] = 0
        state['daily_used'] = 0
    else:
        # 同日内：把上轮持久化的 daily_used（可能未并入 daily_base）并入累计，防丢失
        state['daily_base'] = max(state.get('daily_base', 0), state.get('daily_used', 0))
    ima_api.reset_call_count()


def _persist(workdir, state):
    """落盘前把本次会话调用数并入每日累计 daily_base，并重置会话计数；daily_used 仅作展示镜像。"""
    state['daily_base'] = state.get('daily_base', 0) + ima_api.get_call_count()
    ima_api.reset_call_count()
    state['daily_used'] = state['daily_base']
    save_state(workdir, state)


def _budget_guard(state, budget):
    """返回今日已用(累计持久化 + 本次会话)是否仍低于预算。"""
    used = state.get('daily_base', 0) + ima_api.get_call_count()
    return used < budget


def _giveup_set(state, n=4):
    """同一 media_id 累计失败 >= n 次 → 判定为服务端永久拒收（典型：wechatarticle「文件移动失败」）。

    2026-10-21 加：观测到 77 条僵尸条目已连续失败 8~10 次，每轮仍被扫描+补搬+复验，
    单轮烧掉约 154 次调用（占日预算 450 的 ~34%），却永远搬不动。熔断后配额全部留给新条目。
    """
    c = {}
    for x in state.get('failed_ids', []):
        mid = x[0] if isinstance(x, (list, tuple)) else x
        c[mid] = c.get(mid, 0) + 1
    return {m for m, k in c.items() if k >= n}


def _run_move_loop(workdir, state, plan, budget, batch, pilot, verify=True):
    """plan: list of (src_kb, dst_kb, dst_folder, media_id)。已过滤 moved_ids。

    防幽灵滞留：每搬完一个 (src_kb) 分组，回读源库确认条目确实离开；
    仍滞留者（IMA move 报成功但未真移走）立即补搬一次并复验，复验仍失败则
    从 moved_ids 剔除并记入 phantom_ids，交下次扫描补搬——从根上杜绝幂等跳过导致的永久滞留。
    """
    # 熔断两类：① 历史失败 >=4 次的僵尸；② 已确认的坏条目（一条坏，整批陪葬）
    giveup = _giveup_set(state) | set(state.get('poison_ids', []))
    if giveup:
        before = len(plan)
        plan = [p for p in plan if p[3] not in giveup]
        if before != len(plan):
            log(workdir, '熔断跳过僵尸/坏条目: 集合 %d 条，本轮计划 %d→%d'
                % (len(giveup), before, len(plan)))
    # 按 (src,dst,folder) 排序：让同批次条目连续，攒批能装满 batch（提速约 5 倍）。
    plan = sorted(plan, key=lambda x: (x[0], x[1], x[2]))
    moved_ids = set(state.get('moved_ids', []))
    failed = list(state.get('failed_ids', []))
    phantom = set(state.get('phantom_ids', []))
    pending_verify = {}   # src_kb -> [mids]  本分组已搬、待回读确认的 media_id
    pending_info = {}     # mid -> (src,dst,folder)
    cur_src = None

    def flush(src_kb):
        """回读 src_kb，剔除幽灵滞留并尽量补搬自愈。verify 关闭或读不到则跳过。"""
        if not verify or not src_kb:
            pending_verify.pop(src_kb, None)
            return
        mids = pending_verify.pop(src_kb, [])
        if not mids:
            return
        still = verify_moved_gone(workdir, src_kb, mids)
        for m in mids:
            if m not in still:
                phantom.discard(m)   # 已确认离开源库，自愈
        if not still:
            return
        log(workdir, '幽灵滞留: 源库 %s 中 %d 条 move 报成功但仍未离开，尝试补搬' % (src_kb, len(still)))
        for m in still:
            info = pending_info.get(m)
            if not info:
                phantom.add(m)
                continue
            try:
                ok2, f2 = move_once(workdir, state, info[0], info[1], info[2], [m])
            except RuntimeError as e:
                if '220021' in str(e):
                    log(workdir, '配额耗尽，跳过补搬(留待下次):', m[:24])
                    phantom.add(m)
                    continue
                ok2, f2 = 0, [(m, str(e))]
            if f2:
                failed.extend(f2)
            still2 = verify_moved_gone(workdir, src_kb, [m])
            if still2:
                moved_ids.discard(m)          # 关键：移出 moved_ids，下次扫描会重新搬走
                phantom.add(m)
                log(workdir, '幽灵滞留未自愈(已移出 moved_ids, 待扫描补搬):', m[:24])
            else:
                moved_ids.add(m)
                phantom.discard(m)

    total = len(plan)
    i = 0
    while i < total:
        if not _budget_guard(state, budget):
            log(workdir, '预算(budget)到达，今日停。moved=%d/%d' % (len(moved_ids), total))
            break
        if pilot and len(moved_ids) >= pilot:
            log(workdir, 'PILOT 限制到达 moved=%d' % len(moved_ids))
            break
        # 攒同 (src,dst,folder) 一批
        p0 = plan[i]
        key = p0[0] + '|' + p0[1] + '|' + p0[2]
        grp = []
        while i < total and len(grp) < batch:
            p = plan[i]
            if p[0] + '|' + p[1] + '|' + p[2] != key:
                break
            grp.append(p)
            i += 1
        try:
            ok, f = move_once(workdir, state, p0[0], p0[1], p0[2], [x[3] for x in grp])
        except RuntimeError as e:
            if '220021' in str(e):
                log(workdir, '配额耗尽中止: ' + str(e))
                break
            log(workdir, 'MOVE FATAL: ' + str(e))
            break
        for x in grp:
            moved_ids.add(x[3])
            pending_verify.setdefault(p0[0], []).append(x[3])
            pending_info[x[3]] = (x[0], x[1], x[2])
        failed.extend(f)
        # 分组切换：回读上一源库，剔除幽灵滞留
        if cur_src is not None and cur_src != p0[0]:
            flush(cur_src)
        cur_src = p0[0]
        if len(moved_ids) % 200 == 0:
            state['moved_ids'] = list(moved_ids)
            state['failed_ids'] = failed
            state['phantom_ids'] = list(phantom)
            _persist(workdir, state)
            log(workdir, '进度 moved=%d/%d daily=%d' % (len(moved_ids), total,
                state.get('daily_base', 0) + ima_api.get_call_count()))
    if cur_src is not None:
        flush(cur_src)
    state['moved_ids'] = list(moved_ids)
    state['failed_ids'] = failed
    state['phantom_ids'] = list(phantom)
    _persist(workdir, state)
    print('DONE moved=%d/%d failed=%d' % (len(moved_ids), total, len(failed)))
    if phantom:
        log(workdir, '本轮回读发现幽灵滞留 %d 条(已尽量补搬/移出 moved_ids): %s' % (len(phantom), list(phantom)[:5]))
    if failed:
        log(workdir, '失败条目示例: ' + str(failed[:5]))


def run_reorg(workdir, budget, batch, pilot, verify=True):
    state = load_state(workdir)
    state.setdefault('kbs', {})
    state.setdefault('folders', {})
    state.setdefault('subsOf', {})
    state.setdefault('moved_ids', [])
    state.setdefault('failed_ids', [])
    state.setdefault('daily_used', 0)
    state.setdefault('date', '')
    _init_daily(state)

    csv_path = os.path.join(workdir, 'ima分类映射.csv')
    if not os.path.exists(csv_path):
        print('[reorg] 未找到 %s。请先运行 classify.py 产出映射 CSV。' % csv_path)
        return
    # 收集 subsOf（从 CSV 的"建议二级目录"列）
    subsOf = {t: set() for t in TARGETS}
    name2id = ima_api.list_knowledge_bases()
    id2name = {v: k for k, v in name2id.items()}
    plan = []
    with open(csv_path, encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            tgt = r['建议归入(一级)']
            sub = r['建议二级目录']
            src_name = r['当前库']
            media = r['media_id']
            if tgt not in subsOf:
                continue
            # 归一化：非标准二级目录（如"待归类(需复核)"）落到该目标库第一个标准二级夹
            if sub not in CL.SUB.get(tgt, {}):
                std = list(CL.SUB.get(tgt, {}).keys())
                sub = std[0] if std else sub
            subsOf[tgt].add(sub)
            src_id = name2id.get(src_name) or id2name.get(src_name)
            plan.append((src_id, None, None, media, tgt, sub, src_name))
    for t in TARGETS:
        state['subsOf'][t] = sorted(subsOf[t])
    save_state(workdir, state)

    ensure_kbs(workdir, state)
    ensure_folders(workdir, state)

    # 构造最终 (src_kb, dst_kb, dst_folder, media) 计划，过滤已搬
    moved_ids = set(state['moved_ids'])
    final = []
    for (src_id, _, _, media, tgt, sub, src_name) in plan:
        dk = state['kbs'].get(tgt)
        df = state['folders'].get(tgt + '||' + sub)
        if not (src_id and dk and df):
            log(workdir, 'SKIP 缺映射:', src_name, tgt, sub, media)
            continue
        if media in moved_ids:
            continue
        final.append((src_id, dk, df, media))
    log(workdir, '建库建夹就绪。计划搬入 %d 条（已搬 %d）' % (len(final), len(moved_ids)))
    _run_move_loop(workdir, state, final, budget, batch, pilot, verify)


def run_update(workdir, budget, batch, pilot, verify=True):
    """增量更新：扫描所有「非目标库」，把剩余/新增条目分类后搬入 6 库体系，维持整洁。

    扫描阶段不再因 media_id ∈ moved_ids 跳过——仍物理留在源库的条目（含历史幽灵滞留）
    必须重新分类并搬走；已真搬走的条目不会出现在源库列表，不会重复处理。这是幽灵滞留的兜底防线。
    """
    state = load_state(workdir)
    state.setdefault('kbs', {})
    state.setdefault('folders', {})
    state.setdefault('subsOf', {})
    state.setdefault('moved_ids', [])
    state.setdefault('failed_ids', [])
    state.setdefault('daily_used', 0)
    state.setdefault('date', '')
    _init_daily(state)

    ensure_kbs(workdir, state)
    kbs_full = ima_api.list_knowledge_bases_full()
    kbs = {k: v['name'] for k, v in kbs_full.items()}
    remap_kb_ids(workdir, state, live=kbs_full)
    target_ids = set(state['kbs'].values())
    moved_ids = set(state['moved_ids'])
    subsOf = {t: set(state.get('subsOf', {}).get(t, [])) for t in TARGETS}

    collected = []  # (src_id, media, target, sub)
    n_follow = 0    # 本轮由「连载跟随」机制判定的条目数（可观测性）
    for kb_id, kb_name in kbs.items():
        if kb_id in target_ids:
            continue
        _info = kbs_full.get(kb_id, {})
        if not ima_api.is_movable_kb(_info):
            # 共享库/只读库：服务端对 move 一律返回「文件移动失败」，扫描到只会空转烧配额。
            log(workdir, '跳过只读库(%s/%s/创建者:%s/%s条): %s'
                % (_info.get('base_type'), _info.get('role_type'), _info.get('creator'),
                   _info.get('content_count'), kb_name))
            continue
        try:
            items = ima_api.list_items(kb_id)
        except RuntimeError as e:
            if '220021' in str(e):
                log(workdir, '配额耗尽(列表阶段)，停止扫描。')
                break
            raise
        for it in items:
            media = it.get('media_id')
            if not media:
                continue
            c = CL.classify(it.get('title', ''), kb_id, kb_name)
            if c.get('hit') and c['hit'][0].startswith('(连载跟随'):
                n_follow += 1
                log(workdir, 'SERIES FOLLOW:', c['hit'][0], '->', c['target'], '/', c['sub'],
                    (it.get('title', '') or '')[:50])
            tgt = c['target']
            if tgt not in CL.TARGETS:
                # 关键词+来源库均未命中：update 模式不移动，留原库待 LLM/人工补分类，
                # 避免堆进垃圾夹，也避免对非目标库名取 subsOf 触发 KeyError。
                log(workdir, 'UPDATE SKIP 未命中:', kb_name, (it.get('title', '') or '')[:40], media)
                continue
            collected.append((kb_id, media, tgt, c['sub']))
            subsOf[tgt].add(c['sub'])

    for t in TARGETS:
        state['subsOf'][t] = sorted(subsOf[t])
    save_state(workdir, state)
    ensure_folders(workdir, state)

    final = []
    for (src_id, media, tgt, sub) in collected:
        dk = state['kbs'].get(tgt)
        df = state['folders'].get(tgt + '||' + sub)
        if dk and df:
            final.append((src_id, dk, df, media))
        else:
            log(workdir, 'SKIP 缺映射:', tgt, sub, media)
    log(workdir, '增量扫描完成，计划搬入 %d 条（已搬 %d），其中连载跟随判定 %d 条'
        % (len(final), len(moved_ids), n_follow))
    print('增量扫描完成，计划搬入 %d 条；连载跟随判定 %d 条' % (len(final), n_follow))
    _run_move_loop(workdir, state, final, budget, batch, pilot, verify)


def ensure_one_folder(workdir, state, target, sub):
    """确保某个 (目标库, 二级目录) 夹存在，返回 folder media_id；不存在则建。"""
    key = target + '||' + sub
    if state['folders'].get(key):
        return state['folders'][key]
    kb = state['kbs'].get(target)
    if not kb:
        return None
    r = ima_api.call('openapi/wiki/v1/create_folder',
                     {'knowledge_base_id': kb, 'kb_name': target, 'name': sub, 'folder_id': ''})
    fid = (r.get('data') or {}).get('media_id')
    state['folders'][key] = fid
    save_state(workdir, state)
    log(workdir, 'Folder 新建:', target, '/', sub, '=', fid)
    return fid


def run_sort(workdir, src_kb, map_path, budget, batch, pilot, verify=True):
    """把「未分类」库里、映射 CSV 已判定好的一批条目搬进 ①-⑥ 对应二级夹。

    map_path CSV 列：media_id, 建议归入(一级), 建议二级目录（或 media_id,target,sub）。
    撞 220021 自动停；moved_ids 去重；断点续传。
    """
    state = load_state(workdir)
    state.setdefault('kbs', {})
    state.setdefault('folders', {})
    state.setdefault('moved_ids', [])
    state.setdefault('failed_ids', [])
    state.setdefault('daily_used', 0)
    state.setdefault('date', '')
    _init_daily(state)
    ensure_kbs(workdir, state)

    if not os.path.exists(map_path):
        print('[sort] 未找到映射文件 %s' % map_path)
        return
    need = {}
    plan = []
    with open(map_path, encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            media = (r.get('media_id') or '').strip()
            tgt = (r.get('建议归入(一级)') or r.get('target') or '').strip()
            sub = (r.get('建议二级目录') or r.get('sub') or '').strip()
            if not media or not tgt or tgt.startswith('未命中'):
                continue
            plan.append((media, tgt, sub))
            need.setdefault(tgt, set()).add(sub)
    for tgt, subs in need.items():
        for sub in subs:
            ensure_one_folder(workdir, state, tgt, sub)

    moved_ids = set(state['moved_ids'])
    final = []
    for media, tgt, sub in plan:
        dk = state['kbs'].get(tgt)
        df = state['folders'].get(tgt + '||' + sub)
        if dk and df and media not in moved_ids:
            final.append((src_kb, dk, df, media))
    log(workdir, 'sort 计划搬出 %d 条（已搬 %d）' % (len(final), len(moved_ids)))
    _run_move_loop(workdir, state, final, budget, batch, pilot, verify)


def run_verify(workdir):
    state = load_state(workdir)
    if not state.get('kbs'):
        print('[verify] 无 state，无法校验。请先运行 reorg/update。')
        return
    print('目标库 / 二级夹 实际条数：')
    total = 0
    for t in TARGETS:
        kb = state['kbs'].get(t)
        if not kb:
            continue
        for sub in state.get('subsOf', {}).get(t, []):
            fid = state['folders'].get(t + '||' + sub)
            if not fid:
                continue
            try:
                items = ima_api.list_items(kb, fid)
            except RuntimeError as e:
                print('  %s / %s: 读取失败 %s' % (t, sub, str(e)[:60]))
                continue
            print('  %s / %s: %d' % (t, sub, len(items)))
            total += len(items)
    print('6 库二级夹合计: %d 条；state.moved_ids=%d' % (total, len(state.get('moved_ids', []))))


def main():
    ap = argparse.ArgumentParser(description='IMA 16→6 归并执行器')
    ap.add_argument('--workdir', default=os.getcwd())
    ap.add_argument('--mode', default='reorg', choices=['reorg', 'update', 'sort', 'verify'])
    ap.add_argument('--budget', type=int, default=450)
    ap.add_argument('--batch', type=int, default=10)
    ap.add_argument('--pilot', type=int, default=0)
    ap.add_argument('--no-verify', dest='verify', action='store_false',
                    help='关闭 move 后置回读校验（默认开启，用于杜绝幽灵滞留）')
    ap.add_argument('--src-kb', default='', help='sort 模式：源库（未分类库）id')
    ap.add_argument('--map', default='', help='sort 模式：映射 CSV 路径')
    args = ap.parse_args()
    if args.mode in ('reorg', 'update', 'sort'):
        # spec #34 / #36：搬移/增量/排序写路径已退役；下方历史函数保留供审阅，
        # 但 main 不再调用，任何写入必须经 write_gateway + relocation.py。
        tools = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'tools'))
        if tools not in sys.path:
            sys.path.insert(0, tools)
        import write_gateway as wg
        return wg.retired_entry(
            'scripts/reorganize/reorganize.py --mode ' + args.mode,
            'python scripts/tools/relocation.py plan --kind regular')
    if args.mode == 'verify':
        run_verify(args.workdir)
    elif args.mode == 'update':
        run_update(args.workdir, args.budget, args.batch, args.pilot, args.verify)
    elif args.mode == 'sort':
        if not args.src_kb or not args.map:
            print('[sort] 必须提供 --src-kb <未分类库id> 与 --map <映射CSV>')
            return
        run_sort(args.workdir, args.src_kb, args.map, args.budget, args.batch, args.pilot, args.verify)
    else:
        run_reorg(args.workdir, args.budget, args.batch, args.pilot, args.verify)


if __name__ == '__main__':
    sys.exit(main())
