# Multi-Cluster and Headless GPU Deployments

Production deployments outgrow a single Ray head when teams split load across
multiple Kubernetes/KubeRay clusters, attach standalone GPU servers alongside a
general-purpose cluster, or drain one Ray cluster during Ray, KubeRay, or node
maintenance without stopping application traffic.

`django-ray` supports two distinct multi-head patterns — **pull-based per-island
Ray Core workers** and **centralized Ray Job target pools** — with explicit
boundaries around Ray's Dashboard HTTP server (`:8265`), per-cluster credentials
and TLS trust, pre-submit failover, live draining, and multi-cluster
observability.

!!! warning "Do not put an external HTTP or TCP load balancer in front of multiple Ray heads"

    Ray Job lifecycles are stateful per head. Post-submission status polling
    (`get_job_info`), cancellation (`stop_job`), crash/orphan reconciliation,
    Django Admin deep links (`/#/jobs/<id>`), and live Ray State/Log API calls
    (`/api/v0/...`) must reach the exact Ray head that accepted a given attempt.
    External L4/L7 load balancing across multiple `:8265` endpoints causes
    `404` lookups, false `LOST` states, failed cancellations, and cross-cluster
    token/TLS mismatches. Use per-island `ray_core` workers or `django-ray`'s
    named target pools (`DJANGO_RAY["TARGETS"]` + `OPTIONS["RAY_TARGETS"]`)
    instead.

## Choose a Multi-Head Pattern

| Dimension | Pattern A: Pull-based per-island `ray_core` workers | Pattern B: Centralized `ray_job` target pools |
|---|---|---|
| **Worker placement** | One or more `django_ray_worker` processes per Ray cluster/host | Centralized `django_ray_worker --ray-job` managers routing across `TARGETS` |
| **Worker CLI** | `--cluster=ray://ray-head-svc:10001` per KubeRay cluster, or `--cluster=auto` on a standalone headless GPU host | `--ray-job` (with `OPTIONS={"RAY_TARGETS": [...], "RAY_JOB_ONLY": True}`) |
| **Ray Dashboard HTTP agent (`:8265`)** | **Optional** — `--include-dashboard=false` is supported | **Required internally** — Ray `/api/jobs/` and `/api/v0/` are served by the Dashboard HTTP agent |
| **Browser Dashboard ingress** | Optional (set global `RAY_DASHBOARD_URL` only if one shared UI exists, or leave unset) | Configured per target via `TARGETS[key]["DASHBOARD_URL"]` (`None` for headless targets) |
| **Inbound ports into GPU host** | **Zero for task execution** — workers make outbound PostgreSQL (and shared object storage) connections only (use a local Prometheus agent/remote-write to keep metrics outbound, or expose `--metrics-export-port=8080` privately for direct scraping) | Managers need reachable private HTTP(S) access to each head's `:8265` Jobs API |
| **Per-attempt failover & draining** | Natural pull failover across healthy islands sharing a queue (disconnected `ray_core` workers stop claiming queued rows); planned maintenance waits for active work to finish before stopping that island's workers (`SIGTERM` cancels still-running Ray Core tasks rather than requeuing them) | Automatic same-attempt pre-submit failover (`request_started == False`), circuit-breaker cooldown, and config-driven `STATE: "draining"` |
| **Workload lifetime** | Connection-owned (`30s` default `RAY_CLIENT_RECONNECT_GRACE_PERIOD` for `--cluster=ray://...`; local head lifetime for `--cluster=auto`) | Isolated Ray Job driver per task; survives task-manager restarts |

## Pattern A: Pull-Based Per-Island `ray_core` Workers (Including Headless GPU Hosts)

In the pull-based pattern, each Ray cluster or standalone GPU host runs its own
co-located `django_ray_worker` process(es) pointed exclusively at that island's
Ray head, while every island connects to the **same shared PostgreSQL
database**:

- **Multiple KubeRay clusters**: Deploy one `django_ray_worker` Deployment inside
  each Kubernetes cluster using `--cluster=ray://ray-head-svc:10001` (or an
  internal cluster address) and pull from either a shared queue (for automatic
  spillover across clusters) or hardware-specific queues (for example,
  `--queue=gpu-a100` vs `--queue=cpu`).
