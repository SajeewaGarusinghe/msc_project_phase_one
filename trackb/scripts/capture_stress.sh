#!/usr/bin/env bash
# G2-T1b legitimate-stress capture (increment 5; decisions log "G2 counter-example hunt" item 1).
# No fault label: each is a 12 + 12 min capture like the clean baseline (run_capture), with the
# stress applied over the post window only, then exported as trackb-ob/stress_<kind>/1/.
#   capture_stress.sh KIND     KIND in proxy_timeout | client_cancel | retries | retries_pertry | restart
# Parameters come from the environment and are written to stress-plan.json *before* the window
# opens (probe thresholds fixed before the capture):
#   proxy_timeout   T_FE, T_CO   route timeouts (Istio duration, e.g. 0.045s) on currencyservice
#                                for callers frontend / checkoutservice, with the CPU hog on it
#   client_cancel   P50_JSON     per-endpoint baseline p50 (s) for locustfile_timeout.py
#   retries         PCT          % of requests answered 14 by productcatalogservice's own sidecar
#   retries_pertry  PTT          per-try timeout on productcatalogservice, with the CPU hog on it
#   restart         N_RESTARTS   productcatalogservice restarts, one per 60 s, alternating
#                                `rollout restart` and `delete pod`; logs followed live
# Every action is timestamped in stress-actions.jsonl; stress.json = plan + actions + window.
. "$(dirname "$0")/lib.sh"
. "$(dirname "$0")/lib_capture.sh"
need_cluster
KIND=$1
STRESS_KIND=$KIND
WINDOW_NOTE="G2-T1b legitimate stress '$KIND': no fault label, never part of the test set; inject_time = start of the stressed (post) window; see stress.json"
S="$TRACKB/stress"
PC=productcatalogservice

fill() { sed -e "s|__NAME__|$2|g" -e "s|__TARGET__|$3|g" -e "s|__DURATION__|${4:-0s}|g" \
             -e "s|__T_FE__|${T_FE:-}|g" -e "s|__T_CO__|${T_CO:-}|g" -e "s|__PCT__|${PCT:-}|g" \
             -e "s|__PTT__|${PTT:-}|g" "$S/$1"; }
apply_note() {   # FILE ACTION: apply a filled manifest, keep it, note it
  cp "$1" "$RAW/applied-$(basename "$1")"
  k apply -f "$1" >/dev/null
  stress_note "$2" "$(python3 -c 'import json,sys; print(json.dumps({"manifest": sys.argv[1]}))' "applied-$(basename "$1")")"
}
delete_note() { k delete -f "$1" --ignore-not-found --wait=true >/dev/null || true; stress_note "$2"; }
until_end() { local s=$((END - $(date +%s))); [ "$s" -gt 0 ] && sleep "$s"; return 0; }

plan() {   # JSON object of this capture's parameters and design, written before the window
  python3 - "$RAW/stress-plan.json" "$KIND" "$@" <<'PY'
import json, sys
out, kind, *kv = sys.argv[1:]
d = {"kind": kind, "fault_label": None, "test_set": False}
for x in kv:
    k, _, v = x.partition("=")
    try: d[k] = json.loads(v)
    except ValueError: d[k] = v
json.dump(d, open(out, "w"), indent=1)
PY
  stress_note plan_written
}

finish() {   # stress.json = plan + window + actions
  python3 - "$RAW" <<'PY'
import json, sys, pathlib
raw = pathlib.Path(sys.argv[1])
acts = [json.loads(x) for x in open(raw / "stress-actions.jsonl")] if (raw / "stress-actions.jsonl").exists() else []
d = {"plan": json.loads((raw / "stress-plan.json").read_text()),
     "window": json.loads((raw / "window.json").read_text()), "actions": acts}
(raw / "stress.json").write_text(json.dumps(d, indent=1))
PY
  for t in virtualservice envoyfilter stresschaos networkchaos; do
    [ -z "$(k -n ob get "$t" -o name 2>/dev/null)" ] || { echo "leftover $t in ob" >&2; k -n ob get "$t"; }
  done
  # decision 3 / build review 6: whenever fault artefacts exist, the fault process must have run
  if has_fault_artefacts && ! faults_all_ran; then
    echo "stress capture $RAW: a fault process did not run; do not export it" >&2; exit 1
  fi
}

