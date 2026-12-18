#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
project="telemed-ttl-$$"
override=$(mktemp)
export TELEMED_PORT="${TELEMED_TTL_TEST_PORT:-18081}"
export ROOM_TTL_SECONDS=3 TRANSCRIPT_TTL_SECONDS=8 FINALIZE_TIMEOUT_SECONDS=3

compose_ttl() {
    docker compose -p "$project" -f compose.yaml -f "$override" --profile test "$@"
}

cleanup() {
    compose_ttl down >&2 || true
    rm -f "$override"
}
trap cleanup EXIT

cat > "$override" <<'YAML'
services:
  orchestrator:
    image: telemed-orchestrator
  audio:
    image: telemed-audio
  video:
    image: telemed-video
  gateway:
    image: telemed-gateway
  test:
    image: telemed-test
volumes:
  model-cache:
    external: true
    name: telemed_model-cache
YAML

compose_ttl up -d --no-build --wait --wait-timeout 60 orchestrator audio video gateway
compose_ttl run --rm --no-deps -e TEST_SHORT_TTL=1 \
    -v "$PWD/tests:/app/tests:ro" -v "$PWD/audio:/app/audio:ro" test \
    python -m pytest -q --tb=short tests/test_integration.py::test_natural_expiry_and_transcript_cleanup
