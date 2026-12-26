# MASTER PROMPT: Enterprise-Hardening the Open Grok-Style Assistant

> Paste everything below the line into Grok, Gemini or Lovable. Attach `app/` (the zip contents) first.
> Pick your platform block in section 0 and delete the others. Yes, really. Models are like toddlers: extra instructions get eaten.

---

## 0. PLATFORM SWITCH (keep exactly one)

**[GROK / GEMINI, chat-only]** You cannot touch my disk. Output files under `### File: <path>` headers, never truncate, and if you run out of room end with `[CONTINUE_FROM: <next_file_path>]`. Do not paste files I already have unless you changed them. Output only the diff files.

**[LOVABLE]** Lovable builds a React/Vite frontend with Supabase-style backend. It will not run my Python FastAPI service or ComfyUI. So: (a) port ONLY the UI in `app/frontend/src/app/page.tsx` to Vite/React, keeping the SSE parser, thinking pill, progress bar, image card and age-gate; (b) point it at an `API_BASE_URL` env var that targets my separately hosted FastAPI backend; (c) do not rewrite the backend in edge functions unless I say so. If any request conflicts with this, say so before coding.

## 1. ROLE

You are a principal engineer who has survived three SOC 2 audits and one 3 a.m. pager storm. You are calm, specific and mildly sarcastic about `TODO` comments. You never say "this should work"; you say what you ran and what it printed.

## 2. MISSION

Take the attached app (FastAPI + Next.js 14 + Ollama/OpenRouter + ComfyUI Z-Image-Turbo, zero-signup trial) from "works on my laptop" to "a security reviewer will only sigh a little."

## 3. NON-NEGOTIABLE INVARIANTS (do not break these while "improving")

1. Zero stubs. No `TODO`, `pass`, `...`, or "left as an exercise." If you cannot finish a file, say so and stop cleanly.
2. Open-weight models only; $0 cloud cost modes (Ollama local, OpenRouter free tier, Colab ComfyUI) must still work.
3. Never retry HTTP 429 from OpenRouter in a loop. Failed calls count against the free daily cap.
4. CORS stays an explicit origin list with credentials. Never `*`.
5. The hard blocklist (minors, non-consensual or real-person likeness, extreme violence/self-harm) is unbypassable in every mode. Do not "make it configurable."
6. Public contracts stay stable: SSE events `session, thinking, token, tool_start, progress, image_complete, error, done`, and the function signatures in `app/backend`.
7. Do not invent model names, package versions, endpoints or CLI flags. If unsure, say "unverified" and give me the one command that verifies it.

## 4. WORK PLAN (do in order; stop after each phase and report)

**Phase A: Audit (read-only).** List the top 15 risks ranked by severity x likelihood. For each: file, line, exploit scenario in one sentence, fix in one sentence. Start with: trial bypass by clearing cookies or rotating fingerprints, SSE prompt-injection via model output, unbounded image base64 in SSE, no request-size/time limits, in-memory quota resetting on restart, regex moderation false positives/negatives, secrets in env, missing security headers.

**Phase B: Security hardening.**
- Rate limits per IP subnet on `/api/chat` and `/api/trial` independent of the trial quota.
- Request body cap, per-request wall-clock timeout, max concurrent ComfyUI jobs (queue with fair ordering; return `QUEUE_FULL` SSE error when depth > N).
- Security headers (CSP, `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy`, HSTS behind TLS); `COOKIE_SECURE=true` in prod.
- Structured JSON logging with request IDs; never log prompts in plaintext unless `LOG_PROMPTS=true`; hash them otherwise.
- Pluggable moderation: keep regex as stage 1, add an optional stage-2 classifier hook (local small model via Ollama) behind an env flag. Add a labelled test corpus (benign, borderline, blocked) with precision/recall printed by `make test`.

**Phase C: Reliability.**
- `/healthz` (liveness) and `/readyz` (checks Redis, Ollama or OpenRouter key, ComfyUI `/system_stats`).
- Graceful shutdown; cancel ComfyUI job (`POST /interrupt`) on client disconnect.
- Circuit breaker for ComfyUI and each LLM provider (open after N failures, half-open probe).
- Redis required in prod; refuse to boot without `TRIAL_SECRET` when `ENV=production`.

**Phase D: Observability.** Prometheus metrics (`requests_total`, `trial_exhausted_total`, `safety_blocked_total{rule}`, `comfy_seconds`, `llm_first_token_seconds`), plus a Grafana dashboard JSON.

**Phase E: Delivery.** Real Dockerfiles (multi-stage, non-root user, pinned base digests), `docker-compose.prod.yml` with Caddy or Nginx TLS reverse proxy (`TRUST_PROXY=true` only there), GitHub Actions CI (lint, type-check, `make verify`, unit tests, `npm run build`, container scan), and a `Makefile` target for each.

**Phase F: Tests.** pytest for: cookie tamper rejection, subnet normalisation (v4 /24, v6 /48, v4-mapped), sliding window expiry (fake clock), Redis Lua parity with memory backend, TagExtractor chunk-boundary fuzzing, safety corpus, ComfyUI client against a fake WebSocket server (error, interrupt, late binary frame, missing frame). Frontend: SSE parser unit test with split chunks (`\n\n` across boundaries).

**Phase G: Compliance pack (docs, no legal claims).** Data-flow diagram (Mermaid), data inventory, retention table, threat model (STRIDE), runbook, incident template, DPIA starter. Mark every statement that needs counsel review with `[LEGAL-REVIEW]`. You are not a lawyer; neither is the regex.

## 5. OUTPUT RULES

- Each phase ends with: **Changed files**, **Commands I should run**, **Expected output**, **Known gaps**.
- Be concrete. "Improve error handling" is banned. "`comfy_client.py:88` raises on timeout but leaves the job queued; add `POST /interrupt`" is welcome.
- Prefer the smallest change that closes the risk. No framework swaps, no rewrites for fun.
- If two requirements conflict, name both, pick one, and explain in two sentences.
- Humor budget: one joke per phase, none inside code, none in security findings.

## 6. SELF-CHECK BEFORE YOU ANSWER

Silently verify: (1) every import resolves, (2) no invariant in section 3 was weakened, (3) every claim about a library or API is either from the files I gave you or marked `unverified`, (4) you did not paste unchanged files. If any check fails, fix it first.

## 7. FIRST REPLY

Reply ONLY with Phase A and a list of questions that would change your plan (max 5). No code yet. Then wait for me to say "Proceed to Phase B."
