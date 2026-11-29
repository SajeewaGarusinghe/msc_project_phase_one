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
q() { python3 -c "import json,sys; d=json.load(open(sys.argv[1])); v=d['by_caller_operation'].get(sys.argv[2]) or d['all']; print(f\"{max(float(v[sys.argv[3]]), 1.0)/1000:.3f}s\")" "$@"; }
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

P=$("$S/stress_probe.sh" currencyservice currencyservice 150 >/dev/null; ls -d "$OUT"/stress-probe-*-currencyservice | tail -1)/probe.json
T_FE=$(q "$P" "frontendservice -> hipstershop.CurrencyService/Convert" p75_ms) \
T_CO=$(q "$P" "checkoutservice -> hipstershop.CurrencyService/Convert" p50_ms) \
  run proxy_timeout

P50_JSON=$("$PY" -m provrca_bench.trackb.stress_probe --endpoints "$C/clean_baseline/2/istio-proxy-access.jsonl" \
           | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["p50_s"]))') \
  run client_cancel

PCT=30 run retries

P=$("$S/stress_probe.sh" productcatalogservice productcatalogservice 150 >/dev/null; ls -d "$OUT"/stress-probe-*-productcatalogservice | tail -1)/probe.json
PTT=$(q "$P" "__all__" p75_ms) run retries_pertry

N_RESTARTS=10 run restart
echo done
