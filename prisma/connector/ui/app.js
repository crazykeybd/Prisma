(function () {
  "use strict";

  var api = window.prismaConnector;
  var state = {
    profiles: [],
    currentProfile: null,
    hasPassword: false,
    hasPassphrase: false,
    canSaveSecrets: true,
    connectedUrl: "",
    busy: false,
    toastTimer: null,
  };

  var els = {};

  function $(id) {
    return document.getElementById(id);
  }

  function cacheElements() {
    [
      "profileSelect",
      "btnNew",
      "btnImport",
      "btnExport",
      "btnDelete",
      "connectionForm",
      "profileName",
      "host",
      "sshPort",
      "username",
      "authPassword",
      "authPrivateKey",
      "passwordGroup",
      "password",
      "passwordSaved",
      "togglePassword",
      "privateKeyGroup",
      "privateKeyPath",
      "btnBrowseKey",
      "passphrase",
      "passphraseSaved",
      "togglePassphrase",
      "remotePort",
      "localPort",
      "autoReconnect",
      "savePassword",
      "safeStorageHint",
      "btnConnect",
      "btnTest",
      "btnSave",
      "connectedCard",
      "connectionSummary",
      "localUrl",
      "btnCopyUrl",
      "btnOpenRemote",
      "btnOpenBrowser",
      "btnDisconnect",
      "logList",
      "btnOpenLogs",
      "btnClearLogs",
      "statusPill",
      "statusText",
      "profileHint",
      "notice",
      "toast",
      "platformLabel",
      "versionLabel",
    ].forEach(function (id) {
      els[id] = $(id);
    });
  }

  function bindEvents() {
    els.connectionForm.addEventListener("submit", handleConnect);
    els.btnTest.addEventListener("click", handleTest);
    els.btnSave.addEventListener("click", handleSave);
    els.btnNew.addEventListener("click", handleNew);
    els.btnDelete.addEventListener("click", handleDelete);
    els.btnImport.addEventListener("click", handleImport);
    els.btnExport.addEventListener("click", handleExport);
    els.profileSelect.addEventListener("change", handleProfileChange);
    els.authPassword.addEventListener("change", syncAuthMode);
    els.authPrivateKey.addEventListener("change", syncAuthMode);
    els.btnBrowseKey.addEventListener("click", handleBrowseKey);
    els.togglePassword.addEventListener("click", function () {
      togglePasswordField(els.password, els.togglePassword);
    });
    els.togglePassphrase.addEventListener("click", function () {
      togglePasswordField(els.passphrase, els.togglePassphrase);
    });
    els.btnOpenRemote.addEventListener("click", function () {
      safeInvoke(api.openRemote, [], "无法打开 Prisma 窗口");
    });
    els.btnOpenBrowser.addEventListener("click", function () {
      if (!state.connectedUrl) return;
      safeInvoke(api.openSystemBrowser, [state.connectedUrl], "无法打开系统浏览器");
    });
    els.btnDisconnect.addEventListener("click", handleDisconnect);
    els.btnCopyUrl.addEventListener("click", function () {
      if (!state.connectedUrl) return;
      safeInvoke(api.copyText, [state.connectedUrl], "复制失败");
      showToast("地址已复制");
    });
    els.btnOpenLogs.addEventListener("click", function () {
      safeInvoke(api.openLogs, [], "无法打开日志目录");
    });
    els.btnClearLogs.addEventListener("click", function () {
      els.logList.innerHTML = '<div class="log-empty">日志显示已清空。</div>';
    });

    api.onState(handleMainState);
    api.onLog(appendLog);
    api.onReload(function () {
      loadState(state.currentProfile ? state.currentProfile.id : "");
    });
  }

  function safeInvoke(fn, args, fallbackMessage) {
    if (!fn) {
      showToast(fallbackMessage || "功能不可用", true);
      return Promise.resolve(null);
    }
    return fn.apply(api, args || []).catch(function (error) {
      showToast(error && error.message ? error.message : fallbackMessage || String(error), true);
      return null;
    });
  }

  function setNotice(message, isError) {
    if (!message) {
      els.notice.hidden = true;
      els.notice.textContent = "";
      return;
    }
    els.notice.hidden = false;
    els.notice.textContent = message;
    els.notice.className = "notice" + (isError ? " error" : "");
  }

  function setStatus(kind, text) {
    var classes = {
      idle: "status-pill status-idle",
      working: "status-pill status-working",
      connected: "status-pill status-connected",
      error: "status-pill status-error",
    };
    els.statusPill.className = classes[kind] || classes.idle;
    els.statusText.textContent = text;
  }

  function setBusy(busy, statusText) {
    state.busy = Boolean(busy);
    document.body.classList.toggle("busy", state.busy);
    [
      els.btnConnect,
      els.btnTest,
      els.btnSave,
      els.btnNew,
      els.btnDelete,
      els.btnImport,
      els.btnExport,
      els.btnBrowseKey,
    ].forEach(function (button) {
      if (!button) return;
      if (button === els.btnDelete) {
        button.disabled = state.busy || !profileIsSaved();
      } else {
        button.disabled = state.busy;
      }
    });
    if (state.busy && statusText) setStatus("working", statusText);
  }

  function showToast(message, isError) {
    if (state.toastTimer) clearTimeout(state.toastTimer);
    els.toast.hidden = false;
    els.toast.className = "toast" + (isError ? " error" : "");
    els.toast.textContent = message;
    state.toastTimer = setTimeout(function () {
      els.toast.hidden = true;
    }, isError ? 6000 : 3000);
  }

  function formatTime(value) {
    var date = value ? new Date(value) : new Date();
    if (isNaN(date.getTime())) return "--:--:--";
    return (
      String(date.getHours()).padStart(2, "0") +
      ":" +
      String(date.getMinutes()).padStart(2, "0") +
      ":" +
      String(date.getSeconds()).padStart(2, "0")
    );
  }

  function appendLog(entry) {
    if (!entry) return;
    var empty = els.logList.querySelector(".log-empty");
    if (empty) empty.remove();
    var row = document.createElement("div");
    var level = String(entry.level || "info").toLowerCase();
    row.className = "log-entry level-" + level;
    var time = document.createElement("time");
    time.textContent = formatTime(entry.time);
    var levelNode = document.createElement("span");
    levelNode.className = "level";
    levelNode.textContent = level;
    var message = document.createElement("span");
    message.className = "message";
    message.textContent = String(entry.message || "");
    row.appendChild(time);
    row.appendChild(levelNode);
    row.appendChild(message);
    els.logList.appendChild(row);
    while (els.logList.children.length > 200) {
      els.logList.removeChild(els.logList.firstChild);
    }
    els.logList.scrollTop = els.logList.scrollHeight;
  }

  function profileIsSaved() {
    if (!state.currentProfile) return false;
    return state.profiles.some(function (profile) {
      return profile.id === state.currentProfile.id;
    });
  }

  function renderProfileSelect() {
    var select = els.profileSelect;
    select.innerHTML = "";
    var current = state.currentProfile;
    var found = false;
    state.profiles.forEach(function (profile) {
      var option = document.createElement("option");
      option.value = profile.id;
      option.textContent = profile.name || profile.username + "@" + profile.host;
      select.appendChild(option);
      if (current && current.id === profile.id) found = true;
    });
    if (current && !found) {
      var draft = document.createElement("option");
      draft.value = current.id;
      draft.textContent = (current.name || "新连接") + "（未保存）";
      select.appendChild(draft);
    }
    if (current) select.value = current.id;
    els.btnDelete.disabled = state.busy || !profileIsSaved();
  }

  function fillProfile(profile, flags) {
    var info = flags || {};
    state.currentProfile = Object.assign({}, profile);
    state.hasPassword = Boolean(info.hasPassword || (profile && profile.hasPassword));
    state.hasPassphrase = Boolean(info.hasPassphrase || (profile && profile.hasPassphrase));

    els.profileName.value = profile.name || "";
    els.host.value = profile.host || "";
    els.sshPort.value = String(profile.sshPort || 22);
    els.username.value = profile.username || "";
    els.privateKeyPath.value = profile.privateKeyPath || "";
    els.remotePort.value = String(profile.remotePort || 18443);
    els.localPort.value = String(profile.localPort === 0 ? 0 : profile.localPort || 0);
    els.autoReconnect.checked = profile.autoReconnect !== false;
    els.savePassword.checked = profile.savePassword !== false;
    els.password.value = "";
    els.passphrase.value = "";

    if (profile.authMethod === "privateKey") {
      els.authPrivateKey.checked = true;
    } else {
      els.authPassword.checked = true;
    }

    els.password.placeholder = state.hasPassword
      ? "已安全保存；留空继续使用"
      : "输入 SSH 登录密码";
    els.passwordSaved.hidden = !state.hasPassword;
    els.passphrase.placeholder = state.hasPassphrase
      ? "已安全保存；留空继续使用"
      : "私钥没有口令时留空";
    els.passphraseSaved.hidden = !state.hasPassphrase;

    els.profileHint.textContent = profileIsSaved()
      ? "已保存配置：" + (profile.name || profile.host)
      : "新连接尚未保存，连接时可自动保存。";
    syncAuthMode();
    renderProfileSelect();
    updateSafeStorageState();
  }

  function updateSafeStorageState() {
    if (!state.canSaveSecrets) {
      els.savePassword.checked = false;
      els.savePassword.disabled = true;
      els.safeStorageHint.textContent =
        "当前系统未提供安全凭据存储，密码和私钥口令只在本次运行中保留，不写入磁盘。";
      els.safeStorageHint.className = "field-hint warning-text";
    } else {
      els.savePassword.disabled = false;
      els.safeStorageHint.textContent =
        "密码和私钥口令通过操作系统凭据保护，不会以明文写入配置文件。";
      els.safeStorageHint.className = "field-hint";
    }
  }

  function syncAuthMode() {
    var privateKey = els.authPrivateKey.checked;
    els.passwordGroup.hidden = privateKey;
    els.privateKeyGroup.hidden = !privateKey;
  }

  function togglePasswordField(input, button) {
    var reveal = input.type === "password";
    input.type = reveal ? "text" : "password";
    button.textContent = reveal ? "隐藏" : "显示";
  }

  function numberValue(input, fallback) {
    var value = Number(input.value);
    return Number.isInteger(value) && value >= 0 ? value : fallback;
  }

  function collectProfile() {
    var previous = state.currentProfile || {};
    var host = els.host.value.trim();
    var sshPort = numberValue(els.sshPort, 22);
    var remotePort = numberValue(els.remotePort, 18443);
    var hostChanged = host !== (previous.host || "") || sshPort !== (previous.sshPort || 22);
    var remoteChanged = remotePort !== (previous.remotePort || 18443);
    var username = els.username.value.trim();
    return {
      id: previous.id || "",
      name:
        els.profileName.value.trim() ||
        (username && host ? username + "@" + host : "新的连接"),
      host: host,
      sshPort: sshPort,
      username: username,
      authMethod: els.authPrivateKey.checked ? "privateKey" : "password",
      privateKeyPath: els.privateKeyPath.value.trim(),
      remotePort: remotePort,
      localPort: numberValue(els.localPort, 0),
      autoReconnect: els.autoReconnect.checked,
      savePassword: els.savePassword.checked,
      hostKeyFingerprint: hostChanged ? "" : previous.hostKeyFingerprint || "",
      tlsFingerprint: hostChanged || remoteChanged ? "" : previous.tlsFingerprint || "",
    };
  }

  function validateProfile(profile, forConnection) {
    if (!profile.host) {
      els.host.focus();
      return "请输入服务器地址";
    }
    if (profile.sshPort < 1 || profile.sshPort > 65535) {
      els.sshPort.focus();
      return "SSH 端口必须在 1 到 65535 之间";
    }
    if (!profile.username) {
      els.username.focus();
      return "请输入 SSH 账号";
    }
    if (profile.authMethod === "privateKey" && !profile.privateKeyPath) {
      els.privateKeyPath.focus();
      return "请选择 SSH 私钥文件";
    }
    if (
      forConnection &&
      profile.authMethod === "password" &&
      !els.password.value &&
      !state.hasPassword
    ) {
      els.password.focus();
      return "请输入 SSH 密码";
    }
    if (profile.remotePort < 1 || profile.remotePort > 65535) {
      els.remotePort.focus();
      return "Prisma 端口必须在 1 到 65535 之间";
    }
    if (profile.localPort !== 0 && (profile.localPort < 1 || profile.localPort > 65535)) {
      els.localPort.focus();
      return "本地端口必须为 0 或 1 到 65535";
    }
    return "";
  }

  function collectSecret() {
    var password = els.password.value;
    var passphrase = els.passphrase.value;
    return {
      password: password,
      passphrase: passphrase,
      passwordChanged: Boolean(password),
      passphraseChanged: Boolean(passphrase),
    };
  }

  async function loadState(preferredId) {
    var data = await api.getState();
    state.profiles = data.profiles || [];
    state.canSaveSecrets = data.canSaveSecrets !== false;
    var selectedId =
      preferredId ||
      (state.currentProfile && state.currentProfile.id) ||
      data.lastProfileId ||
      (state.profiles[0] && state.profiles[0].id) ||
      "";
    var profile = state.profiles.find(function (item) {
      return item.id === selectedId;
    });
    if (profile) {
      fillProfile(profile);
    } else if (!state.currentProfile) {
      var draft = await api.newProfile();
      fillProfile(draft);
    } else {
      renderProfileSelect();
      updateSafeStorageState();
    }
  }

  async function handleConnect(event) {
    event.preventDefault();
    if (state.busy) return;
    var profile = collectProfile();
    var validation = validateProfile(profile, true);
    if (validation) {
      showToast(validation, true);
      return;
    }
    setNotice("");
    setBusy(true, "正在连接");
    try {
      var result = await api.connect({ profile: profile, secret: collectSecret() });
      if (!result || !result.ok) {
        throw new Error((result && result.error) || "连接失败");
      }
      state.connectedUrl = result.url;
      showConnected(result);
      setStatus("connected", "已连接");
      setNotice("");
      await loadState(profile.id);
    } catch (error) {
      setStatus("error", "连接失败");
      setNotice(error.message || String(error), true);
      showToast(error.message || String(error), true);
    } finally {
      setBusy(false);
    }
  }

  async function handleTest() {
    if (state.busy) return;
    if (state.connectedUrl) {
      showToast("当前已经连接；如需测试新配置，请先断开连接", true);
      return;
    }
    var profile = collectProfile();
    var validation = validateProfile(profile, true);
    if (validation) {
      showToast(validation, true);
      return;
    }
    setNotice("");
    setBusy(true, "正在测试");
    try {
      var result = await api.test({ profile: profile, secret: collectSecret() });
      if (!result || !result.ok) {
        throw new Error((result && result.error) || "连接测试失败");
      }
      showToast("测试成功：SSH 隧道和 Prisma 服务均正常");
      setStatus("idle", "测试成功");
    } catch (error) {
      setStatus("error", "测试失败");
      setNotice(error.message || String(error), true);
      showToast(error.message || String(error), true);
    } finally {
      setBusy(false);
    }
  }

  async function handleSave() {
    if (state.busy) return;
    var profile = collectProfile();
    var validation = validateProfile(profile, false);
    if (validation) {
      showToast(validation, true);
      return;
    }
    setBusy(true);
    try {
      var result = await api.saveProfile({ profile: profile, secret: collectSecret() });
      if (!result || !result.ok) {
        throw new Error((result && result.error) || "保存失败");
      }
      state.currentProfile = result.profile;
      await loadState(result.profile.id);
      showToast("连接配置已保存");
    } catch (error) {
      showToast(error.message || String(error), true);
    } finally {
      setBusy(false);
    }
  }

  async function handleNew() {
    if (state.busy) return;
    var draft = await api.newProfile();
    state.currentProfile = draft;
    fillProfile(draft);
    els.host.focus();
  }

  async function handleDelete() {
    if (!profileIsSaved()) return;
    var name = state.currentProfile.name || state.currentProfile.host;
    if (!window.confirm("确定删除连接配置“" + name + "”吗？")) return;
    setBusy(true);
    try {
      var result = await api.deleteProfile(state.currentProfile.id);
      if (!result || !result.ok) throw new Error((result && result.error) || "删除失败");
      state.currentProfile = null;
      await loadState("");
      showToast("连接配置已删除");
    } catch (error) {
      showToast(error.message || String(error), true);
    } finally {
      setBusy(false);
    }
  }

  async function handleImport() {
    if (state.busy) return;
    setBusy(true);
    try {
      var result = await api.importProfile();
      if (!result || result.canceled) return;
      if (!result.ok) throw new Error(result.error || "导入失败");
      state.currentProfile = null;
      await loadState(result.profileId);
      showToast("连接配置已导入");
    } catch (error) {
      showToast(error.message || String(error), true);
    } finally {
      setBusy(false);
    }
  }

  async function handleExport() {
    if (state.busy) return;
    var profile = collectProfile();
    var validation = validateProfile(profile, false);
    if (validation) {
      showToast(validation, true);
      return;
    }
    setBusy(true);
    try {
      var result = await api.exportProfile(profile);
      if (!result || result.canceled) return;
      if (!result.ok) throw new Error(result.error || "导出失败");
      showToast("连接配置模板已导出");
    } catch (error) {
      showToast(error.message || String(error), true);
    } finally {
      setBusy(false);
    }
  }

  function handleProfileChange() {
    var profile = state.profiles.find(function (item) {
      return item.id === els.profileSelect.value;
    });
    if (profile) fillProfile(profile);
  }

  async function handleBrowseKey() {
    var filePath = await safeInvoke(api.choosePrivateKey, [], "无法选择私钥文件");
    if (filePath) els.privateKeyPath.value = filePath;
  }

  async function handleDisconnect() {
    await safeInvoke(api.disconnect, [], "断开连接失败");
  }

  function showConnected(info) {
    state.connectedUrl = info.url || state.connectedUrl;
    els.connectedCard.hidden = false;
    els.localUrl.textContent = state.connectedUrl;
    els.connectionSummary.textContent =
      "SSH 隧道和 Prisma 服务均正常。本地端口 " + (info.localPort || "自动") + "。";
  }

  function hideConnected() {
    els.connectedCard.hidden = true;
    state.connectedUrl = "";
  }

  function handleMainState(payload) {
    if (!payload) return;
    var message = payload.message || "";
    if (payload.state === "connected") {
      showConnected(payload);
      setStatus("connected", "已连接");
      setNotice("");
      if (message) showToast(message);
      return;
    }
    if (payload.state === "connecting") {
      setStatus("working", "正在连接");
      setNotice(message);
      return;
    }
    if (payload.state === "reconnecting") {
      setStatus("working", "正在重连");
      setNotice(message);
      if (state.connectedUrl) {
        els.connectionSummary.textContent = message;
      }
      return;
    }
    if (payload.state === "disconnected") {
      setStatus("error", "已断开");
      setNotice(message, true);
      hideConnected();
      return;
    }
    if (payload.state === "page_error") {
      setStatus("error", "页面加载失败");
      setNotice(message, true);
      if (state.connectedUrl) {
        els.connectionSummary.textContent = message;
      }
      if (message) showToast(message, true);
      return;
    }
    if (payload.state === "error") {
      setStatus("error", "连接失败");
      setNotice(message, true);
      if (message) showToast(message, true);
      hideConnected();
      return;
    }
    if (payload.state === "idle") {
      setStatus("idle", "未连接");
      if (message && message.indexOf("测试成功") === -1) {
        hideConnected();
        setNotice(message);
      }
    }
  }

  async function loadAppInfo() {
    try {
      var info = await api.appInfo();
      var platform = {
        win32: "Windows 桌面端",
        linux: "Linux 桌面端",
        darwin: "macOS 桌面端",
      }[info.platform] || "桌面端";
      els.platformLabel.textContent = platform;
      els.versionLabel.textContent = "v" + (info.version || "0.1.0");
      state.canSaveSecrets = info.canSaveSecrets !== false;
    } catch (_error) {
      // Version information is optional.
    }
  }

  async function init() {
    cacheElements();
    if (!api) {
      setNotice("连接器预加载脚本未加载，请重新安装应用。", true);
      return;
    }
    bindEvents();
    await loadAppInfo();
    try {
      await loadState("");
    } catch (error) {
      setNotice("初始化失败：" + (error.message || String(error)), true);
    }
    setStatus("idle", "未连接");
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
