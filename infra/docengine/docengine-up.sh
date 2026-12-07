#!/usr/bin/env bash
# docengine-up.sh NAME PORT WORK: run the ElixirOffice docengine as a hardened loopback service for
# one Atlas instance (ATLAS_DOCENGINE_URL=http://127.0.0.1:PORT, ATLAS_DOCENGINE_WORK=WORK).
# The image is pinned by digest. The container sees only WORK at /work: in/ holds the inputs the
# instance writes (mode 0644 files), out/ the job directories the service creates as uid 10001.
# The Atlas instance service runs as root on our hosts, so it can read and remove those job
# directories; an instance running as another user needs read and delete rights on WORK/out.
set -euo pipefail
NAME=${1:?name}; PORT=${2:?port}; WORK=${3:?work directory}
IMAGE=ghcr.io/leag1234/elixiroffice-docengine@sha256:412fdf10aed7cca1d827b4f12e38bf4d2abfb4949933a5d9fc182a8d78130372
install -d -m 0755 "$WORK" "$WORK/in"
install -d -m 0755 -o 10001 -g 10001 "$WORK/out"
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" --restart unless-stopped \
  --read-only --tmpfs /tmp --user 10001:10001 --cap-drop ALL \
  --security-opt no-new-privileges --memory 2g --pids-limit 256 \
  -p "127.0.0.1:$PORT:8080" -v "$WORK:/work" "$IMAGE" >/dev/null
for _ in $(seq 1 30); do
  curl -sf "http://127.0.0.1:$PORT/healthz" >/dev/null && { echo "$NAME ready on 127.0.0.1:$PORT"; exit 0; }
  sleep 1
done
echo "$NAME did not answer /healthz" >&2; exit 1
