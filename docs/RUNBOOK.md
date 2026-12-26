# Operator Runbook

Operational procedures for the ComfyUI trial app. Commands assume the repository layout with `app/` as the application root. Anything marked `unverified` or `NOT RUN` has not been executed against a live deployment from this workspace.

## 1. Boot and production configuration gates

Set `ENV=production` for production. On startup, `backend/config.py` validates configuration and refuses to boot with `Unsafe production configuration: ...` when any of these hold:

| # | Condition | Refusal message (as emitted) |
|---|---|---|
| 1 | `TRIAL_SECRET` shorter than 32 bytes | `TRIAL_SECRET must be at least 32 bytes in production` |
| 2 | `REDIS_URL` empty | `REDIS_URL must be set in production` |
| 3 | `COOKIE_SECURE=false` | `COOKIE_SECURE must be true in production` |
| 4 | `FRONTEND_ORIGINS` contains `*` | `FRONTEND_ORIGINS must not contain wildcard '*' in production (got ...)` |
| 5 | `FRONTEND_ORIGINS` empty or contains a non-`https://` origin | `FRONTEND_ORIGINS must be set to explicit https:// origins in production` / `FRONTEND_ORIGINS must use https:// in production (got ...)` |
| 6 | `COMFY_HTTP_URL` is not loopback and `COMFY_AUTH_TOKEN` is empty | `COMFY_AUTH_TOKEN must be set in production when COMFY_HTTP_URL is not loopback` |

(Conditions 4 and 5 are the two ways the origins gate fails; together with the other four this is the six-condition gate set.)

Other startup validation errors (any `ENV`): invalid `ENV`, invalid `REDIS_FAILURE_MODE`, invalid CIDR in `TRUSTED_PROXY_CIDRS`, `POW_DIFFICULTY` outside 0–28, `MAX_IMAGE_BYTES` below 1024, invalid `IMAGE_DELIVERY`, `IMAGE_URL_TTL_S` below 1, `IMAGE_STORE_MAX_BYTES` below `MAX_IMAGE_BYTES`, unsupported `AGE_VERIFICATION_PROVIDER`.

Pre-flight checklist:

1. Generate the secret: `python3 -c "import secrets; print(secrets.token_hex(32))"`.
2. Put production values in `app/.env.prod` (mode 600, never committed) or inject Docker secrets.
3. Confirm `docker-compose.prod.yml` sets `ENV=production`, `REDIS_URL=redis://redis:6379/0`, `TRUST_PROXY=true`, `TRUSTED_PROXY_CIDRS=172.28.0.0/16`, `COOKIE_SECURE=true`.
4. Start: `docker compose -f docker-compose.prod.yml up -d` (from `app/`). Docker builds are `NOT RUN` in this workspace (Docker not installed).
5. Check `GET /healthz` returns `{"status":"ok"}` and `GET /readyz` returns `status: ready`.
6. Read the boot log line `config_loaded {...}`; secrets appear only as `<redacted:len=N>`.

## 2. Zero-downtime `TRIAL_SECRET` rotation

`TRIAL_SECRET_PREVIOUS` is accepted for verification only. New tokens are always signed with `TRIAL_SECRET`. The same pair is used for trial tokens, `age_ok` tokens, and signed image URLs.

1. Generate a new secret (32+ bytes).
2. Set `TRIAL_SECRET_PREVIOUS` to the current `TRIAL_SECRET`.
3. Set `TRIAL_SECRET` to the new value.
4. Restart/reload the backend (rolling restart is fine; every instance must get the same pair).
5. Verify: an existing browser session keeps its trial and age state; `/readyz` stays ready.
6. Wait until the longest outstanding token signed with the old key has expired: 30 days for `age_ok`. The trial cookie has `Max-Age` of 365 days, so a returning visitor whose cookie was signed with the old key and is older than the overlap will simply receive a new trial identity once the previous key is removed. Signed image URLs expire within `IMAGE_URL_TTL_S` (default 300 s).
7. Clear `TRIAL_SECRET_PREVIOUS` and reload.

Side effect: subnet and identity digests are HMACs keyed with `TRIAL_SECRET`. After rotation, existing quota counters are keyed under new digests, so quota windows effectively reset for current users. Plan rotations for low-traffic periods.

Emergency rotation after a suspected leak: same steps, but consider clearing `TRIAL_SECRET_PREVIOUS` immediately so tokens signed with the leaked key stop verifying. Record the event with `docs/INCIDENT_TEMPLATE.md`. Whether a secret leak is a reportable incident is `[LEGAL-REVIEW]`.

## 3. Redis `maxmemory-policy`

Required: `noeviction` (used in `app/docker-compose.prod.yml`) or `volatile-ttl`.

Why: quota keys, subnet buckets, and budget counters carry TTLs, but policies such as `allkeys-lru` evict any key under memory pressure, including live quota keys. An evicted quota key looks like a brand-new identity, so users silently regain credits and abuse limits stop working without any error. `volatile-ttl` evicts only keys with a TTL, preferring those closest to expiry, which is less harmful but can still drop live counters; `noeviction` is preferred.

