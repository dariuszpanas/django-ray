# Settings Reference

Complete reference for all django-ray settings.

Per-task execution timeouts are configured on the Django `TASKS` backend, not in
`DJANGO_RAY`. See [Defining Tasks](../tasks.md#per-task-timeouts) for the backend
option and mode-specific timeout behavior.

## DJANGO_RAY

All settings are configured under the `DJANGO_RAY` dictionary in your Django settings:

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "auto",
    "DEFAULT_CONCURRENCY": 10,
    # ... other settings
}
```

## Startup Validation Policy

django-ray validates settings on app startup and fails fast on invalid config.
This happens in `django_ray.apps.DjangoRayConfig.ready()`.

Validation is skipped only when:

- running one of: `migrate`, `makemigrations`, `showmigrations`, `collectstatic`
- `DJANGO_RAY_SKIP_VALIDATION` is set to `1`, `true`, or `yes`

`DJANGO_RAY_SKIP_VALIDATION` is an environment override, not a `DJANGO_RAY` key.

## Ray Connection

### RAY_ADDRESS

- **Type**: `str | None`
- **Default**: `"auto"`
- **Required**: Validated lazily when connecting to Ray (not required for `--sync`)

Ray cluster address. Defaults to `"auto"` for local Ray discovery, or set an explicit
cluster or Ray Jobs HTTP(S) address. Sync mode does not submit work to Ray and no longer
requires a Ray address during Django startup.

```python
# Local Ray (auto-detect)
"RAY_ADDRESS": "auto"

# Remote cluster
"RAY_ADDRESS": "ray://ray-head-svc:10001"
```

Short examples in this reference are individual dictionary entries to place inside
`DJANGO_RAY`; they are intentionally not standalone Python modules. Longer examples
show the complete dictionary.

### RAY_STATE_API_ADDRESS

- **Type**: `str | None`
- **Default**: `None`

Ray dashboard address used by the optional workflow-node state and log helpers.
Processes already initialized with Ray can leave this unset. A separate Django web
process normally needs the internal dashboard URL:

```python
"RAY_STATE_API_ADDRESS": "http://ray-head-svc:8265"
```

Ray's State API is live operational data rather than durable state. Queries may be
partial or stale, and logs from dead nodes are unavailable.

### RAY_STATE_API_TIMEOUT_SECONDS

- **Type**: `int`
- **Default**: `5`
- **Range**: `1` to `60`

Timeout applied independently to optional Ray state and log API requests.

### RAY_RUNTIME_ENV

- **Type**: `dict`
- **Default**: `{}`

Unnamed default Ray runtime environment. It is resolved and stored on each task
when no named profile is selected.

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "auto",
    "RAY_RUNTIME_ENV": {
        "pip": ["pandas", "numpy"],
        "env_vars": {"MY_VAR": "value"},
    },
}
```

### RUNTIME_ENV_PROFILES

- **Type**: `dict`
- **Default**: `{}`

Named Ray RuntimeEnv definitions. A direct profile is a RuntimeEnv dictionary. A
composed profile has `extends` and `runtime_env` keys. Profile inheritance merges
dictionaries and appends the `pip`, `uv`, `py_modules`, and `excludes` lists.

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "ray://ray-head-svc:10001",
    "RUNTIME_ENV_PROFILES": {
        "project": {
            "working_dir": "s3://deployments/myapp/7f3a2c1.zip",
            "pip": ["django>=6.0.8", "sqlparse>=0.6.0"],
        },
        "numpy": {
            "extends": "project",
            "runtime_env": {"pip": ["numpy==2.3.5"]},
        },
    },
}
```

### DEFAULT_RUNTIME_ENV_PROFILE

- **Type**: `str | None`
- **Default**: `None`

Profile selected when the task backend does not specify
`OPTIONS["RUNTIME_ENV_PROFILE"]`. The named profile must exist.

### RUNTIME_ENV_STORAGE_MODE

- **Type**: `str`
- **Default**: `"plaintext"`
- **Values**: `"plaintext"`, `"encrypted"`, or `"required"`

Selects the format for newly enqueued RuntimeEnv snapshots and the execution/retry
policy for retained snapshots:

- `plaintext` writes canonical plaintext JSON and accepts both supported formats.
- `encrypted` writes authenticated envelopes and accepts both supported formats.
- `required` writes authenticated envelopes and refuses plaintext in the execution
  and manual/automatic retry validation paths, before submission or retry history
  changes.

Both `encrypted` and `required` need `RUNTIME_ENV_ENCRYPTION_ACTIVE_KEY` to resolve
through the dedicated key ring or the explicit Django-secret fallback. Changing
the mode does not rewrite existing rows; encrypted rows still need their original
keys until rewrapped. The bounded `django_ray_runtime_env` maintenance command can
inspect plaintext and explicitly rewrite identified snapshots even in `required`
mode, without authorizing their execution.

Keep `plaintext` during the first dual-read and key-distribution stages of the
coordinated upgrade. Follow the [encrypted-write rollout](../runtime-environments.md#roll-out-encrypted-writes)
and the [maintenance and required-mode procedure](../runtime-environments.md#maintain-retained-snapshots-and-require-encryption)
before enforcing encryption across the stopped cohort. A successful current-table
check does not authorize retirement of keys needed by restorable backups.

### RUNTIME_ENV_ENCRYPTION_KEYS

- **Type**: `dict[str, str]`
- **Default**: `{}`

Dedicated AES-256-GCM key ring used to encrypt and decrypt RuntimeEnv snapshots.
Mapping keys are case-sensitive key IDs. Each value must be the unpadded canonical
base64url representation of exactly 32 random bytes.

Key IDs must start with a letter or number and contain at most 64 letters, numbers,
dots, underscores, or hyphens. The ID `django-secret` is reserved. Store values in a
secret manager or environment variable, not source control:

```python
import os


DJANGO_RAY = {
    "RAY_ADDRESS": "ray://ray-head-svc:10001",
    "RUNTIME_ENV_ENCRYPTION_KEYS": {
        "runtime-env-2026-01": os.environ["DJANGO_RAY_RUNTIME_ENV_KEY_2026_01"],
        "runtime-env-2025-10": os.environ["DJANGO_RAY_RUNTIME_ENV_KEY_2025_10"],
    },
    "RUNTIME_ENV_ENCRYPTION_ACTIVE_KEY": "runtime-env-2026-01",
    "RUNTIME_ENV_STORAGE_MODE": "encrypted",
}
```

Keep retired keys available to every reader while any durable row may still name
them. Key loss is not recoverable from the database envelope.

### RUNTIME_ENV_ENCRYPTION_ACTIVE_KEY

- **Type**: `str | None`
- **Default**: `None`

Key ID used for new encrypted writes. When configured, it must resolve to a key in
`RUNTIME_ENV_ENCRYPTION_KEYS` or to the reserved `django-secret` fallback. This is
validated even in plaintext mode so a staged rollout cannot silently retain an
unusable active key.

Changing the active key does not rewrap historical rows. Add the new key to every
reader first, then change this setting, and retain the old key until no row needs it.
Always give new dedicated key material a new key ID; never replace the bytes under an
existing dedicated ID.

### RUNTIME_ENV_ENCRYPTION_DJANGO_SECRET_FALLBACK

- **Type**: `bool`
- **Default**: `False`

Explicitly enables the reserved `django-secret` key ID. New writes derive a 32-byte
AES key from Django's current `SECRET_KEY` with HKDF-SHA256 and a versioned
django-ray domain context. Reads try the current key followed by
`SECRET_KEY_FALLBACKS`; fallback indexes are never stored in the envelope.

This mode is never selected automatically. To use it:

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "ray://ray-head-svc:10001",
    "RUNTIME_ENV_STORAGE_MODE": "encrypted",
    "RUNTIME_ENV_ENCRYPTION_ACTIVE_KEY": "django-secret",
    "RUNTIME_ENV_ENCRYPTION_DJANGO_SECRET_FALLBACK": True,
}
```

