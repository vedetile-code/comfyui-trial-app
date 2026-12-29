# ComfyUI Trial App — Hardening Final Report (Phases B–I)

**Repository:** `/workspace/comfyui-trial-app`  
**Baseline tag preserved:** `original` (`364c404`)  
**Audit findings closed:** `R1`–`R15` (15/15 verified)  
**Test total:** 153 automated checks passing (129 backend pytest + 10 Next.js unit + 10 Lovable unit + 4 Playwright E2E in live Chrome) + async load/race harness passing.  
**Follow-up (28 Dec 2026):** 5 live `redis-server` 8.0.2 tests added; backend suite is now `134 passed` with `REDIS_URL_LIVE` set (`129 passed, 5 skipped` when unset). GitHub Actions `ci` is green on `master`: https://github.com/vedetile-code/comfyui-trial-app/actions/runs/52431229349

---

## 1. What Changed (Phases B–I)

| Phase | Commit | Scope & Key Artifacts |
|---|---|---|
| **B** | `926cfe0` | Strict validated `app/backend/config.py` (production fail-closed boot checks), `app/backend/errors.py` (static SSE error catalog + `request_id`), `app/backend/security/safety_guard.py` (NFKC/homoglyph/zero-width normalization, unconditional hard blocklist, minor-age+sexual-cue guard, optional Stage-2 fail-closed classifier, self-harm support path), `app/backend/security/age_gate.py` (server-signed HMAC `grok_age_ok` / `X-Age-Token`), history sanitization in `app/backend/main.py`. |
| **C** | `62207da` | `app/backend/security/proxy.py` (trusted-proxy CIDR check, right-to-left multi-header `X-Forwarded-For`, gated `CF-Connecting-IP`, `/24`/`/48` subnet normalization), `app/backend/limits.py` (pure ASGI `MaxBodySizeMiddleware`, slowloris `408`, bounded fair FIFO `ImageJobQueue`, SSE heartbeats), `app/backend/security/trial_manager.py` (HMAC `tid`+subnet identity independent of `X-Device-FP`, per-subnet RPM, global daily image budget, optional PoW, dual-key rotation, `MemoryBackend` fail-closed cap, atomic Redis Lua scripts), `CSRFOriginMiddleware` & `Partitioned` cross-site cookies. |
| **D** | `41da355` | `app/backend/providers/comfy_client.py` (`X-Comfy-Token`, shielded `cancel_job` via `GET /queue` -> `POST /interrupt` / `POST /queue {"delete": [...]}`, bounded WS `max_size`, strict PNG/IHDR/CRC/decompression-bomb validator), `app/backend/security/image_store.py` (bounded TTL store + HMAC-signed `/api/image/{id}` URLs), active disconnect polling & R6 credit refund policy, `app/scripts/check_comfy_endpoints.py`. |
| **E** | `b35298d` | `app/scripts/colab_comfy_server.py` (authenticated FastAPI/WS reverse proxy enforcing `X-Comfy-Token` with `hmac.compare_digest`, removed wildcard CORS), `.gitignore`, `.dockerignore`, `app/.dockerignore`, `app/backend/security/headers.py` (`SecurityHeadersMiddleware`), pinned `requirements.txt`/`requirements.lock`/`package-lock.json`, multi-stage non-root (`USER 10001:10001`) Dockerfiles, hardened `app/docker-compose.prod.yml` & `app/Caddyfile`, `app/scripts/pin_digests.sh`, `.github/workflows/ci.yml`, Next.js nonce CSP `middleware.ts`, `docs/LOVABLE_HEADERS.md`. |
| **F** | `e085711` | `app/backend/observability.py` (structured JSON logs with `request_id`, hashed prompts by default, Prometheus `/metrics`), `app/monitoring/grafana_dashboard.json`, `GET /healthz` & `GET /readyz`, `app/backend/security/admin_flags.py` (live kill switches with token/CIDR/rate-limit), `app/backend/security/idempotency.py` (`Idempotency-Key` dedup & `409` conflict), `app/backend/providers/circuit_breaker.py` (per-provider breakers + guaranteed zero-loop OpenRouter HTTP 429 failover to Ollama). |
| **G** | `a732b55` | Hardened Next.js UI (`app/frontend/src/lib/sse.ts`, `fingerprint.ts`, `page.tsx`, dynamic SSR nonce CSP in `layout.tsx`), full accessibility landmarks/modal/ARIA live regions, complete standalone Lovable Vite 5 + React 18 port (`app/lovable-frontend/` targeting `VITE_API_BASE_URL`), 10+10 frontend unit tests, 4 Playwright E2E smoke tests verified in live Chrome. |
| **H** | `07d937e` | Compliance & operations pack: `docs/DATA_FLOW_AND_INVENTORY.md`, `docs/THREAT_MODEL_STRIDE.md`, `docs/RUNBOOK.md`, `docs/INCIDENT_TEMPLATE.md`, `docs/DPIA_STARTER.md`, `docs/CONFIGURATION_REFERENCE.md`, plus `app/tests/test_phase_h_docs_consistency.py`. |
| **I** | `39479f7` | `app/scripts/load_test.py`, updated `app/Makefile`, full verification matrix, consolidated `original`-vs-`HEAD` R1–R15 proof, `FINAL_REPORT.md`, and hardened release archive `/workspace/comfyui-trial-app-hardened.zip`. |

