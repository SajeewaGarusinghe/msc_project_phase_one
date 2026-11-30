#!/usr/bin/env bash
# Record the image digests actually running (complements the tags pinned in versions.lock).
. "$(dirname "$0")/lib.sh"
k get pods -A -o json | python3 -c '
import json, sys
seen = set()
for p in json.load(sys.stdin)["items"]:
    for s in p["status"].get("containerStatuses", []) + p["status"].get("initContainerStatuses", []):
        seen.add((s["image"], s.get("imageID", "")))
for img, iid in sorted(seen):
    print(f"{img}\t{iid}")
' > "$OUT/digests.txt"
echo "wrote $OUT/digests.txt ($(wc -l < "$OUT/digests.txt") images)"
