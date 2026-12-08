"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("crypto");
const fs = require("fs");
const https = require("https");
const net = require("net");
const os = require("os");
const path = require("path");
const childProcess = require("child_process");
const { Server } = require("ssh2");
const { TunnelManager, sshHostKeyFingerprint } = require("../lib/tunnel");

function waitForEvent(emitter, event, timeoutMs) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("timed out waiting for " + event)), timeoutMs);
    emitter.once(event, function () {
      clearTimeout(timer);
      resolve(Array.prototype.slice.call(arguments));
    });
  });
}

function listen(server) {
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve(server.address().port));
  });
}

test("SSH password authentication exposes a working local TCP forward", { timeout: 30000 }, async () => {
  const echo = net.createServer((socket) => {
    socket.pipe(socket);
  });
  const echoPort = await listen(echo);

  const pair = crypto.generateKeyPairSync("rsa", {
    modulusLength: 2048,
    privateKeyEncoding: { type: "pkcs1", format: "pem" },
    publicKeyEncoding: { type: "spki", format: "pem" },
  });
  const sshServer = new Server({ hostKeys: [pair.privateKey] }, (client) => {
    client.on("error", () => {
      // The host-key probe intentionally disconnects during key exchange.
    });
    client
      .on("authentication", (context) => {
        if (
          context.method === "password" &&
          context.username === "tester" &&
          context.password === "secret"
        ) {
          context.accept();
        } else {
          context.reject();
        }
      })
      .on("ready", () => {
        client.on("tcpip", (accept, reject, info) => {
          if (Number(info.destPort) !== echoPort) {
            reject();
            return;
          }
          const channel = accept();
          const upstream = net.connect(echoPort, "127.0.0.1", () => {
            channel.pipe(upstream).pipe(channel);
          });
          upstream.on("error", () => channel.destroy());
          channel.on("error", () => upstream.destroy());
        });
      });
  });
  sshServer.on("error", () => {
    // A rejected host-key probe can surface as a server-side KEX failure.
  });
  const sshPort = await listen(sshServer);

  let trustedFingerprint = "";
  const manager = new TunnelManager(
    {
      id: crypto.randomBytes(16).toString("hex"),
      name: "test",
      host: "127.0.0.1",
      sshPort,
      username: "tester",
      authMethod: "password",
      privateKeyPath: "",
      remotePort: echoPort,
      localPort: 0,
      autoReconnect: false,
      savePassword: false,
      hostKeyFingerprint: "",
      tlsFingerprint: "",
    },
    { password: "secret", passphrase: "" },
    {
      onUnknownHostKey: async (details) => {
        trustedFingerprint = details.fingerprint;
        return true;
      },
    }
  );
  manager.waitForHealth = async () => ({ statusCode: 200, body: "{}" });
  manager.readServerCertificate = async () => "B".repeat(64);

  try {
    const info = await manager.connect();
    assert.ok(info.localPort > 0);
    assert.equal(trustedFingerprint, info.hostKeyFingerprint);
    assert.equal(manager.profile.tlsFingerprint, "B".repeat(64));

    const socket = net.connect(info.localPort, "127.0.0.1");
    await waitForEvent(socket, "connect", 5000);
    socket.write("prisma-tunnel-check");
    const chunks = [];
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("echo timed out")), 5000);
      socket.on("data", (chunk) => {
        chunks.push(chunk);
        if (Buffer.concat(chunks).toString("utf8") === "prisma-tunnel-check") {
          clearTimeout(timer);
          resolve();
        }
      });
      socket.once("error", reject);
    });
    assert.equal(Buffer.concat(chunks).toString("utf8"), "prisma-tunnel-check");
    socket.destroy();
  } finally {
    manager.close();
    await new Promise((resolve) => sshServer.close(resolve));
    await new Promise((resolve) => echo.close(resolve));
  }
});

test("SSH host key fingerprint format is stable", () => {
  const raw = Buffer.from("known-host-key");
  assert.equal(sshHostKeyFingerprint(raw), sshHostKeyFingerprint(raw));
  assert.match(sshHostKeyFingerprint(raw), /^SHA256:[A-Za-z0-9+/]{43}$/);
});