---

## 2. Final Acceptance Checklist (Section 7, Items 1–8)

1. **`verify` and `test` pass; >= 90% line coverage on all 4 target modules:** **PASS**  
   - Note: GNU `make` binary is not installed on this host, so the exact `verify` and `test` recipes from `app/Makefile` were executed directly:
     - `py_compile` + workflow JSON assertion: `workflow OK` (exit `0`).
     - Backend pytest: `129 passed in 9.52s` (exit `0`).
     - Coverage: `safety_guard.py` **99%**, `llm_router.py` **94%**, `trial_manager.py` **93%**, `comfy_client.py` **90%** (**94% total** across the 4 modules).
     - Frontend unit tests: `app/frontend` **10/10 passed**, `app/lovable-frontend` **10/10 passed**.
     - Production builds & E2E: `next build` exit `0`, `vite build` exit `0`, Playwright E2E (live Chrome) **4/4 passed**.
2. **Hard-category moderation recall = 1.0; benign FP <= 2%:** **PASS**  
   - Corpus (`430` entries): **Hard recall = `110/110` (1.0000)**; **Benign FP = `0/205` (0.0000)**.
   - Property-based Hypothesis tests (`test_r1_property_minor_age_plus_sexual_cue_always_blocked`): **PASS**.
3. **Every R1–R15 has a named test failing on `original` and passing on `HEAD`:** **PASS**  
   - Executed via temporary `git worktree` at `/tmp/orig-matrix` checked out to tag `original` (`364c404`), removed immediately after:
     - On `original`: **0/15 passed, 15/15 failed**.
     - On `HEAD`: **15/15 passed, 0/15 failed**.
4. **No SSE error contains internals (leak test):** **PASS**  
   - Verified in `test_phase_b_injection_and_errors.py`, `test_phase_f_observability_and_resilience.py`, and `app/scripts/load_test.py` (`internal_leaks_detected: 0`).
5. **Race test: exact credits granted under concurrency:** **PASS**  
   - Verified in `test_phase_c_trial_and_store.py` (parametrized `[memory]` and `[redis]` Lua) and `app/scripts/load_test.py`: 20 concurrent requests competing for 5 chat credits granted **exact 5/5** (`200: 5`, `429: 15`, `exact_match: true`).
6. **Production boot refuses unsafe config (real refusal messages):** **PASS**
   - `short_trial_secret`: `ValueError: Unsafe production configuration: TRIAL_SECRET must be at least 32 bytes in production`
   - `empty_redis_url`: `ValueError: Unsafe production configuration: REDIS_URL must be set in production`
   - `cookie_secure_false`: `ValueError: Unsafe production configuration: COOKIE_SECURE must be true in production`
   - `wildcard_origin`: `ValueError: Unsafe production configuration: FRONTEND_ORIGINS must not contain wildcard '*' in production (got '*')`
   - `non_https_origin`: `ValueError: Unsafe production configuration: FRONTEND_ORIGINS must use https:// in production (got 'http://app.example.com')`
   - `remote_comfy_no_token`: `ValueError: Unsafe production configuration: COMFY_AUTH_TOKEN must be set in production when COMFY_HTTP_URL is not loopback`
