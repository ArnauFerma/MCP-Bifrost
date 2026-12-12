#!/usr/bin/env bash
# Point this machine's Bifrost at a central collector. A thin wrapper over
# `vor central`, kept for scripts:
#
#   printf '%s' '<machine token>' | deploy/client/setup.sh --url http://<tailscale-ip>:8797
#
# The token is read from stdin so it never lands in shell history or `ps`.
# Writes ~/.config/bifrost/config.toml (store = "central") and
# ~/.config/bifrost/central.token, both 0600. An existing config.toml is kept
# as config.toml.bak. Afterwards, in each project that should send training
# data, run `vor on`. No MCP restart is needed.
set -euo pipefail

URL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --url) URL="$2"; shift 2 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[ -n "$URL" ] || { echo "--url is required" >&2; exit 2; }
[ -t 0 ] && { echo "pipe the machine token on stdin" >&2; exit 2; }

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# Always this checkout's code, so the script and `vor` cannot disagree.
PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}" exec python3 -c \
  'import sys; from mcp_bifrost.vorcli import vor_main; sys.exit(vor_main(sys.argv[1:]))' \
  central "$URL"
