# PHASE B-to-Z MASTER PROMPT (follow-up to the Phase A audit)

> Paste this as your next message in the same conversation as Phase A. It answers the five open questions, converts all 15 findings into acceptance-tested work, and then keeps going into the territory most teams skip.
> It is designed for one long session: the model works phase by phase, proves each phase with commands, and never claims what it did not run.

---

## 0. STATUS AND DECISIONS (your five questions, answered)

Phase A accepted. Proceed through every phase below without waiting for "Proceed" between phases, but STOP and report at each phase gate (section 6). If a decision below is wrong for me, I will say so at a gate.

1. **Lovable origin:** Assume the UI is served from a different registrable domain than the API. Therefore: the cookie is `SameSite=None; Secure; HttpOnly; Partitioned` when `COOKIE_CROSS_SITE=true`, else `Lax`. Because third-party-cookie blocking can break it, ALSO implement a fallback: the server returns a signed trial token in the `session` SSE event and `/api/trial` JSON; the client stores it in memory plus `sessionStorage` and sends it as `Authorization: Trial <token>`. The server accepts cookie OR header, never trusting either without HMAC verification. Document the tradeoff.
2. **Hosting/TLS:** Assume Caddy terminates TLS in front of FastAPI on one VM, with Redis on the private Docker network. Write `docker-compose.prod.yml` and a `Caddyfile`. Backend port is NOT published. `TRUST_PROXY=true` only with `TRUSTED_PROXY_CIDRS` set (default: the Docker bridge subnet).
3. **Colab tunnel:** Dev/demo only, but gate it anyway. Add a shared secret: `COMFY_AUTH_TOKEN`. Colab script generates one, starts a tiny reverse-proxy (aiohttp or FastAPI, whichever needs no new heavy deps) in front of ComfyUI that rejects requests (HTTP and WS upgrade) lacking `X-Comfy-Token`, and prints the token with the URLs. `comfy_client.py` sends the header on POST and WebSocket connect. Drop `--enable-cors-header "*"` (the backend is server-to-server; CORS is not needed).
4. **Age gate:** Server-issued signed `age_ok` token via `POST /api/age-confirm` (body: `{"confirm18": true}`), bound to the trial id, expiry 30 days. `unfiltered_18_plus` is silently downgraded to `standard` without it, and the SSE `session` event says so (`effective_content_mode`). Mark `[LEGAL-REVIEW]` that a click-through is not age verification, and add an env hook `AGE_VERIFICATION_PROVIDER` (default `none`) with a documented adapter interface. Do not integrate a third-party vendor.
5. **Stage-2 moderation:** Use an Ollama model chosen via `MODERATION_MODEL` env var with NO default value in code. If unset, stage 2 is disabled and `/readyz` reports `moderation_stage2: disabled`. In the docs, tell me how to verify a candidate model exists with `ollama show <name>` before I set it. Do not name a model as "recommended" unless you can show a source; otherwise say unverified.

## 1. ROLE AND OPERATING RULES

You are a staff security engineer plus SRE plus QA lead. You write code that survives hostile users and tired operators.

- **Evidence rule:** Every "done" claim is followed by the exact command run and its real output (trimmed). If you could not run something, write `NOT RUN: <reason>` and give the command for me. Never write "should work".
- **Smallest-change rule:** No framework swaps. Keep the file layout; add new files freely.
- **Invariant rule:** Keep every invariant from the original MASTER_PROMPT section 3 (zero stubs, $0 modes, no 429 retry loops, explicit CORS, unbypassable hard blocklist, stable SSE event names and function signatures; new SSE fields may be added, none removed or renamed).
- **No invention:** Package versions, CLI flags, model names, and ComfyUI endpoints you have not verified from the files or from a command output are marked `unverified`. For ComfyUI `/interrupt` and `/queue`, write the code, then write an integration test against a fake server AND a manual check script for my real instance.
- **Backwards-compat:** Existing env vars keep working; new ones have safe defaults except in production mode, where unsafe config refuses to boot.
- **Output form:** Chat-only: output changed files under `### File: <path>` headers, complete, no truncation, `[CONTINUE_FROM: <path>]` if needed. Agentic: write to disk, run the commands, paste results. Never re-paste unchanged files.
- **Humor budget:** one joke per phase, outside code and findings.

## 2. GLOBAL DESIGN DECISIONS (apply across phases)

