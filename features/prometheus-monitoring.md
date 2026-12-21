# Prometheus Monitoring

## What it is

Prometheus is deployed as part of the RIG cluster infrastructure to collect and query metrics from applications and cluster components. It provides:

- Automatic pod discovery via Kubernetes service discovery (sandbox) or static targets (ODCN)
- CPU, memory, and request metrics per component
- Operations Manager internal state tracking (memory, caches, connections, background tasks)
- Optional deep Python memory profiling via tracemalloc
- Integration with the Operations Manager dashboard for visualizing project metrics

## Getting Prometheus Running

### Prerequisites

- A running RIG cluster (sandboxed-local or ODCN production)
- `kubectl` access to the cluster
- For ODCN: access to the secure LAN (`147.181.0.0/16`)

### Deployment per Environment

#### Sandboxed-local

Prometheus is included in the sandboxed-local cluster bootstrap. Deploy infrastructure:

```bash
task deploy-infrastructure CLUSTER=sandboxed-local
```

Access the UI at `https://prometheus.sandbox.rijksapp.dev`.

#### ODCN Production

Prometheus is enabled in the ODCN cluster kustomization (`infrastructure/bootstrap/clusters/odcn/kustomization.yaml`). It uses Kubernetes service discovery via **Capsule Proxy** for dynamic pod discovery across tenant namespaces - no hardcoded namespace lists needed. See [Capsule Proxy Prometheus Discovery](capsule-proxy-prometheus-discovery.md) for details.

To deploy, apply the infrastructure manifests. The Prometheus UI is available at:

```
https://prometheus.rig.prd1.gn2.quattro.rijksapps.nl
```

Access is restricted to the ODCN secure LAN (`147.181.0.0/16`) via HAProxy IP whitelisting.

### Verifying Prometheus is Running

```bash
# Check the Prometheus pod is running
kubectl get pods -n <namespace> -l app=prometheus

# Check targets are being scraped (from inside the cluster)
kubectl exec -n <namespace> deployment/prometheus -- \
  wget -qO- http://localhost:9090/api/v1/targets | python3 -m json.tool

# Or via the UI: navigate to Status > Targets
```

### Enabling Operations Manager Metrics

The Operations Manager deployment already has Prometheus scrape annotations in the base:

```yaml
annotations:
  prometheus.io/scrape: "true"
  prometheus.io/port: "8000"
  prometheus.io/path: "/metrics"
```

After deploying the Operations Manager, verify metrics are accessible:

```bash
# Port-forward to the Operations Manager
kubectl port-forward -n <namespace> deployment/operations-manager 8000:8000

# Fetch metrics
curl http://localhost:8000/metrics
```

### Enabling tracemalloc (Deep Memory Profiling)

Set the `ENABLE_TRACEMALLOC` environment variable to `true` in the Operations Manager deployment. This adds ~10-30% memory overhead but provides per-file Python allocation tracking.

In the operations-manager env secrets or config:
```
ENABLE_TRACEMALLOC=true
```

## PromQL Queries for Memory Analysis

### Process Memory (start here)

These use the built-in `process_*` metrics from `prometheus_client` - available out of the box.

| Query | What it shows |
|-------|---------------|
| `process_resident_memory_bytes{job="operations-manager"}` | Physical memory (RSS) - **the primary metric to watch** |
| `process_virtual_memory_bytes{job="operations-manager"}` | Virtual memory (includes mapped but unused pages) |
| `rate(process_cpu_seconds_total{job="operations-manager"}[5m])` | CPU usage rate |
| `process_open_fds{job="operations-manager"}` | Open file descriptors (leak indicator) |

#### Memory trend over time

```promql
# RSS memory over the last hour
process_resident_memory_bytes{job="operations-manager"}[1h]

# Rate of memory growth per minute (positive = growing, potential leak)
deriv(process_resident_memory_bytes{job="operations-manager"}[30m])

# Memory in human-readable MB
process_resident_memory_bytes{job="operations-manager"} / 1024 / 1024
```

### OPI Internal State Metrics

These custom metrics help identify which internal component is consuming memory.

