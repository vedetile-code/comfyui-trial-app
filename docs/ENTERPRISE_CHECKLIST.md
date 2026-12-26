# Enterprise readiness checklist

- [ ] TRIAL_SECRET set (32+ random bytes), rotated on a schedule
- [ ] REDIS_URL set; Redis password + TLS; persistence on
- [ ] COOKIE_SECURE=true, TRUST_PROXY=true only behind your proxy
- [ ] FRONTEND_ORIGINS lists exact production origins
- [ ] TLS terminated at proxy; HSTS enabled
- [ ] ComfyUI not exposed publicly (private network or tunnel with access control)
- [ ] Prompt logging off or hashed; retention policy written
- [ ] Moderation stage 2 enabled and corpus-tested
- [ ] Backups, alerts, on-call runbook
- [ ] Legal review of age-gate, content policy, privacy notice [LEGAL-REVIEW]
