/* 授权卡片 —— 网页 IM 与嵌入窗共用的一套「渲染 + 决策」逻辑。
   （设计真源：docs/design/approval.md §11.4）

   三条纪律：

   1. **按钮不写死文案**：按服务端给的 `actions[{label, choice, style}]` 渲染；
      改一条 actions 文案，页面必须跟着变。
   2. **状态不本地猜**：pending / approved / denied / expired 以 `GET ?status=`
      为真源；本地只做两件不改变事实的事 —— 按下按钮立刻禁用（防重复提交），
      以及到点把卡片显示成「已超时」（服务端巡检随后落 expired）。
   3. **不拼 HTML**：所有文本走 textContent，标题/正文里带标签也不会变成 DOM。

   宿主（网页壳 / 嵌入窗壳页）只负责给：容器、两个 URL、请求头（CSRF）、
   当前用户名（把 decided_by 显示成「我」）。其余都在这里。 */

(function (g) {
  "use strict";

  var STATE_TEXT = { pending: "待决策", approved: "已批准", denied: "已拒绝", expired: "已超时" };
  var RISK_TEXT = { danger: "危险操作", normal: "需确认" };
  var STYLES = { default: " ap-btn-default", primary: " ap-btn-primary", danger: " ap-btn-danger" };
  /* 兜底标题（拿不到 title 也拿不到 action 时才用） */
  var DEFAULT_TITLE = "需要授权";
  /* 动作 ⇒ 人话标签。与飞书侧 `approval.action_labels` 同一口径（未登记回退原文）；
     服务端给了 title 就完全不看这张表 —— 它只是「没标题时别把枚举端给人看」的兜底。 */
  var ACTION_TEXT = {
    "story.delete": "删除 Story",
    "story.complete": "验收",
    "story.archive": "归档 Story",
    "code.modify": "修改代码",
    "project.create": "创建项目",
    "project.delete": "删除项目",
    "cron.remove": "删除定时任务",
    "cron.renew": "续期定时任务",
    "cron.run_once": "立即执行定时任务一次",
    "cron.create.cross_owner": "跨归属创建定时任务",
    "self.process": "终止进程"
  };

  function str(value) { return value == null ? "" : String(value); }
  function num(value) { var n = Number(value); return isFinite(n) ? n : 0; }
  function pad2(n) { return (n < 10 ? "0" : "") + n; }

  /* ── 纯函数区（单测直接跑这一段，不碰 DOM）──────────────────── */

  /* 牧笛的时间是本地时间文本 "YYYY-MM-DD HH:MM:SS"（与 flute_messages 同格式）。
     解析不出来 ⇒ 0（调用方据此认为「没有到期时刻」）。 */
  function parseLocal(value) {
    var m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?$/.exec(str(value));
    if (!m) { return 0; }
    return new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0)).getTime();
  }

  /* 距到期还有几秒（向上取整）：
     -1 = 没有到期时刻（无从判断）；0 = 已经到点 */
  function remainingSeconds(expiresAt, nowMs, skewMs) {
    var at = parseLocal(expiresAt);
    if (!at) { return -1; }
    var left = Math.ceil((at - (num(nowMs) + num(skewMs))) / 1000);
    return left > 0 ? left : 0;
  }

  function countdownText(seconds) {
    var left = num(seconds);
    if (left < 0) { return ""; }
    if (left <= 0) { return "已超时"; }
    var m = Math.floor(left / 60);
    var s = left % 60;
    return "剩余 " + m + ":" + pad2(s);
  }

  /* 卡片上显示的状态：pending 且已到点 ⇒ expired（显示层面；库里仍由巡检推进） */
  function statusOf(approval, nowMs, skewMs) {
    var status = str(approval && approval.status) || "pending";
    if (status !== "pending") { return status; }
    return remainingSeconds(approval && approval.expires_at, nowMs, skewMs) === 0
      ? "expired" : "pending";
  }

  /* 风险标签：牧笛的授权对象没有「风险等级」字段（actions 只有 label/choice/style），
     所以从按钮风格派生 —— 有一个 danger 选项，就是一步不可逆的决定。 */
  function riskLabel(actions) {
    var list = actions || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i] && list[i].style === "danger") { return RISK_TEXT.danger; }
    }
    return RISK_TEXT.normal;
  }

  /* 按钮白名单：没有 choice 的项不可能有合法决策值 ⇒ 不画 */
  function normalizeActions(actions) {
    var out = [];
    if (!Array.isArray(actions)) { return out; }
    for (var i = 0; i < actions.length; i++) {
      var item = actions[i];
      if (!item || typeof item !== "object") { continue; }
      var choice = str(item.choice).trim();
      if (!choice) { continue; }
      out.push({
        label: str(item.label).trim() || choice,
        choice: choice,
        style: STYLES[item.style] ? item.style : "default"
      });
    }
    return out;
  }

  function shortWho(uid, viewerUid, name) {
    var s = str(uid).trim();
    var me = str(viewerUid).trim();
    // 「我」优先：查看者本人做的决定，显示名字不如显示「我」直接（改名也不影响）
    if (s && me && (s === me || s.split(":").pop() === me.split(":").pop())) { return "我"; }
    var named = str(name).trim();
    if (named) { return named; }          // 名字快照 / 上游给的名字
    if (!s) { return ""; }
    var tail = s.split(":").pop();
    return maskWho(tail);                 // 兜底掩码 —— 绝不裸 36 位 open_id
  }

  /* 机器键 ⇒ 掩码（`ou_04b4…d07`：前 6 + … + 后 4）。
     短串（≤ 12）原样返回：`u_1` / `web:abc` 本来就一眼能读，打码只会让人
     猜不出是谁。36 位 open_id 印在卡片上既读不懂又撑破版面，审计要精确回查
     请用服务端的 `decided_by` 机器键，不是这张卡。 */
  function maskWho(raw) {
    var s = str(raw).trim();
    if (!s || s.length <= 12) { return s; }
    return s.slice(0, 6) + "…" + s.slice(-4);
  }

  /* 动作 ⇒ 人话标签；未登记的动作**回退原文**（不编造，也不吞掉真实动作名）。 */
  function actionLabel(action) {
    var key = str(action).trim();
    if (!key) { return ""; }
    return ACTION_TEXT[key] || key;
  }

  /* 卡片标题：服务端给的 title 优先；没有 title 就用动作人话标签；
     两样都拿不到才退回中性兜底文案（「需要授权」）。 */
  function cardTitle(approval) {
    var title = str(approval && approval.title).trim();
    if (title) { return title; }
    return actionLabel(approval && approval.action) || DEFAULT_TITLE;
  }

  function shortTime(raw) {
    var at = parseLocal(raw);
    if (!at) { return ""; }
    var d = new Date(at);
    return pad2(d.getMonth() + 1) + "-" + pad2(d.getDate())
      + " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }

  /* 「已批准 · 我 · 11-22 14:32」；过期没有决策人 ⇒ 「已超时 · 11-22 14:32」 */
  function decisionText(approval, viewerUid) {
    var status = str(approval && approval.status) || "pending";
    var parts = [STATE_TEXT[status] || status];
    var who = shortWho(
      approval && approval.decided_by,
      viewerUid,
      approval && approval.decided_by_name
    );
    if (who) { parts.push(who); }
    var when = shortTime(approval && approval.decided_at);
    if (when) { parts.push(when); }
    return parts.join(" · ");
  }

  /* ── DOM ─────────────────────────────────────────────────── */

  function node(doc, tag, cls, text) {
    var n = doc.createElement(tag);
    if (cls) { n.className = cls; }
    if (text != null) { n.textContent = text; }
    return n;
  }

  function setChoices(doc, parts, approval, ctx) {
    while (parts.actions.firstChild) { parts.actions.removeChild(parts.actions.firstChild); }
    parts.buttons = [];
    var actions = normalizeActions(approval && approval.actions);
    for (var i = 0; i < actions.length; i++) {
      (function (action) {
        var btn = node(doc, "button", "ap-btn" + (STYLES[action.style] || ""), action.label);
        btn.type = "button";
        btn.setAttribute("data-choice", action.choice);
        btn.addEventListener("click", function () {
          if (ctx.onChoice) { ctx.onChoice(action.choice); }
        });
        parts.buttons.push(btn);
        parts.actions.appendChild(btn);
      }(actions[i]));
    }
  }

  function paint(card, parts, approval, ctx) {
    var nowMs = ctx.now ? ctx.now() : Date.now();
    var status = statusOf(approval, nowMs, ctx.skew);
    var pending = status === "pending";

    card.setAttribute("data-status", status);
    if (card.classList && card.classList.toggle) {
      card.classList.toggle("decided", !pending);
    } else {
      card.className = "approval-card" + (pending ? "" : " decided");
    }
    parts.risk.textContent = riskLabel(approval && approval.actions);
    parts.actions.hidden = !pending;
    parts.countdown.hidden = !pending;

    if (pending) {
      var left = remainingSeconds(approval && approval.expires_at, nowMs, ctx.skew);
      parts.countdown.textContent = countdownText(left);
      parts.state.hidden = true;
      parts.state.textContent = "";
    } else {
      // 用**推导出来的** status：到了 expires_at 但服务端巡检还没落库时，
      // 卡片已经变灰，文案也必须是「已超时」而不是库里那个旧的 pending。
      var shown = {};
      for (var key in (approval || {})) { shown[key] = approval[key]; }
      shown.status = status;
      parts.state.hidden = false;
      parts.state.textContent = decisionText(shown, ctx.viewerUid);
    }

    var busy = !!parts.busy;
    for (var i = 0; i < (parts.buttons || []).length; i++) {
      parts.buttons[i].disabled = busy || !pending;
    }
  }

  /* 正文超过 4 行 ⇒ 折起来，给一个「展开 / 收起」 */
  function syncCollapse(parts) {
    var body = parts.body;
    var more = parts.more;
    if (!body || !more || body.scrollHeight == null) { return; }
    if (body.scrollHeight > (body.clientHeight || 0) + 2) {
      more.hidden = false;
      more.onclick = function () {
        var folded = body.classList.toggle("ap-folded");
        more.textContent = folded ? "展开" : "收起";
        if (parts.onResize) { parts.onResize(); }
      };
    }
  }

  /* 造一张卡：返回 {node, parts}（parts 留作薄更新，不整卡重画） */
  function renderCard(doc, approval, ctx) {
    var card = node(doc, "div", "approval-card");
    card.setAttribute("data-approval-id", str(approval && approval.approval_id));

    var head = node(doc, "div", "ap-head");
    head.appendChild(node(doc, "span", "ap-lock", "🔐"));
    head.appendChild(node(doc, "span", "ap-title", cardTitle(approval)));
    var risk = node(doc, "span", "ap-risk", "");
    head.appendChild(risk);

    var body = node(doc, "div", "ap-body ap-folded", str(approval && approval.body));
    var more = node(doc, "button", "ap-more", "展开");
    more.type = "button";
    more.hidden = true;

    var actions = node(doc, "div", "ap-actions");
    var foot = node(doc, "div", "ap-foot");
    var countdown = node(doc, "span", "ap-countdown", "");
    var by = shortWho(approval && approval.agent_uid, ctx.viewerUid);
    var who = node(doc, "span", "ap-who", by ? "由 " + by + " 申请" : "");
    foot.appendChild(countdown);
    foot.appendChild(who);

    var state = node(doc, "div", "ap-state", "");
    state.setAttribute("aria-live", "polite");
    state.hidden = true;

    card.appendChild(head);
    card.appendChild(body);
    card.appendChild(more);
    card.appendChild(actions);
    card.appendChild(foot);
    card.appendChild(state);

    var parts = {
      body: body, more: more, actions: actions, buttons: [],
      foot: foot, countdown: countdown, state: state, risk: risk, busy: false
    };
    setChoices(doc, parts, approval, ctx);
    paint(card, parts, approval, ctx);
    return { node: card, parts: parts };
  }

  /* ── 控制器：一次会话一份 ─────────────────────────────────── */

  /* opts:
       mount        卡片容器（聊天列表）
       document     可选，默认全局 document（单测塞假的）
       viewerUid    function() → 当前登录者 uid（把 decided_by 显示成「我」）
       listUrl      function(conversationId, status) → GET 地址
       resolveUrl   string POST 地址
       headers      function() → 额外请求头（CSRF）
       onError      function(text) 失败提示（宿主决定怎么显示）
       onLayout     function() 卡片增删后回调（嵌入窗据此重报高度）
       now          function() → 毫秒（单测注入） */
  function create(opts) {
    var doc = opts.document || (g && g.document);
    var mount = opts.mount;
    var cards = Object.create(null);
    var order = [];
    var cid = "";
    var skew = 0;
    var timer = null;

    function now() { return opts.now ? opts.now() : Date.now(); }
    function headers() { return opts.headers ? opts.headers() : {}; }
    function fail(text) { if (opts.onError) { opts.onError(text); } }
    function layout() { if (opts.onLayout) { opts.onLayout(); } }

    function ctxFor(approval) {
      return {
        viewerUid: opts.viewerUid ? opts.viewerUid() : "",
        now: now,
        skew: skew,
        onChoice: function (choice) { resolve(approval, choice); }
      };
    }

    function setBusy(entry, on) {
      entry.parts.busy = !!on;
      paint(entry.node, entry.parts, entry.approval, ctxFor(entry.approval));
    }

    function applyDecision(approvalId, patch) {
      var entry = cards[approvalId];
      if (!entry) { return; }
      var next = {};
      for (var key in entry.approval) { next[key] = entry.approval[key]; }
      ["status", "choice", "decided_by", "decided_by_name", "decided_at"].forEach(function (k) {
        if (patch && patch[k]) { next[k] = patch[k]; }
      });
      entry.approval = next;
      setBusy(entry, false);
      layout();
    }

    var resolve = function (approval, choice) {
      var id = str(approval && approval.approval_id);
      var entry = cards[id];
      if (!entry || entry.parts.busy) { return; }
      // 立刻禁用：一次决策只发一个请求（重复点击不发第二次）
      setBusy(entry, true);
      var payload = {
        conversation_id: str(approval.conversation_id) || cid,
        approval_id: id,
        choice: choice
      };
      var opts2 = {
        method: "POST",
        headers: Object.assign({ "content-type": "application/json" }, headers()),
        body: JSON.stringify(payload)
      };
      fetch(opts.resolveUrl, opts2)
        .then(function (res) {
          return res.json().catch(function () { return {}; }).then(function (data) {
            return { status: res.status, ok: res.ok, data: data || {} };
          });
        })
        .then(function (r) {
          if (r.ok && r.data.ok) {
            applyDecision(id, r.data);
            return;
          }
          // 409 已决议 / 410 已过期：服务端的结论原样画上去（不猜、不重试）
          if (r.status === 409 || r.status === 410) {
            applyDecision(id, r.data);
            return;
          }
          setBusy(entry, false);
          fail(r.data.error || ("处理失败（" + r.status + "）"));
        })
        .catch(function (err) {
          setBusy(entry, false);
          fail("处理失败：" + ((err && err.message) || err));
        });
    };

    function addCard(approval) {
      var ctl = renderCard(doc, approval, ctxFor(approval));
      ctl.parts.onResize = layout;
      cards[approval.approval_id] = { approval: approval, node: ctl.node, parts: ctl.parts };
      order.push(approval.approval_id);
      // 时间轴锚定：卡片属于「申请发生的那一刻」，不是永远待在列表末尾。
      // 锚点由外壳给（它才知道消息节点），这里只管插；没有锚点就追加。
      var anchor = null;
      try {
        anchor = (typeof opts.anchorFor === "function") ? opts.anchorFor(approval.created_at) : null;
      } catch (err) {
        anchor = null;
      }
      if (anchor && typeof mount.insertBefore === "function") {
        mount.insertBefore(ctl.node, anchor);
      } else {
        mount.appendChild(ctl.node);
      }
      syncCollapse(ctl.parts);
      layout();
    }

    function refresh() {
      if (!mount || !cid) { return Promise.resolve(); }
      var url = opts.listUrl(cid, "");
      return fetch(url, { headers: headers() })
        .then(function (res) {
          return res.json().catch(function () { return {}; });
        })
        .then(function (data) {
          if (!data || !data.ok) { return; }
          var serverNow = parseLocal(data.server_now);
          if (serverNow) { skew = serverNow - now(); }   // 倒计时按服务端时钟
          var list = data.approvals || [];
          for (var i = list.length - 1; i >= 0; i--) {   // 服务端新的在前 ⇒ 反着追加
            var ap = list[i];
            if (!ap || !ap.approval_id) { continue; }
            var entry = cards[ap.approval_id];
            if (!entry) {
              addCard(ap);
              continue;
            }
            if (str(ap.status) !== str(entry.approval.status)
              || str(ap.decided_at) !== str(entry.approval.decided_at)
              || str(ap.decided_by_name) !== str(entry.approval.decided_by_name)) {
              var wasBusy = entry.parts.busy;
              entry.approval = ap;
              paint(entry.node, entry.parts, ap, ctxFor(ap));
              setBusy(entry, wasBusy);
            }
          }
        })
        .catch(function () { /* 拉不到就等下一轮；卡片停在最后一次真源 */ });
    }

    function tick() {
      for (var i = 0; i < order.length; i++) {
        var entry = cards[order[i]];
        if (!entry || str(entry.approval.status) !== "pending") { continue; }
        paint(entry.node, entry.parts, entry.approval, ctxFor(entry.approval));
      }
    }

    function reset() {
      for (var i = 0; i < order.length; i++) {
        var entry = cards[order[i]];
        if (entry && entry.node && entry.node.parentNode) { entry.node.parentNode.removeChild(entry.node); }
      }
      cards = Object.create(null);
      order = [];
      cid = "";
      skew = 0;
      layout();
    }

    function setConversation(conversationId) {
      var next = str(conversationId);
      if (next === cid) { return; }
      reset();
      cid = next;
      if (cid) { refresh(); }
    }

    if (g && g.setInterval && timer === null) {
      timer = g.setInterval(tick, 1000);   // 倒计时每秒走一格（不请求服务端）
    }

    return {
      setConversation: setConversation,
      refresh: refresh,
      tick: tick,
      reset: reset,
      count: function () { return order.length; }
    };
  }

  var api = {
    parseLocal: parseLocal,
    remainingSeconds: remainingSeconds,
    countdownText: countdownText,
    statusOf: statusOf,
    riskLabel: riskLabel,
    normalizeActions: normalizeActions,
    decisionText: decisionText,
    shortWho: shortWho,
    maskWho: maskWho,
    actionLabel: actionLabel,
    cardTitle: cardTitle,
    renderCard: renderCard,
    create: create
  };

  g.ShellApprovals = api;
  if (typeof module !== "undefined" && module.exports) { module.exports = api; }
}(typeof window !== "undefined" ? window : this));
