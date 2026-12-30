#!/usr/bin/env python3
"""管线守卫（只读）。阶段 A 末尾调用；任一门禁失败即 exit 1。

设计原则：**守门管回归，报告管欠账**。
- FAIL 级：只判定"从今天起不许再出现"的问题，保证门禁第一天就是绿的。
- WARN 级：历史欠账如实报告，不阻塞当日执行。

用法：
  python verify_pipeline.py --state <real.json> --reorg <real.json>  # 默认：本地检查 + 结构铁律
  python verify_pipeline.py --offline    # 只做本地检查，使用合成夹具，不调 IMA API
  python verify_pipeline.py --self-test  # 回放测试，使用合成夹具，不做在线结构检查
  python verify_pipeline.py --json       # 机器可读输出

联网模式不读取仓库内合成夹具，也不把空 kbs 当作「归档 0 库」判 PASS。
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "fixtures/check_chain/state.json"
REORG = ROOT / "fixtures/check_chain/reorg.json"
CONFIG = ROOT / "scripts/monitor/config.json"
PROGRESS = ROOT / "fixtures/check_chain/progress.json"
RULES_PATH = ROOT / "scripts/monitor/classify_rules.json"
GUARDS = ROOT / "config/guards.json"
RUNS = ROOT / "_automation_runs"
KB_BASELINE = ROOT / "scripts/tools/kb_baseline.json"

TOKEN_RE = re.compile(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_-]{40,})")
GOOD_RE = re.compile(r"mp\.weixin\.qq\.com/s\?__biz=")

# 规则口径唯一来源：守卫 I8 与生产/度量共用一个 module（ticket #4 / #8）。
sys.path.insert(0, str(Path(__file__).resolve().parent))
import rule_router as rr  # noqa: E402

DEFAULT_GUARDS = {
    "token_url_cutoff": time.strftime("%Y-%m-%d"),
    "budget_protect": 400,
    "max_token_urls_hist": 400,
}

results = []  # (level, code, ok, detail)


def add(level, code, ok, detail):
    results.append({"level": level, "code": code, "ok": ok, "detail": detail})


def load_json(p, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def required_json(path, code, *, require_nonempty=True):
    """Fail closed for a required fixture and return its parsed object."""
    if not path.exists():
        add("FAIL", code, False, f"MISSING: {path}")
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        add("FAIL", code, False, f"UNREADABLE: {path}: {exc}")
        return None
    if not isinstance(value, dict) or (require_nonempty and not value):
        add("FAIL", code, False, f"EMPTY_OR_INVALID: {path}")
        return None
    return value


def emit_and_exit(a, fails):
    if a.json:
        print(json.dumps({"ok": not fails, "results": results}, ensure_ascii=False, indent=1))
    else:
        for r in results:
            flag = "PASS" if r["ok"] else ("FAIL" if r["level"] == "FAIL" else "WARN")
            print(f"[{flag}] {r['code']:22s} {r['detail']}")
        print(f"\nFAIL={len(fails)} WARN={sum(1 for r in results if r['level'] == 'WARN')}")
    sys.exit(1 if fails else 0)


def read_ledger(runs_root):
    rows = []
    if not runs_root.exists():
        return rows
    for f in sorted(runs_root.glob("*/url_ledger.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                rows.append({"at": 0, "bad_line": line[:80], "_file": f.name})
    return rows


def main():
    global ROOT, STATE, REORG, CONFIG, PROGRESS, RULES_PATH, GUARDS, RUNS, KB_BASELINE
    ap = argparse.ArgumentParser()
    ap.add_argument("--online", action="store_true",
                    help="兼容旧写法（结构铁律现已默认开启）")
    ap.add_argument("--offline", action="store_true",
                    help="跳过结构铁律（只做本地检查，不调 IMA API）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--root", default=str(ROOT), help="仓库根目录")
    ap.add_argument("--state", default=None,
                    help="state.json 路径；联网模式必填，离线/自测可省略以使用合成夹具")
    ap.add_argument("--reorg", default=None,
                    help="reorg state 路径；联网模式必填且 kbs 非空，离线/自测可省略以使用合成夹具")
    ap.add_argument("--config", default="scripts/monitor/config.json", help="monitor config 路径（在线检查用）")
    ap.add_argument("--progress", default="fixtures/check_chain/progress.json", help="long-token progress 路径（可选）")
    ap.add_argument("--rules", default="scripts/monitor/classify_rules.json", help="分类规则表路径")
    ap.add_argument("--guards", default="config/guards.json", help="守卫配置路径")
    ap.add_argument("--runs", default="_automation_runs", help="url_ledger 搜索根目录（可选）")
    ap.add_argument("--kb-baseline", default="scripts/tools/kb_baseline.json", help="硬编码 kb 基线路径")
    ap.add_argument("--self-test", action="store_true",
                    help="回放测试：注入合成空壳 + 缺库规则 + AI 编程口径，断言 I2/I8/口径均生效")
    a = ap.parse_args()
    a.online = not a.offline and not a.self_test

    ROOT = Path(a.root).expanduser().resolve()
    def resolve_path(value):
        p = Path(value).expanduser()
        return p.resolve() if p.is_absolute() else (ROOT / p).resolve()

    # 合成夹具只允许离线/自测显式使用；联网模式必须由调用方注入真实数据源。
    if a.state is None:
        if a.offline or a.self_test:
            a.state = "fixtures/check_chain/state.json"
        else:
            add("FAIL", "ONLINE_INPUT_REQUIRED", False,
                "联网模式必须显式传 --state（真实主事实源）；合成夹具仅限 --offline/--self-test")
    if a.reorg is None:
        if a.offline or a.self_test:
            a.reorg = "fixtures/check_chain/reorg.json"
        else:
            add("FAIL", "ONLINE_INPUT_REQUIRED", False,
                "联网模式必须显式传 --reorg（真实 kbs 映射）；合成夹具仅限 --offline/--self-test")
    input_errors = [r for r in results if r["level"] == "FAIL" and not r["ok"]]
    if input_errors:
        emit_and_exit(a, input_errors)

    STATE = resolve_path(a.state)
    REORG = resolve_path(a.reorg)
    CONFIG = resolve_path(a.config)
    PROGRESS = resolve_path(a.progress)
    RULES_PATH = resolve_path(a.rules)
    GUARDS = resolve_path(a.guards)
    RUNS = resolve_path(a.runs)
    KB_BASELINE = resolve_path(a.kb_baseline)

    # Required fixtures are validated before any guard can produce a vacuous PASS.
    fixture_state = required_json(STATE, "FIXTURE_STATE")
    fixture_reorg = required_json(REORG, "FIXTURE_REORG")
    if a.online and fixture_reorg is not None:
        kbs = fixture_reorg.get("kbs")
        if not isinstance(kbs, dict) or not kbs:
            add("FAIL", "FIXTURE_REORG", False,
                f"EMPTY: kbs collection is empty: {REORG}; 联网结构检查需要真实归档映射，不能按归档 0 库判 PASS")
            fixture_reorg = None
    fixture_rules = required_json(RULES_PATH, "FIXTURE_RULES")
    fixture_guards = required_json(GUARDS, "FIXTURE_GUARDS")
    fixture_baseline = required_json(KB_BASELINE, "FIXTURE_KB_BASELINE")
    if fixture_state is not None:
        imported_fixture = fixture_state.get("imported")
        if not isinstance(imported_fixture, dict) or not imported_fixture:
            add("FAIL", "FIXTURE_STATE", False, f"EMPTY: imported collection is empty: {STATE}")
            fixture_state = None
    if fixture_rules is not None and (not isinstance(fixture_rules.get("rules"), list)
                                      or not fixture_rules["rules"]):
        add("FAIL", "FIXTURE_RULES", False, f"EMPTY: rules collection is empty: {RULES_PATH}")
        fixture_rules = None
    fixture_fails = [r for r in results if r["level"] == "FAIL" and not r["ok"]]
    if fixture_fails:
        emit_and_exit(a, fixture_fails)

    # self-test 合成数据只放内存，不写主事实源、不写 holdout 冻结 key。
    selftest_cfg = None
    selftest_norm_ok = False
    guards = dict(DEFAULT_GUARDS)
    guards.update(fixture_guards or {})
    cutoff = guards["token_url_cutoff"]

    state = fixture_state or {}
    imported = state.get("imported", {})
    reorg = fixture_reorg or {}
    ledger = read_ledger(RUNS)

    if a.self_test:
        # 用例 1：合成空壳，断言 I2 必须拦截
        fake = "https://mp.weixin.qq.com/s/" + "A" * 75
        imported = dict(imported)
        imported[fake] = {"title": fake, "account": "SYNTH",
                          "date": cutoff + "T00:00:00+08:00"}
        # 用例 2：合成只覆盖 ①⑤⑥ 的规则表，断言 I8 规则覆盖必须 FAIL
        selftest_cfg = {
            "default_target": "⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感",
            "rules": [
                {"target": "① AI编程与开发工具||①.1.1 工具实测与开源项目",
                 "keywords": ["ai编程"]},
                {"target": "⑤ 投资量化与 AI 金融||⑤.1 量化策略与回测",
                 "keywords": ["量化"]},
                {"target": "⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感",
                 "keywords": ["随感"]},
            ],
        }
        # 用例 3：匹配口径——「AI  编程」去空白后应命中「ai编程」，不靠字面相等
        selftest_norm_ok = (
            rr.route("AI  编程 实战", selftest_cfg)
            == "① AI编程与开发工具||①.1.1 工具实测与开源项目")

    # ---------- I2 新写入不得出现"空壳"（token 链 + 标题失效）----------
    # 判据不是"token 形态"（token 链约 1/3 能正常解析），而是空壳特征：
    # 标题为空/以 http 开头/与 token 相同 —— 即 IMA 抓取失败后的落库形态。
    def is_shell(url, v):
        t = str(v.get("title", "") or "").strip()
        if not TOKEN_RE.search(url):
            return False
        return (not t) or t.startswith("http") or t == url

    new_shell = [
        (u, v) for u, v in imported.items()
        if isinstance(v, dict)
        and str(v.get("date", ""))[:10] >= cutoff
        and is_shell(u, v)
    ]
    add("FAIL", "I2_token_url_new", not new_shell,
        f"cutoff={cutoff} 新增空壳 {len(new_shell)} 条"
        + (f"，例：{new_shell[0][1].get('title', '')[:20]}" if new_shell else ""))

    # 报告级：token 形态但标题正常（可解析，仅形态告警）
    new_tok_oktitle = [
        (u, v) for u, v in imported.items()
        if isinstance(v, dict)
        and str(v.get("date", ""))[:10] >= cutoff
        and TOKEN_RE.search(u) and not is_shell(u, v)
    ]
    add("WARN", "H3_token_form_only", True,
        f"新增 token 形态但标题正常 {len(new_tok_oktitle)} 条（可解析，不计失败）")

    # ---------- I4 台账内 new_url 必须合规 ----------
    bad_new = [r for r in ledger if r.get("status") == "ok"
               and not GOOD_RE.search(str(r.get("new_url", "")))]
    add("FAIL", "I4_good_url_shape", not bad_new,
        f"台账 ok {sum(1 for r in ledger if r.get('status')=='ok')} 条，不合规 {len(bad_new)} 条")

    # ---------- I5 台账存在时，state 不得早于末条记录 ----------
    def _is_fixture_state():
        try:
            resolved = Path(STATE).resolve()
            return (ROOT / "fixtures").resolve() in resolved.parents
        except OSError:
            return False

    if not ledger:
        add("WARN", "I5_ledger_present", False,
            f"SKIPPED: 尚无 url_ledger.jsonl（ADR-002 未落地），跳过顺序校验；搜索根={RUNS}")
    elif _is_fixture_state():
        add("WARN", "I5_state_after_ledger", False,
            f"SKIPPED: 夹具 state 的 mtime 不参与台账顺序校验（STATE={STATE}）；"
            f"实时验收请显式传真实 --state")
    else:
        last_ts = max((r.get("at") or 0) for r in ledger)
        state_mtime = STATE.stat().st_mtime
        add("FAIL", "I5_state_after_ledger", state_mtime + 120 >= last_ts,
            f"state_mtime={int(state_mtime)} ledger_last={int(last_ts)}")

    # ---------- I6 配额保护 ----------
    used = reorg.get("daily_used", 0)
    add("FAIL", "I6_budget", used < guards["budget_protect"],
        f"daily_used={used} < {guards['budget_protect']}")

    # ---------- I7 硬编码 kb_id 无新增 ----------
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import check_hardcoded_kb as chk
        cur = {}
        for p in sorted((ROOT / "scripts").rglob("*.py")):
            if any(x in p.name for x in (".bak", "check_hardcoded_kb")):
                continue
            hits = chk.scan(p)
            if hits:
                cur[p.name] = sorted({v for _, v in hits})
        base = fixture_baseline or {}
        new_hits = {f: sorted(set(ids) - set(base.get(f, []))) for f, ids in cur.items()}
        new_hits = {f: ids for f, ids in new_hits.items() if ids}
        add("FAIL", "I7_hardcoded_kb_new", not new_hits,
            f"新增硬编码 {sum(len(v) for v in new_hits.values())} 处"
            + (f"：{list(new_hits)[:3]}" if new_hits else ""))
    except Exception as e:  # 扫描器自身坏了不能静默通过
        add("FAIL", "I7_hardcoded_kb_new", False, f"扫描器异常：{e}")

    # ---------- 报告级：历史欠账 ----------
    hist_tokens = [(u, v) for u, v in imported.items()
                   if isinstance(v, dict) and TOKEN_RE.search(u)]
    add("WARN", "H1_token_backlog", len(hist_tokens) <= guards["max_token_urls_hist"],
        f"历史 token 链存量 {len(hist_tokens)} 条（阈值 {guards['max_token_urls_hist']}）")

    prog = load_json(PROGRESS, {}) or {}
    ok = sum(1 for v in prog.values() if isinstance(v, dict) and v.get("status") == "ok")
    fail = len(prog) - ok
    if not prog:
        add("WARN", "H2_ledger_gap", False,
            f"SKIPPED: progress fixture missing or empty: {PROGRESS}；不据此判定台账完整")
    else:
        add("WARN", "H2_ledger_gap", True, f"12-09 台账：ok={ok} fail={fail} total={len(prog)}（账外 79 条见报告）")

    # ---------- I8 分类规则覆盖（2026-12-12 事故后新增）----------
    # 规则表缺整个库不会报错，只会静默全部落 default_target。
    # 2026-12-12 实测：v2 只覆盖 ①⑤⑥，②③④⑦ 零规则，700 条残留里 576 条被判「杂谈与随感」。
    try:
        rcfg = selftest_cfg if selftest_cfg is not None else rr.load_rules(RULES_PATH)
        cnt = {}
        for r in rcfg.get("rules", []):
            cnt[r["target"][0]] = cnt.get(r["target"][0], 0) + 1
        zero = [k for k in ("①", "②", "③", "④", "⑤", "⑥", "⑦") if not cnt.get(k)]
        add("FAIL", "I8_rule_coverage", not zero,
            f"规则 {len(rcfg.get('rules', []))} 条，覆盖 {cnt}"
            + (f"，零规则库：{'/'.join(zero)}（会全落 default {rcfg.get('default_target')}）" if zero else ""))
    except Exception as e:
        add("FAIL", "I8_rule_coverage", False, f"读取规则表失败：{e}")

    # ---------- I1 结构铁律（默认联网；--offline 跳过）----------
    # 2026-12-12：根平铺的度量统一走 check_root_flat.audit()，守卫不再自带一套
    # 分页实现（原实现用 node 调用、且历史上曾因 offset/cursor 混用而假绿）。
    if a.online:
        try:
            os.environ["IMA_STATE"] = str(REORG)
            os.environ["IMA_CONFIG"] = str(CONFIG)
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import check_root_flat as crf

            plan = crf.audit(stop_at_archive=1, pause=0.3)
            arch = plan.get("archive") or {}
            errs = {k: v["err"] for k, v in arch.items() if v.get("err")}
            bad = {k: v["flat"] for k, v in arch.items() if v.get("flat")}
            if errs:
                # 读不到 ≠ 结构合规：报"未验证"，但不因网络抖动卡死整天任务
                add("WARN", "I1_archive_flat", False,
                    f"{len(errs)} 库读取失败，结构未验证：{list(errs)[:2]}")
            else:
                plain = {k: v["flat"] for k, v in arch.items()}
                add("FAIL", "I1_archive_flat", not bad,
                    f"归档 {len(plain)} 库根平铺：{plain}"
                    + (f"；散文件库：{'/'.join(bad)}" if bad else ""))

            u = plan.get("uncat") or {}
            if u.get("err"):
                add("WARN", "I1_uncat_inflight", True,
                    f"未分类库读取失败，在途量未验证：{u['err']}")
            else:
                # 未分类根是"在途队列"，只能报欠账、不能 FAIL：
                # 若把积压设成 FAIL，阶段 A 一红 → 当日流程中止 → 永远进不到
                # 分类阶段去清积压，门禁反而把唯一修复路径锁死。
                # "当日已开跑"用当日入库数判断，不能用 run 目录是否存在——
                # 【启动】第一步就建 run 目录，用它判断会恒为"已开跑"，门禁失效。
                tolerate = int(guards.get("root_flat_uncat_tolerate", 0))
                flat_u = u.get("flat", 0)
                new_today = sum(
                    1 for v in imported.values()
                    if isinstance(v, dict) and str(v.get("date", ""))[:10] == cutoff)
                ok_u = flat_u <= tolerate or new_today > 0
                add("WARN", "I1_uncat_inflight", ok_u,
                    f"未分类根在途 {flat_u} 条（容忍基线 {tolerate}，"
                    f"当日入库 {new_today} 条）"
                    + ("" if ok_u else "：**开工前已有积压，必须先清空未分类再写新**"))
        except Exception as e:
            add("WARN", "I1_archive_flat", False, f"结构铁律检查异常（未验证）：{e}")

    # ---------- 输出 ----------
    fails = [r for r in results if r["level"] == "FAIL" and not r["ok"]]
    warns = [r for r in results if r["level"] == "WARN"]

    if a.self_test:
        i2_ok = any(r["code"] == "I2_token_url_new" and r["level"] == "FAIL"
                    and not r["ok"] for r in results)
        i8_ok = any(r["code"] == "I8_rule_coverage" and r["level"] == "FAIL"
                    and not r["ok"] for r in results)
        cases = [
            ("I2 合成空壳被拦截", i2_ok),
            ("I8 缺库规则覆盖 FAIL", i8_ok),
            ("AI 编程去空白口径命中（经 rr.route）", selftest_norm_ok),
        ]
        failed = [name for name, ok in cases if not ok]
        if failed:
            for name in failed:
                print(f"SELFTEST FAIL：{name} 未通过", file=sys.stderr)
            print(f"SELFTEST FAIL：{len(failed)}/{len(cases)} 项失败", file=sys.stderr)
            sys.exit(1)
        print("SELFTEST PASS（三项：I2 空壳拦截 / I8 缺库覆盖 FAIL / AI 编程去空白口径命中）")
        sys.exit(0)
    if a.json:
        print(json.dumps({"ok": not fails, "results": results}, ensure_ascii=False, indent=1))
    else:
        for r in results:
            flag = "PASS" if r["ok"] else ("FAIL" if r["level"] == "FAIL" else "WARN")
            print(f"[{flag}] {r['code']:22s} {r['detail']}")
        print(f"\nFAIL={len(fails)} WARN={len(warns)}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
