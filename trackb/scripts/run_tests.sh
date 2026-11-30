#!/usr/bin/env bash
# Run every live test (increments 1-4) on the running cluster; save each JSON under out/tests-<ts>/.
# (G1-T5 is separate: it needs the platform torn down, see README.)
# check_digests runs first: it is read-only (no pod is created) and compares the running images with
# digests.lock (post-build review fix 8).
. "$(dirname "$0")/lib.sh"
need_cluster
D="$OUT/tests-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$D"
rc=0
for t in check_digests g1_t3_policy g1_t3b_monitoring strip_check strip_check_negative_control smoke_attribution \
         g1_t1_spoof g1_t2_writer g1_ns_binding capeff_audit; do
  log "$t"
  if "$TRACKB/scripts/$t.sh" > "$D/$t.json"; then s=pass; else s=fail; rc=1; fi
  echo "$t: $s" | tee -a "$D/summary.txt"
done
# G1-T2 control (fix 2): documents the T2 residual, so its success is reported as such, not as a pass.
log "g1_t2_writer CONTROL=own"
if CONTROL=own "$TRACKB/scripts/g1_t2_writer.sh" > "$D/g1_t2_control_own.json"; then s=residual_reproduced; else s=fail; rc=1; fi
echo "g1_t2_control_own: $s" | tee -a "$D/summary.txt"
echo "results in $D"
exit $rc
