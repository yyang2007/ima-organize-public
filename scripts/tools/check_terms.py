#!/usr/bin/env python3
"""核心规范文档术语守卫：GLOSSARY 的 Avoid 叫法不得出现在现行文档。

只读扫描 config/terminology_rules.json 的 scope；行内代码（反引号）按 GLOSSARY
「代码名与历史名保留」跳过，历史说明行按 skip_line_contains 跳过。
退出码：0=通过；1=发现违规；2=配置或输入错误。
"""
import argparse
import fnmatch
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO_ROOT / "config" / "terminology_rules.json"
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


def load_rules(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    scope = data.get("scope")
    rules = data.get("rules")
    if not isinstance(scope, list) or not scope:
        raise ValueError(f"scope must be a non-empty array: {path}")
    if not isinstance(rules, list) or not rules:
        raise ValueError(f"rules must be a non-empty array: {path}")
    for rule in rules:
        if not isinstance(rule, dict) or not rule.get("phrase") or not rule.get("replace"):
            raise ValueError(f"each rule needs phrase and replace: {path}")
    skip = data.get("skip_line_contains", [])
    if not isinstance(skip, list):
        raise ValueError(f"skip_line_contains must be an array: {path}")
    return scope, rules, skip


def scope_files(root, scope):
    seen = []
    for pattern in scope:
        matches = sorted((root).glob(pattern)) if any(ch in pattern for ch in "*?[") \
            else [root / pattern]
        for path in matches:
            if path.is_file() and path not in seen:
                seen.append(path)
    return seen


def scan_text(text, rules, skip_markers):
    findings = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if any(marker in line for marker in skip_markers):
            continue
        prose = INLINE_CODE_RE.sub("", line)
        for rule in rules:
            phrase = rule["phrase"]
            if phrase in prose:
                findings.append((lineno, phrase, rule["replace"]))
    return findings


def scan_repo(root, config_path=DEFAULT_CONFIG):
    scope, rules, skip_markers = load_rules(config_path)
    root = Path(root)
    files = scope_files(root, scope)
    findings = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            findings.append((rel, 0, f"READ_ERROR: {exc}", ""))
            continue
        for lineno, phrase, replace in scan_text(text, rules, skip_markers):
            findings.append((rel, lineno, phrase, replace))
    return files, findings


def format_findings(findings):
    lines = []
    for rel, lineno, phrase, replace in findings:
        if lineno == 0:
            lines.append(f"TERMS_FAIL\t{rel}:{phrase}")
        else:
            lines.append(f"TERMS_FAIL\t{rel}:{lineno}\t「{phrase}」改用「{replace}」")
    return lines


def main():
    ap = argparse.ArgumentParser(description="检查核心规范文档是否使用 GLOSSARY 禁用叫法")
    ap.add_argument("--root", default=str(REPO_ROOT))
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    a = ap.parse_args()
    try:
        files, findings = scan_repo(Path(a.root), Path(a.config))
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"TERMS_CONFIG_ERROR: {exc}")
        return 2
    for line in format_findings(findings):
        print(line)
    status = "PASS" if not findings else "FAIL"
    print(f"TERMS: {status} files={len(files)} FAIL={len(findings)}")
    return 0 if not findings else 1


if __name__ == "__main__":
    sys.exit(main())
