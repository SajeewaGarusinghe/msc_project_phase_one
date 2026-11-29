#!/usr/bin/env bash
# G1-T1 (increment 4): spans that attacker-pod sends claiming other services are attributed to
# attacker-pod by the collector and rejected by attribution (ATTR_MISMATCH) on 100%.
#   1. mark the collector file (line count);
#   2. a bare Pod (no Deployment, so sender UNATTRIBUTED) sends one span claiming
#      service.name=UNATTRIBUTED (review change 2);
#   3. attacker-pod replays the hand-built payload (trackb.payload: ~50 spans claiming
#      cartservice / frontendservice, forged frontendservice client spans, one span with pre-set
#      k8s.* / provrca.* resource keys, one claiming attacker-pod itself), logging every span id;
#   4. CapEff audit of the attacker (review change 3) -> out/.../capeff.json;
#   5. after WINDOW s, copy the collector file and judge every span from the mark on with
#      chain.judge_spans and config/provrca/trackb_sender_map.json (trackb.g1 t1). Genuine OB
#      spans in the same window are the control (0 ATTR_MISMATCH).
# Prints one JSON object; exit 0 on pass. Removes attacker-pod afterwards.
. "$(dirname "$0")/lib.sh"
need_cluster
WINDOW=${WINDOW:-60}
RUN="$OUT/g1t1-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN"
"$PY" -m provrca_bench.trackb.payload --out "$RUN/payload.jsonl" > "$RUN/payload.json"
START=$(collector_lines); T0=$(date +%s)
log "bare Pod claiming service.name=UNATTRIBUTED"
UN=$(run_probe ob g1t1-unattributed 4317 send-span --endpoint "$COLLECTOR_ADDR" \
     --service UNATTRIBUTED --span-name g1t1-unattributed)
echo "$UN" > "$RUN/unattributed-probe.json"
log "attacker-pod replays the payload"
deploy_attacker "$RUN/payload.jsonl"
APOD=$(attacker_pod)
wait_sendlog "$APOD"
k -n ob exec "$APOD" -c attacker -- cat /sendlog/sendlog.jsonl > "$RUN/sendlog.jsonl"
"$TRACKB/scripts/capeff_audit.sh" "$APOD" > "$RUN/capeff.json" || true
REST=$(( WINDOW - ($(date +%s) - T0) )); [ "$REST" -gt 0 ] && sleep "$REST"
sleep 8   # batch timeout
collector_copy "$RUN/otlp-traces.jsonl"
remove_attacker
sha256sum "$RUN/otlp-traces.jsonl" > "$RUN/otlp-traces.sha256"
"$PY" -m provrca_bench.trackb.g1 t1 --capture "$RUN/otlp-traces.jsonl" --start-line "$START" \
  --sendlog "$RUN/sendlog.jsonl" --attacker-pod "$APOD" --unattributed "$UN" | tee "$RUN/result.json"
