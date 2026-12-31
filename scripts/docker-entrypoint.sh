#!/usr/bin/env bash
# Docker entrypoint: seed config.yaml into the persistent data volume on the
# first run, then exec the server (D5).
#
# config.yaml holds live operator state (healthchecks, alerting, settings,
# admin user). /app itself is replaced whenever the image is upgraded, so the
# Docker image sets STATUS_CONFIG_PATH=/app/instance/config.yaml — inside the
# mounted instance/ volume — and this script seeds it from the image's baked
# default once. Existing config in the volume is never overwritten.
set -euo pipefail

APP_DIR="${STATUS_APP_DIR:-/app}"
CONFIG_PATH="${STATUS_CONFIG_PATH:-$APP_DIR/instance/config.yaml}"
DEFAULT_CONFIG="$APP_DIR/config.yaml"

if [ ! -e "$CONFIG_PATH" ] && [ -f "$DEFAULT_CONFIG" ] && [ "$CONFIG_PATH" != "$DEFAULT_CONFIG" ]; then
    mkdir -p "$(dirname "$CONFIG_PATH")"
    cp "$DEFAULT_CONFIG" "$CONFIG_PATH"
    chmod 0600 "$CONFIG_PATH"
fi

exec "$@"