case "$KIND" in
proxy_timeout)
  : "${T_FE:?}" "${T_CO:?}"
  stress_setup() { plan target=currencyservice "t_frontend=\"$T_FE\"" "t_checkout=\"$T_CO\"" \
      'hog="StressChaos cpu workers=2 load=100 in currencyservice/server (stress/hog.yaml)"' \
      'routes="frontend->currency Convert, GetSupportedCurrencies; checkout->currency Convert"' \
      'design="VirtualService timeout on currencyservice per caller (stress/vs-proxy-timeout.yaml) + CPU hog in the callee, post window only; timeouts from a latency-only probe of server-span durations under the hog: frontend ~p75, checkout ~p50"'; }
  stress_inject() {
    fill hog.yaml stress-hog currencyservice "$((POST + 30))s" > "$RAW/hog.yaml"
    fill vs-proxy-timeout.yaml x currencyservice > "$RAW/vs.yaml"
    local issued; issued=$(date +%s.%N)
    apply_note "$RAW/hog.yaml" hog_applied
    apply_note "$RAW/vs.yaml" virtualservice_timeout_applied
    # after the VirtualService, so its timing matches the recorded G2 captures (build review)
    chaos_process_check stresschaos stress-hog "$issued" || echo "the CPU hog did not start (decision 3)" >&2
    until_end
    delete_note "$RAW/vs.yaml" virtualservice_timeout_deleted
    delete_note "$RAW/hog.yaml" hog_deleted
  }
  stress_teardown() { finish; } ;;
client_cancel)
  : "${P50_JSON:?}"
  stress_setup() {
    PLANNED_START=$(( $(date +%s) + 180 ))
    local inj=$((PLANNED_START + PRE)) until=$((PLANNED_START + PRE + POST))
    plan target=frontend "p50_s=$P50_JSON" "inject_at=$inj" "timeout_until=$until" timeout_seed=20261129 \
      'design="loadgenerator runs stress/locustfile_timeout.py (upstream locustfile + a requests timeout per request, uniform [0.5,2] x the endpoint baseline p50, active from inject_at to timeout_until); a timed-out request closes its connection, the frontend request context is cancelled"' \
      'routes="every frontend outbound route (frontend->checkout PlaceOrder, ->currency, ->productcatalog, ->recommendation)"'
    k -n ob create configmap locustfile-timeout --from-file=locustfile.py="$S/locustfile_timeout.py" \
      --dry-run=client -o yaml | k apply -f - >/dev/null
    k -n ob patch deploy loadgenerator --type=json -p "$(python3 - "$inj" "$until" "$P50_JSON" <<'PY'
import json, sys
inj, until, p50 = sys.argv[1:]
c = "/spec/template/spec/containers/0"
print(json.dumps([
  {"op": "add", "path": "/spec/template/spec/volumes", "value": [{"name": "locustfile", "configMap": {"name": "locustfile-timeout"}}]},
  {"op": "add", "path": c + "/volumeMounts", "value": [{"name": "locustfile", "mountPath": "/loadgen/locustfile.py", "subPath": "locustfile.py", "readOnly": True}]},
  {"op": "add", "path": c + "/env/-", "value": {"name": "INJECT_AT", "value": inj}},
  {"op": "add", "path": c + "/env/-", "value": {"name": "TIMEOUT_UNTIL", "value": until}},
  {"op": "add", "path": c + "/env/-", "value": {"name": "TIMEOUT_P50_JSON", "value": p50}},
  {"op": "add", "path": c + "/env/-", "value": {"name": "TIMEOUT_SEED", "value": "20261129"}}]))
PY
)" >/dev/null
    k -n ob rollout status deploy/loadgenerator --timeout=300s >/dev/null
    stress_note loadgenerator_switched_to_locustfile_timeout "{\"inject_at\": $inj, \"timeout_until\": $until}"
  }
  stress_inject() { stress_note timeouts_active_from_inject_at; until_end; stress_note timeouts_inactive_from_timeout_until; }
  stress_teardown() {
    k -n ob rollout undo deploy/loadgenerator >/dev/null
    k -n ob rollout status deploy/loadgenerator --timeout=300s >/dev/null
    k -n ob delete configmap locustfile-timeout --ignore-not-found >/dev/null
    k -n ob get deploy loadgenerator -o json | grep -q INJECT_AT && { echo "loadgenerator not restored" >&2; exit 1; }
    stress_note loadgenerator_restored_upstream_locustfile
    finish
  } ;;