- **Standalone headless GPU servers (`--include-dashboard=false`)**: Start a
  single-node Ray runtime without the Dashboard agent and attach
  `django_ray_worker` to that prestarted local head with `--cluster=auto` (or
  an explicit GCS address such as `--cluster=127.0.0.1:6379`):

```bash
# On the standalone headless GPU host (zero inbound cluster ports required;
# add --metrics-export-port=8080 if exposing a fixed Prometheus metrics port).
# Ray 2.61+ enables token authentication on every cluster by default: generate
# a token first (`ray get-auth-token --generate`) and ensure the local worker
# reads the same token, or opt out with RAY_AUTH_MODE=disabled on both head and
# worker.
ray get-auth-token --generate
ray start --head --include-dashboard=false

python manage.py django_ray_worker \
  --queue=gpu \
  --cluster=auto \
  --concurrency=4
```

Use `--cluster=auto` — not `--local` — when attaching to an already-started Ray
head. `--local` calls `ray.init()` with local-start options (`include_dashboard=True`
and `_system_config`), which Ray rejects when connecting to an existing cluster.

Because `ray_core` submits tasks directly through Ray Core rather than the HTTP
Jobs API (`/api/jobs/`), disabling the Dashboard (`--include-dashboard=false`)
works cleanly and keeps the GPU host free of inbound HTTP ports or Dashboard
overhead.

Operational properties of Pattern A:

- **Disconnected-worker safety**: `django_ray_worker` does not claim new queued
  tasks while its Ray Core runtime is disconnected; if a connection drops during
  a claim batch, unsubmitted items are released back to `QUEUED` while healthy
  workers on other islands continue claiming from the shared queue.
- **Connection-owned lifetime**: Remember that `--cluster=ray://...` uses Ray
  Client (default `30s` `RAY_CLIENT_RECONNECT_GRACE_PERIOD`; long disconnects
  terminate in-flight client work) and `--cluster=auto` attaches directly to the
  host's prestarted local Ray head. Use Pattern B (`ray_job`) when tasks require
  an isolated driver that survives task-manager restarts.
- **Planned maintenance on one island**: Wait until active `RUNNING` tasks
  owned by that island's worker(s) have finished (by checking
  `django_ray_raytaskexecution` for `claimed_by_worker`, or—when the island
  owns a dedicated queue—pausing producers and running
  `django_ray_worker --queue=<island-queue> --drain`) before sending `SIGTERM`
  and taking that Ray head down. Do **not** rely on `SIGTERM` to drain
  in-flight Ray Core work: shutdown flushes already-ready completions and then
  cancels remaining pending Ray Core handles, persisting terminal `CANCELLED`
  states rather than requeuing those tasks to another island. Other islands
  pulling from a shared queue continue serving new queued traffic once the
  stopped worker exits; choose Pattern B (`ray_job` target pools with
  `STATE: "draining"`) when you need live cluster draining without cancelling
  in-flight work or waiting for an idle window.

## Pattern B: Centralized `ray_job` Target Pools

When you want centralized `django_ray_worker --ray-job` managers to split load,
fail over automatically before submission crosses the wire, or drain a cluster
through configuration without changing `@task` code, declare named clusters in
`DJANGO_RAY["TARGETS"]` and bind backend aliases to pools via
`TASKS[alias]["OPTIONS"]["RAY_TARGETS"]`.

### Ray Dashboard Boundary vs. Headless Browser Access

Ray serves both the Job Submission API (`/api/jobs/`) and the State/Log API
(`/api/v0/`) from each head's Ray Dashboard HTTP server (port `8265` by
default):

- **Keep the internal Dashboard HTTP agent enabled** on every head referenced in
  a `ray_job` target pool. Passing `--include-dashboard=false` disables
  `/api/jobs/` and makes that head unusable for `ray_job` submission.
- **Do not expose a browser ingress unless operators need one.** For headless
  GPU heads or internal-only clusters, bind the Dashboard agent to a private
  network interface/mesh with per-target auth and TLS, and set
  `"DASHBOARD_URL": None` in `DJANGO_RAY["TARGETS"][target_key]`. Django Admin
  will display the target key and Ray job ID alongside a clear target-specific
  unavailable notice instead of rendering a broken link, and will never fall
  back to the global `RAY_DASHBOARD_URL` for named targets.

