#!/usr/bin/env bash
# Run every live test (increments 1-4) on the running cluster; save each JSON under out/tests-<ts>/.
# (G1-T5 is separate: it needs the platform torn down, see README.)
. "$(dirname "$0")/lib.sh"
need_cluster
D="$OUT/tests-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$D"
rc=0
for t in g1_t3_policy g1_t3b_monitoring strip_check strip_check_negative_control smoke_attribution \
         g1_t1_spoof g1_t2_writer capeff_audit; do
  log "$t"
  if "$TRACKB/scripts/$t.sh" > "$D/$t.json"; then s=pass; else s=fail; rc=1; fi
  echo "$t: $s" | tee -a "$D/summary.txt"
done
echo "results in $D"
exit $rc
