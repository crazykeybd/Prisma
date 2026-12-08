"use strict";

const fs = require("fs");
const path = require("path");
const {
  app,
  BrowserWindow,
  clipboard,
  dialog,
  ipcMain,
  safeStorage,
  session,
  shell,
} = require("electron");
const {
  PROFILE_VERSION,
  defaultProfile,
  sanitizeProfile,
  publicProfile,
  connectionTemplate,
  parseProfileTemplate,
  normalizeFingerprint,
  newId,
} = require("./lib/profiles");
const { TunnelManager, TunnelError } = require("./lib/tunnel");
const {
  fingerprintFromElectronCertificate,
} = require("./lib/certificates");

app.setName("Prisma 连接器");
app.setAppUserModelId("com.prisma.connector");

if (process.platform === "linux" && process.env.PRISMA_CONNECTOR_SANDBOX !== "1") {
  app.commandLine.appendSwitch("no-sandbox");
  app.commandLine.appendSwitch("disable-gpu");
  app.commandLine.appendSwitch("disable-dev-shm-usage");
  app.disableHardwareAcceleration();
}

let mainWindow = null;
let remoteWindow = null;
let activeSession = null;
let quitting = false;
let storeCache = null;
let smokeResultFile = "";
let smokeScreenshotFile = "";

function appDataDir() {
  return app.getPath("userData");
}

function storeFile() {
  return path.join(appDataDir(), "connections.json");
}

function logFile() {
  return path.join(appDataDir(), "logs", "connector.log");
}

function ensureDirectories() {
  fs.mkdirSync(appDataDir(), { recursive: true });
  fs.mkdirSync(path.dirname(logFile()), { recursive: true });
}

function readStore() {
  if (storeCache) return storeCache;
  ensureDirectories();
  let parsed = null;
  try {
    parsed = JSON.parse(fs.readFileSync(storeFile(), "utf8"));
  } catch (_error) {
    parsed = null;
  }
  if (!parsed || parsed.version !== PROFILE_VERSION || !Array.isArray(parsed.profiles)) {
    parsed = {
      version: PROFILE_VERSION,
      lastProfileId: "",
      profiles: [],
    };
  }
  parsed.profiles = parsed.profiles
    .map((record) => {
      try {
        return {
          ...sanitizeProfile(record),
          secret: record && record.secret && typeof record.secret === "object"
            ? record.secret
            : {},
        };
      } catch (_error) {
        return null;
      }
    })
    .filter(Boolean);
  storeCache = parsed;
  return storeCache;
}

function writeStore(store) {
  ensureDirectories();
  const target = storeFile();
  const temporary = target + ".tmp-" + process.pid;
  fs.writeFileSync(temporary, JSON.stringify(store, null, 2), {
    encoding: "utf8",
    mode: 0o600,
  });
  fs.renameSync(temporary, target);
  try {
    fs.chmodSync(target, 0o600);
  } catch (_error) {
    // Windows does not apply POSIX modes.
  }
  storeCache = store;
}

function encryptionAvailable() {
  try {
    return safeStorage.isEncryptionAvailable();
  } catch (_error) {
    return false;
  }
}

function encryptSecret(value) {
  if (!value || !encryptionAvailable()) return "";
  try {
    return "v1:" + safeStorage.encryptString(String(value)).toString("base64");
  } catch (error) {
    appendLog({ level: "error", message: "保存凭据失败: " + error.message });
    return "";
  }
}

function decryptSecret(value) {
  if (!value || !String(value).startsWith("v1:") || !encryptionAvailable()) return "";
  try {
    const encrypted = Buffer.from(String(value).slice(3), "base64");
    return safeStorage.decryptString(encrypted);
  } catch (error) {
    appendLog({ level: "warning", message: "读取已保存凭据失败: " + error.message });
    return "";
  }
}

function appendLog(entry) {
  try {
    ensureDirectories();
    const line = JSON.stringify({
      time: entry.time || new Date().toISOString(),
      level: entry.level || "info",
      message: String(entry.message || ""),
    });
    fs.appendFileSync(logFile(), line + "\n", { encoding: "utf8", mode: 0o600 });
  } catch (_error) {
    // Logging must never break the UI.
  }
}

function send(channel, payload) {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  mainWindow.webContents.send(channel, payload);
}