Prefer dedicated keys for production because Django signing-key and durable-task
retention schedules are often different. If this fallback is used, retain an old
`SECRET_KEY` in `SECRET_KEY_FALLBACKS` for as long as an encrypted RuntimeEnv row may
need it.

### WORKFLOW_PLAN_CODE_REVISION

- **Type**: `str | None`
- **Default**: `None`

Immutable, non-secret application build identity included in every effective workflow
plan. It is optional for the current local and dynamic-task baseline but required
before a future reusable strategy can accept the plan. Prefer a build revision,
verified archive digest, or immutable source revision. django-ray also fingerprints
directly imported callable module bytes; this setting supplies the deployment-wide and
transitive-dependency dimension that one module path cannot express. Values are
limited to 256 characters.

When omitted, django-ray checks `DJANGO_RAY_BUILD_REVISION`, `GIT_COMMIT`,
`SOURCE_VERSION`, and `K_REVISION` in that order. Independently, it reads
`DJANGO_RAY_IMAGE_DIGEST` as a bare `sha256:<64 hexadecimal digits>` container identity.
The build revision and container image digest are separate fingerprint inputs: finding
one never suppresses or substitutes for the other. A non-empty malformed image digest
fails plan materialization, and a digest that disagrees with an immutable Compiled Graph
deployment profile rejects reusable strategies. A missing deployment-wide build
revision does not block dynamic tasks, but adds
`UNRESOLVED_CODE_IDENTITY` and rejects reusable strategies. Direct callable-module
hashes alone cannot cover imported helpers, settings, templates, or other transitive
application dependencies.

### WORKFLOW_PLAN_TRUST_IDENTITY

- **Type**: `dict`
- **Default**: `{}`

Bounded non-secret identity for trust and credential-provider behavior that affects
safe actor or graph reuse. Only `trust_domain`, `credential_provider`,
`credential_profile`, `credential_revision`, `environment_revision`,
`scheduling_revision`, and `service_account_audience` are accepted; every value must
be a non-empty string of at most 256 characters.

Never put a token, password, private key, certificate, kubeconfig, or a digest of such
material here. `credential_revision` names the provider/profile contract. Token
rotation under the same contract is intentionally excluded from the plan, while a
provider or revision change invalidates prepared state.
`environment_revision` may cover ordinary environment or Conda variable values that
must not be represented individually; change it whenever any covered value changes.
`scheduling_revision` separately covers semantic Ray label selectors and fallback
placement constraints. An environment revision does not cover scheduling.

```python
"WORKFLOW_PLAN_TRUST_IDENTITY": {
    "trust_domain": "cluster:production",
    "credential_provider": "workload-identity",
    "credential_profile": "namespace-sync",
    "credential_revision": "provider-v3",
    "environment_revision": "namespace-sync-v8",
    "scheduling_revision": "placement-v2",
}
```

### TARGETS

- **Type**: `dict[str, dict]`
- **Default**: `{}`

Named Ray target definitions for multi-cluster environments. Each key must match
`^[a-z0-9][a-z0-9_.-]{0,63}$` and map to a dictionary with:

- `RAY_ADDRESS` (required): Ray cluster or Jobs HTTP(S) URI (`"auto"`, `host:port`,
  `ray://...`, `http://...`, or `https://...`).
- `DASHBOARD_URL` (optional): External HTTP(S) Ray Dashboard base URL, or `None` for
  headless clusters.
- `STATE_API_ADDRESS` (optional): Explicit HTTP(S) Ray State/Log API base URL.
- `HEADERS` (optional): Runtime-only mapping of HTTP headers (such as per-cluster bearer
  tokens or proxy headers) sent exclusively to that target. Credentials are never persisted
  to the database and are omitted from `repr()` output.
- `AUTH_TOKEN` (optional): Runtime-only Ray bearer token string formatted as
  `Authorization: Bearer <token>` on Job Submission, State API, and Log API requests for
  this target. Omitted from `repr()` output; mutually exclusive with `AUTH_TOKEN_PATH` and
  an explicit `Authorization` entry in `HEADERS`.
- `AUTH_TOKEN_PATH` (optional): Path to a file containing the target's Ray bearer token
  (trailing whitespace stripped). Read fresh on client creation and HTTP policy resolution
  so mounted Kubernetes/Vault secret rotations take effect immediately without restarting
  workers or web processes. Mutually exclusive with `AUTH_TOKEN` and an explicit
  `Authorization` entry in `HEADERS`.
- `TLS_VERIFY` (optional, default `True`): `True`, `False`, or a CA certificate bundle
  path. Setting `TLS_VERIFY=False` emits Django system check warning `django_ray.W004`.
- `WEIGHT` (optional, default `1`): Integer target weight in `1..10000` for smooth
  weighted load splitting within a priority tier.
- `PRIORITY` (optional, default `0`): Integer target priority tier in `-100..100`
  (lower values are preferred first, e.g. `0` primary before `10` failover).
- `STATE` (optional, default `"active"`): Target lifecycle state (`"active"` or
  `"draining"`). Targets marked `"draining"` are excluded from new pool selections while
  remaining usable for polling, cancellation, reconciliation, and live State/Log reads on
  already-submitted attempts.

Every configured `RAY_ADDRESS` and `STATE_API_ADDRESS` in `TARGETS` is automatically
registered in the trusted Ray address allowlist, and named targets use isolated HTTP
client pools and headers so ambient Ray tokens cannot bleed across clusters. Reference
named targets from a Django task backend via `TASKS[alias]["OPTIONS"]["RAY_TARGETS"]`
(mutually exclusive with `OPTIONS["RAY_ADDRESS"]`). See
[Multi-Cluster and Headless GPU Deployments](../deployment/multi-cluster.md) for
multi-cluster topologies, headless GPU boundaries, live draining, and Prometheus labeling.

