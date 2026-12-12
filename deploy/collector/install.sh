#!/usr/bin/env bash
# Install or upgrade the Bifrost central collector on this host with plain
# `docker` (no compose needed). Safe to re-run: the data volume and the tokens
# are kept, the container is rebuilt and replaced.
#
#   deploy/collector/install.sh [--bind IP] [--port N] [--machine NAME]
#                               [--configure-this-host]
#
# --bind      address to publish on; default: this host's Tailscale IPv4.
# --port      host port; default 8797 (the container always listens on 8797).
# --machine   name of the first machine token created; default: hostname.
# --configure-this-host
#             also point this host's Bifrost at the collector: writes
#             ~/.config/bifrost/config.toml and both token files (0600)
#             instead of printing the tokens.
#
# First run creates two tokens: a machine token (may send rows) and a viewer
# token (may read the summary page). Each is shown once, or written to files
# with --configure-this-host. Later runs never create or show tokens.
set -euo pipefail

NAME=bifrost-collector
VOLUME=bifrost-collector-data
PORT=8797
BIND=""
MACHINE="$(hostname -s)"
CONFIGURE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --bind) BIND="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --machine) MACHINE="$2"; shift 2 ;;
    --configure-this-host) CONFIGURE=1; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

command -v docker >/dev/null || { echo "docker is not installed" >&2; exit 1; }
if [ -z "$BIND" ]; then
  BIND="$(tailscale ip -4 2>/dev/null | head -1 || true)"
  [ -n "$BIND" ] || { echo "no Tailscale IPv4 found; pass --bind IP" >&2; exit 1; }
fi
case "$BIND" in
  0.0.0.0|::|"") echo "refusing to publish on all interfaces; bind a private address" >&2; exit 1 ;;
esac

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
VERSION="$(sed -n 's/^version *= *"\(.*\)"/\1/p' "$REPO/pyproject.toml" | head -1)"
IMAGE="$NAME:${VERSION:-dev}"
URL="http://$BIND:$PORT"

echo "==> building $IMAGE"
docker build -q -f "$REPO/deploy/collector/Dockerfile" -t "$IMAGE" -t "$NAME:latest" "$REPO" >/dev/null

admin() { docker run --rm -v "$VOLUME:/data" "$IMAGE" mcp-bifrost-collector "$@" --store /data; }

docker volume inspect "$VOLUME" >/dev/null 2>&1 || docker volume create "$VOLUME" >/dev/null

MACHINE_TOKEN=""
VIEWER_TOKEN=""
if [ -z "$(admin list-machines 2>/dev/null)" ]; then
  echo "==> first run: creating a machine token for '$MACHINE' and a viewer token"
  MACHINE_TOKEN="$(admin add-machine "$MACHINE" | sed -n 1p)"
  VIEWER_TOKEN="$(admin add-viewer viewer | sed -n 1p)"
fi

echo "==> (re)starting $NAME on $URL"
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" \
  --restart unless-stopped \
  --read-only --tmpfs /tmp \
  --cap-drop ALL --security-opt no-new-privileges:true \
  -p "$BIND:$PORT:8797" \
  -v "$VOLUME:/data" \
  "$IMAGE" >/dev/null

for _ in $(seq 1 30); do
  if curl -fsS "$URL/healthz" >/dev/null 2>&1; then break; fi
  sleep 1
done
curl -fsS "$URL/healthz" >/dev/null || { echo "collector did not become healthy; see: docker logs $NAME" >&2; exit 1; }
echo "==> healthy: $URL/healthz"

if [ -n "$MACHINE_TOKEN" ]; then
  if [ "$CONFIGURE" = 1 ]; then
    printf '%s' "$MACHINE_TOKEN" | "$REPO/deploy/client/setup.sh" --url "$URL"
    umask 077
    printf '%s' "$VIEWER_TOKEN" > "$HOME/.config/bifrost/central-viewer.token"
    echo "==> this host is configured; the viewer token (password for $URL/) is in"
    echo "    ~/.config/bifrost/central-viewer.token"
  else
    cat <<EOF

Tokens (shown once, only their hashes are stored):
  machine '$MACHINE': $MACHINE_TOKEN
  viewer:            $VIEWER_TOKEN

On each client:  printf '%s' '<machine token>' | vor central $URL   (then `vor on` in each project)
Summary page:    $URL/  (any username, viewer token as password)
EOF
  fi
fi

cat <<EOF

More machines:  docker exec $NAME mcp-bifrost-collector add-machine <name> --store /data
Backup:         docker exec $NAME mcp-bifrost-collector backup /data/backup-\$(date +%F) --store /data
Delete project: docker exec $NAME mcp-bifrost-collector delete-project <project> --store /data
EOF