### Configuration Example

```python
# settings.py
import os

DJANGO_RAY = {
    "RUNNER": "ray_job",
    "RAY_ADDRESS": "https://ray-primary.internal:8265",
    "INPUT_STORAGE_BACKEND": "s3",
    "INPUT_STORAGE_S3_BUCKET": os.environ["DJANGO_RAY_STORAGE_BUCKET"],
    "INPUT_STORAGE_S3_PREFIX": "inputs",
    "RESULT_STORAGE_BACKEND": "s3",
    "RESULT_STORAGE_S3_BUCKET": os.environ["DJANGO_RAY_STORAGE_BUCKET"],
    "RESULT_STORAGE_S3_PREFIX": "results",
    "TARGETS": {
        "k8s-primary": {
            "RAY_ADDRESS": "https://ray-primary.internal:8265",
            "DASHBOARD_URL": "https://ray-primary.example.com",
            "STATE_API_ADDRESS": "https://ray-primary.internal:8265",
            "HEADERS": {
                "Authorization": f"Bearer {os.environ['RAY_PRIMARY_TOKEN']}",
            },
            "TLS_VERIFY": "/etc/ssl/certs/ray-primary-ca.pem",
            "WEIGHT": 3,
            "PRIORITY": 0,
            "STATE": "active",
        },
        "k8s-secondary": {
            "RAY_ADDRESS": "https://ray-secondary.internal:8265",
            "DASHBOARD_URL": "https://ray-secondary.example.com",
            "HEADERS": {
                "Authorization": f"Bearer {os.environ['RAY_SECONDARY_TOKEN']}",
            },
            "TLS_VERIFY": "/etc/ssl/certs/ray-secondary-ca.pem",
            "WEIGHT": 1,
            "PRIORITY": 0,
            "STATE": "active",
        },
        "gpu-headless": {
            "RAY_ADDRESS": "https://gpu-box-01.internal:8265",
            "DASHBOARD_URL": None,
            "HEADERS": {
                "Authorization": f"Bearer {os.environ['RAY_GPU_BOX_TOKEN']}",
            },
            "TLS_VERIFY": "/etc/ssl/certs/gpu-box-ca.pem",
            "WEIGHT": 1,
            "PRIORITY": 10,
            "STATE": "active",
        },
    },
    "TARGET_FAILOVER_COOLDOWN_SECONDS": 30.0,
    "TARGET_FAILOVER_MAX_CANDIDATES": 4,
    "TARGET_FAILOVER_BUDGET_SECONDS": 15.0,
}

TASKS = {
    "default": {
        "BACKEND": "django_ray.backends.RayTaskBackend",
        "QUEUES": ["default"],
        "OPTIONS": {
            "RAY_TARGETS": ["k8s-primary", "k8s-secondary", "gpu-headless"],
            "RAY_JOB_ONLY": True,
        },
    },
}
```

Start dedicated Ray Job task managers for the pooled queue:

```bash
python manage.py django_ray_worker --queue=default --ray-job
```

Key configuration rules:

- `OPTIONS["RAY_TARGETS"]` and `OPTIONS["RAY_ADDRESS"]` are mutually exclusive
  on a backend alias. Single-cluster `OPTIONS["RAY_ADDRESS"]` configurations
  continue to work unchanged.
- `PRIORITY` uses **ascending tiers** (`-100` to `100`, default `0`): lower
  numbers are preferred first. In the example above, `k8s-primary` and
  `k8s-secondary` (`PRIORITY: 0`) share normal traffic in a 3:1 ratio via Smooth
  Weighted Round-Robin (`WEIGHT`), while `gpu-headless` (`PRIORITY: 10`) acts as
  an automatic failover/overflow tier.
- Every `RAY_ADDRESS` and `STATE_API_ADDRESS` declared under `TARGETS` is
  automatically registered in the trusted Ray address allowlist.
