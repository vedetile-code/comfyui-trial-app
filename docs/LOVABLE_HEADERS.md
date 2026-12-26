# Security Headers for Lovable Hosting (R14)

When the Vite/React frontend is hosted on Lovable (e.g. `https://your-app.lovable.app` or a custom domain) and talks cross-site to the FastAPI backend (e.g. `https://api.example.com`), apply the following HTTP response headers in Lovable hosting settings (or your Cloudflare/CDN Transform Rules in front of the Lovable origin).

## Required Response Headers

Replace `https://api.example.com` with your exact FastAPI origin:

```text
Strict-Transport-Security: max-age=63072000; includeSubDomains; preload
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
Referrer-Policy: strict-origin-when-cross-origin
Permissions-Policy: camera=(), microphone=(), geolocation=()
Cross-Origin-Opener-Policy: same-origin
Cross-Origin-Resource-Policy: same-origin
Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https://api.example.com; connect-src 'self' https://api.example.com; frame-ancestors 'none'; base-uri 'none'; form-action 'self'
```

## JSON / Platform Config Block (Netlify/Vercel/Cloudflare-style)

```json
{
  "headers": [
    {
      "source": "/(.*)",
      "headers": [
        { "key": "Strict-Transport-Security", "value": "max-age=63072000; includeSubDomains; preload" },
        { "key": "X-Content-Type-Options", "value": "nosniff" },
        { "key": "X-Frame-Options", "value": "DENY" },
        { "key": "Referrer-Policy", "value": "strict-origin-when-cross-origin" },
        { "key": "Permissions-Policy", "value": "camera=(), microphone=(), geolocation=()" },
        { "key": "Cross-Origin-Opener-Policy", "value": "same-origin" },
        { "key": "Cross-Origin-Resource-Policy", "value": "same-origin" },
        {
          "key": "Content-Security-Policy",
          "value": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https://api.example.com; connect-src 'self' https://api.example.com; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        }
      ]
    }
  ]
}
```

## Cross-Site Image Delivery Note

When `IMAGE_DELIVERY=url` and the UI is on a different registrable domain than the API:
1. Set `COOKIE_CROSS_SITE=true` and `COOKIE_SECURE=true` on the FastAPI backend.
2. Add the exact Lovable origin to `FRONTEND_ORIGINS` (no wildcard `*`).
3. FastAPI's `SecurityHeadersMiddleware` automatically sets `Cross-Origin-Resource-Policy: cross-origin` on `/api/image/*` when `COOKIE_CROSS_SITE=true` so `<img src="https://api.example.com/api/image/...">` renders under COOP/CORP without loosening `same-site` on JSON endpoints.
