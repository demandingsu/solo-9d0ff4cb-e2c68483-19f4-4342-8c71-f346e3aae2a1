"""「须撤下」提示局部刷新与提示实例（episode）语义的端到端测试。

覆盖交付要求中的关键场景：
- 更正入账后生成带唯一 id 的撤下提示，轮询接口只查撤下状态、按 rev 增量；
- 点「已撤下」确认的是页面上那一次提示（alert id）；
- 两端交错确认同一条/不同提示：成功、幂等重复；
- 同一桶旧提示清空后再次被标记，迟到的旧确认被退回（409 stale）并带回新提示；
- 断线客户端持旧 rev，恢复后轮询拿到当前待撤下清单；
- 旧版 /buckets/<id>/clear_pull 与升级前 must_pull 数据的兼容。
"""

import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

_TMP = tempfile.mkdtemp(prefix="printshop-pulls-test-")
PULL_DB = os.path.join(_TMP, "pulls.db")
os.environ["DB_PATH"] = PULL_DB

import app as app_module  # noqa: E402

# test_app 可能先导入共享的 app 模块并把 DB_PATH 指向它自己的临时库；
# 这里把模块全局路径切到本测试专用库，setUp 每个用例再重建。
app_module.DB_PATH = PULL_DB

JSON_HEADERS = {"Accept": "application/json", "X-Requested-With": "pull-js"}