function emitLog(entry) {
  const normalized = {
    time: entry.time || new Date().toISOString(),
    level: entry.level || "info",
    message: String(entry.message || ""),
  };
  appendLog(normalized);
  send("connector:log", normalized);
}

function broadcastState(state, extra) {
  send("connector:state", {
    state,
    time: new Date().toISOString(),
    ...(extra || {}),
  });
}

function publicRecord(record) {
  return {
    ...publicProfile(record),
    hasPassword: Boolean(record.secret && record.secret.password),
    hasPassphrase: Boolean(record.secret && record.secret.passphrase),
  };
}

function profilesState() {
  const store = readStore();
  return {
    profiles: store.profiles.map(publicRecord),
    lastProfileId: store.lastProfileId || "",
    canSaveSecrets: encryptionAvailable(),
  };
}

function findRecord(profileId) {
  return readStore().profiles.find((record) => record.id === profileId) || null;
}

function upsertProfilePayload(payload) {
  const store = readStore();
  const profile = sanitizeProfile(payload && payload.profile);
  const inputSecret = (payload && payload.secret) || {};
  const index = store.profiles.findIndex((record) => record.id === profile.id);
  const existing = index >= 0 ? store.profiles[index] : null;
  const storedSecret = existing && existing.secret ? { ...existing.secret } : {};
  const canEncrypt = encryptionAvailable();

  if (!profile.savePassword || !canEncrypt) {
    delete storedSecret.password;
    delete storedSecret.passphrase;
    if (!canEncrypt) profile.savePassword = false;
  } else {
    if (inputSecret.passwordChanged) {
      if (inputSecret.password) storedSecret.password = encryptSecret(inputSecret.password);
      else delete storedSecret.password;
    }
    if (inputSecret.passphraseChanged) {
      if (inputSecret.passphrase) {
        storedSecret.passphrase = encryptSecret(inputSecret.passphrase);
      } else {
        delete storedSecret.passphrase;
      }
    }
  }

  if (profile.authMethod === "password") delete storedSecret.passphrase;
  if (profile.authMethod === "privateKey") delete storedSecret.password;

  const record = { ...profile, secret: storedSecret };
  if (index >= 0) store.profiles[index] = record;
  else store.profiles.push(record);
  store.lastProfileId = profile.id;
  writeStore(store);
  return { record, canEncrypt };
}

function mergeProfileTrust(profileId, trust) {
  const store = readStore();
  const record = store.profiles.find((item) => item.id === profileId);
  if (!record) return;
  if (trust.hostKeyFingerprint) record.hostKeyFingerprint = trust.hostKeyFingerprint;
  if (trust.tlsFingerprint) record.tlsFingerprint = trust.tlsFingerprint;
  writeStore(store);
}

function credentialFromRecord(record, field) {
  if (!record || !record.secret) return "";
  return decryptSecret(record.secret[field]);
}

function prepareConnection(input) {
  const profile = sanitizeProfile(input && input.profile);
  const record = findRecord(profile.id);
  const inputSecret = (input && input.secret) || {};
  const savedPassword = credentialFromRecord(record, "password");
  const savedPassphrase = credentialFromRecord(record, "passphrase");
  const password = inputSecret.password ? String(inputSecret.password) : savedPassword;
  const passphrase = inputSecret.passphrase ? String(inputSecret.passphrase) : savedPassphrase;
  if (profile.authMethod === "password" && !password) {
    throw new Error("请输入 SSH 密码");
  }
  return {
    profile,
    record,
    secrets: { password, passphrase },
  };
}

async function askTrustHostKey(details) {
  const result = await dialog.showMessageBox(mainWindow, {
    type: "warning",
    title: "确认服务器身份",
    message: "首次连接 " + details.host + ":" + details.port,
    detail:
      "服务器 SSH 主机指纹：\n" +
      details.fingerprint +
      "\n\n请向服务器管理员核对。信任后，服务器指纹变化时连接会被阻止。",
    buttons: ["取消", "信任并连接"],
    defaultId: 1,
    cancelId: 0,
    noLink: true,
  });
  return result.response === 1;
}