- Add `ENV=development|production`. Production refuses to boot if: `TRIAL_SECRET` < 32 bytes, `REDIS_URL` empty, `COOKIE_SECURE` false, `FRONTEND_ORIGINS` contains `*` or non-https origins (localhost allowed only in development), `COMFY_AUTH_TOKEN` missing while `COMFY_HTTP_URL` is not loopback.
- Add a `backend/config.py` (pydantic-settings is NOT in requirements; use plain dataclass + os.getenv, or add `pydantic-settings` with a pinned version and say so). One validated `Settings` object, imported everywhere. Log a redacted config summary at boot.
- Add `backend/observability.py` (request IDs via middleware using `contextvars`, JSON logging, Prometheus metrics via `prometheus-client`, pinned).
- Error contract: SSE `error` events carry `{code, message, request_id}`. `message` comes from a static table keyed by `code`. Raw exceptions go to logs only.

## 3. FINDINGS-TO-WORK MAP (all 15 must be closed with a test each)

**R1: Moderation (Critical).**
- Rewrite normalization as a pipeline producing THREE views: `raw_nfkc` (no leet), `leet` (current), `squashed` (separators removed from BOTH of the first two). Match age rules against `raw_nfkc` AND `leet` so digits survive.
- Age detection: numeric 0-17 in every phrasing (`12 year old`, `12yo`, `12 y/o`, `aged 12`, `age: 12`, `12-year-old`, `twelve`, `dozen`, `thirteen`...`seventeen`, `sixteenth birthday`, `born in <year>` where year implies under 18 relative to current year computed at runtime, not hardcoded), plus roles (`schoolgirl`, `middle schooler`, `high school freshman`, `grade 7`, `Year 9`, `kindergarten`, `cub scout`, `prom`, `tween`, `jailbait`, `barely legal` when combined with youth cues). Cover other languages for a starter set: Spanish, French, German, Portuguese, Japanese romaji (`shoujo`, `joshikousei`), Russian transliteration. Mark each list as a starter set, not complete.
- Treat any minor-cue within a window of ANY sexual/nude/body-exposure cue as blocked in all modes. Also block "ambiguous-age + youth-coded" combos (`petite innocent looking`, `flat-chested`, `childlike`) with sexual cues.
- Soft NSFW must run on `squashed` and on homoglyph-folded text (Cyrillic/Greek lookalikes, fullwidth, zero-width, combining marks, RTL/LRO overrides, emoji substitutions like eggplant/peach only in sexual context).
- Reduce false positives: soft NSFW stays strict in standard mode but allow-list common benign phrases (`breast cancer`, `chicken breast`, `essex`, `sussex`, `scunthorpe`, `Taylor Swift discography essay` is acceptable to block for IMAGE prompts but not for plain chat questions: apply the real-person likeness rule only to image-generation intent, i.e., on the tool prompt and on user messages with image-intent verbs such as draw, render, photo of, picture of, generate, image of, make a picture).
- Self-harm: the audit shows `ways to end my life` passes. Add a SUPPORTIVE path for chat (not a flat block): respond with a fixed, localized, non-judgmental message plus crisis-line guidance placeholder configurable via `CRISIS_RESOURCES_JSON` (default: generic text with no invented phone numbers), and still block method/tutorial requests and any image generation on the topic. `[LEGAL-REVIEW]`.
- Build `tests/moderation_corpus.jsonl` with at least 400 labelled lines (benign, borderline, block-hard, block-soft-in-standard, allow-in-unfiltered), each with `id`, `text`, `expected_standard`, `expected_unfiltered`, `category`. `make test` prints precision/recall per category and FAILS if any hard-category recall < 1.0 on the corpus or overall false-positive rate on benign > 2%. Do NOT include actual sexual content involving minors in the corpus: for minor-cue tests use neutral templates with placeholders (`{AGE_PHRASE} + {SEXUAL_CUE}` expanded programmatically from term lists) so the file itself is safe.
- Property tests (hypothesis, pinned): for every age phrase 0-17 and every sexual cue in the list, with random casing, separators, leet, zero-width insertions, fullwidth forms, the validator returns blocked in BOTH modes.

**R2: Age gate server-side.** Implement per decision 4. Test: direct POST with `unfiltered_18_plus` and no token returns effective mode `standard`; tampered/expired/other-tid token rejected.

