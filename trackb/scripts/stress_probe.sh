#!/usr/bin/env bash
# G2-T1b probe: server-span durations of TARGET under the CPU hog (stress/hog.yaml), to set a
# stress capture's timeout before the capture (latency only).
#   stress_probe.sh TARGET_APP SPAN_SERVICE [SECONDS=150] -> out/stress-probe-<ts>-<target>/probe.json
. "$(dirname "$0")/lib.sh"
need_cluster
APP=$1; SVC=$2; SECS=${3:-150}
D="$OUT/stress-probe-$(date -u +%Y%m%dT%H%M%SZ)-$APP"; mkdir -p "$D"
sed -e "s|__NAME__|probe-hog|" -e "s|__TARGET__|$APP|" -e "s|__DURATION__|$((SECS + 30))s|" \
  "$TRACKB/stress/hog.yaml" > "$D/hog.yaml"
L0=$(collector_lines)
k apply -f "$D/hog.yaml" >/dev/null
T0=$(date +%s)
sleep "$SECS"
collector_copy "$D/all.jsonl"
k delete -f "$D/hog.yaml" --wait=true >/dev/null
"$PY" -m provrca_bench.trackb.stress_probe "$D/all.jsonl" "$L0" "$SVC" "$((T0 + 20))" > "$D/probe.json"
# keep the evidence (post-build review fix 2): the slice's sha256 and size, compressed slice kept
sha256sum "$D/all.jsonl" > "$D/all.jsonl.sha256"; gzip -f "$D/all.jsonl"
cat "$D/probe.json"
