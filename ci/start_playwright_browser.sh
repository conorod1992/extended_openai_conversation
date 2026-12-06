#!/usr/bin/env bash
set -euo pipefail

# HA and its native Python builds stay on the runner. The browser shares
# loopback so it can load the same HTTP and WebSocket fixture endpoints.
port=3100
container="$(docker run --detach --rm --init --network host --ipc=host \
  --env HOME=/root \
  --volume "$PWD/node_modules:/opt/eoai-playwright/node_modules:ro" \
  "$EOAI_PLAYWRIGHT_IMAGE" node /opt/eoai-playwright/node_modules/playwright/cli.js \
  run-server --host 127.0.0.1 --port "$port")"

if ! curl --fail --silent --show-error --retry 10 --retry-connrefused \
  --retry-max-time 30 --max-time 3 "http://127.0.0.1:$port/json" > /dev/null; then
  docker logs "$container"
  exit 1
fi

echo "EOAI_PLAYWRIGHT_WS_ENDPOINT=ws://127.0.0.1:$port/" >> "$GITHUB_ENV"
