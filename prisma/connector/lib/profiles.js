"use strict";

const crypto = require("crypto");

const PROFILE_VERSION = 1;
const TEMPLATE_KIND = "prisma-connector-profile";

function newId() {
  return crypto.randomBytes(16).toString("hex");
}

function stringValue(value, fallback) {
  if (value === undefined || value === null) return fallback || "";
  return String(value).trim();
}

function boolValue(value, fallback) {
  return typeof value === "boolean" ? value : Boolean(fallback);
}

function portValue(value, fallback, allowZero) {
  if (value === undefined || value === null || value === "") return fallback;
  const parsed = Number(value);
  if (!Number.isInteger(parsed)) {
    throw new Error("端口必须是整数");
  }
  if (allowZero && parsed === 0) return 0;
  if (parsed < 1 || parsed > 65535) {
    throw new Error("端口必须在 1 到 65535 之间");
  }
  return parsed;
}

function normalizeFingerprint(value) {
  const text = stringValue(value, "").replace(/^sha256[\/:]/i, "");
  const compact = text.replace(/[^0-9a-f]/gi, "").toUpperCase();
  return compact.length === 64 ? compact : "";
}

function normalizeHostFingerprint(value) {
  const text = stringValue(value, "").replace(/^SHA256:/i, "").replace(/=+$/g, "");
  if (!/^[A-Za-z0-9+/]{32,64}$/.test(text)) return "";
  return "SHA256:" + text;
}

function displayFingerprint(value) {
  const normalized = normalizeFingerprint(value);
  return normalized ? "SHA256:" + normalized : "";
}

function defaultProfile() {
  return {
    id: newId(),
    name: "新的连接",
    host: "",
    sshPort: 22,
    username: "",
    authMethod: "password",
    privateKeyPath: "",
    remotePort: 18443,
    localPort: 0,
    autoReconnect: true,
    savePassword: true,
    hostKeyFingerprint: "",
    tlsFingerprint: "",
  };
}

function sanitizeProfile(input) {
  const source = input && typeof input === "object" ? input : {};
  const host = stringValue(source.host, "");
  if (!host) throw new Error("请输入服务器地址");
  if (host.length > 255 || /[\s\u0000-\u001f]/.test(host)) {
    throw new Error("服务器地址格式无效");
  }

  const username = stringValue(source.username, "");
  if (!username) throw new Error("请输入 SSH 账号");
  if (username.length > 128 || /[\s\u0000-\u001f]/.test(username)) {
    throw new Error("SSH 账号格式无效");
  }

  const authMethod = source.authMethod === "privateKey" ? "privateKey" : "password";
  const privateKeyPath = stringValue(source.privateKeyPath, "");
  if (authMethod === "privateKey" && !privateKeyPath) {
    throw new Error("使用私钥登录时必须选择私钥文件");
  }

  const name = stringValue(source.name, "") || username + "@" + host;
  const sshPort = portValue(source.sshPort, 22, false);
  const remotePort = portValue(source.remotePort, 18443, false);
  const localPort = portValue(source.localPort, 0, true);

  return {
    id: stringValue(source.id, "") || newId(),
    name: name.slice(0, 80),
    host,
    sshPort,
    username,
    authMethod,
    privateKeyPath,
    remotePort,
    localPort,
    autoReconnect: boolValue(source.autoReconnect, true),
    savePassword: boolValue(source.savePassword, true),
    hostKeyFingerprint: normalizeHostFingerprint(source.hostKeyFingerprint),
    tlsFingerprint: normalizeFingerprint(source.tlsFingerprint),
  };
}

function publicProfile(profile) {
  return {
    id: profile.id,
    name: profile.name,
    host: profile.host,
    sshPort: profile.sshPort,
    username: profile.username,
    authMethod: profile.authMethod,
    privateKeyPath: profile.privateKeyPath,
    remotePort: profile.remotePort,
    localPort: profile.localPort,
    autoReconnect: profile.autoReconnect,
    savePassword: profile.savePassword,
    hostKeyFingerprint: normalizeHostFingerprint(profile.hostKeyFingerprint),
    tlsFingerprint: normalizeFingerprint(profile.tlsFingerprint),
  };
}

function connectionTemplate(profile) {
  const safe = sanitizeProfile(profile);
  return {
    kind: TEMPLATE_KIND,
    version: PROFILE_VERSION,
    profile: {
      name: safe.name,
      host: safe.host,
      sshPort: safe.sshPort,
      username: safe.username,
      authMethod: safe.authMethod,
      remotePort: safe.remotePort,
      localPort: safe.localPort,
      autoReconnect: safe.autoReconnect,
      savePassword: safe.savePassword,
    },
  };
}

function parseProfileTemplate(text) {
  let parsed;
  try {
    parsed = JSON.parse(String(text || ""));
  } catch (_error) {
    throw new Error("连接配置文件不是有效的 JSON");
  }
  const source = parsed && parsed.profile ? parsed.profile : parsed;
  if (parsed && parsed.kind && parsed.kind !== TEMPLATE_KIND) {
    throw new Error("不是 Prisma 连接器配置文件");
  }
  const profile = sanitizeProfile({
    ...source,
    id: "",
    hostKeyFingerprint: "",
    tlsFingerprint: "",
  });
  if (profile.authMethod === "privateKey" && !profile.privateKeyPath) {
    profile.privateKeyPath = "";
  }
  return profile;
}

module.exports = {
  PROFILE_VERSION,
  TEMPLATE_KIND,
  newId,
  normalizeFingerprint,
  normalizeHostFingerprint,
  displayFingerprint,
  defaultProfile,
  sanitizeProfile,
  publicProfile,
  connectionTemplate,
  parseProfileTemplate,
};
