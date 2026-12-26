# Threat Model (STRIDE)

Engineering threat model for the ComfyUI trial app, keyed to audit findings R1–R15 and the Phase F/G hardening. It describes controls present in the code; it makes no legal claims. Items needing counsel review are marked `[LEGAL-REVIEW]`.

## 1. Assets

- Trial quotas and GPU capacity (chat credits, image credits, global daily image budget).
- Moderation integrity: the hard blocklist must be unconditional in every mode.
- Secrets: `TRIAL_SECRET`, `TRIAL_SECRET_PREVIOUS`, `OPENROUTER_API_KEY`, `COMFY_AUTH_TOKEN`, `ADMIN_TOKEN`, `METRICS_TOKEN`.
- User content: prompts, chat history, generated images.
- Availability of the API, Redis, LLM providers, and ComfyUI.
- Age-gate state (`age_ok` token) and content-mode selection.

## 2. Trust boundaries

```mermaid
flowchart LR
    U["Untrusted: browser / attacker"] -->|"TB1: HTTPS"| C["Caddy (TLS edge)"]
    C -->|"TB2: edge Docker network"| B["FastAPI backend"]
    B -->|"TB3: private network"| R[("Redis")]
    B -->|"TB4: server-to-server"| L["Ollama / OpenRouter"]
    B -->|"TB5: server-to-server, optional tunnel"| G["ComfyUI / Colab token proxy"]
    A["Operator"] -->|"TB6: /admin/flags, /metrics"| B
```

| Boundary | What crosses it | Trust assumption |
|---|---|---|
| TB1 Browser → Caddy | All user requests, cookies, headers, bodies | Fully untrusted. Every field, including client-supplied `assistant` history turns, is attacker-controlled. |
| TB2 Caddy → backend | Proxied requests plus forwarding headers | Forwarding headers are trusted only when the direct peer is in `TRUSTED_PROXY_CIDRS` and `TRUST_PROXY=true`. Backend port is not published. |
| TB3 Backend → Redis | Quota, rate-limit, flags, idempotency, image blobs | Private `internal` Docker network; Redis has no published port. |
| TB4 Backend → LLM | Prompts and streamed output | Output is untrusted and moderated before reaching the user. |
| TB5 Backend → ComfyUI | Workflow submission, queue control, PNG frames | Returned bytes are untrusted and validated. Tunnel URLs are reachable by anyone who learns them unless the token proxy is used. |
| TB6 Operator → admin/metrics | Kill-switch changes, metrics scrape | Requires token plus CIDR allow-list. |

## 3. STRIDE analysis

### Spoofing

| Threat | Mitigation | Finding / phase |
|---|---|---|
| Forged or tampered trial cookie to reset or steal quota | HMAC-SHA256 signed token verified with `hmac.compare_digest`; dual-key verification during rotation | R3, R12 |
| Spoofed leftmost `X-Forwarded-For` or `CF-Connecting-IP` to escape subnet limits | Trusted-proxy CIDR check; right-to-left XFF walk; `CF-Connecting-IP` only when explicitly enabled | R8 |
| Rotating `X-Device-FP` to obtain fresh identities | Quota identity = HMAC(tid + subnet); fingerprint is a soft anomaly signal only | R3 |
| Client claims `unfiltered_18_plus` without age confirmation | Server-issued signed `age_ok` token bound to `tid`, 30-day expiry; unverified requests silently downgraded to `standard` | R2 |
| Unauthenticated use of the Colab tunnel | Token proxy on `127.0.0.1:8189` requires `X-Comfy-Token` on HTTP and WebSocket upgrade; backend sends the header | R7 |
| Unauthorized admin or metrics access | `ADMIN_TOKEN` constant-time compare + `ADMIN_ALLOWED_CIDRS` + `ADMIN_RPM`; `METRICS_TOKEN` (loopback only in development when unset) | Phase F |

### Tampering

