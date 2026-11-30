#!/usr/bin/env bash
# Increment 5: the six smoke checks on one root-cause service (checkoutservice), then one extra
# delay check on a leaf callee (productcatalogservice): a leaf's server latency is measured by its
# own sidecar (reporter=destination) before netem acts on eth0 egress, so delay may not show there.
. "$(dirname "$0")/lib.sh"
need_cluster
for f in cpu mem disk socket delay loss; do "$TRACKB/scripts/smoke_chaos.sh" "$f" checkoutservice; done
"$TRACKB/scripts/smoke_chaos.sh" delay productcatalogservice
