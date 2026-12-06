"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const applicationBase = new URL("./", document.currentScript.src);
  let session = null;
  let busy = false;
  let redirecting = false;

  function showError(message) {
    $("login-error").textContent = message;
    $("login-error").hidden = false;
  }
  function updateControls() {
    const unavailable = busy || !session?.configured;
    for (const id of ["login-username", "login-password", "password-visibility", "login-submit"]) $(id).disabled = unavailable;
    $("login-submit-label").textContent = busy ? "正在登录…" : !session ? "等待连接" : !session.configured ? "请先初始化账号" : "登录管理后台";
    $("login-submit").classList.toggle("is-loading", busy);
  }
  async function request(path, body) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 12000);
    try {
      const options = { cache: "no-store", credentials: "same-origin", signal: controller.signal };
      if (body !== undefined) {
        options.method = "POST";
        options.headers = { "Content-Type": "application/json", "X-CSRF-Token": session?.csrfToken || "" };
        options.body = JSON.stringify(body);
      }
      const response = await fetch(new URL(path.replace(/^\/+/, ""), applicationBase), options);
      const data = await response.json();
      if (!response.ok) {
        const error = new Error(data.error || `请求失败（${response.status}）`);
        error.status = response.status;
        throw error;
      }
      return data;
    } finally { clearTimeout(timer); }
  }
  function enterDashboard() {
    redirecting = true;
    $("login-password").value = "";
    window.location.reload();
  }
  async function loadSession() {
    $("retry-session-button").hidden = true;
    $("login-error").hidden = true;
    $("login-submit-label").textContent = "正在连接…";
    try {
      session = await request("api/auth/session");
      if (session.authenticated) { enterDashboard(); return; }
      $("setup-message").hidden = session.configured;
      $("login-form").hidden = !session.configured;
      if (!session.configured) {
        $("retry-session-button").textContent = "已完成初始化，刷新状态";
        $("retry-session-button").hidden = false;
      }
      updateControls();
      if (session.configured && !$("login-username").value) $("login-username").focus();
    } catch (error) {
      session = null;
      updateControls();
      showError(error.name === "AbortError" ? "连接超时，请检查服务状态后重新连接。" : "无法连接管理后台，请稍后重试。");
      $("retry-session-button").textContent = "重新连接";
      $("retry-session-button").hidden = false;
    }
  }
  $("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy || !session?.configured || redirecting) return;
    busy = true;
    updateControls();
    $("login-error").hidden = true;
    try {
      session = await request("api/auth/login", { username: $("login-username").value.trim(), password: $("login-password").value });
      enterDashboard();
    } catch (error) {
      showError(error.name === "AbortError" ? "登录请求超时，请重新尝试。" : error.message);
      $("login-password").value = "";
    } finally {
      busy = false;
      if (!redirecting) { updateControls(); $("login-password").focus(); }
    }
  });
  $("password-visibility").addEventListener("click", () => {
    const showing = $("login-password").type === "password";
    $("login-password").type = showing ? "text" : "password";
    $("password-visibility").textContent = showing ? "隐藏" : "显示";
    $("password-visibility").setAttribute("aria-label", showing ? "隐藏密码" : "显示密码");
    $("password-visibility").setAttribute("aria-pressed", String(showing));
  });
  $("retry-session-button").addEventListener("click", () => { void loadSession(); });
  $("login-location").textContent = window.location.host;
  $("login-location").title = window.location.host + window.location.pathname;
  void loadSession();
})();
