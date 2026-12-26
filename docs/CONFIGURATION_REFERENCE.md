# Configuration Reference

Every environment variable read by `app/backend/config.py`, plus the frontend API base URL variables. "Default" is the value used by the code when the variable is unset or empty, which can differ from the sample value in `app/.env.example`; differences are noted. Booleans accept `1`, `true`, `yes`, `on` (case-insensitive); anything else is false.

Production boot refusals are listed in `docs/RUNBOOK.md` section 1.

## Runtime

| Variable | Default | Production requirement | Description | Security impact |
|---|---|---|---|---|
| `ENV` | `development` | Set `production` | `development` or `production`; any other value raises at startup | Enables production boot gates and HSTS |
| `LOG_LEVEL` | `INFO` | Optional | Root log level | `DEBUG` may increase log volume |
| `LOG_PROMPTS` | `false` | Keep `false` | Include plaintext prompt in `chat_request_accepted` logs | `true` writes user content to logs `[LEGAL-REVIEW]` |
| `LOG_RETENTION_DAYS` | `30` (minimum 1) | Operator policy | Intended log retention; enforced by host log driver, not the app | Longer retention increases exposure `[LEGAL-REVIEW]` |

## LLM providers

| Variable | Default | Production requirement | Description | Security impact |
|---|---|---|---|---|
| `LLM_PROVIDER` | `ollama` | Optional | `ollama` or `openrouter` | `openrouter` sends prompts to a third party `[LEGAL-REVIEW]` |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Optional | Ollama server URL | Must not be user-controllable (config only) |
| `OLLAMA_MODEL` | `mannix/llama3.1-8b-abliterated:tools-q4_k_m` | Optional | Ollama chat model (existing project default) | Model choice affects output behaviour; moderation still applies |
| `OLLAMA_THINK` | `false` | Optional | Enable native thinking only if the model supports it | None specific |
| `OPENROUTER_API_KEY` | empty | Required if using OpenRouter | OpenRouter API key | Secret; redacted in boot log |
| `OPENROUTER_BASE_URL` | `https://openrouter.ai/api/v1` | Optional | OpenRouter API base | Config only |
| `OPENROUTER_MODEL` | `openrouter/free` | Optional | OpenRouter model id | None specific |
| `OPENROUTER_REFERER` | `http://localhost:3000` | Optional | Sent as referer header to OpenRouter | Reveals configured site URL to provider |
| `OPENROUTER_TITLE` | `Grok-Style Open Assistant` | Optional | Sent as title header to OpenRouter | None specific |
| `OPENROUTER_FALLBACK_TO_OLLAMA` | `true` | Optional | Fail over once to Ollama on OpenRouter failure (429 is never retried) | Fallback keeps prompts local |

## ComfyUI

| Variable | Default | Production requirement | Description | Security impact |
|---|---|---|---|---|
| `COMFY_HTTP_URL` | `http://127.0.0.1:8188` | Optional | ComfyUI HTTP base URL | Non-loopback requires `COMFY_AUTH_TOKEN` in production |
| `COMFY_WS_URL` | empty (derived from `COMFY_HTTP_URL`, `http`→`ws`, `https`→`wss`) | Optional | ComfyUI WebSocket URL | Config only |
| `COMFY_TIMEOUT` | `90` | Optional | Total seconds allowed for a render | Bounds GPU time per request |
| `COMFY_AUTH_TOKEN` | empty | Required when `COMFY_HTTP_URL` is not loopback | Sent as `X-Comfy-Token` to the Colab token proxy | Secret; protects tunnel from unauthenticated use (R7) |
| `MAX_IMAGE_BYTES` | `12582912` (12 MiB; `.env.example` sample: `10485760`) | Optional | Maximum accepted PNG size; minimum 1024 | Limits memory use and oversized frames (R11) |
| `IMAGE_DELIVERY` | `inline` in development, `url` in production | Optional | `inline` base64 in SSE, or `url` signed `/api/image/{id}` | `url` avoids large SSE payloads and allows expiry |
| `IMAGE_URL_TTL_S` | `300` (minimum 1) | Optional | Signed image URL and blob TTL | Shorter TTL reduces exposure window |
| `IMAGE_STORE_MAX_BYTES` | `134217728` (128 MiB); must be ≥ `MAX_IMAGE_BYTES` | Optional | Total image store byte cap | Bounds memory/Redis usage |

