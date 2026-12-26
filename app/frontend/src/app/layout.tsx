import type { Metadata } from "next";
import { headers } from "next/headers";
import "./globals.css";

// Force dynamic rendering so Next.js 14 reads the per-request CSP nonce from
// middleware.ts and attaches it to inline hydration <script> tags.
export const dynamic = "force-dynamic";

export const metadata: Metadata = {
  title: "Open Grok-Style Assistant",
  description: "Open-weight chat and real-time image generation",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  // Reading headers() ensures Next.js propagates the request CSP nonce during SSR.
  headers();
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
