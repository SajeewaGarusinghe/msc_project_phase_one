#!/usr/bin/env bash
# Create the k3d cluster from k3d/cluster.yaml. Called by terraform (terraform_data.cluster).
. "$(dirname "$0")/lib.sh"
grep -q "image: $K3S_IMAGE" "$TRACKB/k3d/cluster.yaml" \
  || { echo "k3d/cluster.yaml image does not match K3S_IMAGE=$K3S_IMAGE" >&2; exit 1; }
if k3d cluster list -o json | python3 -c "import json,sys; sys.exit(0 if any(c['name']=='$CLUSTER' for c in json.load(sys.stdin)) else 1)"; then
  echo "cluster $CLUSTER already exists"
else
  k3d cluster create --config "$TRACKB/k3d/cluster.yaml"
fi
k wait --for=condition=Ready nodes --all --timeout=300s
k get nodes -o wide
