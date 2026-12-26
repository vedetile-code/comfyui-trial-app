// R14: Next.js 14 per-request nonce Content-Security-Policy middleware.
// NOTE: Live Next.js 14 runtime nonce hydration behavior is unverified until `npm run build && npm run start` runs.
import { NextRequest, NextResponse } from "next/server";

function getApiOrigin(): string {
  const raw = process.env.NEXT_PUBLIC_API_URL || "";
  if (!raw) return "";
  try {
    return new URL(raw).origin;
  } catch {
    return "";
  }
}

export function middleware(request: NextRequest) {
  const nonce = Buffer.from(crypto.randomUUID()).toString("base64");
  const apiOrigin = getApiOrigin();
  const connectSrc = apiOrigin ? `'self' ${apiOrigin}` : "'self'";
  const imgSrc = apiOrigin ? `'self' data: blob: ${apiOrigin}` : "'self' data: blob:";

  const csp = [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}'`,
    "style-src 'self' 'unsafe-inline'",
    `img-src ${imgSrc}`,
    `connect-src ${connectSrc}`,
    "frame-ancestors 'none'",
    "base-uri 'none'",
    "form-action 'self'",
  ].join("; ");

  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("Content-Security-Policy", csp);

  const response = NextResponse.next({
    request: { headers: requestHeaders },
  });
  response.headers.set("Content-Security-Policy", csp);
  return response;
}

export const config = {
  matcher: [
    {
      source: "/((?!api|_next/static|_next/image|favicon.ico).*)",
      missing: [
        { type: "header", key: "next-router-prefetch" },
        { type: "header", key: "purpose", value: "prefetch" },
      ],
    },
  ],
};
