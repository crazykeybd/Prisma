"use strict";

const crypto = require("crypto");
const fs = require("fs");
const https = require("https");
const path = require("path");
const { app, BrowserWindow, session } = require("electron");
const {
  fingerprintFromElectronCertificate,
} = require("../../lib/certificates");

const certPath = process.env.TEST_CERT;
const keyPath = process.env.TEST_KEY;
const resultPath = process.env.TEST_RESULT;
const screenshotPath = process.env.TEST_SCREENSHOT;
const events = [];

function record(event, value) {
  events.push({
    event,
    value,
    time: new Date().toISOString(),
  });
}

function finish(code) {
  const payload = {
    code,
    events,
    expectedFingerprint: global.expectedFingerprint || "",
  };
  if (resultPath) fs.writeFileSync(resultPath, JSON.stringify(payload, null, 2), "utf8");
  app.exit(code);
}

app.whenReady().then(async () => {
  const cert = fs.readFileSync(certPath);
  const key = fs.readFileSync(keyPath);
  global.expectedFingerprint = crypto
    .createHash("sha256")
    .update(new crypto.X509Certificate(cert).raw)
    .digest("hex")
    .toUpperCase();

  const server = https.createServer({ cert, key }, (request, response) => {
    if (request.url === "/api/auth/health") {
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end('{"ok":true}');
      return;
    }
    response.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    response.end(
      "<!doctype html><html><head><meta charset=\"utf-8\"><title>Cert Harness</title></head>" +
        "<body><h1 id=\"ok\">Prisma cert harness OK</h1></body></html>"
    );
  });
  server.listen(0, "127.0.0.1", async () => {
    const port = server.address().port;
    const partition = "persist:cert-harness-" + Date.now();
    const browserSession = session.fromPartition(partition);
    browserSession.setCertificateVerifyProc((request, callback) => {
      let host = request.hostname || "";
      if (!host && request.url) {
        try {
          host = new URL(request.url).hostname;
        } catch (_error) {
          host = "";
        }
      }
      const actual = fingerprintFromElectronCertificate(request.certificate);
      record("certificate-verify", {
        host,
        url: request.url,
        verificationResult: request.verificationResult,
        errorCode: request.errorCode,
        electronFingerprint: request.certificate && request.certificate.fingerprint,
        actual,
        expected: global.expectedFingerprint,
        match: actual === global.expectedFingerprint,
        dataType: request.certificate && typeof request.certificate.data,
        dataLength: request.certificate && request.certificate.data
          ? String(request.certificate.data).length
          : 0,
        dataPrefix: request.certificate && request.certificate.data
          ? String(request.certificate.data).slice(0, 40)
          : "",
      });
      const accepted =
        (host === "localhost" || host === "127.0.0.1") &&
        actual === global.expectedFingerprint;
      callback(accepted ? 0 : -3);
    });

    const window = new BrowserWindow({
      width: 900,
      height: 600,
      show: false,
      webPreferences: {
        partition,
        nodeIntegration: false,
        contextIsolation: true,
        sandbox: true,
        webSecurity: true,
      },
    });
    window.webContents.on("did-start-loading", () => record("did-start-loading", null));
    window.webContents.on("dom-ready", () => record("dom-ready", null));
    window.webContents.on("did-finish-load", () => record("did-finish-load", null));
    window.webContents.on(
      "did-fail-load",
      (_event, code, description, url, isMainFrame) => {
        record("did-fail-load", { code, description, url, isMainFrame });
      }
    );
    window.webContents.on("render-process-gone", (_event, details) => {
      record("render-process-gone", details);
    });
    window.webContents.on("console-message", (_event, level, message, line, source) => {
      record("console-message", { level, message, line, source });
    });

    try {
      await window.loadURL("https://localhost:" + port + "/");
      record("loadURL-resolved", null);
      const text = await window.webContents.executeJavaScript(
        "document.body ? document.body.innerText : ''"
      );
      record("body-text", text);
      if (screenshotPath) {
        const image = await window.webContents.capturePage();
        fs.writeFileSync(screenshotPath, image.toPNG());
      }
      server.close();
      finish(text.indexOf("cert harness OK") >= 0 ? 0 : 3);
    } catch (error) {
      record("loadURL-rejected", error.message || String(error));
      if (screenshotPath) {
        try {
          const image = await window.webContents.capturePage();
          fs.writeFileSync(screenshotPath, image.toPNG());
        } catch (_captureError) {
          // Best effort.
        }
      }
      server.close();
      finish(2);
    }
  });
});
