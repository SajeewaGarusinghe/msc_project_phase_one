#!/usr/bin/env bash
# Increment 3, stage 1: one clean capture (no fault, no attacker), load generator on.
#   PRE+POST seconds (default 720+720, as RE2-OB's 12 + 12 min) of traces (collector file, fresh
#   after a collector restart), then, before anything restarts, every container's log stream via
#   `kubectl logs --timestamps` (one file per pod/container; the service name comes from the
#   pod's owner, i.e. the kubelet's stream, never from the log body), and the pod list.
#   Metrics stay in Prometheus; stage 2 (export_case.sh) pulls them with rcaeval-convert.
# The body is lib_capture.sh:run_capture (increment 5 added stress hooks there; none here).
# Writes RAW=$OUT/capture-<ts>/ with window.json; prints its path.
. "$(dirname "$0")/lib.sh"
. "$(dirname "$0")/lib_capture.sh"
need_cluster
run_capture
