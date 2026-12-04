# 丝印工坊 · 墨桶配比核对

水性墨分桶称量记录工具。称量记错时，更正旧记录后按原顺序重新核对全部操作，
逐桶给出当前配比与合格结论，并标出由合格变为不合格、须撤下的桶。

## 功能与规则

- **目标配比（上机配方）**：网页填写各色浆百分比（合计须等于 100%）与合格允差
  （单位：百分点，默认 ±0.5）。
- **桶**：登记每桶容量（克）。
- **登记操作（按整克）**：
  - 加色浆：选择桶、色浆、整克数；
  - 桶间转倒：选择源桶、目标桶、整克数；**转倒按源桶当时的配比分出各色，
    分量不取整**（内部保留浮点，展示保留两位小数）。
  - 登记时若墨量不足或超容量，拒绝并说明原因，记录不保存。
- **更正旧记录**：在称量记录表中直接改克数（整克）。系统按**原顺序**用
  **实称克数**从头核对全部记录：
  - 若某一步因墨量不足或超容量做不成，**拒绝更正并指出第一笔冲突**
    （第几步、哪个桶、差/超多少克），**原记录和配方判断照旧**；
  - 核对通过则保存更正，逐桶重新判定，**由合格变为不合格的桶标为「须撤下」**
    （红色标记，处理后可手动取消；恢复合格时自动取消）。
- **逐桶显示**：现墨量、各色克数与百分比、对照目标的逐项达标情况、合格结论
  （未设置配方时显示「未判定」）。

## 「须撤下」实时提示（局部刷新）

- 每次「合格 → 不合格」都会为该桶生成一条**带唯一编号的提示实例**
  （`pull_alerts` 表，页面顶部「须撤下提醒」清单与桶表行内标记同源）。
- 页面每 4 秒只请求 `GET /api/pulls?rev=<版本号>` 查询撤下状态，
  **不重算称量流水**；清单版本未变时服务端只回 `{"unchanged":true}`，
  前端不重绘，因此不会打断正在填写的加料/转倒（输入值与焦点都保留）。
  清单变化（他人更正入账、他人确认）时才返回完整清单并只更新提示区域。
- 点「已撤下」是**确认页面上那一次提示**：`POST /pull-alerts/<提示id>/confirm`
  （带 `Accept: application/json` 时回 JSON，否则走普通表单 PRG，无 JS 也可用）。
  - 提示正是该桶当前开放提示：确认成功，就地移除；
  - 同一提示被两个页面交错重复确认：幂等返回当前清单；
  - 同一桶旧提示清空后**再次被标记**会得到新提示 id；迟到的旧确认返回
    `409 stale` 并带回最新清单，前端退回旧确认、高亮显示新提示并弹出说明；
  - 网络中断时不乐观移除，指示「连接中断 · 重试中」，恢复后凭旧 rev
    自动拉取当前待撤下清单（断线恢复）。
- 旧版 `POST /buckets/<id>/clear_pull` 与旧数据库的 `must_pull` 标记保持兼容
  （启动时为孤儿标记补建提示实例）。

## 运行

### Docker Compose（推荐）

```bash
docker compose up --build
```

打开 http://localhost:8000 。SQLite 数据保存在名为 `ink_data` 的卷中
（容器内 `/data/printshop.db`），删容器不丢数据。

### 本地运行（需 Python 3.11+ 与 Flask 3）

```bash
pip install -r app/requirements.txt
python app/app.py          # 默认 http://0.0.0.0:8000
```

环境变量：`PORT`（默认 8000）、`DB_PATH`（默认 `app/printshop.db`）、
`SECRET_KEY`。

## 自测

```bash
# 单元测试 + 端到端业务流程测试（Flask test client，共 32 个用例）
python -m unittest discover -s tests -v

# 网页自测（对运行中的服务发真实 HTTP 请求，含撤下提示 API 与迟到旧确认场景，49 项检查）
python app/app.py &        # 或 docker compose up
tests/smoke.sh http://127.0.0.1:8000

# 真实浏览器自测（可选；验证轮询期间录入、两端交错、断线恢复）
pip install playwright && python -m playwright install chromium
python tests/browser_check.py                 # 脚本会自启临时服务
# 已有 Chrome/headless-shell 时：CHROME_BIN=/path/to/chrome-headless-shell \
#   python tests/browser_check.py
```

`tests/test_pulls.py` 专门覆盖提示实例语义：rev 增量轮询、按 id 确认、
两端交错确认、重复确认幂等、再标记后迟到旧确认 409 退回、断线旧 rev 恢复、
旧 clear_pull 路由与旧库补建。

## 目录结构

```
app/
  app.py               Flask 路由、SQLite 存取、更正核对流程、撤下提示 API
  logic.py             墨量推演与配比判定（纯函数）
  templates/index.html 单页界面（含须撤下提醒面板与引导数据）
  static/style.css
  static/pull.js       提示局部刷新：rev 轮询、按实例确认、过期退回、断线重试
  requirements.txt
  Dockerfile
docker-compose.yml
tests/
  test_logic.py        推演/判定单元测试
  test_app.py          端到端业务流程测试
  test_pulls.py        撤下提示实例/交错确认/断线恢复测试
  browser_check.py     Playwright 真实浏览器三场景自测（可选）
  smoke.sh             网页自测脚本（含 /api/pulls 与提示确认检查）
```
