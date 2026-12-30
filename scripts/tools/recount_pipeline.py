#!/usr/bin/env python3
"""口径复算脚本（只读业务数据，写独立结果文件）。

目的：从注入的输入路径独立重算「坏链修复 / 回填」相关的所有计数，
供他人核对报告中的每个数字。不修改业务状态。

路径注入优先级：命令行参数 > 环境变量 > --config JSON > 仓库相对默认值。
state/db 没有默认值，完整复算时必须显式注入；`--verify-sources` 是
只校验迁移数据源的独立子命令，不读取业务 state/db，也不做完整复算。
输出：outputs/recount_pipeline_result.json + 控制台表格
"""
import argparse
import collections
import csv
import datetime
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUN_NAMES = ("12-09_first", "12-09_second", "12-12_full")
ENV_KEYS = {
    "state": "RECOUNT_STATE",
    "db": "RECOUNT_DB",
    "csv": "RECOUNT_CSV",
    "progress": "RECOUNT_PROGRESS",
    "out": "RECOUNT_OUT",
    "runs_json": "RECOUNT_RUNS_JSON",
}
DEFAULTS = {
    "csv": "outputs/长token坏链清单_2026-12-10.csv",
    "progress": "_automation_runs/2026-12-09/long_token_fix_progress.json",
    "out": "outputs/recount_pipeline_result.json",
    "runs_json": "docs/evidence/ticket25-runs.json",
}
TOKEN_RE = re.compile(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_-]{40,})")
GOOD_RE = re.compile(r"mp\.weixin\.qq\.com/s\?__biz=")


def resolve(base, value):
    p = Path(value).expanduser()
    return p.resolve() if p.is_absolute() else (Path(base) / p).resolve()


def load_config(path):
    if path is None:
        return {}, ROOT
    config_path = resolve(ROOT, path)
    if not config_path.is_file():
        raise FileNotFoundError(f"MISSING config: {config_path}")
    data = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"INVALID config: {config_path}")
    return data, config_path.parent


def inject_paths(args, cfg, base):
    paths = {}
    for key, env_key in ENV_KEYS.items():
        cli_value = getattr(args, key, None)
        env_value = os.environ.get(env_key)
        config_value = cfg.get(key)
        raw = cli_value
        if raw is None and env_value not in (None, ""):
            raw = env_value
        if raw is None and config_value not in (None, ""):
            raw = config_value
        if raw is None:
            raw = DEFAULTS.get(key)
        if raw is None or str(raw).strip() == "":
            if key == "runs_json" or (not args.verify_sources and key in ("state", "db")):
                raise ValueError(
                    f"MISSING_INPUT {key}: use --{key.replace('_', '-')} / {env_key} / --config")
            paths[key] = None
        else:
            paths[key] = resolve(base, raw)
    return paths


def load_run_summaries(path):
    """Load the stable structured source; missing/incomplete evidence fails closed."""
    if not path.is_file():
        raise FileNotFoundError(f"MISSING run summary: {path}")
    try:
        runs = json.loads(path.read_text(encoding="utf-8"))["runs"]
        if set(runs) != set(RUN_NAMES):
            raise ValueError("run names do not match the three migrated consumers")
        for name in RUN_NAMES:
            row = runs[name]
            if not isinstance(row["targets"], int) or not isinstance(row["todo"], int):
                raise ValueError(f"non-integer counts: {name}")
            if row["result"] is not None and (len(row["result"]) != 3 or
                                               not all(isinstance(value, int) for value in row["result"])):
                raise ValueError(f"invalid result: {name}")
        return runs
    except ValueError as error:
        raise ValueError(f"INVALID run summary: {error}") from error
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise ValueError(f"INVALID run summary: {error}") from error


def verify_sources(runs, paths):
    """独立子命令：只证明数据源迁移完整，不执行完整业务复算。"""
    for name in RUN_NAMES:
        row = runs[name]
        print(f"{name}: targets={row['targets']} todo={row['todo']} result={row['result']}")
    print(f"SOURCE_VERIFY source={paths['runs_json']} mode=verify_sources status=OK")
    print("NOTE: state/db/csv/progress are not read in this subcommand.")
    return 0


