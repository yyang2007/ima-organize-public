#!/usr/bin/env python3
"""Ticket #32 weread-minus-IMA gap list: read-only, offline-fixture tests.

Run: python -m unittest scripts.tests.test_weread_minus_ima -v
No network, no IMA client, no state.json mutation is exercised here.
"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _spec28_testutil import ROOT, remove_tmp, run  # noqa: E402

ENUMERATOR = ROOT / "scripts/tools/enumerate_weread_readonly.py"
DIFFER = ROOT / "scripts/tools/build_weread_minus_ima.py"
MIRROR = ROOT / "scripts/tools/build_identity_mirror.py"


def og_url(n):
    return f"https://mp.weixin.qq.com/s?__biz=Biz{n}==&mid=100{n}&idx=1&sn=tok{n}"


def triple_key(n):
    return f"Biz{n}==|100{n}|1"


def write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def read_jsonl(path):
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]


def make_fixture(path, accounts, pages, sessions=2):
    Path(path).write_text(json.dumps({"accounts": accounts, "sessions": sessions, "pages": pages},
                                     ensure_ascii=False), encoding="utf-8")


class TestWereadReadonlyEnumeration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT, ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.out = self.base / "weread"
        self.fixture = self.base / "fixture.json"

    def tearDown(self):
        remove_tmp(self.tmp)

    def enumerate(self):
        return run(ENUMERATOR, "--fixture", self.fixture, "--out-dir", self.out)

    def test_pages_to_complete_with_empty_page_evidence(self):
        make_fixture(self.fixture,
                     [{"id": "A1", "name": "账号甲"}],
                     {"A1": [
                         {"rows": [{"aid": "r1", "title": "标题一", "url": ""},
                                   {"aid": "r2", "title": "标题二", "url": ""}], "group_count": 1},
                         {"rows": [], "group_count": 0},
                     ]})
        proc = self.enumerate()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        status = json.loads((self.out / "account_status.json").read_text(encoding="utf-8"))
        acc = status["accounts"][0]
        self.assertEqual(acc["status"], "complete")
        self.assertTrue(acc["complete"])
        self.assertEqual(acc["evidence"]["empty_page_at_offset"], 1)
        baseline = read_jsonl(self.out / "weread_baseline.jsonl")
        self.assertEqual([(b["review_id"], b["title"], b["account_name"]) for b in baseline],
                         [("r1", "标题一", "账号甲"), ("r2", "标题二", "账号甲")])

    def test_denominator_accounts_are_separated_not_faked_complete(self):
        make_fixture(self.fixture,
                     [{"id": "A1", "name": "-2012号"}, {"id": "A2", "name": "401号"},
                      {"id": "A3", "name": "正常号"}],
                     {"A1": [{"err": "errcode_-2012"}],
                      "A2": [{"err": "http_401"}],
                      "A3": [{"rows": [{"aid": "r1", "title": "标题", "url": ""}], "group_count": 1},
                             {"rows": [], "group_count": 0}]})
        proc = self.enumerate()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        status = json.loads((self.out / "account_status.json").read_text(encoding="utf-8"))
        by_name = {a["account_name"]: a for a in status["accounts"]}
        self.assertEqual(by_name["-2012号"]["status"], "denominator_unavailable_-2012")
        self.assertEqual(by_name["401号"]["status"], "denominator_unavailable_401")
        self.assertEqual(by_name["正常号"]["status"], "complete")
        for name in ("-2012号", "401号"):
            self.assertFalse(by_name[name]["complete"])
            self.assertFalse(by_name[name]["evidence"].get("empty_page_at_offset"))
        self.assertEqual(status["counts"]["denominator_unavailable"], 2)
        baseline = read_jsonl(self.out / "weread_baseline.jsonl")
        self.assertEqual({b["review_id"] for b in baseline}, {"r1"})

    def test_31_accounts_covered_and_max_pages_is_incomplete(self):
        accounts = [{"id": f"A{i}", "name": f"账号{i:02d}"} for i in range(1, 32)]
        pages = {}
        for i in range(1, 32):
            aid = f"A{i}"
            if i == 31:
                pages[aid] = [{"rows": [{"aid": f"r31_{p}", "title": "t", "url": ""}],
                               "group_count": 1} for p in range(5)]
            elif i == 30:
                pages[aid] = [{"err": "errcode_-2012"}]
            else:
                pages[aid] = [{"rows": [{"aid": f"r{i}", "title": "t", "url": ""}], "group_count": 1},
                              {"rows": [], "group_count": 0}]
        make_fixture(self.fixture, accounts, pages)
        proc = run(ENUMERATOR, "--fixture", self.fixture, "--out-dir", self.out, "--max-pages", "2")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        status = json.loads((self.out / "account_status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["counts"]["total"], 31)
        c = status["counts"]
        self.assertEqual(c["complete"] + c["denominator_unavailable"] + c["incomplete"], 31)
        self.assertEqual(c["complete"], 29)
        self.assertEqual(c["denominator_unavailable"], 1)
        self.assertEqual(c["incomplete"], 1)
        by_name = {a["account_name"]: a for a in status["accounts"]}
        self.assertEqual(by_name["账号31"]["status"], "incomplete_max_pages")

    def test_offline_fixture_is_labeled_not_live_network(self):
        make_fixture(self.fixture, [{"id": "A1", "name": "甲"}],
                     {"A1": [{"rows": [], "group_count": 0}]})
        self.assertEqual(self.enumerate().returncode, 0)
        status = json.loads((self.out / "account_status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["enumeration_mode"], "offline_fixture")
        self.assertFalse(status["network_confirmed"])
        self.assertTrue(status["unverifiable"])


class TestWereadMinusImaDiff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT, ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.out = self.base / "diff"
        self.baseline = self.base / "baseline.jsonl"
        self.account_status = self.base / "account_status.json"
        self.mirror = self.base / "mirror.jsonl"
        self.snapshot = self.base / "ima.jsonl"
        self.pending = self.base / "pending_urls.jsonl"
        self.state = self.base / "state.json"
        self._seed()

    def tearDown(self):
        remove_tmp(self.tmp)

    def _seed(self):
        comp = {"account_id": "A1", "account_name": "账号甲", "status": "complete", "complete": True}
        denom = {"account_id": "A2", "account_name": "账号乙", "status": "denominator_unavailable_-2012", "complete": False}
        self.account_status.write_text(json.dumps({
            "enumeration_mode": "offline_fixture", "network_confirmed": False,
            "accounts": [comp, denom],
        }, ensure_ascii=False), encoding="utf-8")
        rows = [{"review_id": f"r{i}", "account_id": "A1", "account_name": "账号甲",
                 "title": f"标题{i}", "url": ""} for i in range(1, 8)]
        rows.append({"review_id": "rD", "account_id": "A2", "account_name": "账号乙",
                     "title": "分母不可得", "url": ""})
        write_jsonl(self.baseline, rows)
        self.state.write_text(json.dumps({"imported": {}}), encoding="utf-8")

        def mir(rid, og, triple, mstat, mids, og_status, og_error=None, meta=None):
            row = {"review_id": rid, "account_name": "账号甲", "weread_title": rid,
                   "og_url": og, "og_status": og_status, "og_error": og_error,
                   "biz": triple.split("|")[0] if triple else None,
                   "mid": triple.split("|")[1] if triple else None,
                   "idx": triple.split("|")[2] if triple else None,
                   "triple_key": triple, "ima_media_ids": mids,
                   "ima_match_status": mstat, "ima_match_key": None,
                   "import_status": "IMA_PRESENT" if mids else "IMA_ABSENT",
                   "missing_reason": [], "state_evidence": None,
                   "source_export": "fixture", "rules_version": "og-url-triple-v1"}
            if meta:
                row.update(meta)
            return row

        mirror_rows = [
            mir("r1", og_url(1), triple_key(1), "IMA_MATCH_TRIPLE", ["m1"], "OG_RESOLVED",
                meta={"ima_match_key": "TRIPLE"}),
            mir("r2", og_url(2), triple_key(2), "IMA_MATCH_AMBIGUOUS", ["m2", "m3"], "OG_RESOLVED",
                meta={"ima_match_key": "TRIPLE"}),
            mir("r3", og_url(3), triple_key(3), "IMA_NOT_FOUND", [], "OG_RESOLVED"),
            mir("r4", None, None, "IMA_NOT_FOUND", [], "OG_PENDING", "no_og"),
            mir("r5", None, None, "IMA_NOT_FOUND", [], "OG_NOT_ATTEMPTED"),
            mir("r6", "https://mp.weixin.qq.com/s?__biz=Biz6==&mid=1006", None,
                "IMA_MATCH_OG_URL", ["m6"], "OG_RESOLVED", meta={"ima_match_key": "OG_URL"}),
            mir("r7", "https://mp.weixin.qq.com/s?__biz=Biz7==&mid=1007", None,
                "IMA_NOT_FOUND", [], "OG_RESOLVED"),
            mir("rD", og_url(8), triple_key(8), "IMA_NOT_FOUND", [], "OG_RESOLVED"),
            mir("rIMA_only", og_url(9), triple_key(9), "IMA_PRESENT", ["m9"], "OG_RESOLVED"),
        ]
        write_jsonl(self.mirror, mirror_rows)
        write_jsonl(self.snapshot, [
            {"media_id": "m1", "url_info": {"url": og_url(1)}},
            {"media_id": "m2", "url_info": {"url": og_url(2)}},
            {"media_id": "m3", "url_info": {"url": og_url(2)}},
            {"media_id": "m6", "url_info": {"url": "https://mp.weixin.qq.com/s?__biz=Biz6==&mid=1006"}},
            {"media_id": "m9", "url_info": {"url": og_url(9)}},
        ])
        write_jsonl(self.pending, [{"review_id": "r4", "error_type": "no_og", "status": "pending"}])

    def diff(self):
        return run(DIFFER, "--baseline", self.baseline, "--account-status", self.account_status,
                   "--identity-mirror", self.mirror, "--ima-snapshot", self.snapshot,
                   "--pending-ledger", self.pending, "--out-dir", self.out)

    def test_partition_hit_keys_reason_codes_and_single_direction(self):
        proc = self.diff()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        cands = read_jsonl(self.out / "weread_minus_ima_candidates.csv.jsonl")
        skips = read_jsonl(self.out / "weread_ima_skips.csv.jsonl")
        pend = read_jsonl(self.out / "weread_pending.csv.jsonl")
        ident = read_jsonl(self.out / "weread_identity_incomplete.csv.jsonl")
        self.assertEqual({r["review_id"] for r in cands}, {"r3"})
        self.assertEqual({r["review_id"] for r in skips}, {"r1", "r2", "r6"})
        self.assertEqual({r["review_id"] for r in pend}, {"r4", "r5"})
        self.assertEqual({r["review_id"] for r in ident}, {"r7"})
        skip_by = {r["review_id"]: r for r in skips}
        self.assertEqual(skip_by["r1"]["hit_key"], f"TRIPLE:{triple_key(1)}")
        self.assertEqual(skip_by["r2"]["hit_key"], f"TRIPLE:{triple_key(2)}")
        self.assertEqual(skip_by["r6"]["hit_key"], "OG_URL")
        for row in cands + skips + pend + ident:
            self.assertTrue(row["reason_code"], row["review_id"])
        for row in cands:
            self.assertIn("mp.weixin.qq.com/s?__biz=", row["og_url"])
            self.assertTrue(row["triple_key"])
            self.assertEqual(row["reason_code"], "CANDIDATE_MISSING_TRIPLE_OK")
        for row in pend:
            self.assertIn(row["review_id"], ("r4", "r5"))
            self.assertNotIn(row["review_id"], {c["review_id"] for c in cands})
        den = read_jsonl(self.out / "denominator_unavailable.csv.jsonl")
        self.assertEqual({r["review_id"] for r in den}, {"ACCOUNT:A2", "rD"})
        self.assertTrue(all(r["reason_code"].startswith("DENOMINATOR_") for r in den))
        # 反向 IMA−weread 不产生任何条目
        all_rids = {r["review_id"] for r in cands + skips + pend + ident + den}
        self.assertNotIn("rIMA_only", all_rids)
        report = json.loads((self.out / "diff_report.json").read_text(encoding="utf-8"))
        self.assertTrue(report["read_only"])
        self.assertFalse(report["write_control"])
        self.assertEqual(report["counts"]["candidate_og_url_coverage"], 1.0)
        self.assertEqual(report["counts"]["skips_with_hit_key"], 3)
        self.assertEqual(report["counts"]["rows_with_reason_code"], 7)
        self.assertEqual(report["counts"]["denominator_in_diff"], 0)
        self.assertTrue(report["invariants"]["partition_balanced"])
        self.assertTrue(report["invariants"]["skip_hit_keys_recomputed"])

    def test_denominator_and_incomplete_accounts_never_enter_diff(self):
        # 只保留 complete 账号；分母不可得账号 baseline 行被排除
        self.assertEqual(self.diff().returncode, 0)
        for name in ("weread_minus_ima_candidates.csv.jsonl", "weread_ima_skips.csv.jsonl",
                     "weread_pending.csv.jsonl", "weread_identity_incomplete.csv.jsonl"):
            self.assertNotIn("rD", {r["review_id"] for r in read_jsonl(self.out / name)})

    def test_same_inputs_rebuild_byte_identically(self):
        self.assertEqual(self.diff().returncode, 0)
        first = {p.name: p.read_bytes() for p in self.out.iterdir()}
        out2 = self.base / "diff2"
        proc = run(DIFFER, "--baseline", self.baseline, "--account-status", self.account_status,
                   "--identity-mirror", self.mirror, "--ima-snapshot", self.snapshot,
                   "--pending-ledger", self.pending, "--out-dir", out2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        second = {p.name: p.read_bytes() for p in out2.iterdir()}
        self.assertEqual(first, second)

    def test_cannot_overwrite_inputs(self):
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in (self.baseline, self.mirror, self.snapshot, self.state)}
        proc = run(DIFFER, "--baseline", self.baseline, "--account-status", self.account_status,
                   "--identity-mirror", self.mirror, "--ima-snapshot", self.snapshot,
                   "--state", self.state, "--candidates", self.mirror, "--out-dir", self.out)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("OUTPUT_OVERWRITES_INPUT", proc.stderr)
        for p, digest in before.items():
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), digest)


class TestFullChainConsumesMirrorSchema(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT, ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.weread = self.base / "weread"
        self.diff = self.base / "diff"
        self.fixture = self.base / "fixture.json"

    def tearDown(self):
        remove_tmp(self.tmp)

    def test_enumerate_then_mirror_then_diff(self):
        make_fixture(self.fixture,
                     [{"id": "A1", "name": "账号甲"}, {"id": "A2", "name": "账号乙"}],
                     {"A1": [{"rows": [{"aid": "r1", "title": "标题一", "url": ""},
                                       {"aid": "r2", "title": "标题二", "url": ""}], "group_count": 1},
                             {"rows": [], "group_count": 0}],
                      "A2": [{"err": "errcode_-2012"}]})
        self.assertEqual(run(ENUMERATOR, "--fixture", self.fixture, "--out-dir", self.weread).returncode, 0)
        resolutions = self.base / "og.jsonl"
        write_jsonl(resolutions, [
            {"review_id": "r1", "og_url": og_url(1), "status": "resolved"},
            {"review_id": "r2", "status": "pending", "error_type": "no_og"},
        ])
        snapshot = self.base / "ima.jsonl"
        write_jsonl(snapshot, [{"media_id": "mA", "url_info": {"url": "https://example.com/x"}}])
        state = self.base / "state.json"
        state.write_text(json.dumps({"imported": {}}), encoding="utf-8")
        mirror = self.base / "mirror.jsonl"
        mirror_report = self.base / "mirror_report.json"
        proc = run(MIRROR, "--weread-export", self.weread / "exports", "--ima-snapshot", snapshot,
                   "--state", state, "--og-resolutions", resolutions,
                   "--out", mirror, "--report", mirror_report)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(read_jsonl(mirror)), 2)
        proc = run(DIFFER, "--baseline", self.weread / "weread_baseline.jsonl",
                   "--account-status", self.weread / "account_status.json",
                   "--identity-mirror", mirror, "--ima-snapshot", snapshot,
                   "--pending-ledger", resolutions, "--out-dir", self.diff)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        cands = read_jsonl(self.diff / "weread_minus_ima_candidates.csv.jsonl")
        pend = read_jsonl(self.diff / "weread_pending.csv.jsonl")
        self.assertEqual([r["review_id"] for r in cands], ["r1"])
        self.assertEqual([r["review_id"] for r in pend], ["r2"])
        self.assertEqual(cands[0]["og_url"], og_url(1))
        report = json.loads((self.diff / "diff_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["counts"]["candidate_og_url_coverage"], 1.0)
        self.assertEqual(report["counts"]["denominator_unavailable_accounts"], 1)


if __name__ == "__main__":
    unittest.main()
