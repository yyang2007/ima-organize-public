#!/usr/bin/env python3
"""check_ticket_body 离线测试：模板通过、历史票面判红、标题分母与 CLI 退出码。"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/tools"))
import check_ticket_body as ctb  # noqa: E402

TEMPLATE_DIR = ROOT / ".github" / "ISSUE_TEMPLATE"

OLD_TICKET_BODY = """Part of #46

## What to build

从书架差集里任选一个尚未入链路的新公众号，以「单号 + 至多 30 篇未拉正文的历史文章」为一个可独立交付的切片，一次端到端跑通。

## Acceptance criteria

- [ ] 单次切片端到端耗时 ≤5 分钟。
- [ ] 同批重复执行不重复写 IMA，判重命中 `ALREADY_DONE`；台账会计 `unaccounted=0`。
- [ ] 凭据 `-2012` 按排查手册恢复并双源写回。

## Blocked by

无（可立即开始）。
"""


class TemplateTest(unittest.TestCase):
    def test_ticket_template_passes(self):
        text = (TEMPLATE_DIR / "ticket.md").read_text(encoding="utf-8")
        self.assertEqual(ctb.validate(text, kind="ticket", title="[TICKET 1] 单号有界历史切片"), [])

    def test_spec_template_passes(self):
        text = (TEMPLATE_DIR / "spec.md").read_text(encoding="utf-8")
        self.assertEqual(ctb.validate(text, kind="spec", title="[SPEC] 微信读书新号自动发现"), [])


class HistoricalTicketTest(unittest.TestCase):
    def test_old_ticket_body_fails_with_expected_codes(self):
        problems = ctb.validate(OLD_TICKET_BODY, kind="ticket")
        codes = {p.split("\t", 1)[0] for p in problems}
        self.assertIn("MISSING_SECTION", codes)        # 缺席强制手段段
        self.assertIn("MISSING_GUARD", codes)          # 无守卫指针
        self.assertIn("MISSING_EMPTY_GREEN", codes)    # 无空集合/分母不可得
        self.assertIn("MISSING_AUTH_BOUNDARY", codes)  # 无认领≠授权
        self.assertIn("BANNED_PHRASE", codes)          # 命中「可立即开始」

    def test_title_with_hardcoded_account_count_fails(self):
        text = (TEMPLATE_DIR / "ticket.md").read_text(encoding="utf-8")
        problems = ctb.validate(text, kind="ticket", title="[TICKET 2] 54 新号历史缺口分页续跑")
        self.assertEqual(problems, ["TITLE_HARDCODED_DENOM\t[TICKET 2] 54 新号历史缺口分页续跑"])

    def test_clean_ticket_title_numbers_are_allowed(self):
        text = (TEMPLATE_DIR / "ticket.md").read_text(encoding="utf-8")
        self.assertEqual(ctb.validate(text, kind="ticket", title="[TICKET 2] 新号历史缺口续跑"), [])


class CliTest(unittest.TestCase):
    def test_cli_pass_and_fail_and_input_error(self):
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / "good.md"
            good.write_text((TEMPLATE_DIR / "ticket.md").read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(ctb.main(["--body-file", str(good)]), 0)

            bad = Path(td) / "bad.md"
            bad.write_text(OLD_TICKET_BODY, encoding="utf-8")
            self.assertEqual(ctb.main(["--body-file", str(bad)]), 1)

            self.assertEqual(ctb.main(["--body-file", str(Path(td) / "missing.md")]), 2)


if __name__ == "__main__":
    unittest.main()