- **Credential and TLS isolation**: `AUTH_TOKEN`, `AUTH_TOKEN_PATH`, `HEADERS`,
  and `TLS_VERIFY` are runtime-only. They are never persisted to the database,
  are omitted from `repr()` output, and are isolated per target client pool
  across Job Submission, State API, and Log API requests so ambient
  `RAY_AUTH_TOKEN` / `AuthenticationTokenLoader` or one cluster's bearer token
  can never bleed to another cluster. Prefer `AUTH_TOKEN_PATH` when mounting
  Kubernetes or Vault secrets so token rotations on disk take effect immediately
  without restarting workers; if a cluster returns HTTP `401`/`403`,
  `RayJobRunner` evicts the cached HTTP client, releases the unsubmitted
  reservation without misclassifying it as uncertain, and `django_ray_worker
  --ray-job` hands the task back to `QUEUED` with exponential backoff instead of
  burning `MAX_TASK_ATTEMPTS`. Setting `"TLS_VERIFY": False` emits Django system
  check warning `django_ray.W004` and should never be used on untrusted
  networks.

## Routing, Sticky Affinity, and Pre-Submit Failover

Migration `0030_ray_target_pool_and_attempt_provenance` separates logical pool
intent from per-attempt cluster binding:

1. **Enqueue-time pool intent**: When a task is enqueued through an alias with
   `OPTIONS["RAY_TARGETS"]`, `RayTaskExecution.ray_target_pool` stores the
   ordered JSON list of named targets while leaving `ray_target_address` unset.
   Already-queued backlog and future retries therefore follow the active target
   policy (`STATE`, `WEIGHT`, `PRIORITY`) at claim time instead of staying
   pinned to a cluster that later entered maintenance.
2. **Claim-time selection and sticky per-attempt affinity**: When a worker
   claims the task, `TargetPoolSelector` resolves the intersection of
   `ray_target_pool` and active entries in `DJANGO_RAY["TARGETS"]` (failing
   closed if no configured target is active). Once reserved,
   `(ray_target_key, ray_address, ray_job_id)` pins status polling,
   cancellation, orphan reconciliation, Admin links, and live State/Log queries
   strictly to that head for the entire attempt.
3. **Cross-cluster retries and provenance**: When an attempt fails and retries
   (`attempt_number + 1`), the prior attempt's observed
   `(execution_generation, ray_target_key, ray_job_id, ray_address)` is archived
   onto `TaskAttempt`, and the current row's `ray_target_key`, `ray_address`,
   and `ray_job_id` are cleared so the new attempt can land on any healthy
   active target.
4. **Strict `request_started == False` pre-submit failover**:
   - Before `client.submit_job(...)` crosses the wire, pooled workers verify
     warm cached `JobSubmissionClient` instances (evicting dead clients) and
     upload `RuntimeEnv` packages.
   - If a definite target transport or gateway failure occurs while
     `request_started == False` — connection refused, TCP connect/read timeout,
     DNS resolution error, or HTTP `502`/`503`/`504` — zero user code has run.
     The worker releases its fenced reservation, trips an in-process
     `(target_key, canonical_ray_address)` circuit-breaker cooldown
     (`TARGET_FAILOVER_COOLDOWN_SECONDS`, default `30.0s`), and immediately
     diverts to the next eligible pool candidate **within the same attempt**
     (without burning `attempt_number` or waiting for retry backoff), up to
     `TARGET_FAILOVER_MAX_CANDIDATES` (default `4`) candidates while the
     between-candidate budget `TARGET_FAILOVER_BUDGET_SECONDS` (default `15.0s`)
     has not elapsed.
   - When a target's cooldown expires, **single-flight half-open probing**
     admits at most one probe at a time per target so concurrent claims do not
     stampede a recovering head. If every active target in the pool is currently
     occupied by an in-flight probe (or every candidate fails pre-submit checks),
     submission raises retryable `TargetPoolUnavailableError` (or the final
     transport failure) so normal task retry backoff handles the cluster-wide
     outage.
   - **Never failed over across clusters**:
     - Once `request_started == True` (`client.submit_job(...)` in flight),
       failures raise `RayJobSubmissionUncertainError` and keep the reserved
       `(ray_target_key, ray_address, ray_job_id)` tuple intact for exact
       reconciliation against that head, ensuring non-idempotent tasks are never
       blindly double-submitted across two clusters.
     - TLS/certificate failures (`ssl.SSLError`, `requests.exceptions.SSLError`,
       `urllib3.exceptions.SSLError`, including Ray's `SubmissionClient`
       version-check `ConnectionError` wrappers carrying an `SSLError` in
       `__context__`), HTTP auth/client errors (`401`/`403`/`4xx`), local
       configuration or storage/integrity errors, and mid-failover lease loss,
       cancellation, or graceful shutdown never trigger cross-target failover or
       cooldowns.