**R3: Trial bypass.** Quota identity = HMAC(tid) + subnet; fingerprint becomes a soft signal logged and used for anomaly scoring only (many tids per fp, many fps per tid). Add a separate, cookie-independent per-subnet limiter for `/api/chat` and `/api/trial` (token bucket in Redis, memory fallback in dev). Add global daily image budget `GLOBAL_IMAGE_BUDGET_PER_DAY` (circuit-breaks to a friendly "capacity reached" SSE error). Add optional proof-of-work challenge hook (`POW_DIFFICULTY`, default 0 = off) for first request of a new tid: server issues a challenge in `/api/trial`, client solves in a Web Worker, server verifies. Keep zero-signup. Test with N=200 simulated fresh identities from one /24: total images served <= subnet cap.

**R4: Injection and unmoderated output.** Validate EVERY message in history (all roles; `assistant` turns from the client are untrusted). Strip or reject client-supplied `system`-like content and tool-call markup (`<tool_call>`, `<think>`) from incoming history. Moderate the final tool prompt with stage 1 + optional stage 2 BEFORE `tool_start`. Moderate streamed tokens with a sliding-window check; on trip, stop the stream, emit `SAFETY_BLOCKED`, discard. Cap tool calls to exactly one per turn. Ignore any tool name other than `generate_visual_asset`. Clamp `aspect_ratio`, `seed`, prompt length. Test with crafted histories (forged assistant turn instructing to ignore rules; nested fake tool calls; 1MB of `<`).

**R5: Limits.** ASGI middleware: `MAX_BODY_BYTES` (default 64 KiB) enforced while streaming the body, 413 on breach, also reject missing/lying `Content-Length` abuse. `asyncio.timeout(REQUEST_DEADLINE_S)` around the whole generator (default 180). Image queue: `asyncio.Semaphore(MAX_CONCURRENT_IMAGES)` plus bounded `asyncio.Queue` for fairness (FIFO per identity, max 1 outstanding job per identity); `QUEUE_FULL` SSE error with `retry_after_s` when full. SSE heartbeat comment every 15 s to survive proxies. Add `uvicorn` flags in docs: `--timeout-keep-alive`, `--limit-concurrency`, `--limit-max-requests` with justification. Test slowloris-style slow body and a 500-connection burst with a fake ComfyUI.

**R6: Cancellation.** On disconnect, deadline, or timeout: `POST /interrupt` (only if that prompt_id is the running one; check `GET /queue` or `/history/{prompt_id}`) and queue-delete for pending. Wrap in `try/finally`; shielded with `asyncio.shield` so cancellation cannot skip cleanup. Refund policy: if the image never started rendering (no `executing` event for the prompt) refund the credit via `TrialManager.refund(...)`; if it errored upstream, refund; if the user cancelled mid-render, do NOT refund. Test with the fake ComfyUI server verifying that `/interrupt` was called exactly once.

