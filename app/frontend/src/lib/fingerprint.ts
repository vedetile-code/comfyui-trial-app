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
  const n = navigator;
  const s = window.screen;
  let tz = "";
  try {
    tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  } catch {
    tz = "";
  }
  return [n.userAgent, n.language, n.platform, n.hardwareConcurrency ?? 0, s.width, s.height, s.colorDepth, window.devicePixelRatio, tz].join("|");
}

export async function getDeviceFingerprint(): Promise<string> {
  const raw = rawSignals();
  try {
    if (typeof window !== "undefined" && window.crypto && window.crypto.subtle) {
      const buf = await window.crypto.subtle.digest("SHA-256", new TextEncoder().encode(raw));
      return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join("");
    }
  } catch {
    /* fall through to FNV-1a */
  }
  return fnv1a64(raw) + fnv1a64(raw.split("").reverse().join(""));
}