async function askTrustChangedTls(details) {
  const result = await dialog.showMessageBox(mainWindow, {
    type: "warning",
    title: "Prisma 证书已变化",
    message: "服务器 " + details.host + " 的 Prisma HTTPS 证书指纹发生了变化",
    detail:
      "原指纹：\n" +
      details.previousFingerprint +
      "\n\n新指纹：\n" +
      details.fingerprint +
      "\n\n如果是服务器重装或管理员更换证书，可以继续；否则请取消并联系管理员。",
    buttons: ["取消", "信任新证书并连接"],
    defaultId: 0,
    cancelId: 0,
    noLink: true,
  });
  return result.response === 1;
}

function buildManager(profile, secrets) {
  const manager = new TunnelManager(profile, secrets, {
    onUnknownHostKey: askTrustHostKey,
    onTlsCertificateChanged: askTrustChangedTls,
  });
  manager.on("log", (entry) => emitLog(entry));
  manager.on("host-key-trusted", (fingerprint) => {
    mergeProfileTrust(manager.profile.id, { hostKeyFingerprint: fingerprint });
  });
  manager.on("tls-fingerprint", (fingerprint) => {
    mergeProfileTrust(manager.profile.id, { tlsFingerprint: fingerprint });
  });
  return manager;
}

async function connectProfile(input, options) {
  const settings = options || {};
  if (activeSession) stopActiveSession();
  const prepared = prepareConnection(input);
  if (prepared.profile.savePassword && !encryptionAvailable()) {
    prepared.profile.savePassword = false;
  }
  upsertProfilePayload({
    profile: prepared.profile,
    secret: {
      password: input && input.secret ? input.secret.password : "",
      passphrase: input && input.secret ? input.secret.passphrase : "",
      passwordChanged: Boolean(input && input.secret && input.secret.password),
      passphraseChanged: Boolean(input && input.secret && input.secret.passphrase),
    },
  });

  broadcastState("connecting", {
    message: "正在建立 SSH 隧道并检查 Prisma 服务...",
    profileId: prepared.profile.id,
  });

  const manager = buildManager(prepared.profile, prepared.secrets);
  const state = {
    manager,
    profile: prepared.profile,
    secrets: prepared.secrets,
    localPort: 0,
    reconnectAttempt: 0,
    reconnectTimer: null,
    stopped: false,
  };
  activeSession = state;

  try {
    const info = await manager.connect();
    state.profile = manager.profile;
    state.localPort = info.localPort;
    mergeProfileTrust(manager.profile.id, {
      hostKeyFingerprint: manager.profile.hostKeyFingerprint,
      tlsFingerprint: manager.profile.tlsFingerprint,
    });
    broadcastState("connected", {
      message: "已连接，Prisma 已打开",
      url: info.url,
      localPort: info.localPort,
      profileId: manager.profile.id,
      hostKeyFingerprint: manager.profile.hostKeyFingerprint,
      tlsFingerprint: manager.profile.tlsFingerprint,
    });
    if (settings.openRemote !== false) openRemoteWindow(info.url, manager.profile);
    return {
      ok: true,
      ...info,
      profile: publicRecord({
        ...manager.profile,
        secret: prepared.record ? prepared.record.secret : {},
      }),
    };
  } catch (error) {
    manager.close();
    if (activeSession === state) activeSession = null;
    const message = error instanceof TunnelError ? error.message : error.message || String(error);
    emitLog({ level: "error", message });
    broadcastState("error", {
      message,
      profileId: prepared.profile.id,
      code: error && error.code ? error.code : "connect_failed",
    });
    throw error;
  }
}

async function testConnection(input) {
  const prepared = prepareConnection(input);
  broadcastState("connecting", {
    message: "正在测试 SSH 隧道和 Prisma 服务...",
    profileId: prepared.profile.id,
  });
  const manager = buildManager(prepared.profile, prepared.secrets);
  try {
    const info = await manager.connect();
    mergeProfileTrust(manager.profile.id, {
      hostKeyFingerprint: manager.profile.hostKeyFingerprint,
      tlsFingerprint: manager.profile.tlsFingerprint,
    });
    broadcastState("idle", {
      message: "连接测试成功",
      profileId: manager.profile.id,
    });
    return { ok: true, ...info };
  } catch (error) {
    const message = error instanceof TunnelError ? error.message : error.message || String(error);
    broadcastState("error", {
      message,
      profileId: prepared.profile.id,
      code: error && error.code ? error.code : "test_failed",
    });
    throw error;
  } finally {
    manager.close();
  }
}

