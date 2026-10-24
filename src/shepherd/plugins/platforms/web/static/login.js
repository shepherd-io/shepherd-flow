/* 登录页：两种模式 —— 已有口令登录 / 首次设置口令。 */
const err = document.getElementById('err');
const loginForm = document.getElementById('login-form');
const setupForm = document.getElementById('setup-form');
const tabLogin = document.getElementById('tab-login');
const tabSetup = document.getElementById('tab-setup');

function go() {
  const next = new URLSearchParams(location.search).get('next');
  location.replace(next && next.startsWith('/') ? next : '/');
}

function show(mode) {
  const isSetup = mode === 'setup';
  loginForm.hidden = isSetup;
  setupForm.hidden = !isSetup;
  tabLogin.classList.toggle('active', !isSetup);
  tabSetup.classList.toggle('active', isSetup);
  err.textContent = '';
  (isSetup ? document.getElementById('setup-username') : document.getElementById('username')).focus();
}

tabLogin.addEventListener('click', () => show('login'));
tabSetup.addEventListener('click', () => show('setup'));

async function post(url, body) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  return { res, data: await res.json().catch(() => ({})) };
}

loginForm.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  err.textContent = '';
  const btn = loginForm.querySelector('button');
  btn.disabled = true;
  try {
    const { res, data } = await post('/api/login', {
      username: document.getElementById('username').value.trim(),
      password: document.getElementById('password').value,
    });
    if (!res.ok || !data.ok) {
      err.textContent = data.error || `登录失败（HTTP ${res.status}）`;
      btn.disabled = false;
      return;
    }
    go();
  } catch (e) {
    err.textContent = `网络错误：${e}`;
    btn.disabled = false;
  }
});

setupForm.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  err.textContent = '';

  const p1 = document.getElementById('new-password').value;
  const p2 = document.getElementById('new-password2').value;
  if (p1 !== p2) {
    err.textContent = '两次新口令不一致';
    return;
  }

  const btn = setupForm.querySelector('button');
  btn.disabled = true;
  try {
    const { res, data } = await post('/api/setup', {
      username: document.getElementById('setup-username').value.trim(),
      setup_code: document.getElementById('setup-code').value.trim(),
      new_password: p1,
    });
    if (!res.ok || !data.ok) {
      err.textContent = data.error || `设置失败（HTTP ${res.status}）`;
      btn.disabled = false;
      return;
    }
    go();
  } catch (e) {
    err.textContent = `网络错误：${e}`;
    btn.disabled = false;
  }
});
