# Upgrade from 0.8.0 to 0.9.0

This guide prepares the coordinated **0.8.0 → 0.9.0 Beta** upgrade. The candidate
raises the Ray minimum from `2.60.0` to `2.60.1`, adds migrations
`0029_lease_engine_and_hot_indexes` and
`0030_ray_target_pool_and_attempt_provenance`, changes the default worker runner
and callable allowlist posture, and introduces multi-cluster named target pools,
token authentication hardening, Django 6 Tasks parity, Workflow DSL 2.0, wired
OpenTelemetry lifecycle tracing, and day-2 operator commands. Preparing these
instructions does not publish the release or accept its final qualification.
Keep the frozen source, installed artifacts and deployed receipts together under
the [release procedure](../contributing.md#releasing).

Deployments upgrading from an older release must also follow the relevant
[0.7.1 to 0.8.0](upgrading-from-0.7.md), [0.6 to 0.7](upgrading-from-0.6.md),
and earlier guides. Their request-reference, lease-policy, encryption-key and
cleanup boundaries still apply.

## Compatibility and deployment changes

Use Linux with Python 3.12, 3.13 or 3.14. Rebuild application images,
task-manager environments, RuntimeEnv archives and generic Ray node images from
one reviewed dependency set. Update managers, Ray head and Ray workers together
to the matching Ray/Python tuple; do not connect a released `2.60.0` manager to
a candidate `2.60.1+` cluster. The supported package floor remains Ray `2.60.1`
(with locked `brotli==1.2.1` for CVE-2026-111497 and `werkzeug==3.1.9` for
PYSEC-2026-4312), while the repository's reproducible lock, deployment images,
and qualification pins advance to Ray `2.61.0` (see the
[Ray 2.61.0 review](../compatibility.md#ray-2610-review)). A newer resolver result
needs its own compatibility checks. Python 3.15 remains preparation-only, and native Compiled
Graph remains default-off with an empty verified capability set.

Ray `2.60.1` tightens `~/.ray` (`0700`) and `~/.ray/auth_token` (`0600`)
permissions. Explicit-address clients and joining workers still need the
cluster's matching token and `RAY_AUTH_MODE=token` when using token
authentication. In `0.9.0`, `django_ray_worker --ray-job` evicts cached
`JobSubmissionClient` instances on HTTP `401`/`403` authentication errors and
defers unsubmitted claims back to `QUEUED` with exponential backoff instead of
burning `MAX_TASK_ATTEMPTS`. Named targets in `DJANGO_RAY["TARGETS"]` also
support runtime-only `AUTH_TOKEN` and file-backed `AUTH_TOKEN_PATH` (read fresh
from disk on rotation). Verify authorized and denied Core/Client/Jobs control
paths after replacing Ray, and preserve credentials separately from public
qualification evidence. See the
[Ray 2.60.1 review](../compatibility.md#ray-2601-baseline-for-090).

### Database migrations (`0029` and `0030`)

This upgrade adds two migrations after `0028_worker_lease_policy`. Apply both
during the stopped-writer window before starting upgraded workers:

1. **`0029_lease_engine_and_hot_indexes`**:
   - adds database-clock `lease_expires_at` (intentionally unindexed to preserve
     PostgreSQL HOT heartbeat updates) and `lease_policy_revision` columns to
     `TaskWorkerLease`, and backfills existing leases from the active
     `TaskWorkerLeasePolicy`;
   - widens `TaskWorkerLease.queue_name` to `1024` characters for multi-queue
     workers;
   - replaces superseded full-table indexes (`ray_task_heartbeat_idx`, legacy
     claim/expiry indexes, and redundant reverse indexes on dormant
     target-revision tables) with partial hot-path indexes on `RayTaskExecution`
     (`QUEUED`, `RUNNING`/`CANCELLING`, `queue_deadline_at`, terminal
     `finished_at`, and `result_reference`) and `TaskAttempt` (`state` and
     `result_reference`); and
   - captures and restores SQLite triggers around `TaskWorkerLease` table
     rebuild DDL in both forward and reverse directions.
2. **`0030_ray_target_pool_and_attempt_provenance`**:
   - adds strictly nullable `ray_target_pool` and `ray_target_key` (with partial
     index `ray_task_target_key_idx`) on `RayTaskExecution`; and
   - adds strictly nullable, non-editable `execution_generation`,
     `ray_target_key`, `ray_job_id`, and `ray_address` provenance fields on
     `TaskAttempt` using pure `ALTER TABLE` DDL without rebuilding tables or
     dropping triggers.

Retain `0028_worker_lease_policy`'s shared lease authority and normal migration
verification. These migrations do not qualify mixed-version execution or prove
that old code can safely write candidate state. Current execution protocol `1`,
`rq2` request references, and schema-v3 workflow history retain their separate
compatibility contracts.

### Behavioral and configuration changes to review

Review these default and API changes before cutting over:

- **Default `RUNNER` and `RAY_ADDRESS`**: `DJANGO_RAY["RUNNER"]` now defaults to
  `"ray_core"` with `RAY_ADDRESS="auto"` when no explicit worker mode flag is
  supplied. Deployments that relied on an implicit `"ray_job"` default must set
  `DJANGO_RAY["RUNNER"] = "ray_job"` or pass `--ray-job` explicitly.
- **Default callable allowlist**: Task and workflow callable resolution now
  enforces a default `INSTALLED_APPS`-based allowlist. If tasks or workflow
  helpers live in modules outside `INSTALLED_APPS`, declare their module
  prefixes explicitly in `DJANGO_RAY["ALLOWED_CALLABLE_MODULES"]`.
- **Fail-loud oversized results**: `RayTaskBackend.get_result()` returns a
  `RayTaskResult` whose `.return_value` raises `ResultUnavailableError` for
  digest-only `oversize://` stubs or unreadable external payloads instead of
  silently returning `None`. Callers expecting retrievable oversized results
  must configure `RESULT_STORAGE_BACKEND` (`"filesystem"`, `"s3"`, or `"gcs"`).
- **Multi-cluster named targets (opt-in)**: Configure `DJANGO_RAY["TARGETS"]`
  and `TASKS[alias]["OPTIONS"]["RAY_TARGETS"]` for centralized `ray_job` target
  pools with weighted/priority selection, circuit-breaker cooldown, live
  `STATE: "draining"`, and strict pre-submit (`request_started == False`)
  failover. Existing single-cluster `RAY_ADDRESS` deployments continue working
  without changes. See [Multi-Cluster & Headless GPU](multi-cluster.md).
- **Opt-in OpenTelemetry tracing and cached metrics**: Core `django-ray` pins
  `opentelemetry-api>=1.45.1` as a transitive security floor for Ray and keeps
  tracing disabled by default. Install `django-ray[otel]` and set
  `DJANGO_RAY["TRACING_ENABLED"] = True` to export redacted W3C-correlated
  lifecycle spans. `/metrics` aggregates now default to a 5-second cache TTL
  (`METRICS_CACHE_TTL_SECONDS`, max `300.0`).
- **Operator CLI & Admin updates**: `django_ray_worker --drain` provides passive
  queue quiescence for coordinated upgrades; `django_ray_replay` provides
  read-only local debugging (`--dry-run` / `--pdb`); `django_ray_purge_executions`
  provides DB-first bounded retention cleanup; and `django_ray_doctor` exits `0`
  when all required checks pass while reporting deferred remote probes
  explicitly. `TaskAttemptAdmin` now scopes querysets and detail/action views to
  parent `RayTaskExecution` permissions.
- **Sample Kubernetes manifests**: Tracked Dockerfiles and manifests enforce
  explicit non-root security contexts, dropped capabilities, sibling
  `/result-storage` mounts, and `k8s/base/network-policy.yaml`, and remove
  unnecessary `RAY_AUTH_MODE`/`RAY_AUTH_TOKEN` variables from the `--sync`
  worker Deployment.

## Coordinated procedure

1. Stop new submissions, schedules and other producers. Stop purge and
   maintenance processes. Drain queued/running work using the released `0.8.0`
   managers and explicitly reconcile uncertain remote outcomes. Do not discard a
   backlog or replay an uncertain side effect to make the drain appear complete.
2. Verify the old managers and remote work have stopped. Back up the database
   and every referenced input, request, result, workflow and RuntimeEnv
   artifact. Retain encryption keys separately and verify an independent restore
   with the released `0.8.0` reader. Preserve the original backup before testing
   candidate writes.
3. Keep all writers stopped while installing `0.9.0` and replacing the
   compatible Ray `2.60.1`/Python tuple. Rebuild immutable RuntimeEnv artifacts,
   review `RUNNER`, `ALLOWED_CALLABLE_MODULES`, and `RESULT_STORAGE_BACKEND`
   settings, inspect the migration plan
   (`python manage.py migrate --plan django_ray`), and apply migrations through
   `0030_ray_target_pool_and_attempt_provenance`
   (`python manage.py migrate django_ray`). Verify one common lease policy and
   matching `WORKER_LEASE_SECONDS` across every process sharing the lease table
   with `python manage.py django_ray_lease_policy`.
4. Start only the `0.9.0` managers. Verify historical tasks, attempts, results
   and workflow graphs through authorized readers. Exercise current Core and
   Jobs execution, token authentication, encrypted RuntimeEnv recovery,
   cancellation and manager recovery on the `2.60.1` tuple. Check protected
   APIs/Admin, probes and monitoring where deployed. Missing artifacts or
   unsupported execution must have bounded visible outcomes; never rewrite a
   protocol or reference to force acceptance.
5. Reopen producers only after these checks pass and all uncertain outcomes have
   explicit dispositions. Resume cleanup (`django_ray_purge_inputs` and
   `django_ray_purge_executions`) under their reviewed finite-page and retention
   contracts, retaining every page's result and following continuation cursors
   until the pass is complete.

The read-only [doctor](../reference/doctor.md) can report local blockers and
incomplete observations, but it cannot perform or certify the drain, remote
termination, artifact availability or rollback. In particular, lease expiry and
a durable `CANCELLED` row do not prove that an external effect stopped.

## Rollback decisions

Migrations `0030_ray_target_pool_and_attempt_provenance` and
`0029_lease_engine_and_hot_indexes` are reversible during a stopped-writer
maintenance window (`python manage.py migrate django_ray 0028_worker_lease_policy`),
which drops the additive target-pool, attempt-provenance, and lease-engine
columns and partial indexes while restoring SQLite triggers and previous
indexes. Schema reversibility does **not** establish a general code-only
downgrade guarantee once candidate writes, cleanup tombstones, or artifact
deletions have occurred. Rehearse both forward application and reversal on a
staging copy before upgrading, and keep old producers, managers, and purgers
stopped until the selected recovery path has been verified and the matching
Ray `2.60.0`/Python environment is restored.

| Observation | Decision boundary |
|---|---|
| Candidate has not accepted new writes | Start from the independently verified `0.8.0` database/artifact backup, retained keys and original application/Ray `2.60.0` environment. Verify the restored state before reopening producers. |
| Candidate has written tasks, results, workflow history or cleanup tombstones | Preserve that state first. Restoring the pre-upgrade backup loses those writes; reconcile them and external effects before choosing restoration. |
| Released `0.8.0` code reads selected candidate-written history | Read-only success proves those records and artifacts only. It does not authorize released managers, request execution or cleanup against candidate-written state. |
| Considering a code-only downgrade | Rehearse forward and reverse `0030_ray_target_pool_and_attempt_provenance` and `0029_lease_engine_and_hot_indexes` migration steps and verify every retained format and writer operation before downgrading. Until verified, use the stopped-writer backup-restore procedure. |
| Cleanup removed an artifact or a retained encryption key is missing | Database restoration cannot recreate the bytes or key. Restore and verify the matching artifact/key backup or keep the missing-data outcome visible. |
| A task may already have performed an external effect | Neither package rollback nor database restoration authorizes replay. Reconcile the effect before any explicit retry. |
| Custom persistent monitoring data changed | Follow the monitoring component's compatible backup/restore procedure separately; replacing an image tag does not reverse a data-format change. |

The native upgrade recipes select released `0.8.0` (`Ray 2.60.0`) and test
released-reader access to selected restored and candidate-written task, result
and workflow history after migrating through `0030`. Their final PostgreSQL
read-only phase explicitly expects a refusal (`SQLSTATE 25006`) when the
released `0.8.0` workflow reader requests row locks; it does not claim
successful graph access in that phase. Other restored graph reads and stored-row
preservation have separate assertions. These bounded read checks are distinct
from restarting old writers.

## Upgrade verification checklist

Before cutting production traffic over to `0.9.0`:

1. **Package and environment alignment**: Verify Python 3.12–3.14, Django
   `6.0.8+`, and Ray `2.60.1+` match across web processes, task managers, Ray
   head, Ray workers, and rebuilt RuntimeEnv archives.
2. **Configuration review**: Confirm explicit `RUNNER` / `--ray-job` selection
   where needed, `ALLOWED_CALLABLE_MODULES` for any callables outside
   `INSTALLED_APPS`, `RESULT_STORAGE_BACKEND` for retrievable oversized results,
   and `AUTH_TOKEN` / `AUTH_TOKEN_PATH` for token-authenticated named targets.
3. **Migration and rollback rehearsal**: Rehearse
   `python manage.py migrate django_ray` through
   `0030_ray_target_pool_and_attempt_provenance` (and its reverse to
   `0028_worker_lease_policy`) against a restored copy of your `0.8.0` database,
   verifying lease-policy agreement, historical task/result/workflow reads, and
   encrypted RuntimeEnv recovery.
4. **Runtime and operations checks**: Exercise Core and Jobs task execution,
   token authentication, cancellation, `django_ray_worker --drain`,
   `django_ray_doctor`, `django_ray_worker_ready`, `django_ray_replay --dry-run`,
   protected APIs/Admin views, and monitoring dashboards after upgrading.
5. **Known platform boundaries**: Prefer direct Ray Core/GCS or explicit
   HTTP(S) Ray Jobs when avoiding the upstream
   [Ray Client startup limitation](../compatibility.md#ray-client-startup-limitation).
   Python 3.15 and native Compiled Graph remain outside supported production
   execution.

Maintainers qualifying a release candidate also follow the full deployed matrix
and artifact checks in [Local KubeRay Final Gate](local-kuberay-gate.md) and
[Contributing](../contributing.md#releasing).
