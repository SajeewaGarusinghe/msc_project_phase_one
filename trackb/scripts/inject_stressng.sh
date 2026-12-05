#!/usr/bin/env bash
# Scripted stress-ng fault (decisions log 2026-11-29 "Disk and socket faults", decision 2): Chaos
# Mesh 2.8.8 drops StressChaos `stressngStressors`, so disk and socket faults run chaos-daemon's
# stress-ng in the target container's cgroup + pid/net namespaces with fail-closed start checks,
# liveness polling, a --timeout dead-man switch and verified cleanup (provrca_bench.trackb.inject_stressng).
#   inject_stressng.sh FAULT TARGET DURATION_S OUT_DIR [extra args, e.g. --workers 4]
#   FAULT in disk|socket|cpu; the stressor string comes from chaos/templates/FAULT.yaml.
# Takes the cluster lock, or, run by a lock holder (TRACKB_LOCK_HOLDER set: a capture or smoke
# check), `cluster_lock nested`, which must prove the holder (lib.sh). Starts its own Prometheus
# port-forward for the device and validity checks unless PROM_URL is set. Exit 0 valid,
# 1 not started/invalid, 2 cleanup not verified (python then held the lock until the dead-man time
# + 10 s and re-scanned). OUT_DIR/injector.json is the action log. Extra args: --start-at EPOCH,
# --workers N.
. "$(dirname "$0")/lib.sh"
need_cluster
if [ -n "${TRACKB_LOCK_HOLDER:-}" ]; then cluster_lock nested; else cluster_lock; fi
FAULT=$1; TARGET=$2; DUR=$3; DIR=$4; shift 4
mkdir -p "$DIR"
PF=""
if [ -z "${PROM_URL:-}" ]; then
  PORT=${PROM_PORT:-$((19100 + RANDOM % 800))}
  k -n monitoring port-forward svc/prometheus-server "$PORT:80" > /dev/null 2>&1 8>&- &
  PF=$!
  for _ in $(seq 30); do curl -sf "http://127.0.0.1:$PORT/-/ready" >/dev/null && break; sleep 1; done
  PROM_URL="http://127.0.0.1:$PORT"
fi
rc=0
# not exec'd: the port-forward must be stopped afterwards. Signals reach python through the
# trap below (bash forwards TERM/INT/HUP and waits), so its cleanup still runs.
"$PY" -m provrca_bench.trackb.inject_stressng --fault "$FAULT" --target "$TARGET" --duration "$DUR" \
  --out "$DIR" --context "$CTX" --prom-url "$PROM_URL" "$@" & PYPID=$!
trap 'kill -TERM $PYPID 2>/dev/null' INT TERM HUP
wait $PYPID || rc=$?
# a trapped signal interrupts the first wait; wait again for the python cleanup to finish
while kill -0 $PYPID 2>/dev/null; do wait $PYPID || rc=$?; done
[ -n "$PF" ] && { pkill -P "$PF" 2>/dev/null || true; kill "$PF" 2>/dev/null || true; }
exit $rc