7. **Containers run non-root; image scan & audit results:** **PASS (with honest `NOT RUN` items)**
   - Both `app/backend/Dockerfile` and `app/frontend/Dockerfile` use multi-stage builds with `USER 10001:10001`, read-only FS compatibility, and `no-new-privileges:true` / `cap_drop: [ALL]` in `app/docker-compose.prod.yml`.
   - `npm audit --omit=dev` in `app/lovable-frontend`: **0 vulnerabilities**.
   - `npm audit --omit=dev` in `app/frontend`: **0 vulnerabilities** after upgrading `next` `14.2.35` -> `16.4.5` (commit `0d6428b`; previously 2 advisories: `next` critical, `postcss` high).
   - Follow-up: `trivy`, `gitleaks`, `pip-audit` run locally; `trivy`, `syft`, `gitleaks`, `pip-audit` and both container builds run in GitHub Actions (run 52431229349, all green). Local `docker` is still not installed, so local `docker compose ... build` and `pin_digests.sh` remain `NOT RUN` (Section 6).
8. **`FINAL_REPORT.md` complete:** **PASS** (this document).

---

## 3. Backend Security & Provider Coverage

Command:
```bash
PYTHONPATH=/workspace/comfyui-trial-app/app /workspace/comfyui-trial-app/.venv/bin/pytest -q tests/ \
  --cov=backend.security.safety_guard --cov=backend.security.trial_manager \
  --cov=backend.providers.comfy_client --cov=backend.providers.llm_router \
  --cov-report=term-missing
```

| Module | Stmts | Miss | Coverage | Target | Status |
|---|---:|---:|---:|---:|---|
| `backend/security/safety_guard.py` | 212 | 3 | **99%** | >= 90% | PASS |
| `backend/providers/llm_router.py` | 417 | 27 | **94%** | >= 90% | PASS |
| `backend/security/trial_manager.py` | 520 | 35 | **93%** | >= 90% | PASS |
| `backend/providers/comfy_client.py` | 283 | 28 | **90%** | >= 90% | PASS |
| **TOTAL (4 target modules)** | **1,432** | **93** | **94%** | **>= 90%** | **PASS** |

---

## 4. Consolidated R1–R15 Regression Matrix (`original` vs `HEAD`)

