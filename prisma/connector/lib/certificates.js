"use strict";

const crypto = require("crypto");

function sha256Hex(value) {
  const raw = Buffer.isBuffer(value) ? value : Buffer.from(value || "");
  return crypto.createHash("sha256").update(raw).digest("hex").toUpperCase();
}

function fingerprintFromBase64(value) {
  const text = String(value || "")
    .trim()
    .replace(/^sha256[\/:]/i, "")
    .replace(/\s+/g, "");
  if (!text || !/^[A-Za-z0-9+/]+={0,2}$/.test(text)) return "";
  try {
    const raw = Buffer.from(text, "base64");
    return raw.length === 32 ? raw.toString("hex").toUpperCase() : "";
  } catch (_error) {
    return "";
  }
}

function fingerprintFromHex(value) {
  const text = String(value || "")
    .trim()
    .replace(/^sha256[\/:]/i, "");
  const compact = text.replace(/[^0-9a-f]/gi, "").toUpperCase();
  if (compact.length !== 64) return "";
  const withoutSeparators = text.replace(/[\s:]/g, "");
  return withoutSeparators.length === 64 ? compact : "";
}

function fingerprintFromElectronFingerprint(value) {
  return fingerprintFromBase64(value) || fingerprintFromHex(value);
}

function fingerprintFromCertificateData(data) {
  if (!data) return "";
  try {
    const certificate = new crypto.X509Certificate(String(data));
    return sha256Hex(certificate.raw);
  } catch (_error) {
    return "";
  }
}

function fingerprintFromElectronCertificate(certificate) {
  if (!certificate) return "";
  return (
    fingerprintFromCertificateData(certificate.data) ||
    fingerprintFromElectronFingerprint(certificate.fingerprint)
  );
}

module.exports = {
  sha256Hex,
  fingerprintFromBase64,
  fingerprintFromHex,
  fingerprintFromElectronFingerprint,
  fingerprintFromCertificateData,
  fingerprintFromElectronCertificate,
};