function stopActiveSession() {
  if (!activeSession) return;
  activeSession.stopped = true;
  if (activeSession.reconnectTimer) {
    clearTimeout(activeSession.reconnectTimer);
    activeSession.reconnectTimer = null;
  }
  try {
    activeSession.manager.close();
  } catch (_error) {
    // Best effort cleanup.
  }
  activeSession = null;
  if (remoteWindow && !remoteWindow.isDestroyed()) remoteWindow.close();
  remoteWindow = null;
  broadcastState("idle", { message: "已断开连接" });
}

function handleUnexpectedDisconnect(state, details) {
  emitLog({ level: "warning", message: details.message || "SSH 连接已断开" });
  try {
    state.manager.close();
  } catch (_error) {
    // Best effort cleanup.
  }
  state.manager = null;
  state.reconnectAttempt = 0;
  if (!state.profile.autoReconnect) {
    broadcastState("disconnected", {
      message: "SSH 连接已断开，请手动重新连接",
      profileId: state.profile.id,
    });
    return;
  }
  scheduleReconnect(state);
}

function scheduleReconnect(state) {
  if (!activeSession || activeSession !== state || state.stopped) return;
  state.reconnectAttempt += 1;
  if (state.reconnectAttempt > 8) {
    broadcastState("error", {
      message: "自动重连失败，请检查网络或手动重新连接",
      profileId: state.profile.id,
    });
    return;
  }
  const delay = Math.min(30000, 1500 * state.reconnectAttempt);
  broadcastState("reconnecting", {
    message:
      "SSH 连接已断开，将在 " +
      Math.round(delay / 1000) +
      " 秒后自动重连（第 " +
      state.reconnectAttempt +
      "/8 次）",
    profileId: state.profile.id,
  });
  state.reconnectTimer = setTimeout(async () => {
    state.reconnectTimer = null;
    if (!activeSession || activeSession !== state || state.stopped) return;
    const preferredPort = state.localPort || state.profile.localPort || 0;
    const profile = { ...state.profile, localPort: preferredPort };
    const manager = buildManager(profile, state.secrets);
    state.manager = manager;
    try {
      emitLog({ level: "info", message: "正在自动重连..." });
      const info = await manager.connect();
      state.profile = manager.profile;
      state.localPort = info.localPort;
      state.reconnectAttempt = 0;
      broadcastState("connected", {
        message: "自动重连成功",
        url: info.url,
        localPort: info.localPort,
        profileId: manager.profile.id,
      });
      if (remoteWindow && !remoteWindow.isDestroyed()) {
        configureRemoteSession(manager.profile);
        loadRemoteUrl(remoteWindow, info.url);
      } else {
        openRemoteWindow(info.url, manager.profile);
      }
    } catch (error) {
      if (!activeSession || activeSession !== state || state.stopped) return;
      emitLog({
        level: "warning",
        message: "自动重连失败: " + (error.message || String(error)),
      });
      scheduleReconnect(state);
    }
  }, delay);
}

function installCertificatePin(browserSession, profile) {
  const expected = normalizeFingerprint(profile.tlsFingerprint);
  let rejectionLogged = false;
  browserSession.setCertificateVerifyProc((request, callback) => {
    let host = request.hostname || "";
    if (!host && request.url) {
      try {
        host = new URL(request.url).hostname;
      } catch (_error) {
        host = "";
      }
    }
    const tunnelHost = host === "localhost" || host === "127.0.0.1";
    if (!tunnelHost) {
      callback(-3);
      return;
    }
    const actual = fingerprintFromElectronCertificate(request.certificate);
    if (expected && actual === expected) {
      callback(0);
      return;
    }
    if (!rejectionLogged) {
      rejectionLogged = true;
      const reason = !expected
        ? "连接配置中没有保存 Prisma HTTPS 证书指纹"
        : !actual
          ? "无法读取 Electron 提供的服务器证书"
          : "证书指纹不一致";
      emitLog({
        level: "error",
        message:
          "Prisma HTTPS 证书校验失败（" +
          reason +
          "），已拒绝内部连接。期望指纹: " +
          (expected || "无") +
          "，实际指纹: " +
          (actual || "无"),
      });
    }
    callback(-2);
  });
}

function configureRemoteSession(profile) {
  const partitionName = "persist:prisma-connector-" + profile.id;
  const browserSession = session.fromPartition(partitionName);
  installCertificatePin(browserSession, profile);
  browserSession.setPermissionRequestHandler((_webContents, _permission, callback) => {
    callback(false);
  });
  return { partitionName, browserSession };
}