## Trial identity, secrets, quotas

| Variable | Default | Production requirement | Description | Security impact |
|---|---|---|---|---|
| `TRIAL_SECRET` | empty (development generates an ephemeral secret; cookies reset on restart) | At least 32 bytes | HMAC key for trial tokens, age tokens, signed image URLs, identity digests | Secret; compromise allows forging identities |
| `TRIAL_SECRET_PREVIOUS` | empty | Only during rotation | Previous key accepted for verification only | Enables zero-downtime rotation (R12) |
| `TRIAL_IMAGE_LIMIT` | `5` | Optional | Image credits per identity per 24 h | Abuse economics |
| `TRIAL_CHAT_LIMIT` | `30` | Optional | Chat credits per identity per 24 h | Abuse economics |
| `TRIAL_SUBNET_MULTIPLIER` | `4` | Optional | Per-subnet quota = identity limit × multiplier | Limits cookie rotation within a subnet (R3) |
| `GLOBAL_IMAGE_BUDGET_PER_DAY` | `500` (`.env.example` sample: `1000`) | Optional | Global daily image budget; values `<= 0` disable the global budget check | Cost circuit breaker |
| `SUBNET_CHAT_RPM` | `60` (`.env.example` sample: `30`) | Optional | Per-subnet requests per minute for `/api/chat` | Cookie-independent rate limit |
| `SUBNET_TRIAL_RPM` | `120` (`.env.example` sample: `60`) | Optional | Per-subnet requests per minute for `/api/trial` | Cookie-independent rate limit |
| `POW_DIFFICULTY` | `0` (disabled); allowed 0–28 | Optional | SHA-256 proof-of-work leading zero bits for new identities | Raises cost of automated identity creation |

## Proxy, cookies, CORS

| Variable | Default | Production requirement | Description | Security impact |
|---|---|---|---|---|
| `TRUST_PROXY` | `false` | `true` behind Caddy (compose sets it) | Honour forwarding headers from trusted proxies | Wrong setting breaks or weakens IP-based limits (R8) |
| `TRUSTED_PROXY_CIDRS` | `172.16.0.0/12,127.0.0.1/32,::1/128` (`.env.example` sample: `127.0.0.1/32,::1/128`; prod compose: `172.28.0.0/16`) | Set to the actual proxy subnet | Comma-separated trusted proxy CIDRs | Too broad a range lets clients spoof IPs |
| `TRUST_CF_CONNECTING_IP` | `false` | Only behind Cloudflare proxy | Use `CF-Connecting-IP` | Enable only when Cloudflare is the trusted edge |
| `COOKIE_SECURE` | `false` in development, `true` in production | Must be `true` | `Secure` attribute on cookies | Prevents cookie transmission over HTTP |
| `COOKIE_CROSS_SITE` | `false` | `true` when UI is on another registrable domain | `SameSite=None; Secure; HttpOnly; Partitioned` cookies | Cross-site cookies need CSRF checks (R15) |
| `FRONTEND_ORIGINS` | `http://localhost:3000` in development | Explicit `https://` origins, no `*` | Comma-separated CORS and Origin-check allow-list | Controls which sites can call the API with credentials |

## State store and limits

