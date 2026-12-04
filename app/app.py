"""丝印工坊墨桶配比核对 —— Flask 网页应用。

功能：
- 登记每桶容量（克）与目标配比（上机配方，各色百分比合计 100%）。
- 按整克登记加色浆、桶间转倒；转倒按源桶当时配比分出各色，分量不取整。
- 更正旧记录克数时，按原顺序用实称克数从头核对全部记录；
  若某一步因墨量不足或超容量做不成，拒绝更正并指出第一笔冲突，原记录照旧。
- 逐桶显示当前配比与合格结论；更正成功时标出由合格变为不合格、须撤下的桶。
"""

import os
import sqlite3

from flask import Flask, flash, g, jsonify, redirect, render_template, request, url_for

import logic

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "printshop.db"))
DEFAULT_TOL = 0.5  # 合格允差默认值，单位：百分点
PULL_REV_KEY = "pull_rev"  # 撤下清单版本号：仅在待撤下集合变化时推进

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "printshop-dev-secret")
# 撤下清单接口直接面向中文工坊演示，JSON 中保留可读的中文（前端 JSON.parse 均兼容）
app.json.ensure_ascii = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS buckets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    capacity REAL NOT NULL,
    must_pull INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS recipe (
    color TEXT PRIMARY KEY,
    percent REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL CHECK (type IN ('add', 'transfer')),
    bucket_id INTEGER,
    color TEXT,
    src_id INTEGER,
    dst_id INTEGER,
    grams REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pull_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket_id INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'confirmed', 'resolved')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pull_alerts_open
    ON pull_alerts(bucket_id, status, id);
