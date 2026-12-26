# DPIA Starter

A starting point for a Data Protection Impact Assessment of the ComfyUI trial app. This is an engineering draft, not legal advice. Every conclusion about lawful basis, necessity, proportionality, or regulatory duties is marked `[LEGAL-REVIEW]` and must be completed by qualified counsel or the responsible data protection lead.

## 1. Product description

- Zero-signup chat assistant with optional image generation through ComfyUI.
- Free trial quotas per anonymous trial identity and per network subnet.
- Two content modes: `standard` and `unfiltered_18_plus` (the latter requires a server-issued age confirmation token).
- Frontends: Next.js (`app/frontend`) and a Lovable Vite/React port (`app/lovable-frontend`).

What the product does **not** claim:

- No certification or compliance attestation.
- No age verification: the default age gate is a self-attestation click-through.
- No guarantee that moderation is complete.

## 2. Processing purpose and legal basis

| Processing | Purpose | Legal basis |
|---|---|---|
| Anonymous trial identity and quota counters | Provide the free trial and prevent quota abuse | `[LEGAL-REVIEW]` |
| Subnet-based rate limits | Abuse prevention and capacity protection | `[LEGAL-REVIEW]` |
| Device fingerprint anomaly scoring | Detect trial farming | `[LEGAL-REVIEW]` |
| Sending prompts to an LLM provider and prompts to ComfyUI | Generate responses and images | `[LEGAL-REVIEW]` |
| Content moderation | Prevent harmful or illegal outputs, including child-safety protections | `[LEGAL-REVIEW]` |
| Age confirmation token | Gate `unfiltered_18_plus` mode | `[LEGAL-REVIEW]` |
| Operational logs and metrics | Security, debugging, capacity | `[LEGAL-REVIEW]` |

## 3. Data minimization

- No account, email, name, or payment data is collected.
- Client IPs are truncated to IPv4 `/24` or IPv6 `/48` before being turned into keyed HMAC digests used as store keys.
- Trial identity and subnet keys stored server-side are HMAC-SHA256 digests keyed with `TRIAL_SECRET`.
- Prompts are logged as a short SHA-256 hash (`prompt_sha256`) by default; plaintext only if `LOG_PROMPTS=true`.
- Generated images delivered by signed URL expire after `IMAGE_URL_TTL_S` (default 300 s).
- Idempotency records expire after `IDEMPOTENCY_TTL_S` (default 300 s).
- The device fingerprint is a soft signal held in bounded process memory, not persisted to Redis.

Caveats: the fingerprint value is stored in memory as received from the browser; the short prompt hash is unsalted. See `docs/DATA_FLOW_AND_INVENTORY.md`.

## 4. Data flows and inventory

See `docs/DATA_FLOW_AND_INVENTORY.md` for the Mermaid diagram, inventory table, and retention table.

## 5. Child safety and age gate

- Minor cues combined with sexual cues are blocked in **all** modes by the unconditional stage-1 hard rules, including numeric and spelled-out ages, roles, and starter-set multilingual phrases.
- `POST /api/age-confirm` issues an HMAC-signed `age_ok` token bound to the trial ID, valid for 30 days. Without a valid token, `unfiltered_18_plus` is silently downgraded to `standard`.
- `AGE_VERIFICATION_PROVIDER=none` is a click-through self-attestation. It is **not** legal age verification or age assurance. `[LEGAL-REVIEW]`
- An `AgeVerificationProvider` adapter interface exists for integrating a compliant provider later; no third-party vendor is integrated.
- Whether the service may offer adult content modes at all, and what age-assurance standard applies in each jurisdiction, is `[LEGAL-REVIEW]`.
- Handling and reporting of suspected child sexual abuse material: see `docs/INCIDENT_TEMPLATE.md` section 8. `[LEGAL-REVIEW]`

## 6. Self-harm supportive response