| Query | What it shows |
|-------|---------------|
| `opi_projects_cached` | Number of projects held in the in-memory cache |
| `opi_websocket_connections_global` | Active WebSocket connections |
| `opi_websocket_connections_users` | Distinct users with WebSocket connections |
| `opi_rate_limiter_tracked_clients` | Clients tracked by the rate limiter |
| `opi_rate_limit_refusals_total{area="api\|portal"}` | Requests the coarse limit refused with a 429, per part of the app |
| `opi_mail_delivery_failures_total{owner="deployment\|platform\|unmatched"}` | Refused recipients per owner (deployment, platform, or unmatched labels) |
| `opi_gc_objects{generation="0"}` | Python GC gen-0 objects (short-lived) |
| `opi_gc_objects{generation="1"}` | Python GC gen-1 objects (survived one collection) |
| `opi_gc_objects{generation="2"}` | Python GC gen-2 objects (long-lived, potential leaks) |
| `opi_container_memory_bytes` | Total container memory from cgroup (Python + subprocesses) |
| `opi_child_process_count` | Number of active child processes |
| `opi_child_process_rss_bytes` | RSS per active child process (labeled by pid and comm) |

#### Database connection pools

```promql
# Active connections per pool
opi_database_pool_active_connections

# Pool size per pool
opi_database_pool_size

# Connection utilization ratio
opi_database_pool_active_connections / opi_database_pool_size
```

### tracemalloc Queries (when ENABLE_TRACEMALLOC=true)

These show exactly which Python files are allocating the most memory.

```promql
# Top memory allocators by file (sorted by size in the UI table view)
sort_desc(opi_tracemalloc_alloc_bytes)

# Total tracked Python allocations
sum(opi_tracemalloc_alloc_bytes)

# Allocations from OPI code only (filter out stdlib/third-party)
opi_tracemalloc_alloc_bytes{file=~"opi/.*"}

# Growth of a specific file's allocations over time
opi_tracemalloc_alloc_bytes{file="opi/services/project_service.py"}[1h]
```

### Container Memory and Subprocess Tracking

The Operations Manager spawns subprocesses (git, kubectl, sops, age, psql, kopia, mc) that
consume memory outside the Python process. The built-in `process_resident_memory_bytes` only
tracks the Python process RSS - but Kubernetes counts **all** memory in the container's cgroup
when deciding to OOM kill.

These metrics bridge that gap:

| Query | What it shows |
|-------|---------------|
| `opi_container_memory_bytes{job="operations-manager"}` | Total container memory from cgroup (Python + all subprocesses) - **this is what Kubernetes measures for OOM** |
| `opi_child_process_rss_bytes{job="operations-manager"}` | RSS of each active child process (labeled by pid and comm) |
| `opi_child_process_count{job="operations-manager"}` | Number of active child processes at scrape time |

#### Key queries for OOM investigation

```promql
# Total container memory in MB (what Kubernetes sees)
opi_container_memory_bytes{job="operations-manager"} / 1024 / 1024

# How close to OOM kill threshold (2Gi limit for ODCN production)
opi_container_memory_bytes{job="operations-manager"} / 2147483648

# Subprocess memory overhead (container total minus Python RSS)
(opi_container_memory_bytes{job="operations-manager"} - process_resident_memory_bytes{job="operations-manager"}) / 1024 / 1024

# Active child processes and their memory (check during heavy operations)
opi_child_process_rss_bytes{job="operations-manager"}

# Child process count over time (spikes = concurrent subprocess activity)
opi_child_process_count{job="operations-manager"}
```

**Note:** The child process scan runs at each Prometheus scrape (every 30s). Short-lived
subprocesses (< 30s) may not be captured individually, but their memory impact is always
reflected in `opi_container_memory_bytes`. The cgroup metric handles cgroups v2 and v1.

#### Known memory-heavy subprocesses

| Connector | Command | Risk |
|-----------|---------|------|
| `postgres.py` | pg_dump/psql (schema clone) | High - database dumps can be large |
| `git.py` | git clone/push | High - depends on repo size |
| `kopia.py` | kopia backup/restore | High - backup data in memory |
| `kubectl.py` | kubectl apply (large manifests) | Moderate |
| `sops.py` / `age.py` | sops encrypt/decrypt, age encrypt (age decrypt runs in-process) | Low |
| `minio_mc.py` | mc commands | Low-moderate |

### Diagnosing an OOM Kill

When the Operations Manager gets OOMKilled, use these queries to understand what happened leading up to the kill:

```promql
# 1. Was container memory approaching the limit? (start here)
opi_container_memory_bytes{job="operations-manager"} / 1024 / 1024

# 2. Was it the Python process or subprocesses?
process_resident_memory_bytes{job="operations-manager"} / 1024 / 1024

# 3. Subprocess overhead (if this is large, subprocesses caused the OOM)
(opi_container_memory_bytes{job="operations-manager"} - process_resident_memory_bytes{job="operations-manager"}) / 1024 / 1024

# 4. Were there many concurrent child processes?
opi_child_process_count{job="operations-manager"}

# 5. What internal structures were growing?
opi_projects_cached
opi_websocket_connections_global

# 6. Were GC gen-2 objects accumulating? (objects that survive collection = potential leak)
opi_gc_objects{generation="2"}

# 7. Were database connections piling up?
opi_database_pool_active_connections

# 8. If tracemalloc was enabled, which files were the biggest allocators?
topk(10, opi_tracemalloc_alloc_bytes)
```

### Container-Level Metrics (sandbox only)

These come from cAdvisor and are available when Kubernetes service discovery is active (not on ODCN static config).

```promql
# Container memory usage
container_memory_usage_bytes{namespace="rig-system", container="operations-manager"}

# Container memory vs limit (how close to OOM)
container_memory_usage_bytes{container="operations-manager"}
  / container_spec_memory_limit_bytes{container="operations-manager"}

# Container CPU usage
rate(container_cpu_usage_seconds_total{container="operations-manager"}[5m])
```

## Architecture

```
infrastructure/bootstrap/infrastructure/prometheus/
├── controller/
│   ├── base/
│   │   ├── kustomization.yaml
│   │   ├── serviceaccount.yaml        # Prometheus' own read-only SA
│   │   ├── deployment.yaml            # Prometheus server (prom/prometheus:v2.55.1)
│   │   ├── service.yaml               # ClusterIP on port 9090
│   │   ├── configmap.yaml             # Full scrape config (k8s discovery + static)
│   │   ├── pvc.yaml                   # 10Gi storage, 7-day retention
│   │   ├── kube-state-metrics-deployment.yaml
│   │   └── kube-state-metrics-service.yaml
│   └── overlays/
│       ├── sandboxed-local/
│       │   ├── kustomization.yaml
│       │   └── ingress.yaml           # prometheus.sandbox.rijksapp.dev
│       └── odcn/
│           ├── kustomization.yaml     # namespace: rig-prd-operations
│           ├── ingress.yaml           # HAProxy IP-whitelisted
│           ├── configmap-patch.yaml   # Capsule Proxy kubernetes_sd_configs
│           ├── role.yaml              # RBAC for kubernetes_sd_configs
│           └── rolebinding.yaml
```

### ODCN vs Sandbox Differences

| Aspect | Sandbox | ODCN Production |
|--------|----------------|-----------------|
| Scrape method | Kubernetes service discovery | Kubernetes service discovery via Capsule Proxy |
| K8s API access | Yes (`prometheus` SA, nodes + pods read-only) | Yes, via Capsule Proxy (still `namespace-manager`, see below) |
| Namespace | `rig-system` | `rig-prd-operations` |
| kube-state-metrics | Active | Scaled to 0 replicas |
| cAdvisor metrics | Yes | No |
| Ingress | nginx ingress | HAProxy with IP whitelist |
| Scrape targets | ZAD pods with the scrape annotation (see below) | Idem, within the tenant namespaces |

### Which pods the kubernetes-pods job keeps

That job sends the platform scrape token (`prometheus-metrics-auth`) as `Authorization: Bearer`, so it must reach ZAD workloads only. Since RC-663 its first relabel rule keeps a target only when it is in the operations namespace, or in a namespace with the cluster's project prefix and labelled `component: application`, the label `manifests/deployment.yaml.jinja` puts on every deployment ZAD renders:

| Overlay | regex |
|---|---|
| `sandboxed-local` | `rig-system;.*\|rig-.+;application` |
| `odcn` | `rig-prd-operations;.*\|rig-prd-.+;application` |
| `odcn-staging` | `rig-staging-operations;.*\|rig-staging-.+;application` |

