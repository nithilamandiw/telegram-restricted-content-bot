#!/usr/bin/env bash
# Run on the EC2 host after login and the old deployment's cutover are complete.
set -euo pipefail
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
compose() { bash "$script_dir/ec2.sh" "$@"; }

# Build and validate before replacing the running bot. Do not print resolved secrets.
compose config --quiet
compose build bot
# The CLI check takes a data-directory lock; isolate it from a running worker.
compose run --rm --no-deps -e DATA_DIR=/tmp/telegram-config-check \
    bot python -m telegram_downloader check
compose run --rm --no-deps bot python -c '
from telegram_downloader.config import Settings
s = Settings.load()
if not s.telegram_session and not s.session_path.is_file():
    raise SystemExit("No Telegram session. Run the login step in docs/ec2.md first.")
'
compose up -d
compose ps
echo 'Containers started. Check logs for "Bot ready" and test /start in Telegram.'