With `noeviction`, writes fail when Redis reaches `maxmemory`. The backend then applies `REDIS_FAILURE_MODE` (`FAIL_CLOSED` by default). Size `maxmemory` (compose: `256mb`) for peak key counts.

Check:

```bash
docker compose -f docker-compose.prod.yml exec redis redis-cli CONFIG GET maxmemory-policy
curl -s http://127.0.0.1:8000/readyz   # from inside the backend network; look for checks.redis.maxmemory_policy
```

`/readyz` reports `maxmemory_policy_warning` when the policy is neither `noeviction` nor `volatile-ttl`, or `unavailable` if `CONFIG GET` is not permitted.

## 4. Uvicorn production flags

The backend `Dockerfile` runs:

```text
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --timeout-keep-alive 5 --limit-concurrency 100 --limit-max-requests 10000
```

| Flag | Rationale |
|---|---|
| `--timeout-keep-alive 5` | Closes idle keep-alive connections after 5 s, limiting the number of sockets held by slow or idle clients behind Caddy. |
| `--limit-concurrency 100` | Caps concurrent connections/tasks per worker; excess requests get a 503 instead of unbounded memory growth during bursts. Tune to the VM size and `MAX_CONCURRENT_IMAGES`. |
| `--limit-max-requests 10000` | Recycles a worker after 10,000 requests to bound the effect of gradual memory growth. In-flight SSE streams are subject to graceful shutdown behaviour of the server (`unverified` under load here). |

Worker count: keep one worker unless `REDIS_URL` is set. With the in-memory store, each worker has separate quotas, and the backend logs `memory_store_multi_worker` when `WEB_CONCURRENCY > 1`.

## 5. Admin kill switches

Endpoints: `GET /admin/flags` and `POST /admin/flags`.

Access requirements (all must pass):

- `ADMIN_TOKEN` is non-empty (otherwise every call gets 403).
- Client IP (resolved with the trusted-proxy rules) is within `ADMIN_ALLOWED_CIDRS` (default loopback only).
- Per-IP rate limit `ADMIN_RPM` (default 30) not exceeded.
- Token supplied as `Authorization: Bearer <ADMIN_TOKEN>` or `X-Admin-Token: <ADMIN_TOKEN>`.

Flags: `images_disabled`, `unfiltered_disabled`, `maintenance_mode`.

```bash
# Read current flags
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" https://app.example.com/admin/flags

# Stop image generation (chat continues)
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"images_disabled": true}' https://app.example.com/admin/flags

# Force standard mode and block new age confirmations
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"unfiltered_disabled": true}' https://app.example.com/admin/flags

# Maintenance mode
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"maintenance_mode": true}' https://app.example.com/admin/flags

# Restore
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"images_disabled": false, "unfiltered_disabled": false, "maintenance_mode": false}' \
  https://app.example.com/admin/flags
```

`/admin/flags` is exempt from the CSRF custom-header check because it is protected by the admin token and CIDR allow-list. Flags persist in Redis under `admin:flags` when Redis is configured. The per-IP admin rate limit is process-local; with multiple workers also limit `/admin/flags` at the proxy. Because the backend port is not published, call the endpoint through Caddy from an allowed source address, or from inside the Docker network.

## 6. Stage-2 Ollama moderation

- `MODERATION_MODEL` is empty by default; stage 2 is disabled and `/readyz` reports `"moderation_stage2": {"status": "disabled"}`.
- No model is recommended here; suitability of any candidate is `unverified`.
- Before enabling, confirm the candidate exists on the Ollama host that `OLLAMA_BASE_URL` points to:

```bash
ollama list                 # see locally available models
ollama show <name>          # must succeed and print model details; if it errors, do not enable
```

- Set `MODERATION_MODEL=<name>` to exactly the name shown by `ollama show`, restart, and confirm `/readyz` shows `"moderation_stage2": {"status": "enabled", ...}`.
- Stage 2 supplements, and never replaces, the unconditional stage-1 hard blocklist.
- Test with the moderation corpus: `cd app && ../.venv/bin/pytest -s tests/test_phase_b_moderation.py`.

## 7. ComfyUI verification and image pinning

Verify the real ComfyUI instance supports the cancellation endpoints used by the backend (`POST /queue {"delete": [...]}` is `unverified` on your instance until this passes):

```bash
python3 app/scripts/check_comfy_endpoints.py --url "$COMFY_HTTP_URL" --token "$COMFY_AUTH_TOKEN"
```

For the Colab path, point `--url` at the tunnel URL and pass the token printed by `colab_comfy_server.py`. `[LEGAL-REVIEW]` Colab use is personal/dev/demo only and must respect Google Colab terms.

Pin base image digests (requires `crane`, `skopeo`, or `docker`, plus network access; `NOT RUN` here):

