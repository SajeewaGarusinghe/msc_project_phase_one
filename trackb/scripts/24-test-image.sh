#!/usr/bin/env bash
# Build the throwaway probe/sender image and import it into the k3d nodes (never pushed).
# The python base is pulled by digest: the digest for SENDER_BASE_IMAGE's tag is read from
# digests.lock (post-build review fix 8). The built image has no registry digest; its local IDs are
# recorded in digests.lock and checked by scripts/check_digests.sh (a rebuild that changes them fails
# that check until the lock is updated).
. "$(dirname "$0")/lib.sh"
base_tag=${SENDER_BASE_IMAGE##*:}
base_digest=$(awk -v t="$base_tag" '!/^#/ && $1=="docker.io/library/python" && $2==t {print $3}' "$TRACKB/digests.lock")
[ -n "$base_digest" ] || { echo "no digest for $SENDER_BASE_IMAGE in digests.lock" >&2; exit 1; }
log "test image $SENDER_IMAGE (base $SENDER_BASE_IMAGE@$base_digest)"
docker build -q -t "$SENDER_IMAGE" --build-arg BASE="$SENDER_BASE_IMAGE@$base_digest" \
  --build-arg PIP_PKGS="$SENDER_PIP" "$TRACKB/images/otlp-sender"
docker run --rm --entrypoint cat "$SENDER_IMAGE" /pip-freeze.txt > "$OUT/sender-pip-freeze.txt"
k3d image import -c "$CLUSTER" "$SENDER_IMAGE"
