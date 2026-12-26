#!/usr/bin/env python3
"""Manual verification helper for real ComfyUI endpoints (R6).

NOTE: ComfyUI POST /queue {"delete": [...]} support is marked UNVERIFIED on your
real ComfyUI instance until you run this script against it.

Usage:
    python3 app/scripts/check_comfy_endpoints.py --url http://127.0.0.1:8188 --token "$COMFY_AUTH_TOKEN"
"""

import argparse
import os
import sys

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify ComfyUI HTTP endpoints for Phase D cancellation.")
    parser.add_argument(
        "--url",
        default=os.getenv("COMFY_HTTP_URL", "http://127.0.0.1:8188"),
        help="ComfyUI base HTTP URL (default: $COMFY_HTTP_URL or http://127.0.0.1:8188)",
    )
    parser.add_argument(
        "--token",
        default=os.getenv("COMFY_AUTH_TOKEN", ""),
        help="Optional X-Comfy-Token value (default: $COMFY_AUTH_TOKEN)",
    )
    parser.add_argument(
        "--test-interrupt",
        action="store_true",
        help="Also POST /interrupt (safe when idle, interrupts any active render).",
    )
    args = parser.parse_args()

    base = args.url.rstrip("/")
    headers = {"X-Comfy-Token": args.token} if args.token else {}
    ok_all = True

    with httpx.Client(timeout=10.0, headers=headers) as client:
        checks = [
            ("GET /system_stats", "GET", f"{base}/system_stats", None),
            ("GET /queue", "GET", f"{base}/queue", None),
            (
                "POST /queue (delete dummy id)",
                "POST",
                f"{base}/queue",
                {"delete": ["00000000-0000-0000-0000-000000000000"]},
            ),
        ]
        if args.test_interrupt:
            checks.append(("POST /interrupt", "POST", f"{base}/interrupt", None))

        for label, method, url, payload in checks:
            try:
                res = client.request(method, url, json=payload)
                passed = 200 <= res.status_code < 300
                status = "OK" if passed else f"FAIL (HTTP {res.status_code})"
                print(f"[{status}] {label} -> {url}")
                if not passed:
                    ok_all = False
            except Exception as exc:
                print(f"[ERROR] {label} -> {url}: {exc}")
                ok_all = False

    if not args.test_interrupt:
        print("[SKIP] POST /interrupt (pass --test-interrupt to verify when ComfyUI is idle)")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
