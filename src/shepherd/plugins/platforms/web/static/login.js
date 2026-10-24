/* 登录页：只做一件事 —— 换 cookie，然后回到原来要去的页面。 */
const form = document.getElementById('login-form');
const err = document.getElementById('err');
const submit = document.getElementById('submit');

form.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  err.textContent = '';
  submit.disabled = true;

  const body = {
    username: document.getElementById('username').value.trim(),
    password: document.getElementById('password').value,
  };

  try {
    const res = await fetch('/api/login', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));

    if (!res.ok || !data.ok) {
      err.textContent = data.error || `登录失败（HTTP ${res.status}）`;
      submit.disabled = false;
      return;
    }

    const next = new URLSearchParams(location.search).get('next');
    location.replace(next && next.startsWith('/') ? next : '/');
  } catch (e) {
    err.textContent = `网络错误：${e}`;
    submit.disabled = false;
  }
});
