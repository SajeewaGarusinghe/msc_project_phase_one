#!/usr/bin/env bash
# Increment 5, after the smoke checks: re-capture the clean baseline, then the G2-T1b stress
# captures, each exported as a full case. Threshold rules are fixed here, before any probe runs
# (latency only; each value is written to the capture's stress-plan.json before its window):
#   proxy_timeout   T_FE = p75 of frontendservice -> CurrencyService/Convert server spans under the
#                   hog; T_CO = p50 of checkoutservice -> Convert (review: a frontend p50 would
#                   starve checkout's calls); floor 1 ms
#   client_cancel   P50_JSON = per-endpoint p50 of the frontend sidecar's inbound durations on
#                   clean_baseline/2
#   retries         PCT = 30
#   retries_pertry  PTT = p75 of all productcatalogservice server spans under the hog; floor 1 ms
#   restart         N_RESTARTS = 10
. "$(dirname "$0")/lib.sh"
need_cluster
S="$TRACKB/scripts"; C="$OUT/cases/trackb-ob"
# Threshold lookup (post-build review fix 2): the key must exist, in either method-name form
# (Node's currencyservice names server spans "grpc.hipstershop..."); a missing key is FATAL, never a
# silent fallback to all spans. "__all__" explicitly selects the all-spans quantile.
q() { python3 - "$@" <<'PY'
import json, sys
d = json.load(open(sys.argv[1])); key, col = sys.argv[2], sys.argv[3]
if key == "__all__":
    v = d["all"]
else:
    caller, _, op = key.partition(" -> ")
    cands = [key, f"{caller} -> grpc.{op}"]
    hit = [c for c in cands if c in d["by_caller_operation"]]
    if not hit:
        sys.exit(f"stress threshold key not found: {cands}; keys: {sorted(d['by_caller_operation'])}")
    v = d["by_caller_operation"][hit[0]]
    print(f"threshold key used: {hit[0]}", file=sys.stderr)
print(f"{max(float(v[col]), 1.0)/1000:.3f}s")
PY
}
done_() { [ -d "$C/stress_$1/1" ] && echo "$1 already exported; skipped"; }   # resume after a failure
run() {   # KIND: capture + export
  local raw; raw=$("$S/capture_stress.sh" "$1" | tail -1)
  "$S/export_case.sh" "$raw" "$C/stress_$1/1" > "$raw/export.log" 2>&1 || true
  echo "$1 $raw $(grep '"result"' "$raw/check_case.json" | tail -1)"
}

if [ ! -d "$C/clean_baseline/2" ]; then
  raw=$("$S/capture_clean.sh" | tail -1)
  "$S/export_case.sh" "$raw" "$C/clean_baseline/2" > "$raw/export.log" 2>&1 || true
  echo "clean_baseline/2 $raw $(grep '"result"' "$raw/check_case.json" | tail -1)"
fi

if ! done_ proxy_timeout; then
P=$("$S/stress_probe.sh" currencyservice currencyservice 150 >/dev/null; ls -d "$OUT"/stress-probe-*-currencyservice | tail -1)/probe.json
T_FE=$(q "$P" "frontendservice -> hipstershop.CurrencyService/Convert" p75_ms) || exit 1
T_CO=$(q "$P" "checkoutservice -> hipstershop.CurrencyService/Convert" p50_ms) || exit 1
T_FE=$T_FE T_CO=$T_CO run proxy_timeout
fi

done_ client_cancel || P50_JSON=$("$PY" -m provrca_bench.trackb.stress_probe --endpoints "$C/clean_baseline/2/istio-proxy-access.jsonl" \
           | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["p50_s"]))') \
  run client_cancel

done_ retries || PCT=30 run retries

if ! done_ retries_pertry; then
P=$("$S/stress_probe.sh" productcatalogservice productcatalogservice 150 >/dev/null; ls -d "$OUT"/stress-probe-*-productcatalogservice | tail -1)/probe.json
PTT=$(q "$P" "__all__" p75_ms) || exit 1
PTT=$PTT run retries_pertry
fi

done_ restart || N_RESTARTS=10 run restart
echo done