| Variable | Default | Production requirement | Description | Security impact |
|---|---|---|---|---|
| `REDIS_URL` | empty (memory backend) | Required | Redis connection URL | Production refuses to boot without it (R9) |
| `REDIS_FAILURE_MODE` | `FAIL_CLOSED` | Keep `FAIL_CLOSED` | Behaviour when Redis errors: `FAIL_CLOSED` or `FAIL_OPEN` | `FAIL_OPEN` removes quota enforcement during outages |
| `MEMORY_STORE_MAX_KEYS` | `50000` | n/a (dev only) | Hard cap for in-memory store | Fails closed for new identities when full |
| `WEB_CONCURRENCY` | `1` | `1` unless Redis is used | Declared worker count; warns if >1 with memory store | Multiple workers split in-memory quotas |
| `MAX_BODY_BYTES` | `65536` | Optional | Request body cap | DoS protection (R5) |
| `BODY_READ_TIMEOUT_S` | `15` | Optional | Body read timeout | Slowloris protection (R5) |
| `REQUEST_DEADLINE_S` | `180` | Optional | Whole-request deadline for chat streams | Bounds resource hold time |
| `MAX_CONCURRENT_IMAGES` | `2` | Optional | Concurrent ComfyUI renders | GPU protection |
| `MAX_IMAGE_QUEUE_SIZE` | `20` | Optional | Maximum queued image jobs | GPU protection; `QUEUE_FULL` beyond this |
| `SSE_HEARTBEAT_S` | `15` | Optional | SSE heartbeat comment interval | Keeps proxies from closing idle streams |

## Moderation, age gate, privacy

| Variable | Default | Production requirement | Description | Security impact |
|---|---|---|---|---|
| `MODERATION_MODEL` | empty (stage 2 disabled) | Optional | Ollama model for stage-2 moderation; verify with `ollama show <name>` first | Supplements stage 1; no model is recommended without verification |
| `AGE_VERIFICATION_PROVIDER` | `none` | Optional | `none`/`clickthrough`/`self_attestation` = click-through; other values raise unless an adapter is registered | Click-through is not age verification `[LEGAL-REVIEW]` |
| `CRISIS_RESOURCES_JSON` | empty (generic text, no phone numbers) | Configure per jurisdiction | JSON array of localized crisis resources | Wording and resources `[LEGAL-REVIEW]` |

## Observability and admin

| Variable | Default | Production requirement | Description | Security impact |
|---|---|---|---|---|
| `METRICS_TOKEN` | empty | Set a strong token | Protects `GET /metrics`; if empty, only loopback peers in development are allowed | Prevents metrics disclosure |
| `ADMIN_TOKEN` | empty (admin endpoints return 403) | Set a strong token to use kill switches | Protects `GET/POST /admin/flags` | Secret; controls kill switches |
| `ADMIN_ALLOWED_CIDRS` | `127.0.0.1/32,::1/128` | Restrict to operator networks | IP allow-list for admin endpoints | Limits admin exposure |
| `ADMIN_RPM` | `30` (minimum 1) | Optional | Per-IP admin request rate limit | Slows token guessing |
| `IDEMPOTENCY_TTL_S` | `300` (minimum 1) | Optional | Lifetime of cached `Idempotency-Key` results | Cached responses may include generated content |
| `CB_FAILURE_THRESHOLD` | `3` (minimum 1) | Optional | Consecutive failures before a circuit opens | Availability tuning |
| `CB_RECOVERY_TIMEOUT_S` | `30.0` (minimum 0.1) | Optional | Seconds before an open circuit allows a half-open probe | Availability tuning |

## Frontend

These are build-time variables for the browser apps and are not read by `config.py`.

| Variable | Default | Where | Description | Security impact |
|---|---|---|---|---|
| `NEXT_PUBLIC_API_URL` | `http://localhost:8000` | `app/frontend` (also `.env.example`, frontend Dockerfile build arg) | Base URL of the FastAPI backend | Public in the browser bundle; must be HTTPS in production and its origin must be compatible with CSP `connect-src` |
| `VITE_API_BASE_URL` | `http://localhost:8000` | `app/lovable-frontend/.env.example` | Base URL of the FastAPI backend for the Lovable port | Public in the bundle; the Lovable origin must be listed in `FRONTEND_ORIGINS` |

## Listed in `.env.example` but not read by the backend

| Variable | Status |
|---|---|
| `COMFY_CONNECT_TIMEOUT` | Present in `app/.env.example`; not read by `config.py` or other backend modules. Changing it has no effect. |
| `COMFY_RETRY_ATTEMPTS` | Present in `app/.env.example`; not read by `config.py` or other backend modules. Changing it has no effect. |
