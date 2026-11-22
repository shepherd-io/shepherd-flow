/* 平台壳：左页签 / 中对话 / 右面板。
   三件事：拉页签、切页签（换 SSE 会话）、发消息/看牧笛时间线。
   右栏是 iframe —— 垂类想换面板只换 iframe 的 src，壳不用改。 */

const tabsEl = document.getElementById('tabs');
const chat = document.getElementById('chat');
const modeBadge = document.getElementById('mode');
const chatTitle = document.getElementById('chat-title');
const panelTitleText = document.querySelector('#panel-title span');
const panel = document.getElementById('panel');
const form = document.getElementById('say-form');
const input = document.getElementById('say-input');

const KIND_LABEL = { agent: '智能体', im: '智能体', flute: '牧笛', vertical: '垂类' };

/* 手机：两级结构（会话列表 → 会话）。桌面端不用这套。 */
const mqMobile = window.matchMedia('(max-width: 900px)');
const backBtn = document.getElementById('back-btn');
const brandEl = document.getElementById('brand');
const topTitle = document.getElementById('top-title');
const panelColEl = document.getElementById('col-panel');

function isMobile() { return mqMobile.matches; }

function enterList() {
  if (!isMobile()) return;
  document.body.classList.add('mobile-list');
  document.body.classList.remove('mobile-chat');
  state.activeId = '';
  [...tabsEl.children].forEach((li) => li.classList.remove('active'));
  backBtn.hidden = true;
  brandEl.hidden = false;
  topTitle.hidden = true;
  if (panelColEl) panelColEl.classList.remove('open');
  chat.innerHTML = '';
  stopLive();
  modeBadge.textContent = '';
  modeBadge.hidden = true;
  const avatar = document.getElementById('avatar');
  if (avatar && currentUser) {
    avatar.textContent = (currentUser.username || '?').charAt(0);
    avatar.hidden = false;
  }
}

function enterChat(tab) {
  if (!isMobile()) return;
  document.body.classList.remove('mobile-list');
  document.body.classList.add('mobile-chat');
  backBtn.hidden = false;
  brandEl.hidden = true;
  topTitle.hidden = false;
  topTitle.textContent = tab.title;
  if (panelColEl) panelColEl.classList.remove('open');
  modeBadge.hidden = false;
  const avatar = document.getElementById('avatar');
  if (avatar) avatar.hidden = true;
}
const PLACEHOLDER = {
  agent: '对牧羊人说点什么…',
  im: '说点什么…',
  flute: '牧笛通道：当前只读（人类身份发送待接入）',
  vertical: '垂类面板…',
};

const state = {
  tabs: [], activeId: '', es: null, timer: null, lastStory: null,
  // 当前打开的一对一会话：conversation_id / 已渲染到的 seq / 已见过的 msg_id
  im: { uid: '', cid: '', seq: 0, seen: new Set(), polling: false },
};
let currentUser = null;
let imMode = false;

function csrfToken() {
  const hit = document.cookie.split('; ').find((c) => c.startsWith('sh_csrf='));
  return hit ? decodeURIComponent(hit.split('=').slice(1).join('=')) : '';
}

function needLogin(res) {
  if (res.status === 401) { location.href = 'login'; return true; }
  return false;
}

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

function scrollDown() { chat.scrollTop = chat.scrollHeight; }

