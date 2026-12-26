# Open Grok-Style Assistant

Open-weight chat plus real-time image generation, zero cloud cost, no signup.

## Quick start (local)
1. `ollama pull mannix/llama3.1-8b-abliterated:tools-q4_k_m` (native tool calling, 4.9 GB). The `:agent` tags do not exist on Ollama. `richardyoung/qwen3-14b-abliterated` also works through the text `<tool_call>` fallback.
2. Install ComfyUI with `qwen_3_4b.safetensors` (text_encoders), `z_image_turbo_bf16.safetensors` (diffusion_models), `ae.safetensors` (vae); run `python main.py`.
3. `cp .env.example .env`, set `TRIAL_SECRET`, then `make dev` and open http://localhost:3000.

## Free cloud hybrid
- Set `LLM_PROVIDER=openrouter` and `OPENROUTER_API_KEY`. Free models are capped at 20 requests/min and 50/day (1,000/day after buying $10 of credits); failed requests count; a 429 is never retried and falls back to Ollama or emits `UPSTREAM_RATE_LIMITED`.
- Run `scripts/colab_comfy_server.py` on a Colab T4 and copy the printed `COMFY_HTTP_URL` / `COMFY_WS_URL` into `.env`.

## Notes
- SSE events: session, thinking, token, tool_start, progress, image_complete, error, done.
- Trial identity = signed cookie + /24 (IPv4) or /48 (IPv6) subnet + device fingerprint; a per-subnet cap blocks cookie-clearing abuse. Set `TRUST_PROXY=true` only behind a trusted proxy.
- The safety filter is a regex layer, not a guarantee; add a classifier before public launch.
- `make verify` compiles the backend and validates the workflow graph.
