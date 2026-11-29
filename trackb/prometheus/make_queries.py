"""Generate queries-metrics.json and queries-simple.json for `rcaeval-convert metrics` (increment 3).

Targets RE2-OB's column grammar (`<service>_<family>`; family names, units and service sets
checked against cases/framebench-dev/re2-ob-0001/clean/{metrics,simple_metrics}.csv headers and
values). Every query names the service in a label `svc` ("label": "svc" in the file), built with
label_replace, because Online Boutique v0.9.0 names every app container `server`.

Choices (NOTES.md, increment 3, has the reasons):
* writers: cAdvisor series only from job kubernetes-nodes-cadvisor, Istio series only from job
  envoy-stats with reporter="destination" (the callee's own sidecar); pods are allow-listed by
  Online Boutique deployment name, so no other pod (attacker-pod, probes) can add a column;
* rate() windows 1m = 4 scrapes at 15 s (D5); CPU families x100 (RE2's values are percent of a
  core: frontend ~7.5 under a 200m limit); Istio latency and bytes quantiles / 1000 (D5);
* request and error columns: destination_service_name (gives frontend-external), plus the
  `frontend` column keyed by destination_workload (all requests the frontend's sidecar served);
  latency and bytes: destination_workload (RE2 has frontend but no frontend-external there);
* error = HTTP 5xx, HTTP 0 (reset) or a non-zero gRPC status, because Istio reports gRPC errors
  with HTTP 200: a 5xx-only query could never yield RE2's adservice/currencyservice columns.
* node-* (increment 5, node-exporter): RE2-OB's 13 node families, keyed by node name (RE2: the GKE
  node, here the k3d node), from job node-exporter only. RE2's values are rate() of every series,
  gauges included (node-memory-active-bytes has median ~3.6e3 on re2-ob-0001: a per-second change,
  not a byte count), and CPU is x100 (~395 on 4-CPU nodes: all modes summed). Reproduced as such.
  Devices are summed per node; the network families leave out `lo`.

  python trackb/prometheus/make_queries.py     # rewrites both JSON files next to this script
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
APPS = ["adservice", "cartservice", "checkoutservice", "currencyservice", "emailservice",
        "frontend", "paymentservice", "productcatalogservice", "recommendationservice",
        "shippingservice", "redis-cart"]
POD_APPS = f'pod=~"({"|".join(APPS)})-.+"'
POD_NET = f'pod=~"({"|".join(APPS + ["loadgenerator"])})-.+"'
CADV = 'job="kubernetes-nodes-cadvisor",namespace="ob"'
CTR = f'{CADV},{POD_APPS},container=~"server|redis"'          # app containers, not istio-proxy
NET = f'{CADV},{POD_NET},interface="eth0"'                     # pod-level network series
IST = 'job="envoy-stats",namespace="ob",reporter="destination",destination_workload_namespace="ob"'
W = "1m"
NODE = 'job="node-exporter"'
NODE_FAMILIES = {   # RE2 family -> node-exporter metric (rate() of each, summed per node)
    "node-cpu-seconds-total": "node_cpu_seconds_total",
    "node-memory-active-bytes": "node_memory_Active_bytes",
    "node-memory-inactive-bytes": "node_memory_Inactive_bytes",
    "node-disk-reads-completed-total": "node_disk_reads_completed_total",
    "node-disk-writes-completed-total": "node_disk_writes_completed_total",
    "node-disk-read-bytes-total": "node_disk_read_bytes_total",
    "node-disk-written-bytes-total": "node_disk_written_bytes_total",
    "node-network-receive-packets-total": "node_network_receive_packets_total",
    "node-network-transmit-packets-total": "node_network_transmit_packets_total",
    "node-network-receive-errs-total": "node_network_receive_errs_total",
    "node-network-transmit-errs-total": "node_network_transmit_errs_total",
    "node-network-receive-drop-total": "node_network_receive_drop_total",
    "node-network-transmit-drop-total": "node_network_transmit_drop_total",
}


def by_pod(expr):
    """svc = the deployment name from the pod name; redis-cart's column is `redis`, as in RE2."""
    inner = f'label_replace({expr}, "svc", "$1", "pod", "(.+)-[a-z0-9]+-[a-z0-9]+")'
    return f'label_replace({inner}, "svc", "redis", "svc", "redis-cart")'


def cadv_rate(metric, sel=CTR, scale=""):
    return {"query": f"sum by (svc) ({by_pod(f'rate({metric}{{{sel}}}[{W}])')}){scale}", "label": "svc"}


def cadv_gauge(metric, sel=CTR):
    return {"query": f"sum by (svc) ({by_pod(f'{metric}{{{sel}}}')})", "label": "svc"}


def _svc(expr, label):
    return f'label_replace({expr}, "svc", "$1", "{label}", "(.+)")'