| Threat | Mitigation | Finding / phase |
|---|---|---|
| Prompt injection through forged history, `system`-like text, or `<tool_call>`/`<think>` markup | Every history message validated and moderated; system/tool markup stripped; one tool call per turn; only `generate_visual_asset` accepted; arguments clamped | R4 |
| Moderation bypass via leetspeak, homoglyphs, zero-width, fullwidth, bidi overrides | Three-view normalization (`raw_nfkc`, `leet`, `squashed`) plus homoglyph folding | R1 |
| Unsafe model output streamed to the user | Sliding-window output moderation; on trip the stream stops and `SAFETY_BLOCKED` is emitted | R4 |
| Malicious or malformed image bytes from ComfyUI | PNG signature/IHDR/CRC validation, dimension match, decompression-bomb rejection, bounded WebSocket frame size | R11 |
| Tampered or replayed signed image URL | HMAC over image id and expiry; expiry enforced; constant-time dual-key verification | R11 |
| Cross-site forged form POST using ambient cookies | Custom header (`X-Device-FP` or `X-Requested-With`) plus strict `Origin` / `Sec-Fetch-Site` check on state-changing methods | R15 |
| Oversized or slow request bodies | `MaxBodySizeMiddleware` streaming cap (`MAX_BODY_BYTES`), lying `Content-Length` rejection, `BODY_READ_TIMEOUT_S` | R5 |

### Repudiation

| Threat | Mitigation | Finding / phase |
|---|---|---|
| Cannot correlate an incident across components | `X-Request-ID` on every response and in every JSON log line; SSE errors carry `request_id` | R10, Phase F |
| Abuse investigation needs prompts, but storing prompts harms privacy | Prompts logged as `prompt_sha256` (16 hex chars) unless `LOG_PROMPTS=true` | Phase F |
| Admin changes untracked | `admin_flags_updated` warning log with the new flag state | Phase F |
| Gaps | Logs go to stdout only; integrity and retention depend on the host log pipeline. Whether logs are adequate evidence is `[LEGAL-REVIEW]`. | — |

### Information disclosure

| Threat | Mitigation | Finding / phase |
|---|---|---|
| Stack traces, hostnames, tunnel URLs, or file paths in errors | Static `{code, message, request_id}` error table; raw exceptions only in logs | R10 |
| Secrets committed or baked into images | `.gitignore`, `.dockerignore`, redacted boot config summary | R12 |
| Images cached by shared caches or sniffed as other types | `Cache-Control: private, no-store`, `nosniff`, short signed-URL TTL | R11, R14 |
| Clickjacking, MIME sniffing, referrer leakage | Security headers and CSP from backend, Next.js, and Caddy; HSTS in production | R14 |
| Trial token readable by injected script | See Decision 1 tradeoff below; CSP reduces XSS likelihood | R14, R15, Phase G |
| Prompts sent to a cloud LLM provider | Only when `LLM_PROVIDER=openrouter` or fallback applies | `[LEGAL-REVIEW]` sub-processor terms |

### Denial of service

| Threat | Mitigation | Finding / phase |
|---|---|---|
| Quota farming with fresh cookies | Per-subnet quota multiplier, cookie-independent per-subnet rate limits, optional proof-of-work, global daily image budget | R3 |
| Connection floods, slowloris | Body read timeout, `uvicorn --limit-concurrency`, `--timeout-keep-alive`, Caddy in front | R5 |
| GPU exhaustion by abandoned renders | Disconnect/deadline cancellation via `/interrupt` or queue delete; bounded image queue with one job per identity | R5, R6 |
| Quadratic tag parsing on huge `<` input | Linear `TagExtractor` and 64 KiB tool buffer cap | R4 |
| Redis outage causing unlimited free usage | `REDIS_FAILURE_MODE=FAIL_CLOSED` default; memory backend fails closed at cap | R9 |
| Redis eviction silently resetting quotas | `noeviction` in compose; `/readyz` warns on other policies | R9 |
| Upstream failures cascading | Per-upstream circuit breakers; OpenRouter 429 is never retried and fails over once to Ollama | Phase F |
| Runaway memory from long-lived workers | `uvicorn --limit-max-requests` recycles workers | R5 |

