/* 丝印工坊 · 「须撤下」提示局部刷新
 *
 * 职责边界：
 * - 只渲染/更新撤下提示区域（顶部清单 + 桶表行内标记），绝不触碰
 *   配方/加色浆/转倒/更正等表单的输入与焦点；
 * - 定时只 GET /api/pulls 查撤下状态，带 rev：清单没变服务端只回
 *   {unchanged:true}，本脚本不重绘；
 * - 点「已撤下」按提示实例 id 提交到 /pull-alerts/<id>/confirm：
 *   成功/幂等 → 用响应里的最新清单重绘；
 *   409 stale（旧提示迟到确认、同桶已有新提示）→ 退回旧确认，
 *   用响应中的最新清单显示新提示并高亮；
 *   网络中断 → 不乐观移除，提示并重试，恢复后下一次轮询自动对齐。
 * 无 JS 时所有提示表单仍是普通 POST + 重定向，功能可用。
 */
(function () {
  "use strict";

  var bootEl = document.getElementById("pull-bootstrap");
  var listEl = document.getElementById("pull-list");
  var connEl = document.getElementById("pull-conn");
  var connTextEl = connEl ? connEl.querySelector(".pull-conn-text") : null;
  var toastWrap = document.getElementById("pull-toasts");
  if (!bootEl || !listEl) return;

  var initial;
  try {
    initial = JSON.parse(bootEl.textContent || "{}");
  } catch (e) {
    initial = { rev: 0, alerts: [] };
  }

  var rev = Number(initial.rev) || 0;
  var alerts = Array.isArray(initial.alerts) ? initial.alerts : [];
  var POLL_MS = 4000;
  var timer = null;
  var inFlight = false;
  var offline = false;
  var backoff = 1000;

  /* ----------------------------- DOM 构建 ----------------------------- */

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function buildConfirmForm(a, compact) {
    var form = el("form", "pull-confirm-form" + (compact ? " inline" : ""));
    form.method = "post";
    form.action = "/pull-alerts/" + encodeURIComponent(a.id) + "/confirm";
    form.setAttribute("data-pull-confirm", "");
    form.dataset.alertId = String(a.id);
    var btn = el("button", "small", "已撤下");
    btn.type = "submit";
    form.appendChild(btn);
    return form;
  }

  function buildPanelItem(a) {
    var li = el("li", "pull-item");
    li.dataset.alertId = String(a.id);
    li.dataset.bucketId = String(a.bucket_id);

    var tag = el("span", "pull-item-tag", "须撤下");
    var bucket = el("span", "pull-item-bucket", a.bucket_name || ("桶#" + a.bucket_id));
    var reason = el("span", "pull-item-reason", a.reason || "配比不合格");
    var time = el("span", "pull-item-time",
      (a.created_at || "") + " UTC · #" + a.id);
    time.title = "提示实例 #" + a.id + "，创建于 " + (a.created_at || "");

    li.appendChild(tag);
    li.appendChild(bucket);
    li.appendChild(reason);
    li.appendChild(time);
    li.appendChild(buildConfirmForm(a, false));
    return li;
  }

  function buildRowSlot(a) {
    var frag = document.createDocumentFragment();
    var badge = el("span", "pull", "须撤下");
    badge.dataset.alertId = String(a.id);
    frag.appendChild(badge);
    frag.appendChild(buildConfirmForm(a, true));
    return frag;
  }

  function render(highlightAlertId) {
    // 顶部清单
    listEl.replaceChildren();
    if (!alerts.length) {
      listEl.appendChild(el("li", "pull-empty", "当前没有待撤下的桶。"));
    } else {
      alerts.forEach(function (a) {
        listEl.appendChild(buildPanelItem(a));
      });
    }

    // 桶表每一行的行内提示槽（只更新这些槽，其它表单不受影响）
    var slots = document.querySelectorAll("[data-pull-slot]");
    Array.prototype.forEach.call(slots, function (slot) {
      var bid = Number(slot.dataset.pullSlot);
      var match = null;
      for (var i = 0; i < alerts.length; i++) {
        if (Number(alerts[i].bucket_id) === bid) { match = alerts[i]; break; }
      }
      slot.replaceChildren();
      if (match) slot.appendChild(buildRowSlot(match));
    });

    if (highlightAlertId) {
      var target = listEl.querySelector('.pull-item[data-alert-id="' +
        String(highlightAlertId).replace(/"/g, '\\"') + '"]');
      if (target) {
        target.classList.add("pull-item-new");
        setTimeout(function () { target.classList.remove("pull-item-new"); }, 3000);
      }
    }
  }

  /* ------------------------------ 提示条 ------------------------------ */

  function toast(message, kind) {
    if (!toastWrap) return;
    var t = el("div", "pull-toast pull-toast-" + (kind || "info"), message);
    toastWrap.appendChild(t);
    setTimeout(function () {
      t.classList.add("pull-toast-hide");
      setTimeout(function () { if (t.parentNode) t.parentNode.removeChild(t); }, 400);
    }, kind === "warn" || kind === "error" ? 8000 : 4500);
  }

  function setConn(state) {
    offline = state === "offline";
    if (!connEl) return;
    connEl.dataset.state = offline ? "offline" : "live";
    if (connTextEl) {
      connTextEl.textContent = offline
        ? "连接中断 · 正在重试，恢复后自动同步"
        : "自动更新中 · 每 4 秒";
    }
  }

  /* ------------------------------ 状态应用 ----------------------------- */

  function applyState(newRev, newAlerts, highlightAlertId) {
    if (typeof newRev === "number" && newRev >= 0) rev = newRev;
    if (Array.isArray(newAlerts)) alerts = newAlerts;
    render(highlightAlertId);
  }

  /* ------------------------------ 确认动作 ----------------------------- */

  function submitConfirm(form) {
    var alertId = form.dataset.alertId;
    var btn = form.querySelector("button[type=submit]");
    if (btn) { btn.disabled = true; btn.textContent = "确认中…"; }

    fetch(form.action, {
      method: "POST",
      headers: { "Accept": "application/json", "X-Requested-With": "pull-js" },
      body: new FormData(form),
      credentials: "same-origin",
      cache: "no-store"
    }).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        return { status: res.status, data: data };
      });
    }).then(function (r) {
      var data = r.data || {};
      if (r.status === 200 && data.ok) {
        applyState(data.rev, data.alerts);
        toast(data.message || "已确认该撤下提示，清单已更新。",
              data.duplicate ? "info" : "ok");
        scheduleNext(POLL_MS);  // 立即恢复常规节奏
      } else if (r.status === 409 && data.stale) {
        // 迟到的旧确认被退回：服务端带回当前最新清单，直接显示新提示
        applyState(data.rev, data.alerts,
                   data.current_alert ? data.current_alert.id : null);
        toast(data.message || "旧确认已退回：该桶已有新的撤下提示。", "warn");
      } else {
        toast(data.message || "确认未成功，请稍后重试。", "error");
        pollNow();  // 以服务端真实状态为准对齐
      }
    }).catch(function () {
      // 请求根本没到达/响应丢失：不臆测结果，等轮询对齐（确认可能其实已入账）
      setConn("offline");
      toast("网络中断：确认未得到回执，恢复后会自动核对当前清单。", "error");
      scheduleNext(Math.min(backoff, 5000));
    }).finally(function () {
      if (btn && btn.parentNode) { btn.disabled = false; btn.textContent = "已撤下"; }
    });
  }

  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (!form.hasAttribute("data-pull-confirm")) return;
    e.preventDefault();
    submitConfirm(form);
  });

  /* ------------------------------- 轮询 -------------------------------- */

  function scheduleNext(delay) {
    if (timer) clearTimeout(timer);
    timer = setTimeout(pollOnce, delay);
  }

  function pollOnce() {
    if (inFlight) { scheduleNext(POLL_MS); return; }
    inFlight = true;
    fetch("/api/pulls?rev=" + encodeURIComponent(rev), {
      headers: { "Accept": "application/json" },
      credentials: "same-origin",
      cache: "no-store"
    }).then(function (res) {
      if (!res.ok) throw new Error("HTTP " + res.status);
      return res.json();
    }).then(function (data) {
      backoff = 1000;
      setConn("live");
      if (data.unchanged) {
        // 清单没变：不重绘、不重发清单内容
        return;
      }
      applyState(data.rev, data.alerts);
    }).catch(function () {
      setConn("offline");
      backoff = Math.min(backoff * 2, 15000);
    }).finally(function () {
      inFlight = false;
      scheduleNext(offline ? backoff : POLL_MS);
    });
  }

  function pollNow() {
    if (timer) clearTimeout(timer);
    pollOnce();
  }

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) pollNow();
  });
  window.addEventListener("online", pollNow);
  window.addEventListener("offline", function () { setConn("offline"); });

  // 供自测/调试使用：立即同步与读取当前前端状态
  window.__pullSync = pollNow;
  window.__pullState = function () { return { rev: rev, alerts: alerts }; };

  render();
  scheduleNext(POLL_MS);
})();
