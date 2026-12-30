#!/usr/bin/env python3
"""用户有意清理的排除清单（只读共享模块）。

用途：D0（微信读书基线）里有、但用户明确从 IMA 清理掉的文章，对账仍按事实
保留在 D0-only 中，补缺写入阶段按本清单跳过，避免重新补回 IMA。

清单格式（CSV，utf-8-sig）：
    biz,mid,idx,sn,title,reason,confirmed_at,confirmed_by
主键为四元组 biz|mid|idx|sn；仅当候选 URL 缺 sn 时回退按三元组匹配。
若清单显式传入但文件不存在，或出现缺字段的行，一律 fail-closed。
"""
import csv
import html
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_identity_mirror as mirror  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXCLUSIONS = REPO_ROOT / "config" / "intentional_exclusions.csv"
REQUIRED_FIELDS = ("biz", "mid", "idx", "sn")


def url_identity_keys(url):
    """从 og:url 解析 (quad, triple)；不合法或缺 sn 时对应项为空串。"""
    canon = mirror.canonical_url(html.unescape(str(url or "")))
    if not canon:
        return "", ""
    biz, mid, idx, _reason = mirror.parse_triple(canon)
    if not (biz and mid and idx):
        return "", ""
    triple = f"{biz}|{mid}|{idx}"
    p = urlsplit(canon)
    query = dict(parse_qsl(p.query, keep_blank_values=True))
    sn = str(query.get("sn") or "").strip()
    quad = f"{triple}|{sn}" if sn else ""
    return quad, triple


class ExclusionSet:
    def __init__(self, path="", rows=None):
        self.path = str(path or "")
        self.rows = list(rows or [])
        self.quads = {f"{r['biz']}|{r['mid']}|{r['idx']}|{r['sn']}" for r in self.rows}
        self.triples = {f"{r['biz']}|{r['mid']}|{r['idx']}" for r in self.rows}
        self.review_ids = {str(r.get("review_id") or "").strip() for r in self.rows
                           if str(r.get("review_id") or "").strip()}

    def __len__(self):
        return len(self.rows)

    def match(self, row):
        """返回 (是否命中, 命中的键)。按 quad → triple(仅缺 sn) → review_id 顺序。"""
        if not isinstance(row, dict):
            return False, ""
        quad, triple = url_identity_keys(row.get("og_url") or row.get("url") or "")
        if not quad and not triple and row.get("quad"):
            quad = str(row["quad"]).strip()
        if quad and quad in self.quads:
            return True, quad
        rid = str(row.get("review_id") or "").strip()
        if rid and rid in self.review_ids:
            return True, f"review:{rid}"
        if quad == "" and triple and triple in self.triples:
            return True, triple
        return False, ""


def load_exclusions(path=None, required=False):
    """加载排除清单。path=None 用默认清单；默认清单缺失时返回空集合。"""
    p = Path(path) if path else DEFAULT_EXCLUSIONS
    if not p.is_file():
        if required or path:
            raise ValueError(f"EXCLUDE_LIST_MISSING:{p}")
        return ExclusionSet()
    rows = []
    last_err = None
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            with p.open(encoding=enc, newline="") as fh:
                reader = csv.DictReader(fh)
                if not reader.fieldnames or not all(
                        f in reader.fieldnames for f in REQUIRED_FIELDS):
                    raise ValueError(f"EXCLUDE_LIST_INVALID_HEADER:{p.name}")
                for i, r in enumerate(reader, 2):
                    if not all(str(r.get(f) or "").strip() for f in REQUIRED_FIELDS):
                        raise ValueError(f"EXCLUDE_LIST_INVALID_ROW:{p.name}:{i}")
                    rows.append(r)
            return ExclusionSet(str(p), rows)
        except UnicodeDecodeError as exc:
            last_err = exc
            continue
    raise ValueError(f"EXCLUDE_LIST_UNREADABLE:{p}:{last_err}")


def self_test():
    from tempfile import TemporaryDirectory
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}")

    ex = load_exclusions(required=False)
    check("默认清单存在且非空", len(ex) > 0)
    u = "https://mp.weixin.qq.com/s?__biz=Biz%3D%3D&mid=123&idx=1&sn=abc&chksm=x"
    quad, triple = url_identity_keys(u)
    check("quad/triple 解析", quad == "Biz==|123|1|abc" and triple == "Biz==|123|1")

    with TemporaryDirectory() as tmp:
        p = Path(tmp) / "ex.csv"
        p.write_text("biz,mid,idx,sn,title\nBiz==,123,1,abc,甲\n", encoding="utf-8")
        s = load_exclusions(p)
        check("四元组精确命中", s.match({"og_url": u}) == (True, "Biz==|123|1|abc"))
        check("同三元组不同 sn 不命中",
              s.match({"og_url": u.replace("sn=abc", "sn=xyz")}) == (False, ""))
        check("缺 sn 回退三元组命中",
              s.match({"og_url": u.replace("&sn=abc", "")}) == (True, "Biz==|123|1"))
        bad = Path(tmp) / "bad.csv"
        bad.write_text("biz,mid,idx\nBiz==,123,1\n", encoding="utf-8")
        try:
            load_exclusions(bad)
            check("缺字段 fail-closed", False)
        except ValueError as exc:
            check("缺字段 fail-closed", "EXCLUDE_LIST_INVALID_HEADER" in str(exc))
        try:
            load_exclusions(Path(tmp) / "missing.csv")
            check("显式缺失 fail-closed", False)
        except ValueError as exc:
            check("显式缺失 fail-closed", "EXCLUDE_LIST_MISSING" in str(exc))
    bad = [n for n, ok in checks if not ok]
    print(f"SELFTEST {'PASS' if not bad else 'FAIL'} ({len(checks)} checks)")
    return 0 if not bad else 1


if __name__ == "__main__":
    import sys
    sys.exit(self_test())
