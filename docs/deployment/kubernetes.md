# Kubernetes Deployment

This guide covers evaluating django-ray on Kubernetes and identifies the architecture work needed
before an independently designed production deployment.

!!! warning "Evaluation and maintainer validation only"

    The checked-in `k8s/base` and every tracked overlay are local evaluation and maintainer
    integration-validation assets, not a production-ready stack. Every command below that applies
    those manifests must target a trusted, disposable local environment. Replacing placeholder
    values does not make the sample topology production-ready.

## Prerequisites

- Kubernetes cluster (Docker Desktop, k3d, kind, or cloud provider)
- kubectl configured to access your cluster
- Docker for building images

## Ray dashboard links from Django Admin

Task execution and browser dashboard access use separate addresses. Keep the workers'
internal Ray connection settings; set the top-level Django `RAY_DASHBOARD_URL` to a URL
the operator's browser can reach. Kubernetes service DNS typically only resolves inside
the cluster. Installing django-ray does not automatically read an environment variable
with this name:

```python
# Your application's settings.py; outside DJANGO_RAY.
import os

RAY_DASHBOARD_URL = os.environ.get("RAY_DASHBOARD_URL")
```

For a local session, discover the Ray head service in your namespace, then forward its
dashboard port (replace the placeholders with your own namespace and service):

```bash
kubectl -n <namespace> get services
kubectl -n <namespace> port-forward service/<ray-head-service> 8265:8265
```

Set `RAY_DASHBOARD_URL=http://localhost:8265` in the Django application's environment
and restart its web processes. Keep the forward running on the computer with the browser.
Open that URL directly before testing an Admin deep link. Each operator needs their own
forward when using localhost.