function shortTime(raw) {
  const s = String(raw || '');
  const m = s.match(/(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/);
  if (!m) return '';
  const today = new Date();
  const sameDay = Number(m[2]) === today.getMonth() + 1 && Number(m[3]) === today.getDate();
  return sameDay ? `${m[4]}:${m[5]}` : `${m[2]}-${m[3]}`;
}

function note(text, isError) {
  chat.appendChild(el('div', isError ? 'op err' : 'op', text));
  scrollDown();
}

function bubble(who, text, mine) {
  const n = el('div', mine ? 'msg me' : 'msg');
  n.appendChild(el('span', 'meta', who));
  n.appendChild(document.createTextNode(text));
  chat.appendChild(n);
  scrollDown();
  return n;
}

function shortLabel(name, id) {
  return (name && name !== id) ? name : shortSender(id);
}

function shortSender(id) {
  if (!id) return '?';
  const tail = String(id).split(':').pop();
  return tail.replace(/-sheep$/, '羊').replace(/^shepherd-/, '');
}

/* ── 页签 ───────────────────────────────────────────── */

async function loadTabs() {
  const res = await fetch('api/tabs');
  if (needLogin(res)) return;
  state.tabs = await res.json();

  tabsEl.innerHTML = '';
  imMode = state.tabs.some((t) => t.kind === 'im');
  document.body.classList.toggle('im-mode', imMode);
  state.tabs.forEach((t) => {
    const li = el('li', 'tab');
    li.dataset.id = t.id;
    if (t.kind === 'im') li.dataset.online = t.online ? '1' : '0';

    const head = el('div', 'tab-head');
    if (t.kind === 'im') {
      // 在线绿点 / 离线灰点：联系人列表一眼看出谁在
      const dot = el('span', 'dot');
      dot.title = t.online ? '在线' : '离线（消息会补达）';
      head.appendChild(dot);
    }
    head.appendChild(el('span', 'tab-title', t.title));
    head.appendChild(el('span', 'tab-kind', KIND_LABEL[t.kind] || t.kind));
    li.appendChild(head);

    if (t.last) {
      const sum = el('div', 'tab-last', String(t.last).replace(/\s+/g, ' ').slice(0, 60));
      if (t.last_at) sum.appendChild(el('span', 'tab-time', shortTime(t.last_at)));
      li.appendChild(sum);
    }

    li.addEventListener('click', () => activate(t.id));
    tabsEl.appendChild(li);
  });

  if (isMobile()) {
    enterList();                       // 手机上先给会话列表，不自动进会话
  } else if (state.tabs.length) {
    activate(state.tabs[0].id);
  }
}

function activate(id) {
  const tab = state.tabs.find((t) => t.id === id);
  if (!tab) return;

  state.activeId = id;
  [...tabsEl.children].forEach((li) => li.classList.toggle('active', li.dataset.id === id));

  chatTitle.textContent = tab.title;
  if (panelTitleText) panelTitleText.textContent = tab.kind === 'vertical' ? '垂类面板' : '当前 Story';

  const src = tab.panel || 'panel/default.html';
  if (panel.getAttribute('src') !== src) panel.setAttribute('src', src);

  chat.innerHTML = '';
  state.lastStory = null;
  pushContext();

  enterChat(tab);

  stopLive();
  if (tab.kind === 'im') startIm(tab);
  else if (tab.kind === 'flute') startFlute(tab);
  else startChat(tab);
}

function pushContext() {
  const tab = state.tabs.find((t) => t.id === state.activeId);
  if (!tab || !panel.contentWindow) return;
  panel.contentWindow.postMessage({ type: 'context', payload: { tab, active: state.activeId } }, '*');
  if (state.lastStory) panel.contentWindow.postMessage({ type: 'story', payload: state.lastStory }, '*');
}

panel.addEventListener('load', pushContext);

window.addEventListener('message', (ev) => {
  const msg = ev.data;
  if (!msg) return;
  if (msg.type === 'activate' && msg.tabId) activate(msg.tabId);
  if (msg.type === 'ready') pushContext();
});

/* ── 直连智能体：SSE ─────────────────────────────────── */

function stopLive() {
  if (state.es) { state.es.close(); state.es = null; }
  if (state.timer) { clearInterval(state.timer); state.timer = null; }
}

async function startChat(tab) {
  input.disabled = false;
  input.placeholder = PLACEHOLDER.agent;
  modeBadge.textContent = '连接中…';

  await loadHistory(tab);

  const es = new EventSource(`events?session=${encodeURIComponent(tab.id)}`);
  state.es = es;
  setTimeout(() => { chat.scrollTop = chat.scrollHeight; }, 60);

  es.onopen = () => { modeBadge.textContent = '实时连接已建立'; };
  es.onerror = () => { modeBadge.textContent = '断开，自动重连中…'; };

  es.onmessage = (ev) => {
    let m;
    try { m = JSON.parse(ev.data); } catch { return; }
    if (m.tab && m.tab !== state.activeId) return;

    switch (m.type) {
      case 'message': bubble(m.who || '牧羊人', m.text || ''); break;
      case 'delta':   bubble('牧羊人', m.text || ''); break;
      case 'typing':  modeBadge.textContent = m.state === 'start' ? '思考中…' : '实时连接已建立'; break;
      case 'story':
        state.lastStory = m.story;
        if (panel.contentWindow) panel.contentWindow.postMessage({ type: 'story', payload: m.story }, '*');
        break;
      case 'error':   note(m.text || '未知错误', true); break;
      case 'done':    modeBadge.textContent = '实时连接已建立'; break;
    }
  };
}

/* ── 历史：进会话时把之前的对话补回来 ─────────────────── */

async function loadHistory(tab) {
  try {
    const res = await fetch(`api/history?tab=${encodeURIComponent(tab.id)}&limit=80`);
    if (needLogin(res)) return;
    const data = await res.json();
    if (!data.ok) return;
    (data.messages || []).forEach((m) => {
      const mine = m.role === 'user';
      bubble(mine ? '我' : (tab.title || '牧羊人'), m.content || '', mine);
    });
    scrollDown();
  } catch {
    /* 历史读不到不影响新消息 */
  }
}

/* ── 牧笛通道：只读时间线（轮询）────────────────────── */

function startFlute(tab) {
  input.disabled = true;
  input.placeholder = PLACEHOLDER.flute;
  modeBadge.textContent = '牧笛 · 只读';

  if (!tab.channel) {
    note(tab.error || '牧笛通道未就绪', true);
    return;
  }

  let rendered = '';
  const tick = async () => {
    try {
      const res = await fetch(`api/flute/messages?channel=${encodeURIComponent(tab.channel)}&limit=50`);
      if (needLogin(res)) return;
      const data = await res.json();
      if (!data.ok) { note(data.error || '读取失败', true); return; }

      const sig = data.messages.map((m) => m.id).join(',');
      if (sig === rendered) return;
      rendered = sig;

      chat.innerHTML = '';
      if (!data.messages.length) { note('这个通道还没有消息'); return; }
      data.messages.forEach((m) => {
        const item = el('div', 'a2a');
        item.dataset.type = m.msg_type || 'chat';
        const row = el('div', 'row');
        row.appendChild(el('span', 'from', shortLabel(m.sender_name, m.sender)));
        if (m.to) { row.appendChild(el('span', null, '→')); row.appendChild(el('span', 'to', shortSender(m.to))); }
        row.appendChild(el('span', 'type', (m.msg_type || '').toUpperCase()));
        if (m.created_at) row.appendChild(el('span', 'type', m.created_at.slice(11, 16)));
        item.appendChild(row);
        item.appendChild(el('div', 'body', m.text));
        chat.appendChild(item);
      });
      scrollDown();
      modeBadge.textContent = `牧笛 · ${data.messages.length} 条`;
    } catch (err) {
      note(`读取失败：${err}`, true);
    }
  };

  tick();
  state.timer = setInterval(tick, 2500);
}

/* ── 一对一会话（牧笛 IM）：历史 + 3 秒增量轮询 ───────── */

const IM_POLL_MS = 3000;

function imReset() {
  state.im = { uid: '', cid: '', seq: 0, seen: new Set() };
  if (imApprovals) imApprovals.reset();   // 切会话：旧会话的卡片不能留在页面上
}

/* ── 授权卡片（设计 approval.md §11.4）────────────────
   授权是服务端对象、不是一条消息：状态以 GET ?status= 为真源，进入会话拉一次、
   每轮轮询顺带刷新；按钮文案全部来自 actions（这里不写死任何决策文案）。 */
const imApprovals = window.ShellApprovals ? window.ShellApprovals.create({
  mount: chat,
  viewerUid: () => (currentUser && currentUser.uid) || '',
  listUrl: (cid) => `api/im/approvals?conversation_id=${encodeURIComponent(cid)}`,
  resolveUrl: 'api/im/approvals/resolve',
  headers: () => ({ 'x-csrf-token': csrfToken() }),
  // 卡片落在申请发生的那一刻，不跟到最后一条消息后面。
  anchorFor: (createdAt) => {
    if (!createdAt) return null;
    const nodes = chat.querySelectorAll('.im-msg[data-created-at]');
    for (const n of nodes) {
      const ts = n.getAttribute('data-created-at');
      if (ts && ts > createdAt) return n;
    }
    return null;
  },
  onError: (text) => note(text, true),
  onLayout: () => {
    // 只在本来就贴着底部时跟随；往上翻历史的人不该被拽回来
    if (chat.scrollHeight - chat.scrollTop - chat.clientHeight < 80) scrollDown();
  },
}) : null;

function imMessageNode(m, tab) {
  const mine = !!(m.sender_uid && currentUser && m.sender_uid === currentUser.uid);
  const n = bubble(mine ? '我' : (m.sender_handle || tab.title), m.content || '', mine);
  if (n) {
    // 时间轴锚点：授权卡按 created_at 插到「第一条比它新的消息」之前。
    // 字符串比较即可 —— `YYYY-MM-DD HH:MM:SS` 定长零填充，字典序 = 时间序。
    if (m.created_at) n.setAttribute('data-created-at', m.created_at);
    n.classList.add('im-msg');
  }
  return n;
}

/* 同一条消息只画一次：乐观插入与轮询/回包靠 msg_id 去重 */
function imAppend(m, tab) {
  const key = m.msg_id || ('seq:' + m.seq);
  if (key && state.im.seen.has(key)) return false;
  if (key) state.im.seen.add(key);
  if (typeof m.seq === 'number' && m.seq > state.im.seq) state.im.seq = m.seq;
  imMessageNode(m, tab);
  return true;
}

async function imLoad(tab) {
  imReset();
  state.im.uid = tab.uid;
  if (tab.error || !tab.uid) {
    input.disabled = true;
    modeBadge.textContent = '未绑定';
    note(tab.error || '这个联系人没有牧笛 uid', true);
    return;
  }
  input.disabled = false;
  input.placeholder = PLACEHOLDER.im;
  modeBadge.textContent = tab.online ? '在线' : '离线 · 消息会补达';

  try {
    const res = await fetch(`api/im/conversations/${encodeURIComponent(tab.uid)}?limit=80`);
    if (needLogin(res)) return;
    const data = await res.json();
    if (!data.ok) { note(data.error || '会话读取失败', true); return; }
    state.im.cid = data.conversation_id || '';
    state.im.seq = data.last_seq || 0;
    (data.messages || []).forEach((m) => imAppend(m, tab));
    if (!(data.messages || []).length) note('还没有消息，说第一句吧');
    // 会话说得出来才可能有待决授权：拉一次卡片（状态真源在服务端）
    if (imApprovals) imApprovals.setConversation(state.im.cid);
  } catch (err) {
    note(`会话读取失败：${err}`, true);
  }
  scrollDown();
}

async function imTick(tab) {
  if (!state.im.cid) return;                          // 会话要等第一条消息才建出来
  if (document.visibilityState !== 'visible') return;  // 页面不可见不轮询
  try {
    const res = await fetch(
      `api/im/messages?conversation_id=${encodeURIComponent(state.im.cid)}&after_seq=${state.im.seq}&limit=50`
    );
    if (needLogin(res)) return;
    const data = await res.json();
    if (!data.ok) return;
    (data.messages || []).forEach((m) => imAppend(m, tab));
    if (imApprovals) imApprovals.refresh();   // 顺带刷卡片：新申请/别处决策都要跟上
  } catch { /* 下一轮再试，不打扰用户 */ }
}

function startIm(tab) {
  imLoad(tab);
  state.timer = setInterval(() => imTick(tab), IM_POLL_MS);
}

/* 发送：先乐观插入，再等回包；失败要说清楚（503 = 该账号未绑定牧笛身份） */
async function sendIm(tab, text) {
  const clientMsgId = (window.crypto && crypto.randomUUID)
    ? crypto.randomUUID()
    : `${Date.now()}${Math.random().toString(16).slice(2)}`;
  imAppend({ msg_id: clientMsgId, seq: 0, sender_uid: (currentUser && currentUser.uid) || '', content: text }, tab);

  input.value = '';
  autoGrow();

  try {
    const res = await fetch('api/im/messages', {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-csrf-token': csrfToken() },
      body: JSON.stringify({
        to: tab.uid,
        content: text,
        client_msg_id: clientMsgId,
        conversation_id: state.im.cid || undefined,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      note(`发送失败 HTTP ${res.status}${data.error ? '：' + data.error : ''}`, true);
      return;
    }
    if (data.conversation_id) state.im.cid = data.conversation_id;
    const msg = data.message || {};
    if (msg.msg_id) state.im.seen.add(msg.msg_id);
    if (typeof msg.seq === 'number' && msg.seq > state.im.seq) state.im.seq = msg.seq;
  } catch (err) {
    note(`发送失败：${err}`, true);
  }
}

/* ── 发送（仅直连智能体页签）────────────────────────── */

/* iOS 键盘高度：让输入区跟着键盘上移，而不是被盖住 */
if (window.visualViewport) {
  const syncViewport = () => {
    document.documentElement.style.setProperty('--vvh', `${window.visualViewport.height}px`);
  };
  window.visualViewport.addEventListener('resize', syncViewport);
  window.visualViewport.addEventListener('scroll', syncViewport);
  syncViewport();
}

/* 输入框自适应高度（最多 5 行左右） */
function autoGrow() {
  if (!input || input.tagName !== 'TEXTAREA') return;
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 132) + 'px';
}

if (input) {
  input.addEventListener('input', autoGrow);
  input.addEventListener('keydown', (ev) => {
    // 回车发送，Shift+回车换行；中文输入法组字中不拦
    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
      ev.preventDefault();
      form.requestSubmit();
    }
  });
}

form.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const text = input.value.trim();
  if (!text) return;

  const tab = state.tabs.find((t) => t.id === state.activeId);
  if (!tab) return;
  // 一对一会话：走牧笛（以登录者 uid 署名）
  if (tab.kind === 'im') {
    if (input.disabled) return;
    await sendIm(tab, text);
    return;
  }
  if (tab.kind === 'flute') return;

  const mine = el('div', 'msg me');
  mine.appendChild(el('span', 'meta', '我'));
  mine.appendChild(document.createTextNode(text));
  chat.appendChild(mine);
  scrollDown();

  input.value = '';
  autoGrow();

  try {
    const res = await fetch('say', {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-csrf-token': csrfToken() },
      body: JSON.stringify({ text, tab: state.activeId, session: state.activeId }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      note(`上行失败 HTTP ${res.status}${err.error ? '：' + err.error : ''}`, true);
    }
  } catch (err) {
    note(`上行失败：${err}`, true);
  }
});

/* ── 账户 ───────────────────────────────────────────── */

async function loadMe() {
  const who = document.getElementById('who');
  const logout = document.getElementById('logout');
  try {
    const res = await fetch('api/me');
    if (needLogin(res)) return;
    const data = await res.json();
    if (data.user) {
      currentUser = data.user;
      who.textContent = data.user.username;
      logout.hidden = false;
      if (document.body.classList.contains('mobile-list')) {
        const avatar = document.getElementById('avatar');
        if (avatar) { avatar.textContent = (data.user.username || '?').charAt(0); avatar.hidden = false; }
      }
    }
  } catch { /* 顶部显示失败不影响聊天 */ }

  logout.addEventListener('click', async () => {
    await fetch('api/logout', { method: 'POST', headers: { 'x-csrf-token': csrfToken() } });
    location.href = 'login';
  });
}

/* ── 手机：右栏抽屉 ───────────────────────────────── */

const panelCol = document.getElementById('col-panel');
const panelToggle = document.getElementById('panel-toggle');
const panelClose = document.getElementById('panel-close');

if (backBtn) backBtn.addEventListener('click', enterList);
if (panelToggle) panelToggle.addEventListener('click', () => {
  // 双栏 IM 形态下，桌面的「面板」是把右栏收/放出来（不挤掉会话）
  if (!isMobile() && document.body.classList.contains('im-mode')) {
    document.body.classList.toggle('im-panel');
    return;
  }
  panelCol.classList.toggle('open');
});
if (panelClose) panelClose.addEventListener('click', () => panelCol.classList.remove('open'));

/* 横竖屏 / 窗口变化：回到对应结构 */
mqMobile.addEventListener('change', (ev) => {
  document.body.classList.remove('mobile-list', 'mobile-chat');
  if (backBtn) backBtn.hidden = true;
  if (brandEl) brandEl.hidden = false;
  if (topTitle) topTitle.hidden = true;
  if (ev.matches) {
    enterList();
  } else if (state.tabs.length) {
    activate(state.tabs[0].id);
  }
});

loadMe();
loadTabs();
