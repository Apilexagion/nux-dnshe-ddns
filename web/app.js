"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const applicationBase = new URL("./", document.currentScript.src);
  const svgNS = "http://www.w3.org/2000/svg";
  const clockFormatter = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  const dateFormatter = new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit" });
  const numberFormatter = new Intl.NumberFormat("zh-CN");
  let state = null;
  let connected = false;
  let dirty = false;
  let filter = "all";
  let logPage = 1;
  let logPageSize = 5;
  let clockOffset = 0;
  let requestVersion = 0;
  let logSignature = "";
  let toastTimer;
  let authSession = null;
  let accountDirty = false;
  let redirecting = false;
  const busy = { save: false, toggle: false, update: false, refresh: false, account: false, logout: false, session: false };
  const formFields = ["domain", "recordType", "addressSource", "manualIp", "hostInterfaceIndex", "hostSuffixOrigin", "intervalMinutes"];
  const sourceLabels = { host: "Windows 宿主机 IPv6", public: "自动获取公网 IP", manual: "手动指定 IP 地址" };

  function now() { return Date.now() / 1000 + clockOffset; }
  function clock(at) { return at ? clockFormatter.format(new Date(at * 1000)) : "—"; }
  function date(at) { return at ? dateFormatter.format(new Date(at * 1000)) : "—"; }
  function countdown(seconds) {
    const value = Math.max(0, Math.ceil(seconds));
    const hours = Math.floor(value / 3600);
    const minutes = Math.floor((value % 3600) / 60);
    const remaining = value % 60;
    if (hours) return `${hours} 小时 ${minutes} 分`;
    return `${String(minutes).padStart(2, "0")}:${String(remaining).padStart(2, "0")}`;
  }
  function relative(at) {
    if (!at) return "尚无记录";
    const seconds = Math.max(0, Math.floor(now() - at));
    if (seconds < 10) return "刚刚";
    if (seconds < 60) return `${seconds} 秒前`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
    return `${Math.floor(seconds / 86400)} 天前`;
  }
  function text(id, value) { $(id).textContent = value; }
  function toast(message, error = false) {
    clearTimeout(toastTimer);
    text("toast", message);
    $("toast").classList.toggle("error", error);
    $("toast").hidden = false;
    toastTimer = setTimeout(() => { $("toast").hidden = true; }, error ? 6500 : 4000);
  }
  function icon(name) {
    const svg = document.createElementNS(svgNS, "svg");
    svg.classList.add("icon");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(svgNS, "use");
    use.setAttribute("href", `#i-${name}`);
    svg.append(use);
    return svg;
  }
  function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) node.textContent = value;
    return node;
  }

  async function api(path, body) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 12000);
    try {
      const options = { signal: controller.signal, cache: "no-store", credentials: "same-origin" };
      if (body !== undefined) {
        options.method = "POST";
        options.headers = { "Content-Type": "application/json", "X-CSRF-Token": authSession?.csrfToken || "" };
        options.body = JSON.stringify(body);
      }
      const response = await fetch(new URL(path.replace(/^\/+/, ""), applicationBase), options);
      if (response.status === 401) {
        returnToLogin();
        const error = new Error("登录已失效，请重新登录");
        error.redirected = true;
        throw error;
      }
      const data = await response.json();
      if (!response.ok) {
        const error = new Error(data.error || `请求失败（${response.status}）`);
        error.status = response.status;
        error.retryAfter = data.retryAfter;
        throw error;
      }
      return data;
    } finally { clearTimeout(timer); }
  }

  function setConnection(value) {
    connected = value;
    $("connection").classList.toggle("offline", !value);
    text("connection-label", value ? "服务已连接" : "连接已中断");
    $("offline-banner").hidden = value;
    tick();
  }
  function applyStatus(data) {
    state = data;
    clockOffset = data.serverTime - Date.now() / 1000;
    setConnection(true);
    text("domain-name", data.domain || "等待配置域名");
    text("record-type", data.recordType);
    const source = data.host.source || data.config.addressSource;
    text("address-label", `${source === "host" ? "宿主机" : "公网"} ${data.recordType === "A" ? "IPv4" : "IPv6"}`);
    text("host-ip", data.host.ip || (source === "public" ? "执行更新时自动获取" : "尚未取得有效 IP 地址"));
    text("auto-description", data.config.enabled ? `每 ${data.config.intervalMinutes} 分钟自动检查` : "自动更新已暂停");
    const tokenBadge = $("token-badge");
    tokenBadge.className = `badge ${data.tokenConfigured ? "badge-success" : "badge-error"}`;
    tokenBadge.textContent = data.tokenConfigured ? "已配置" : "未配置";
    tokenBadge.title = "保存后不回显令牌，输入框留空将保留现有令牌";
    text("total-count", numberFormatter.format(data.summary.total));
    text("failure-count", numberFormatter.format(data.summary.failures));
    text("success-rate", data.summary.total ? `${Math.round(data.summary.successes / data.summary.total * 100)}%` : "—");
    text("last-success", data.summary.lastSuccess ? clock(data.summary.lastSuccess.at) : "等待更新");
    text("address-source", sourceLabels[source] || source || "—");
    text("host-interface", source === "host" ? data.host.interfaceIndex ? `网卡 ${data.host.interfaceIndex}` : "自动选择" : "不适用");
    text("record-detail", `${data.recordType} / ${data.recordType === "A" ? "IPv4" : "IPv6"}`);
    text("enabled-status", data.config.enabled ? "已启用" : "已暂停");
    $("enabled-status").classList.toggle("enabled", data.config.enabled);
    text("toggle-button", data.config.enabled ? "暂停自动更新" : "恢复自动更新");
    if (!dirty) {
      fillForm(data.config);
      text("config-status", "配置已保存");
      $("config-status").className = "form-status";
    }
    text("last-refresh", `最近同步 ${clock(data.serverTime)}`);
    renderLogs();
    tick();
  }

  async function refreshStatus({ manual = false } = {}) {
    if (redirecting) return;
    if (!authSession?.authenticated) { await initializeSession(); return; }
    const version = ++requestVersion;
    if (manual) { busy.refresh = true; $("refresh-button").classList.add("spinning"); $("refresh-button").disabled = true; }
    try {
      const data = await api("/api/status");
      if (version !== requestVersion) return;
      applyStatus(data);
      if (manual) toast("运行状态已刷新");
    } catch (error) {
      if (error.redirected) return;
      if (version !== requestVersion) return;
      setConnection(false);
      if (manual) toast(error.name === "AbortError" ? "连接超时，请稍后重试" : "无法读取后台状态，请检查容器是否运行", true);
    } finally {
      if (manual) { busy.refresh = false; $("refresh-button").classList.remove("spinning"); $("refresh-button").disabled = false; }
    }
  }

  function tick() {
    if (!state) return;
    const time = now();
    const source = state.host.source || state.config.addressSource;
    const age = state.host.updatedAt ? Math.max(0, time - state.host.updatedAt) : null;
    const staleAfter = state.host.staleAfterSeconds;
    const ready = Boolean(state.host.ready && (source !== "host" || (age !== null && age <= (staleAfter ?? 180))));
    const configured = Boolean(state.domain && state.tokenConfigured);
    const running = state.scheduler.running || busy.update;
    const cooldown = Math.max(0, (state.scheduler.cooldownUntil || 0) - time);
    let serviceLabel = "自动更新中";
    let severity = "";
    if (!connected) { serviceLabel = "连接中断"; severity = "error"; }
    else if (!configured) { serviceLabel = "等待完成配置"; severity = "warning"; }
    else if (!ready) { serviceLabel = "需要检查地址"; severity = "error"; }
    else if (running) { serviceLabel = "正在更新"; }
    else if (!state.config.enabled) { serviceLabel = "自动更新已暂停"; severity = "warning"; }
    else if (state.summary.lastAttempt && !state.summary.lastAttempt.success) { serviceLabel = "最近更新失败"; severity = "warning"; }
    text("service-status", serviceLabel);
    $("service-badge").className = `badge badge-glass ${severity}`;
    text("last-success-note", state.summary.lastSuccess ? `${relative(state.summary.lastSuccess.at)} · ${date(state.summary.lastSuccess.at)}` : "服务执行成功后显示");
    if (running) { text("next-update", "正在执行"); text("next-update-note", "完成后自动安排下一次"); }
    else if (!state.config.enabled) { text("next-update", "已暂停"); text("next-update-note", "仍可按需手动更新"); }
    else if (state.scheduler.nextRunAt) {
      const remaining = state.scheduler.nextRunAt - time;
      text("next-update", remaining <= 0 ? "即将执行" : countdown(remaining));
      text("next-update-note", `计划时间 ${clock(state.scheduler.nextRunAt)}`);
    } else { text("next-update", "等待计划"); text("next-update-note", `每 ${state.config.intervalMinutes} 分钟检查一次`); }
    text("host-updated", state.host.updatedAt ? `${clock(state.host.updatedAt)} · ${relative(state.host.updatedAt)}` : source === "public" ? "执行更新时获取" : source === "manual" ? "由配置指定" : "暂无采集记录");
    const hostStatus = $("host-status-icon").parentElement;
    hostStatus.classList.toggle("error", !ready);
    text("host-status", ready ? source === "public" ? "自动获取已就绪" : "IP 地址已就绪" : "地址尚未就绪");
    let hostDescription;
    let hostNote;
    if (source === "public") {
      hostDescription = "执行更新时检测当前公网地址";
      hostNote = "公网地址在每次执行时获取。确保容器具有对应 IP 协议的互联网连接，获取失败时不会更新解析。";
    } else if (source === "manual") {
      hostDescription = ready ? "使用已保存的公网 IP 地址" : "请填写有效且类型匹配的公网 IP";
      hostNote = "更新将提交配置中指定的 IP。地址变化后，请在解析配置中修改并保存。";
    } else {
      hostDescription = ready ? `公网 IPv6 已就绪 · ${Math.floor(age)} 秒前刷新` : state.host.updatedAt ? "地址不可用或已过期，等待采集恢复" : "尚未收到 Windows 宿主机地址";
      hostNote = "Windows 地址采集任务每分钟刷新 IPv6；超过 3 分钟未刷新时，暂停提交。网卡索引与地址分配方式需匹配宿主机。";
    }
    text("host-status-description", hostDescription);
    text("host-note", state.host.error || hostNote);
    $("update-button").disabled = !connected || !ready || !configured || running || cooldown > 0;
    $("update-button").classList.toggle("is-loading", running);
    text("update-label", running ? "正在更新" : "立即更新");
    let updateHint = source === "public" ? "自动获取公网地址后提交" : "提交当前配置的 IP 地址";
    if (!connected) updateHint = "等待后台连接恢复";
    else if (!configured) updateHint = "请先保存域名与 DDNS 专用令牌";
    else if (!ready) updateHint = "等待有效的公网 IP 地址";
    else if (running) updateHint = "请求处理中，结果将自动显示";
    else if (cooldown > 0) updateHint = `${countdown(cooldown)} 后可再次更新`;
    text("update-hint", updateHint);
    $("toggle-button").disabled = !connected || busy.toggle || busy.save;
    $("save-button").disabled = !connected || !dirty || busy.save || busy.toggle;
    $("reset-button").disabled = busy.save;
    for (const input of document.querySelectorAll("#configuration-form input, #configuration-form select, [data-interval]")) input.disabled = busy.save;
    $("host-source-option").disabled = $("record-type-input").value === "A";
  }

  function renderLogs(force = false) {
    if (!state) return;
    const logs = Array.isArray(state.logs) ? state.logs : [];
    const filtered = logs.filter((entry) => filter === "all" || (filter === "success" ? entry.success : !entry.success));
    const pageCount = Math.max(1, Math.ceil(filtered.length / logPageSize));
    logPage = Math.min(logPage, pageCount);
    const signature = JSON.stringify([filter, logPage, logPageSize, logs]);
    if (!force && signature === logSignature) return;
    logSignature = signature;
    text("log-count", numberFormatter.format(logs.length));
    const offset = (logPage - 1) * logPageSize;
    const visible = filtered.slice(offset, offset + logPageSize);
    text("log-range", filtered.length ? `共 ${numberFormatter.format(filtered.length)} 条 · 第 ${offset + 1}–${offset + visible.length} 条` : "共 0 条");
    $("log-previous").disabled = logPage === 1;
    $("log-next").disabled = logPage === pageCount;
    const pages = document.createDocumentFragment();
    const pageNumbers = pageCount <= 7 ? Array.from({ length: pageCount }, (_, index) => index + 1)
      : [...new Set([1, Math.max(2, logPage - 1), logPage, Math.min(pageCount - 1, logPage + 1), pageCount])].sort((a, b) => a - b);
    let previousPage = 0;
    for (const page of pageNumbers) {
      if (page - previousPage > 1) {
        const ellipsis = element("span", "pagination-ellipsis", "…");
        ellipsis.setAttribute("aria-hidden", "true");
        pages.append(ellipsis);
      }
      const button = element("button", "pagination-button", String(page));
      button.type = "button";
      button.dataset.logPage = String(page);
      button.setAttribute("aria-label", `第 ${page} 页`);
      if (page === logPage) button.setAttribute("aria-current", "page");
      button.disabled = !filtered.length;
      pages.append(button);
      previousPage = page;
    }
    const focusedPage = document.activeElement?.closest("[data-log-page]")?.dataset.logPage;
    $("log-pages").replaceChildren(pages);
    if (focusedPage) {
      const focusTarget = $("log-pages").querySelector(`[data-log-page="${focusedPage}"]`) || $("log-pages").querySelector('[aria-current="page"]');
      focusTarget?.focus({ preventScroll: true });
    }
    $("empty-logs").hidden = visible.length > 0;
    text("empty-title", logs.length ? "没有符合条件的记录" : "暂无更新记录");
    text("empty-description", logs.length ? "切换筛选条件，查看其他更新记录。" : "服务执行更新后，结果会自动显示在这里。");
    const fragment = document.createDocumentFragment();
    for (const entry of visible) {
      const row = document.createElement("tr");
      const timeCell = element("td", "log-date", clock(entry.at));
      timeCell.append(element("span", "", date(entry.at)));
      const statusCell = document.createElement("td");
      const badge = element("span", `badge ${entry.success ? "badge-success" : "badge-error"}`);
      badge.append(icon(entry.success ? "check" : "info"), document.createTextNode(entry.success ? "成功" : "失败"));
      statusCell.append(badge);
      const triggerCell = document.createElement("td");
      const triggerLabel = element("span", "trigger-label");
      triggerLabel.append(icon(entry.trigger === "manual" ? "refresh" : "clock"), document.createTextNode(entry.trigger === "manual" ? "手动更新" : "自动更新"));
      triggerCell.append(triggerLabel);
      const resultCell = document.createElement("td");
      const resultHeading = element("div", "result-heading");
      const address = element("span", "result-ip", entry.ip || "未提交地址");
      address.title = address.textContent;
      resultHeading.append(address);
      if (entry.domain || entry.recordType) {
        const record = element("span", "result-record", [entry.domain, entry.recordType].filter(Boolean).join(" · "));
        record.title = record.textContent;
        resultHeading.append(record);
      }
      resultCell.append(resultHeading);
      const message = entry.status === "nochg" ? "地址未变化，解析保持一致" : entry.status === "good" ? "解析记录已更新" : entry.message || (entry.success ? "更新已完成" : "更新失败，请检查配置");
      const resultMessage = element("span", `result-message${entry.success ? "" : " error"}`, message);
      resultMessage.title = message;
      resultCell.append(resultMessage);
      const duration = Number(entry.durationMs);
      const hasDuration = entry.durationMs !== null && entry.durationMs !== undefined && Number.isFinite(duration);
      const durationCell = element("td", "", hasDuration ? duration >= 1000 ? `${(duration / 1000).toFixed(1)} s` : `${Math.round(duration)} ms` : "—");
      row.append(timeCell, statusCell, triggerCell, resultCell, durationCell);
      fragment.append(row);
    }
    $("log-body").replaceChildren(fragment);
  }

  function updatePresets() {
    for (const button of document.querySelectorAll("[data-interval]")) {
      const active = Number(button.dataset.interval) === Number($("interval-input").value);
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    }
  }
  function readForm() {
    return {
      domain: $("domain-field").value.trim(),
      recordType: $("record-type-input").value,
      addressSource: $("address-source-input").value,
      manualIp: $("manual-ip-input").value.trim(),
      hostInterfaceIndex: Number($("host-interface-input").value),
      hostSuffixOrigin: $("host-suffix-input").value,
      intervalMinutes: Number($("interval-input").value),
    };
  }
  function fillForm(config) {
    $("domain-field").value = config.domain || "";
    $("record-type-input").value = config.recordType || "AAAA";
    $("address-source-input").value = config.addressSource || "public";
    $("manual-ip-input").value = config.manualIp || "";
    $("host-interface-input").value = config.hostInterfaceIndex ?? 0;
    $("host-suffix-input").value = config.hostSuffixOrigin || "Dhcp";
    $("interval-input").value = config.intervalMinutes;
    updateSourceControls();
    updatePresets();
  }
  function identityChanged() {
    return Boolean(state && ($("domain-field").value.trim().toLowerCase().replace(/[.]$/, "") !== (state.config.domain || "").toLowerCase().replace(/[.]$/, "") || $("record-type-input").value !== state.config.recordType));
  }
  function updateSourceControls() {
    const isIPv4 = $("record-type-input").value === "A";
    $("host-source-option").disabled = isIPv4;
    if (isIPv4 && $("address-source-input").value === "host") $("address-source-input").value = "public";
    const source = $("address-source-input").value;
    $("manual-ip-group").hidden = source !== "manual";
    $("manual-ip-input").required = source === "manual";
    $("host-settings-group").hidden = source !== "host";
    $("host-interface-input").required = source === "host";
    const descriptions = {
      public: "每次执行更新时，获取当前网络的公网地址。IPv6 需要容器具备 IPv6 出站连接。",
      host: "首次使用需在 Windows 执行 Start-IPv6.ps1 安装采集任务。网卡配置保存后一分钟内自动应用，仅支持 AAAA 记录。",
      manual: "始终提交指定的公网 IP，适合固定地址或手动管理场景。",
    };
    text("source-help", descriptions[source]);
    const needsToken = Boolean(state?.tokenConfigured && identityChanged());
    $("token-identity-note").hidden = !needsToken;
    $("token-input").required = needsToken;
    $("token-input").setAttribute("aria-describedby", needsToken ? "token-help token-identity-note" : "token-help");
  }
  function markDirty() {
    updateSourceControls();
    const draft = readForm();
    dirty = !state || formFields.some((field) => draft[field] !== state.config[field]) || $("token-input").value.length > 0;
    text("config-status", dirty ? "配置尚未保存" : "配置已保存");
    $("config-status").className = `form-status${dirty ? " dirty" : ""}`;
    $("reset-button").hidden = !dirty;
    updatePresets();
    tick();
  }
  async function writeConfig(config, kind) {
    ++requestVersion;
    busy[kind] = true;
    tick();
    if (kind === "save") text("save-button", "正在保存…");
    try {
      const data = await api("/api/config", config);
      if (kind === "save") {
        $("token-input").value = "";
        dirty = false;
        $("reset-button").hidden = true;
      }
      applyStatus(data);
      toast(kind === "save" ? data.config.enabled ? "解析配置已保存" : "解析配置已保存，可恢复自动更新" : data.config.enabled ? "自动更新已恢复" : "自动更新已暂停，仍可手动更新");
    } catch (error) {
      if (error.redirected) return;
      if (kind === "save") { text("config-status", "保存失败，请重试"); $("config-status").className = "form-status error"; }
      toast(error.name === "AbortError" ? "请求超时，请刷新状态后重试" : error.message, true);
    } finally {
      busy[kind] = false;
      if (kind === "save") { $("save-button").replaceChildren(document.createTextNode("保存配置"), icon("arrow")); }
      tick();
    }
  }

  function clearSensitiveDrafts() {
    for (const id of ["token-input", "current-password-input", "new-password-input", "confirm-password-input"]) $(id).value = "";
    dirty = false;
    accountDirty = false;
  }
  function returnToLogin() {
    if (redirecting) return;
    redirecting = true;
    clearSensitiveDrafts();
    authSession = null;
    window.location.reload();
  }
  function accountControls() {
    const unavailable = !authSession?.authenticated || busy.account || busy.logout || redirecting;
    for (const id of ["account-username-input", "current-password-input", "new-password-input", "confirm-password-input"]) $(id).disabled = unavailable;
    $("account-save-button").disabled = unavailable;
    $("logout-button").disabled = unavailable;
    $("account-save-button").classList.toggle("is-loading", busy.account);
  }
  function markAccountDirty() {
    accountDirty = $("account-username-input").value !== (authSession?.username || "") || ["current-password-input", "new-password-input", "confirm-password-input"].some((id) => $(id).value.length > 0);
    const newPassword = $("new-password-input").value;
    const confirmation = $("confirm-password-input").value;
    $("confirm-password-input").required = newPassword.length > 0;
    $("confirm-password-input").setCustomValidity(confirmation !== newPassword ? "两次输入的新密码不一致。" : "");
    $("account-error").hidden = true;
  }
  async function initializeSession() {
    if (busy.session || redirecting) return;
    busy.session = true;
    try {
      authSession = await api("api/auth/session");
      if (!authSession.authenticated) { returnToLogin(); return; }
      text("current-username", authSession.username);
      $("current-username").title = authSession.username;
      if (!accountDirty) $("account-username-input").value = authSession.username;
      accountControls();
      await refreshStatus();
    } catch (error) {
      if (!error.redirected) setConnection(false);
    } finally { busy.session = false; }
  }
  for (const id of ["account-username-input", "current-password-input", "new-password-input", "confirm-password-input"]) $(id).addEventListener("input", markAccountDirty);
  $("account-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!authSession?.authenticated || busy.account || busy.logout || redirecting) return;
    const username = $("account-username-input").value;
    const currentPassword = $("current-password-input").value;
    const newPassword = $("new-password-input").value;
    const confirmation = $("confirm-password-input").value;
    let validationError = "";
    if (!/^[A-Za-z0-9._-]{3,64}$/.test(username)) validationError = "用户名须为 3–64 个字母、数字、点、下划线或短横线。";
    else if (!currentPassword) validationError = "请输入当前密码以确认修改。";
    else if (newPassword && (newPassword.length < 6 || newPassword.length > 128)) validationError = "新密码长度须为 6–128 个字符。";
    else if (newPassword !== confirmation) validationError = "两次输入的新密码不一致。";
    if (validationError) { text("account-error", validationError); $("account-error").hidden = false; return; }
    busy.account = true;
    accountControls();
    $("account-error").hidden = true;
    $("account-save-button").replaceChildren(document.createTextNode("正在保存…"), icon("refresh"));
    try {
      await api("api/auth/account", { currentPassword, username, newPassword });
      clearSensitiveDrafts();
      returnToLogin();
    } catch (error) {
      if (error.redirected) return;
      text("account-error", error.name === "AbortError" ? "请求超时，请尝试重新登录后确认账号是否已变更。" : error.message);
      $("account-error").hidden = false;
      $("current-password-input").value = "";
    } finally {
      busy.account = false;
      $("account-save-button").replaceChildren(document.createTextNode("保存账号设置"), icon("arrow"));
      accountControls();
    }
  });
  $("logout-button").addEventListener("click", async () => {
    if (!authSession?.authenticated || busy.logout || busy.account || redirecting) return;
    busy.logout = true;
    accountControls();
    clearSensitiveDrafts();
    try {
      await api("api/auth/logout", {});
      returnToLogin();
    } catch (error) {
      if (!error.redirected) toast(error.name === "AbortError" ? "退出请求超时，请重试" : error.message, true);
    } finally { busy.logout = false; accountControls(); }
  });

  $("refresh-button").addEventListener("click", () => { void refreshStatus({ manual: true }); });
  for (const id of ["domain-field", "record-type-input", "address-source-input", "manual-ip-input", "host-interface-input", "host-suffix-input", "interval-input", "token-input"]) {
    $(id).addEventListener("input", markDirty);
  }
  for (const button of document.querySelectorAll("[data-interval]")) {
    button.addEventListener("click", () => { $("interval-input").value = button.dataset.interval; markDirty(); });
  }
  $("reset-button").addEventListener("click", () => {
    if (state) { $("token-input").value = ""; fillForm(state.config); markDirty(); }
  });
  $("configuration-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (!state || !connected || busy.save || busy.toggle) return;
    const draft = readForm();
    const intervalMinutes = draft.intervalMinutes;
    if (!Number.isInteger(intervalMinutes) || intervalMinutes < 5 || intervalMinutes > 1440) {
      $("interval-input").reportValidity();
      toast("更新间隔须为 5–1440 之间的整数", true);
      return;
    }
    if (draft.addressSource === "host" && (!Number.isInteger(draft.hostInterfaceIndex) || draft.hostInterfaceIndex < 0)) {
      toast("网卡索引须为大于或等于 0 的整数", true);
      return;
    }
    const payload = { enabled: state.config.enabled, ...draft };
    const token = $("token-input").value.trim();
    if (token) payload.token = token;
    void writeConfig(payload, "save");
  });
  $("toggle-button").addEventListener("click", () => {
    if (!state || !connected || busy.toggle || busy.save) return;
    if (!state.config.enabled && (!state.domain || !state.tokenConfigured)) {
      toast("请先在解析配置中保存域名与 DDNS 专用令牌", true);
      navigate("configuration");
      $(state.domain ? "token-input" : "domain-field").focus({ preventScroll: true });
      return;
    }
    void writeConfig({ enabled: !state.config.enabled }, "toggle");
  });
  $("update-button").addEventListener("click", async () => {
    if (!state || $("update-button").disabled) return;
    busy.update = true;
    tick();
    try {
      await api("/api/update", {});
      toast("更新任务已开始，结果将自动显示");
      await refreshStatus();
      setTimeout(() => { void refreshStatus(); }, 1500);
    } catch (error) {
      if (error.redirected) return;
      if (error.status === 429 && Number.isFinite(Number(error.retryAfter))) { state.scheduler.cooldownUntil = now() + Number(error.retryAfter); }
      toast(error.name === "AbortError" ? "请求超时，请刷新状态确认执行结果" : error.message, true);
    } finally { busy.update = false; tick(); }
  });
  for (const button of document.querySelectorAll("[data-filter]")) {
    button.addEventListener("click", () => {
      filter = button.dataset.filter;
      logPage = 1;
      for (const tab of document.querySelectorAll("[data-filter]")) {
        const active = tab === button;
        tab.classList.toggle("active", active);
        tab.setAttribute("aria-pressed", String(active));
      }
      renderLogs(true);
    });
  }
  $("log-page-size").addEventListener("change", () => {
    const size = Number($("log-page-size").value);
    if (![5, 10, 20].includes(size)) return;
    logPageSize = size;
    logPage = 1;
    renderLogs(true);
  });
  $("log-previous").addEventListener("click", () => {
    if ($("log-previous").disabled) return;
    logPage -= 1;
    renderLogs(true);
  });
  $("log-next").addEventListener("click", () => {
    if ($("log-next").disabled) return;
    logPage += 1;
    renderLogs(true);
  });
  $("log-pages").addEventListener("click", (event) => {
    const button = event.target.closest("[data-log-page]");
    if (!button || button.disabled) return;
    logPage = Number(button.dataset.logPage);
    renderLogs(true);
    $("log-pages").querySelector('[aria-current="page"]')?.focus({ preventScroll: true });
  });
  const navigation = [...document.querySelectorAll(".nav-link")];
  const routeLinks = [...document.querySelectorAll("[data-route]")];
  const routePages = [...document.querySelectorAll("[data-page]")];
  const routes = {
    overview: { title: "运行概览", eyebrow: "DYNAMIC DNS", description: "域名解析状态、自动更新与运行记录，尽在这里。" },
    configuration: { title: "解析配置", eyebrow: "DNS CONFIGURATION", description: "配置域名、专用令牌与地址来源，让解析自动保持同步。" },
    logs: { title: "更新日志", eyebrow: "UPDATE HISTORY", description: "查看每次更新结果，追踪地址变化与运行情况。" },
    account: { title: "账号设置", eyebrow: "ACCOUNT SECURITY", description: "管理后台登录账号与密码，安全访问你的控制台。" },
  };
  let activePage = null;
  function routeFromLocation() {
    const legacyRoute = window.location.hash.slice(1);
    if (Object.hasOwn(routes, legacyRoute)) return legacyRoute;
    const relativePath = window.location.pathname.startsWith(applicationBase.pathname)
      ? window.location.pathname.slice(applicationBase.pathname.length).replace(/^\/+|\/+$/g, "") : "";
    return Object.hasOwn(routes, relativePath) ? relativePath : "overview";
  }
  function navigate(page, { replace = false, syncUrl = true, scroll = true, focus = false } = {}) {
    if (!Object.hasOwn(routes, page)) page = "overview";
    if (activePage === "account" && page !== "account") {
      for (const id of ["current-password-input", "new-password-input", "confirm-password-input"]) $(id).value = "";
      markAccountDirty();
    }
    if (syncUrl) {
      const destination = new URL(page, applicationBase);
      destination.search = window.location.search;
      if (destination.href !== window.location.href) window.history[replace ? "replaceState" : "pushState"](null, "", destination);
    }
    activePage = page;
    for (const panel of routePages) panel.hidden = panel.dataset.page !== page;
    for (const link of navigation) {
      const active = link.dataset.route === page;
      link.classList.toggle("active", active);
      if (active) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    const route = routes[page];
    text("page-title", route.title);
    text("page-eyebrow", route.eyebrow);
    text("page-description", route.description);
    text("breadcrumb-page", route.title);
    document.title = `${route.title} · NUX DDNS`;
    if (scroll) window.scrollTo({ top: 0, behavior: "auto" });
    if (focus) $("page-title").focus({ preventScroll: true });
  }
  for (const link of routeLinks) {
    link.href = new URL(link.dataset.route, applicationBase).href;
    link.addEventListener("click", (event) => {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      navigate(link.dataset.route, { focus: true });
    });
  }
  window.addEventListener("popstate", () => navigate(routeFromLocation(), { syncUrl: false }));
  window.addEventListener("hashchange", () => {
    if (Object.hasOwn(routes, window.location.hash.slice(1))) navigate(routeFromLocation(), { replace: true });
  });
  navigate(routeFromLocation(), { replace: true, scroll: false });
  const localAccess = ["localhost", "127.0.0.1", "[::1]", "::1"].includes(window.location.hostname);
  text("console-location-label", localAccess ? "本机控制台" : "当前控制台");
  text("connection-address", window.location.host);
  $("connection-address").title = window.location.host + window.location.pathname;
  text("access-label", localAccess ? "LOCAL" : window.location.protocol === "https:" ? "HTTPS" : "HTTP");
  document.addEventListener("visibilitychange", () => { if (!document.hidden) void refreshStatus(); });
  window.addEventListener("online", () => { void refreshStatus(); });
  window.addEventListener("beforeunload", (event) => { if (!redirecting && (dirty || accountDirty)) { event.preventDefault(); event.returnValue = ""; } });
  setInterval(tick, 1000);
  setInterval(() => { if (!document.hidden && !busy.save && !busy.toggle && !busy.account && !busy.logout && !redirecting) void refreshStatus(); }, 5000);
  accountControls();
  void initializeSession();
})();