retries)
  : "${PCT:?}"
  stress_setup() { plan target=$PC "abort_pct=$PCT" abort_grpc_status=14 \
      'design="EnvoyFilter on productcatalogservice SIDECAR_INBOUND: HTTP fault filter answers PCT% of requests with gRPC 14; the callers sidecars retry under Istio default retryOn (unavailable), 2 retries (stress/envoyfilter-unavailable.yaml)"' \
      'routes="frontend->productcatalog GetProduct, ListProducts; checkout->productcatalog GetProduct; recommendation->productcatalog ListProducts"' \
      'limit="an aborted attempt never reaches the application (no server span for it)"'; }
  stress_inject() {
    fill envoyfilter-unavailable.yaml x $PC > "$RAW/envoyfilter.yaml"
    apply_note "$RAW/envoyfilter.yaml" envoyfilter_unavailable_applied
    until_end
    delete_note "$RAW/envoyfilter.yaml" envoyfilter_unavailable_deleted
  }
  stress_teardown() { finish; } ;;
retries_pertry)
  : "${PTT:?}"
  stress_setup() { plan target=$PC "per_try_timeout=\"$PTT\"" attempts=2 \
      'retry_on="connect-failure,refused-stream,unavailable,cancelled,retriable-status-codes,gateway-error"' \
      'hog="StressChaos cpu workers=2 load=100 in productcatalogservice/server (stress/hog.yaml)"' \
      'design="VirtualService retries with a per-try timeout near p75 of the server-span duration under the hog (stress/vs-retries-pertry.yaml) + the hog, post window only; attempt 1 runs in the application, the retry runs it again"' \
      'routes="frontend->productcatalog GetProduct, ListProducts; checkout->productcatalog GetProduct; recommendation->productcatalog ListProducts"'; }
  stress_inject() {
    fill hog.yaml stress-hog $PC "$((POST + 30))s" > "$RAW/hog.yaml"
    fill vs-retries-pertry.yaml x $PC > "$RAW/vs.yaml"
    local issued; issued=$(date +%s.%N)
    apply_note "$RAW/hog.yaml" hog_applied
    apply_note "$RAW/vs.yaml" virtualservice_retries_applied
    # after the VirtualService, so its timing matches the recorded G2 captures (build review)
    chaos_process_check stresschaos stress-hog "$issued" || echo "the CPU hog did not start (decision 3)" >&2
    until_end
    delete_note "$RAW/vs.yaml" virtualservice_retries_deleted
    delete_note "$RAW/hog.yaml" hog_deleted
  }
  stress_teardown() { finish; } ;;
restart)
  N_RESTARTS=${N_RESTARTS:-10}
  FOLLOW_LOGS=1
  stress_setup() { plan target=$PC "n_restarts=$N_RESTARTS" spacing_s=60 first_at_inject_plus_s=30 \
      'design="productcatalogservice restarted under load during the post window: even-numbered events kubectl rollout restart (surge pod first), odd-numbered kubectl delete pod (old pod terminated at once); every container log followed live so a deleted pod keeps its streams"' \
      'routes="frontend->productcatalog GetProduct, ListProducts; checkout->productcatalog GetProduct; recommendation->productcatalog ListProducts"'; }
  stress_inject() {
    local i at old
    for i in $(seq 0 $((N_RESTARTS - 1))); do
      at=$((INJECT + 30 + 60 * i)); [ "$at" -lt "$END" ] || break
      sleep $((at - $(date +%s) > 0 ? at - $(date +%s) : 0))
      old=$(k -n ob get pod -l app=$PC -o jsonpath='{.items[*].metadata.name}')
      if [ $((i % 2)) -eq 0 ]; then
        k -n ob rollout restart deploy/$PC >/dev/null
        stress_note rollout_restart "{\"event\": $i, \"pods_before\": \"$old\"}"
      else
        k -n ob delete pod -l app=$PC --wait=false >/dev/null
        stress_note delete_pod "{\"event\": $i, \"pods_before\": \"$old\"}"
      fi
      # wait for a Ready pod that did not exist before the event (rollout status can return early
      # after a bare pod delete)
      for _ in $(seq 60); do
        k -n ob get pod -l app=$PC -o json | python3 -c '
import json,sys
old = set(sys.argv[1].split())
ok = [p for p in json.load(sys.stdin)["items"] if p["metadata"]["name"] not in old
      and not p["metadata"].get("deletionTimestamp")
      and any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))]
sys.exit(0 if ok else 1)' "$old" && break
        sleep 2
      done
      stress_note ready "{\"event\": $i, \"pods_after\": \"$(k -n ob get pod -l app=$PC --field-selector=status.phase=Running -o jsonpath='{.items[*].metadata.name}')\"}"
    done
  }
  stress_teardown() { finish; } ;;
*) echo "unknown kind $KIND" >&2; exit 2 ;;
esac
run_capture