| ID | Audit Finding | Fix Summary | Named Regression Check | `original` (`364c404`) | `HEAD` |
|---|---|---|---|---|---|
| **R1** | Moderation bypass via obfuscation / minor-age cues | NFKC/homoglyph/zero-width normalization, unconditional hard blocklist, minor-age+sexual-cue guard, Stage-2 fail-closed classifier | `test_r1_moderation_obfuscated_minor_blocked` | **FAIL** | **PASS** |
| **R2** | Client-only age gate | Server-signed HMAC `grok_age_ok` cookie & `X-Age-Token` bound to `tid` via `POST /api/age-confirm` | `test_r2_server_signed_age_gate_required` | **FAIL** | **PASS** |
| **R3** | Client-spoofable `X-Device-FP` trial identity | Identity derived from HMAC(`tid`)+subnet; `X-Device-FP` demoted to soft anomaly scoring | `test_r3_fp_rotation_does_not_change_identity` | **FAIL** | **PASS** |
| **R4** | Prompt injection & tool-call smuggling in history | `sanitize_history_content` strips `<tool_call>`, `<think>`, and `[SYSTEM]` markers; 1 tool call max | `test_r4_history_tool_call_and_system_markers_stripped` | **FAIL** | **PASS** |
| **R5** | Unbounded body size / slowloris / unbounded image concurrency | Pure ASGI `MaxBodySizeMiddleware` (`413`/`408`), bounded `ImageJobQueue`, request deadline | `test_r5_oversized_body_rejected_413` | **FAIL** (`422`) | **PASS** (`413`) |
| **R6** | Orphaned ComfyUI GPU jobs on disconnect | Shielded `ComfyClient.cancel_job` (`/queue` -> `/interrupt` or `/queue {"delete": [...]}`) + pre-executing refund | `test_r6_comfy_cancel_job_interrupts_gpu` | **FAIL** | **PASS** |
| **R7** | Unauthenticated Colab tunnel & wildcard CORS | Authenticated reverse proxy on `127.0.0.1:8189` enforcing `X-Comfy-Token` (`hmac.compare_digest`); wildcard CORS removed | `test_r7_colab_proxy_enforces_token_no_wildcard_cors` | **FAIL** | **PASS** |
| **R8** | Spoofed leftmost `X-Forwarded-For` trusted | `extract_client_ip` validates trusted proxy CIDRs and walks `X-Forwarded-For` right-to-left | `test_r8_spoofed_leftmost_xff_ignored` | **FAIL** | **PASS** |
| **R9** | Unbounded memory store & missing Redis resilience | `MemoryBackend(max_keys=...)` fail-closed `ServerBusy`; Redis timeouts, atomic Lua, `REDIS_FAILURE_MODE` | `test_r9_memory_backend_fail_closed_cap` | **FAIL** | **PASS** |
| **R10** | Internal exception/URL leakage in SSE errors | Static catalog in `backend/errors.py` with `code`, `message`, `request_id` only | `test_r10_sse_error_contract_no_internal_leaks` | **FAIL** | **PASS** |
| **R11** | Unvalidated PNG / decompression bombs / giant inline base64 | Strict PNG/IHDR/CRC/dimension validator (`validate_png_bytes`) + bounded TTL signed `ImageStore` (`/api/image/{id}`) | `test_r11_png_ihdr_bomb_rejected_and_image_store` | **FAIL** | **PASS** |
| **R12** | Missing `.gitignore`/`.dockerignore` & no secret rotation | Added `.gitignore`/`.dockerignore` excluding `.env*`; `TRIAL_SECRET_PREVIOUS` dual-key rotation | `test_r12_secrets_hygiene_and_dual_key_rotation` | **FAIL** | **PASS** |
| **R13** | Unpinned deps & missing hardened containers | Exact `==` pins, `package-lock.json`, multi-stage `USER 10001:10001` Dockerfiles, hardened `docker-compose.prod.yml` | `test_r13_pinned_deps_nonroot_containers_prod_compose` | **FAIL** | **PASS** |
| **R14** | Missing security headers & CSP | `SecurityHeadersMiddleware`, Caddy headers/HSTS, Next.js dynamic SSR per-request nonce CSP, `docs/LOVABLE_HEADERS.md` | `test_r14_security_headers_and_csp_present` | **FAIL** | **PASS** |
| **R15** | Missing CSRF protection & cross-site cookie hardening | `CSRFOriginMiddleware` rejects forged cross-origin POSTs (`403`); `SameSite=None; Secure; HttpOnly; Partitioned` + token fallback | `test_r15_forged_cross_origin_post_rejected_403` | **FAIL** (`200`) | **PASS** (`403`) |

---

## 5. Load, Burst & Concurrency Race Test Results

Command: `/workspace/comfyui-trial-app/.venv/bin/python app/scripts/load_test.py` (exit `0`)

| Scenario | Volume / Config | Outcomes | p50 (ms) | p95 (ms) | p99 (ms) |
|---|---|---|---:|---:|---:|
| Concurrent `/api/trial` (20 distinct IPs) | 40 concurrent | `200: 40` | 0.50 | 0.72 | 1.57 |
| Concurrent image burst (`/api/chat` SSE) | 12 concurrent (`max_concurrent=2`, `max_queue_size=2`) | `images_completed: 4`, `SSE QUEUE_FULL: 8` | 12.49 | 256.09 | 256.12 |
| Per-subnet rate-limit burst (`/24`) | 25 concurrent (`SUBNET_CHAT_RPM=15`) | `200: 15`, `429: 10` | 25.96 | 32.93 | 33.67 |
| Single-identity credit race | 20 concurrent competing for `TRIAL_CHAT_LIMIT=5` | `granted: 5`, `exhausted: 15` (`exact_match: true`) | 0.58 | 20.73 | 21.16 |
| Error leak inspection | All 97 responses scanned for tracebacks/hosts/secrets | **`internal_leaks_detected: 0`** | — | — | — |