!!! note "Latency and delivery boundaries"

    Same-attempt pre-submit failover avoids burning `attempt_number` or retry
    backoff, but it is not a zero-latency or exactly-once guarantee.
    `TARGET_FAILOVER_BUDGET_SECONDS` is checked **between candidates** before
    starting each additional target; it does not preempt or shorten an in-flight
    request timeout (`5.0s` for `/api/version` pings and
    `RAY_JOB_SUBMISSION_TIMEOUT_SECONDS`, default `30.0s`, for `RuntimeEnv`
    uploads). A single stalled upload can therefore exceed
    `TARGET_FAILOVER_BUDGET_SECONDS` before failover stops starting further
    candidates. Once `request_started == True` or an outer retry occurs,
    application side effects must remain idempotent. See
    [Retry and Error Handling](../retry.md#make-side-effects-idempotent).

## Live Cluster Draining and Maintenance

Target-level draining (`STATE: "draining"`) lets you take one Ray cluster out of
rotation for Ray, KubeRay, GPU driver, or node maintenance while keeping 100% of
new submissions flowing to healthy active targets in the pool:

1. **Verify healthy capacity** on at least one other `"active"` target in the
   pool (check worker readiness, Ray cluster health, and recent completions).
2. **Mark the target `"draining"`** in `DJANGO_RAY["TARGETS"][target_key]` and
   roll/reload your `django_ray_worker` (and web) configuration:

   ```python
   DJANGO_RAY["TARGETS"]["k8s-primary"]["STATE"] = "draining"
   ```

   Immediately after reload:
   - New task claims and retries exclude `"k8s-primary"` and route exclusively
     to remaining `"active"` targets.
   - Polling, cancellation, crash/orphan reconciliation, Django Admin deep
     links, and live Ray State/Log API lookups continue working normally for
     every `RUNNING` or `CANCELLING` attempt already pinned to `"k8s-primary"`.
3. **Wait for pinned attempts on the draining target to finish** using a
   read-only database check:

   ```sql
   SELECT ray_target_key, state, COUNT(*) AS active_count
   FROM django_ray_raytaskexecution
   WHERE ray_target_key = 'k8s-primary'
     AND state IN ('RUNNING', 'CANCELLING')
   GROUP BY ray_target_key, state
   ORDER BY ray_target_key, state;
   ```

   Wait until `active_count` drops to zero (or explicitly cancel/reconcile long
   jobs per your maintenance policy).
4. **Perform cluster maintenance** (node replacement, GPU driver update, or
   KubeRay pod rollout) on `"k8s-primary"`.
5. **Re-enable `"k8s-primary"`** by setting `"STATE": "active"` and rolling
   workers once the head and workers pass health checks.

!!! warning "Target draining vs. coordinated Beta package upgrades"

    Setting `STATE: "draining"` drains **cluster traffic** while all Django web
    processes, task managers, and Ray clusters remain on the **same compatible
    `django-ray`, Python, and Ray version**. When upgrading `django-ray` itself
    across Beta releases or applying database migrations, follow the
    [coordinated Beta upgrade procedure](../stability.md#coordinated-beta-upgrades)
    and [Operator Runbook](../runbook.md#9-execution-retention-and-coordinated-drain)
    (pause producers, drain active queues, stop old writers, back up, migrate,
    and start the upgraded cohort together).

## Cross-Cluster Prerequisites

Every cluster participating in a multi-head deployment must satisfy four shared
invariants:

1. **Shared PostgreSQL database and lease policy**: All Django web instances and
   task managers (including per-island `ray_core` workers) must point at the
   same PostgreSQL database and agree on `WORKER_LEASE_SECONDS`
   (`python manage.py django_ray_lease_policy`).
2. **Shared external request, payload, and result storage**: For centralized
   `ray_job` target pools, every task manager **and** every Ray cluster in the
   pool must reach the exact same external `INPUT_STORAGE_BACKEND` (used for rq2
   canonical execution requests and spilled inputs) and `RESULT_STORAGE_BACKEND`
   (when oversized results are stored externally). Use cloud object storage (S3
   or GCS) with per-cluster workload identities — read-only on Ray pods for the
   inputs prefix, read-write on Ray pods for the results prefix — rather than
   cluster-local `ReadWriteMany` PVCs. See
   [Durable Input Storage](../reference/input-storage.md) and
   [Result Storage](../reference/result-storage.md).
3. **Shared immutable `RuntimeEnv` artifacts**: If tasks reference `working_dir`
   archives in `RUNTIME_ENV_PROFILES`, host those immutable zip archives on
   HTTPS, S3, or GCS reachable from every cluster in the pool rather than a
   single-cluster filesystem path (`file://...`).
4. **Coordinated Python, Ray, and `django-ray` versions**: Keep matching Python
   minor versions (`3.12`–`3.14`), Ray versions (`>= 2.60.1`), `django-ray`
   versions, and application code revisions across every cluster in the same
   target pool so any task or retry executes identically regardless of which
   head claims it.

## Multi-Cluster Observability

### Django Admin Deep Links and Attempt Provenance

- For executions with a named `ray_target_key`, Django Admin resolves Ray
  Dashboard deep links strictly from
  `DJANGO_RAY["TARGETS"][target_key]["DASHBOARD_URL"]` and labels the link with
  the target key.
- If `DASHBOARD_URL` is `None` or omitted on a named target (for example, a
  headless GPU host), Admin displays a target-specific unavailable hint instead
  of falling back to the global `RAY_DASHBOARD_URL`.
- Legacy single-cluster executions (`ray_target_key is None`) continue using the
  top-level Django `RAY_DASHBOARD_URL` setting.
- Archived `TaskAttempt` rows preserve each attempt's `ray_target_key`,
  `ray_job_id`, `ray_address`, and `execution_generation` so operators can trace
  an execution whose retries moved from Cluster A to Cluster B.

### Execution-Aware Live Ray State and Log APIs

`get_workflow_node_snapshot(execution, ...)` automatically resolves the
cluster's `STATE_API_ADDRESS`, `HEADERS`, and `TLS_VERIFY` from
`execution.ray_target_key` (or falls back to `execution.ray_address` for unnamed
HTTP targets while preserving global `RAY_STATE_API_ADDRESS` when an unnamed
target matches global `RAY_ADDRESS`). The lower-level helpers
`get_ray_task_state(..., target_key=...)` and
`get_ray_task_logs(..., target_key=...)` accept an explicit `target_key` (or
`address`) to apply the same per-target policy. Clients are pinned explicitly so
ambient `RAY_ADDRESS` or `RAY_API_SERVER_ADDRESS` process environment variables
cannot redirect live queries to the wrong head.

### Prometheus and Grafana Per-Cluster Labeling

Multi-cluster monitoring separates two metric ownership layers:

1. **Durable `django-ray` metrics (`/api/metrics`)**: Rendered from PostgreSQL
   by `render_prometheus_metrics()`. Scrape this endpoint from your Django web
   service once per deployment (not once per Ray cluster). To keep metric
   cardinality strictly bounded, `render_prometheus_metrics()` intentionally
   emits fixed state/protocol/lease/allowlisted-queue labels and does **not**
   emit dynamic Ray cluster addresses or target keys as Prometheus labels. Use
   Django Admin or targeted SQL on `ray_target_key` for per-target execution
   counts.
2. **Ray native head and worker metrics (`--metrics-export-port`)**: Ray
   defaults `metrics_export_port` to `0` (binding an ephemeral port) unless you
   configure an explicit fixed port. Before prescribing static port `8080`
   scrape targets, pass `--metrics-export-port=8080` on every standalone head
   and worker (for example,
   `ray start --head --include-dashboard=false --metrics-export-port=8080` for
   Pattern A headless hosts, or `ray start --head --metrics-export-port=8080`
   for Pattern B `ray_job` heads) and set `metrics-export-port: "8080"` in each
   KubeRay `RayCluster` `rayStartParams` (matching `k8s/base/ray-cluster.yaml`).
   The sample single-cluster manifest in `k8s/base/monitoring.yaml` scrapes one
   `ray-head` and one namespace of `ray-workers` without a cluster label, so its
   Grafana queries (`sum(ray_resources{...})`, `sum(ray_tasks{...})`) sum every
   scraped Ray node together. On Ray 2.61+, Ray's Prometheus metrics endpoints
   also require the cluster auth token by default (`401` missing / `403` wrong);
   either configure Bearer scraping per cluster using its token or set
   `RAY_AUTH_SKIP_METRICS=1` on Ray nodes when port `8080` is restricted by
   `NetworkPolicy` or private host isolation (the approach used in `k8s/base/`
   to keep execution-authority `RAY_AUTH_TOKEN` out of Prometheus).

When scraping multiple Ray clusters into one Prometheus/Grafana stack (via
direct scrape configs once `--metrics-export-port=8080` is enabled on each
head/worker, Kubernetes service discovery per cluster, Prometheus federation, or
remote write from a local agent on zero-inbound-port GPU hosts), attach a
distinct `ray_cluster` label matching your `DJANGO_RAY["TARGETS"]` key on every
Ray scrape job:

```yaml
# Example multi-cluster Prometheus scrape_configs (adapt auth/TLS per environment)
scrape_configs:
  - job_name: 'ray-k8s-primary'
    metrics_path: /metrics
    static_configs:
      - targets: ['ray-primary-head.internal:8080']
        labels:
          ray_cluster: 'k8s-primary'
          ray_role: 'head'

  - job_name: 'ray-k8s-secondary'
    metrics_path: /metrics
    static_configs:
      - targets: ['ray-secondary-head.internal:8080']
        labels:
          ray_cluster: 'k8s-secondary'
          ray_role: 'head'

  - job_name: 'ray-gpu-headless'
    metrics_path: /metrics
    static_configs:
      - targets: ['gpu-box-01.internal:8080']
        labels:
          ray_cluster: 'gpu-headless'
          ray_role: 'head'

  - job_name: 'django-ray'
    metrics_path: /api/metrics
    static_configs:
      - targets: ['django-web-svc:80']
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus-secrets/DJANGO_METRICS_TOKEN
```

For Kubernetes pod discovery of Ray workers in each cluster, add a static
relabel rule (or Prometheus `external_labels` in each cluster's agent/remote
writer) that stamps the same `ray_cluster` value onto worker pods:

```yaml
relabel_configs:
  - target_label: ray_cluster
    replacement: k8s-primary
```

In Grafana, add a `ray_cluster` query variable
(`label_values(ray_cluster_active_nodes, ray_cluster)`) to your Ray dashboards
and filter every Ray panel by `ray_cluster=~"$ray_cluster"` (for example,
`sum by (ray_cluster) (ray_resources{Name="GPU", ray_cluster=~"$ray_cluster"})`
and `sum by (ray_cluster, State) (ray_tasks{ray_cluster=~"$ray_cluster"})`).
That keeps imported Ray Grafana dashboards and custom overview panels cleanly
filterable per cluster, including headless GPU targets that have no Ray
Dashboard browser UI.

## See Also

- [Configuration](../configuration.md) — `RAY_ADDRESS`, `TARGETS`, and backend aliases
- [Settings Reference](../reference/settings.md#targets) — validation rules and ranges for `TARGETS` and failover settings
- [Worker Execution Modes](../worker-modes.md) — Sync, Local Ray Core, Cluster Ray Core, and Ray Job trade-offs
- [Observability](../observability.md) — `get_workflow_node_snapshot()`, Admin updates, and Prometheus metrics
- [Operator Runbook](../runbook.md) — incident playbooks, Ray connection loss, and SQL triage queries
- [Kubernetes Deployment](kubernetes.md) — local evaluation topology and production architecture checklist
- [TLS Configuration](tls.md) — Ray TLS certificates and CA trust
