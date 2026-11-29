#!/usr/bin/env bash
# Tear the whole Track B platform down (k3d cluster delete via the destroy-time provisioner).
. "$(dirname "$0")/lib.sh"
terraform -chdir="$TRACKB/terraform" init -input=false >/dev/null
terraform -chdir="$TRACKB/terraform" destroy -input=false -auto-approve "$@"