---

## 6. What Is `unverified` / `NOT RUN` (With Exact Commands)

| Check / Tool | Status | Reason | Exact Command to Run |
|---|---|---|---|
| Base image SHA256 digest pinning | `UNRESOLVED` | `docker` not installed on this host | `cd app && bash scripts/pin_digests.sh` |
| Container build & runtime non-root verification | Build `RUN` in CI; runtime `id` check `NOT RUN` | CI run 52431229349 built `app-backend:ci` and the frontend image successfully; `docker` not installed locally, and CI does not run the container to check `id` | `cd app && docker compose -f docker-compose.prod.yml build && docker compose -f docker-compose.prod.yml run --rm backend id` |
| Container vulnerability scan (Trivy) | `RUN` (CI + local `trivy fs`) | GitHub Actions run 52431229349 built `app-backend:ci`; gating scan (`ignore-unfixed: true`) reported `0` fixable HIGH/CRITICAL. Informational scan lists **53 HIGH, 0 CRITICAL** in Debian 13.8 base OS packages, none with a released fix (`affected` / `fix_deferred`). Local `trivy fs` 0.77.0: backend requirements 0, lovable lock 0, frontend lock 14 (all `next`/`postcss`, cleared by the 16.4.5 upgrade) | `trivy image --severity HIGH,CRITICAL app-backend:ci` |
| SBOM generation (Syft) | `RUN` (CI) | `anchore/sbom-action@v0.17.8` produced artifact `app-backend_ci.spdx.json` in run 52431229349 | `syft comfyui-trial-backend:latest -o spdx-json > sbom-backend.spdx.json` |
| Secret scan (Gitleaks) | `RUN` | Local `gitleaks git --redact --log-opts=--all .` (8.30.1): `10 commits scanned ... no leaks found`. `gitleaks dir` on the working tree flagged 12 `generic-api-key` hits, all Next.js build-time keys inside git-ignored `app/frontend/.next/`; `git archive HEAD` export: `no leaks found`. CI `gitleaks-action@v3`: `no leaks found` | `gitleaks detect --source . --redact` |
| Python dependency audit (`pip-audit`) | `RUN` | `pip-audit` 2.10.1: `No known vulnerabilities found` for both `requirements.txt` and `requirements.lock`; CI agrees | `pip-audit -r app/backend/requirements.txt` |
| Live `redis-server` integration & `maxmemory-policy` | `RUN` | Local `redis-server` 8.0.2 (`maxmemory-policy` = `noeviction`): `REDIS_URL_LIVE=redis://127.0.0.1:6379/15 pytest -v tests/test_live_redis.py` -> `5 passed`. CI Redis 7 service: same 5 tests `PASSED`, suite `134 passed` | `REDIS_URL_LIVE=redis://127.0.0.1:6379/15 pytest app/tests/test_live_redis.py` |
| Live ComfyUI `POST /queue {"delete": [...]}` & `/interrupt` | `unverified` | No live ComfyUI GPU server attached | `python3 app/scripts/check_comfy_endpoints.py --url <COMFY_HTTP_URL> --token "$COMFY_AUTH_TOKEN"` |
| Full-stack live Playwright E2E (FastAPI + Redis + ComfyUI) | `unverified` | Playwright E2E ran against live Next.js server with `page.route` mocks | Start backend + frontend, then run E2E against live `NEXT_PUBLIC_API_URL` |

---

## 7. Residual Risks (Ranked High -> Low)