### Elevation of privilege

| Threat | Mitigation | Finding / phase |
|---|---|---|
| Reaching admin kill switches from the internet | Token + CIDR allow-list; empty `ADMIN_TOKEN` disables the endpoints (403) | Phase F |
| Container escape impact | Non-root UID, read-only root filesystem, `no-new-privileges`, `cap_drop: ALL`, resource limits | R13 |
| Vulnerable dependencies or base images | Pinned requirements and lockfiles, CI audit/scan steps (unverified until run in CI), digest pinning script | R13 |
| SSRF through user-controlled URLs | Upstream URLs come only from configuration | R7, R11 |
| Unsafe production configuration | Boot refuses short `TRIAL_SECRET`, empty `REDIS_URL`, insecure cookies, wildcard/non-HTTPS origins, remote ComfyUI without token | Config |

## 4. Decision 1 tradeoff: cross-site cookie vs `Authorization: Trial <token>`

Decision 1 assumes the Lovable UI is served from a different registrable domain than the API.

**Option A — cross-site cookie** (`COOKIE_CROSS_SITE=true`): `grok_trial_sig` and `grok_age_ok` are set with `SameSite=None; Secure; HttpOnly; Partitioned`.

- Advantage: `HttpOnly` means page JavaScript cannot read the token, so an XSS bug on the frontend cannot directly exfiltrate it.
- Disadvantage: browsers that block third-party cookies may drop it, breaking trial continuity. `Partitioned` (CHIPS) scopes the cookie to the top-level site, which helps where supported but is not universal.
- Because the cookie is sent automatically on cross-site requests, CSRF protection is required: the custom-header plus `Origin`/`Sec-Fetch-Site` checks (R15).

**Option B — header fallback** (`Authorization: Trial <token>`): the server returns `trial_token` in `/api/trial` JSON and the SSE `session` event; the client keeps it in memory and `sessionStorage` and sends it as a header. The age token is handled similarly via `X-Age-Token`.

- Advantage: works when third-party cookies are blocked; headers are not attached automatically by the browser, so this path is not CSRF-prone in the same way.
- Disadvantage: `sessionStorage` is readable by any JavaScript running on the frontend origin. An XSS flaw there could read and replay the token.
- Why the exposure is limited: the token is an opaque, HMAC-signed random trial ID plus issued-at time. It contains no name, email, password, payment data, or provider credential, and it grants only the trial quota already associated with that `tid` and subnet. A stolen token lets an attacker consume that trial's remaining quota, not access an account. It is still an identifier, and whether it is personal data is `[LEGAL-REVIEW]`.
- Compensating controls: CSP with per-request nonce on the Next.js frontend (nonce hydration unverified until a live build), no `dangerouslySetInnerHTML`, `sessionStorage` lifetime limited to the tab session, HMAC verification on every request (a forged token is rejected), and subnet limits that cap what any single network can consume.

**Server rule:** the backend accepts the cookie or the header, prefers a valid cookie, and never trusts either without HMAC verification (current key or `TRIAL_SECRET_PREVIOUS`).

## 5. Residual risks

- Stage-1 moderation is deterministic pattern matching with starter-set multilingual lists; completeness is not guaranteed. Stage 2 is disabled unless `MODERATION_MODEL` is set and verified.
- `AGE_VERIFICATION_PROVIDER=none` is self-attestation. `[LEGAL-REVIEW]`
- Subnet-based limits can affect users behind large shared NATs (CGNAT, offices, campuses).
- Live Redis, Docker builds, and CI scanners were not run on the development machine; see earlier phase reports.
