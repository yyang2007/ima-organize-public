#!/usr/bin/env python3
"""校验 ticket / spec 正文是否满足 .github/ISSUE_TEMPLATE 的必备口径。

发布前使用：
    python scripts/tools/check_ticket_body.py --body-file body.md --title "[TICKET N] ..."
    python scripts/tools/check_ticket_body.py --kind spec --body-file spec.md

退出码：0=通过；1=有缺失项或命中禁用措辞；2=输入/用法错误。
只读、离线；不联网、不改 issue、不调用 IMA API。
"""
import argparse
import re
import sys
from pathlib import Path

GUARD_FILES = (
    "check_all.py",
    "check_write_bypass.py",
    "file_guard.py",
    "check_hardcoded_kb.py",
    "weread_auth.py",
)
EMPTY_GREEN_TERMS = ("空集合", "UNVERIFIED", "全 SKIP", "全SKIP", "分母不可得")
BANNED_PHRASES = ("可立即开始", "无须逐号确认")
OWNER_TERMS = ("唯一 owner", "单一 owner", "唯一入口", "唯一写入口", "唯一 HTTP")
TITLE_DENOM_RE = re.compile(r"(?<![0-9])\d+\s*(?:个)?(?:新号|账号|公众号)")


def has_section(text, pattern):
    return re.search(r"(?m)^##\s+" + pattern + r"\s*$", text) is not None


def validate(text, *, kind="ticket", title=""):
    """返回问题列表；空列表表示通过。每项形如 ``CODE\\tdetail``。"""
    if kind not in ("ticket", "spec"):
        raise ValueError(f"unsupported kind: {kind}")
    problems = []

    def need(ok, code, detail):
        if not ok:
            problems.append(f"{code}\t{detail}")

    if kind == "ticket":
        need(has_section(text, r"What to build"), "MISSING_SECTION", "## What to build")
        need(has_section(text, r"Acceptance criteria"), "MISSING_SECTION", "## Acceptance criteria")
        need(has_section(text, r"Blocked by"), "MISSING_SECTION", "## Blocked by")
    else:
        need(has_section(text, r"背景"), "MISSING_SECTION", "## 背景")
        need(has_section(text, r"(?:已敲定)?口径"), "MISSING_SECTION", "## 已敲定口径")
        need(has_section(text, r"拆分"), "MISSING_SECTION", "## 拆分")

    need(re.search(r"(?m)^##\s+.*强制手段", text) is not None,
         "MISSING_SECTION", "## 强制手段与单一 owner")
    need(any(g in text for g in GUARD_FILES), "MISSING_GUARD",
         "one of: " + ", ".join(GUARD_FILES))
    need(any(t in text for t in OWNER_TERMS) or "owner" in text.lower(),
         "MISSING_OWNER", "唯一 owner / 唯一入口")
    need(any(t in text for t in EMPTY_GREEN_TERMS), "MISSING_EMPTY_GREEN",
         "空集合 / 全 SKIP / UNVERIFIED / 分母不可得")
    need("认领" in text and "授权" in text, "MISSING_AUTH_BOUNDARY",
         "认领 ≠ 授权（ready-for-agent 仅表示可认领）")

    for phrase in BANNED_PHRASES:
        need(phrase not in text, "BANNED_PHRASE", phrase)

    if title and TITLE_DENOM_RE.search(title):
        problems.append(f"TITLE_HARDCODED_DENOM\t{title.strip()}")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--body-file", required=True,
                    help="ticket/spec 正文 Markdown 文件；- 表示从 stdin 读取")
    ap.add_argument("--title", default="", help="issue 标题（检查是否硬编码账号数）")
    ap.add_argument("--kind", choices=("ticket", "spec"), default="ticket")
    args = ap.parse_args(argv)

    try:
        if args.body_file == "-":
            text = sys.stdin.read()
        else:
            text = Path(args.body_file).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"INPUT_ERROR\t{exc}", file=sys.stderr)
        return 2

    problems = validate(text, kind=args.kind, title=args.title)
    if problems:
        for problem in problems:
            print(f"TICKET_BODY_FAIL\t{problem}")
        return 1
    print("TICKET_BODY_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