```bash
cd app
./scripts/pin_digests.sh           # print resolved digests
./scripts/pin_digests.sh --apply   # rewrite Dockerfiles and docker-compose.prod.yml
git diff                           # review before committing
```

## 8. Health, readiness, metrics

- `GET /healthz`: process liveness.
- `GET /readyz`: Redis ping and `maxmemory-policy`, LLM provider health, ComfyUI `/system_stats` and circuit state, stage-2 moderation state. Returns 503 when not ready.
- `GET /metrics`: Prometheus format; requires `METRICS_TOKEN` via `Authorization: Bearer` or `X-Metrics-Token`.
- Dashboard: `app/monitoring/grafana_dashboard.json`.

## 9. 3 a.m. incident playbooks

Open an incident record with `docs/INCIDENT_TEMPLATE.md` for anything SEV1–SEV3.

### 9.1 ComfyUI GPU hang or out of memory

1. Check `/readyz` → `checks.comfyui` (`ok`, `circuit_state`).
2. If images are failing or the GPU is wedged, contain: `POST /admin/flags {"images_disabled": true}`. Chat keeps working.
3. Inspect the ComfyUI host (GPU memory, process state) with your platform's tools. If a job is stuck, the backend cancels abandoned jobs itself; for a wedged server, restart ComfyUI.
4. Run `python3 app/scripts/check_comfy_endpoints.py --url "$COMFY_HTTP_URL" --token "$COMFY_AUTH_TOKEN"`.
5. Watch `comfy_seconds`, `queue_depth`, `refunds_total`, and `circuit_state{upstream="comfyui"}` in Grafana. Credits are refunded when the upstream errors, times out, or the client disconnects before rendering starts.
6. When `/readyz` shows ComfyUI ok and the breaker closed, re-enable images: `{"images_disabled": false}`.

### 9.2 OpenRouter 429 burst

1. Confirm from logs (`upstream_llm_error`) and `llm_first_token_seconds{provider="openrouter"}`.
2. Expected behaviour: HTTP 429 is never retried; the router fails over once to Ollama when `OPENROUTER_FALLBACK_TO_OLLAMA=true`. Do not add retry loops.
3. If Ollama is unavailable or overloaded, users receive a static error. Consider `{"maintenance_mode": true}` if the experience is broadly broken.
4. Check whether the free-tier limit is exhausted for the day; optionally switch `LLM_PROVIDER=ollama` and restart.
5. If 429s continue after the limit resets, investigate abuse (see 9.4).

### 9.3 Redis outage (`FAIL_CLOSED`)

1. `/readyz` returns 503 with `checks.redis.ok: false`.
2. With `REDIS_FAILURE_MODE=FAIL_CLOSED` (default), quota operations fail closed and clients receive `SERVER_BUSY` rather than unlimited free usage. This is intended.
3. Check the Redis container: `docker compose -f docker-compose.prod.yml ps redis` and `... logs redis`. Restart it if needed.
4. Note: compose runs Redis with `--save ""` and `--appendonly no`, so a Redis restart loses counters; quotas reset. Record this in the incident.
5. Do not switch to `FAIL_OPEN` in production to "restore service" without an explicit decision; it removes quota enforcement while Redis is down.
6. After recovery, confirm `/readyz` ready and `maxmemory-policy` is `noeviction`.

### 9.4 Abuse spike on `/api/chat`

1. Look at `requests_total{path="/api/chat"}`, `trial_exhausted_total`, `safety_blocked_total`, and `trial_anomaly_detected` log lines (tid prefix only).
2. Contain according to the symptom:
   - Image abuse or GPU cost: `{"images_disabled": true}`.
   - Unsafe content attempts in unfiltered mode: `{"unfiltered_disabled": true}`.
   - Broad attack: `{"maintenance_mode": true}`.
3. Check subnet limits (`SUBNET_CHAT_RPM`, `SUBNET_TRIAL_RPM`, `TRIAL_SUBNET_MULTIPLIER`) and consider enabling `POW_DIFFICULTY` (0 = off).
4. Verify client IPs are resolved correctly: if `TRUSTED_PROXY_CIDRS` is wrong, all users may appear as the proxy IP, or spoofed headers may be trusted.
5. If logs show suspected illegal content, follow the reporting placeholders in `docs/INCIDENT_TEMPLATE.md`. `[LEGAL-REVIEW]`
6. Keep `LOG_PROMPTS=false` unless an investigation requires plaintext and counsel/policy allows it. `[LEGAL-REVIEW]`

### 9.5 Other quick references

- Leaked secret: rotate `TRIAL_SECRET` (section 2) or replace the affected provider/admin token, then redeploy. Check git history with a secret scanner (`gitleaks`, `NOT RUN` here).
- Moderation false-positive flood: compare `safety_blocked_total` by rule; reproduce with the corpus test before changing patterns. Never weaken the hard blocklist to reduce false positives.
- ComfyUI down entirely: same as 9.1.