```python
"TARGETS": {
    "gpu-a": {
        "RAY_ADDRESS": "https://ray-gpu-a.internal:8265",
        "DASHBOARD_URL": "https://ray-gpu-a.internal:8265",
        "HEADERS": {"Authorization": f"Bearer {os.environ['RAY_GPU_A_TOKEN']}"},
        "TLS_VERIFY": "/etc/ssl/certs/ray-gpu-a-ca.pem",
        "WEIGHT": 2,
        "PRIORITY": 0,
        "STATE": "active",
    },
}
```

### TARGET_FAILOVER_COOLDOWN_SECONDS

- **Type**: `float | int`
- **Default**: `30.0`
- **Range**: `0.0` to `3600.0`

Per-target circuit-breaker cooldown applied after a definite pre-submit transport failure
(`request_started == False`, such as connection refused, connect timeout, DNS failure, or
HTTP `502`/`503`/`504` before `submit_job` crosses the wire). Targets in cooldown are
skipped in favor of healthy active pool members; after the cooldown expires, one bounded
half-open probe is admitted at a time. Set to `0.0` to disable cooldown tracking.

### TARGET_FAILOVER_MAX_CANDIDATES

- **Type**: `int`
- **Default**: `4`
- **Range**: `1` to `32`

Maximum number of distinct active pool targets tried within a single submission attempt
during transparent pre-submit failover (`request_started == False`). Bounds per-attempt
work on large target pools.

### TARGET_FAILOVER_BUDGET_SECONDS

- **Type**: `float | int`
- **Default**: `15.0`
- **Range**: `0.5` to `300.0`

Between-candidate wall-clock budget in seconds for starting additional pre-submit failover
targets within one submission call. The deadline is checked before each subsequent
candidate; it does not preempt or shorten an in-flight HTTP request timeout (`5.0s` for
control pings and `RAY_JOB_SUBMISSION_TIMEOUT_SECONDS`, default `30.0s`, for `RuntimeEnv`
uploads), so a single stalled upload can exceed this budget before failover stops trying
further candidates and surfaces the latest transport failure for normal retry handling.

### ALLOWED_RAY_ADDRESSES

- **Type**: `list[str] | tuple[str, ...] | None`
- **Default**: `None`

Optional explicit allowlist of trusted Ray cluster or Jobs HTTP(S) addresses permitted
for remote Ray Job submissions and live dashboard/log queries. When `None`, the active
`RAY_ADDRESS` and task-backend alias addresses remain permitted. Configure an explicit
allowlist in multi-cluster or restricted environments to pin allowed remote targets:

```python
"ALLOWED_RAY_ADDRESSES": [
    "http://ray-head-svc:8265",
]
```

### ALLOWED_CALLABLE_MODULES

- **Type**: `list[str] | tuple[str, ...] | None`
- **Default**: `None`

Optional sequence of dotted Python module prefixes allowed when resolving task or
workflow callables (for example, `["myproject.workflows", "myorg.shared_tasks"]`).
When `None`, django-ray derives allowed module prefixes from your project's installed
applications in `INSTALLED_APPS`. Configure explicit prefixes when task or workflow
callables live outside `INSTALLED_APPS`:

```python
"ALLOWED_CALLABLE_MODULES": [
    "myproject.tasks",
    "myproject.workflows",
]
```

### REQUIRE_STRICT_NESTED_REQUEST

- **Type**: `bool`
- **Default**: `False`

Forces strict versioned nested-execution request verification for distributed workflow and
`distributed_map` leaf invocations even when no Ray Job strict-request configuration
(`RAY_JOB_CONFIG_JSON_ENV_VAR`) or `DJANGO_RAY_REQUIRE_STRICT_NESTED_REQUEST` environment
override is present. When `False`, strict verification is still enforced automatically
inside durable task execution contexts, under strict Ray Job configurations, or when
`DJANGO_RAY_ALLOW_LEGACY_NESTED_CALLABLES` is explicitly disabled (`0`, `false`, `no`,
`off`).

```python
"REQUIRE_STRICT_NESTED_REQUEST": True
```

## Concurrency

### DEFAULT_CONCURRENCY

- **Type**: `int`
- **Default**: `10`

Maximum number of concurrent tasks per worker.

```python
"DEFAULT_CONCURRENCY": 50
```

## Worker Polling

### WORKER_POLL_INTERVAL_SECONDS

- **Type**: `int | float` (booleans are rejected)
- **Default**: `0.1`
- **Allowed**: `0.01` to `10`

Base claim-query interval. Activity resets adaptive backoff to this value.

### WORKER_POLL_MAX_INTERVAL_SECONDS

- **Type**: `int | float` (booleans are rejected)
- **Default**: `1.0`
- **Allowed**: `0.01` to `60`, and greater than or equal to the base interval

Maximum delay between claim queries after consecutive empty polls. Bounded jitter can
shorten a particular delay but never extends it beyond this maximum. This setting does
not change Ray completion polling, heartbeat, reconciliation, timeout, or cancellation
schedules. Adaptive idle backoff is enabled by default (`0.1s` up to `1.0s`).

```python
"WORKER_POLL_INTERVAL_SECONDS": 0.1,
"WORKER_POLL_MAX_INTERVAL_SECONDS": 1.0,
```

### WORKER_CANCELLATION_INTERVAL_SECONDS

- **Type**: `int | float` (booleans are rejected)
- **Default**: `5.0`
- **Allowed**: `0.1` to `300`

Minimum interval in seconds between worker cancellation-sweep passes that pick up
`CANCELLING` executions for best-effort backend interruption. Lower values shorten
cancellation response latency; higher values reduce periodic database polling overhead.

```python
"WORKER_CANCELLATION_INTERVAL_SECONDS": 5.0
```

## Runner Selection

### RUNNER

- **Type**: `str`
- **Default**: `"ray_core"`
- **Allowed**: `"ray_core"`, `"ray_job"`

Default runner selection when no execution mode CLI flag is provided:

- `ray_core`: use Ray Core mode (default):
  - if `RAY_ADDRESS == "auto"` -> local mode
  - otherwise -> cluster mode using `RAY_ADDRESS`
- `ray_job`: use Ray Job Submission API mode.

CLI flags (`--sync`, `--local`, `--cluster=ADDRESS`, `--ray-job`) always take precedence.

## Retry Policy

### MAX_TASK_ATTEMPTS

- **Type**: `int`
- **Default**: `3`

Maximum number of attempts before marking a task as failed. Includes the initial attempt.

```python
"MAX_TASK_ATTEMPTS": 5  # Initial + 4 retries
```

### RETRY_BACKOFF_SECONDS

- **Type**: `int`
- **Default**: `60`
- **Allowed**: `0` to `3600`

Base delay in seconds between retry attempts. Uses exponential backoff:
- Attempt 2: `RETRY_BACKOFF_SECONDS * 1`
- Attempt 3: `RETRY_BACKOFF_SECONDS * 2`
- Attempt 4: `RETRY_BACKOFF_SECONDS * 4`