function escapeHtml(value) {
  return String(value || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function showRemoteLoadError(targetWindow, details) {
  if (!targetWindow || targetWindow.isDestroyed()) return;
  let currentUrl = "";
  try {
    currentUrl = targetWindow.webContents.getURL();
  } catch (_error) {
    currentUrl = "";
  }
  if (currentUrl.indexOf("data:text/html") === 0) return;
  const html =
    "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">" +
    "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">" +
    "<title>Prisma 页面加载失败</title><style>" +
    "html,body{margin:0;height:100%;background:#f4f6f8;color:#203040;" +
    "font-family:'Microsoft YaHei','Noto Sans CJK SC',sans-serif}" +
    ".box{max-width:860px;margin:8vh auto;background:#fff;border:1px solid #d9e0e7;" +
    "border-radius:12px;padding:34px 38px;box-shadow:0 10px 28px rgba(25,45,65,.08)}" +
    "h1{margin:0 0 14px;font-size:24px} p{line-height:1.75;margin:10px 0}" +
    "code{background:#f0f3f6;border-radius:4px;padding:2px 6px;word-break:break-all}" +
    ".hint{color:#5d6b79;font-size:14px} .url{font-size:13px;color:#3b4b5a}" +
    "</style></head><body><div class=\"box\"><h1>Prisma 页面加载失败</h1>" +
    "<p>SSH 隧道可能已经建立，但客户端无法安全打开 Prisma 页面。</p>" +
    "<p>错误码：<code>" +
    escapeHtml(details.code || "") +
    "</code>　说明：<code>" +
    escapeHtml(details.description || "未知错误") +
    "</code></p>" +
    (details.url
      ? "<p class=\"url\">页面地址：<code>" + escapeHtml(details.url) + "</code></p>"
      : "") +
    "<p class=\"hint\">请先查看连接器日志。若错误与 HTTPS 证书有关，请确认服务器 Prisma " +
    "证书未变化，或重新连接后在提示中信任新证书。日志文件：</p>" +
    "<p class=\"url\"><code>" +
    escapeHtml(logFile()) +
    "</code></p></div></body></html>";
  targetWindow.show();
  targetWindow.focus();
  targetWindow
    .loadURL("data:text/html;charset=utf-8," + encodeURIComponent(html))
    .catch(() => {
      // The error page is best effort; the failure is still present in the log.
    });
}

function loadRemoteUrl(targetWindow, url) {
  if (!targetWindow || targetWindow.isDestroyed()) return;
  targetWindow.loadURL(url).catch((error) => {
    showRemoteLoadError(targetWindow, {
      code: (error && error.code) || "",
      description: (error && error.message) || String(error),
      url,
    });
  });
}

function openRemoteWindow(url, profile) {
  const { partitionName } = configureRemoteSession(profile);
  if (remoteWindow && !remoteWindow.isDestroyed()) {
    loadRemoteUrl(remoteWindow, url);
    remoteWindow.show();
    remoteWindow.focus();
    return;
  }
  remoteWindow = new BrowserWindow({
    title: "Prisma - " + profile.name,
    width: 1440,
    height: 920,
    minWidth: 960,
    minHeight: 640,
    show: false,
    backgroundColor: "#f4f6f8",
    autoHideMenuBar: true,
    webPreferences: {
      partition: partitionName,
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      webSecurity: true,
    },
  });
  remoteWindow.once("ready-to-show", () => {
    if (remoteWindow && !remoteWindow.isDestroyed()) remoteWindow.show();
  });
  remoteWindow.webContents.setWindowOpenHandler(({ url: targetUrl }) => {
    if (isSameOrigin(targetUrl, url)) {
      createRemoteChildWindow(targetUrl, partitionName, profile.name + " - 报告", remoteWindow, url);
    } else if (/^https?:\/\//i.test(targetUrl)) {
      shell.openExternal(targetUrl);
    }
    return { action: "deny" };
  });
  remoteWindow.webContents.on("will-navigate", (event, targetUrl) => {
    let sameOrigin = false;
    try {
      const current = new URL(url);
      const target = new URL(targetUrl);
      sameOrigin = target.origin === current.origin;
    } catch (_error) {
      sameOrigin = false;
    }
    if (sameOrigin) return;
    event.preventDefault();
    if (/^https?:\/\//i.test(targetUrl)) {
      shell.openExternal(targetUrl);
    }
  });
  remoteWindow.webContents.on("did-fail-load", (_event, code, description, failedUrl, isMainFrame) => {
    if (code === -3 || isMainFrame === false) return;
    if (String(failedUrl || "").indexOf("data:text/html") === 0) return;
    emitLog({
      level: "error",
      message: "Prisma 页面加载失败（" + code + " " + description + "）: " + failedUrl,
    });
    broadcastState("page_error", {
      message: "SSH 隧道已建立，但 Prisma 页面加载失败：" + description,
      url: failedUrl,
      code,
      profileId: profile.id,
    });
    showRemoteLoadError(remoteWindow, {
      code,
      description,
      url: failedUrl,
    });
  });
  remoteWindow.webContents.on("render-process-gone", (_event, details) => {
    const reason = (details && details.reason) || "unknown";
    emitLog({
      level: "error",
      message: "Prisma 页面进程异常退出: " + reason,
    });
    showRemoteLoadError(remoteWindow, {
      code: "render-process-gone",
      description: reason,
      url,
    });
  });
  remoteWindow.on("closed", () => {
    remoteWindow = null;
  });
  loadRemoteUrl(remoteWindow, url);
}

function isSameOrigin(targetUrl, currentUrl) {
  try {
    return new URL(targetUrl).origin === new URL(currentUrl).origin;
  } catch (_error) {
    return false;
  }
}

function createRemoteChildWindow(targetUrl, partitionName, title, parent, allowedOrigin) {
  const child = new BrowserWindow({
    title: title,
    width: 1200,
    height: 820,
    minWidth: 800,
    minHeight: 560,
    show: false,
    backgroundColor: "#ffffff",
    autoHideMenuBar: true,
    parent: parent || undefined,
    webPreferences: {
      partition: partitionName,
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      webSecurity: true,
    },
  });
  child.once("ready-to-show", () => {
    if (!child.isDestroyed()) child.show();
  });
  child.webContents.setWindowOpenHandler(({ url: nextUrl }) => {
    if (isSameOrigin(nextUrl, allowedOrigin)) {
      createRemoteChildWindow(nextUrl, partitionName, title, child, allowedOrigin);
    } else if (/^https?:\/\//i.test(nextUrl)) {
      shell.openExternal(nextUrl);
    }
    return { action: "deny" };
  });
  child.webContents.on("will-navigate", (event, nextUrl) => {
    if (isSameOrigin(nextUrl, allowedOrigin)) return;
    event.preventDefault();
    if (/^https?:\/\//i.test(nextUrl)) shell.openExternal(nextUrl);
  });
  child.webContents.on("did-fail-load", (_event, code, description, failedUrl, isMainFrame) => {
    if (code === -3 || isMainFrame === false) return;
    if (String(failedUrl || "").indexOf("data:text/html") === 0) return;
    emitLog({
      level: "error",
      message: "Prisma 子页面加载失败（" + code + " " + description + "）: " + failedUrl,
    });
    showRemoteLoadError(child, {
      code,
      description,
      url: failedUrl,
    });
  });
  child.webContents.on("render-process-gone", (_event, details) => {
    const reason = (details && details.reason) || "unknown";
    emitLog({
      level: "error",
      message: "Prisma 子页面进程异常退出: " + reason,
    });
    showRemoteLoadError(child, {
      code: "render-process-gone",
      description: reason,
      url: targetUrl,
    });
  });
  loadRemoteUrl(child, targetUrl);
  return child;
}

function importProfileFile(filePath) {
  const absolute = path.resolve(String(filePath || ""));
  const text = fs.readFileSync(absolute, "utf8");
  const profile = parseProfileTemplate(text);
  profile.id = newId();
  profile.savePassword = true;
  upsertProfilePayload({ profile, secret: {} });
  emitLog({ level: "info", message: "已导入连接配置: " + absolute });
  return profile.id;
}

function profileArgument(argv) {
  const args = Array.isArray(argv) ? argv : [];
  for (let index = 1; index < args.length; index += 1) {
    const value = String(args[index] || "");
    if (/\.prisma-connection$/i.test(value) || /\.json$/i.test(value)) {
      if (fs.existsSync(value)) return value;
    }
  }
  return "";
}

function createMainWindow() {
  mainWindow = new BrowserWindow({
    title: "Prisma 连接器",
    width: 1060,
    height: 780,
    minWidth: 900,
    minHeight: 660,
    show: false,
    backgroundColor: "#eef2f6",
    autoHideMenuBar: true,
    icon: path.join(__dirname, "assets", "icon.png"),
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  });
  mainWindow.once("ready-to-show", () => {
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.show();
  });
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  mainWindow.on("closed", () => {
    mainWindow = null;
  });
  mainWindow.loadFile(path.join(__dirname, "ui", "index.html"));
}

async function runSmokeTest(filePath) {
  try {
    await new Promise((resolve) => setTimeout(resolve, 500));
    if (smokeScreenshotFile) {
      const image = await mainWindow.webContents.capturePage();
      fs.writeFileSync(smokeScreenshotFile, image.toPNG());
    }
    const result = await mainWindow.webContents.executeJavaScript(
      `({
        title: document.title,
        hasForm: !!document.querySelector("#connectionForm"),
        hasBridge: typeof window.prismaConnector === "object",
        fieldCount: document.querySelectorAll("input,select,button").length
      })`
    );
    const payload = { ok: true, ...result };
    if (filePath) fs.writeFileSync(filePath, JSON.stringify(payload), "utf8");
    else process.stdout.write(JSON.stringify(payload) + "\n");
  } catch (error) {
    const payload = { ok: false, error: error.message || String(error) };
    if (filePath) fs.writeFileSync(filePath, JSON.stringify(payload), "utf8");
    else process.stdout.write(JSON.stringify(payload) + "\n");
  } finally {
    setTimeout(() => app.quit(), 100);
  }
}

function registerIpc() {
  ipcMain.handle("connector:state", () => ({
    ...profilesState(),
    canSaveSecrets: encryptionAvailable(),
  }));

  ipcMain.handle("connector:new-profile", () => defaultProfile());

  ipcMain.handle("connector:save-profile", (event, payload) => {
    try {
      const { record, canEncrypt } = upsertProfilePayload(payload);
      return {
        ok: true,
        profile: publicRecord(record),
        canSaveSecrets: canEncrypt,
        state: profilesState(),
      };
    } catch (error) {
      return { ok: false, error: error.message || String(error) };
    }
  });

  ipcMain.handle("connector:delete-profile", (event, profileId) => {
    const store = readStore();
    const index = store.profiles.findIndex((record) => record.id === profileId);
    if (index < 0) return { ok: true, state: profilesState() };
    if (activeSession && activeSession.profile.id === profileId) stopActiveSession();
    store.profiles.splice(index, 1);
    if (store.lastProfileId === profileId) {
      store.lastProfileId = store.profiles.length ? store.profiles[0].id : "";
    }
    writeStore(store);
    return { ok: true, state: profilesState() };
  });

  ipcMain.handle("connector:choose-private-key", async () => {
    const result = await dialog.showOpenDialog(mainWindow, {
      title: "选择 SSH 私钥",
      properties: ["openFile"],
      filters: [
        { name: "SSH 私钥", extensions: ["pem", "key", ""] },
        { name: "所有文件", extensions: ["*"] },
      ],
    });
    return result.canceled || !result.filePaths.length ? "" : result.filePaths[0];
  });

  ipcMain.handle("connector:connect", async (event, payload) => {
    try {
      const result = await connectProfile(payload, { openRemote: true });
      return { ok: true, ...result };
    } catch (error) {
      return { ok: false, error: error.message || String(error), code: error.code || "" };
    }
  });

  ipcMain.handle("connector:test", async (event, payload) => {
    try {
      const result = await testConnection(payload);
      return { ok: true, ...result };
    } catch (error) {
      return { ok: false, error: error.message || String(error), code: error.code || "" };
    }
  });

  ipcMain.handle("connector:disconnect", () => {
    stopActiveSession();
    return { ok: true };
  });

  ipcMain.handle("connector:open-remote", () => {
    if (!activeSession || !activeSession.manager || !activeSession.manager.url) {
      return { ok: false, error: "当前没有可用连接" };
    }
    openRemoteWindow(activeSession.manager.url, activeSession.profile);
    return { ok: true, url: activeSession.manager.url };
  });

  ipcMain.handle("connector:open-system-browser", (event, url) => {
    const target = String(url || "");
    if (!/^https?:\/\//i.test(target)) return { ok: false, error: "地址无效" };
    shell.openExternal(target);
    return { ok: true };
  });

  ipcMain.handle("connector:copy", (event, text) => {
    clipboard.writeText(String(text || ""));
    return { ok: true };
  });

  ipcMain.handle("connector:import", async () => {
    const result = await dialog.showOpenDialog(mainWindow, {
      title: "导入 Prisma 连接配置",
      properties: ["openFile"],
      filters: [
        { name: "Prisma 连接配置", extensions: ["prisma-connection", "json"] },
        { name: "所有文件", extensions: ["*"] },
      ],
    });
    if (result.canceled || !result.filePaths.length) {
      return { ok: false, canceled: true };
    }
    try {
      const profileId = importProfileFile(result.filePaths[0]);
      return { ok: true, profileId, state: profilesState() };
    } catch (error) {
      return { ok: false, error: error.message || String(error) };
    }
  });

  ipcMain.handle("connector:export", async (event, profileInput) => {
    let profile;
    try {
      profile = sanitizeProfile(profileInput);
    } catch (error) {
      return { ok: false, error: error.message || String(error) };
    }
    const safeName = profile.name.replace(/[\\/:*?"<>|]/g, "_");
    const result = await dialog.showSaveDialog(mainWindow, {
      title: "导出连接配置模板",
      defaultPath: safeName + ".prisma-connection",
      filters: [{ name: "Prisma 连接配置", extensions: ["prisma-connection"] }],
    });
    if (result.canceled || !result.filePath) return { ok: false, canceled: true };
    const payload = connectionTemplate(profile);
    fs.writeFileSync(result.filePath, JSON.stringify(payload, null, 2), "utf8");
    return { ok: true, path: result.filePath };
  });

  ipcMain.handle("connector:open-logs", async () => {
    ensureDirectories();
    const error = await shell.openPath(path.dirname(logFile()));
    return error ? { ok: false, error } : { ok: true };
  });

  ipcMain.handle("connector:app-info", () => ({
    version: app.getVersion(),
    platform: process.platform,
    userData: appDataDir(),
    canSaveSecrets: encryptionAvailable(),
  }));
}

const smokeArg = process.argv.find((value) => String(value).startsWith("--self-test="));
if (smokeArg) smokeResultFile = String(smokeArg).slice("--self-test=".length);
const smokeScreenshotArg = process.argv.find((value) =>
  String(value).startsWith("--self-test-screenshot=")
);
if (smokeScreenshotArg) {
  smokeScreenshotFile = String(smokeScreenshotArg).slice("--self-test-screenshot=".length);
}

const hasLock = app.requestSingleInstanceLock();
if (!hasLock) {
  app.quit();
} else {
  app.on("second-instance", (_event, argv) => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.show();
      mainWindow.focus();
    }
    const configPath = profileArgument(argv);
    if (configPath) {
      try {
        importProfileFile(configPath);
        send("connector:reload", profilesState());
      } catch (error) {
        dialog.showErrorBox("导入连接配置失败", error.message || String(error));
      }
    }
  });

  app.whenReady().then(() => {
    readStore();
    registerIpc();
    createMainWindow();

    mainWindow.webContents.once("did-finish-load", async () => {
      if (smokeResultFile || process.argv.includes("--self-test")) {
        await runSmokeTest(smokeResultFile);
        return;
      }
      const configPath = profileArgument(process.argv);
      if (configPath) {
        try {
          importProfileFile(configPath);
          send("connector:reload", profilesState());
        } catch (error) {
          dialog.showErrorBox("导入连接配置失败", error.message || String(error));
        }
      }
    });
  });
}

app.on("activate", () => {
  if (!mainWindow) createMainWindow();
});

app.on("window-all-closed", () => {
  app.quit();
});

app.on("before-quit", () => {
  quitting = true;
  if (activeSession) {
    activeSession.stopped = true;
    if (activeSession.reconnectTimer) clearTimeout(activeSession.reconnectTimer);
    try {
      activeSession.manager.close();
    } catch (_error) {
      // Best effort cleanup.
    }
    activeSession = null;
  }
  if (remoteWindow && !remoteWindow.isDestroyed()) remoteWindow.destroy();
});
