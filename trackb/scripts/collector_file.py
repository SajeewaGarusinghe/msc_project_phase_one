"""Summarise the collector's OTLP/JSON file by resource identity (used by the smoke test).

usage: collector_file.py FILE   -> JSON on stdout
"""
import collections
import json
import sys


def resources(path):
    """Yield (resource attribute dict, list of spans) for every ResourceSpans in the file."""
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            for rs in json.loads(line).get("resourceSpans", []):
                attrs = {a["key"]: next(iter(a["value"].values()), None)
                         for a in rs.get("resource", {}).get("attributes", [])}
                spans = [s for ss in rs.get("scopeSpans", []) for s in ss.get("spans", [])]
                yield attrs, spans


def summary(path):
    rows = collections.Counter()
    for attrs, spans in resources(path):
        key = (attrs.get("service.name"), attrs.get("provrca.claimed_service"),
               attrs.get("provrca.sender"), attrs.get("k8s.deployment.name"),
               attrs.get("k8s.namespace.name"))
        rows[key] += len(spans)
    return [{"service.name": k[0], "provrca.claimed_service": k[1], "provrca.sender": k[2],
             "k8s.deployment.name": k[3], "k8s.namespace.name": k[4], "spans": n}
            for k, n in sorted(rows.items(), key=lambda kv: str(kv[0]))]


if __name__ == "__main__":
    print(json.dumps(summary(sys.argv[1])))