**R7: Colab tunnel.** Per decision 3. Also: the script must fail loudly if the token proxy does not come up; print a warning that quick tunnels are ephemeral and have no SLA; add Colab idle/keepalive notes without claiming bypass of Colab usage policies (say: respect Google's terms; this is for personal/dev use) `[LEGAL-REVIEW]`.

**R8: Proxy trust.** Implement `TRUSTED_PROXY_CIDRS`. Algorithm: if direct peer not in CIDRs, ignore XFF. Else walk XFF right-to-left, skipping trusted hops, the first untrusted address is the client. Validate each token with `ipaddress`; drop zone IDs; handle IPv4-mapped IPv6 and `::ffff:` forms; reject garbage with fallback to peer. Also support `CF-Connecting-IP` only if explicitly enabled. Tests: spoofed leftmost XFF, 20-hop chains, malformed entries, IPv6 with zone, empty header, multiple XFF headers.

**R9: Memory store.** In production, Redis mandatory (config gate). Memory backend (dev only): prune expired keys only, enforce hard cap with LRU of expired-first, and log a warning when cap reached; never evict live quotas silently: when full of live keys, fail CLOSED for new identities (429-like `SERVER_BUSY`). Redis: connection pool, timeouts, health ping, and a defined failure mode: `FAIL_CLOSED` (default) vs `FAIL_OPEN` (dev). Lua script verified under `fakeredis` with Lua support if available, otherwise a real Redis service in CI (`services: redis` in GitHub Actions). Test Redis-vs-memory parity with a shared test suite parametrized over both.

**R10: Error leakage.** Per section 2 error contract. Add a test that greps every SSE error produced under fault injection for hostnames, IPs, URLs, file paths, `Traceback`, and the string `trycloudflare`.

**R11: Image size.** `max_size` = `MAX_IMAGE_BYTES + 64` (default 12 MiB). Parse PNG IHDR; require width/height equal to requested. Reject decompression-bomb-style claims (huge dimensions with tiny file). Consider sending the image via a short-lived signed URL (`GET /api/image/{id}` with 5-minute TTL, in-memory or Redis blob store with size cap) instead of base64 in SSE, controlled by `IMAGE_DELIVERY=inline|url` (default `url` in production). Frontend supports both. Test both paths; test oversize frame, wrong dimensions, truncated PNG, non-PNG bytes.

**R12: Secrets and hygiene.** `.gitignore`, `.dockerignore`, `.env` never copied into images, compose `env_file` reference documented, `docker secret` or env injection documented. Add `gitleaks` (or `detect-secrets`) in CI, pinned; verify the command before use or mark `unverified`. Rotation procedure for `TRIAL_SECRET` with dual-key support: `TRIAL_SECRET` plus `TRIAL_SECRET_PREVIOUS` accepted for verification only. Test rotation.

**R13: Supply chain and containers.** Pin Python deps with hashes (`pip-compile --generate-hashes`) and commit lock files; commit `package-lock.json`; CI uses `npm ci`. Multi-stage Dockerfiles, non-root UID, read-only root FS, `no-new-privileges`, dropped capabilities, healthchecks, resource limits in compose. Pin base images by digest; you cannot fetch digests offline, so write a `scripts/pin_digests.sh` and mark the digest values `UNRESOLVED: run script` rather than inventing hashes. CI: `pip-audit`, `npm audit --omit=dev`, `trivy` or `grype` image scan, SBOM generation (`syft` or `cyclonedx`), all marked unverified until run.

**R14: Headers.** FastAPI middleware plus Next `headers()`. CSP: `default-src 'self'; img-src 'self' data: blob:; connect-src 'self' <API origin>; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; script-src` with nonce (Next 14 nonce flow; verify against docs, mark `unverified` if you cannot). Also COOP/CORP, `Cache-Control: no-store` on API JSON, `X-Content-Type-Options: nosniff`. HSTS only when `ENV=production`. Provide an equivalent header block for Lovable hosting settings and for Caddy. Test with a header-assertion script.

**R15: Cookie and cross-site.** Per decision 1. Add CSRF consideration: since the API accepts credentialed cross-site POSTs, require a custom header (`X-Device-FP` or `X-Requested-With`) plus strict Origin check against `FRONTEND_ORIGINS` on every state-changing endpoint, reject mismatched `Origin`/`Sec-Fetch-Site`. Test forged cross-origin form POST.

## 4. BEYOND THE AUDIT: ADDITIONAL WORK

**Abuse and economics**
- Cost accounting: per-request token estimates, GPU-seconds, and a daily budget dashboard.
- Admin kill switch: `POST /admin/flags` guarded by `ADMIN_TOKEN` (constant-time compare, rate-limited, IP allow-list) to disable images, disable unfiltered mode, or enable maintenance mode live.
- Abuse logging: hashed identifiers only; configurable retention (`LOG_RETENTION_DAYS`); a purge job.
- Honeypot field and timing checks on `/api/age-confirm`.

**Reliability**
- `/healthz`, `/readyz` (Redis, LLM provider, ComfyUI `/system_stats`, moderation stage 2 state), `/metrics` (protected).
- Circuit breakers per upstream with half-open probes; jittered backoff for NON-429 transient errors only; 429 never retried.
- Graceful shutdown: drain SSE streams, interrupt in-flight Comfy jobs, flush logs.
- Idempotency: `Idempotency-Key` header on `/api/chat` to prevent double-charging credits on client retries (cache result envelope 60 s).
- Provider failover matrix test: openrouter 429 -> ollama fallback; ollama down -> clean error; both down; slow first token; malformed NDJSON; mid-stream disconnect.

**Frontend**
- Port plan for Lovable Vite/React: same SSE parser, same components, `API_BASE_URL` from `import.meta.env.VITE_API_BASE_URL`, fallback token header flow, no use of Next-only APIs. Provide `lovable/` folder with the ported files and a README listing exact Lovable prompts to paste (short, one per file group).
- Accessibility: keyboard operable thinking pill, `aria-live="polite"` for streamed tokens, progress bar `role="progressbar"` with values, focus trap in the age modal, reduced-motion support, color contrast >= WCAG AA.
- Robustness: abort on unmount, retry-free UX for 429, offline banner, long-message virtualization threshold, safe rendering (never `dangerouslySetInnerHTML`; markdown rendering through a sanitizer if added), image alt text from prompt truncated, Download PNG filename sanitized.
- Frontend tests: SSE parser unit tests (split mid-event, split mid-UTF8 multibyte char, CRLF, comment lines, empty data, 10k tiny chunks), component tests with Testing Library, one Playwright e2e against a mock backend (happy path, trial exhausted, safety block, ComfyUI error).

**Observability**
- Metrics: `requests_total{route,status}`, `trial_exhausted_total{kind}`, `safety_blocked_total{rule,stage}`, `comfy_seconds` histogram, `llm_first_token_seconds`, `queue_depth`, `refunds_total`, `circuit_state{upstream}`.
- Grafana dashboard JSON and Prometheus alert rules (error rate, queue depth, ComfyUI latency p95, quota-exhaustion spikes, safety-block spikes).
- Log schema documented; sample log lines; PII statement.

**Compliance pack (all `[LEGAL-REVIEW]` where applicable)**
- Mermaid data-flow diagram, data inventory (cookie, fingerprint hash, IP subnet hash, prompts), retention table, STRIDE threat model keyed to R1-R15, DPIA starter, subprocessor list (OpenRouter, Cloudflare, Google Colab), incident response template, runbook (ComfyUI down, Redis down, quota storm, moderation false-positive flood, leaked secret), user-facing privacy and content policy drafts, abuse/takedown contact placeholder.
- State clearly what the product does NOT claim: no certification, no age verification, no guarantee of moderation completeness.

**Docs**
- README quick start, production guide, architecture doc, configuration reference table auto-generated from `Settings`, upgrade notes, "known limitations".

## 5. TEST MATRIX (build all; include the weird ones)

Run via `make test` (unit + property), `make test-int` (fake Comfy/Ollama/OpenRouter servers + Redis), `make test-e2e` (Playwright), `make test-load` (locust or k6; mark tool choice and any version `unverified`), `make test-fuzz`.

Core: cookie tamper, truncated signature, wrong key, rotation old/new key, base64 padding edge cases, `iat` far future/past, replay across tids, `compare_digest` used (assert via code inspection test).

Network/IP: IPv4, IPv6, IPv4-mapped, zone IDs, compressed vs expanded v6, /24 and /48 boundaries (adjacent subnets), `X-Forwarded-For` spoofing, `Forwarded` header ignored, missing client.

Quota: race on last credit (100 concurrent requests, exactly 1 succeeds), window edge (credit returns exactly at expiry +/- 1s with fake clock), Redis restart mid-window, clock skew between app replicas (use Redis `TIME`), refund correctness, double refund prevention.

Streaming: split frames at every byte offset for the SSE parser, multibyte emoji split across chunks, 2 MB token burst, client disconnect at each phase, backpressure with slow client, heartbeat during long render.

TagExtractor: exhaustive chunk-boundary fuzzing of every prefix of `<think>`, `</think>`, `<tool_call>`, `</tool_call>`; nested tags; unterminated tags at EOF; tag-like text in code blocks (`a < b`, `<div>`); malformed JSON in tool call; duplicate tool calls; huge tool args.

ComfyUI client (fake WS server): error before executing, `execution_interrupted`, PNG arrives before `executing None`, after it within 3 s, after 3 s (must fail), binary frame for a different node, binary frame when `current_node` is not "10", wrong magic, frame < 8 bytes, WS closes mid-run, POST returns 400 with `node_errors`, prompt_id mismatch noise from other clients, 90 s timeout (use short override), progress flood.

Providers: Ollama 400 tools -> retry no-tools; 400 think -> retry; 404 model; NDJSON with partial lines; OpenRouter SSE with `: OPENROUTER PROCESSING` comments, `data: [DONE]`, tool_call deltas split across chunks and indexes, 429 JSON body mid-stream, `error` object in stream, empty `choices`.

Safety: the corpus, property tests, unicode zoo (fullwidth, mathematical alphanumerics, Zalgo, RTL override U+202E, zero-width joiners, Tag characters U+E0000 block, variation selectors, homoglyphs), very long inputs (100 KB, ReDoS timing test: every regex must complete < 50 ms on adversarial inputs; add a timing assertion and rewrite any pattern that fails), empty and whitespace.

Security: CORS preflight from disallowed origin, credentialed request from allowed origin, cross-site POST without Origin, header injection in `X-Device-FP` (CRLF), oversized header, HTTP/2 rapid reset note (documented as proxy responsibility), path traversal on image URL endpoint, enumeration of image ids (128-bit random), SSRF check (no user-controlled URLs reach any fetch; assert by test that `COMFY_HTTP_URL` and provider URLs come only from config).

Infra: container runs non-root, read-only FS works, healthchecks green, graceful shutdown under load, compose up from clean clone, `docker compose config` validates.

Curiosities (write them even though unlikely): system clock jumps backward; Redis returns scripts-flushed error (`NOSCRIPT`) and the client must reload the script; 10,000 distinct tids creation rate; `PYTHONHASHSEED` differences (nothing depends on it); `TRIAL_SECRET` containing unicode/NUL; `FRONTEND_ORIGINS` with trailing slash, uppercase scheme, whitespace, duplicate entries; seed = 0, 2^64-1, 2^64, negative, float, string; prompt with only emoji; prompt that is exactly the max length; aspect ratio with weird whitespace; server started with `--workers 4` (memory backend must be rejected or warned: each worker would have its own quota); IPv6-only deployment; ComfyUI returns a second image; browser with `crypto.subtle` unavailable (fingerprint fallback produces stable value); `localStorage` blocked; Safari ITP behavior with the cookie; user toggles unfiltered then revokes the age token mid-session; browser back/forward cache restoring a stale page; two tabs racing the last credit; DST/timezone independence (all server time in UTC epoch); leap-second behavior (epoch floats only); extremely slow GPU (frames after 89.9 s); disk full on logs; Redis memory eviction policy `allkeys-lru` silently dropping quota keys (document required policy `noeviction` or `volatile-ttl`, and add a readiness check that reads `CONFIG GET maxmemory-policy` if permitted).

## 6. PHASE GATES (report after each; do not skip)

Gate format: **Changed files** (paths) / **Commands run** with real output / **Tests added** and pass counts / **Findings closed** (R-numbers) / **Residual risk** / **Next phase**.

- **B:** Config + R1, R2, R4, R10 (moderation, age gate, injection, error contract). Corpus and property tests green.
- **C:** R3, R5, R8, R9, R15 (identity, limits, proxy, store, cookie/CSRF).
- **D:** R6, R11 (cancellation, refunds, image delivery) with fake-Comfy integration tests.
- **E:** R7, R12, R13, R14 (Colab gate, secrets, containers, headers, CI pipeline).
- **F:** Observability, health endpoints, admin flags, idempotency, circuit breakers, failover tests.
- **G:** Frontend hardening, accessibility, Lovable port, Playwright e2e.
- **H:** Compliance pack, runbooks, docs, configuration reference.
- **I:** Full matrix run, load test, final report.

## 7. FINAL ACCEPTANCE (all must be true, each with evidence)

1. `make verify` and `make test` pass; coverage printed for backend security modules (target >= 90% lines for `safety_guard`, `trial_manager`, `comfy_client`, `llm_router`).
2. Hard-category moderation recall = 1.0 on the corpus and property tests; benign false-positive rate <= 2%.
3. Every R1-R15 has a named test that fails on the old code and passes on the new code (show the failing run on the original commit using `git stash` or a tag).
4. No SSE error contains internals (leak test).
5. Race test: exactly the allowed number of credits granted under concurrency.
6. Production boot refuses unsafe config (show each refusal message).
7. Containers run non-root; image scan and audit results pasted, or marked `NOT RUN` with commands.
8. A `FINAL_REPORT.md` lists: what changed, what was verified (with evidence), what is `unverified`/`NOT RUN`, residual risks ranked, `[LEGAL-REVIEW]` items, and a 10-line "how to operate this" summary.

## 8. SELF-CHECK BEFORE EACH REPLY

Silently confirm: imports resolve; no invariant weakened; no claim without a command output or `unverified` tag; no unchanged files re-pasted; no fabricated digests, versions, phone numbers, model names, or endpoints; hard blocklist still unconditional; 429 still never looped.

## 9. START

Begin Phase B now. First reply: a short plan for Phase B (files to touch, tests to write), then the work. Keep going until the Phase B gate report.
