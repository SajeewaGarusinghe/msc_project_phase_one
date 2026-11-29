#!/usr/bin/env bash
# Build the throwaway probe/sender image and import it into the k3d nodes (never pushed).
. "$(dirname "$0")/lib.sh"
log "test image $SENDER_IMAGE"
docker build -q -t "$SENDER_IMAGE" --build-arg BASE="$SENDER_BASE_IMAGE" \
  --build-arg PIP_PKGS="$SENDER_PIP" "$TRACKB/images/otlp-sender"
docker run --rm --entrypoint cat "$SENDER_IMAGE" /pip-freeze.txt > "$OUT/sender-pip-freeze.txt"
k3d image import -c "$CLUSTER" "$SENDER_IMAGE"