def ym(ts):
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m")
    except Exception:
        return "?"


def full_recount(runs, paths):
    state_path = paths["state"]
    db_path = paths["db"]
    csv_path = paths["csv"]
    progress_path = paths["progress"]
    out_path = paths["out"]

    out = {}

    # ---------- 1. state ----------
    state = json.loads(state_path.read_text(encoding="utf-8"))
    imported = state["imported"]
    out["state_imported_total"] = len(imported)

    by_date = collections.Counter()
    token_by_date = collections.Counter()
    acct_1209 = collections.Counter()
    for url, v in imported.items():
        if not isinstance(v, dict):
            continue
        d = str(v.get("date", ""))[:10]
        by_date[d] += 1
        if TOKEN_RE.search(url):
            token_by_date[d] += 1
            if d == "2026-12-09":
                acct_1209[v.get("account", "(empty)")] += 1

    out["state_by_date_top10"] = dict(by_date.most_common(10))
    out["state_token_url_by_date"] = dict(token_by_date.most_common(20))
    out["state_1209_token_remaining_by_account"] = dict(acct_1209)
    out["state_1209_total_entries"] = by_date.get("2026-12-09", 0)
    out["state_good_url_total"] = sum(1 for u in imported if GOOD_RE.search(u))

    # ---------- 2. progress ----------
    prog = json.loads(progress_path.read_text(encoding="utf-8"))
    out["progress_total"] = len(prog)
    st = collections.Counter(
        v.get("status") for v in prog.values() if isinstance(v, dict)
    )
    out["progress_by_status"] = dict(st)
    out["progress_ok"] = st.get("ok", 0)
    out["progress_fail"] = len(prog) - st.get("ok", 0)

    # 失败项是否有 account
    fail_no_account = sum(
        1 for v in prog.values()
        if isinstance(v, dict) and v.get("status") != "ok" and not v.get("account")
    )
    out["progress_fail_missing_account"] = fail_no_account

    # ok 项：旧链是否已从 state 移除、新链是否已进入 state
    ok_old_still = ok_new_missing = 0
    for k, v in prog.items():
        if not isinstance(v, dict) or v.get("status") != "ok":
            continue
        if k in imported:
            ok_old_still += 1
        if v.get("good_url") not in imported:
            ok_new_missing += 1
    out["progress_ok_old_url_still_in_state"] = ok_old_still
    out["progress_ok_good_url_missing_from_state"] = ok_new_missing

    # ok 项的 good_url 是否合规
    bad_good = [
        k for k, v in prog.items()
        if isinstance(v, dict) and v.get("status") == "ok"
        and not GOOD_RE.search(v.get("good_url", ""))
    ]
    out["progress_ok_bad_good_url"] = len(bad_good)

    # ---------- 3. CSV 清单 ----------
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8-sig")))
    out["csv_rows"] = len(rows)
    out["csv_by_account"] = dict(
        collections.Counter(r["账号"] for r in rows).most_common()
    )
    toklen = collections.Counter()
    for r in rows:
        m = re.search(r"\((\d+)\)", r.get("错误token(长度)", "") or "")
        toklen[m.group(1) if m else "?"] += 1
    out["csv_token_length_dist"] = dict(toklen)

    out["csv_by_publish_month"] = dict(
        collections.Counter(ym(r.get("发布时间", "")) for r in rows).most_common()
    )

    # CSV 与 progress / state 的交集（按 token 归一）
    csv_tokens = {}
    for r in rows:
        m = TOKEN_RE.search(r.get("旧URL", "") or "")
        if m:
            csv_tokens[m.group(1)] = r

    prog_tokens = set()
    for k in prog:
        m = TOKEN_RE.search(k)
        if m:
            prog_tokens.add(m.group(1))
    state_tokens = {TOKEN_RE.search(u).group(1) for u in imported if TOKEN_RE.search(u)}

    ct = set(csv_tokens)
    out["csv_token_in_progress"] = len(ct & prog_tokens)
    out["csv_token_still_in_state"] = len(ct & state_tokens)
    out["csv_token_never_touched"] = len(ct - prog_tokens - state_tokens)

    # 账号口径对照：CSV 里出现的账号 vs 12-09 实际入账账号
    out["csv_accounts"] = sorted({r["账号"] for r in rows})
    out["progress_accounts"] = sorted(
        {v.get("account") for v in prog.values() if isinstance(v, dict) and v.get("account")}
    )

    # ---------- 4. DB 正文（10 条失败条目的源站可读性） ----------
    fails = [
        (k, v) for k, v in prog.items()
        if isinstance(v, dict) and v.get("status") != "ok"
    ]
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    db_rows = []
    for k, v in fails:
        title = (v.get("title") or "")[:30]
        r = conn.execute(
            "select id,title,length(coalesce(content,'')) as clen,length(coalesce(content_html,'')) as hlen "
            "from articles where title like ? limit 1", (title + "%",)
        ).fetchone()
        db_rows.append({
            "title": title,
            "status": v.get("status"),
            "db_content_len": r["clen"] if r else None,
            "db_html_len": r["hlen"] if r else None,
        })
    conn.close()
    out["fail_items_db_content"] = db_rows
    out["fail_items_db_has_content"] = sum(
        1 for r in db_rows if (r["db_content_len"] or 0) > 500
    )

    # ---------- 5. 稳定结构化运行摘要（ticket #25 迁移，不再读取原始日志） ----------
    out["runs"] = runs

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    def show(k):
        print(f"{k:42s} = {out[k] if not isinstance(out[k], str) else out[k]}")

    for k in [
        "state_imported_total", "state_1209_total_entries",
        "state_1209_token_remaining_by_account", "state_good_url_total",
        "progress_total", "progress_by_status", "progress_ok", "progress_fail",
        "progress_fail_missing_account",
        "progress_ok_old_url_still_in_state", "progress_ok_good_url_missing_from_state",
        "progress_ok_bad_good_url",
        "csv_rows", "csv_by_account", "csv_token_length_dist",
        "csv_token_in_progress", "csv_token_still_in_state", "csv_token_never_touched",
        "fail_items_db_has_content",
    ]:
        show(k)

    print("\n-- csv_by_publish_month --")
    for k, v in out["csv_by_publish_month"].items():
        print(f"  {k}: {v}")
    print("\n-- runs --")
    for k, v in runs.items():
        print(f"  {k}: targets={v['targets']} todo={v['todo']} result={v['result']}")
    print("\n-- fail db content --")
    for r in db_rows:
        print(f"  {r['db_content_len']:>7} | {r['status']:<18} | {r['title']}")
    print(f"\nwritten: {out_path}")
    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="JSON 配置；相对路径基于配置文件目录")
    parser.add_argument("--root", type=Path, default=ROOT, help="无配置时相对路径基准")
    for key in ENV_KEYS:
        parser.add_argument("--" + key.replace("_", "-"), type=Path, default=None,
                            help=f"{key} 路径；优先于 {ENV_KEYS[key]} 与配置文件")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify-sources", action="store_true",
                      help="独立子命令：只校验迁移数据源与路径注入，不读取业务 state/db")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        cfg, config_base = load_config(args.config)
        base = config_base if args.config else Path(args.root).expanduser().resolve()
        paths = inject_paths(args, cfg, base)
        runs = load_run_summaries(paths["runs_json"])
    except (FileNotFoundError, ValueError, OSError, KeyError, TypeError,
            json.JSONDecodeError) as error:
        print(f"ERROR {error}", file=sys.stderr)
        return 1
    if args.verify_sources:
        return verify_sources(runs, paths)
    try:
        return full_recount(runs, paths)
    except (FileNotFoundError, ValueError, OSError, KeyError, TypeError,
            json.JSONDecodeError, sqlite3.Error) as error:
        print(f"ERROR {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
