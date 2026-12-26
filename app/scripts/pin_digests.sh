#!/usr/bin/env bash
# Resolve real OCI image digests online using crane, skopeo, or docker buildx imagetools.
# Usage: ./scripts/pin_digests.sh [--apply]
set -euo pipefail

IMAGES=(
  "python:3.12-slim"
  "node:20-alpine"
  "redis:7-alpine"
  "caddy:2-alpine"
)

resolve_digest() {
  local img="$1"
  if command -v crane >/dev/null 2>&1; then
    crane digest "$img"
  elif command -v skopeo >/dev/null 2>&1; then
    skopeo inspect --format '{{.Digest}}' "docker://$img"
  elif command -v docker >/dev/null 2>&1; then
    docker buildx imagetools inspect "$img" --format '{{json .Manifest.Digest}}' | tr -d '"'
  else
    echo "ERROR: install crane, skopeo, or docker to resolve OCI digests" >&2
    return 1
  fi
}

APPLY=0
if [[ "${1:-}" == "--apply" ]]; then
  APPLY=1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

for img in "${IMAGES[@]}"; do
  digest="$(resolve_digest "$img")"
  pinned="${img}@${digest}"
  echo "$img -> $pinned"
  if [[ "$APPLY" -eq 1 ]]; then
    for target in "$APP_DIR/backend/Dockerfile" "$APP_DIR/frontend/Dockerfile" "$APP_DIR/docker-compose.prod.yml"; do
      if [[ -f "$target" ]]; then
        sed -i.bak "s|${img}\([^@]\)|${pinned}\1|g; s|${img}$|${pinned}|g" "$target"
        rm -f "${target}.bak"
      fi
    done
  fi
done