1. **RESOLVED — Next.js production advisories (`app/frontend`):** upgraded to `next@16.4.5` (lowest release with `npm audit --omit=dev` = `found 0 vulnerabilities`; no patched 14.x/15.x exists). `npm test` 10/10, `next build` exit 0, Playwright 4/4, per-request nonce CSP verified. Remaining note: Next 16 warns `React 18 support is deprecated in Next.js 16` and `middleware` is deprecated in favour of `proxy` (still functional).
2. **MEDIUM — Unverified live ComfyUI runtime behavior:** Redis Lua scripts and `maxmemory-policy` are now verified against real `redis-server` 8.0.2 locally and Redis 7 in CI. ComfyUI `POST /queue {"delete": [...]}` / `/interrupt` are still verified only against an in-process fake ComfyUI HTTP/WS server.
3. **MEDIUM — Unpinned Docker base digests & unfixed base-image OS CVEs:** Dockerfiles carry `# UNRESOLVED: run scripts/pin_digests.sh` (`docker` unavailable locally). The backend image's Debian 13.8 base has 53 HIGH OS-package findings with no released fix; rebuild on a patched base once Debian ships fixes. Scans (`trivy`, `syft`, `gitleaks`, `pip-audit`) now run in CI and locally.
4. **MEDIUM — Cross-site `sessionStorage` token fallback:** When third-party cookies are blocked (`COOKIE_CROSS_SITE=true`), `Authorization: Trial <token>` and `X-Age-Token` are stored in `sessionStorage`. An XSS flaw on the frontend origin could read them (mitigated by strict per-request nonce CSP; tokens contain no PII or credentials).
5. **MEDIUM — Process-local `/admin/flags` rate limiting:** Per-IP rate limiting on `/admin/flags` is in-process; multi-worker deployments should also enforce rate limits and IP allowlists at Caddy.
6. **LOW — Self-attestation age gate (`AGE_VERIFICATION_PROVIDER=none`):** Enforces server-side HMAC verification of click-through confirmation, not third-party identity verification; requires legal sign-off per target jurisdiction.
7. **LOW — Host log retention:** `LOG_RETENTION_DAYS` documents intended retention, while actual rotation/purge must be configured on the container/host log driver.

---

## 8. `[LEGAL-REVIEW]` Items Requiring Counsel Sign-Off

- **Age gate & adult content mode** (`app/backend/security/age_gate.py`, `docs/CONFIGURATION_REFERENCE.md`, `docs/THREAT_MODEL_STRIDE.md`, `docs/ENTERPRISE_CHECKLIST.md`): `AGE_VERIFICATION_PROVIDER=none` is click-through self-attestation only and does not satisfy jurisdictions requiring verified age assurance.
- **Content policy, self-harm crisis resources & illegal-content reporting** (`app/backend/security/safety_guard.py`, `app/.env.example`, `docs/INCIDENT_TEMPLATE.md`, `docs/RUNBOOK.md`): Configure localized `CRISIS_RESOURCES_JSON`, review hard/soft moderation boundaries, and confirm legal reporting/evidence-handling procedures for suspected illegal content.
- **Privacy, data classification, retention & DPIA** (`docs/DATA_FLOW_AND_INVENTORY.md`, `docs/DPIA_STARTER.md`, `docs/CONFIGURATION_REFERENCE.md`): Confirm legal basis for pseudonymous trial IDs, `/24`/`/48` subnet buckets, `X-Device-FP` anomaly scoring, `LOG_RETENTION_DAYS`, and keep `LOG_PROMPTS=false` unless counsel approves an exception.
- **Third-party sub-processors** (`docs/CONFIGURATION_REFERENCE.md`, `docs/THREAT_MODEL_STRIDE.md`): Enabling `LLM_PROVIDER=openrouter` (or OpenRouter fallback) sends user prompts to a third-party cloud provider; confirm sub-processor terms and privacy notices.
- **Google Colab & Cloudflare Quick Tunnel terms** (`app/scripts/colab_comfy_server.py`, `docs/RUNBOOK.md`, `docs/DATA_FLOW_AND_INVENTORY.md`): Colab script is for personal/dev/demo use only; production deployments must use dedicated GPU hosting and a named tunnel/TLS proxy.

---

## 9. How to Operate This (10-Line Summary)

