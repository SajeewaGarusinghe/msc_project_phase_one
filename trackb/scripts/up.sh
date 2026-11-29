#!/usr/bin/env bash
# Bring the whole Track B platform up: terraform creates the cluster, then installs the platform.
. "$(dirname "$0")/lib.sh"
"$TRACKB/scripts/00-tools.sh"
terraform -chdir="$TRACKB/terraform" init -input=false >/dev/null
terraform -chdir="$TRACKB/terraform" apply -input=false -auto-approve "$@"
