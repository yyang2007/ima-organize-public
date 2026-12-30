#!/usr/bin/env python3
"""seed_weread_db_articles 离线测试：种子化 db 行、幂等、备份、只增不删。"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
import seed_weread_db_articles as seed  # noqa: E402

MID = "MP_WXS_3002301673"
NAME = "AI Engineer"


def make_db(path, rows=()):
    con = sqlite3.connect(str(path))
    con.execute(
        "create table articles (id VARCHAR(255) NOT NULL primary key, mp_id VARCHAR(255), "
        "title VARCHAR(1000), pic_url VARCHAR(500), url VARCHAR(500), description TEXT, "
        "extinfo TEXT, status INTEGER, publish_time INTEGER, create_time INTEGER, "
        "publish_type INTEGER, publish_src INTEGER, publish_status TEXT, art_type INTEGER, "
        "show_type INTEGER, publish_info TEXT, original_check_type INTEGER, in_profile INTEGER, "
        "pre_publish_status INTEGER, service_type INTEGER, item_show_type INTEGER, "
        "copyright_stat INTEGER, has_red_packet_cover INTEGER, created_at DATETIME, "
        "updated_at BIGINT, updated_at_millis BIGINT, is_export INTEGER, is_read INTEGER, "
        "is_favorite INTEGER, fix_fail_count INTEGER, has_content INTEGER, "
        "fetch_started_at BIGINT, content TEXT, content_html TEXT)")
    for r in rows:
        con.execute("insert into articles (id, mp_id, title, url, status, has_content) "
                    "values (?,?,?,?,?,?)", r)
    con.commit()
    con.close()


def write_articles(path, articles, mp_id=MID):
    path.write_text(json.dumps({"mp_id": mp_id, "mp_name": NAME, "articles": articles},
                               ensure_ascii=False) + "\n", encoding="utf-8")


def read_rows(db):
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(
            "select id, mp_id, title, url, status, has_content, publish_time "
            "from articles order by publish_time desc")]
    finally:
        con.close()


class SeedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "db.db"
        self.articles = self.dir / "articles.jsonl"
        make_db(self.db)
        write_articles(self.articles, [
            {"aid": f"{MID}_WR001", "title": "T1", "link": "https://mp.weixin.qq.com/s/a1"},
            {"aid": f"{MID}_WR002", "title": "T2", "link": "https://mp.weixin.qq.com/s/a2"},
            {"aid": f"{MID}_WR002", "title": "T2 dup", "link": "https://mp.weixin.qq.com/s/a2"},
        ])

    def tearDown(self):
        self.tmp.cleanup()

    def test_dry_run_does_not_modify_db(self):
        res = seed.seed_db(self.db, self.articles, [MID], apply=False, now=1000.0)
        self.assertEqual(res["inserted_total"], 0)
        self.assertEqual(res["accounts"][0]["to_insert"], 2)
        self.assertEqual(res["accounts"][0]["in_file"], 2)
        self.assertEqual(read_rows(self.db), [])

    def test_apply_inserts_rows_idempotent_and_backup(self):
        backup = self.dir / "backup.db"
        res = seed.seed_db(self.db, self.articles, [MID], apply=True, backup=backup, now=1000.0)
        self.assertEqual(res["inserted_total"], 2)
        self.assertTrue(backup.is_file())
        rows = read_rows(self.db)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["id"], "3002301673-MP_WXS_3002301673_WR001")
        self.assertEqual(rows[0]["mp_id"], MID)
        self.assertEqual(rows[0]["title"], "T1")
        self.assertEqual(rows[0]["url"], "https://mp.weixin.qq.com/s/a1")
        self.assertEqual(rows[0]["status"], 5)
        self.assertEqual(rows[0]["has_content"], 0)
        # 清单顺序 newest-first 由占位 publish_time desc 保留
        self.assertGreater(rows[0]["publish_time"], rows[1]["publish_time"])
        # 二次执行幂等：不新增、不备份覆盖
        res2 = seed.seed_db(self.db, self.articles, [MID], apply=True, backup=backup, now=1000.0)
        self.assertEqual(res2["inserted_total"], 0)
        self.assertEqual(res2["accounts"][0]["skipped_existing_id"], 2)
        self.assertEqual(len(read_rows(self.db)), 2)

    def test_skips_existing_title_even_with_other_id(self):
        self.db.unlink()
        make_db(self.db, rows=[("other-id", MID, "T1", "", 1, 1)])
        res = seed.seed_db(self.db, self.articles, [MID], apply=True, now=1000.0)
        self.assertEqual(res["inserted_total"], 1)
        self.assertEqual(res["accounts"][0]["skipped_existing_title"], 1)
        titles = [r["title"] for r in read_rows(self.db)]
        self.assertEqual(titles.count("T1"), 1)

    def test_missing_account_reported_not_inserted(self):
        res = seed.seed_db(self.db, self.articles, [MID, "MP_WXS_NOPE"], apply=False, now=1.0)
        self.assertEqual(res["missing_in_file"], ["MP_WXS_NOPE"])
        self.assertEqual(len(res["accounts"]), 1)


if __name__ == "__main__":
    unittest.main()
