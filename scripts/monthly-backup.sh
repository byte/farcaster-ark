#!/bin/sh
set -eu

REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
ARCHIVE_DIR=${FARCASTER_ARK_DIR:-"$HOME/FarcasterArk"}
API_KEY_FILE=${NEYNAR_API_KEY_FILE:-"$HOME/.config/farcaster-ark/neynar-api-key"}
PYTHON_BIN=${PYTHON_BIN:-"python3"}
USERNAME=${1:-${FARCASTER_USERNAME:-}}

if [ -z "$USERNAME" ]; then
  echo "Usage: $0 <farcaster-username>" >&2
  echo "Alternatively, set FARCASTER_USERNAME." >&2
  exit 2
fi

cd "$REPO_DIR"
exec "$PYTHON_BIN" -m farcaster_ark backup "$USERNAME" \
  --output "$ARCHIVE_DIR" \
  --api-key-file "$API_KEY_FILE"