- Plain chat messages expressing self-harm distress receive a fixed, non-judgmental supportive response instead of a flat block.
- Method or tutorial requests, and any image generation on the topic, remain blocked.
- Localized crisis resources come from `CRISIS_RESOURCES_JSON`. It is empty by default, and the default message contains **no phone numbers**. The operator must configure appropriate resources for each target jurisdiction. `[LEGAL-REVIEW]`
- Suitability and wording of crisis messaging, and any duty-of-care obligations, are `[LEGAL-REVIEW]`.

## 7. Third-party sub-processors

| Party | Role | Data potentially shared | When involved | Review |
|---|---|---|---|---|
| OpenRouter | Cloud LLM provider | Chat messages and history sent for completion | `LLM_PROVIDER=openrouter` (fallback on failure goes from OpenRouter to local Ollama, not the reverse) | `[LEGAL-REVIEW]` terms, retention, international transfers |
| Ollama | Local/self-hosted LLM and optional stage-2 moderation | Prompts processed on infrastructure you control | `LLM_PROVIDER=ollama` or fallback | Depends on hosting `[LEGAL-REVIEW]` |
| Cloudflare | Quick Tunnel for the Colab dev/demo path | Traffic between backend and Colab ComfyUI, including prompts and images | Only when ComfyUI runs behind a Cloudflare Quick Tunnel | `[LEGAL-REVIEW]` |
| Google Colab | Hosts ComfyUI in dev/demo | Prompts and generated images processed on the Colab runtime | Only in the Colab dev/demo setup | `[LEGAL-REVIEW]` terms of service |
| Hosting provider / Lovable hosting | Hosts API and/or frontend | Logs, traffic metadata | Deployment dependent | `[LEGAL-REVIEW]` |

Confirm the actual list for your deployment; remove parties you do not use.

## 8. Security measures

Summarized from `docs/THREAT_MODEL_STRIDE.md`: signed tokens with constant-time verification, trusted-proxy IP resolution, CSRF/origin checks, body and queue limits, static error messages, security headers and CSP, non-root read-only containers, secrets excluded from images, TLS at Caddy, admin endpoints protected by token and CIDR allow-list.

## 9. Retention

See the retention table in `docs/DATA_FLOW_AND_INVENTORY.md`. `LOG_RETENTION_DAYS` (default 30) documents the intended log retention; enforcement is by the host log driver or purge job. Lawful retention periods: `[LEGAL-REVIEW]`.

## 10. Data-subject rights

- The service has no accounts, so there is no direct lookup by person. Records are keyed by pseudonymous digests derived from a trial ID and subnet.
- Access, erasure, objection, and portability requests: determine whether and how they apply to pseudonymous trial data, logs, and provider-held data. `[LEGAL-REVIEW]`
- Users can clear cookies and `sessionStorage` in their browser to drop their trial identity.
- Contact point for requests: `[PLACEHOLDER — set contact address]` `[LEGAL-REVIEW]`

## 11. Risks and mitigations

| Risk | Likelihood | Impact | Mitigation | Residual |
|---|---|---|---|---|
| Prompt contains personal or sensitive data and is sent to a cloud LLM | Medium | Medium | Local Ollama option; hashed prompt logs | `[LEGAL-REVIEW]` |
| Moderation misses harmful content | Unknown | High | Normalization pipeline, corpus gate, optional stage 2 | Not guaranteed complete |
| Minor bypasses click-through age gate | High | High | Hard minor-safety rules apply in every mode | `[LEGAL-REVIEW]` |
| Fingerprint used beyond abuse scoring | Low | Medium | Not used in quota key; memory only | Review before any new use |
| Logs retained longer than intended | Medium | Low–Medium | `LOG_RETENTION_DAYS` and host purge | Operator dependent |

## 12. Sign-off

| Role | Name | Date | Decision |
|---|---|---|---|
| Product owner | | | |
| Data protection lead / counsel | | | `[LEGAL-REVIEW]` |