```python
"RETRY_BACKOFF_SECONDS": 120  # 2 minutes base delay
```

### RETRY_BACKOFF_JITTER_RATIO

- **Type**: `int | float` (booleans are rejected)
- **Default**: `0.1`
- **Allowed**: `0.0` to `1.0`

Bounded random downward jitter ratio applied to exponential retry delays to prevent
synchronized retry storms. At `0.0`, retry delays are deterministic; at the default
`0.1`, delays are sampled uniformly from `[(1 - ratio) * backoff, backoff]` (`-10%` to
`0%`; for example, `0.25` samples within `[-25%, 0%]`, never exceeding the computed
exponential backoff).

```python
"RETRY_BACKOFF_JITTER_RATIO": 0.25
```

### RETRY_EXCEPTION_DENYLIST

- **Type**: `list[str]`
- **Default**: `[]`

List of exception class names that should not be retried. Fully qualified dotted entries
(for example, `myapp.exceptions.PermanentError`) use exact module-and-name matching as
well as subclass matching when the exception class is importable; short names (for
example, `ValueError`) match by class name and subclasses.

```python
"RETRY_EXCEPTION_DENYLIST": [
    "ValueError",
    "KeyError",
    "myapp.exceptions.PermanentError",
]
```

## Reliability

### QUEUE_TIMEOUT_SECONDS

- **Type**: `int | None` (booleans are rejected)
- **Default**: `86400` (24 hours)
- **Allowed**: `1` to `2147483647`, or `None`

Maximum time that an execution may remain queued after it becomes eligible. django-ray
snapshots the effective value on every enqueue. The absolute deadline is the later of
enqueue time and `run_after`, plus this budget. A worker reaching that deadline records
terminal `EXPIRED` without submitting the task to Ray or automatically retrying it.
An explicit or automatic retry refreshes the deadline from the new eligibility time;
shutdown handoff of an unsubmitted claim does not.