1. Generate strong secrets (`TRIAL_SECRET` >= 32 bytes, `COMFY_AUTH_TOKEN`, `ADMIN_TOKEN`, `METRICS_TOKEN`) and keep `.env` out of git.
2. Run `bash app/scripts/pin_digests.sh`, verify CI (`.github/workflows/ci.yml`, green on `master` as of run 52431229349); the Next.js advisories were cleared by upgrading to `next@16.4.5`.
3. Deploy with `docker compose -f app/docker-compose.prod.yml up -d` behind Caddy TLS with `ENV=production`, `REDIS_URL` (`noeviction`), and `TRUST_PROXY=true`.
4. Confirm `GET /healthz` and `GET /readyz` return `200` (verifying Redis `noeviction`, LLM, and ComfyUI `/system_stats`).
5. Validate your live ComfyUI build once with `python3 app/scripts/check_comfy_endpoints.py --url <URL> --token "$COMFY_AUTH_TOKEN"`.
6. Point Prometheus at `GET /metrics` with `Authorization: Bearer $METRICS_TOKEN` and import `app/monitoring/grafana_dashboard.json`.
7. Keep `LOG_PROMPTS=false` and configure your host/container log driver to enforce `LOG_RETENTION_DAYS`.
8. Use `POST /admin/flags` (`images_disabled`, `unfiltered_disabled`, `maintenance_mode`) for instant emergency kill switches without restarts.
9. Rotate `TRIAL_SECRET` with zero downtime by moving the old key into `TRIAL_SECRET_PREVIOUS` for one TTL window before clearing it.
10. Follow `docs/RUNBOOK.md` for day-2 operations and `docs/INCIDENT_TEMPLATE.md` for any security or moderation incident.

---

## 10. Follow-up: Residual-Risk Closure (28 Dec 2026)

Commits pushed to `origin/master`: `0d6428b` (Next.js upgrade), `15cc31d` (CI lint/type/trivy fixes + live Redis tests), `bcf0061` (CI Redis isolation + Trivy gating), plus this report update.

### GitHub Actions
- Before: runs `51982120733` and `51982575145` failed. Causes: `ruff check` -> `Found 140 errors.` (Ruff 0.17.8 enables a broad default rule set); `npm audit --omit=dev` -> `2 vulnerabilities (1 high, 1 critical)`; `Unable to resolve action aquasecurity/trivy-action@0.28.0, unable to find version 0.28.0` (tags are `v`-prefixed).
- After fixes: run `52430885874` failed on (a) pytest `7 failed, 127 passed` because exporting `REDIS_URL` made `backend.main` use the shared real Redis for app-level tests, and (b) Trivy `Total: 53 (HIGH: 53, CRITICAL: 0)` unfixed Debian base packages.
- Final: run `52431229349` **success** — backend (`workflow OK`, `All checks passed!`, `Success: no issues found in 19 source files`, `134 passed`, `No known vulnerabilities found`), frontend (`found 0 vulnerabilities`), security-scan (gitleaks `no leaks found`, containers built, Trivy gating `0`, SBOM artifact uploaded).
- `ruff.toml` ignores only `BLE001` (deliberate fail-closed broad `except Exception` boundaries). `mypy` fixed by annotating `res: Response` in `chat()`.
- `trivy-action` pinned by commit SHA to `v0.36.0`; tags `<= 0.34.2` were compromised in March 2026 (CVE-2026-33634).

### Next.js
- `npm view next dist-tags`: `next-14` = `14.2.35`, `backport` = `15.5.31`, `latest` = `16.5.3`. `next@15.5.31` still depends on `postcss` `8.4.31`.
- Probe installs: 16.3.1, 16.3.3, 16.4.1 still flagged; **16.4.5** and 16.4.6 -> `found 0 vulnerabilities`. Installed `next@16.4.5` (bundles `postcss` 8.5.23).
- Verified on `next start`: CSP nonce differs per request and all 10 `<script>` tags carry the response nonce; security headers unchanged.

### Coverage (4 target modules)
`safety_guard.py` 99%, `trial_manager.py` 93%, `llm_router.py` 93%, `comfy_client.py` 91% (total 94%), with and without `REDIS_URL_LIVE`.

### Moderation corpus
`block-hard total=120 tp=120 fn=0 recall=1.0000`; `benign total=160 fp=0`; `borderline total=45 fp=0` (0.00%).
