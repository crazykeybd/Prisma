"use strict";

const crypto = require("crypto");
const fs = require("fs");
const https = require("https");
const net = require("net");
const tls = require("tls");
const EventEmitter = require("events");
const { Client } = require("ssh2");
const {
  normalizeFingerprint,
  normalizeHostFingerprint,
  displayFingerprint,
} = require("./profiles");

const HEALTH_PATH = "/api/auth/health";

class TunnelError extends Error {
  constructor(message, code) {
    super(message);
    this.name = "TunnelError";
    this.code = code || "tunnel_error";
  }
}

function sshHostKeyFingerprint(key) {
  const raw = Buffer.isBuffer(key) ? key : Buffer.from(key || "");
  const digest = crypto.createHash("sha256").update(raw).digest("base64");
  return "SHA256:" + digest.replace(/=+$/g, "");
}

function sha256Hex(value) {
  const raw = Buffer.isBuffer(value) ? value : Buffer.from(value || "");
  return crypto.createHash("sha256").update(raw).digest("hex").toUpperCase();
}

function sleep(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

function describeSshError(error) {
  const message = String((error && error.message) || error || "SSH 连接失败");
  const lower = message.toLowerCase();
  if (lower.includes("all configured authentication methods failed")) {
    return "SSH 认证失败，请检查账号、密码或私钥";
  }
  if (lower.includes("host verification failed")) {
    return "服务器 SSH 主机指纹发生了变化，连接已阻止";
  }
  if (lower.includes("timed out") || lower.includes("timeout")) {
    return "SSH 连接超时，请检查服务器地址、SSH 端口和网络";
  }
  if (lower.includes("administratively prohibited") || lower.includes("open failed")) {
    return "服务器拒绝端口转发，请让管理员在 sshd_config 中启用 AllowTcpForwarding";
  }
  if (lower.includes("enotfound") || lower.includes("getaddrinfo")) {
    return "找不到服务器地址，请检查主机名或 DNS";
  }
  if (lower.includes("econnrefused")) {
    return "服务器拒绝 SSH 连接，请检查 SSH 服务和端口";
  }
  return message;
}

class TunnelManager extends EventEmitter {
  constructor(profile, credentials, options) {
    super();
    this.profile = { ...profile };
    this.credentials = { ...(credentials || {}) };
    this.options = options || {};
    this.client = null;
    this.server = null;
    this.sockets = new Set();
    this.ready = false;
    this.intentionalClose = false;
    this.localPort = 0;
    this.remoteWindowError = "";
  }

  log(message, level) {
    this.emit("log", {
      level: level || "info",
      message: String(message || ""),
      time: new Date().toISOString(),
    });
  }

  get url() {
    return this.localPort ? "https://localhost:" + this.localPort + "/" : "";
  }

  async probeHostKey() {
    const profile = this.profile;
    return new Promise((resolve, reject) => {
      let captured = "";
      let settled = false;
      let timer = null;
      const client = new Client();

      const finish = (error, value) => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        try {
          client.end();
        } catch (_error) {
          // The probe deliberately closes before authentication.
        }
        if (error) reject(error);
        else resolve(value);
      };

      client.on("error", (error) => {
        if (captured) finish(null, captured);
        else finish(new TunnelError(describeSshError(error), "ssh_probe_failed"));
      });
      client.on("ready", () => {
        finish(null, captured || "");
      });
      client.on("close", () => {
        if (captured) finish(null, captured);
      });

      timer = setTimeout(() => {
        finish(new TunnelError("读取 SSH 主机指纹超时", "ssh_probe_timeout"));
      }, 18000);

      try {
        client.connect({
          host: profile.host,
          port: profile.sshPort,
          username: profile.username,
          readyTimeout: 15000,
          hostVerifier: (key) => {
            captured = sshHostKeyFingerprint(key);
            return false;
          },
        });
      } catch (error) {
        finish(new TunnelError(describeSshError(error), "ssh_probe_failed"));
      }
    });
  }

  async connect() {
    if (this.ready) return this.connectionInfo();
    this.intentionalClose = false;
    this.remoteWindowError = "";

    try {
      if (!this.profile.hostKeyFingerprint) {
        this.log("正在读取服务器 SSH 主机指纹...");
        const fingerprint = await this.probeHostKey();
        if (!fingerprint) {
          throw new TunnelError("服务器没有返回 SSH 主机指纹", "host_key_missing");
        }
        const accepted = this.options.onUnknownHostKey
          ? await this.options.onUnknownHostKey({
              host: this.profile.host,
              port: this.profile.sshPort,
              fingerprint,
            })
          : false;
        if (!accepted) {
          throw new TunnelError("未信任服务器 SSH 主机指纹", "host_key_rejected");
        }
        this.profile.hostKeyFingerprint = fingerprint;
        this.emit("host-key-trusted", fingerprint);
      }

      this.log("正在登录 SSH 服务器 " + this.profile.host + ":" + this.profile.sshPort + "...");
      await this.connectSsh();
      await this.ensureLocalServer();
      this.ready = true;
      this.log("SSH 隧道已建立，本地端口 " + this.localPort);

      this.log("正在检查 Prisma 服务...");
      const health = await this.waitForHealth();
      const tlsFingerprint = await this.readServerCertificate();
      const previousTlsFingerprint = normalizeFingerprint(this.profile.tlsFingerprint);
      if (previousTlsFingerprint && previousTlsFingerprint !== tlsFingerprint) {
        const accepted = this.options.onTlsCertificateChanged
          ? await this.options.onTlsCertificateChanged({
              host: this.profile.host,
              previousFingerprint: previousTlsFingerprint,
              fingerprint: tlsFingerprint,
            })
          : false;
        if (!accepted) {
          throw new TunnelError(
            "Prisma HTTPS 证书指纹发生变化，连接已阻止",
            "tls_fingerprint_changed"
          );
        }
      }
      this.profile.tlsFingerprint = tlsFingerprint;
      this.emit("tls-fingerprint", tlsFingerprint);
      this.log("Prisma 服务检查通过");

      const info = this.connectionInfo(health);
      this.emit("connected", info);
      return info;
    } catch (error) {
      this.ready = false;
      this.closeTransport();
      throw error instanceof TunnelError
        ? error
        : new TunnelError(describeSshError(error), "connect_failed");
    }
  }

  connectionInfo(health) {
    return {
      url: this.url,
      localPort: this.localPort,
      remotePort: this.profile.remotePort,
      host: this.profile.host,
      username: this.profile.username,
      hostKeyFingerprint: this.profile.hostKeyFingerprint,
      tlsFingerprint: this.profile.tlsFingerprint,
      health: health || null,
    };
  }

  async connectSsh() {
    const profile = this.profile;
    const credentials = this.credentials;
    if (profile.authMethod === "password" && !credentials.password) {
      throw new TunnelError("请输入 SSH 密码", "password_required");
    }
    if (profile.authMethod === "privateKey" && !profile.privateKeyPath) {
      throw new TunnelError("请选择 SSH 私钥文件", "private_key_required");
    }

    let privateKey = null;
    if (profile.authMethod === "privateKey") {
      try {
        privateKey = fs.readFileSync(profile.privateKeyPath);
      } catch (error) {
        throw new TunnelError("无法读取 SSH 私钥: " + error.message, "private_key_read_failed");
      }
    }

    const expectedHostKey = normalizeHostFingerprint(profile.hostKeyFingerprint);
    let mismatchedFingerprint = "";
    const client = new Client();
    this.client = client;

    client.on("banner", (message) => {
      this.log("服务器 SSH 提示: " + String(message || "").trim(), "info");
    });
    client.on("keyboard-interactive", (_name, _instructions, _lang, prompts, finish) => {
      const answers = prompts.map(() => credentials.password || "");
      finish(answers);
    });

    await new Promise((resolve, reject) => {
      let settled = false;
      const fail = (error) => {
        if (settled) return;
        settled = true;
        reject(
          mismatchedFingerprint
            ? new TunnelError(
                "服务器 SSH 主机指纹与上次连接不一致，已阻止连接",
                "ssh_host_key_changed"
              )
            : new TunnelError(describeSshError(error), "ssh_connect_failed")
        );
      };

      client.once("ready", () => {
        if (settled) return;
        settled = true;
        resolve();
      });
      client.once("error", fail);
      client.once("close", () => {
        if (!settled) fail(new Error("SSH 连接已关闭"));
      });

      const options = {
        host: profile.host,
        port: profile.sshPort,
        username: profile.username,
        readyTimeout: 20000,
        keepaliveInterval: 15000,
        keepaliveCountMax: 4,
        tryKeyboard: true,
        hostVerifier: (key) => {
          const actual = sshHostKeyFingerprint(key);
          if (expectedHostKey && actual !== expectedHostKey) {
            mismatchedFingerprint = actual;
            return false;
          }
          return true;
        },
      };
      if (profile.authMethod === "password") {
        options.password = credentials.password;
      } else {
        options.privateKey = privateKey;
        if (credentials.passphrase) options.passphrase = credentials.passphrase;
      }

      try {
        client.connect(options);
      } catch (error) {
        fail(error);
      }
    });

    client.on("error", (error) => {
      if (this.ready) this.log("SSH 连接错误: " + describeSshError(error), "error");
    });
    client.on("close", () => {
      const wasReady = this.ready;
      this.ready = false;
      if (wasReady && !this.intentionalClose) {
        this.emit("disconnected", {
          message: "SSH 连接已断开",
          code: "ssh_disconnected",
        });
      }
    });
  }

  listen(port) {
    return new Promise((resolve, reject) => {
      const server = net.createServer((socket) => this.handleLocalSocket(socket));
      const onError = (error) => {
        server.removeListener("listening", onListening);
        reject(error);
      };
      const onListening = () => {
        server.removeListener("error", onError);
        server.on("error", (error) => {
          this.log("本地隧道监听错误: " + error.message, "error");
        });
        resolve(server);
      };
      server.once("error", onError);
      server.once("listening", onListening);
      server.listen(port, "127.0.0.1");
    });
  }

  async ensureLocalServer() {
    if (this.server && this.server.listening) {
      this.localPort = this.server.address().port;
      return;
    }

    let server = null;
    const preferredPort = Number(this.profile.localPort) || 0;
    try {
      server = await this.listen(preferredPort);
    } catch (error) {
      if (preferredPort && (error.code === "EADDRINUSE" || error.code === "EACCES")) {
        this.log("本地端口 " + preferredPort + " 不可用，自动选择空闲端口", "warning");
        server = await this.listen(0);
      } else {
        throw new TunnelError(
          "无法监听本地端口 " + (preferredPort || "自动") + ": " + error.message,
          "local_listen_failed"
        );
      }
    }
    this.server = server;
    this.localPort = server.address().port;
  }

  handleLocalSocket(socket) {
    this.sockets.add(socket);
    const cleanup = () => {
      this.sockets.delete(socket);
    };
    socket.once("close", cleanup);
    socket.once("error", cleanup);

    if (!this.ready || !this.client) {
      socket.destroy();
      return;
    }

    const sourcePort = socket.localPort || 0;
    this.client.forwardOut(
      "127.0.0.1",
      sourcePort,
      "127.0.0.1",
      this.profile.remotePort,
      (error, stream) => {
        if (error) {
          this.log("端口转发失败: " + describeSshError(error), "error");
          socket.destroy();
          return;
        }
        stream.on("error", (streamError) => {
          this.log("隧道数据流错误: " + streamError.message, "error");
          socket.destroy();
        });
        socket.on("error", () => stream.destroy());
        socket.pipe(stream).pipe(socket);
        stream.on("close", () => socket.destroy());
      }
    );
  }

  requestHealth() {
    return new Promise((resolve, reject) => {
      const request = https.request(
        {
          host: "127.0.0.1",
          port: this.localPort,
          path: HEALTH_PATH,
          method: "GET",
          rejectUnauthorized: false,
          servername: "localhost",
          headers: {
            Host: "localhost:" + this.localPort,
            Connection: "close",
          },
          agent: false,
          timeout: 5000,
        },
        (response) => {
          const chunks = [];
          let size = 0;
          response.on("data", (chunk) => {
            size += chunk.length;
            if (size <= 65536) chunks.push(chunk);
          });
          response.on("end", () => {
            resolve({
              statusCode: response.statusCode,
              body: Buffer.concat(chunks).toString("utf8"),
            });
          });
        }
      );
      request.once("timeout", () => {
        request.destroy(new Error("Prisma 健康检查超时"));
      });
      request.once("error", reject);
      request.end();
    });
  }

  async waitForHealth() {
    let lastError = null;
    for (let attempt = 0; attempt < 20; attempt += 1) {
      try {
        const result = await this.requestHealth();
        if (result.statusCode && result.statusCode < 500) return result;
        lastError = new Error("HTTP " + result.statusCode);
      } catch (error) {
        lastError = error;
      }
      await sleep(500);
    }
    throw new TunnelError(
      "SSH 隧道已建立，但无法连接服务器上的 Prisma 服务: " +
        ((lastError && lastError.message) || "未知错误"),
      "health_check_failed"
    );
  }

  readServerCertificate() {
    return new Promise((resolve, reject) => {
      let settled = false;
      const socket = tls.connect({
        host: "127.0.0.1",
        port: this.localPort,
        servername: "localhost",
        rejectUnauthorized: false,
        timeout: 6000,
      });
      const finish = (error, value) => {
        if (settled) return;
        settled = true;
        socket.destroy();
        if (error) reject(error);
        else resolve(value);
      };
      socket.once("secureConnect", () => {
        try {
          const certificate = socket.getPeerCertificate(true);
          if (!certificate || !certificate.raw) {
            finish(new Error("服务器没有返回 HTTPS 证书"));
            return;
          }
          finish(null, sha256Hex(certificate.raw));
        } catch (error) {
          finish(error);
        }
      });
      socket.once("timeout", () => finish(new Error("读取 Prisma HTTPS 证书超时")));
      socket.once("error", (error) => finish(error));
    });
  }

  closeTransport() {
    this.ready = false;
    for (const socket of this.sockets) {
      try {
        socket.destroy();
      } catch (_error) {
        // Best effort cleanup.
      }
    }
    this.sockets.clear();
    if (this.client) {
      try {
        this.client.end();
      } catch (_error) {
        // Best effort cleanup.
      }
      this.client = null;
    }
  }

  close() {
    this.intentionalClose = true;
    this.closeTransport();
    if (this.server) {
      try {
        this.server.close();
      } catch (_error) {
        // Best effort cleanup.
      }
      this.server = null;
    }
  }
}

module.exports = {
  TunnelManager,
  TunnelError,
  sshHostKeyFingerprint,
  sha256Hex,
  displayFingerprint,
  describeSshError,
};
