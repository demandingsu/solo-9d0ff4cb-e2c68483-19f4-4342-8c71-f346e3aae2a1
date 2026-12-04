"""真实浏览器自测：须撤下提示局部刷新的三个必测场景。

与 tests/test_pulls.py（HTTP/服务端语义）、tests/smoke.sh（真实 HTTP 冒烟）、
/tmp 下的 jsdom 行为 harness 互补；本脚本用 Playwright 驱动真实 Chromium，
验证 pull.js 在浏览器里的定时器、fetch、事件委托与离线恢复。

它会自己在临时 DB 上启动一个 app/app.py 子进程，结束后自动关闭。

用法（在已安装 Flask 的 Python 环境中）：
    pip install playwright
    python -m playwright install chromium        # 或指定已解压的浏览器：
    CHROME_BIN=/path/to/chrome-headless-shell \\
        HOME=/tmp/pyhome python tests/browser_check.py

可选环境变量：BROWSER_CHECK_PORT（默认 8131）、CHROME_BIN（浏览器可执行文件）、
BROWSER_CHECK_KEEP_DB=1（保留临时库便于人工查看）。
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

APP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
PORT = int(os.environ.get("BROWSER_CHECK_PORT", "8131"))
BASE = f"http://127.0.0.1:{PORT}"

# 带 cookie 罐的 opener：更正等表单走 PRG，flash 存在 session cookie 里，
# 跟随 302 后的 GET 需要带上 Set-Cookie 的会话。
COOKIE_JAR = CookieJar()
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(COOKIE_JAR))

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        print(f"PASS  {name}")
        PASS += 1
    else:
        print(f"FAIL  {name}  {extra}")
        FAIL += 1


def http_post(path, fields):
    """fields 可为 dict 或 (key, value) 元组列表（支持重复键）。"""
    if isinstance(fields, dict):
        body = urllib.parse.urlencode(fields).encode()
    else:
        body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(BASE + path, data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with OPENER.open(req, timeout=10) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def http_get_json(path):
    with OPENER.open(BASE + path, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def wait_server():
    for _ in range(60):
        try:
            http_get_json("/api/pulls")
            return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("测试服务器未启动")


def wait_count(page, selector, n, timeout=8000):
    page.wait_for_function(
        f"document.querySelectorAll({json.dumps(selector)}).length === {n}",
        timeout=timeout)


def seed_scenario():
    """与 smoke 相同的基准场景：好更正后 A/B/C 各产生一条提示（id 1/2/3）。"""
    http_post("/recipe", [("color", "白"), ("percent", "70"),
                          ("color", "蓝"), ("percent", "20"),
                          ("color", "黄"), ("percent", "10"), ("tol", "0.5")])
    for name, cap in [("A桶", "1000"), ("B桶", "500"), ("C桶", "2000")]:
        http_post("/buckets", {"name": name, "capacity": cap})
    http_post("/ops/add", {"bucket_id": "1", "color": "白", "grams": "700"})
    http_post("/ops/add", {"bucket_id": "1", "color": "蓝", "grams": "200"})
    http_post("/ops/add", {"bucket_id": "1", "color": "黄", "grams": "100"})
    http_post("/ops/transfer", {"src_id": "1", "dst_id": "2", "grams": "100"})
    http_post("/ops/transfer", {"src_id": "1", "dst_id": "3", "grams": "850"})
    status, html = http_post("/ops/2/correct", {"grams": "150"})
    assert "核对通过" in html, html[:300]
    state = http_get_json("/api/pulls")
    assert len(state["alerts"]) == 3, state
    return [a["id"] for a in state["alerts"]]


def main():
    db_dir = tempfile.mkdtemp(prefix="printshop-browser-")
    db_path = os.path.join(db_dir, "browser.db")
    log = open(os.path.join(db_dir, "server.log"), "wb")
    env = os.environ.copy()
    env["DB_PATH"] = db_path
    env["PORT"] = str(PORT)
    server = subprocess.Popen([sys.executable, os.path.join(APP_DIR, "app.py")],
                              env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        wait_server()
        a_id, b_id, c_id = seed_scenario()
        print(f"播种完成：提示 id A={a_id} B={b_id} C={c_id}")

        from playwright.sync_api import sync_playwright

        chrome_bin = os.environ.get("CHROME_BIN") or None
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True, executable_path=chrome_bin,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
            context = browser.new_context()
            page_a = context.new_page()
            page_b = context.new_page()
            page_errors = []
            for pg in (page_a, page_b):
                pg.on("pageerror", lambda exc: page_errors.append(str(exc)))

            # page_b 模拟一个一直停留在旧清单上的工人页面：在首屏加载前就
            # 阻断它的 /api/pulls 轮询（页面文档与静态资源不受影响），
            # 这样它始终保留播种时的 3 条提示，用于交错/迟到确认场景。
            pulls_re = re.compile(r"/api/pulls(?:\?|$)")
            page_b.route(pulls_re, lambda route: route.abort())

            page_a.goto(BASE + "/", wait_until="networkidle")
            page_b.goto(BASE + "/", wait_until="networkidle")
            wait_count(page_a, "#pull-list .pull-item", 3)
            wait_count(page_b, "#pull-list .pull-item", 3)
            check("两页面首屏各显示 3 条提示",
                  page_a.locator("#pull-list .pull-item").count() == 3 and
                  page_b.locator("#pull-list .pull-item").count() == 3)

            # ---- 场景一：自动更新期间录入加料/转倒，不被打断 ----
            page_a.fill('form[action="/ops/add"] input[name="grams"]', "750")
            page_a.fill('form[action="/ops/add"] input[name="color"]', "黑")
            page_a.focus('form[action="/ops/add"] input[name="grams"]')
            check("克数框已聚焦",
                  page_a.evaluate("document.activeElement && document.activeElement.name") == "grams")

            # 另一端点经 API 确认 A；page_a 的 4 秒轮询应自动局部更新
            req = urllib.request.Request(
                f"{BASE}/pull-alerts/{a_id}/confirm", method="POST",
                headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                check("外部确认 A 返回 200", r.status == 200)
            page_a.wait_for_selector(
                f'#pull-list .pull-item[data-alert-id="{b_id}"]', timeout=8000)
            page_a.wait_for_function(
                "() => window.__pullState && window.__pullState().alerts.length === 2",
                timeout=8000)
            check("轮询后 A 页面清单变 2 条（A 消失）",
                  page_a.locator("#pull-list .pull-item").count() == 2 and
                  page_a.locator(f'#pull-list .pull-item[data-alert-id="{a_id}"]').count() == 0)
            check("录入的加料克数 750 保留",
                  page_a.input_value('form[action="/ops/add"] input[name="grams"]') == "750")
            check("录入的色名 黑 保留",
                  page_a.input_value('form[action="/ops/add"] input[name="color"]') == "黑")
            check("焦点仍在克数框（未被轮询夺走）",
                  page_a.evaluate("document.activeElement && document.activeElement.name") == "grams")
            page_a.fill('form[action="/ops/transfer"] input[name="grams"]', "12")
            time.sleep(5.0)  # 跨过至少一个 4s 轮询周期（rev 已一致 → unchanged）
            check("跨轮询后转倒克数 12 保留",
                  page_a.input_value('form[action="/ops/transfer"] input[name="grams"]') == "12")
            check("跨轮询后加料克数仍为 750",
                  page_a.input_value('form[action="/ops/add"] input[name="grams"]') == "750")

            # ---- 场景二：点面板「已撤下」确认 B，局部更新且不重载 ----
            page_a.evaluate("window.__reloadMarker = 1")
            page_a.click(f'#pull-list .pull-item[data-alert-id="{b_id}"] form button')
            page_a.wait_for_selector(
                f'#pull-list .pull-item[data-alert-id="{b_id}"]', state="detached", timeout=8000)
            page_a.wait_for_selector(".pull-toast-ok", timeout=5000)
            check("点「已撤下」后 B 提示就地消失",
                  page_a.locator(f'#pull-list .pull-item[data-alert-id="{b_id}"]').count() == 0)
            check("点击未导致页面重载（JS 标记仍在）",
                  page_a.evaluate("window.__reloadMarker") == 1)
            check("URL 仍为称量页", page_a.url.rstrip("/") == BASE)
            check("加料录入依然保留",
                  page_a.input_value('form[action="/ops/add"] input[name="grams"]') == "750")

            # ---- 场景三：两端交错确认（page_b 自始冻结轮询，保留旧清单） ----
            # page_b 仍显示旧的 3 条；它点 A 的旧按钮，而 A 已被另一端确认 → 幂等
            page_b.click(f'#pull-list .pull-item[data-alert-id="{a_id}"] form button')
            page_b.wait_for_selector(".pull-toast", timeout=8000)
            time.sleep(0.5)
            toast_b = page_b.locator(".pull-toast").first.inner_text()
            check("交错重复确认得到幂等提示", ("此前已确认" in toast_b or "已确认" in toast_b), toast_b)
            page_b.wait_for_function(
                "() => window.__pullState && window.__pullState().alerts.length === 1",
                timeout=5000)
            check("page_b 响应后同步为只剩 C",
                  page_b.locator("#pull-list .pull-item").count() == 1 and
                  page_b.locator(f'#pull-list .pull-item[data-alert-id="{c_id}"]').count() == 1)

            # ---- 场景四：同桶再标记后，旧确认在真实浏览器里被退回并显示新提示 ----
            http_post("/ops/2/correct", {"grams": "200"})
            http_post("/ops/2/correct", {"grams": "150"})
            after = http_get_json("/api/pulls")
            new_a = next(a["id"] for a in after["alerts"] if a["bucket_id"] == 1)
            check("再标记产生新 A 提示", new_a > a_id, f"new={new_a} old={a_id}")
            # 在冻结的 page_b 上注入针对旧 A 提示的确认表单并提交（模拟迟到的旧页面确认）
            page_b.evaluate(
                """(oldId) => {
                  const f = document.createElement('form');
                  f.setAttribute('data-pull-confirm', '');
                  f.dataset.alertId = String(oldId);
                  f.action = location.origin + '/pull-alerts/' + oldId + '/confirm';
                  const b = document.createElement('button');
                  b.type = 'submit'; b.textContent = '已撤下';
                  f.appendChild(b); document.body.appendChild(f);
                  f.dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
                }""", a_id)
            page_b.wait_for_selector(".pull-toast-warn", timeout=8000)
            page_b.wait_for_selector(
                f'#pull-list .pull-item[data-alert-id="{new_a}"]', timeout=8000)
            check("旧确认退回后页面显示新提示 #" + str(new_a),
                  page_b.locator(f'#pull-list .pull-item[data-alert-id="{new_a}"]').count() == 1)
            check("新提示有高亮样式", page_b.locator(".pull-item-new").count() >= 1)
            warn_text = page_b.locator(".pull-toast-warn").first.inner_text()
            check("退回警告文案说明旧确认被退回", ("迟到" in warn_text or "退回" in warn_text), warn_text)

            # ---- 场景五：断线恢复（page_c 真实离线 → 恢复后同步当前清单） ----
            page_c = context.new_page()
            page_c.goto(BASE + "/", wait_until="networkidle")
            wait_count(page_c, "#pull-list .pull-item", 3)
            context.set_offline(True)
            time.sleep(5.0)  # 至少一次失败轮询
            conn_state = page_c.get_attribute("#pull-conn", "data-state")
            conn_text = page_c.inner_text(".pull-conn-text")
            check("断线后连接指示为 offline", conn_state == "offline", conn_state)
            check("断线文案提示重试", ("中断" in conn_text or "重试" in conn_text), conn_text)
            # 断线期间从主机端确认新 A 提示
            req = urllib.request.Request(
                f"{BASE}/pull-alerts/{new_a}/confirm", method="POST",
                headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                check("断线期间服务端确认新 A 成功", r.status == 200)
            context.set_offline(False)
            page_c.evaluate("window.__pullSync && window.__pullSync()")
            page_c.wait_for_function(
                """() => document.querySelector('#pull-conn').dataset.state === 'live'
                   && window.__pullState && !window.__pullState().alerts.some(a => a.bucket_id === 1)
                   && window.__pullState().alerts.length === 2""",
                timeout=12000)
            check("恢复后指示回 live 且清单为当前 2 条",
                  page_c.get_attribute("#pull-conn", "data-state") == "live" and
                  page_c.locator("#pull-list .pull-item").count() == 2)

            browser.close()

        check("浏览器无未捕获 JS 错误", not page_errors, "; ".join(page_errors[:5]))
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except Exception:
            server.kill()
        log.close()
        if os.environ.get("BROWSER_CHECK_KEEP_DB"):
            print(f"临时数据库与日志保留在：{db_dir}")
        else:
            import shutil
            shutil.rmtree(db_dir, ignore_errors=True)

    print(f"\nPlaywright 浏览器自测结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
