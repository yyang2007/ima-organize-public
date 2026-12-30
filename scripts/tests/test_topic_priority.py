#!/usr/bin/env python3
"""spec28 #30 专题词优先于通用词：规则路由外部行为测试。

只验证 rule_router.route 的对外契约（返回全名 target / (target, 命中词)）：
  1. priority 高的规则优先于数组靠前的通用规则（专题优先于通用词）；
  2. exclude_keywords 命中时跳过该规则（Orca 动物义不被专题截获）；
  3. 同 priority 仍保持「数组顺序首中」（不破坏 v6 的 60 条基线）。
运行：python -m unittest scripts.tests.test_topic_priority -v
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import rule_router as rr  # noqa: E402
import rules_spec28_topics as rst  # noqa: E402
from _spec28_testutil import run  # noqa: E402

FIX_GOLD = ROOT / "fixtures" / "public" / "data" / "gold"
CAND = FIX_GOLD / "spec28_topic_rules_candidate.json"
V6_RULES = FIX_GOLD / "candidate_rules_v6.json"


class TestPriority(unittest.TestCase):
    """priority 让专题规则不再被数组位置更靠前的通用词截获。"""

    def test_higher_priority_wins_over_earlier_generic_rule(self):
        cfg = {
            "rules": [
                {"target": "① AI编程与开发工具||①.1 AI编程助手与Agent",
                 "keywords": ["agent"]},
                {"target": "① AI编程与开发工具||①.4 提示词工程与方法论",
                 "keywords": ["土豆姐"], "priority": 10},
            ],
            "default_target": "⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感",
        }
        got = rr.route("土豆姐教你调教 agent 的 4 个步骤", cfg)
        self.assertEqual(got, "① AI编程与开发工具||①.4 提示词工程与方法论",
                         f"专题规则应优先于数组靠前的通用规则, got={got!r}")

    def test_high_priority_can_be_appended_and_still_win(self):
        cfg = {
            "rules": [
                {"target": "① AI编程与开发工具||①.2 MCP与开发工具链",
                 "keywords": ["mcp"]},
                {"target": "① AI编程与开发工具||①.1.1 工具实测与开源项目",
                 "keywords": ["orca"], "priority": 10},
            ],
            "default_target": "⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感",
        }
        got = rr.route("用 Orca 管理 MCP 工具链", cfg)
        self.assertEqual(got, "① AI编程与开发工具||①.1.1 工具实测与开源项目",
                         f"priority=10 的 Orca 规则应压过 mcp 通用词, got={got!r}")

    def test_same_priority_keeps_array_order_first_match(self):
        cfg = {
            "rules": [
                {"target": "FIRST||1", "keywords": ["共享词"], "priority": 5},
                {"target": "SECOND||2", "keywords": ["共享词", "更具体"], "priority": 5},
            ],
            "default_target": "D||E",
        }
        self.assertEqual(rr.route("共享词 更具体", cfg), "FIRST||1",
                         "同 priority 必须保持数组顺序首中")


class TestExclude(unittest.TestCase):
    """exclude_keywords 命中即跳过该规则，动物义的 orca 不落专题。"""

    def test_exclude_word_skips_topic_rule(self):
        cfg = {
            "rules": [
                {"target": "① AI编程与开发工具||①.1.1 工具实测与开源项目",
                 "keywords": ["orca"], "priority": 10,
                 "exclude_keywords": ["虎鲸", "格陵兰鲨", "鲨"]},
            ],
            "default_target": "⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感",
        }
        got = rr.route("虎鲸 Orca 的海洋生活", cfg)
        self.assertEqual(got, "⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感",
                         f"命中排除词应跳过专题规则, got={got!r}")

    def test_without_exclude_word_topic_rule_still_fires(self):
        cfg = {
            "rules": [
                {"target": "① AI编程与开发工具||①.1.1 工具实测与开源项目",
                 "keywords": ["orca"], "priority": 10,
                 "exclude_keywords": ["虎鲸", "格陵兰鲨", "鲨"]},
            ],
            "default_target": "⑥ 个人笔记与思维方法||⑥.4.6 杂谈与随感",
        }
        got = rr.route("Orca 实测：5 个免费 AI 同时改一个项目", cfg, with_kw=True)
        self.assertEqual(got, ("① AI编程与开发工具||①.1.1 工具实测与开源项目", "orca"),
                         f"未命中排除词时专题规则应命中并返回命中词, got={got!r}")


class TestCandidateRules(unittest.TestCase):
    """候选规则文件（data/gold/spec28_topic_rules_candidate.json）的外部行为。"""

    @classmethod
    def setUpClass(cls):
        cls.cfg = rr.load_rules(CAND)

    def test_shape_and_topic_priority(self):
        rules = self.cfg["rules"]
        # 条数不手写快照：权威源 = data/gold/candidate_rules_v6.json（既有规则）
        # + rules_spec28_topics.TOPIC_RULES（生成器前置的专题规则）。
        v6_count = len(rr.load_rules(V6_RULES)["rules"])
        self.assertEqual(len(rules), v6_count + len(rst.TOPIC_RULES),
                         "候选规则条数应 = v6 既有条数 + 生成器专题规则条数")
        self.assertEqual(rules[0].get("priority"), 10)
        self.assertEqual(rules[1].get("priority"), 10)
        self.assertEqual(rules[0]["target"], "① AI编程与开发工具||①.1.1 工具实测与开源项目")
        self.assertEqual(rules[1]["target"], "① AI编程与开发工具||①.4 提示词工程与方法论")
        # 动物义排除仍有效：非专题规则里不得再有裸 orca（否则绕过 exclude）
        residual = [r["target"] for r in rules[2:]
                    if "orca" in [k.lower() for k in r.get("keywords", [])]]
        self.assertEqual(residual, [], f"裸 orca 残留会绕过排除词: {residual}")

    def test_potato_alias_titles_route_to_level1_ai(self):
        for title in [
            "7 个神级 Grok Bot 副业焚诀，带你做成人生第一笔生意",
            "PStack 更新 0.15.49：/statechart 可检查 Lean 4 证明了",
            "poteto 姐分享了 2 套工程治理的焚决",
            "【翻译】lauren：用 Grok Bot 自动化任何事，先想清楚目标和过程",
            "土豆姐教你调教 agent 的 4 个步骤",  # 应压过通用 agent 词
        ]:
            got = rr.route(title, self.cfg)
            self.assertTrue(got.startswith("① "), f"{title!r} 应落一级 ①, got={got!r}")
            self.assertEqual(got, "① AI编程与开发工具||①.4 提示词工程与方法论",
                             f"土豆姐专题目标不符: {title!r} -> {got!r}")

    def test_orca_titles_route_to_topic_over_generic(self):
        for title in [
            "Orca 实测：5 个免费 AI 同时改一个项目",
            "用 Orca 管理 MCP 工具链",  # 应压过通用 mcp 词
            "豆包 ACP 客户端上手",
        ]:
            got = rr.route(title, self.cfg)
            self.assertEqual(got, "① AI编程与开发工具||①.1.1 工具实测与开源项目",
                             f"Orca 专题目标不符: {title!r} -> {got!r}")

    def test_orca_animal_sense_excluded_from_topic(self):
        default = self.cfg["default_target"]
        for title in [
            "虎鲸 Orca 的海洋生活",
            "格陵兰鲨 Orca 研究笔记",
            "Shark Whale 与 Orca 的对比",
            "小头睡鲨 orca",
            "greenland orca 观察",
        ]:
            got = rr.route(title, self.cfg)
            self.assertEqual(got, default,
                             f"动物义 orca 不得进入专题: {title!r} -> {got!r}")

    def test_route_cases_parity_with_candidate(self):
        for title, expect in rr.ROUTE_CASES:
            self.assertEqual(rr.route(title, self.cfg), expect,
                             f"ROUTE_CASES 回归: {title!r}")


class TestGeneratorReproducible(unittest.TestCase):
    """候选规则可由生成器确定性重生成（同输入字节一致，便于复算 rules_sha）。"""

    def test_generator_reproduces_committed_candidate(self):
        import tempfile
        gen = ROOT / "scripts" / "tools" / "rules_spec28_topics.py"
        with tempfile.TemporaryDirectory() as td:
            outp = Path(td) / "cand.json"
            proc = run(gen, "--root", ROOT, "--src", V6_RULES, "--out", outp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(outp.read_bytes(), CAND.read_bytes(),
                             "生成器输出应与提交的候选规则字节一致")


if __name__ == "__main__":
    unittest.main()
