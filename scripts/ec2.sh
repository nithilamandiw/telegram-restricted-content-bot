#!/usr/bin/env bash
# Run Compose with the same project name, files and persistent volumes every time.
set -euo pipefail
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ ! -f "$project_dir/.env" ]]; then
    echo 'Create .env from .env.example and fill in your Telegram credentials first.' >&2
    exit 1
fi
if [[ $# -eq 0 ]]; then
    echo 'Usage: bash scripts/ec2.sh <compose arguments> (e.g. ps, logs -f bot, stop)' >&2
    exit 1
fi
exec docker compose \
    --project-name telegram-downloader-ec2 \
    --project-directory "$project_dir" \
    --env-file "$project_dir/.env" \
    -f "$project_dir/compose.yaml" \
    -f "$project_dir/deploy/ec2/compose.yaml" "$@"