def istio_count(extra=""):
    """per destination_service_name, plus `frontend` keyed by the workload the sidecar fronts."""
    if extra == "ERR":
        rates = (f'(rate(istio_requests_total{{{IST},response_code=~"0|5.."}}[{W}]) or '
                 f'rate(istio_requests_total{{{IST},grpc_response_status=~"[1-9][0-9]*"}}[{W}]))')
        rates_fe = (f'(rate(istio_requests_total{{{IST},destination_workload="frontend",response_code=~"0|5.."}}[{W}]) or '
                    f'rate(istio_requests_total{{{IST},destination_workload="frontend",grpc_response_status=~"[1-9][0-9]*"}}[{W}]))')
    else:
        rates = f"rate(istio_requests_total{{{IST}}}[{W}])"
        rates_fe = f'rate(istio_requests_total{{{IST},destination_workload="frontend"}}[{W}])'
    q = (f"sum by (svc) ({_svc(rates, 'destination_service_name')}) or "
         f"sum by (svc) ({_svc(rates_fe, 'destination_workload')})")
    return {"query": q, "label": "svc"}


def istio_quantile(q, hist):
    inner = _svc(f"rate({hist}{{{IST}}}[{W}])", "destination_workload")
    return {"query": f"histogram_quantile({q}, sum by (svc, le) ({inner})) / 1000", "label": "svc"}


def metrics_queries():
    m = {}
    for name in ("system", "usage", "user"):
        m[f"container-cpu-{name}-seconds-total"] = cadv_rate(f"container_cpu_{name}_seconds_total", scale=" * 100")
    m["container-spec-cpu-quota"] = cadv_gauge("container_spec_cpu_quota")
    for name in ("cache", "mapped_file", "max_usage_bytes", "rss", "swap", "usage_bytes",
                 "working_set_bytes"):
        m["container-memory-" + name.replace("_", "-")] = cadv_gauge(f"container_memory_{name}")
    m["container-memory-failures-total"] = cadv_rate("container_memory_failures_total")
    m["container-spec-memory-limit-bytes"] = cadv_gauge("container_spec_memory_limit_bytes")
    m["container-sockets"] = cadv_gauge("container_sockets")
    for name in ("reads_bytes_total", "reads_total", "writes_bytes_total", "writes_total"):
        m["container-fs-" + name.replace("_", "-")] = cadv_rate(f"container_fs_{name}")
    m["container-blkio-device-usage-total"] = cadv_rate("container_blkio_device_usage_total")
    for d in ("receive", "transmit"):
        for name in ("bytes_total", "errors_total", "packets_dropped_total", "packets_total"):
            m[f"container-network-{d}-" + name.replace("_", "-")] = cadv_rate(
                f"container_network_{d}_{name}", sel=NET)
    m["istio-request-total"] = istio_count()
    m["istio-error-total"] = istio_count("ERR")
    for q in (50, 90, 95, 99):
        m[f"istio-latency-{q}"] = istio_quantile(q / 100, "istio_request_duration_milliseconds_bucket")
    for q in (50, 90, 95, 99):
        m[f"istio-bytes-{q}"] = istio_quantile(q / 100, "istio_request_bytes_bucket")
    for fam, metric in NODE_FAMILIES.items():
        sel = NODE + (',device!="lo"' if metric.startswith("node_network") else "")
        scale = " * 100" if fam == "node-cpu-seconds-total" else ""
        m[fam] = {"query": f'sum by (svc) ({_svc(f"rate({metric}{{{sel}}}[{W}])", "node")}){scale}',
                  "label": "svc"}
    return m


def simple_queries(m):
    """Each simple family is exactly one metrics family (as B.10 measured on RE2-OB)."""
    return {"cpu": m["container-cpu-usage-seconds-total"],
            "mem": m["container-memory-working-set-bytes"],
            "diskio": m["container-blkio-device-usage-total"],
            "socket": m["container-sockets"],
            "workload": m["istio-request-total"],
            "error": m["istio-error-total"],
            "latency-50": m["istio-latency-50"],
            "latency-90": m["istio-latency-90"]}


SIMPLE_SOURCE = {"cpu": "container-cpu-usage-seconds-total", "mem": "container-memory-working-set-bytes",
                 "diskio": "container-blkio-device-usage-total", "socket": "container-sockets",
                 "workload": "istio-request-total", "error": "istio-error-total",
                 "latency-50": "istio-latency-50", "latency-90": "istio-latency-90"}

if __name__ == "__main__":
    m = metrics_queries()
    (HERE / "queries-metrics.json").write_text(json.dumps(m, indent=1) + "\n")
    (HERE / "queries-simple.json").write_text(json.dumps(simple_queries(m), indent=1) + "\n")
    print(f"wrote {len(m)} metrics queries and {len(simple_queries(m))} simple queries")
