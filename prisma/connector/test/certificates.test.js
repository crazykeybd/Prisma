"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const test = require("node:test");
const {
  fingerprintFromBase64,
  fingerprintFromCertificateData,
  fingerprintFromElectronCertificate,
  fingerprintFromElectronFingerprint,
  fingerprintFromHex,
} = require("../lib/certificates");

const EXPECTED = "114F219BA2B216B2E62B62AD98DC54DDD662F3253DEAED36E6FF11E69DE04A9C";
const ELECTRON_BASE64 = "sha256/EU8hm6KyFrLmK2KtmNxU3dZi8yU96u025v8R5p3gSpw=";
const CERT_PATH = path.join(__dirname, "fixtures", "test-cert.pem");

test("decodes the sha256/base64 fingerprint format used by Electron", () => {
  assert.strictEqual(fingerprintFromBase64(ELECTRON_BASE64), EXPECTED);
  assert.strictEqual(fingerprintFromElectronFingerprint(ELECTRON_BASE64), EXPECTED);
});

test("accepts hexadecimal fingerprints with separators", () => {
  const separated = EXPECTED.match(/.{2}/g).join(":");
  assert.strictEqual(fingerprintFromHex(separated), EXPECTED);
  assert.strictEqual(fingerprintFromElectronFingerprint(separated), EXPECTED);
});

test("reads the certificate hash from PEM data", () => {
  const pem = fs.readFileSync(CERT_PATH, "utf8");
  assert.strictEqual(fingerprintFromCertificateData(pem), EXPECTED);
  assert.strictEqual(
    fingerprintFromElectronCertificate({ data: pem, fingerprint: ELECTRON_BASE64 }),
    EXPECTED
  );
});

test("falls back to the Electron fingerprint when certificate data is unavailable", () => {
  assert.strictEqual(
    fingerprintFromElectronCertificate({ fingerprint: ELECTRON_BASE64 }),
    EXPECTED
  );
  assert.strictEqual(fingerprintFromElectronCertificate({}), "");
});
