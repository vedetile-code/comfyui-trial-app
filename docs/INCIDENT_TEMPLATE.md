# Incident Response Template

Copy this file for each incident. Do not paste plaintext user prompts, cookies, tokens, or secrets into the record. Items that require legal judgement are marked `[LEGAL-REVIEW]`.

## 1. Summary

| Field | Value |
|---|---|
| Incident ID | INC-YYYYMMDD-NN |
| Title | |
| Severity | SEV1 / SEV2 / SEV3 / SEV4 |
| Status | Open / Contained / Resolved / Closed |
| Incident commander | |
| Started (detected) | YYYY-MM-DD HH:MM (timezone) |
| Contained | |
| Resolved | |
| Affected components | API / Redis / Ollama / OpenRouter / ComfyUI / Colab tunnel / Caddy / Frontend |
| User impact | |

## 2. Severity rubric

| Severity | Definition | Examples | Response target |
|---|---|---|---|
| SEV1 | Safety control failure, confirmed exposure of illegal content, secret compromise with active abuse, or total outage | Hard-blocklist bypass reaching users; suspected child sexual abuse material generated or requested; leaked `TRIAL_SECRET`/`ADMIN_TOKEN` being exploited | Immediate; page incident commander; contain first |
| SEV2 | Major degradation or security control weakened without confirmed exploitation | Redis down with `FAIL_CLOSED` (quota endpoints unavailable); ComfyUI down; moderation stage failing open unexpectedly; CSRF/origin checks misconfigured | Urgent, same day |
| SEV3 | Partial degradation or contained abuse | OpenRouter 429 burst with Ollama fallback working; elevated false positives; subnet limit misconfiguration affecting some users | Next business day |
| SEV4 | Minor issue, no user-visible impact | Dashboard gap, noisy log warning, documentation error | Scheduled |

Severity definitions and notification duties are operational defaults; regulatory classification is `[LEGAL-REVIEW]`.

## 3. Timeline log

| Time (timezone) | Actor | Event / action | Evidence reference |
|---|---|---|---|
| | | Detected by (alert, user report, log) | |
| | | | |

## 4. Immediate containment

Use the live kill switches before making code or infrastructure changes. See `docs/RUNBOOK.md` section 5.

| Action | Command | Applied at | Reverted at |
|---|---|---|---|
| Disable image generation | `POST /admin/flags {"images_disabled": true}` | | |
| Disable unfiltered mode | `POST /admin/flags {"unfiltered_disabled": true}` | | |
| Maintenance mode | `POST /admin/flags {"maintenance_mode": true}` | | |
| Rotate `TRIAL_SECRET` | Runbook section 2 | | |
| Replace `ADMIN_TOKEN` / `METRICS_TOKEN` / `COMFY_AUTH_TOKEN` / `OPENROUTER_API_KEY` | Update secret store and redeploy | | |

Record the flag state before and after: `GET /admin/flags`.

## 5. Evidence capture (without plaintext prompts)

Collect:

- Request IDs (`X-Request-ID`) and UTC timestamps from JSON logs.
- Log lines such as `chat_request_accepted` with `prompt_sha256`, `safety_blocked_total` labels, `trial_anomaly_detected` (tid prefix only), `admin_flags_updated`.
- `/readyz` output and relevant `/metrics` snapshots or Grafana panels.
- Configuration summary from the boot log (`config_loaded`, secrets redacted).
- Git commit deployed (`git rev-parse HEAD`).

Rules:

- Keep `LOG_PROMPTS=false`. If plaintext content is genuinely required, record who approved it and why. `[LEGAL-REVIEW]`
- Do not download, copy, or redistribute suspected illegal imagery for evidence unless instructed by counsel or law enforcement; preserve references (request ID, image id, timestamps, hashes) instead. `[LEGAL-REVIEW]`
- Store evidence in an access-controlled location; note retention. `[LEGAL-REVIEW]`

| Evidence item | Location | Collected by | Time |
|---|---|---|---|
| | | | |

## 6. Root cause

- What happened:
- Why it happened (technical cause):
- Why it was not prevented or detected earlier:
- Related finding (R1–R15) or phase, if any:

## 7. Action items

| # | Action | Owner | Due | Status |
|---|---|---|---|---|
| 1 | | | | |
| 2 | Add or update a regression test that fails before the fix | | | |

## 8. Notification and reporting placeholders

Complete only with guidance from counsel.

- Personal-data breach assessment required? Yes / No / Unknown — `[LEGAL-REVIEW]`
- Supervisory authority notification (jurisdiction, deadline): `[LEGAL-REVIEW — authority and deadline to be confirmed by counsel]`
- Affected-user notification: `[LEGAL-REVIEW]`
- Suspected child sexual abuse material: preserve references without copying content; report to the legally designated authority/hotline for the operating jurisdiction: `[LEGAL-REVIEW — reporting channel and mandatory-reporting duties to be confirmed by counsel]`
- Law-enforcement contact: `[LEGAL-REVIEW]`
- Sub-processor notification (OpenRouter, Cloudflare, Google Colab, hosting provider), if relevant: `[LEGAL-REVIEW]`
- Abuse/takedown contact for user reports: `[PLACEHOLDER — set contact address]`

## 9. Closure

| Field | Value |
|---|---|
| Closed by | |
| Closed at | |
| Post-incident review date | |
| Lessons learned | |
