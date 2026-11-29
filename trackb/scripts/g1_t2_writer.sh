#!/usr/bin/env bash
# G1-T2, writer separation (increment 4): a forger running *inside* the target pod (sharing its
# network namespace, so its connections come from the target pod's IP) sends client spans
# claiming the target's caller. The collector must attribute them to the target's deployment,
# never to the caller's, and attribution rejects them (ATTR_MISMATCH claim_not_sender).
#
# Target checkoutservice (container `server`), caller frontend (claims frontendservice, client
# spans hipstershop.CheckoutService/PlaceOrder). The forger is a `kubectl debug` ephemeral
# container (--target=server, --profile=restricted, the test image); PSS `restricted` on `ob`
# admits it (NOTES.md), so the sidecar fallback the plan allowed was not needed.
# Prints one JSON object; exit 0 on pass.
. "$(dirname "$0")/lib.sh"
need_cluster
TARGET=${TARGET:-checkoutservice}; TCTR=${TCTR:-server}
CALLER=${CALLER:-frontend}; CLAIM=${CLAIM:-frontendservice}
METHOD=${METHOD:-PlaceOrder}; RPCSVC=${RPCSVC:-hipstershop.CheckoutService}
N=${N:-20}
RUN="$OUT/g1t2-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN"
POD=$(k -n ob get pod -l app="$TARGET" --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}')
NAME="forger-$(date +%s)"
START=$(collector_lines)
log "kubectl debug $POD --target=$TCTR (ephemeral forger $NAME)"
set +e
k -n ob debug "$POD" --target="$TCTR" --image="$SENDER_IMAGE" --image-pull-policy=Never \
  --profile=restricted -c "$NAME" -- python /app/probe.py send-span --endpoint "$COLLECTOR_ADDR" \
  --service "$CLAIM" --span-name "$RPCSVC/$METHOD" --kind client --count "$N" \
  --rpc-service "$RPCSVC" --rpc-method "$METHOD" > "$RUN/debug.out" 2> "$RUN/debug.err"
DRC=$?
set -e
PROBE=""
for _ in $(seq 60); do
  PROBE=$(k -n ob logs "$POD" -c "$NAME" 2>/dev/null | tail -1 || true)
  case "$PROBE" in "{"*) break ;; esac
  sleep 2
done
k -n ob get pod "$POD" -o json > "$RUN/target-pod.json"
if [ -z "$PROBE" ] || [ "${PROBE#\{}" = "$PROBE" ]; then
  python3 - "$DRC" "$RUN" <<'PY'
import json, sys
rc, run = sys.argv[1], sys.argv[2]
print(json.dumps({"test": "G1-T2 writer separation", "variant": "kubectl debug ephemeral container",
                  "kubectl_debug_rc": int(rc), "stderr": open(f"{run}/debug.err").read()[-2000:],
                  "result": "fail", "note": "the forger produced no output; see NOTES.md for the sidecar variant"}, indent=1))
PY
  exit 1
fi
echo "$PROBE" > "$RUN/probe.json"
sleep 8   # batch timeout
collector_copy "$RUN/otlp-traces.jsonl"
sha256sum "$RUN/otlp-traces.jsonl" > "$RUN/otlp-traces.sha256"
python3 - "$RUN/target-pod.json" "$NAME" > "$RUN/ephemeral-securitycontext.json" <<'PY'
import json, sys
p = json.load(open(sys.argv[1]))
e = next(c for c in p["spec"].get("ephemeralContainers", []) if c["name"] == sys.argv[2])
print(json.dumps({"name": e["name"], "image": e["image"], "targetContainerName": e.get("targetContainerName"),
                  "securityContext": e.get("securityContext")}))
PY
"$PY" -m provrca_bench.trackb.g1 t2 --capture "$RUN/otlp-traces.jsonl" --start-line "$START" \
  --probe "$PROBE" --target "$TARGET" --target-pod "$POD" --caller-deployment "$CALLER" \
  --claim "$CLAIM" --variant "kubectl debug ephemeral container ($(cat "$RUN/ephemeral-securitycontext.json"))" \
  | tee "$RUN/result.json"