For shared access, use a protected HTTPS ingress or authenticated proxy to the Ray head
service's dashboard port, and configure its browser-facing URL, for example
`https://ray.example.com`. Django Admin authentication does not protect that separate
endpoint. Follow [Ray's ingress guidance](https://docs.ray.io/en/latest/cluster/kubernetes/k8s-ecosystem/ingress.html).
First verify the dashboard root loads, then open a submitted task's Admin link. An expired
Ray job may no longer be visible even while its durable Django history remains available.

Without a valid explicit URL, Admin displays a configuration message. The bundled sample
still supplies explicit local URLs; adapt those when deploying your own application. For
multi-cluster deployments using named `DJANGO_RAY["TARGETS"]`, configure `DASHBOARD_URL`
per target (`None` for headless clusters without a browser ingress) instead of relying on a
single global `RAY_DASHBOARD_URL`; see
[Multi-Cluster and Headless GPU Deployments](multi-cluster.md).

## Local Evaluation Quick Start

### 1. Build Images

```bash
# Build Django application image
docker build -t django-ray:latest .

# Build Ray worker image
docker build -f Dockerfile.ray -t django-ray-worker:latest .
```

### 2. Deploy

Prepare [component-scoped credentials and optional bootstrap](local-credentials.md) first. The
tracked manifests contain no reusable credentials and never overwrite a live Secret.

```bash
python scripts/prepare_k8s_secrets.py --namespace django-ray
make k8s-bootstrap-django-ray-secret K8S_CONTEXT=docker-desktop

# Deploy using Kustomize
kubectl --context docker-desktop apply -k k8s/overlays/dev

# Wait for pods
kubectl wait --for=condition=available deployment/postgres -n django-ray --timeout=120s
kubectl wait --for=condition=available deployment/ray-head -n django-ray --timeout=180s
kubectl wait --for=condition=available deployment/django-web -n django-ray --timeout=180s
kubectl wait --for=condition=available deployment/django-ray-worker -n django-ray --timeout=180s
```

### 3. Access

Start a temporary loopback forward in a separate terminal, then print the local URLs:

```bash
make k8s-forward-web K8S_CONTEXT=docker-desktop
make k8s-urls
```

Every sample Service is `ClusterIP`. The matching bounded forwards expose:

| Service | URL | Description |
|---------|-----|-------------|
| Django Web | http://localhost:30080 | Application |
| API Docs | http://localhost:30080/api/docs | Swagger UI |
| Admin | http://localhost:30080/admin/ | Django Admin |
| Ray Dashboard | http://localhost:30265 | Ray monitoring |

The Django Web URL opens the bundled testproject landing page:

![django-ray testproject landing page](../assets/images/testproject-landing.png)

The `dev`, `local`, `dev-tls`, `co-resident`, `kuberay-kind`, and `kong-local` overlays are
local-demo examples. Their health probes are unauthenticated, but other API routes require a bearer token
from `DJANGO_API_TOKEN`:

```bash
curl -H "Authorization: Bearer $DJANGO_API_TOKEN" \
  http://localhost:30080/api/executions/stats
```

### Authenticate the Sample Dashboard

The landing page never receives `DJANGO_API_TOKEN` from Django. To use **Run test task**,
**Metrics**, **Executions**, and authenticated statistics refreshes, retrieve the local demo token
from the ignored `.local/k8s/django-ray/secrets.json` file using a private local editor and paste
it into **Browser API access**. Do not print it into terminal logs or copy it into shared evidence.
For an existing deployment, use its operator-managed credential source; preparing a new file does
not rotate live credentials. The dashboard clears the password field after submission and retains the token only in the loaded
page's memory after the statistics API verifies it. Reloading starts a new page without the token;
selecting **Forget token** or receiving a 401 for the current credential clears it immediately. The
token is never put in rendered HTML, browser storage, cookies, or URLs. Missing tokens produce a
prompt, and unverified replacements are discarded. On load and every credential-clear path, the page
also removes the exact browser-storage entry used by older releases without reading or restoring it;
unrelated storage remains untouched.

This flow is intended for trusted local demos. While the page is loaded, same-origin JavaScript,
extensions, developer tools, or a compromised page can access its in-memory token. Do not pass
bearer tokens in query strings, and do not expose the sample dashboard over an untrusted network or
plaintext HTTP. Production front ends should use an appropriate identity and session model instead
of distributing one operator token.

`k8s/base` is a shared Kustomize render reference, not the starting point for a production
deployment. It keeps `DJANGO_DEPLOYMENT_MODE=production` so maintainers exercise the sample
project's fail-closed configuration checks: weak Django/API secrets, `DEBUG=True`, and wildcard
hosts are rejected before Gunicorn starts. Passing those checks validates Django configuration; it
does not certify the surrounding Kubernetes topology.

The sample remains intentionally unsuitable for production even after replacing placeholders:

- the bundled testproject, PostgreSQL, Prometheus, and Grafana are packaged as one convenience
  stack rather than independently operated services;
- application and static Ray Deployments use mutable `latest` image tags for local iteration;
- the base manages Ray through static Deployments, while the tracked KubeRay overlays are also
  local capacity and integration profiles;
- the setup Job offers opt-in sample superuser creation and the dashboard uses one sample operator-token
  path rather than an application identity model;
- component-scoped credentials reduce accidental delivery and withhold `DJANGO_SECRET_KEY`
  from Ray head/worker pods, but Ray execution still shares the application's database
  credentials in this evaluation topology; and
- local volumes, resource settings, and lifecycle operations are validation
  conveniences rather than a reviewed availability, isolation, or recovery design.

There is no checked-in Secret to deploy. Production environments
must deliver externally managed, component-scoped credentials and service identities only to the
processes that need them.

The base web readiness and liveness probes connect to the pod IP but explicitly send
`Host: django-ray.example.com`, matching the base allow-list. An independently designed deployment
that changes `DJANGO_ALLOWED_HOSTS` must patch both probe `httpHeaders` values to one of its accepted
application hosts; do not add dynamic pod IPs or a wildcard to the allow-list. The local-demo
overlays instead send `Host: django-ray.localhost`. The Kong local overlay deliberately uses a TCP
readiness probe and process liveness probe for its overload-testing profile, while its HTTP startup
probe sends the same local host header.

### Task-manager worker readiness

The base worker readiness probe checks a fresh database lease for its exact queue
and Pod hostname with the supported command:

```bash
python manage.py django_ray_worker_ready --database default \
  --queue default --hostname manager-pod --json
```

Use `--worker-id` when the exact lease ID is available. Without it, more than one
live lease at the same coordinates is ambiguous. `--queue` is the exact advertised
lease queue label; for a multi-queue worker, supply its normalized, ordered,
comma-separated label. It is not a claim that an arbitrary queue is serviceable.
The packaged example obtains the Pod name from the Downward API and assumes the
default Pod hostname. Deployments with a custom hostname must pass that actual
worker hostname instead.

Exit codes are **0** for ready, **1** for no unique live lease, and **2** for invalid
input, invalid settings or an unavailable observation. JSON has the fixed fields
`schema_version` (1), `scope` (`worker_lease`), `status` and `reason`; it does not echo
coordinates, rows or database error messages. Human output uses the same status
and reason. A failed command also writes a fixed error to stderr. Reasons are
`live_lease`, `no_live_lease`, `ambiguous_lease`, `invalid_coordinates`,
`invalid_database`, `invalid_settings`, `transaction_active` or
`database_unavailable`, or a fixed `lease_policy_*` unavailable/mismatch reason.

The read uses one observation time, at most two lease constants and two bounded
authority snapshots (three SELECT queries). Missing, mismatched or changed
authority produces exit 2; it never initializes policy or reports zero capacity.
Active leases must have no stop time, must have started, and must have a heartbeat
between that observation and the inclusive `WORKER_LEASE_SECONDS` cutoff.
Future timestamps fail closed. Inactive history does not hide a current lease.
The Python API `django_ray.worker_readiness.check_worker_lease_readiness` provides
the same report without private leasing imports or model queries; call it outside
a transaction so an older transaction snapshot cannot appear current. Database
query duration still depends on the database; retain a finite probe timeout.

This proves only observed task-manager lease readiness, not free concurrency,
backlog serviceability, Ray connectivity, immutable target identity or application
dispatcher readiness. Kubernetes readiness does not itself stop task claims.
Keep liveness separate: the example retains its process check so a database or
Ray outage does not by itself restart a live manager. Consumers can replace their
private `TaskWorkerLease`/leasing probes after adopting a release containing this
interface.

All overlays use the same loopback access path. The historically named `kong-local` overlay keeps
its larger capacity profile but no longer creates Kong or external ingress routes. Use
`k8s-forward-ray`, `k8s-forward-grafana`, and `k8s-forward-prometheus` with an explicit context for
the other services. Each forward binds `127.0.0.1` and expires after 900 seconds by default.
Grafana requires its generated account; Ray requires its Ray token. The dedicated Django metrics
token used by Prometheus authorizes only `/api/metrics`. See [local credentials](local-credentials.md)
for setup, existing-account behavior, migration, rotation, and credential delivery boundaries.

## KubeRay Operator (Kind Recommended)

For local multi-node clusters (like kind with 5 nodes), use the KubeRay-managed path.
The example RayCluster uses the upstream `rayproject/ray` image. The Django task
manager sends project code and dependencies through the persisted RuntimeEnv
profile, so changing a Python dependency does not require rebuilding Ray head and
worker images. See [Runtime Environments](../runtime-environments.md).
The local example builds an immutable source ZIP during `django-setup`, stores it
on `runtime-env-pvc`, and mounts that volume at `/runtime-env` in every Ray pod.
The task manager selects its `file:///runtime-env/django-ray-source.zip` URI while
continuing to use Ray Client. Production deployments should use an immutable
HTTPS, S3, or GCS archive on storage reachable from every Ray node.

The setup job also creates a deterministic `django-ray-recovery.zip` containing
the recovery showcase's source and locked task dependency closure. Django web and
task-manager pods mount that archive. The task manager hashes it and uploads it to
Ray's content-addressed GCS package store, allowing durable retries on the same
generic Ray images without treating a mutable dependency spec as immutable.

The evaluation topology also creates a separate `payload-storage-pvc` and configures
filesystem `INPUT_STORAGE_BACKEND` at `/payload-storage/inputs` and oversized
`RESULT_STORAGE_FILESYSTEM_PATH` at `/result-storage` (backed by `subPath: results` on
`payload-storage-pvc`). Django web, the base/default task manager, and the dedicated
Ray Job task manager mount `/payload-storage` and `/result-storage` read/write; static
and KubeRay Ray head/worker containers mount `/payload-storage` read-only (so an rq2
Ray Job driver can retrieve and validate its content-addressed execution request
without modifying inputs) and mount `/result-storage` read/write (so executors can
spill oversized results cleanly without nesting a writable mount beneath a read-only
volume).
The sample leaves inline-input spillover disabled; a deployment that enables it
must additionally give every local/synchronous executor read access. This volume is
intentionally separate from `runtime-env-pvc`: request storage has its own writer,
retention, purge, and credential boundary. A production design may instead use a
scoped S3/GCS namespace with ambient manager-writer and driver-reader identities;
credentials must never be serialized into the rq2 locator, JobInfo, or process
arguments.

> **Storage requirement**: `runtime-env-pvc` and the evaluation-only
> `payload-storage-pvc` use `ReadWriteMany` (RWX) because the required Django and Ray
> processes must see the same archives or content-addressed requests. Verify that the
> cluster has an RWX-capable StorageClass/provisioner before deploying this example. A
> cluster whose available storage only supports `ReadWriteOnce` will leave the PVCs and
> dependent pods Pending. Install an RWX provisioner, explicitly select an RWX-capable
> StorageClass, or replace these sample filesystem boundaries with appropriately shared
> immutable archives and S3/GCS request storage.

This keeps Django web/worker Deployments in this repo, but replaces static Ray
Deployments with a `RayCluster` custom resource.

For source-bound validation before merging deployment-sensitive work, use the guarded
[local KubeRay final gate](local-kuberay-gate.md). It rejects unexpected contexts and namespaces,
renders unique immutable application tags without editing this overlay, and records the live API,
probe, image-ID, RuntimeEnv, and Prometheus evidence. This is maintainer validation of the local
integration boundary, not deployment certification or a production-readiness assessment.

The direct `kuberay-kind` overlay is the constrained-laptop exploratory
profile: one default/priority task manager, one sync task manager, one ML task
manager, one Ray Job task manager for `ray-data`, and two fixed two-CPU Ray
workers. The optional `kong-local` overlay explicitly restores two default task
managers and four fixed three-CPU Ray workers, alongside its larger web and
PostgreSQL settings, for backlog and capacity work.

The `co-resident` overlay is a separate five-pod local smoke profile for a
shared developer-controlled cluster. It retains PostgreSQL, Django web, one
default task manager at concurrency one, one zero-CPU Ray head, and one
single-CPU Ray worker. It excludes monitoring, sync, ML, and Ray Job capacity.
All Services remain `ClusterIP`, and the render contains no Ingress,
`NodePort`, `hostPort`, or host networking. Optional browser access uses a
caller-owned, temporary port-forward.

The application ResourceQuota is capped at 1.6 CPU: steady pods permit 1.45
CPU, and the setup Job can raise concurrent limits to 1.55 CPU. The pinned
KubeRay v1.6.2 operator policy permits 0.2 CPU so its single 100m pod can roll
once. Those two foreign-namespace ceilings total 1.8 CPU. This contract is
intended to fit beside django-ray-testing under its documented 50% host policy;
the other local profiles do not fit that envelope. The application namespace
also has a 9 GiB memory-limit ceiling, including a 6 GiB Ray-head
limit, while the operator namespace is capped at 1 GiB.
The head allowance was established for Ray 2.58 dashboard subprocess startup and
must be requalified for the Ray 2.60 baseline; a ready Ray
pod alone does not prove the Dashboard and Jobs services are available.

Rendered steady-state totals exclude the completed setup Job, the KubeRay
operator, the Kong controller/gateway, and Kubernetes/Docker overhead:

| Profile | `django-ray` pods | CPU requests | Memory requests | CPU limits | Memory limits |
|---|---:|---:|---:|---:|---:|
| Co-resident | 5 | 0.5 | 2,176 MiB | 1.45 | 8,832 MiB |
| Direct `kuberay-kind` | 11 | 3.3 | 5,056 MiB | 9.8 | 16,512 MiB |
| Heavier `kong-local` | 17 | 10.2 | 17,088 MiB | 27.3 | 38,528 MiB |

### 1. Install Operator + Deploy

```bash
# Preserve the live Secret and PVC data while foreground-removing only
# superseded sample workloads and routes. The context is mandatory.
make k8s-deploy-co-resident K8S_CONTEXT=docker-desktop

# Optional temporary loopback access.
make k8s-forward-web K8S_CONTEXT=docker-desktop

# Build app images, load them into kind, install/upgrade KubeRay, deploy overlay
make k8s-deploy-kuberay-kind K8S_CONTEXT=docker-desktop
```

The co-resident target pins the KubeRay chart and image tag to v1.6.2, applies
the bounded `kuberay-system` quota before the Helm upgrade, deletes only the
named full-profile Deployments, Services, routes, monitoring configuration, and
setup Job, and then applies the five-pod render. It requires an
explicit `docker-desktop` or `kind-<name>` context and passes that context to
every cluster command. On first install it requires separately prepared random
component Secrets; later transitions detect and preserve the complete live Secret set
instead of rendering credentials. The profile-managed application ConfigMap is
converged deliberately. The target never deletes the `django-ray` Namespace or
any PVC.

This is not a replacement for `k8s-final-gate`; deployment-sensitive changes
require an exact co-resident transition and smoke plus the guarded full-profile
gate described in the trigger matrix. Before applying the direct full profile,
the guarded gate and `k8s-deploy-kuberay-kind` explicitly remove the
co-resident application ResourceQuota and LimitRange that Kustomize omission
cannot prune. The Kong local target does the same before applying its larger
profile. All three preserve existing Secrets and render no credential values.

Local deployment targets replace the named `django-setup` Job before applying
the next profile because Kubernetes Job pod templates are immutable. This also
allows returning from co-resident to full while the completed setup Job still
exists. Replacement preserves the Namespace, component Secrets and PVCs. Each
setup PostgreSQL connection attempt has a two-second timeout before retrying;
the co-resident setup completion deadline remains 240 seconds.

The direct target leaves any existing Kong release and ingress routes untouched. It does not invoke
the Kong uninstall target because a release named `kong` in the `kong` namespace may belong to a
different local workload.

For the larger capacity profile, use the guarded target so the component Secrets, policy removal, image/operator prerequisites, and
explicit context remain part of one transition:

```bash
make k8s-deploy-kong-local K8S_CONTEXT=docker-desktop
```

Do not replace this target with a raw `kubectl apply -k k8s/overlays/kong-local`: the
credential-free render deliberately assumes separately provisioned live Secrets, and an existing
co-resident namespace must have its bounded application policy removed first.

`make k8s-uninstall-kong-local K8S_CONTEXT=docker-desktop` is an explicit, destructive cleanup for the conventional `kong`
release and the three sample ingress routes. Run it only after verifying that those resources were
installed for this project; switching to the direct profile never runs it automatically.

### 2. Check Status

```bash
make k8s-status
kubectl get raycluster -n django-ray
```

### 3. Cleanup

```bash
make k8s-delete-kuberay-kind
```

### Notes

- `django-ray:latest` is the ordinary iteration image for Django web, setup, and task-manager pods.
  The final gate replaces it with a unique source-bound tag.
- KubeRay head and worker pods deliberately use the pinned upstream `rayproject/ray` image. They do
  not use `django-ray-worker`; project code arrives through the shared RuntimeEnv archive. The
  custom Ray image remains relevant to the legacy/static deployment path.
- Default kind cluster name is `kind`. Override when needed:

```bash
make k8s-deploy-kuberay-kind K8S_CONTEXT=kind-my-kind KIND_CLUSTER_NAME=my-kind
```

## Architecture

```mermaid
%%{init: {"flowchart": {"curve": "linear"}} }%%
flowchart TD
    subgraph kube["Kubernetes Cluster"]
        postgres["PostgreSQL"]
        web["Django Web<br/>API/Admin"]
        worker["Django-Ray<br/>Worker"]

        subgraph ray["Ray Cluster"]
            head["Ray Head<br/>Dashboard"]
            ray_worker_1["Ray Worker"]
            ray_worker_2["Ray Worker"]
        end

        web <--> postgres
        worker <--> postgres
        web --> head
        worker --> head
        head --> ray_worker_1
        head --> ray_worker_2
    end
```

## Components

### PostgreSQL

Database for Django and task metadata.

```yaml
# k8s/base/postgres.yaml
resources:
  requests:
    memory: "256Mi"
    cpu: "100m"
  limits:
    memory: "512Mi"
    cpu: "500m"
```

### Django Web

Web application and API server.

```yaml
# k8s/base/django-web.yaml
replicas: 1
resources:
  requests:
    memory: "256Mi"
    cpu: "100m"
  limits:
    memory: "512Mi"
    cpu: "500m"
```

### Django-Ray Worker

Task processor that submits to Ray.

```yaml
# k8s/base/django-ray-worker.yaml
env:
  - name: RAY_ADDRESS
    value: "ray://ray-head-svc:10001"
  - name: DJANGO_RAY_CONCURRENCY
    value: "40"
```

### Ray Cluster

Ray head and worker nodes.

```yaml
# k8s/base/ray-cluster.yaml
# Ray Head
resources:
  requests:
    memory: "8Gi"
    cpu: "2"
  limits:
    memory: "12Gi"
    cpu: "4"

# Ray Workers (replicas: 2)
resources:
  requests:
    memory: "8Gi"
    cpu: "2"
  limits:
    memory: "12Gi"
    cpu: "4"
```

## Scaling

### Scale Ray Workers

```bash
kubectl scale deployment/ray-worker --replicas=4 -n django-ray
```

### Scale Django Web

```bash
kubectl scale deployment/django-web --replicas=3 -n django-ray
```

### Adjust Worker Concurrency

```bash
kubectl set env deployment/django-ray-worker DJANGO_RAY_CONCURRENCY=100 -n django-ray
```

## Configuration

### Environment Variables

Set via ConfigMap:

```yaml
# k8s/base/configmap.yaml
data:
  DJANGO_DEPLOYMENT_MODE: "production"
  DJANGO_DEBUG: "False"
  DJANGO_ALLOWED_HOSTS: "django-ray.example.com"
  DATABASE_ENGINE: "django.db.backends.postgresql"
  DATABASE_HOST: "postgres-svc"
```

If the public application host differs, patch `DJANGO_ALLOWED_HOSTS` and the web readiness and
liveness probe `Host` headers together in the same environment-specific deployment design.

`DJANGO_DEPLOYMENT_MODE=production` selects fail-closed Django settings validation in the bundled
testproject. It does not assert that a manifest, image, credential layout, storage path, or network
topology is production-ready.

### Secrets

Use the [local credential preparation helper](local-credentials.md). No Secret resource or reusable
credential is checked in. Eight separately provisioned Secrets deliver explicit keys to their
consumers. The web-only operator token, web-only demo token, setup-only bootstrap, and monitoring
credentials are absent from Ray pods, and `DJANGO_SECRET_KEY` is withheld from both
static and KubeRay Ray head/worker containers. Generic execution still needs application
database credentials in this evaluation topology. A production design requires independently
reviewed service identities, delivery, rotation, and task isolation.

For durable RuntimeEnv snapshot encryption, use a dedicated key stored through the external secret
manager and map it into `RUNTIME_ENV_ENCRYPTION_KEYS` only in Django processes that enqueue, retry,
inspect, or execute durable tasks. Do not add that key to the runtime Secret delivered to Ray nodes; they
do not need the database-encryption key.

The local `kuberay-kind` overlay deliberately exercises the lower-configuration
`django-secret` fallback instead. It patches
`DJANGO_RAY_RUNTIME_ENV_STORAGE_MODE=encrypted`,
`DJANGO_RAY_RUNTIME_ENV_ENCRYPTION_ACTIVE_KEY=django-secret`, and
`DJANGO_RAY_RUNTIME_ENV_ENCRYPTION_DJANGO_SECRET_FALLBACK=true` directly onto
`django-web` and the default, synchronous, ML, and Ray Job task-manager containers.
Those selectors are not placed in the shared ConfigMap or Ray pod specifications.
The base and other overlays therefore keep plaintext writes unless they opt in
explicitly.
This local fallback validates encryption behavior on Django web and task-manager pods
without delivering `DJANGO_SECRET_KEY` to Ray head or worker pods. Even so, a production
deployment gets the cleanest separation between Django signing-key rotation and durable
task retention when a dedicated RuntimeEnv key is delivered exclusively to the Django
application processes that need it.
See [Runtime Environments](../runtime-environments.md#encrypt-durable-snapshots) for
the reader-first rollout, key-retention requirements, and downgrade boundary.

Before routing traffic to the service, run Django's deployment checks with the same ConfigMap
and Secret values used by the web pod:

```bash
kubectl exec -n django-ray deploy/django-web -- \
  python testproject/manage.py check --deploy
```

The `/api/livez`, `/api/readyz`, and `/api/health` endpoints intentionally do not require a
token, so the Kubernetes probes can remain unauthenticated. `/api/metrics`, task submission,
task results, logs, arguments, and workflow-observability routes are protected.

## Local Evaluation Overlays

### Development (default)

```bash
kubectl apply -k k8s/overlays/dev
```

- Lower resource limits
- Single replicas
- Debug enabled

### Local (high resources)

```bash
kubectl apply -k k8s/overlays/local
```

- Higher resource limits
- Optimized for powerful machines

### TLS Enabled

```bash
# Generate certificates first
./scripts/generate-ray-tls-certs.sh

# Deploy with TLS
kubectl apply -k k8s/overlays/dev-tls
```

See [TLS Configuration](tls.md) for details.

## Monitoring

### View Logs

```bash
# Django web
kubectl logs -n django-ray -l app=django-ray,component=web -c django-web --prefix -f

# Django task managers claim durable rows and submit cluster-mode work
kubectl logs -n django-ray -l app=django-ray,component=worker -c django-ray-worker --prefix -f --max-log-requests=8

# Ray execution and coordination processes
kubectl logs -n django-ray -l app=ray,component=head -c ray-head --prefix -f
kubectl logs -n django-ray -l app=ray,component=worker -c ray-worker --prefix -f --max-log-requests=8
```

Do not use `component=worker` without the `app` label: both Django task
managers and Ray execution pods use that component name.

### Check Task Stats

```bash
kubectl exec -n django-ray deployment/django-web -- \
  python testproject/manage.py shell -c "
from django_ray.models import RayTaskExecution, TaskState
for state in TaskState:
    count = RayTaskExecution.objects.filter(state=state).count()
    print(f'{state}: {count}')
"
```

### Monitoring versions and upgrades

The bundled manifests pin Prometheus 3.13.4 and Grafana 12.4.12 by multi-platform
image digest. Prometheus 3.13 is an [upstream LTS line](https://prometheus.io/docs/introduction/release-cycle/)
supported through July 2027; Grafana 12.4 has
[extended patch support](https://grafana.com/docs/grafana/latest/upgrade-guide/when-to-upgrade/)
through May 2027. Review upstream support and patch releases before each django-ray
release, resolve both the version and digest, and repeat the affected deployment
qualification when either image changes.

These replace the earlier bundled Prometheus 2.48 and Grafana 10.2 images.
Read the [Prometheus 3 migration guide](https://prometheus.io/docs/prometheus/latest/migration/)
and the [Grafana upgrade guides](https://grafana.com/docs/grafana/latest/upgrade-guide/)
before upgrading a customized deployment. Prometheus 3 requires a valid scrape
content type and changes some query semantics. Its TSDB cannot be read by the
previously bundled Prometheus 2.48. Take independent backups of persistent
monitoring data and Grafana configuration, plugins, and database before upgrading;
rollback to the old images requires restoring their compatible backups.

The bundled sample uses an ephemeral Prometheus data volume and does not persist
Grafana's database. Replacing these pods can discard collected history and
unprovisioned dashboards. File provisioning recreates the shipped overview; the
Ray dashboard importer runs once and then sleeps. Replacing only Grafana requires
rerunning that importer to restore the generated Ray dashboards. Before accepting
an image update, disposable qualification must verify both dashboard sources,
authenticated data-source queries, and exact scrape ownership. API import success
alone does not prove that legacy Ray panels render correctly in the browser.
This does not prove migration of an operator's persistent monitoring database or
plugins.

After replacing Grafana, rerun imports in the existing head's sidecar. This does
not restart Ray or task managers. Use the intended namespace and verify that
the selector identifies exactly one current head:

```bash
kubectl get pods -n django-ray -l app=ray,component=head
kubectl exec -n django-ray <verified-head-pod> -c dashboard-importer -- \
  python /scripts/import_dashboards.py --once
```

The one-shot command exits successfully only when every generated dashboard is
accepted with its expected identity. It uses the sidecar's existing Grafana
credentials; do not pass credentials on the command line. Imports overwrite
the generated Ray dashboards, so export operator edits to those dashboards first.
The default sidecar command still waits after its initial successful pass. Each
pass permits at most 32 dashboards of 2 MiB each, 64 KiB import responses, and
ten-second HTTP socket timeouts. Readiness and dashboard discovery each retry at
most 30 times; these are finite retries, not an overall wall-clock deadline.

### Prometheus Metrics

Metrics are available at `/api/metrics`:

```bash
curl -H "Authorization: Bearer $DJANGO_API_TOKEN" \
  http://localhost:30080/api/metrics
```

The bundled Prometheus deployment mounts only `DJANGO_METRICS_TOKEN` from the dedicated
`django-ray-metrics` Secret. That bearer credential authorizes only this scrape endpoint, and
cannot submit workloads or access operator routes. It does not receive `DJANGO_API_TOKEN`.

The scrape pools have separate ownership boundaries. `ray-head` and `ray-workers` collect
Ray's native process metrics from port 8080. `django-ray` collects the durable database
snapshot from the authenticated Django application endpoint. The `django_ray_worker`
task-manager processes do not run an HTTP server or a per-process metrics exporter; their
durable task and lease state is already represented by the application endpoint. Do not
scrape those pods at port 8000 unless the deployment adds a real, explicitly secured
exporter. When scraping multiple Ray clusters into one Prometheus and Grafana stack, attach
a distinct `ray_cluster` label per cluster rather than reusing the single-cluster sample
manifest unmodified; see
[Prometheus and Grafana per-cluster labeling](multi-cluster.md#prometheus-and-grafana-per-cluster-labeling).

After a fresh deployment, verify that each supported scrape pool has at least one healthy
target and that the removed `django-ray-worker` pool is absent:

```bash
make k8s-check-prometheus-targets
```

The check waits up to two minutes for Prometheus discovery to converge. Override
`K8S_PROMETHEUS_URL` for a non-default service address. When upgrading an existing
deployment after changing the Prometheus ConfigMap, reload or restart Prometheus before
running the check:

```bash
kubectl rollout restart deployment/prometheus -n django-ray
kubectl rollout status deployment/prometheus -n django-ray --timeout=180s
make k8s-check-prometheus-targets
```

## Troubleshooting

### Pods Not Starting

```bash
# Check pod status
kubectl get pods -n django-ray

# Check events
kubectl get events -n django-ray --sort-by='.lastTimestamp'

# Describe failing pod
kubectl describe pod <pod-name> -n django-ray
```

### Database Connection Issues

```bash
# Check PostgreSQL
kubectl logs -n django-ray deployment/postgres

# Test connection from web pod
kubectl exec -n django-ray deployment/django-web -- \
  python -c "import psycopg; print('OK')"
```

### Ray Connection Issues

```bash
# Check the KubeRay-managed head
kubectl logs -n django-ray -l app=ray,component=head -c ray-head --prefix

# Test Ray connection from a Django task manager
kubectl exec -n django-ray deployment/django-ray-worker -c django-ray-worker -- \
  python -c "import ray; ray.init('ray://ray-head-svc:10001'); print(ray.cluster_resources())"
```

The older `Deployment/ray-head` troubleshooting form applies only to the
legacy static manifests; the KubeRay path owns the head through
`RayCluster/ray`.

## Reference Architecture: KubeRay + S3/GCS External Storage

The checked-in overlays use `ReadWriteMany` (RWX) PVCs (`runtime-env-pvc` and
`payload-storage-pvc`) purely for single-cluster local evaluation. On cloud Kubernetes
clusters (EKS, GKE, Azure Kubernetes Service) where default StorageClasses support only
`ReadWriteOnce` (RWO), RWX PVCs stay `Pending` indefinitely and create an unnecessary
shared-filesystem blast radius across pods.

When designing your own independently operated KubeRay deployment, replace shared RWX
volumes with immutable artifacts and cloud object storage:

### 1. Storage namespace and credential separation

Use **two disjoint prefixes** (or separate buckets) with least-privilege workload
identities (IRSA / GKE Workload Identity / Azure Workload Identity):

| Workload | `inputs` prefix (`INPUT_STORAGE_*`) | `results` prefix (`RESULT_STORAGE_*`) | Django signing & DB encryption secrets |
|---|---|---|---|
| **Django Web** | Read / Write (spillover inputs) | Read (rehydrate `TaskResult.return_value`) | `DJANGO_SECRET_KEY`, `RUNTIME_ENV_ENCRYPTION_KEYS` |
| **Django-Ray Worker** (`django_ray_worker`) | Read / Write (rq2 request storage) | Read / Write (worker-side result offload) | `RUNTIME_ENV_ENCRYPTION_KEYS` (and app DB credentials) |
| **Scheduled Purge Jobs** (`django_ray_purge_*`) | Read / List / Delete (`inputs` only) | Read / Delete (`results` only) | App DB credentials only |
| **Ray Head & Worker Pods** (KubeRay `RayCluster`) | **Read-only** (`GetObject` / `HeadObject` only) | **Read / Write** (no delete required) | **None** — never mount `DJANGO_SECRET_KEY` or `RUNTIME_ENV_ENCRYPTION_KEYS` onto Ray compute pods |

!!! warning "Keep inputs read-only on Ray pods and never share one prefix"

    `INPUT_STORAGE_*` and `RESULT_STORAGE_*` MUST use distinct prefixes (validated at
    Django startup) because input retention may delete aged input objects independently of
    retained results. Granting Ray pods read-only access on `inputs` prevents compute
    tasks from modifying or deleting queued requests, while granting write access only on
    `results` avoids the read-only mount errors that occur when Ray executors spill results
    larger than `MAX_RESULT_SIZE_BYTES`.

### 2. Example Django configuration (S3 or GCS)

Install `django-ray[s3]` or `django-ray[gcs]` in your application and Ray images, deliver
application code through an immutable container image or content-addressed HTTPS/S3/GCS
`working_dir` archive, and configure disjoint prefixes:

```python
# Example S3 configuration (uses ambient IAM / IRSA credentials; never embed keys in URIs)
DJANGO_RAY = {
    "RAY_ADDRESS": "http://raycluster-head-svc.ray.svc.cluster.local:8265",
    "RUNNER": "ray_job",
    "DEFAULT_CONCURRENCY": 20,
    "WORKER_POLL_INTERVAL_SECONDS": 0.1,
    "WORKER_POLL_MAX_INTERVAL_SECONDS": 1.0,
    "INPUT_STORAGE_BACKEND": "s3",
    "INPUT_STORAGE_S3_BUCKET": "my-org-django-ray-prod",
    "INPUT_STORAGE_S3_PREFIX": "django-ray/inputs",
    "INPUT_STORAGE_S3_REGION": "us-east-1",
    "RESULT_STORAGE_BACKEND": "s3",
    "RESULT_STORAGE_S3_BUCKET": "my-org-django-ray-prod",
    "RESULT_STORAGE_S3_PREFIX": "django-ray/results",
    "RESULT_STORAGE_S3_REGION": "us-east-1",
    "RUNTIME_ENV_PROFILES": {
        "app": {
            "working_dir": "https://artifacts.example.com/myapp/releases/2026-11-27-abc123.zip",
            "env_vars": {
                "DJANGO_SETTINGS_MODULE": "myproject.settings.worker",
            },
        },
    },
    "DEFAULT_RUNTIME_ENV_PROFILE": "app",
}
```

For Google Cloud Storage, swap the storage keys to `"INPUT_STORAGE_BACKEND": "gcs"` /
`"RESULT_STORAGE_BACKEND": "gcs"` with `INPUT_STORAGE_GCS_BUCKET`,
`INPUT_STORAGE_GCS_PREFIX="django-ray/inputs"`, `RESULT_STORAGE_GCS_BUCKET`, and
`RESULT_STORAGE_GCS_PREFIX="django-ray/results"` using GKE Workload Identity.

### 3. Probes, graceful drain, and scheduled retention

- **Readiness probe**: run `django_ray_worker_ready --database default --queue <queue> --hostname $(POD_NAME) --json`
  on task-manager pods (never use it as a `livenessProbe`, so transient DB blips do not
  restart live managers).
- **Graceful shutdown & upgrades**: set `terminationGracePeriodSeconds` comfortably above
  your shutdown handoff budget. During coordinated maintenance windows on `0.9.0+`
  deployments, pause external producers and run
  `django_ray_worker --drain --drain-timeout-seconds 120` while existing workers are still
  running: `--drain` acts as a passive observer (it does not claim new tasks or block
  producers) and exits `0` once no `QUEUED`, `RUNNING`, or `CANCELLING` work remains across
  the deployment for the targeted queues. When upgrading from `0.8.0` or earlier, let the
  running `0.8.0` workers finish queued and in-flight work before stopping all writers (see
  the [0.8.0 to 0.9.0 upgrade guide](upgrading-from-0.8.md#coordinated-procedure)).
- **Scheduled CronJobs**: run bounded retention passes outside active request paths:
  - `python manage.py django_ray_purge_executions --older-than-days 30 --delete --until-empty --format json`
  - `python manage.py django_ray_purge_inputs --retention-days 30 --delete --until-empty --format json`
  - `python manage.py django_ray_cleanup_workflow_progress --delete --format json`

## Production Architecture Checklist

The repository does not ship a Helm chart, production overlay, or certified reference deployment.
Treat the following as design-review inputs, not as instructions to promote `k8s/base`:

1. **Ray lifecycle:** use KubeRay rather than the base's static Ray Deployments, and define operator,
   `RayCluster` or `RayService`, upgrade, failure-recovery, and rollback ownership.
2. **Immutable supply chain:** publish application, Ray, and RuntimeEnv artifacts under immutable
   digests or content identities; do not deploy mutable `latest` tags.
3. **Service identity and authorization:** replace the shared sample operator token and superuser
   path with workload identity and an application-appropriate user/session model. Keep the Ray
   Dashboard and control APIs private.
4. **Network security:** define TLS for external and Ray traffic, ingress policy, DNS, certificate
   rotation, NetworkPolicies, and any service-mesh boundary.
5. **Managed state and storage:** operate PostgreSQL, backups, restore tests, RuntimeEnv/object
   storage, and persistent volumes with explicit durability and availability targets.
6. **Scoped secrets:** use an external secret manager and component-scoped credentials with rotation
   and revocation procedures; the local helper is not a production secret manager.
7. **Resource policy:** set workload-derived requests, limits, quotas, autoscaling, node placement,
   disruption budgets, and tenant isolation rather than inheriting local sample values.
8. **Observability and operations:** define metrics, logs, traces, alerting, retention, audit access,
   on-call ownership, capacity signals, and tested backup restoration.
9. **Change safety:** make database migrations, application/Ray upgrades, compatibility checks,
   rollbacks, and disaster recovery explicit, separately invocable operations.

A future production reference requires its own threat model, least-privilege review, upgrade and
rollback contract, and clean-checkout evidence. That work is intentionally outside these samples.

## See Also

- [Docker Deployment](docker.md) - Running with Docker
- [TLS Configuration](tls.md) - Securing Ray communication
- [Configuration](../configuration.md) - All settings

