#!/usr/bin/env bash
# Start a built image the way a user would, with no settings, and fail unless it works.
#
#   bash script/container-smoke.sh IMAGE [PLATFORM]
#
# The container runs read-only and non-root, as the published image does. It must answer /ready
# and serve the console, and the version in /openapi.json must equal pyproject.toml's. CI runs this
# on every pull request, and the release workflow runs it on each platform before anything is
# pushed. ENGINE picks the container CLI (default docker) and PORT the host port (default 8000).
set -euo pipefail

image="${1:?usage: container-smoke.sh IMAGE [PLATFORM]}"
platform="${2:-}"
engine="${ENGINE:-docker}"
port="${PORT:-8000}"
name="arc-payables-smoke-$$"
root="$(cd "$(dirname "$0")/.." && pwd)"

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo "--- container log ---" >&2
    "$engine" logs "$name" >&2 || true
  fi
  "$engine" rm -f "$name" >/dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT

platform_args=()
[ -n "$platform" ] && platform_args=(--platform "$platform")

"$engine" run -d --name "$name" "${platform_args[@]}" -p "127.0.0.1:$port:8000" --read-only \
  --tmpfs /app/data:rw,mode=1777 --tmpfs /tmp:rw,mode=1777 "$image" >/dev/null

# Emulated platforms start slowly, so allow two minutes.
for _ in $(seq 1 60); do
  curl -fsS "http://127.0.0.1:$port/ready" >/dev/null 2>&1 && break
  sleep 2
done
curl -fsS "http://127.0.0.1:$port/ready"
echo
curl -fsS "http://127.0.0.1:$port/console/" -o /dev/null

expected="$(python3 -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["project"]["version"])' "$root/pyproject.toml")"
reported="$(curl -fsS "http://127.0.0.1:$port/openapi.json" | python3 -c 'import json, sys; print(json.load(sys.stdin)["info"]["version"])')"
echo "pyproject $expected, image $reported${platform:+ ($platform)}"
test "$expected" = "$reported"
