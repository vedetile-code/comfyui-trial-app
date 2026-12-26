# Lovable / Vite React Frontend

This directory is a self-contained Vite + React + TypeScript + Tailwind port of the UI from `app/frontend/src/app/page.tsx`.

## Architecture
- **UI only**: This frontend talks directly to the separately hosted Python FastAPI backend (`app/backend/`). Do **not** rewrite the FastAPI backend, moderation, trial manager, or ComfyUI proxy in Supabase edge functions.
- **API target**: Set `VITE_API_BASE_URL` (see `.env.example`) to your FastAPI origin (e.g. `https://api.example.com`).
- **Cross-site auth & cookies**:
  - Sends `credentials: "include"` for `SameSite=None; Secure; HttpOnly; Partitioned` cookies.
  - Automatically falls back to `Authorization: Trial <token>` and `X-Age-Token: <token>` stored in safe `sessionStorage` when third-party cookies are blocked (Safari ITP / Firefox ETP).
  - Always sends `X-Device-FP` (CSRF header) and a per-submit `Idempotency-Key`.
- **Security headers**: Configure your hosting platform's response headers per `../../docs/LOVABLE_HEADERS.md`, and add your exact Lovable origin to `FRONTEND_ORIGINS` on the FastAPI backend with `COOKIE_CROSS_SITE=true`.

## Commands
```bash
cp .env.example .env
npm install
npm test
npm run dev
npm run build
```