A Django Tasks backend alias may override the process-wide value through
`OPTIONS["QUEUE_TIMEOUT_SECONDS"]`. Set it explicitly to `None` only for a deliberately
unlimited queue with idempotent tasks, backlog alerts, and an operator drain or discard
policy. See [Queue expiration](../tasks.md#queue-expiration) for backend examples and the
existing-backlog migration procedure.

### STUCK_TASK_TIMEOUT_SECONDS

- **Type**: `int`
- **Default**: `300` (5 minutes)

Time in seconds after which a running task with no updates is considered stuck and marked as LOST.

This timeout is evaluated from `last_heartbeat_at` (falling back to `started_at`).
That heartbeat can come from the worker lease path or from active task-monitor updates
while a worker is still reconciling in-flight Ray work.

For persisted Ray Job handles from inactive workers, `django-ray` first attempts to
reconcile or adopt the existing job before the stale task is marked `LOST` and routed
through retry handling.

```python
"STUCK_TASK_TIMEOUT_SECONDS": 600  # 10 minutes
```

### WORKER_LEASE_SECONDS

- **Type**: `int`
- **Default**: `60`
- **Allowed**: `1` to `86400`

Duration of worker lease for distributed coordination. Workers must renew their lease within this period.
`WORKER_HEARTBEAT_SECONDS` must be lower than this value.
All processes sharing the lease table must use the same duration, including workers on different
queues or backend aliases. See the [shared lease policy](../configuration.md#reliability).
The database authority is seeded to 60 seconds by migration 0028. Changing this setting
alone does not update that authority: configure both during a stopped cohort using
[`django_ray_lease_policy`](cli.md#django_ray_lease_policy).

```python
"WORKER_LEASE_SECONDS": 120
```

### WORKER_HEARTBEAT_SECONDS

- **Type**: `int`
- **Default**: `15`
- **Allowed**: `1` to `86400`, and less than `WORKER_LEASE_SECONDS`

Interval between worker heartbeats. Should be less than `WORKER_LEASE_SECONDS`.

This controls lease freshness for worker coordination. Task monitor heartbeats for
actively reconciled in-flight work are updated separately.

```python
"WORKER_HEARTBEAT_SECONDS": 30
```

### TASK_MONITOR_HEARTBEAT_SECONDS

- **Type**: `int`
- **Default**: `15`
- **Allowed**: `1` to `300`

Minimum interval between database heartbeat updates for in-flight Ray Core tasks.
Each update covers all tasks currently monitored by that worker. Status polling remains
non-blocking and frequent; this setting only throttles persistence writes.

Keep this value comfortably below `STUCK_TASK_TIMEOUT_SECONDS`.
Validation requires it to be strictly less than `STUCK_TASK_TIMEOUT_SECONDS`.

```python
"TASK_MONITOR_HEARTBEAT_SECONDS": 15
```

### WORKFLOW_PROGRESS_REPORTING_POLICY

- **Type**: `str`
- **Default**: `"full"`
- **Allowed**: `"full"`, `"terminal_only"`, or `"disabled"`

Default node-reporting policy for Ray-native workflow invocations. `"full"` preserves
the progress actor, per-node events, application progress, and bounded terminal
schema-v3 graph publication (without live `progress_data` database writes). A full-reporting leaf invocation holds at most one
outstanding application-progress acknowledgement plus one canonical latest-value
slot and makes at most one bounded terminal handoff/report. `STARTED`, `COMPLETED`,
`FAILED`, and other structural or lifecycle events are never coalesced. This is
acknowledgement-driven containment, not time-based sampling; no `sampled` policy is
available. `"terminal_only"` creates no progress actor, sends no node or
application-progress RPCs, and writes no `progress_data`; it makes one best-effort
fenced schema-v3 summary publication when the durable workflow succeeds or fails.
That summary has `OMITTED_BY_POLICY` detail and creates no topology or node-detail
rows. `"disabled"` uses the same actor-free path without the terminal summary attempt.
Neither actor-free policy disables task claiming, result/error persistence, retry and
cancellation fencing, or task-monitor heartbeats.

Call `WorkflowSignature.with_progress_reporting(policy).run(...)` to override this
setting for one invocation. The fluent configuration keeps package execution options
separate from keyword arguments forwarded to the root application callable.

```python
"WORKFLOW_PROGRESS_REPORTING_POLICY": "terminal_only"
```

### Removed workflow publisher setting {#workflow_progress_schema_v3_pilot}

Delete `WORKFLOW_PROGRESS_SCHEMA_V3_PILOT` from `DJANGO_RAY`, including an explicit `False`.
Configuration validation rejects it with migration guidance. Choose
`WORKFLOW_PROGRESS_REPORTING_POLICY` instead: `full` requests bounded terminal
workflow graphs, `terminal_only` retains a terminal summary without graph detail,
and `disabled` retains no workflow reporting data.

Full reporting uses the same bounded terminal publication path in the package and
the bundled testproject. It does not stream live graph updates or maintain a
parallel schema-v2 snapshot writer. Historical schema-v2 and schema-v3 data remains
readable; missing historical graphs are not reconstructed.

The initial terminal graph profile has these limits:

| Evidence | Maximum items | Maximum encoded bytes | Maximum decoded bytes |
|---|---:|---:|---:|
| Topology nodes | 512 | 2 MiB for all topology | 2 MiB for all topology |
| Topology edges | 2,048 | 2 MiB for all topology | 2 MiB for all topology |
| Node detail | 512 | 1 MiB | 1 MiB |
| Combined topology and detail | — | 4 MiB | 4 MiB |

Admission applies over the workflow lifetime; finishing nodes does not replenish
it. Exceeding the node or edge limit preserves the application outcome and reports
`LIMIT_EXCEEDED` without presenting a partial graph as complete. Publication is
best effort and fenced to the exact task, attempt, execution generation and run.
Storage failure, invalid evidence or a lost ownership fence cannot justify
replaying application work to recover a graph.

Remove the sample's old `DJANGO_RAY_WORKFLOW_PROGRESS_SCHEMA_V3_PILOT` environment
variable as well; the testproject no longer reads it. Validate the selected
reporting policy and actual terminal Admin/API behavior during the coordinated
upgrade. The implementation's Linux and deployed acceptance remains required before
release; an enabled setting or successful task alone is not graph qualification.

#### Temporary storage for full workflow publication

The default small terminal publisher prepares admitted graphs in memory and does
not acquire a SQLite workspace. The general large-topology preparation tools use a
private SQLite workspace whose temporary parent must have safe ownership and permissions. A worker-owned private directory with mode `0700` satisfies
that check; a root-owned shared directory needs the sticky bit, as with a conventional
mode-`1777` `/tmp`.

A Kubernetes `emptyDir` mounted at `/tmp` with `fsGroup` can instead be root-owned and
mode `2777`. That is not sticky storage, and the publisher refuses it. The workflow can
still succeed if an independently selected preparation tool refuses its workspace.
A `publication_failed` warning can have other causes; it does not identify a
permissions failure in the default in-memory path.

For a non-root Ray deployment, initialize a private directory on the existing writable
scratch volume before Ray starts. Run the init container as the same UID as the Ray
container, with the same scratch mount, on both head and worker Pod templates. For a
fresh volume, its initialization commands can be:

```sh
mkdir -m 0700 /tmp/django-ray-workflow
chmod 0700 /tmp/django-ray-workflow
```

The explicit `chmod` clears any setgid bit inherited from the volume directory. Set
`TMPDIR=/tmp/django-ray-workflow` in the **Ray containers' environment**, before their
Python processes start. Exporting it only inside an init container does not configure
the Ray containers. Keep the directory writable by the Ray UID and account for its
storage within the Pod's existing scratch limit. This prepares storage; it does not
enable the publisher, backfill history, or qualify concurrent publication.

### WORKFLOW_PROGRESS_FLUSH_SECONDS

- **Type**: `int`
- **Default**: `1`
- **Allowed**: `1` to `300`

Minimum interval between coordinator reads of the full-reporting collector snapshot.
Terminal completion bypasses this interval. This setting neither writes live progress
to the database nor enables a live graph. It is not a sampling or producer-backpressure
interval and does not limit physical Ray mailbox memory. Publication remains fenced
to the task attempt, execution generation, lifecycle state and workflow run ID.

```python
"WORKFLOW_PROGRESS_FLUSH_SECONDS": 1
```

### WORKFLOW_PROGRESS_TERMINAL_FLUSH_TIMEOUT_SECONDS

- **Type**: `int`
- **Default**: `15`
- **Allowed**: `1` to `60`

Total deadline for the final full-reporting snapshot after a Ray-native workflow
finishes. The coordinator keeps polling one pending actor request while a newly
scheduled progress actor starts or drains leaf events. If no snapshot becomes
available before the deadline, task execution remains unaffected and a structured
warning records the unavailable producer.

```python
"WORKFLOW_PROGRESS_TERMINAL_FLUSH_TIMEOUT_SECONDS": 15
```

### WORKFLOW_PROGRESS_DETAIL_RETENTION_DAYS

- **Type**: `int` (booleans are rejected)
- **Default**: `7`
- **Allowed**: `0` to `30`

Number of whole days to retain terminal workflow topology and node detail. A value of
`0` makes terminal detail eligible for cleanup as soon as the terminal state is durably
archived; cleanup is still a separate operation. Active current detail is never made
eligible by this setting. The bounded terminal summary stored with the task attempt
follows task-attempt retention and remains available after detail expires.

```python
"WORKFLOW_PROGRESS_DETAIL_RETENTION_DAYS": 7
```

## Admin Presentation

### TASK_ATTEMPT_ADMIN_MODE

- **Type**: `str`
- **Default**: `"inline"`
- **Values**: `"inline"`, `"standalone"`, or `"both"`

Controls where immutable `TaskAttempt` history is presented in Django admin:

- `inline` shows ordered contextual history on an existing `RayTaskExecution` change
  page and hides the top-level `TaskAttempt` entry from the app index.
- `standalone` retains the independent attempt changelist and does not add the
  contextual inline.
- `both` provides both presentations.

The mode is read at request time. `TaskAttempt` stays registered in every mode, so
authorized changelist/detail URLs and existing bookmarks remain valid even when
top-level navigation is hidden. Changing the mode never grants or revokes access.

The inline shows attempt number, state, start/finish times, and a redacted error
preview capped at 512 characters. An oversized message is replaced by a fixed prompt
to open the bounded detail view. Tracebacks, results, result references, and workflow
summaries are not selected or rendered by the inline.

A caller must be authorized to view the parent execution and must also have global
`view_taskattempt` or `change_taskattempt` permission before Django renders the
inline. Object-specific child permission is checked on direct attempt detail
requests; it is not evaluated once per inline row because the generic Django inline
has no queryset-level object-permission contract.

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "auto",
    "TASK_ATTEMPT_ADMIN_MODE": "both",
}
```

A fully custom `AdminSite` may replace the package presentation, but it then owns its
permission, redaction, and query-bounding behavior. Register both
`RayTaskExecution` and `TaskAttempt` on the same site when using the package inline,
otherwise Django cannot resolve its stock attempt-detail link.

### Unredacted task diagnostics

Here, "unredacted" means that configured name-pattern redaction is bypassed. The
response is not raw or unbounded: terminal normalization, SQL field gates, HTML
escaping, and the rendered-response ceiling still apply.

The ordinary execution and attempt detail pages always apply the built-in redaction
patterns plus `REDACT_PATTERNS`. Redaction is the safe default for every Admin reader;
there is no setting that globally disables the built-in patterns on those pages.

Migration `0017_raytaskexecution_sensitive_data_permission` adds the explicit
`django_ray.view_sensitive_task_data` permission. A user who has that permission and
the ordinary view permission for the requested object sees a **Sensitive data** action
on its detail page. Superusers satisfy both checks. The action opens a
separate GET-only, non-cacheable page; the ordinary detail never embeds raw values in
hidden HTML, JavaScript, or data attributes.

For an execution, the allowlist is arguments, keyword arguments, input reference,
result, result reference, cancellation error, error, and traceback. For an archived attempt, the page
combines the owning execution's original arguments, keyword arguments, and input
reference with that exact attempt's result, result reference, error, and traceback.
It never exposes RuntimeEnv snapshots, completion envelopes, workflow progress,
arbitrary serialization, or task logs. Each selected database value is gated by a
64 KiB UTF-8 byte limit before it enters Python, and the rendered response has a
4 MiB safety ceiling. HTML remains autoescaped.

Grant the permission to a tightly controlled incident-response or task-operator group
rather than every staff account:

```python
from django.contrib.auth.models import Group, Permission

permission = Permission.objects.get(
    content_type__app_label="django_ray",
    codename="view_sensitive_task_data",
)
operators = Group.objects.get(name="Task incident responders")
operators.permissions.add(permission)

# Revoke the global grant when the role no longer needs it.
operators.permissions.remove(permission)
```

An object-permission backend may instead grant
`django_ray.view_sensitive_task_data` on one owning `RayTaskExecution`. Direct attempt
access evaluates that sensitive grant against the parent execution and evaluates the
ordinary `view_taskattempt` grant against the attempt. Django's built-in model backend
does not implement object permissions, so tenant-scoped deployments need an
object-permission backend or a custom `AdminSite` policy. `RayTaskExecution` currently
has no user-owner field, and `claimed_by_worker` is runtime worker identity rather than
task ownership; do not treat it as authorization data.

## Durable Inputs

### MAX_INLINE_INPUT_SIZE_BYTES

- **Type**: `int | None`
- **Default**: `None`
- **Allowed**: `1024` through `104857600` bytes, or `None`

Maximum UTF-8 byte size of the combined, versioned input envelope to keep inline.
`None` disables spillover and preserves the legacy `args_json`/`kwargs_json` behavior.
Enabling a threshold requires a retrievable `INPUT_STORAGE_BACKEND`.

```python
"MAX_INLINE_INPUT_SIZE_BYTES": 1024 * 1024
```

### INPUT_STORAGE_BACKEND

- **Type**: `str | None`
- **Default**: `None`
- **Allowed**: `"filesystem"`, `"s3"`, `"gcs"`, or `None`

Backend used for inputs larger than `MAX_INLINE_INPUT_SIZE_BYTES` and for every rq2 Ray
Job execution request. Digest-only storage is not supported because a worker or Ray Job
driver must recover the canonical bytes. The setting may remain `None` for synchronous
and Ray Core workers while spillover is disabled. A Ray Job task-manager command
validates a retrievable backend before it creates a lease or claims work; control-only
reconciliation remains available without submission storage so released jobs can drain.

### INPUT_STORAGE_FILESYSTEM_PATH

- **Type**: `str | None`
- **Default**: `None`
- **Required when**: `INPUT_STORAGE_BACKEND == "filesystem"`

Root for content-addressed task-input and Ray Job request envelopes. Use a shared volume
for multi-host task managers; rq2 drivers must mount the same root read-only or otherwise
have equivalent read access.

```python
"INPUT_STORAGE_FILESYSTEM_PATH": "/var/lib/django-ray/inputs"
```

### INPUT_STORAGE_S3_BUCKET

- **Type**: `str | None`
- **Default**: `None`
- **Required when**: `INPUT_STORAGE_BACKEND == "s3"`

S3 or S3-compatible bucket for durable task-input and Ray Job request envelopes.

### INPUT_STORAGE_S3_PREFIX

- **Type**: `str`
- **Default**: `"django-ray/inputs"`

Authorized object-key prefix for task-input and Ray Job request payloads.

### INPUT_STORAGE_S3_REGION

- **Type**: `str | None`
- **Default**: `None`

Optional region passed to the S3 client.

### INPUT_STORAGE_S3_ENDPOINT_URL

- **Type**: `str | None`
- **Default**: `None`

Optional endpoint for an S3-compatible provider such as MinIO.

### INPUT_STORAGE_GCS_BUCKET

- **Type**: `str | None`
- **Default**: `None`
- **Required when**: `INPUT_STORAGE_BACKEND == "gcs"`

Google Cloud Storage bucket for durable task-input and Ray Job request envelopes.

### INPUT_STORAGE_GCS_PREFIX

- **Type**: `str`
- **Default**: `"django-ray/inputs"`

Authorized object-key prefix for task-input and Ray Job request payloads.

See [Durable Input Storage](input-storage.md) for backend dependencies, execution
validation, rollout ordering, retry behavior, and safe cleanup.

## Results

### MAX_RESULT_SIZE_BYTES

- **Type**: `int`
- **Default**: `1048576` (1 MB)

Maximum size of task results to store inline in `result_data`.
When exceeded, django-ray stores a compact pointer in `result_reference`
and leaves `result_data` empty according to `RESULT_STORAGE_BACKEND`.

```python
"MAX_RESULT_SIZE_BYTES": 10 * 1024 * 1024  # 10 MB
```

### RESULT_STORAGE_BACKEND

- **Type**: `str`
- **Default**: `"digest"`
- **Allowed**: `"digest"`, `"filesystem"`, `"s3"`, `"gcs"`

Backend used when result payload exceeds `MAX_RESULT_SIZE_BYTES`.

- `digest`: store a deterministic digest pointer only (no external payload persistence).
- `filesystem`: persist oversized payload to disk and store a reference pointer.
- `s3`: persist oversized payload to S3/object storage and store a `s3://...` reference pointer.
- `gcs`: persist oversized payload to Google Cloud Storage and store a `gs://...` reference pointer.

`RayTaskBackend.get_result()` can rehydrate oversized results from `filesystem`, `s3`,
and `gcs` references when the reading process has matching storage configuration and
credentials. `digest` references remain retrieval metadata only: accessing
`TaskResult.return_value` raises `ResultUnavailableError` instead of returning `None`.

Install extras:

- `pip install "django-ray[s3]"` for S3 SDK dependency.
- `pip install "django-ray[gcs]"` for GCS SDK dependency.
- `pip install "django-ray[object-storage]"` for both.

```python
"RESULT_STORAGE_BACKEND": "filesystem"
```

### RESULT_STORAGE_FILESYSTEM_PATH

- **Type**: `str | None`
- **Default**: `None`
- **Required when**: `RESULT_STORAGE_BACKEND == "filesystem"`

Filesystem root used by the `filesystem` backend for oversized result payloads.
In multi-worker setups, use a shared volume if retrieval may happen on a different worker.

```python
"RESULT_STORAGE_FILESYSTEM_PATH": "/var/lib/django-ray/results"
```

### RESULT_STORAGE_S3_BUCKET

- **Type**: `str | None`
- **Default**: `None`
- **Required when**: `RESULT_STORAGE_BACKEND == "s3"`

S3 bucket name used for oversized result payload storage.

```python
"RESULT_STORAGE_S3_BUCKET": "my-django-ray-results"
```

### RESULT_STORAGE_S3_PREFIX

- **Type**: `str`
- **Default**: `"django-ray/results"`

Object key prefix used by S3 backend.

```python
"RESULT_STORAGE_S3_PREFIX": "prod/django-ray/results"
```

### RESULT_STORAGE_S3_REGION

- **Type**: `str | None`
- **Default**: `None`

Optional S3 region passed when creating the S3 client.

```python
"RESULT_STORAGE_S3_REGION": "us-east-1"
```

### RESULT_STORAGE_S3_ENDPOINT_URL

- **Type**: `str | None`
- **Default**: `None`

Optional endpoint URL for S3-compatible providers (for example MinIO).

```python
"RESULT_STORAGE_S3_ENDPOINT_URL": "https://minio.internal:9000"
```

### RESULT_STORAGE_GCS_BUCKET

- **Type**: `str | None`
- **Default**: `None`
- **Required when**: `RESULT_STORAGE_BACKEND == "gcs"`

Google Cloud Storage bucket used for oversized result payload storage.

```python
"RESULT_STORAGE_GCS_BUCKET": "my-django-ray-results"
```

### RESULT_STORAGE_GCS_PREFIX

- **Type**: `str`
- **Default**: `"django-ray/results"`

Object key prefix used by GCS backend.

```python
"RESULT_STORAGE_GCS_PREFIX": "prod/django-ray/results"
```

## Operational Redaction

### REDACT_PATTERNS

- **Type**: `str | sequence[str] | None`
- **Default**: `None` (built-in patterns are enabled)

Bounded pattern expressions used to redact sensitive mapping keys and matching string
values in structured logs, Ray observability responses, the sample operational
API, and Django admin task details. A configured string or sequence extends the
built-in patterns for common names such as `password`, `secret`, `token`,
`authorization`, and `private_key`.
Sensitive mapping keys are emitted only as the fixed `<redacted>` marker with a
`[REDACTED]` value; marker and normalized-key collisions fail closed.

These patterns still govern the ordinary Admin detail. The separately authorized
[unredacted task diagnostics](#unredacted-task-diagnostics) page deliberately bypasses
display redaction only for its fixed field allowlist; use the permission boundary when
debugging requires the stored value instead of weakening the global redaction policy.

Matching is case-insensitive substring search. Supported syntax is literals and escaped
literals, `.`, positive/negated character classes and ranges, capturing/noncapturing
groups, alternation, `?`, `*`, `+`, bounded or open numeric repetition, and the
single-character classes `\d`, `\D`, `\s`, `\S`, `\w`, and `\W`. Startup rejects
zero-width anchors/boundaries, lookaround, backreferences, inline flags,
named/conditional/atomic groups, possessive quantifiers, and expressions which can match
empty text. Direct helper arguments use the same contract.

Limits are 64 configured entries, 256 UTF-8 bytes per source, and 4,096 configured
source bytes. Built-ins do not consume those configured allowances. The complete program
is limited to 80 expressions, 8,192 source bytes, 512 states per expression, 2,048 states
in aggregate, numeric repeat bounds through 128, and group depth 32. One root value shares
a 250,000-unit matcher ceiling across all terminal representations and nested members.
Structured roots also admit at most 4,096 visited items and 65,536 aggregate characters
across string keys and values. Work or input-limit exhaustion returns a type-compatible
`[REDACTED]` projection; unsupported configuration raises `ImproperlyConfigured` during
startup without echoing or chaining the rejected source.

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "auto",
    "REDACT_PATTERNS": [r"customer[_-]?email", r"access[_-]?token"],
}
```

Run `python manage.py check` with deployment settings during upgrade. Rewrite rejected
anchors or boundaries as consuming markers, expand a backreference/lookaround into
bounded alternatives, or keep richer classification in application code.

Successful task logs use a fixed success marker and do not traverse or print the
return value for status metadata. The completion envelope is persisted through
the database channel and is not printed to Ray stdout. Redaction does not encrypt
task data or protect direct application `print()` calls; secure the database,
result backend, admin, API, and Ray dashboard separately.

## Observability & Tracing

### METRICS_CACHE_TTL_SECONDS

- **Type**: `int | float` (booleans are rejected)
- **Default**: `5.0`
- **Allowed**: `0.0` to `300.0` (`0.0` disables caching)

Time-to-live in seconds for the in-process snapshot cache used by
`django_ray.metrics.render_prometheus_metrics()`. Caching avoids repeating aggregate
database queries when Prometheus scrapes at short intervals. Set to `0.0` to bypass
caching (for example, in deterministic unit tests).

```python
"METRICS_CACHE_TTL_SECONDS": 5.0
```

### TRACING_ENABLED

- **Type**: `bool`
- **Default**: `False`

Opt-in switch enabling `django_ray.tracing.emit_task_lifecycle_span()` at task enqueue,
execution start, and terminal persistence boundaries. Install `django-ray[otel]` (or
register a custom `TracerProtocol` via `configure_task_tracing()`) and configure an
OpenTelemetry `TracerProvider` to export spans. See
[Observability — Tracing](../observability.md#tracing-helpers-and-integration-boundary).

```python
"TRACING_ENABLED": True
```

### TRACING_SAMPLE_RATE

- **Type**: `int | float` (booleans are rejected)
- **Default**: `1.0`
- **Allowed**: `0.0` to `1.0`

Sampling ratio applied by `TaskTracingCoordinator` when `TRACING_ENABLED` is `True`.
`1.0` records every eligible task lifecycle span; `0.0` drops all spans.

```python
"TRACING_SAMPLE_RATE": 0.25
```

### TRACING_MAX_WORKFLOW_NODE_SPANS

- **Type**: `int` (booleans are rejected)
- **Default**: `100`
- **Allowed**: `0` to `256`

Maximum number of child workflow node spans emitted per `trace_workflow_execution()`
call. Bounds trace cardinality on large workflow fan-outs while preserving outer
workflow spans.

```python
"TRACING_MAX_WORKFLOW_NODE_SPANS": 100
```

## Django Settings

These settings are configured directly in Django settings, not in `DJANGO_RAY`
(`RAY_DASHBOARD_URL` also falls back to `DJANGO_RAY["RAY_DASHBOARD_URL"]` if set there):

### RAY_DASHBOARD_URL

- **Type**: `str`
- **Default**: unset (Admin shows a configuration message instead of a link)

Browser-facing HTTP(S) URL of the Ray Dashboard. Used by Django Admin to generate deep links
to tasks. This must be reachable from the operator's browser, independently of the internal
Ray Client or Jobs API address used by workers. Credentials, query strings and fragments are
not accepted; use an authenticated proxy for remote access. A base path and trailing slash
are supported, provided the proxy serves the dashboard correctly at that path.

The installed package reads this Django setting, not the environment directly. Wire an
environment variable explicitly in your application's settings:

```python
import os

RAY_DASHBOARD_URL = os.environ.get("RAY_DASHBOARD_URL")
```

Missing, empty or invalid values leave job identifiers visible without clickable links.
For named multi-cluster targets (`DJANGO_RAY["TARGETS"]`), Django Admin resolves links
strictly from `TARGETS[target_key]["DASHBOARD_URL"]` (showing a target-specific unavailable
hint when `None` or omitted rather than falling back to this global setting); this global
setting applies only to single-cluster or unnamed targets.
For local development with a port-forward, explicitly set `http://localhost:8265`.
Upgrading from 0.5.0: the implicit localhost fallback has been removed. Set this
value explicitly to retain local links; the bundled sample already supplies it.
See [Kubernetes dashboard access](../deployment/kubernetes.md#ray-dashboard-links-from-django-admin)
and [Multi-Cluster and Headless GPU Deployments](../deployment/multi-cluster.md#multi-cluster-observability).

In the sample Kubernetes evaluation manifests every Service is `ClusterIP`, accessed through
explicit loopback port-forwards:

- `make k8s-forward-ray` (sample helper): `http://localhost:30265`
- manual `kubectl port-forward service/<ray-head-service> 8265:8265`: `http://localhost:8265`

```python
# settings.py
RAY_DASHBOARD_URL = "https://ray-dashboard.example.com"
```

## Example Configurations

All examples below use the package default `RUNNER="ray_core"` unless `RUNNER="ray_job"` is
explicitly configured.

### Minimal (Development)

```python
# Works with --local, --sync, or bare django_ray_worker (defaults: RAY_ADDRESS="auto", RUNNER="ray_core")
DJANGO_RAY = {
    "RAY_ADDRESS": "auto",
}
```

### Isolated Ray Job + S3 External Storage

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "http://ray-head-svc:8265",
    "RUNNER": "ray_job",
    "DEFAULT_CONCURRENCY": 20,
    "INPUT_STORAGE_BACKEND": "s3",
    "INPUT_STORAGE_S3_BUCKET": "my-django-ray-artifacts",
    "INPUT_STORAGE_S3_PREFIX": "prod/inputs",
    "RESULT_STORAGE_BACKEND": "s3",
    "RESULT_STORAGE_S3_BUCKET": "my-django-ray-artifacts",
    "RESULT_STORAGE_S3_PREFIX": "prod/results",
}
```

### Standard Cluster Ray Core

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "ray://ray-head-svc:10001",
    "RUNNER": "ray_core",
    "DEFAULT_CONCURRENCY": 50,
    "MAX_TASK_ATTEMPTS": 3,
    "RETRY_BACKOFF_SECONDS": 60,
    "RETRY_BACKOFF_JITTER_RATIO": 0.1,
    "QUEUE_TIMEOUT_SECONDS": 86400,
    "STUCK_TASK_TIMEOUT_SECONDS": 300,
    "WORKER_LEASE_SECONDS": 60,
    "WORKER_HEARTBEAT_SECONDS": 15,
    "TASK_MONITOR_HEARTBEAT_SECONDS": 15,
    "WORKFLOW_PROGRESS_REPORTING_POLICY": "full",
    "WORKFLOW_PROGRESS_FLUSH_SECONDS": 1,
    "WORKFLOW_PROGRESS_TERMINAL_FLUSH_TIMEOUT_SECONDS": 15,
    "WORKFLOW_PROGRESS_DETAIL_RETENTION_DAYS": 7,
}
```

### Encrypted RuntimeEnv Snapshots

```python
import os


DJANGO_RAY = {
    "RAY_ADDRESS": "ray://ray-head-svc:10001",
    "RUNTIME_ENV_STORAGE_MODE": "encrypted",
    "RUNTIME_ENV_ENCRYPTION_KEYS": {
        "runtime-env-2026-01": os.environ["DJANGO_RAY_RUNTIME_ENV_KEY_2026_01"],
    },
    "RUNTIME_ENV_ENCRYPTION_ACTIVE_KEY": "runtime-env-2026-01",
}
```

Deploy the same complete key ring to web processes, task producers, retry/admin
services, and every task manager. Do not inject these database keys into generic Ray
head or worker pods.

### High Throughput

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "ray://ray-head-svc:10001",
    "DEFAULT_CONCURRENCY": 200,
    "MAX_TASK_ATTEMPTS": 5,
    "RETRY_BACKOFF_SECONDS": 30,
    "STUCK_TASK_TIMEOUT_SECONDS": 600,
}
```

### Fail Fast (Testing)

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "auto",
    "DEFAULT_CONCURRENCY": 1,
    "MAX_TASK_ATTEMPTS": 1,
    "STUCK_TASK_TIMEOUT_SECONDS": 30,
}
```

## Django Tasks Configuration

Configure Django's native Tasks framework to use django-ray:

```python
TASKS = {
    "default": {
        "BACKEND": "django_ray.backends.RayTaskBackend",
        "QUEUES": [
            "default",
            "high-priority",
            "low-priority",
        ],
    },
}
```

## Environment Variables

`django-ray` itself reads the `DJANGO_RAY` Django setting. The sample project and Docker entrypoint
map these environment variables into settings or worker CLI flags:

| Variable | Used by | Equivalent |
|----------|---------|------------|
| `RAY_ADDRESS` | sample settings, Docker entrypoint | `DJANGO_RAY["RAY_ADDRESS"]` / cluster address |
| `RAY_DASHBOARD_URL` | sample settings | Django `RAY_DASHBOARD_URL` |
| `DJANGO_RAY_RUNTIME_ENV_STORAGE_MODE` | sample settings | `DJANGO_RAY["RUNTIME_ENV_STORAGE_MODE"]` |
| `DJANGO_RAY_RUNTIME_ENV_ENCRYPTION_ACTIVE_KEY` | sample settings | `DJANGO_RAY["RUNTIME_ENV_ENCRYPTION_ACTIVE_KEY"]` |
| `DJANGO_RAY_RUNTIME_ENV_ENCRYPTION_DJANGO_SECRET_FALLBACK` | sample settings | `DJANGO_RAY["RUNTIME_ENV_ENCRYPTION_DJANGO_SECRET_FALLBACK"]` |
| `DJANGO_RAY_QUEUE` | Docker entrypoint | CLI `--queue` |
| `DJANGO_RAY_QUEUES` | Docker entrypoint | CLI `--queue` with comma-separated queues |
| `DJANGO_RAY_CONCURRENCY` | Docker entrypoint | CLI `--concurrency` |
| `DJANGO_RAY_SKIP_VALIDATION` | django-ray app config | Startup validation bypass |

## See Also

- [Configuration Guide](../configuration.md) - Usage guide
- [CLI Reference](cli.md) - Command-line options
- [Result Storage](result-storage.md) - Oversized result backend behavior