class PullAlertTest(unittest.TestCase):
    def setUp(self):
        app_module.DB_PATH = PULL_DB
        if os.path.exists(PULL_DB):
            os.remove(PULL_DB)
        app_module.init_db()
        self.client = app_module.app.test_client()

    # ----------------------------- 辅助 -----------------------------

    def post_form(self, path, data):
        r = self.client.post(path, data=data, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def seed_flagged(self):
        """配方 白70/蓝20/黄10；A 加 700/200/100；A→B 100、A→C 850；
        把第 2 步蓝 200→150：三桶由合格变不合格，产生 3 条开放提示。"""
        page = self.post_form("/recipe", {"color": ["白", "蓝", "黄"],
                                           "percent": ["70", "20", "10"],
                                           "tol": "0.5"})
        self.assertIn("配方已保存", page)
        self.post_form("/buckets", {"name": "A桶", "capacity": "1000"})
        self.post_form("/buckets", {"name": "B桶", "capacity": "500"})
        self.post_form("/buckets", {"name": "C桶", "capacity": "2000"})
        self.post_form("/ops/add", {"bucket_id": "1", "color": "白", "grams": "700"})
        self.post_form("/ops/add", {"bucket_id": "1", "color": "蓝", "grams": "200"})
        self.post_form("/ops/add", {"bucket_id": "1", "color": "黄", "grams": "100"})
        self.post_form("/ops/transfer", {"src_id": "1", "dst_id": "2", "grams": "100"})
        self.post_form("/ops/transfer", {"src_id": "1", "dst_id": "3", "grams": "850"})
        page = self.post_form("/ops/2/correct", {"grams": "150"})
        self.assertIn("核对通过", page)
        self.assertIn("须撤下", page)
        return self.api_pulls()

    def api_pulls(self, client=None, rev=None):
        c = client or self.client
        path = "/api/pulls" if rev is None else f"/api/pulls?rev={rev}"
        r = c.get(path)
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def db_rows(self, sql, args=()):
        conn = sqlite3.connect(PULL_DB)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def confirm_json(self, client, alert_id):
        return client.post(f"/pull-alerts/{alert_id}/confirm", headers=JSON_HEADERS)

    def requalify_and_reflag(self):
        """蓝 150→200（全部恢复合格，自动关闭 B/C 提示），再 200→150（重新标记）。"""
        page = self.post_form("/ops/2/correct", {"grams": "200"})
        self.assertIn("没有桶由合格变为不合格", page)
        page = self.post_form("/ops/2/correct", {"grams": "150"})
        self.assertIn("核对通过", page)

    # ----------------------------- 页面引导 -----------------------------

    def test_index_bootstraps_pull_panel_and_alert_forms(self):
        state = self.seed_flagged()
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="pull-panel"', html)
        self.assertIn('id="pull-bootstrap"', html)
        self.assertIn('/static/pull.js', html)
        self.assertIn('id="pull-list"', html)
        # 顶部清单 3 个表单 + 桶表行内 3 个表单，都按提示实例 id 提交
        self.assertEqual(html.count("data-pull-confirm"), 6)
        self.assertIn(f'action="/pull-alerts/{state["alerts"][0]["id"]}/confirm"', html)
        m = re.search(r'<script type="application/json" id="pull-bootstrap">'
                      r'(.*?)</script>', html, re.S)
        self.assertIsNotNone(m)
        boot = json.loads(m.group(1))
        self.assertEqual(boot["rev"], state["rev"])
        self.assertEqual([a["bucket_id"] for a in boot["alerts"]], [1, 2, 3])
        # 行内红色标记仍是 class="pull"（旧自测计数与无 JS 样式依赖）
        self.assertEqual(html.count('class="pull"'), 3)

    def test_empty_state_panel(self):
        self.post_form("/recipe", {"color": ["白"], "percent": ["100"], "tol": "0.5"})
        self.post_form("/buckets", {"name": "A桶", "capacity": "1000"})
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("当前没有待撤下的桶。", html)
        boot = json.loads(re.search(
            r'id="pull-bootstrap">(.*?)</script>', html, re.S).group(1))
        self.assertEqual(boot["alerts"], [])

    # ----------------------------- 轮询契约 -----------------------------

    def test_poll_rev_unchanged_sends_no_list(self):
        state = self.seed_flagged()
        same = self.api_pulls(rev=state["rev"])
        self.assertTrue(same["unchanged"])
        self.assertEqual(same["rev"], state["rev"])
        self.assertNotIn("alerts", same)
        # 旧 rev / 非法 rev → 全量清单（断线恢复路径）
        stale = self.api_pulls(rev=1)
        self.assertIn("alerts", stale)
        self.assertEqual(len(stale["alerts"]), 3)
        bad = self.client.get("/api/pulls?rev=notanint").get_json()
        self.assertEqual(len(bad["alerts"]), 3)

    def test_poll_does_not_recompute_ledger_but_reads_alerts(self):
        # 接口只依赖 pull_alerts：直接把提示全部确认后，清单立即为空，
        # 即使称量流水本身仍是不合格状态（轮询不重算推演）。
        state = self.seed_flagged()
        for a in state["alerts"]:
            r = self.confirm_json(self.client, a["id"])
            self.assertEqual(r.status_code, 200)
        polled = self.api_pulls()
        self.assertEqual(polled["alerts"], [])
        flags = self.db_rows("SELECT id, must_pull FROM buckets ORDER BY id")
        self.assertTrue(all(r["must_pull"] == 0 for r in flags))

    # ----------------------------- 确认语义 -----------------------------

    def test_confirm_current_alert_success(self):
        state = self.seed_flagged()
        aid = state["alerts"][0]["id"]  # A桶
        r = self.confirm_json(self.client, aid)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["duplicate"])
        self.assertEqual([a["bucket_id"] for a in data["alerts"]], [2, 3])
        row = self.db_rows("SELECT status, closed_at FROM pull_alerts WHERE id=?",
                           (aid,))[0]
        self.assertEqual(row["status"], "confirmed")
        self.assertIsNotNone(row["closed_at"])
        bucket = self.db_rows("SELECT must_pull FROM buckets WHERE id=1")[0]
        self.assertEqual(bucket["must_pull"], 0)
        # rev 已推进，旧 rev 轮询会拿到全量
        old = self.api_pulls(rev=state["rev"])
        self.assertNotIn("unchanged", old)

    def test_duplicate_confirm_same_alert_is_idempotent(self):
        state = self.seed_flagged()
        aid = state["alerts"][1]["id"]  # B桶
        r1 = self.confirm_json(self.client, aid)
        self.assertEqual(r1.status_code, 200)
        r2 = self.confirm_json(self.client, aid)  # 另一端点交错重复点击
        self.assertEqual(r2.status_code, 200)
        data = r2.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["duplicate"])
        self.assertEqual([a["bucket_id"] for a in data["alerts"]], [1, 3])

    def test_two_clients_interleaved_confirm(self):
        state = self.seed_flagged()
        c1 = app_module.app.test_client()
        c2 = app_module.app.test_client()
        s1 = c1.get("/api/pulls").get_json()
        s2 = c2.get("/api/pulls").get_json()
        self.assertEqual(s1["rev"], s2["rev"])
        a_a, a_b, a_c = [a["id"] for a in s1["alerts"]]

        # 端1 确认 A；端2 拿着同一份旧清单交错确认同一条 A → 幂等
        self.assertEqual(self.confirm_json(c1, a_a).status_code, 200)
        r = self.confirm_json(c2, a_a)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["duplicate"])

        # 端2 再确认它清单里仍开放的 B → 成功
        r = self.confirm_json(c2, a_b)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["duplicate"])

        # 端1 用断线前的 rev 轮询 → 拿到当前全量，只剩 C
        d = c1.get(f"/api/pulls?rev={s1['rev']}").get_json()
        self.assertNotIn("unchanged", d)
        self.assertEqual([a["id"] for a in d["alerts"]], [a_c])

        # 端1 确认 C；端2 重复确认 B → 幂等；最终清单为空
        self.assertEqual(self.confirm_json(c1, a_c).status_code, 200)
        r = self.confirm_json(c2, a_b)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["duplicate"])
        self.assertEqual(c1.get("/api/pulls").get_json()["alerts"], [])

    def test_late_old_confirmation_after_reflag_is_returned_with_new_notice(self):
        state = self.seed_flagged()
        old_a = state["alerts"][0]  # A桶 #1
        # 旧提示先被确认（清掉旧提示）
        r = self.confirm_json(self.client, old_a["id"])
        self.assertEqual(r.status_code, 200)
        # 同桶再次被标记（经过恢复→重新不合格），产生新提示
        self.requalify_and_reflag()
        current = self.api_pulls()
        new_a = next(a for a in current["alerts"] if a["bucket_id"] == 1)
        self.assertGreater(new_a["id"], old_a["id"])
        self.assertEqual([a["bucket_id"] for a in current["alerts"]], [1, 2, 3])

        # 迟到的旧确认（来自仍显示旧提示的页面/重试）
        r = self.confirm_json(self.client, old_a["id"])
        self.assertEqual(r.status_code, 409)
        data = r.get_json()
        self.assertTrue(data["ok"] is False)
        self.assertTrue(data["stale"])
        self.assertEqual(data["error"], "superseded")
        self.assertEqual(data["current_alert"]["id"], new_a["id"])
        # 退回响应同时带回最新清单，前端据此显示新提示
        self.assertEqual([a["id"] for a in data["alerts"]],
                         [new_a["id"]] + [a["id"] for a in current["alerts"]
                                          if a["bucket_id"] != 1])

        # 旧提示状态不变（仍是 confirmed），新提示仍开放、桶仍须撤下
        rows = {r["id"]: r for r in self.db_rows("SELECT * FROM pull_alerts")}
        self.assertEqual(rows[old_a["id"]]["status"], "confirmed")
        self.assertEqual(rows[new_a["id"]]["status"], "open")
        self.assertEqual(self.db_rows("SELECT must_pull FROM buckets WHERE id=1")[0]
                         ["must_pull"], 1)

        # 按新提示确认 → 成功
        r = self.confirm_json(self.client, new_a["id"])
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual([a["bucket_id"] for a in self.api_pulls()["alerts"]], [2, 3])

    def test_form_post_confirm_uses_prg_and_flash(self):
        state = self.seed_flagged()
        aid = state["alerts"][0]["id"]
        r = self.client.post(f"/pull-alerts/{aid}/confirm", data={})
        self.assertEqual(r.status_code, 302)
        self.assertIn("/", r.headers["Location"])
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("已确认「A桶」", html)
        self.assertNotIn(f'data-alert-id="{aid}"', html)

    def test_confirm_unknown_alert(self):
        r = self.confirm_json(self.client, 9999)
        self.assertEqual(r.status_code, 404)
        self.assertFalse(r.get_json()["ok"])
        r2 = self.client.post("/pull-alerts/9999/confirm", data={})
        self.assertEqual(r2.status_code, 302)  # 无 JS 表单路径照旧重定向

    def test_legacy_clear_pull_closes_current_episode(self):
        state = self.seed_flagged()
        a1 = state["alerts"][0]
        page = self.post_form("/buckets/1/clear_pull", {})
        self.assertIn("已取消撤下标记", page)
        remaining = self.api_pulls()["alerts"]
        self.assertEqual([a["bucket_id"] for a in remaining], [2, 3])
        status = self.db_rows("SELECT status FROM pull_alerts WHERE id=?",
                              (a1["id"],))[0]["status"]
        self.assertEqual(status, "confirmed")

    # ----------------------------- 断线恢复 -----------------------------

    def test_recovery_after_offline_period_shows_current_pending(self):
        state = self.seed_flagged()
        # 客户端断线前拿到的清单与 rev
        stale_rev = state["rev"]
        # 断线期间另一端确认了 A、B
        other = app_module.app.test_client()
        for a in state["alerts"][:2]:
            self.assertEqual(self.confirm_json(other, a["id"]).status_code, 200)
        # 恢复：旧 rev 轮询 → 全量当前清单（只有 C 待撤下）
        d = self.api_pulls(rev=stale_rev)
        self.assertNotIn("unchanged", d)
        self.assertEqual([a["bucket_id"] for a in d["alerts"]], [3])
        # 追上后再轮询 → unchanged，不重发
        self.assertTrue(self.api_pulls(rev=d["rev"])["unchanged"])

    # ----------------------------- 升级兼容 -----------------------------

    def test_init_backfills_orphan_must_pull_flag(self):
        old_db = os.path.join(_TMP, "upgrade.db")
        if os.path.exists(old_db):
            os.remove(old_db)
        conn = sqlite3.connect(old_db)
        conn.executescript(
            """
            CREATE TABLE buckets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL, capacity REAL NOT NULL,
                must_pull INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE recipe (color TEXT PRIMARY KEY, percent REAL NOT NULL);
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE ops (
                id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL,
                bucket_id INTEGER, color TEXT, src_id INTEGER, dst_id INTEGER,
                grams REAL NOT NULL);
            INSERT INTO buckets (name, capacity, must_pull) VALUES ('老桶', 100, 1);
            """)
        conn.commit()
        conn.close()

        app_module.DB_PATH = old_db
        app_module.init_db()  # 建 pull_alerts 并补建开放提示
        rows = self.db_rows  # 注意：db_rows 用的是 PULL_DB，这里直接查 old_db
        conn = sqlite3.connect(old_db)
        try:
            alerts = conn.execute(
                "SELECT bucket_id, status, reason FROM pull_alerts").fetchall()
            self.assertEqual(alerts, [(1, "open", "升级前已标记的撤下提示")])
        finally:
            conn.close()

        # API 与页面在升级库上也能显示该待撤下桶
        client = app_module.app.test_client()
        d = client.get("/api/pulls").get_json()
        self.assertEqual([(a["bucket_id"], a["bucket_name"]) for a in d["alerts"]],
                         [(1, "老桶")])
        html = client.get("/").get_data(as_text=True)
        self.assertIn("老桶", html)
        self.assertEqual(html.count('class="pull"'), 1)


if __name__ == "__main__":
    unittest.main()
