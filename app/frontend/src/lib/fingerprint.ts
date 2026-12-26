export interface SafeStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

/**
 * Wraps a Web Storage getter (localStorage / sessionStorage) so that SecurityError
 * or QuotaExceededError (Safari private mode, sandboxed iframes) never crashes the UI,
 * falling back to an in-memory Map.
 */
export function createSafeStorage(getBacking: () => Storage | undefined | null): SafeStorage {
  const memory = new Map<string, string>();

  return {
    getItem(key: string): string | null {
      try {
        const s = getBacking();
        if (s) {
          const val = s.getItem(key);
          if (val !== null) return val;
        }
      } catch {
        /* blocked storage: fall back to memory */
      }
      return memory.has(key) ? memory.get(key)! : null;
    },
    setItem(key: string, value: string): void {
      memory.set(key, value);
      try {
        const s = getBacking();
        if (s) s.setItem(key, value);
      } catch {
        /* blocked or full storage: memory copy remains */
      }
    },
    removeItem(key: string): void {
      memory.delete(key);
      try {
        const s = getBacking();
        if (s) s.removeItem(key);
      } catch {
        /* blocked storage */
      }
    },
  };
}

export const safeLocalStorage: SafeStorage = createSafeStorage(() =>
  typeof window !== "undefined" ? window.localStorage : undefined
);

export const safeSessionStorage: SafeStorage = createSafeStorage(() =>
  typeof window !== "undefined" ? window.sessionStorage : undefined
);

function fnv1a64(input: string): string {
  let h = 0xcbf29ce484222325n;
  const prime = 0x100000001b3n;
  const mask = 0xffffffffffffffffn;
  for (let i = 0; i < input.length; i++) {
    h ^= BigInt(input.charCodeAt(i));
    h = (h * prime) & mask;
  }
  return h.toString(16).padStart(16, "0");
}

function rawSignals(): string {
  const n = typeof navigator !== "undefined" ? navigator : null;
  const s = typeof window !== "undefined" && window.screen ? window.screen : null;
  let tz = "";
  try {
    tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    tz = "";
  }
  const dpr = typeof window !== "undefined" && typeof window.devicePixelRatio === "number"
    ? window.devicePixelRatio
    : 1;
  return [
    n?.userAgent ?? "unknown-ua",
    n?.language ?? "en",
    n?.platform ?? "unknown-platform",
    n?.hardwareConcurrency ?? 0,
    s?.width ?? 0,
    s?.height ?? 0,
    s?.colorDepth ?? 24,
    dpr,
    tz,
  ].join("|");
}

/**
 * Computes a stable, non-empty device fingerprint string.
 * Uses Web Crypto SHA-256 when available and falls back deterministically
 * to a 128-bit dual FNV-1a hex digest when crypto.subtle is unavailable.
 */
export async function getDeviceFingerprint(): Promise<string> {
  const raw = rawSignals() || "fallback-device-signal";
  try {
    const subtle =
      typeof globalThis !== "undefined" &&
      globalThis.crypto &&
      typeof globalThis.crypto.subtle?.digest === "function"
        ? globalThis.crypto.subtle
        : null;
    if (subtle) {
      const buf = await subtle.digest("SHA-256", new TextEncoder().encode(raw));
      const hex = Array.from(new Uint8Array(buf))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
      if (hex.length > 0) return hex;
    }
  } catch {
    /* fall through to deterministic FNV-1a */
  }
  return fnv1a64(raw) + fnv1a64(raw.split("").reverse().join(""));
}

/**
 * Generates a unique Idempotency-Key (UUIDv4 when crypto.randomUUID is available).
 */
export function generateIdempotencyKey(): string {
  try {
    if (typeof globalThis !== "undefined" && typeof globalThis.crypto?.randomUUID === "function") {
      return globalThis.crypto.randomUUID();
    }
  } catch {
    /* fall through */
  }
  return "idem-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 14);
}