function opensslExecutable() {
  if (process.env.OPENSSL_BIN && fs.existsSync(process.env.OPENSSL_BIN)) {
    return process.env.OPENSSL_BIN;
  }
  const candidates =
    process.platform === "win32"
      ? [
          "C:\\Program Files\\Git\\usr\\bin\\openssl.exe",
          "C:\\Program Files\\Git\\mingw64\\bin\\openssl.exe",
        ]
      : ["/usr/bin/openssl", "/usr/local/bin/openssl"];
  return candidates.find((candidate) => fs.existsSync(candidate)) || "";
}

test("health check and TLS pinning work through a real SSH forward", { timeout: 30000 }, async (t) => {
  const openssl = opensslExecutable();
  if (!openssl) {
    t.skip("openssl is not available for the HTTPS fixture");
    return;
  }

  const temporary = fs.mkdtempSync(path.join(os.tmpdir(), "prisma-connector-test-"));
  const keyPath = path.join(temporary, "server.key");
  const certPath = path.join(temporary, "server.crt");
  childProcess.execFileSync(
    openssl,
    [
      "req",
      "-x509",
      "-newkey",
      "rsa:2048",
      "-nodes",
      "-sha256",
      "-days",
      "1",
      "-keyout",
      keyPath,
      "-out",
      certPath,
      "-subj",
      "/CN=localhost",
      "-addext",
      "subjectAltName=DNS:localhost,IP:127.0.0.1",
    ],
    { stdio: "ignore" }
  );

  const httpsServer = https.createServer(
    {
      key: fs.readFileSync(keyPath),
      cert: fs.readFileSync(certPath),
    },
    (request, response) => {
      if (request.url === "/api/auth/health") {
        response.writeHead(200, { "Content-Type": "application/json" });
        response.end('{"ok":true}');
      } else {
        response.writeHead(404);
        response.end("not found");
      }
    }
  );
  const httpsPort = await listen(httpsServer);

  const pair = crypto.generateKeyPairSync("rsa", {
    modulusLength: 2048,
    privateKeyEncoding: { type: "pkcs1", format: "pem" },
    publicKeyEncoding: { type: "spki", format: "pem" },
  });
  const sshServer = new Server({ hostKeys: [pair.privateKey] }, (client) => {
    client.on("error", () => {});
    client
      .on("authentication", (context) => {
        if (
          context.method === "password" &&
          context.username === "tester" &&
          context.password === "secret"
        ) {
          context.accept();
        } else {
          context.reject();
        }
      })
      .on("ready", () => {
        client.on("tcpip", (accept, reject, info) => {
          if (Number(info.destPort) !== httpsPort) {
            reject();
            return;
          }
          const channel = accept();
          const upstream = net.connect(httpsPort, "127.0.0.1", () => {
            channel.pipe(upstream).pipe(channel);
          });
          upstream.on("error", () => channel.destroy());
          channel.on("error", () => upstream.destroy());
        });
      });
  });
  sshServer.on("error", () => {});
  const sshPort = await listen(sshServer);

  const manager = new TunnelManager(
    {
      id: crypto.randomBytes(16).toString("hex"),
      name: "tls-test",
      host: "127.0.0.1",
      sshPort,
      username: "tester",
      authMethod: "password",
      privateKeyPath: "",
      remotePort: httpsPort,
      localPort: 0,
      autoReconnect: false,
      savePassword: false,
      hostKeyFingerprint: "",
      tlsFingerprint: "",
    },
    { password: "secret", passphrase: "" },
    { onUnknownHostKey: async () => true }
  );

  try {
    const info = await manager.connect();
    assert.ok(info.localPort > 0);
    assert.equal(info.health.statusCode, 200);
    assert.equal(info.health.body, '{"ok":true}');
    assert.match(info.tlsFingerprint, /^[0-9A-F]{64}$/);
  } finally {
    manager.close();
    await new Promise((resolve) => sshServer.close(resolve));
    await new Promise((resolve) => httpsServer.close(resolve));
    fs.rmSync(temporary, { recursive: true, force: true });
  }
});