That keeps the Operations Manager, rig-db, rig-db-18, Keycloak, kube-state-metrics and every project pod with the metrics-scraper service, and nothing else. The platform jobs (`cloudnative-pg`, `minio`, `seaweedfs`, `keycloak-rig-metrics`) discover with `namespaces: {own_namespace: true}` for the same reason: a project deployment named `keycloak` carries the label `app: keycloak` the Keycloak job selects on.

`tests/test_prometheus_rig_metrics_token.py` renders every overlay and evaluates these rules, so a new overlay without the filter fails the suite.

### No lifecycle endpoint

`--web.enable-lifecycle` is off (RC-409): with it, anything that reaches port 9090 can
`POST /-/reload` or `/-/quit`, and Prometheus has no authentication of its own. Nothing in
this repo called `/-/reload`.

A changed `prometheus-config` ConfigMap therefore needs a new pod to take effect, and the sync already produces one: the CMP `kustomize-sops-platform` stamps a `checksum/config` annotation over all ConfigMaps and Secrets onto every Deployment it renders (`bootstrap/rig-system/kustomize/configmap-sops-plugin.yaml`), so ArgoCD replaces the pod itself. Measured on the sandbox at RC-663: a config change synced at 21:36 gave a Prometheus pod created at 21:36:04 carrying the new checksum, without a hand rollout. `kubectl -n <ns> rollout restart deployment/prometheus` stays the way to force one.

## Operations Manager Metrics Endpoint

The `/metrics` endpoint is implemented in `opi/api/prometheus_router.py` and exposes metrics in Prometheus text format. The custom collectors in `opi/core/metrics.py` gather internal state at each scrape request (no background polling).

### Adding New Metrics

A metric about state that `opi/core` owns itself (memory, the event loop, the database pools) goes in `OPICollector.collect()`. A metric about state a higher layer owns lives with that state: the module writes a producer and registers it, so `core` never reads upward.

```python
# In the module that owns the state:
from prometheus_client.core import GaugeMetricFamily, Metric

from opi.core.metrics import register_metric_source


def my_metrics() -> list[Metric]:
    my_gauge = GaugeMetricFamily(
        "opi_my_new_metric",
        "Description of what this measures",
    )
    my_gauge.add_metric([], len(_some_state))
    return [my_gauge]


register_metric_source(my_metrics)
```

A producer that raises is logged and skipped, so one broken metric never fails the scrape. The metric is available at `/metrics` on the next scrape, provided the module is imported; `opi/server.py` imports the one module that nothing else reaches before the scheduler starts.

## Dependencies

- `prometheus_client` Python library (in Operations Manager)
- the `prometheus` ServiceAccount with read access to nodes and pods (sandbox; its ClusterRole lives in `bootstrap/rig-system/kustomize/operations-manager/overlays/sandboxed-local/prometheus-cluster-role.yaml`, because the sandbox ArgoCD runs namespaced); on ODCN still `namespace-manager`, see `features/capsule-proxy-prometheus-discovery.md`
- Persistent volume for Prometheus data storage (7-day retention, 10Gi)
- nginx ingress controller (sandbox) or HAProxy (ODCN) for external access

## Troubleshooting

### Prometheus not scraping Operations Manager

1. Check pod annotations are present:
   ```bash
   kubectl get pod -n <namespace> -l app=operations-manager -o jsonpath='{.items[0].metadata.annotations}'
   ```

2. Verify the `/metrics` endpoint responds:
   ```bash
   kubectl exec -n <namespace> deployment/prometheus -- \
     wget -qO- http://operations-manager:8000/metrics | head -20
   ```

3. Check Prometheus targets page for errors:
   Navigate to the Prometheus UI > Status > Targets

### Metrics return empty values

- Custom metrics only populate when the relevant modules are imported and initialized
- If the Operations Manager just started, some metrics may be zero until the first project loads
- Check Operations Manager logs for `Registered OPI Prometheus metrics collector`

### tracemalloc metrics not appearing

- Verify `ENABLE_TRACEMALLOC=true` is set in the environment
- Check logs for `Tracemalloc started and collector registered`
- Note: tracemalloc metrics only appear if tracing is active; they won't show up with `ENABLE_TRACEMALLOC=false`

### ODCN Prometheus UI not accessible

- Verify you're on the secure LAN (`147.181.0.0/16`)
- Check the ingress is created: `kubectl get ingress -n rig-prd-operations prometheus`
- Check the route is active in OpenShift/HAProxy
