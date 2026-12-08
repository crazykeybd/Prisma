"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {
  sanitizeProfile,
  connectionTemplate,
  parseProfileTemplate,
  normalizeFingerprint,
  normalizeHostFingerprint,
} = require("../lib/profiles");
const { sshHostKeyFingerprint } = require("../lib/tunnel");

test("profile validation fills safe defaults", () => {
  const profile = sanitizeProfile({
    host: " 192.168.10.20 ",
    username: " tester ",
    sshPort: "2222",
    remotePort: "18443",
    localPort: "0",
  });
  assert.equal(profile.host, "192.168.10.20");
  assert.equal(profile.username, "tester");
  assert.equal(profile.sshPort, 2222);
  assert.equal(profile.remotePort, 18443);
  assert.equal(profile.localPort, 0);
  assert.equal(profile.authMethod, "password");
  assert.match(profile.id, /^[0-9a-f]{32}$/);
});

test("profile validation rejects unsafe host strings", () => {
  assert.throws(
    () => sanitizeProfile({ host: "bad host", username: "tester" }),
    /服务器地址格式无效/
  );
  assert.throws(
    () => sanitizeProfile({ host: "192.168.1.2", sshPort: 70000, username: "tester" }),
    /端口/
  );
});

test("connection templates never include credentials or trust pins", () => {
  const profile = sanitizeProfile({
    host: "192.168.10.20",
    username: "tester",
    hostKeyFingerprint: "SHA256:abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQ",
    tlsFingerprint: "A".repeat(64),
  });
  const template = connectionTemplate(profile);
  const text = JSON.stringify(template);
  assert.equal(Object.prototype.hasOwnProperty.call(template.profile, "password"), false);
  assert.equal(Object.prototype.hasOwnProperty.call(template.profile, "passphrase"), false);
  assert.equal(text.includes("hostKeyFingerprint"), false);
  assert.equal(text.includes("tlsFingerprint"), false);

  const imported = parseProfileTemplate(JSON.stringify(template));
  assert.equal(imported.host, "192.168.10.20");
  assert.equal(imported.username, "tester");
  assert.equal(imported.hostKeyFingerprint, "");
  assert.equal(imported.tlsFingerprint, "");
  assert.notEqual(imported.id, profile.id);
});

test("fingerprints are normalized and validated", () => {
  assert.equal(
    normalizeFingerprint("sha256/" + "ab:cd:".repeat(16)),
    "ABCD".repeat(16)
  );
  assert.equal(
    normalizeHostFingerprint("SHA256:abcdefghijklmnopqrstuvwxyz0123456789ABCDE"),
    "SHA256:abcdefghijklmnopqrstuvwxyz0123456789ABCDE"
  );
  assert.equal(normalizeHostFingerprint("not-a-key"), "");
  const hostFingerprint = sshHostKeyFingerprint(Buffer.from("host-key"));
  assert.match(hostFingerprint, /^SHA256:[A-Za-z0-9+/]{43}$/);
});
