import test from "node:test";
import assert from "node:assert/strict";
import {
  createSafeStorage,
  generateIdempotencyKey,
  getDeviceFingerprint,
} from "../src/lib/fingerprint.ts";

test("getDeviceFingerprint produces a stable non-empty value when crypto.subtle is unavailable", async () => {
  const origCrypto = globalThis.crypto;
  Object.defineProperty(globalThis, "crypto", {
    value: {},
    configurable: true,
    writable: true,
  });
  try {
    const fp1 = await getDeviceFingerprint();
    const fp2 = await getDeviceFingerprint();
    assert.equal(typeof fp1, "string");
    assert.ok(fp1.length >= 32, `expected >=32 hex chars, got ${fp1.length}`);
    assert.match(fp1, /^[0-9a-f]+$/);
    assert.equal(fp1, fp2, "fallback fingerprint must be deterministic");
  } finally {
    Object.defineProperty(globalThis, "crypto", {
      value: origCrypto,
      configurable: true,
      writable: true,
    });
  }
});

test("getDeviceFingerprint works with Web Crypto SHA-256 when available", async () => {
  const fp = await getDeviceFingerprint();
  assert.equal(typeof fp, "string");
  assert.equal(fp.length, 64);
  assert.match(fp, /^[0-9a-f]{64}$/);
});

test("createSafeStorage falls back to in-memory Map when backing storage throws SecurityError", () => {
  const throwingStorage = () => {
    throw new DOMException("The operation is insecure.", "SecurityError");
  };
  const safe = createSafeStorage(throwingStorage);
  assert.equal(safe.getItem("trial_token"), null);
  safe.setItem("trial_token", "tok_abc");
  assert.equal(safe.getItem("trial_token"), "tok_abc");
  safe.removeItem("trial_token");
  assert.equal(safe.getItem("trial_token"), null);
});

test("createSafeStorage survives QuotaExceededError on setItem", () => {
  const quotaBacking = {
    getItem() {
      return null;
    },
    setItem() {
      throw new DOMException("QuotaExceededError");
    },
    removeItem() {},
  };
  const safe = createSafeStorage(() => quotaBacking);
  safe.setItem("age_token", "age_123");
  assert.equal(safe.getItem("age_token"), "age_123");
});

test("generateIdempotencyKey produces unique non-empty strings", () => {
  const a = generateIdempotencyKey();
  const b = generateIdempotencyKey();
  assert.ok(a.length >= 16);
  assert.notEqual(a, b);
});
