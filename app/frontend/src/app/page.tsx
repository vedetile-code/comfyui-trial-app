"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  generateIdempotencyKey,
  getDeviceFingerprint,
  safeLocalStorage,
  safeSessionStorage,
} from "@/lib/fingerprint";
import { consumeSSEStream } from "@/lib/sse";
import type {
  AspectRatio,
  ChatMessage,
  ContentMode,
  ImageResult,
  SSEErrorPayload,
  TrialInfo,
} from "@/types/chat";

const API = (process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").replace(/\/+$/, "");
const ASPECTS: AspectRatio[] = ["1:1", "16:9", "9:16", "4:5"];
const FOCUS_RING =
  "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-white";

const uid = () => Math.random().toString(36).slice(2) + Date.now().toString(36);

function fmtReset(s: number): string {
  const safe = Math.max(0, Math.floor(s));
  const h = Math.floor(safe / 3600);
  const m = Math.floor((safe % 3600) / 60);
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}

function resolveImageSrc(apiBase: string, data: Record<string, unknown>): string {
  const delivery = data.delivery;
  const imageUrl = typeof data.image_url === "string" ? data.image_url : "";
  const imageB64 = typeof data.image_b64 === "string" ? data.image_b64 : "";
  const fallback = typeof data.image === "string" ? data.image : "";
  const mime = typeof data.mime === "string" ? data.mime : "image/png";

  if (delivery === "url" || (!imageB64 && imageUrl)) {
    const rawUrl = imageUrl || fallback;
    if (!rawUrl) return "";
    if (/^https?:\/\//i.test(rawUrl) || rawUrl.startsWith("data:")) return rawUrl;
    if (apiBase) {
      try {
        return new URL(rawUrl, `${apiBase}/`).toString();
      } catch {
        return `${apiBase}${rawUrl.startsWith("/") ? "" : "/"}${rawUrl}`;
      }
    }
    return rawUrl;
  }

  if (delivery === "inline" || imageB64) {
    if (fallback.startsWith("data:image/")) return fallback;
    if (imageB64) return `data:${mime};base64,${imageB64}`;
  }

  if (fallback && !fallback.startsWith("data:") && !/^https?:\/\//i.test(fallback) && apiBase) {
    try {
      return new URL(fallback, `${apiBase}/`).toString();
    } catch {
      return fallback;
    }
  }
  return fallback;
}

function formatErrorPayload(payload: SSEErrorPayload): string {
  const code = payload.code || "";
  const retryAfter = typeof payload.retry_after_s === "number" ? payload.retry_after_s : null;
  const resetIn = typeof payload.reset_in_seconds === "number" ? payload.reset_in_seconds : null;

  if (code === "QUEUE_FULL") {
    return retryAfter && retryAfter > 0
      ? `Image queue is full. Please try again in ${retryAfter}s.`
      : payload.message || "The image generation queue is currently full. Please try again shortly.";
  }
  if (code === "CAPACITY_REACHED") {
    return payload.message || "Daily image generation capacity has been reached. Please try again later.";
  }
  if (code === "MAINTENANCE_MODE" || (code === "SERVER_BUSY" && payload.reason === "maintenance")) {
    return payload.message || "The service is temporarily in maintenance mode. Please try again later.";
  }
  if (code === "TRIAL_EXHAUSTED") {
    return resetIn !== null
      ? `Free trial exhausted. Resets in ${fmtReset(resetIn)}.`
      : payload.message || "Free trial limit reached. Please wait for your quota to reset.";
  }
  if (code === "RATE_LIMITED") {
    return retryAfter && retryAfter > 0
      ? `Too many requests. Please wait ${retryAfter}s and try again.`
      : payload.message || "Too many requests. Please wait a moment and try again.";
  }
  if (code === "UPSTREAM_RATE_LIMITED") {
    return "Upstream rate limited. Try again in a minute.";
  }
  if (code.startsWith("SAFETY_BLOCKED")) {
    return payload.message || "This request cannot be fulfilled under our safety policy.";
  }
  return payload.message || "An unexpected error occurred. Please try again.";
}

export default function Page() {
  const [hydrated, setHydrated] = useState(false);
  const [fp, setFp] = useState("");
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [mode, setMode] = useState<ContentMode>("standard");
  const [ageModal, setAgeModal] = useState(false);
  const [ageConfirming, setAgeConfirming] = useState(false);
  const [ageError, setAgeError] = useState<string | null>(null);
  const [aspect, setAspect] = useState<AspectRatio>("1:1");
  const [seedLock, setSeedLock] = useState(false);
  const [lockedSeed, setLockedSeed] = useState<number | null>(null);
  const [trial, setTrial] = useState<TrialInfo | null>(null);
  const [banner, setBanner] = useState<string | null>(null);

  const fpRef = useRef("");
  const trialTokenRef = useRef<string | null>(null);
  const ageTokenRef = useRef<string | null>(null);
  const modeRef = useRef<ContentMode>("standard");
  const endRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const modeToggleBtnRef = useRef<HTMLButtonElement>(null);
  const ageConfirmBtnRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    modeRef.current = mode;
  }, [mode]);

  const storeTrialToken = useCallback((token: unknown) => {
    if (typeof token === "string" && token.length > 0) {
      trialTokenRef.current = token;
      safeSessionStorage.setItem("trial_token", token);
    }
  }, []);

  const storeAgeToken = useCallback((token: unknown) => {
    if (typeof token === "string" && token.length > 0) {
      ageTokenRef.current = token;
      safeSessionStorage.setItem("age_token", token);
    }
  }, []);

  const clearAgeToken = useCallback(() => {
    ageTokenRef.current = null;
    safeSessionStorage.removeItem("age_token");
  }, []);

  const buildAuthHeaders = useCallback((deviceFp: string, extra?: Record<string, string>) => {
    const headers: Record<string, string> = {
      "X-Device-FP": deviceFp,
      ...extra,
    };
    if (trialTokenRef.current) {
      headers["Authorization"] = `Trial ${trialTokenRef.current}`;
    }
    if (ageTokenRef.current) {
      headers["X-Age-Token"] = ageTokenRef.current;
    }
    return headers;
  }, []);

  const syncTrial = useCallback(
    async (deviceFp: string, isAlive?: () => boolean) => {
      if (!deviceFp) return;
      try {
        const r = await fetch(`${API}/api/trial`, {
          credentials: "include",
          headers: buildAuthHeaders(deviceFp),
        });
        if (isAlive && !isAlive()) return;
        if (r.ok) {
          const data = (await r.json()) as TrialInfo;
          storeTrialToken(data.trial_token);
          setTrial(data);
          setBanner(null);
        } else if (r.status === 503) {
          const err = (await r.json().catch(() => ({}))) as SSEErrorPayload;
          setBanner(formatErrorPayload(err));
        }
      } catch {
        if (!isAlive || isAlive()) setBanner(`Cannot reach backend at ${API}`);
      }
    },
    [buildAuthHeaders, storeTrialToken]
  );

  useEffect(() => {
    trialTokenRef.current = safeSessionStorage.getItem("trial_token");
    ageTokenRef.current = safeSessionStorage.getItem("age_token");

    const savedMode = safeLocalStorage.getItem("content_mode");
    if (savedMode === "unfiltered_18_plus" && ageTokenRef.current) {
      setMode("unfiltered_18_plus");
    }
    const savedAspect = safeLocalStorage.getItem("aspect") as AspectRatio | null;
    if (savedAspect && ASPECTS.includes(savedAspect)) setAspect(savedAspect);

    let alive = true;
    getDeviceFingerprint().then(async (f) => {
      if (!alive) return;
      fpRef.current = f;
      setFp(f);
      setHydrated(true);
      await syncTrial(f, () => alive);
    });

    const onPageShow = (event: PageTransitionEvent) => {
      if (event.persisted && fpRef.current) {
        void syncTrial(fpRef.current);
      }
    };
    window.addEventListener("pageshow", onPageShow);

    return () => {
      alive = false;
      window.removeEventListener("pageshow", onPageShow);
    };
  }, [syncTrial]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  // Age modal keyboard Escape handling + focus management
  useEffect(() => {
    if (!ageModal) return;
    const prevFocused = document.activeElement as HTMLElement | null;
    const frame = requestAnimationFrame(() => {
      ageConfirmBtnRef.current?.focus();
    });
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !ageConfirming) {
        e.preventDefault();
        setAgeModal(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener("keydown", onKeyDown);
      if (prevFocused && typeof prevFocused.focus === "function") {
        prevFocused.focus();
      } else {
        modeToggleBtnRef.current?.focus();
      }
    };
  }, [ageModal, ageConfirming]);

  const patch = useCallback((id: string, fn: (m: ChatMessage) => ChatMessage) => {
    setMessages((prev) => prev.map((m) => (m.id === id ? fn(m) : m)));
  }, []);

  const toggleMode = () => {
    if (mode === "unfiltered_18_plus") {
      setMode("standard");
      safeLocalStorage.setItem("content_mode", "standard");
    } else if (ageTokenRef.current) {
      setMode("unfiltered_18_plus");
      safeLocalStorage.setItem("content_mode", "unfiltered_18_plus");
    } else {
      setAgeError(null);
      setAgeModal(true);
    }
  };

  const confirmAge = async () => {
    if (!fpRef.current || ageConfirming) return;
    setAgeConfirming(true);
    setAgeError(null);
    try {
      const res = await fetch(`${API}/api/age-confirm`, {
        method: "POST",
        credentials: "include",
        headers: buildAuthHeaders(fpRef.current, { "Content-Type": "application/json" }),
        body: JSON.stringify({ confirm18: true }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setAgeError(formatErrorPayload(data as SSEErrorPayload));
        return;
      }
      storeTrialToken(data.trial_token);
      storeAgeToken(data.age_token);
      safeLocalStorage.setItem("content_mode", "unfiltered_18_plus");
      setMode("unfiltered_18_plus");
      setAgeModal(false);
    } catch {
      setAgeError("Unable to reach the server to verify age confirmation. Please try again.");
    } finally {
      setAgeConfirming(false);
    }
  };

  const handleEvent = useCallback(
    (aid: string, event: string, rawData: unknown) => {
      const data = (rawData && typeof rawData === "object" ? rawData : {}) as Record<string, unknown>;
      switch (event) {
        case "session": {
          if (data.trial && typeof data.trial === "object") {
            setTrial(data.trial as TrialInfo);
          }
          storeTrialToken(data.trial_token);
          const effective = data.effective_content_mode;
          if (effective === "standard" && modeRef.current === "unfiltered_18_plus") {
            setMode("standard");
            clearAgeToken();
            safeLocalStorage.setItem("content_mode", "standard");
            setBanner("Unfiltered (18+) mode requires fresh age confirmation; switched to Standard mode.");
          }
          break;
        }
        case "thinking":
          if (typeof data.text === "string") {
            patch(aid, (m) => ({ ...m, thinking: (m.thinking || "") + data.text }));
          }
          break;
        case "token":
          if (typeof data.text === "string") {
            patch(aid, (m) => ({ ...m, content: m.content + data.text }));
          }
          break;
        case "tool_start":
          patch(aid, (m) => ({ ...m, generating: true, progress: { value: 0, max: 8 } }));
          break;
        case "progress":
          patch(aid, (m) => ({
            ...m,
            progress: {
              value: typeof data.value === "number" ? data.value : 0,
              max: typeof data.max === "number" ? data.max : 8,
            },
          }));
          break;
        case "image_complete": {
          const resolvedSrc = resolveImageSrc(API, data);
          const img: ImageResult = {
            image: resolvedSrc,
            delivery: data.delivery === "url" || data.delivery === "inline" ? data.delivery : undefined,
            image_url: typeof data.image_url === "string" ? data.image_url : undefined,
            image_b64: typeof data.image_b64 === "string" ? data.image_b64 : undefined,
            mime: typeof data.mime === "string" ? data.mime : "image/png",
            seed: typeof data.seed === "number" ? data.seed : 0,
            width: typeof data.width === "number" ? data.width : 1024,
            height: typeof data.height === "number" ? data.height : 1024,
            prompt: typeof data.prompt === "string" ? data.prompt : "",
            aspect_ratio: (ASPECTS.includes(data.aspect_ratio as AspectRatio)
              ? data.aspect_ratio
              : "1:1") as AspectRatio,
          };
          if (data.trial && typeof data.trial === "object") {
            setTrial(data.trial as TrialInfo);
          }
          setLockedSeed(img.seed);
          patch(aid, (m) => ({ ...m, generating: false, progress: null, image: img }));
          break;
        }
        case "error": {
          const payload = data as SSEErrorPayload;
          const msg = formatErrorPayload(payload);
          if (payload.code === "MAINTENANCE_MODE") {
            setBanner(msg);
          }
          patch(aid, (m) => ({
            ...m,
            generating: false,
            progress: null,
            error: msg,
            errorCode: payload.code || null,
          }));
          break;
        }
        case "done":
          patch(aid, (m) => ({ ...m, generating: false }));
          break;
      }
    },
    [patch, storeTrialToken, clearAgeToken]
  );

  const send = useCallback(
    async (text: string, forceSeed?: number | null) => {
      const t = text.trim();
      if (!t || busy || !fp) return;
      setBusy(true);
      setBanner(null);
      const userMsg: ChatMessage = { id: uid(), role: "user", content: t };
      const aid = uid();
      const asst: ChatMessage = { id: aid, role: "assistant", content: "", thinking: "", progress: null };
      const history = [...messages, userMsg]
        .filter((m) => m.content)
        .map((m) => ({ role: m.role, content: m.content }));
      setMessages((p) => [...p, userMsg, asst]);
      setInput("");
      const ctrl = new AbortController();
      abortRef.current = ctrl;
      const idempotencyKey = generateIdempotencyKey();

      try {
        const seed = forceSeed ?? (seedLock ? lockedSeed : null);
        const res = await fetch(`${API}/api/chat`, {
          method: "POST",
          credentials: "include",
          signal: ctrl.signal,
          headers: buildAuthHeaders(fp, {
            "Content-Type": "application/json",
            "Idempotency-Key": idempotencyKey,
          }),
          body: JSON.stringify({
            messages: history.slice(-30),
            content_mode: mode,
            aspect_ratio: aspect,
            seed,
          }),
        });

        if (!res.ok) {
          const errPayload = (await res.json().catch(() => ({}))) as SSEErrorPayload;
          const formatted = formatErrorPayload(errPayload);
          if (res.status === 429 && errPayload.code === "TRIAL_EXHAUSTED") {
            setTrial((p) =>
              p ? { ...p, chats_remaining: 0, reset_in_seconds: errPayload.reset_in_seconds ?? 0 } : p
            );
          }
          if (errPayload.code === "MAINTENANCE_MODE") {
            setBanner(formatted);
          }
          patch(aid, (m) => ({
            ...m,
            generating: false,
            progress: null,
            error: formatted,
            errorCode: errPayload.code || `HTTP_${res.status}`,
          }));
          return;
        }

        if (!res.body) throw new Error(`HTTP ${res.status}`);
        await consumeSSEStream(res.body, (ev, data) => handleEvent(aid, ev, data));
      } catch (e: unknown) {
        const err = e as { name?: string; message?: string };
        if (err?.name !== "AbortError") {
          patch(aid, (m) => ({
            ...m,
            generating: false,
            progress: null,
            error: `Connection error: ${err?.message ?? String(e)}`,
          }));
        }
      } finally {
        setBusy(false);
        abortRef.current = null;
      }
    },
    [busy, fp, messages, mode, aspect, seedLock, lockedSeed, patch, handleEvent, buildAuthHeaders]
  );

  const download = (img: ImageResult) => {
    const a = document.createElement("a");
    a.href = img.image;
    a.download = `grok-style-${img.seed}.png`;
    a.rel = "noopener noreferrer";
    a.click();
  };

  if (!hydrated) {
    return (
      <main className="flex h-screen items-center justify-center text-sm text-zinc-500" aria-busy="true">
        Loading…
      </main>
    );
  }

  return (
    <div className="mx-auto flex h-screen max-w-3xl flex-col px-4">
      <header className="flex items-center justify-between py-4">
        <div className="text-lg font-semibold tracking-tight">
          Open<span className="text-zinc-500">/Grok</span>
        </div>
        <div className="flex items-center gap-2 text-xs">
          {trial && (
            <span
              data-testid="trial-badge"
              aria-label={`${trial.images_remaining} of ${trial.image_limit} images and ${trial.chats_remaining} of ${trial.chat_limit} chats remaining`}
              className="rounded-full border border-ink-600 bg-ink-800 px-3 py-1"
              title={`Resets in ${fmtReset(trial.reset_in_seconds)}`}
            >
              <span aria-hidden="true">🖼</span> {trial.images_remaining}/{trial.image_limit} ·{" "}
              <span aria-hidden="true">💬</span> {trial.chats_remaining}/{trial.chat_limit}
            </span>
          )}
          <button
            ref={modeToggleBtnRef}
            type="button"
            onClick={toggleMode}
            aria-label={
              mode === "unfiltered_18_plus"
                ? "Content mode: Unfiltered 18+. Switch to Standard mode"
                : "Content mode: Standard. Switch to Unfiltered 18+ mode"
            }
            aria-pressed={mode === "unfiltered_18_plus"}
            className={`rounded-full border px-3 py-1 ${FOCUS_RING} ${
              mode === "unfiltered_18_plus"
                ? "border-red-500/60 bg-red-500/10 text-red-300"
                : "border-ink-600 bg-ink-800 text-zinc-300"
            }`}
          >
            {mode === "unfiltered_18_plus" ? "Unfiltered (18+)" : "Standard"}
          </button>
        </div>
      </header>

      {banner && (
        <div
          role="status"
          aria-live="polite"
          data-testid="status-banner"
          className="mb-2 rounded-lg bg-red-500/10 px-3 py-2 text-sm text-red-300"
        >
          {banner}
        </div>
      )}

      <main
        className="flex-1 space-y-5 overflow-y-auto pb-4"
        aria-label="Conversation"
        aria-live="polite"
        aria-relevant="additions text"
      >
        {messages.length === 0 && (
          <div className="mt-24 text-center text-zinc-500">
            <h1 className="text-2xl font-normal text-zinc-200">What do you want to see?</h1>
            <p className="mt-2 text-sm">Chat, or ask for an image — prompts are expanded automatically.</p>
          </div>
        )}
        {messages.map((m) => (
          <div key={m.id} className={m.role === "user" ? "flex justify-end" : ""}>
            <div className={m.role === "user" ? "max-w-[85%] rounded-2xl bg-ink-700 px-4 py-2" : "w-full"}>
              {m.thinking ? (
                <details
                  className="mb-2"
                  open={m.thinkingOpen}
                  onToggle={(e) =>
                    patch(m.id, (x) => ({ ...x, thinkingOpen: (e.target as HTMLDetailsElement).open }))
                  }
                >
                  <summary
                    className={`inline-flex cursor-pointer select-none items-center gap-1 rounded-full border border-ink-600 bg-ink-800 px-3 py-1 text-xs text-zinc-400 ${FOCUS_RING}`}
                  >
                    {busy && !m.content ? "Thinking…" : "Thought process"}
                  </summary>
                  <div className="mt-2 whitespace-pre-wrap border-l border-ink-600 pl-3 text-xs text-zinc-500">
                    {m.thinking}
                  </div>
                </details>
              ) : null}
              {m.content && (
                <div className="prose-chat text-[15px]">
                  {m.content.split("\n\n").map((p, i) => (
                    <p key={i}>{p}</p>
                  ))}
                </div>
              )}
              {m.generating && m.progress && (
                <div
                  className="mt-2 w-full max-w-md"
                  role="progressbar"
                  aria-label="Image rendering progress"
                  aria-valuemin={0}
                  aria-valuemax={m.progress.max || 8}
                  aria-valuenow={m.progress.value}
                >
                  <div className="mb-1 flex justify-between text-xs text-zinc-400">
                    <span>Rendering</span>
                    <span>
                      {m.progress.value}/{m.progress.max || 8}
                    </span>
                  </div>
                  <div className="h-1.5 overflow-hidden rounded-full bg-ink-700">
                    <div
                      className="h-full animate-pulseBar rounded-full bg-white transition-all"
                      style={{
                        width: `${m.progress.max ? (m.progress.value / m.progress.max) * 100 : 5}%`,
                      }}
                    />
                  </div>
                </div>
              )}
              {m.image && (
                <figure className="mt-2 w-full max-w-md overflow-hidden rounded-2xl border border-ink-600 bg-ink-800">
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  <img
                    src={m.image.image}
                    alt={
                      m.image.prompt
                        ? `Generated image: ${m.image.prompt}`
                        : `Generated image (seed ${m.image.seed})`
                    }
                    className="w-full"
                  />
                  <figcaption className="flex items-center justify-between gap-2 px-3 py-2 text-xs text-zinc-400">
                    <span>seed {m.image.seed}</span>
                    <div className="flex gap-2">
                      <button
                        type="button"
                        className={`rounded-full border border-ink-600 px-3 py-1 hover:bg-ink-700 disabled:opacity-40 ${FOCUS_RING}`}
                        disabled={busy}
                        onClick={() =>
                          void send(`Remix this image with a fresh variation: ${m.image!.prompt}`, null)
                        }
                      >
                        Remix
                      </button>
                      <button
                        type="button"
                        className={`rounded-full border border-ink-600 px-3 py-1 hover:bg-ink-700 ${FOCUS_RING}`}
                        onClick={() => {
                          setSeedLock(true);
                          setLockedSeed(m.image!.seed);
                        }}
                      >
                        Lock seed
                      </button>
                      <button
                        type="button"
                        className={`rounded-full border border-ink-600 px-3 py-1 hover:bg-ink-700 ${FOCUS_RING}`}
                        onClick={() => download(m.image!)}
                      >
                        Download PNG
                      </button>
                    </div>
                  </figcaption>
                </figure>
              )}
              {m.error && (
                <div
                  role="alert"
                  data-testid="message-error"
                  className="mt-2 rounded-lg bg-red-500/10 px-3 py-2 text-sm text-red-300"
                >
                  {m.error}
                </div>
              )}
            </div>
          </div>
        ))}
        <div ref={endRef} />
      </main>

      <footer className="pb-4">
        <div className="mb-2 flex flex-wrap items-center gap-2 text-xs text-zinc-400" role="group" aria-label="Image aspect ratio">
          {ASPECTS.map((a) => (
            <button
              key={a}
              type="button"
              aria-pressed={aspect === a}
              aria-label={`Aspect ratio ${a}`}
              onClick={() => {
                setAspect(a);
                safeLocalStorage.setItem("aspect", a);
              }}
              className={`rounded-full border px-3 py-1 ${FOCUS_RING} ${
                aspect === a ? "border-white text-white" : "border-ink-600"
              }`}
            >
              {a}
            </button>
          ))}
          <label className="ml-auto flex cursor-pointer items-center gap-1">
            <input
              type="checkbox"
              checked={seedLock}
              onChange={(e) => setSeedLock(e.target.checked)}
              className={FOCUS_RING}
            />{" "}
            Seed lock{seedLock && lockedSeed !== null ? ` (${lockedSeed})` : ""}
          </label>
        </div>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void send(input);
          }}
          className="flex items-end gap-2 rounded-2xl border border-ink-600 bg-ink-800 p-2"
        >
          <textarea
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void send(input);
              }
            }}
            rows={1}
            aria-label="Message prompt"
            placeholder="Ask anything or describe an image…"
            className="max-h-40 flex-1 resize-none bg-transparent px-2 py-2 text-[15px] outline-none placeholder:text-zinc-600"
          />
          {busy ? (
            <button
              type="button"
              aria-label="Stop generation"
              onClick={() => abortRef.current?.abort()}
              className={`rounded-xl bg-ink-600 px-4 py-2 text-sm ${FOCUS_RING}`}
            >
              Stop
            </button>
          ) : (
            <button
              type="submit"
              aria-label="Send message"
              disabled={!input.trim()}
              className={`rounded-xl bg-white px-4 py-2 text-sm font-medium text-black disabled:opacity-30 ${FOCUS_RING}`}
            >
              Send
            </button>
          )}
        </form>
      </footer>

      {ageModal && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="age-modal-title"
          aria-describedby="age-modal-desc"
        >
          <div className="w-full max-w-sm rounded-2xl border border-ink-600 bg-ink-900 p-5">
            <h2 id="age-modal-title" className="text-lg font-semibold">
              Age confirmation
            </h2>
            <p id="age-modal-desc" className="mt-2 text-sm text-zinc-400">
              Unfiltered mode allows consensual adult and mature fictional themes. Content involving
              minors, real people&apos;s likeness, non-consensual acts, or extreme violence stays
              blocked.
            </p>
            {ageError && (
              <div role="alert" className="mt-3 rounded-lg bg-red-500/10 px-3 py-2 text-xs text-red-300">
                {ageError}
              </div>
            )}
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                disabled={ageConfirming}
                className={`rounded-xl border border-ink-600 px-4 py-2 text-sm disabled:opacity-40 ${FOCUS_RING}`}
                onClick={() => setAgeModal(false)}
              >
                Cancel
              </button>
              <button
                ref={ageConfirmBtnRef}
                type="button"
                disabled={ageConfirming}
                className={`rounded-xl bg-white px-4 py-2 text-sm font-medium text-black disabled:opacity-40 ${FOCUS_RING}`}
                onClick={() => void confirmAge()}
              >
                {ageConfirming ? "Confirming…" : "I am 18 or older"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