"""


def init_db():
    d = os.path.dirname(DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, '1') "
        "ON CONFLICT(key) DO NOTHING", (PULL_REV_KEY,))
    # 兼容旧库：升级前 buckets.must_pull=1 但没有提示实例，补建一条开放提示，
    # 使断线/升级后页面仍能显示当前待撤下的桶。
    conn.execute(
        """
        INSERT INTO pull_alerts (bucket_id, reason, status)
        SELECT b.id, '升级前已标记的撤下提示', 'open'
        FROM buckets b
        WHERE b.must_pull = 1
          AND NOT EXISTS (
              SELECT 1 FROM pull_alerts a
              WHERE a.bucket_id = b.id AND a.status = 'open')
        """)
    conn.commit()
    conn.close()


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")  # 两端交错确认时避免写锁报错
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def load_state(db):
    buckets = {}
    for r in db.execute("SELECT * FROM buckets ORDER BY id"):
        buckets[r["id"]] = {"id": r["id"], "name": r["name"],
                            "capacity": r["capacity"], "must_pull": r["must_pull"]}
    ops = [dict(r) for r in db.execute("SELECT * FROM ops ORDER BY id")]
    recipe = {r["color"]: r["percent"]
              for r in db.execute("SELECT * FROM recipe ORDER BY color")}
    row = db.execute("SELECT value FROM settings WHERE key='tol'").fetchone()
    tol = float(row["value"]) if row else DEFAULT_TOL
    return buckets, ops, recipe, tol


# ---------------------------------------------------------------------------
# 「须撤下」提示实例（pull alert episodes）
#
# 每次某桶由合格变为不合格，都新建一条带唯一 id 的开放提示；
# 工人点「已撤下」确认的是页面上那一条（alert id）。同一桶旧提示关闭后
# 再次被标记会产生新 id；迟到的旧确认按 id 判定为过期，退回并带回新清单。
# ---------------------------------------------------------------------------

def get_pull_rev(db):
    """撤下清单版本号：仅在开放提示集合实际变化时递增。"""
    row = db.execute("SELECT value FROM settings WHERE key=?",
                     (PULL_REV_KEY,)).fetchone()
    try:
        return int(row["value"]) if row else 1
    except (TypeError, ValueError):
        return 1


def bump_pull_rev(db):
    db.execute(
        "INSERT INTO settings (key, value) VALUES (?, '1') "
        "ON CONFLICT(key) DO UPDATE SET "
        "value=CAST(CAST(value AS INTEGER)+1 AS TEXT)",
        (PULL_REV_KEY,))
    return get_pull_rev(db)


def alert_dict(row):
    return {
        "id": row["id"],
        "bucket_id": row["bucket_id"],
        "bucket_name": row["bucket_name"],
        "reason": row["reason"],
        "status": row["status"],
        "created_at": row["created_at"],
        "closed_at": row["closed_at"],
    }


def load_pull_state(db):
    """只查撤下状态（提示表），不重算称量流水。返回 (rev, 开放提示列表)。"""
    rev = get_pull_rev(db)
    rows = db.execute(
        """
        SELECT a.id, a.bucket_id, a.reason, a.status, a.created_at,
               a.closed_at, b.name AS bucket_name
        FROM pull_alerts a
        JOIN buckets b ON b.id = a.bucket_id
        WHERE a.status = 'open'
        ORDER BY a.id
        """).fetchall()
    return rev, [alert_dict(r) for r in rows]


def current_open_alert(db, bucket_id):
    """该桶最新的一条开放提示（即当前页面应显示的那一次提示）。"""
    return db.execute(
        "SELECT * FROM pull_alerts WHERE bucket_id=? AND status='open' "
        "ORDER BY id DESC LIMIT 1", (bucket_id,)).fetchone()


def create_pull_alert(db, bucket_id, reason):
    cur = db.execute(
        "INSERT INTO pull_alerts (bucket_id, reason, status) "
        "VALUES (?, ?, 'open')", (bucket_id, reason or ""))
    db.execute("UPDATE buckets SET must_pull=1 WHERE id=?", (bucket_id,))
    return cur.lastrowid


def close_pull_alert(db, alert_id, status="confirmed"):
    db.execute(
        "UPDATE pull_alerts SET status=?, closed_at=datetime('now') WHERE id=?",
        (status, alert_id))


def reconcile_pulls(db, buckets, before_ok, after_ok, after_contents, recipe, tol):
    """按更正前后的合格结论维护提示实例。

    合格→不合格：新建提示（新 episode）并置 must_pull=1；
    恢复合格且仍挂着标记：自动关闭当前提示（resolved）并清除标记。
    返回 (pulled_names, restored_names)；清单有变化时推进 rev。
    """
    pulled, restored = [], []
    changed = False
    for bid, b in buckets.items():
        if before_ok[bid] is True and after_ok[bid] is False:
            reason = logic.judge_bucket(after_contents[bid], recipe, tol)[1]
            create_pull_alert(db, bid, reason)
            pulled.append(b["name"])
            changed = True
        elif after_ok[bid] is True and b["must_pull"]:
            open_alert = current_open_alert(db, bid)
            if open_alert is not None:
                close_pull_alert(db, open_alert["id"], status="resolved")
            db.execute("UPDATE buckets SET must_pull=0 WHERE id=?", (bid,))
            restored.append(b["name"])
            changed = True
    if changed:
        bump_pull_rev(db)
    return pulled, restored


def parse_whole_grams(raw):
    """按整克登记：合法返回 float 克数，非法返回 None。"""
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if v < 1 or abs(v - round(v)) > 1e-9:
        return None
    return float(round(v))


@app.route("/")
def index():
    db = get_db()
    buckets, ops, recipe, tol = load_state(db)
    error = None
    try:
        contents = logic.simulate(buckets, ops)
    except logic.Conflict as c:  # 正常流程不会发生，兜底展示
        contents = {bid: {} for bid in buckets}
        error = c.message
    pull_rev, pull_alerts = load_pull_state(db)
    open_by_bucket = {a["bucket_id"]: a for a in pull_alerts}
    bucket_views = []
    for b in buckets.values():
        ct = contents.get(b["id"], {})
        qualified, reason = logic.judge_bucket(ct, recipe, tol)
        bucket_views.append({
            **b,
            "total": logic.total(ct),
            "rows": logic.bucket_rows(ct, recipe, tol),
            "qualified": qualified,
            "reason": reason,
            "pull_alert": open_by_bucket.get(b["id"]),
        })
    op_views = [{"id": op["id"], "seq": i,
                 "desc": logic.describe(op, buckets), "grams": op["grams"]}
                for i, op in enumerate(ops, start=1)]
    known_colors = sorted(set(recipe) | {c for ct in contents.values() for c in ct})
    return render_template("index.html",
                           buckets=bucket_views, ops=op_views,
                           recipe=recipe, tol=tol, known_colors=known_colors,
                           recipe_rows=list(recipe.items()) + [("", "")] * 3,
                           error=error,
                           pull_rev=pull_rev, pull_alerts=pull_alerts)


@app.route("/recipe", methods=["POST"])
def save_recipe():
    colors = request.form.getlist("color")
    percents = request.form.getlist("percent")
    recipe = {}
    for c, p in zip(colors, percents):
        c, p = c.strip(), p.strip()
        if not c and not p:
            continue
        if not c:
            flash("配方未保存：存在只填了百分比、没填色名的行。", "error")
            return redirect(url_for("index"))
        try:
            v = float(p)
        except ValueError:
            flash(f"配方未保存：「{c}」的百分比不是数字。", "error")
            return redirect(url_for("index"))
        if v <= 0:
            flash(f"配方未保存：「{c}」的百分比必须大于 0。", "error")
            return redirect(url_for("index"))
        if c in recipe:
            flash(f"配方未保存：色名「{c}」重复。", "error")
            return redirect(url_for("index"))
        recipe[c] = v
    try:
        tol = float(request.form.get("tol", ""))
        if tol < 0:
            raise ValueError
    except ValueError:
        flash("配方未保存：允差必须是不小于 0 的数字。", "error")
        return redirect(url_for("index"))
    if not recipe:
        flash("配方未保存：至少填写一种色浆。", "error")
        return redirect(url_for("index"))
    s = sum(recipe.values())
    if abs(s - 100.0) > 0.01:
        flash(f"配方未保存：各项百分比合计为 {s:g}%，必须等于 100%。", "error")
        return redirect(url_for("index"))
    db = get_db()
    db.execute("DELETE FROM recipe")
    db.executemany("INSERT INTO recipe (color, percent) VALUES (?, ?)",
                   recipe.items())
    db.execute("INSERT INTO settings (key, value) VALUES ('tol', ?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (repr(tol),))
    db.commit()
    desc = "、".join(f"{c} {p:g}%" for c, p in recipe.items())
    flash(f"配方已保存：{desc}，允差 ±{tol:g} 个百分点。", "ok")
    return redirect(url_for("index"))


@app.route("/buckets", methods=["POST"])
def add_bucket():
    name = request.form.get("name", "").strip()
    try:
        capacity = float(request.form.get("capacity", ""))
    except ValueError:
        capacity = -1
    if not name:
        flash("桶未保存：名称不能为空。", "error")
    elif capacity <= 0:
        flash("桶未保存：容量必须是大于 0 的数字（克）。", "error")
    else:
        db = get_db()
        db.execute("INSERT INTO buckets (name, capacity) VALUES (?, ?)",
                   (name, capacity))
        db.commit()
        flash(f"已添加桶「{name}」，容量 {capacity:g} 克。", "ok")
    return redirect(url_for("index"))


@app.route("/ops/add", methods=["POST"])
def op_add():
    db = get_db()
    buckets, ops, _recipe, _tol = load_state(db)
    try:
        bucket_id = int(request.form.get("bucket_id", ""))
    except ValueError:
        bucket_id = -1
    color = request.form.get("color", "").strip()
    grams = parse_whole_grams(request.form.get("grams", ""))
    if bucket_id not in buckets:
        flash("登记被拒绝：请选择目标桶。", "error")
    elif not color:
        flash("登记被拒绝：色浆名称不能为空。", "error")
    elif grams is None:
        flash("登记被拒绝：克数必须是不小于 1 的整数（按整克登记）。", "error")
    else:
        candidate = ops + [{"type": "add", "bucket_id": bucket_id,
                            "color": color, "grams": grams}]
        try:
            logic.simulate(buckets, candidate)
        except logic.Conflict as c:
            flash(f"登记被拒绝：{c.message}。记录未保存。", "error")
        else:
            db.execute("INSERT INTO ops (type, bucket_id, color, grams) "
                       "VALUES ('add', ?, ?, ?)", (bucket_id, color, grams))
            db.commit()
            flash(f"已登记：向「{buckets[bucket_id]['name']}」"
                  f"加入「{color}」色浆 {grams:g} 克。", "ok")
    return redirect(url_for("index"))


@app.route("/ops/transfer", methods=["POST"])
def op_transfer():
    db = get_db()
    buckets, ops, _recipe, _tol = load_state(db)
    try:
        src_id = int(request.form.get("src_id", ""))
        dst_id = int(request.form.get("dst_id", ""))
    except ValueError:
        src_id = dst_id = -1
    grams = parse_whole_grams(request.form.get("grams", ""))
    if src_id not in buckets or dst_id not in buckets:
        flash("登记被拒绝：请选择源桶和目标桶。", "error")
    elif src_id == dst_id:
        flash("登记被拒绝：源桶和目标桶不能相同。", "error")
    elif grams is None:
        flash("登记被拒绝：克数必须是不小于 1 的整数（按整克登记）。", "error")
    else:
        candidate = ops + [{"type": "transfer", "src_id": src_id,
                            "dst_id": dst_id, "grams": grams}]
        try:
            logic.simulate(buckets, candidate)
        except logic.Conflict as c:
            flash(f"登记被拒绝：{c.message}。记录未保存。", "error")
        else:
            db.execute("INSERT INTO ops (type, src_id, dst_id, grams) "
                       "VALUES ('transfer', ?, ?, ?)", (src_id, dst_id, grams))
            db.commit()
            flash(f"已登记：从「{buckets[src_id]['name']}」转倒 {grams:g} 克"
                  f"到「{buckets[dst_id]['name']}」。", "ok")
    return redirect(url_for("index"))


@app.route("/ops/<int:op_id>/correct", methods=["POST"])
def op_correct(op_id):
    db = get_db()
    buckets, ops, recipe, tol = load_state(db)
    target = next((op for op in ops if op["id"] == op_id), None)
    if target is None:
        flash("更正未保存：找不到该条记录。", "error")
        return redirect(url_for("index"))
    grams = parse_whole_grams(request.form.get("grams", ""))
    if grams is None:
        flash("更正未保存：克数必须是不小于 1 的整数（按整克登记）。", "error")
        return redirect(url_for("index"))
    seq = ops.index(target) + 1
    try:
        before_contents = logic.simulate(buckets, ops)
    except logic.Conflict as c:
        flash(f"更正未保存：原记录核对出现异常（{c.message}）。", "error")
        return redirect(url_for("index"))
    before_ok = {bid: logic.judge_bucket(before_contents[bid], recipe, tol)[0]
                 for bid in buckets}
    modified = [dict(op) for op in ops]
    modified[seq - 1]["grams"] = grams
    try:
        after_contents = logic.simulate(buckets, modified)
    except logic.Conflict as c:
        flash(f"更正未保存：按更正后的实称克数从头核对，{c.message}。"
              f"原记录和配方判断照旧。", "error")
        return redirect(url_for("index"))
    after_ok = {bid: logic.judge_bucket(after_contents[bid], recipe, tol)[0]
                for bid in buckets}
    db.execute("UPDATE ops SET grams=? WHERE id=?", (grams, op_id))
    pulled, restored = reconcile_pulls(db, buckets, before_ok, after_ok,
                                       after_contents, recipe, tol)
    db.commit()
    parts = [f"第{seq}步克数已更正为 {grams:g} 克，全部记录按原顺序核对通过。"]
    if pulled:
        parts.append("以下桶由合格变为不合格，须撤下："
                     + "、".join(f"「{n}」" for n in pulled) + "。")
    else:
        parts.append("没有桶由合格变为不合格。")
    if restored:
        parts.append("以下桶恢复合格，已取消撤下标记："
                     + "、".join(f"「{n}」" for n in restored) + "。")
    flash("".join(parts), "warn" if pulled else "ok")
    return redirect(url_for("index"))


@app.route("/buckets/<int:bucket_id>/clear_pull", methods=["POST"])
def clear_pull(bucket_id):
    """旧版按桶取消标记入口（保留兼容）：确认该桶当前那条开放提示。"""
    db = get_db()
    bucket = db.execute("SELECT id, name, must_pull FROM buckets WHERE id=?",
                        (bucket_id,)).fetchone()
    if bucket is None:
        flash("操作未生效：找不到该桶。", "error")
        return redirect(url_for("index"))
    open_alert = current_open_alert(db, bucket_id)
    changed = False
    if open_alert is not None:
        close_pull_alert(db, open_alert["id"], status="confirmed")
        changed = True
    if bucket["must_pull"]:
        db.execute("UPDATE buckets SET must_pull=0 WHERE id=?", (bucket_id,))
        changed = True
    if changed:
        bump_pull_rev(db)
    db.commit()
    flash("已取消撤下标记。", "ok")
    return redirect(url_for("index"))


@app.route("/api/pulls")
def api_pulls():
    """自动更新专用：只查撤下状态。

    客户端带上已收到的 rev；清单版本未变时只回一个很小的 unchanged 标记，
    不重发清单；变化时回完整开放提示列表（断线重连后凭旧 rev 也能拿到全量）。
    """
    db = get_db()
    rev, alerts = load_pull_state(db)
    raw = request.args.get("rev", "").strip()
    if raw:
        try:
            client_rev = int(raw)
        except ValueError:
            client_rev = None
        if client_rev is not None and client_rev == rev:
            return jsonify({"unchanged": True, "rev": rev})
    resp = jsonify({"rev": rev, "alerts": alerts})
    resp.headers["Cache-Control"] = "no-store"
    return resp


def wants_json_response():
    if request.is_json:
        return True
    if request.headers.get("X-Requested-With") == "pull-js":
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept.lower()


@app.route("/pull-alerts/<int:alert_id>/confirm", methods=["POST"])
def confirm_pull_alert(alert_id):
    """确认页面上那一次具体的撤下提示（按 alert id 定位 episode）。

    - 提示正是该桶当前开放提示：确认成功，返回最新清单；
    - 该提示已被更新的提示取代（迟到的旧确认）：不改新提示，回 409 + 最新清单，
      前端据此退回旧确认并显示新提示；
    - 同一提示已确认且无更新提示（两端交错重复点击）：幂等返回当前清单。
    普通表单提交则走 PRG 重定向并带 flash，无 JS 也可用。
    """
    db = get_db()
    wants_json = wants_json_response()
    alert = db.execute("SELECT * FROM pull_alerts WHERE id=?",
                       (alert_id,)).fetchone()
    if alert is None:
        if wants_json:
            return jsonify({"ok": False, "error": "alert_not_found",
                            "message": "找不到这条撤下提示，可能已被清理。"}), 404
        flash("确认未生效：找不到这条撤下提示（可能已处理）。", "error")
        return redirect(url_for("index"))

    bucket = db.execute("SELECT name FROM buckets WHERE id=?",
                        (alert["bucket_id"],)).fetchone()
    bucket_name = bucket["name"] if bucket is not None else f"桶#{alert['bucket_id']}"
    cur = current_open_alert(db, alert["bucket_id"])

    if alert["status"] == "open" and cur is not None and cur["id"] == alert_id:
        close_pull_alert(db, alert_id, status="confirmed")
        db.execute("UPDATE buckets SET must_pull=0 WHERE id=?",
                   (alert["bucket_id"],))
        bump_pull_rev(db)
        db.commit()
        rev, alerts = load_pull_state(db)
        if wants_json:
            return jsonify({"ok": True, "duplicate": False,
                            "rev": rev, "alerts": alerts,
                            "message": f"已确认「{bucket_name}」的撤下提示。"})
        flash(f"已确认「{bucket_name}」的撤下提示：该桶已撤下，清单已更新。", "ok")
        return redirect(url_for("index"))

    rev, alerts = load_pull_state(db)
    if cur is not None and cur["id"] != alert_id:
        msg = (f"这是「{bucket_name}」上一次撤下提示的迟到确认；该桶之后又被标记"
               f"（当前提示 #{cur['id']}），旧确认已退回，请按页面上的新提示处理。")
        if wants_json:
            return jsonify({"ok": False, "stale": True, "error": "superseded",
                            "message": msg, "rev": rev, "alerts": alerts,
                            "current_alert": next(
                                (a for a in alerts if a["id"] == cur["id"]), None)}), 409
        flash(msg, "warn")
        return redirect(url_for("index"))

    # 同一提示此前已确认/已随恢复自动关闭，且没有更新的开放提示：幂等成功
    if wants_json:
        return jsonify({"ok": True, "duplicate": True,
                        "rev": rev, "alerts": alerts,
                        "message": f"「{bucket_name}」的这条提示此前已确认。"})
    flash(f"「{bucket_name}」的这条撤下提示此前已确认，清单已是最新。", "ok")
    return redirect(url_for("index"))


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
            threaded=True)
