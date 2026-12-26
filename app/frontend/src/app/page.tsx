"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { getDeviceFingerprint } from "@/lib/fingerprint";
import type { AspectRatio, ChatMessage, ContentMode, ImageResult, TrialInfo } from "@/types/chat";

const API = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
const ASPECTS: AspectRatio[] = ["1:1", "16:9", "9:16", "4:5"];
const uid = () => Math.random().toString(36).slice(2) + Date.now().toString(36);

function fmtReset(s: number): string {
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}

export default function Page() {
  const [hydrated, setHydrated] = useState(false);
  const [fp, setFp] = useState("");
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [mode, setMode] = useState<ContentMode>("standard");
  const [ageModal, setAgeModal] = useState(false);
  const [aspect, setAspect] = useState<AspectRatio>("1:1");
  const [seedLock, setSeedLock] = useState(false);
  const [lockedSeed, setLockedSeed] = useState<number | null>(null);
  const [trial, setTrial] = useState<TrialInfo | null>(null);
  const [banner, setBanner] = useState<string | null>(null);
  const endRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    const saved = window.localStorage.getItem("content_mode");
    const verified = window.localStorage.getItem("age_verified") === "1";
    if (saved === "unfiltered_18_plus" && verified) setMode("unfiltered_18_plus");
    const savedAspect = window.localStorage.getItem("aspect") as AspectRatio | null;
    if (savedAspect && ASPECTS.includes(savedAspect)) setAspect(savedAspect);
    let alive = true;
    getDeviceFingerprint().then(async (f) => {
      if (!alive) return;
      setFp(f);
      setHydrated(true);
      try {
        const r = await fetch(`${API}/api/trial`, { credentials: "include", headers: { "X-Device-FP": f } });
        if (r.ok && alive) setTrial(await r.json());
      } catch {
        if (alive) setBanner(`Cannot reach backend at ${API}`);
      }
    });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  const patch = useCallback((id: string, fn: (m: ChatMessage) => ChatMessage) => {
    setMessages((prev) => prev.map((m) => (m.id === id ? fn(m) : m)));
  }, []);

  const toggleMode = () => {
    if (mode === "unfiltered_18_plus") {
      setMode("standard");
      window.localStorage.setItem("content_mode", "standard");
    } else if (window.localStorage.getItem("age_verified") === "1") {
      setMode("unfiltered_18_plus");
      window.localStorage.setItem("content_mode", "unfiltered_18_plus");
    } else setAgeModal(true);
  };

  const confirmAge = () => {
    window.localStorage.setItem("age_verified", "1");
    window.localStorage.setItem("content_mode", "unfiltered_18_plus");
    setMode("unfiltered_18_plus");
    setAgeModal(false);
  };

  const handleEvent = useCallback(
    (aid: string, event: string, data: any) => {
      switch (event) {
        case "session":
          setTrial(data.trial);
          break;
        case "thinking":
          patch(aid, (m) => ({ ...m, thinking: (m.thinking || "") + data.text }));
          break;
        case "token":
          patch(aid, (m) => ({ ...m, content: m.content + data.text }));
          break;
        case "tool_start":
          patch(aid, (m) => ({ ...m, generating: true, progress: { value: 0, max: 8 } }));
          break;
        case "progress":
          patch(aid, (m) => ({ ...m, progress: { value: data.value, max: data.max } }));
          break;
        case "image_complete": {
          const img: ImageResult = { image: data.image, seed: data.seed, width: data.width, height: data.height, prompt: data.prompt, aspect_ratio: data.aspect_ratio };
          if (data.trial) setTrial(data.trial);
          setLockedSeed(data.seed);
          patch(aid, (m) => ({ ...m, generating: false, progress: null, image: img }));
          break;
        }
        case "error":
          patch(aid, (m) => ({ ...m, generating: false, progress: null, error: data.code === "UPSTREAM_RATE_LIMITED" ? "Upstream rate limited. Try again in a minute." : data.message }));
          break;
        case "done":
          patch(aid, (m) => ({ ...m, generating: false }));
          break;
      }
    },
    [patch]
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
      const history = [...messages, userMsg].filter((m) => m.content).map((m) => ({ role: m.role, content: m.content }));
      setMessages((p) => [...p, userMsg, asst]);
      setInput("");
      const ctrl = new AbortController();
      abortRef.current = ctrl;
      try {
        const seed = forceSeed ?? (seedLock ? lockedSeed : null);
        const res = await fetch(`${API}/api/chat`, {
          method: "POST",
          credentials: "include",
          signal: ctrl.signal,
          headers: { "Content-Type": "application/json", "X-Device-FP": fp },
          body: JSON.stringify({ messages: history.slice(-30), content_mode: mode, aspect_ratio: aspect, seed }),
        });
        if (res.status === 429) {
          const j = await res.json();
          patch(aid, (m) => ({ ...m, error: `Free trial exhausted. Resets in ${fmtReset(j.reset_in_seconds ?? 0)}.` }));
          setTrial((p) => (p ? { ...p, chats_remaining: 0, reset_in_seconds: j.reset_in_seconds ?? 0 } : p));
          return;
        }
        if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let textBuffer = "";
        const dispatch = (block: string) => {
          let ev = "message";
          const dataLines: string[] = [];
          for (const line of block.split("\n")) {
            if (line.startsWith("event:")) ev = line.slice(6).trim();
            else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
          }
          if (!dataLines.length) return;
          try {
            handleEvent(aid, ev, JSON.parse(dataLines.join("\n")));
          } catch {
            /* ignore malformed block */
          }
        };
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          textBuffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
          const parts = textBuffer.split("\n\n");
          textBuffer = parts.pop() ?? "";
          for (const p of parts) dispatch(p);
        }
        textBuffer += decoder.decode();
        if (textBuffer.trim()) dispatch(textBuffer);
      } catch (e: any) {
        if (e?.name !== "AbortError") patch(aid, (m) => ({ ...m, error: `Connection error: ${e?.message ?? e}` }));
      } finally {
        setBusy(false);
        abortRef.current = null;
      }
    },
    [busy, fp, messages, mode, aspect, seedLock, lockedSeed, patch, handleEvent]
  );

  const download = (img: ImageResult) => {
    const a = document.createElement("a");
    a.href = img.image;
    a.download = `grok-style-${img.seed}.png`;
    a.click();
  };

  if (!hydrated) {
    return <main className="flex h-screen items-center justify-center text-sm text-zinc-500">Loading…</main>;
  }

  return (
    <main className="mx-auto flex h-screen max-w-3xl flex-col px-4">
      <header className="flex items-center justify-between py-4">
        <div className="text-lg font-semibold tracking-tight">Open<span className="text-zinc-500">/Grok</span></div>
        <div className="flex items-center gap-2 text-xs">
          {trial && (
            <span className="rounded-full border border-ink-600 bg-ink-800 px-3 py-1" title={`Resets in ${fmtReset(trial.reset_in_seconds)}`}>
              🖼 {trial.images_remaining}/{trial.image_limit} · 💬 {trial.chats_remaining}/{trial.chat_limit}
            </span>
          )}
          <button onClick={toggleMode} className={`rounded-full border px-3 py-1 ${mode === "unfiltered_18_plus" ? "border-red-500/60 bg-red-500/10 text-red-300" : "border-ink-600 bg-ink-800 text-zinc-300"}`}>
            {mode === "unfiltered_18_plus" ? "Unfiltered (18+)" : "Standard"}
          </button>
        </div>
      </header>

      {banner && <div className="mb-2 rounded-lg bg-red-500/10 px-3 py-2 text-sm text-red-300">{banner}</div>}

      <section className="flex-1 space-y-5 overflow-y-auto pb-4">
        {messages.length === 0 && (
          <div className="mt-24 text-center text-zinc-500">
            <div className="text-2xl text-zinc-200">What do you want to see?</div>
            <div className="mt-2 text-sm">Chat, or ask for an image — prompts are expanded automatically.</div>
          </div>
        )}
        {messages.map((m) => (
          <div key={m.id} className={m.role === "user" ? "flex justify-end" : ""}>
            <div className={m.role === "user" ? "max-w-[85%] rounded-2xl bg-ink-700 px-4 py-2" : "w-full"}>
              {m.thinking ? (
                <details className="mb-2" open={m.thinkingOpen} onToggle={(e) => patch(m.id, (x) => ({ ...x, thinkingOpen: (e.target as HTMLDetailsElement).open }))}>
                  <summary className="inline-flex cursor-pointer select-none items-center gap-1 rounded-full border border-ink-600 bg-ink-800 px-3 py-1 text-xs text-zinc-400">
                    {busy && !m.content ? "Thinking…" : "Thought process"}
                  </summary>
                  <div className="mt-2 whitespace-pre-wrap border-l border-ink-600 pl-3 text-xs text-zinc-500">{m.thinking}</div>
                </details>
              ) : null}
              {m.content && <div className="prose-chat text-[15px]">{m.content.split("\n\n").map((p, i) => <p key={i}>{p}</p>)}</div>}
              {m.generating && m.progress && (
                <div className="mt-2 w-full max-w-md">
                  <div className="mb-1 flex justify-between text-xs text-zinc-400">
                    <span>Rendering</span>
                    <span>{m.progress.value}/{m.progress.max || 8}</span>
                  </div>
                  <div className="h-1.5 overflow-hidden rounded-full bg-ink-700">
                    <div className="h-full animate-pulseBar rounded-full bg-white transition-all" style={{ width: `${m.progress.max ? (m.progress.value / m.progress.max) * 100 : 5}%` }} />
                  </div>
                </div>
              )}
              {m.image && (
                <div className="mt-2 w-full max-w-md overflow-hidden rounded-2xl border border-ink-600 bg-ink-800">
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  <img src={m.image.image} alt={m.image.prompt} className="w-full" />
                  <div className="flex items-center justify-between gap-2 px-3 py-2 text-xs text-zinc-400">
                    <span>seed {m.image.seed}</span>
                    <div className="flex gap-2">
                      <button className="rounded-full border border-ink-600 px-3 py-1 hover:bg-ink-700" disabled={busy} onClick={() => send(`Remix this image with a fresh variation: ${m.image!.prompt}`, null)}>Remix</button>
                      <button className="rounded-full border border-ink-600 px-3 py-1 hover:bg-ink-700" onClick={() => { setSeedLock(true); setLockedSeed(m.image!.seed); }}>Lock seed</button>
                      <button className="rounded-full border border-ink-600 px-3 py-1 hover:bg-ink-700" onClick={() => download(m.image!)}>Download PNG</button>
                    </div>
                  </div>
                </div>
              )}
              {m.error && <div className="mt-2 rounded-lg bg-red-500/10 px-3 py-2 text-sm text-red-300">{m.error}</div>}
            </div>
          </div>
        ))}
        <div ref={endRef} />
      </section>

      <footer className="pb-4">
        <div className="mb-2 flex flex-wrap items-center gap-2 text-xs text-zinc-400">
          {ASPECTS.map((a) => (
            <button key={a} onClick={() => { setAspect(a); window.localStorage.setItem("aspect", a); }} className={`rounded-full border px-3 py-1 ${aspect === a ? "border-white text-white" : "border-ink-600"}`}>{a}</button>
          ))}
          <label className="ml-auto flex cursor-pointer items-center gap-1">
            <input type="checkbox" checked={seedLock} onChange={(e) => setSeedLock(e.target.checked)} /> Seed lock{seedLock && lockedSeed !== null ? ` (${lockedSeed})` : ""}
          </label>
        </div>
        <form onSubmit={(e) => { e.preventDefault(); void send(input); }} className="flex items-end gap-2 rounded-2xl border border-ink-600 bg-ink-800 p-2">
          <textarea
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); void send(input); } }}
            rows={1}
            placeholder="Ask anything or describe an image…"
            className="max-h-40 flex-1 resize-none bg-transparent px-2 py-2 text-[15px] outline-none placeholder:text-zinc-600"
          />
          {busy ? (
            <button type="button" onClick={() => abortRef.current?.abort()} className="rounded-xl bg-ink-600 px-4 py-2 text-sm">Stop</button>
          ) : (
            <button type="submit" disabled={!input.trim()} className="rounded-xl bg-white px-4 py-2 text-sm font-medium text-black disabled:opacity-30">Send</button>
          )}
        </form>
      </footer>

      {ageModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
          <div className="w-full max-w-sm rounded-2xl border border-ink-600 bg-ink-900 p-5">
            <h2 className="text-lg font-semibold">Age confirmation</h2>
            <p className="mt-2 text-sm text-zinc-400">Unfiltered mode allows consensual adult and mature fictional themes. Content involving minors, real people&apos;s likeness, non-consensual acts, or extreme violence stays blocked.</p>
            <div className="mt-4 flex justify-end gap-2">
              <button className="rounded-xl border border-ink-600 px-4 py-2 text-sm" onClick={() => setAgeModal(false)}>Cancel</button>
              <button className="rounded-xl bg-white px-4 py-2 text-sm font-medium text-black" onClick={confirmAge}>I am 18 or older</button>
            </div>
          </div>
        </div>
      )}
    </main>
  );
}
