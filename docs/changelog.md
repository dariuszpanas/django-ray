# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- Update the CI and local test runner to `pyrn` 0.8.1, raise the development
  and minimum-direct `pytest` floor to `>=8.4.0`, disable experimental `pyrn`
  CAS result caching in CI and `make test-pyrn-tia` while keeping symbol-level
  TIA and `0.8.1` dependency-environment drift markers, keep strict
  `fail-on-empty` defaults across all lanes (with `pyrn` 0.8.1 treating
  TIA-narrowed disjoint marker selections as zero-impact), attach `tooling` /
  `repo_policy` lane markers in `pytest_itemcollected`, and add
  `make pyrn-qualify`. Align commit checks, repository policies and automated
  pull request reviews on YAGA 0.7.2.
- Keep the package minimum at `ray[default]>=2.60.1` while advancing the
  contributor lock (`uv.lock`), `Dockerfile.ray`, Kustomize overlays, CI
  `live-cluster` / Ray Data probes, qualification harnesses, and dormant
  exact-version target probe adapter to Ray `2.61.0` (with `pyarrow>=23.0.0`
  for `ray[data]` and `multidict 6.9.1` in stock `rayproject/ray` images).
  See the [Ray 2.61.0 review](compatibility.md#ray-2610-review).
- Set `RAY_AUTH_SKIP_METRICS=1` on metrics-exposing Ray pods in
  `k8s/base/ray-cluster.yaml` and `k8s/overlays/kuberay-kind/ray-cluster-kuberay.yaml`
  so Ray 2.61's default metrics authentication does not require distributing
  execution-authority `RAY_AUTH_TOKEN` to Prometheus (`NetworkPolicy` scopes
  port `8080` to `app: prometheus`), and generate a per-run token for the CI
  `live-cluster` workflow job.

### Fixed

- Schedule local Ray Job status checks and orphan adoption independently so
  unequal page counts no longer cause repeated status requests every 100 ms.
- Isolate oversized S3 and GCS executor results from deletion of older,
  identical results. Upgrade all readers before resuming cloud uploads.
  See [cloud result keys](reference/result-storage.md#cloud-result-keys)
  for storage costs, retention and rollback.
- Honor Ray Job submission backoff for both `--ray-job` and the configured
  `ray_job` runner. After an authentication rejection the worker returns
  unsubmitted tasks to the queue and pauses new claims until the deadline.
- Retry filesystem result path resolution on Windows when a concurrent
  first write leaves the extended path prefix in the result. The resolved
  path must still be inside the configured storage root.
- Refresh workflow plan fingerprints after same-length edits to included local
  RuntimeEnv files, even when the filesystem reports the previous metadata.
  Files excluded by Ray still leave the fingerprint unchanged.
- Preserve isolated named-target `JobSubmissionClient` and `StateApiClient`
  initialization under Ray 2.61+ default token auth when a target configures
  no `Authorization` header (for example, empty `HEADERS={}` against a
  `RAY_AUTH_MODE=disabled` cluster or `X-Ray-Authorization`) and no ambient
  token exists (`isolated_submission_init_headers()`).
- Classify Ray 2.61's updated HTTP 401 `AuthenticationError` wording
  (`Token authentication is enabled on this client...`) alongside Ray 2.60's
  `Authentication required` prefix in `format_ray_authentication_error()`.

## [0.9.0] - 2026-12-01

### Added

- Add multi-cluster named Ray target pools (#700):
  - Named `DJANGO_RAY["TARGETS"]` configuration in `django_ray.conf.targets`
    with isolated per-target `RAY_ADDRESS`, `DASHBOARD_URL`, `STATE_API_ADDRESS`,
    `HEADERS`, `TLS_VERIFY` (emitting `django_ray.W004` when `False`), `WEIGHT`,
    `PRIORITY`, and `STATE` (`"active"` / `"draining"`), plus runtime-only
    `AUTH_TOKEN` and file-backed `AUTH_TOKEN_PATH` (mutually exclusive with each
    other and with an explicit `Authorization` header in `HEADERS`), with fresh
    disk reads for live Kubernetes/Vault secret rotation across Ray Job
    Submission, State API, and Log API clients.
  - Migration `0030_ray_target_pool_and_attempt_provenance` adding nullable
    `ray_target_pool` and `ray_target_key` (with partial index
    `ray_task_target_key_idx`) on `RayTaskExecution`, plus non-editable nullable
    `execution_generation`, `ray_target_key`, `ray_job_id`, and `ray_address`
    provenance fields on `TaskAttempt`, alongside `TASKS[alias]["OPTIONS"]["RAY_TARGETS"]`.
  - Priority + smooth weighted round-robin target pool selector, bounded
    per-target circuit-breaker cooldown, single-flight half-open probing, and
    transparent same-attempt pre-submit failover strictly while
    `request_started == False` (`django_ray.runner.target_pool`,
    `TARGET_FAILOVER_COOLDOWN_SECONDS`, `TARGET_FAILOVER_MAX_CANDIDATES`, and
    `TARGET_FAILOVER_BUDGET_SECONDS`).
  - Target-aware Django Admin dashboard deep links, live State/Log API
    observability, and the
    [Multi-Cluster & Headless GPU guide](deployment/multi-cluster.md).

- Add migration `0029_lease_engine_and_hot_indexes` introducing database-clock
  `lease_expires_at` (unindexed to preserve PostgreSQL HOT heartbeat updates),
  `lease_policy_revision`, widened `TaskWorkerLease.queue_name` (1,024 chars),
  and partial composite hot-path and purge indexes on `RayTaskExecution` and
  `TaskAttempt` while preserving SQLite triggers around table rebuilds.

- Add Django 6 Tasks parity and declarative task contracts:
  `@task(takes_context=True)` (`TaskContext`), `validate_task()`,
  `transaction.on_commit()` `django.tasks.signals` dispatch, fail-loud
  `RayTaskResult` (`ResultUnavailableError` / `InputPayloadUnavailableError`),
  declarative `@ray_task` (`django_ray.decorators`), unified internal
  `_blob_storage.py`, and bounded DB-first `django_ray_purge_executions`.

- Add Workflow DSL 2.0 (`WorkflowExpr`, `|`, `&`, `pipe`, `parallel`, `branch`,
  and secret-free `explain_workflow()` in `django_ray.workflow.dsl`) and wire
  composite preparation (`stage_workflow_progress_initial_publication()`) into
  `persist_workflow_progress_publication()` (#775).

- Wire opt-in lifecycle tracing (`TRACING_ENABLED`, `TRACING_SAMPLE_RATE`,
  `TRACING_MAX_WORKFLOW_NODE_SPANS`, lazy `OpenTelemetryTracer`, optional
  `django-ray[otel]` extra), add cached Prometheus `/metrics` aggregates
  (`METRICS_CACHE_TTL_SECONDS`, default `5.0s`), add read-only local
  `django_ray_replay` debugging (`--dry-run` / `--pdb`), add graceful
  `django_ray_worker --drain` passive quiescence mode, and add an in-Admin
  workflow DAG modal inspector and replay command bar.

- Add released `0.8.0` (Ray `2.60.0`, migration `0028_worker_lease_policy`) to
  the upgrade data qualification matrix alongside historical `0.4.0`–`0.7.1`
  baselines, select `0.8.0` for all four native upgrade recipes with isolated
  per-phase `HOME` directories for Ray 2.60 local auth-token files, and assert
  migrations `0029` and `0030` are retained in read-only rollback checks.

- Add an opt-in, owner-admitted PostgreSQL maintenance query-plan diagnostic with
  fixed synthetic profiles, source-derived query capture and bounded evidence.
  This investigation does not close the broader worker resource work in #718.

- Add isolated, read-only Application witness metadata/artifact binding
  diagnostics with bounded API/ZIP/Git readers and known definition inventories.
  Exit 3 records binding only; semantic validation, qualification/reuse admission
  and current-head execution remain false or not performed (#469).

- Retain a bounded direct Application qualification witness with run/attempt,
  source, image, step and receipt-upload identities. This records provenance
  inputs for #469; it does not authenticate old results or enable reuse.

### Changed

- Raise the `0.9.0` Ray minimum and contributor lock from `2.60.0` to `2.60.1`
  (and update locked `brotli` to `1.2.1` for CVE-2026-111497 and `werkzeug` to
  `3.1.9` for PYSEC-2026-4312), aligning `Dockerfile.ray`, Kubernetes manifests,
  qualification images/probes, CI minimum/Data pins, and the dormant
  exact-version target probe. Ray `2.60.1` tightens `~/.ray` (`0700`) and
  `~/.ray/auth_token` (`0600`) permissions, fixes Python 3.14 async actor
  recursion errors, and updates Ray Data fixes. See the
  [Ray 2.60.1 review](compatibility.md#ray-2601-baseline-for-090).

- Switch default `RUNNER` to `"ray_core"` with `RAY_ADDRESS="auto"` and enforce
  default `INSTALLED_APPS`-based callable allowlists (`ALLOWED_CALLABLE_MODULES`
  is required for callables outside `INSTALLED_APPS`). See the
  [0.8.0 to 0.9.0 upgrade guide](deployment/upgrading-from-0.8.md).

- Decompose `django_ray_worker` into modular `django_ray.worker/*` and
  `django_ray.admin` into `django_ray.admin_views/*` (with CSP-safe WCAG AA
  state badges and parent-scoped `TaskAttemptAdmin` permissions); add
  `IndexedActiveTaskMap` for `O(log N)` active Ray Job page selection, batched
  deferred orphan/reconciliation/claim/lifecycle projections (#718), Ray
  variadic batch result unboxing (`append_batch_values`), and lock-free workflow
  progress reads.

- Enable `django_ray_doctor` exit-`0` reporting when all required checks pass
  (listing deferred remote probes explicitly), standardize `--format`/`--json`
  CLI flags across management commands, and update documentation, real Admin
  and landing screenshots, and `llms.txt`.

- Adopt `pyrn` v0.3.1 as the primary Linux test runner, upgrade YAGA CLI,
  Action, and policies to `0.7.0`, enforce strict `ty` rules (`0.0.102`), 38
  per-module coverage floors, and acyclic import-graph conformance, parallelize
  `Upgrade Native` recipes and shard `Application Core` across three jobs, and
  retire the obsolete Compiled Graph KubeRay pilot harness and legacy
  test-planning shadow workflows.

### Fixed

- Remove unnecessary `RAY_AUTH_MODE` and `RAY_AUTH_TOKEN` environment entries
  from the `--sync` worker Deployment in `k8s/overlays/kuberay-kind/worker-sync.yaml`
  (enforced across all Kustomize overlays) and enable `RAY_AUTH_MODE=token` with
  per-run `RAY_AUTH_TOKEN` across hosted `Application Core` KubeRay qualification
  generations, including authenticated loopback dashboard-proxy and head-side
  actor-diagnostics reads.

- Harden task execution under `RAY_AUTH_MODE=token`: evict pooled
  `JobSubmissionClient` instances on HTTP `401`/`403` `AuthenticationError`,
  preserve pre-schedule rejection semantics instead of wrapping `submit_job()`
  auth rejections into `RayJobSubmissionUncertainError`, format secret-free auth
  diagnostics that survive default redaction instead of collapsing to
  `[REDACTED]`, hand off unsubmitted `django_ray_worker --ray-job` claims back
  to `QUEUED` with exponential backoff so invalid or rotating tokens do not burn
  `MAX_TASK_ATTEMPTS`, and add actionable diagnostics for Ray Client (`ray://`)
  auth timeouts and read-only `~/.ray` permission failures.

- Reject wrapped TLS errors (`ssl.SSLError` / `requests` / `urllib3` causes)
  during target pre-submit failover, exclude occupied half-open probes from
  last-resort cooldown fallback, and preserve the legacy global
  `RAY_STATE_API_ADDRESS` override.

- Harden `RayCoreRunner` non-bricking cancellation, skip cancelling
  already-ready Ray `ObjectRef`s, preserve task failures when exception message
  rendering raises, reject NUL execution-list filters before querying, honor
  selected State API dashboard addresses, and restore the dynamic migration leaf
  in lease migration test teardowns.

- Harden `Dockerfile`, `Dockerfile.dev`, `Dockerfile.ray`, and Kubernetes
  manifests with explicit non-root security contexts, dropped capabilities,
  sibling `/result-storage` mounts, and `k8s/base/network-policy.yaml`, and
  harden `testproject` production defaults, unified API error envelopes, and
  landing-page accessibility.

- Require Application qualification to compare both served Admin scripts with
  source-derived image bytes and inspect the regular web runtime image separately
  from its setup producer. Retain bounded identity evidence for final source-blob
  audit. Keep host collection independent of application imports, with failed
  summary and owned cleanup retained on import failure; historical receipts do not
  gain the new proof (#743).

- Clear stalled Admin workflow diagnostics after a 15-second scheduled response
  deadline, preserving manual reopen retries for current detail and one cached
  failure per archived graph. Keep attempt-pinned JSON fallbacks and ignore late
  responses. Browsers that cannot create a request controller receive reload
  guidance; suspension can delay the deadline (#740).

- Bound Admin live task polling with a 15-second scheduled deadline covering
  response headers and JSON. Abort expired requests, preserve displayed values
  and retry after three seconds while visible; late responses cannot overwrite
  newer polls. Browsers without request cancellation keep the durable page and
  report that live updates are unavailable. Browser suspension can delay the
  deadline (#739).

- Skip malformed SQLite integer identities before text conversion, so these
  cells cannot abort a worker-maintenance page and block later executions.
  Normal ORM integer coercion and PostgreSQL projections remain unchanged; no
  stored data is repaired (#738). Broader worker resource work remains open (#718).

- Require ty 0.0.102 for development and preserve optional-member checks while updating the
  Python dependency group. Narrow prepared state, result variants, ORM fields
  and test fixtures; retain unconfirmed cleanup when an expected doctor pipe is
  missing. The newer S3 SDK defaults to standard retries with three total
  attempts; operator retry settings remain authoritative, and storage
  preconditions and integrity checks are unchanged (#735).

- Reject nonrepresentable lifecycle clock and deadline integers through the
  existing typed rejection and bounded validation errors, preserving immutable
  state and valid integer/float timestamps in the Ray-free model (#733).

- Reject invalid Compiled Graph diagnostic timeout budgets before policy or
  process setup: require finite positive numbers and report conversion overflow
  as a bounded input error. Existing admission and cleanup guards remain in force;
  Compiled Graph remains disabled and unqualified (#731).

- Reject nonfinite spill lock timeouts and stale-owner grace periods before root
  or lock access. Convert overflowing duration integers into field-specific
  configuration errors while retaining zero grace, finite timeout refusal, and
  conservative owner classification (#729).

- Reject nonfinite workflow concurrency TTLs and service token rates before
  registration can replace valid state. Report integer-to-float overflow as a
  field-specific configuration error; finite positive values retain their normal
  expiry and rate behavior (#728).

- Keep repeated opt-in workflow concurrency requests for an exact owner identity
  in one queue position instead of granting duplicate leases later. Preserve
  queue order and genuine coalescing, and honor zero queue capacity for
  `COALESCE_LATEST` as well as other overlap policies (#727).

- Retain the bounded registered-purge report when optional unregistered inventory
  fails, with a fixed failure category and nonzero exit instead of lost partial
  outcomes (#723).

- Balance opt-in map transport trees without repeatedly copying their accumulated
  payloads. Preserve the configured outward-root cap with consuming compaction,
  transfer downstream ownership, bound duplicate/release metadata, and retain
  failed cleanup for an explicit retry (#717). Store adapters must implement
  `compact_chunks`; overriding non-consuming merge alone is insufficient.

- Page global worker maintenance by frozen primary-key cycles instead of caching
  every matching execution. Continue past skipped owners, restrict live-owner
  lookups to each page, and retain exact per-row ownership checks. Candidate and
  Ray Job status counts are bounded; lifecycle payload costs remain unchanged
  and broader resource acceptance remains open under #718.

- Avoid reading an existing attempt's protected text again when archiving a
  terminal execution. Keep normal Django save signals and the original creation
  timestamp; trusted signal handlers can still load deferred fields. Current
  execution reads and the remaining worker scan byte bounds are unchanged (#718).

- Return unauthorized responses for non-ASCII sample API bearer credentials,
  including malformed configured values, while preserving ASCII token comparison
  and operator, demo, and metrics credential separation (#725).

- Remove two complete tracked-ID copies from Ray Job reconciliation activity
  accounting. Retain only the selected active page and new orphan candidates,
  preserving completion, retained-error, re-adoption and shutdown counts. Local
  tracking traversal still scales with active work; this establishes no process
  memory or throughput improvement (#718).

- Report payload inventory as incomplete when its reverse registry scan exceeds
  the object limit, preserving partial counts and exit status 2 (#722).

- Match automatic retry delays to the configured base after attempt one, then
  double each later delay up to one hour. Previously the first retry waited
  twice the documented base. Existing queued schedules remain unchanged (#721).

- Reject overfull source pages in the opt-in paged workflow input helper before
  they can exceed its item accounting. Honor bounded `Retry-After` delays with
  real sleep by default, and close the source if backoff is interrupted (#715).

- Retry transient non-JSON Admin status failures and clear temporary error
  feedback when unchanged task status recovers (#716).

- Keep dashboard statistics and action feedback tied to the current browser
  credential after replacement or Forget token (#714).

## [0.8.0] - 2026-11-08

### Added

- Add the whole-plan workflow execution-strategy seam in
  `django_ray.workflow.strategy` (`WorkflowSignature.with_execution_strategy()`,
  `WorkflowSignature.inspect_strategy()`, `resolve_execution_strategy()`,
  `WorkflowStrategyObservability`, strategy-specific opaque handles, run-identity
  callback fencing, and explicit `MIXED_REGIONS_UNSUPPORTED` rejection for V1 mixed
  dynamic/static partitions), the per-run fixed-actor graph builder
  (`build_fixed_actor_graph_plan()`, `InProcessFixedActorAdapter`), and the
  experimental default-off `CompiledGraphExecutionStrategy` guarded behind
  `DJANGO_RAY["COMPILED_GRAPH_EXPERIMENTAL_ENABLED"]` and fail-closed capability
  checks. Policy version 4 retains an empty `_VERIFIED_CAPABILITIES` set pending
  upstream Ray shared-memory reclamation (#70, #72).
- Add composite SQLite workflow-progress topology and initial-publication preparation
  (`prepare_workflow_progress_initial_publication()`,
  `PreparedWorkflowProgressCompositeTopology`,
  `PreparedWorkflowProgressInitialPublication`, and capability-verified
  `persist_workflow_progress_publication()`) plus a 25,000-node cap on legacy
  `observed_node_ids` detachment in `prepare_workflow_progress_topology()`. Pair
  spill workspaces with `SpillCapacityController` in
  `django_ray.workflow.progress.spill_capacity` for node-local aggregate byte
  reservations, workspace and per-owner quotas, filesystem free-space headroom
  checks, and PID-reuse-safe janitor cleanup of proven-stale workspaces and
  quarantines. The 25k/100k/250k-node native Linux benchmark matrix remains tracked
  separately in #157 (#156, #158).
- Add bounded unregistered canonical payload discovery and coordinated tombstone
  reaping (`discover_and_reap_unregistered_payloads()`,
  `django_ray_purge_inputs --discover-unregistered`, and `--delete-unregistered`).
  Inventory passes stay within explicit `--max-inventory-objects`,
  `--max-inventory-pages`, and `--grace-seconds` bounds; reaping inserts a
  coordinated `PURGED` `TaskInputPayload` tombstone to fence concurrent producers
  and revalidates canonical payload envelope bytes before backend deletion (#406).
- Add manual, fail-open task and workflow tracing primitives in
  `django_ray.tracing` (`TaskTracingCoordinator`, `TracingConfig`,
  `TraceContextEnvelope`, `AttemptAuthorityToken`) for callers that inject a tracer
  and explicitly invoke lifecycle hooks. Automatic enqueue, worker, Ray, workflow,
  and terminal-persistence instrumentation, distributed context propagation, and an
  OpenTelemetry adapter remain unimplemented. Enforce W3C `traceparent` and
  `tracestate` validation, strict
  redaction of arguments, results, `RuntimeEnv` payloads, credentials, and
  tracebacks, terminal-span fencing against caller-supplied current authority,
  and bounded child workflow spans per helper call (#369).
- Add bounded, chunked, k-ary tree-merged list-preserving workflow map result
  transport in `django_ray.workflow.map_transport`
  (`BoundedMapListTransportConfig`, `BoundedMapListAggregator`,
  `DownstreamMapListHandoff`), bounding live coordinator handles and out-of-order
  completion buffers while handing downstream steps one root reference and cleaning
  up pending leaf, chunk, and tree handles on failure or cancellation (#91).
- Add pull-driven, backpressure-bounded paged workflow map input streaming in
  `django_ray.workflow.paged_input` (`PagedMapInputConfig`,
  `BoundedPagedMapInputStream`, `PagedSourceProtocol`) with producer-ahead page,
  item, and byte caps, deterministic 0-based indexing across page boundaries,
  snapshot consistency (`PagedSnapshotDriftError`) and expired-cursor
  (`PagedCursorExpiredError`) guards, bounded `Retry-After` throttle backoff, and
  guaranteed source cleanup on downstream failure or cancellation (#94).
- Add strategy-neutral cross-run workflow concurrency coordination and shared
  external-service budgets in `django_ray.workflow.concurrency`
  (`ConcurrencyScopeSpec`, `OverlapPolicy`, `WorkflowConcurrencyCoordinator`,
  `ExternalServiceBudgetSpec`, `SharedServiceBudgetController`), supporting
  `ALLOW`, `QUEUE`, `REJECT`, and `COALESCE_LATEST` overlap policies with monotonic
  fencing tokens, priority/FIFO queuing, TTL lease reclamation, per-run
  anti-starvation caps, and `Retry-After` cooldowns (#95).
- Add [ADR-0007](https://github.com/dariuszpanas/django-ray/blob/main/adrs/adr-0007-durable-step-checkpoints.md)
  and the Ray-free fail-closed durable step checkpoint state machine in
  `django_ray.workflow.checkpoints` (`CheckpointableNodeSpec`,
  `DurableStepCheckpointEnvelope`, `NodeResumabilityClass`,
  `SideEffectDisposition`, `WorkflowCheckpointResumePlanner`). Enforce pinned plan
  fingerprint matching, strict prior-attempt/generation fencing, indeterminate
  side-effect refusal, transitive dependency-cone invalidation, and committed
  non-idempotent downstream protection; outer-task replay from the entry node
  remains the runtime retry boundary until durable checkpoint storage is integrated
  (#289).
- Add the Execution Mode and Task Pattern Decision Guide to
  `docs/configuration.md` and `llms.txt`, document `django_ray_worker_ready` and
  `django_ray_benchmark_workflow_progress` in the CLI reference, audit historical
  ADRs `0001` through `0006`, and record sanitized KubeRay adopter evidence in
  `docs/investigations/adopter-records-v1.md` (#684).

### Changed

- Raise the 0.8.0 Ray minimum and contributor lock to 2.60.0, align
  current deployment images, CI minimums, and the application-owned Data recipe,
  and update the dormant exact-version target probe without activating target
  routing. Preserve historical qualification artifacts and require fresh Linux,
  cold-Ray application, and coordinated upgrade evidence for the new tuple.
  Add released 0.7.1 to database preservation coverage and select it for all four
  native upgrade scenarios, retaining older baseline and receipt history.
  Python 3.15 remains preparation-only; the Ray Client startup limitation and
  empty native Compiled Graph capability set remain in force. See the
  [Ray 2.60 review](compatibility.md#ray-2601-baseline-for-090) for authentication,
  RuntimeEnv, Data, and security changes. Release acceptance requires the final
  candidate's applicable qualification evidence.
- Upgrade repository YAGA tooling and GitHub Actions integration to released YAGA
  `0.5.0` (`yaga-cli==0.5.0` and SHA-pinned root `dariuszpanas/yaga` Marketplace
  Action), enforce `required-version = ">=0.5.0"` and `yaga policy check --strict`
  across all tracked `.yaga` policies, add pull-request description validation
  (`.yaga/description-policy.toml`) to `Commit Messages` for non-Dependabot pull
  requests, and add automated Codex pull-request review verdict publication
  (`.yaga/agent-review-policy.toml`, `pr-review.yml`, and `pr-review-wake.yml`) paired
  with repository ruleset enforcement requiring one approving review and resolved
  review threads (#697). Package runtime dependencies are unchanged.
- Advance `COMPILED_GRAPH_POLICY_VERSION` from 3 to 4, requiring `fastrlock` in
  Compiled Graph dependency profile closure checks alongside `ray`, `numpy`,
  `pyarrow`, and `cupy`, record the `2026-11-01` Ray `2.58.0` capability review
  artifact while retaining an empty verified capability set, and verify the
  expanded `django_ray/workflow/` module layout in built wheels (#159).
- Require Linux for `scripts/coverage_debt.py` phase execution and
  `django_ray.runtime.compiled_graph_probe` subprocess execution, retiring their
  native Windows Job Object and `taskkill` process-tree fallbacks while keeping
  resource-free report rendering, tracker updates, and fail-closed capability
  guards usable on all developer hosts (#456).

### Fixed

- Preserve the configured workflow progress reporting policy when selecting
  `auto` or `dynamic_tasks` execution explicitly. Global `disabled` and
  `terminal_only` settings no longer silently become `full`; strategy inspection
  and execution agree, explicit reporting overrides retain precedence, and local
  execution keeps its disabled-reporting boundary.
- Replace the local setup Job before applying a deployment profile so returning
  from co-resident to full does not fail on an immutable Job template. Preserve
  the Namespace, component Secrets and PVCs, and bound each setup PostgreSQL
  connection attempt to two seconds without increasing deployment deadlines.
- Align the guarded KubeRay protocol gate with the retired inline-carrier
  contract: require released v0.4 requests to fail before invocation and verify
  supported same-job recovery through current managers and rq2. Preserve the
  deferred-row, unsupported-protocol, target-authentication, and cleanup checks;
  mixed-version execution remains unsupported (#703).
- Give sample Grafana a 180-second startup-probe budget and wait for its rollout
  before the guarded KubeRay gate checks authentication. Raise its memory limit
  from 256 MiB to 512 MiB after bounded cgroup diagnostics showed reclaim pressure
  and dashboard import timeouts; changing only memory restored all eight imports.
  Retain the 200m CPU limit, resource requests, and steady-state readiness/liveness
  probes, and align the monitoring qualification envelope and profile totals (#703).
- Prevent disconnected `ray_core` (`--local` and `--cluster`) workers from claiming
  `QUEUED` tasks while `ray.is_initialized()` is false, hand back remaining unsubmitted
  claim-batch items if the Ray driver disconnects mid-batch, clear stale Ray Core task
  references immediately on broken-session teardown even when reconnection fails, and
  renew `TaskWorkerLease` heartbeats across signal-interruptible reconnect backoff waits
  (#699).
- Align `k8s/base/django-web.yaml` liveness and readiness probes with `/api/livez`
  and `/api/readyz`, return HTTP 503 from `/api/readyz` when the database is
  unhealthy, add `django_ray_worker_ready` liveness and readiness probes to the
  `kuberay-kind` and `dev` worker overlays, and defer large input/result/traceback
  columns during worker recovery and claim-candidate scans (#688, #689).
- Require `pyasn1>=0.6.5` in published runtime metadata, minimum-direct CI, built
  distributions, and the contributor lock to exclude the four upstream `pyasn1`
  `0.6.4` advisories (`CVE-2026-119194` through `CVE-2026-119197`).
- Clear `last_heartbeat_at`, `cancellation_status`, and `cancellation_error` when
  re-queueing automatic retries in `record_failure(..., retry=True)`, and clear
  stale `error_message`, `error_traceback`, `cancellation_status`, and
  `cancellation_error` when claiming a `QUEUED` task in `claim_and_process_tasks()`.
- Prefer `runner.get_pending_handle(...)` and `runner.cancel_pending(...)` in
  `request_cancellation()` so composite Ray Core job IDs (`{ray_job_id}:{ray_task_id}`)
  cancel via the generation-fenced in-memory handle.
- Re-raise `(KeyboardInterrupt, SystemExit)` before best-effort `BaseException`
  handlers in workflow progress and terminal summary helpers.
- Reuse the validated in-memory accumulator across contiguous drain iterations in
  `WorkflowMapResultFold._fold_contiguous_in_context()` (#685).
- Refresh contributor lock (`uv.lock`) minor and patch dependencies (`certifi`
  `2026.10.23`, `multidict` `7.2.1`, `opentelemetry-api` `1.45.2`, `virtualenv`
  `21.15.1`, `boto3` `1.43.122`, `django-ninja` `1.7.3`, `ruff` `0.17.3`, `ty`
  `0.0.95`, `pytest` `9.2.0`, and `zensical` `0.0.73`), and bound disposable OCI
  registry Go heap (`GOMEMLIMIT=64MiB`, `GOGC=25`) and page-cache pressure during
  `monitoring-qualification.yml` candidate image push before restoring the runtime
  `128 MiB` cgroup limit for Kind qualification (#695).

### Upgrade notes and known limitations

Follow the [0.7.1 to 0.8.0 upgrade guide](deployment/upgrading-from-0.7.md).
Coordinate the package, task managers, and Ray cluster update after stopping
producers and draining old work. This release adds no database migrations over
0.7.1; database/artifact backups and a rehearsed rollback boundary remain required.

Python 3.15 remains preparation-only, and native Compiled Graph retains an empty
verified capability set. The [Ray Client startup limitation](compatibility.md#ray-client-startup-limitation)
and [Python 3.13/3.14 shutdown investigation](https://github.com/dariuszpanas/django-ray/issues/557)
remain unresolved; passing qualification samples do not establish repairs.

## [0.7.1] - 2026-10-27

### Fixed

- Require `msgpack>=1.2.3` for the upstream security repair and update the
  contributor lock. Validate this floor in the minimum-dependency lane, built
  distributions and installed packages. Accept newer `pyasn1` releases while
  retaining its `0.6.4` security floor in the latest-dependency checks.
- Hide the task retry admin action from users without execution change permission;
  preserve the existing server-side permission check before retry selection.
- Align task cancellation action authorization with execution change permissions.
- Reduce `django-manager` readiness-probe startup work under the 250m application
  qualification profile by scoping `django_ray_worker_ready` startup to
  `django_ray`, allowing idle qualification manager polling to back off to 0.5s,
  and raising the manager readiness probe timeout to 20s. Passing the revised
  bounded profile does not establish CPU starvation as the cause of earlier
  failures or demonstrate sustained readiness under the previous probe bounds.
- Require `filelock>=4.2.1` and `virtualenv>=21.14.13` in package metadata and the
  contributor lock, with matching minimum-dependency and distribution checks.
  This includes upstream file-lock fixes and prevents temporary virtualenv caches
  from leaving dangling seed-package links. The virtualenv floor also includes
  the upstream Bash prompt-escaping repair. Document environment recreation and
  the coordinated upgrade required for applications sharing `SoftReadWriteLock`
  paths across filelock 3 and 4.
- Include released 0.7.0 in the database upgrade matrix and select it for all
  four native upgrade recipes. Retain historical baselines, the 0.4.0 caller
  default and historical advisory receipts without claiming release acceptance.
- Retain a bounded, secret-free worker-readiness follow-up when application
  qualification rejects an unready manager, and fixed reasons for web/manager
  log acquisition or coverage refusals. Preserve the original failure, observation
  deadline, byte bounds and strict readiness/coverage requirements; classification
  does not repair or accept an earlier failed run. Retain validated private
  readiness phase checkpoints across interrupted captures only after owned
  cleanup, and distinguish exact fixture exec-timeout events from fixed worker
  readiness reports without exporting event text or inferring a root cause.
- Restore worker-owned main-thread `SIGTERM` and `SIGINT` handlers after local,
  Core and Client Ray initialization, including failed attempts, reconnects and
  initialization by command-created runners after connection loss.
  A later signal no longer uses Ray's exit handler to interrupt graceful handoff
  before lease release and disconnection. Embedded helpers preserve their
  existing signal-ownership boundary; native shutdown crash diagnosis remains
  separate.
- Preserve the cluster-mode worker's selected address when a command-created
  Ray Core runner must initialize after connection loss. Startup, reconnect and
  submission use that address instead of an independent environment/default
  lookup. Standalone runners, local-mode setup and existing initialization
  failure handling remain unchanged; this does not add cluster-identity fencing.
- Retain input/request objects when raw and percent-encoded cloud references or
  native and wrapped request references identify the same physical object. Check the
  bounded physical alias set before purge and coordinate producer refusal with
  the existing alias row lock. Canonical producers now refuse legacy aliases,
  including tombstones. Preserve supported readers and existing unaliased legacy row reuse,
  but refuse new hand-built legacy registry identities; do not rewrite or
  automatically reconcile references. Validate prepared input envelope bytes
  before registration so requests cannot acquire a second native input identity.
- Verify filesystem payload size and digest in bounded chunks before cleanup.
  Refuse historical mismatched references, corrupt or unreadable objects, and
  observed file replacement without deleting their bytes. Already absent objects
  remain successful no-ops; cleanup now requires read permission and a hash read.
- Require Linux before the pinned Compiled Graph pilot's private timeout self-test
  launches a child, and remove its native Windows fallback. Preserve the host-side
  Windows containment used for Docker and Kubernetes commands.
- Preserve caller-owned memory tracing in the workflow-progress storage benchmark,
  clean up sampler-owned tracing after failed measurements, and select a node from
  the bounded read page when the representative collector contains over 100 nodes.
- Preserve unsuccessful doctor supervisor exits after a success receipt. With
  confirmed cleanup, the affected probe reports `unavailable` / `probe_failed`
  while retaining its other completed observations.
- Revalidate reused task-input and Ray Job request objects under the registry
  lock before attachment. A purge that deleted an object but lost its provider
  acknowledgement or rolled back its database tombstone can no longer make a
  waiting producer trust an `ACTIVE` row with missing bytes. Preserve retained
  namespaces, supported legacy reference spellings, and the existing lock order.
  Reused registrations verify exact bytes before attempting an immutable recovery
  write, retaining readable legacy URIs even when the writer cannot encode them.
- Require Linux before the workflow-progress preparation benchmark creates
  workspaces or starts workers. Remove its native Windows process fallback and
  macOS RSS conversion while preserving bounded Linux descendant cleanup and
  resource-free report validation on developer hosts.
- Require patched `certifi>=2026.10.19` and `opentelemetry-api>=1.45.1` in
  published dependency metadata and the contributor lock; the effective
  `virtualenv>=21.14.13` floor and environment-recreation guidance are listed above.
  Keep the locked OpenTelemetry family coordinated at 1.45.1/0.66b1 and validate
  these floors in the minimum-dependency lane, built distributions, and installed
  wheel. Upgrading virtualenv alone does not regenerate existing launchers.

### Upgrade from 0.7.0 to 0.7.1

This Beta patch requires a coordinated upgrade. Complete the steps below before
resuming normal task submission.

1. Follow the [coordinated Beta upgrade](reference/input-storage.md#rolling-upgrade):
   stop producers and cleanup, drain or reconcile active work, then stop all old
   workers and other writers. Back up the database, referenced artifacts and
   encryption keys, and verify restore before replacing the cohort. Keep old
   producers and purgers stopped; mixed-version rolling execution is unsupported.
2. Rebuild application and worker images and recreate affected virtual environments
   with the [updated dependency floors](compatibility.md#dependency-policy).
   Updating virtualenv alone does not repair existing launchers or seed-package
   links. Applications sharing filelock `SoftReadWriteLock` paths must upgrade
   every participant together because filelock 3 and 4 use incompatible protocols.
3. Restart workers with the updated package to receive the signal-handler and
   selected-cluster fixes. The signal-handler repair does not establish a cause
   or repair for the separate [shutdown-crash investigation](https://github.com/dariuszpanas/django-ray/issues/557).
4. Grant filesystem cleanup processes read access and allow for the additional
   hash-read I/O: cleanup now checks each existing payload's size and digest in
   bounded chunks before deletion. Corrupt, unreadable, mismatched or observed
   replaced objects are retained; already absent objects remain successful no-ops.
5. Review [legacy registry aliases](reference/input-storage.md#request-reference-discriminator)
   before resuming enqueue. Canonical enqueue can refuse an alias even when it is
   a `PURGED` tombstone. Investigate with producers and cleanup stopped, preserving
   registry and execution references. Do not delete tombstones or rewrite isolated
   references to bypass refusal; reconciliation needs a separately reviewed,
   consistent object-and-reference migration.

Rollback requires stopping writers and restoring the matching pre-upgrade database,
referenced artifacts and required encryption keys. Reconcile work and external
effects accepted after the backup; restoring it loses those later writes.
Read-only access by 0.7.0 does not qualify restarting its writers against data
changed by 0.7.1.

Deployments upgrading from 0.6.0 must also complete the
[0.6 to 0.7 upgrade guide](deployment/upgrading-from-0.6.md).

### Known limitations

An intermittent Python 3.13/3.14 process-exit failure after passing tests remains
under investigation in [#557](https://github.com/dariuszpanas/django-ray/issues/557).
The worker signal-ownership fix does not establish a cause or repair for this
separate failure.

## [0.7.0] - 2026-10-18

### Added

- Add database-scoped common worker lease authority in migration 0028. Mismatched
  workers and operational callers fail closed before lease mutation, while
  read-only status distinguishes unavailable authority from absent capacity.
  The new `django_ray_lease_policy` command changes the default 60-second authority
  only with revision-checked intent and a stopped, drained cohort.
  Native crash rehearsals use this public transition before their six-second
  recovery scenario and restore the authority after shutdown, preserving
  retained task, attempt, workflow and lease history.
- Add bounded `django_ray_runtime_env` dry-run/check and explicit rewrite/rewrap
  maintenance for identified retained RuntimeEnv snapshots. Preserve captured
  identity and attempt history with envelope-only compare-and-set updates;
  retain malformed, missing-key and uncertain rows with fixed diagnostics.
  Current-table verification never authorizes retirement of backup keys.
- Add opt-in `RUNTIME_ENV_STORAGE_MODE="required"`: encrypt new snapshots and
  refuse plaintext execution and manual/automatic retry before submission or
  history mutation. Existing modes remain dual-read and the default is unchanged.
- Add an advisory YAGA test-planning pilot that compares proposed selections
  with the existing five-workflow qualification policy. An explicit manual run
  can exercise all eight workload cells through the existing workflows.
  Selective execution remains disabled, required checks remain unchanged, and
  this catalogue does not replace the separate transaction, data-upgrade,
  installed-artifact or deployment obligations. See the
  pilot contract (subsequently retired).
- Normalize authenticated qualification receipts and evaluate advisory plans with
  YAGA. Retain source-bound publication timing and explicit unavailable comparisons;
  these observations do not establish selective execution savings or release approval.
  The first hosted observer failed after all workload cells passed; its feedback
  remains unavailable pending [investigation](https://github.com/dariuszpanas/django-ray/issues/644).
- Add a blocking Python 3.15 preparation job that builds distributions, compiles
  source, and runs selected tests against an installed wheel without Ray. Full
  runtime support remains Python 3.12–3.14 until upstream Ray wheels and complete
  runtime qualification are available.
- Add bounded Linux read-only diagnosis through `django_ray_doctor` and
  `python -m django_ray.doctor`. Reports observe scalar configuration, migration,
  protocol, lease, work and registered-cleanup state without hydrating task
  callables or payloads. Remote readiness, capacity, artifact availability and
  orphan inventory remain unavailable, so an otherwise clear report returns
  incomplete exit status 2. This does not authorize maintenance; trusted settings
  imports are not sandboxed.
- Extend the owned application qualification with two invalid encrypted
  RuntimeEnv cases per Ray generation: changed ciphertext and an unavailable
  key. Require manager refusal before dispatch, no retained submission or result
  identity, and retry HTTP 409 preserving execution and attempt fields. These
  selected refusal cases do not certify the complete deployment catalogue.
- Add direct Jobs qualification before and after cold Ray replacement. Require
  exact request carrier/registry binding, one effect across manager replacement,
  and missing-request refusal before setup or callable execution without retry.
- Add controlled Core and Jobs cancellation qualification with actual progress,
  a completed no-cancel control, and independent callable or original-driver
  exit observations. Accepted cancellation and durable state remain distinct
  from observed stopping; arbitrary descendants and external effects are outside
  this proof. Cancellation policy is unchanged ([#626](https://github.com/dariuszpanas/django-ray/pull/626)).
- Add ordinary-result presentation checks for seeded current and archived Admin
  rows and the current API: escaped server HTML, sensitive-value redaction,
  anonymous denial and raw-row preservation. These checks do not establish
  browser execution or task-produced-result behavior.
- Add bounded monitoring recovery qualification with real Prometheus targets,
  Grafana access checks, dashboard reimport after Grafana replacement, and one
  rendered legacy Ray panel bound to its CPU query. Require exact source/image
  correspondence and owned cleanup; cold Ray and the broader release matrix
  remain separate ([#627](https://github.com/dariuszpanas/django-ray/pull/627)).
- Extend native upgrade qualification with installed `--sync` and dedicated
  Core worker observations on SQLite and PostgreSQL. Require actual consumption,
  exact ownership, unchanged unselected work, graceful stopping, inactive leases
  and owned-row cleanup while preserving history. These mode checks do not
  establish equivalence to every deployed manager configuration.
- Exercise the shipped sync and ML queue manager commands in the owned
  application image, using source-derived temporary Deployments within the
  existing resource footprint. Require consumption, preserved unselected work,
  and graceful stopping. Confirm temporary-controller removal before restoring
  the original manager, and require row cleanup and history preservation for
  acceptance.
  The separate phase allows 135 seconds for sequential observation and reserves
  45 seconds for cleanup, retaining fixed failure diagnostics. An ML queue
  observation does not qualify an ML framework.
- Require all twelve anonymous-denial, invalid-credential-denial and authorized
  Ray Dashboard, Jobs, Client and GCS observations in monitoring qualification.
  Use the owned authenticated head and retain only fixed facts. Authentication
  does not establish target compatibility or execution claim authority.
- Extend the selected application catalogue with bounded protected HTTP/log and
  live driver-argument observations, unsupported queued-work preservation and
  pre-invocation refusal, and the fixed reservation-failure workflow example.
  Require each assertion before and after cold replacement, with fixed-fact
  diagnostics and owned cleanup. These checks retain execution protocol 1 and
  the existing resource footprint; they do not activate a new target protocol
  or establish arbitrary process-surface secrecy. The refusal fixture ships its
  executor by value, matching the production Core runner's generic-head setup.
  Protected-log failures retain only fixed phase and failure categories; raw
  logs, subprocess responses and exception text remain private. The status
  command allows seven host seconds around its four-second private checker,
  including transport and initial module loading, within the unchanged
  30-second observer. Bounded read-only PostgreSQL projections avoid repeating
  Django/Admin initialization in private checks while preserving the shared
  row, envelope and task-identity assertions. It adds no retry or resource
  allocation.
- Document the coordinated 0.6.0 to 0.7.0 Beta upgrade procedure and add the
  released 0.6.0 source baseline to database and native qualification. Historical
  0.4.0 and 0.5.0 database rehearsals remain available. Final-candidate
  qualification is still required before release.
- Add manual, nonpublishing candidate qualification that binds one build to the
  exact current-main source, verifies separate wheel and source-distribution
  installations on Python 3.12–3.14, and audits their resolved dependencies.

### Changed

- Update the package README with the Beta upgrade, shared lease policy, RuntimeEnv
  maintenance and doctor boundaries; clarify configured worker-mode selection.
- Pin isolated repository checks, the commit Action and advisory planning/evaluation
  to released YAGA 0.3.0. Package runtime dependencies and required gates are unchanged.
- Align the disabled Compiled Graph pilot's django-ray source pin with the
  0.7.0 candidate. Its historical runtime profile remains unchanged; this does
  not enable Compiled Graph or promote its prior cleanup evidence.
- Document public Linux CI, finite test stages and hosted qualification
  entrypoints in the Docker, Kubernetes, latency, results and runtime guides.
  Separate source tests from installed-package evidence and optional historical
  adapter contracts; exact archive examples disable newline conversion.
- **Stored-reference compatibility change:** New Ray Job request references use
  the `rq2ref:v1:` discriminator within the existing 500-byte limit. Current
  readers and authorized cleanup preserve canonical historical references;
  current attachment refuses native registry aliases, and cleanup retains
  ambiguous aliases. Stop old writers and cleanup during upgrade. After new
  wrapped references are stored, rollback to 0.6.0 requires an independently
  restored pre-upgrade database and matching artifacts, with later writes
  reconciled. Removing the prefix is not a supported rollback path. Execution
  protocol 1 remains unchanged.
- Refresh eleven locked dependencies and update generator annotations for the
  current type checker. The supported Linux runtime remains Python 3.12–3.14
  with Ray 2.58 or later.
- Explain scoped exceptions for required OpenTelemetry prerelease dependencies
  when an installation project enforces a stable-only resolver policy. Ordinary
  installation with the default policy is unchanged.
- **Breaking deployment boundary:** Update the bundled monitoring images to
  Prometheus 3.13.4 LTS and Grafana 12.4.12. Prometheus 3 data cannot be read by
  the formerly bundled 2.48 image. Persistent deployments need compatible
  backups and the upstream upgrade procedures; the sample remains ephemeral.
  Back up Grafana configuration, plugins and its database separately; the sample
  does not qualify persistent monitoring-data migrations. No Django database or
  execution-protocol migration is introduced.
- Add `python /scripts/import_dashboards.py --once` to restore generated Ray
  dashboards after ephemeral Grafana replacement. The command confirms every
  generated dashboard UID and returns nonzero on a failed import, while the
  default sidecar keeps its existing lifetime. Imports overwrite generated
  dashboards; bounded reads and retries do not imply a hard wall-time deadline.

### Fixed

- Select latency qualification when its shared Docker scenario helper changes,
  alongside the existing native and cancellation consumers. The advisory YAGA
  policy retains that dependency and adds exact ownership for eight reviewed
  application-test files; unknown paths and full triggers still select the
  complete catalog, and selective execution remains disabled. Explicit new
  lease-policy module and command triggers cover their affected qualification
  consumers without relying on another file changing alongside them.
- Keep strict Ray Job request-refusal diagnostics from importing application
  settings through configurable redaction. Fixed refusal output and exit 78 are
  preserved; ordinary execution retains configured redaction
  ([#628](https://github.com/dariuszpanas/django-ray/issues/628)).
- **Breaking CLI change:** Bound `django_ray_purge_inputs` to finite registry,
  attachment, and output budgets. The default now stops after 100 candidates
  and returns status 2 when continuation or incomplete attachment evidence
  remains. Update scheduled cleanup to retain every page's JSON outcome and
  follow the opaque cursor with the same explicit deletion mode. Pass it as
  `--cursor=TOKEN` so a token beginning with `-` remains a value. Repeating the
  original command can revisit retained leading rows. A fresh pass revisits
  unresolved candidates and concurrent earlier-key inserts. Oversized histories
  remain retained, dry-run remains the default, and no hard I/O deadline is
  implied. Cursor tokens keep storage locations private and become invalid on
  Django `SECRET_KEY` rotation.
- Preserve required Base64 padding for Compiled Graph diagnostic child payloads
  across Python 3.15's changed URL-safe decoder default.
- Import Admin URL quoting helpers directly from the standard library so Django
  startup does not depend on Django's incidental re-exports.
- Include shared SQLite readiness contracts in monthly coverage collection while
  keeping PostgreSQL-only and Ray tests in their separate phases.
- Retain fixed HTTP caller, substage, deadline and retry categories in failed
  qualification receipts without exposing paths, identifiers or raw exceptions.
  A bounded locked-Gunicorn experiment separately demonstrates a single-worker
  recycling gap and its no-recycle control. The owned acceptance fixture disables
  spontaneous request-count recycling while keeping its declared lifecycle
  faults. Production defaults, timeouts and retry policy remain unchanged; this
  does not establish the cause of earlier timeout samples.
- Bound acceptance-fixture actor cleanup and tolerate disappearing process entries
  while observing exit. Retry one workflow HTTP GET after a confirmed disconnect
  or reset before any response status, within the original request budget;
  timeout and write failures remain strict. These are qualification controls,
  not changes to production retry or cancellation policy.
- Retry transient CI metadata reads at most three times across the entire
  checkpoint after the initial read, within the existing 1080-second deadline.
  Pending polls do not replenish the retry allowance. Keep exact
  source, run and attempt checks and fail closed on permanent or malformed
  responses and completed CI failures. These metadata-read retries do not retry
  qualification workloads or change application HTTP policy.

### Known limitations

- Ray Client startup and native shutdown investigations remain separate from
  these fixes. A passing retry or pytest result does not establish a native
  crash repair; final-candidate review includes observed process exits and
  cleanup. See [compatibility](compatibility.md) and the
  [shutdown investigation](https://github.com/dariuszpanas/django-ray/issues/557).
- The release remains Beta and requires the standard acceptance profile.
  Standard-profile proof does not certify the constrained diagnostic envelope
  or establish the cause of its earlier readiness failure
  ([#608](https://github.com/dariuszpanas/django-ray/issues/608)). The
  [1.0 readiness decision](one-zero-readiness.md) remains separate.

### Security

- Require patched `multidict>=6.9.1`, `urllib3>=2.8.0`, and
  `virtualenv>=21.7.13` in package metadata and the contributor lock. This repairs
  runtime dependency audit failures and protects fresh installs of Ray's
  mandatory dependency graph without changing the Ray support floor.

## [0.6.0] - 2026-09-27

### Changed

- Add a diagnostic-only application qualification profile with a zero-logical-CPU
  350m Ray head and a one-logical-CPU 500m worker. Retain bounded progress actor and
  snapshot task state after failure. Standard acceptance resources and package
  scheduling remain unchanged; profile inputs do not establish observed placement.

- **Breaking:** Full workflow reporting publishes bounded terminal graphs by
  default and no longer writes live schema-v2 snapshots. Remove
  `WORKFLOW_PROGRESS_SCHEMA_V3_PILOT`, including explicit `False`, apply migration
  `0027`, and drain old workers. Historical readers remain supported. Lifetime
  admission is capped at 512 nodes and 2,048 edges; overflow preserves the task
  outcome and attempts a summary with unavailable detail instead of a partial graph.
  Leaves capture one latest progress value locally; final Ray outcomes settle the
  graph after retries. Terminal-only and disabled remain actor-free. Live and
  higher-scale reporting remain separate work.
- Store bounded terminal reporting counters atomically with graph detail. Benchmark
  schema 4 reads these counters without a legacy snapshot and distinguishes map
  producer traffic from successful final leaf captures. Missing historical counters
  are unavailable evidence, not zero cost; logical bytes do not measure physical
  Ray mailbox memory or network traffic.
- **Breaking:** Bound current task completions no longer fall back to an
  identity-free legacy outcome when strict encoding fails. Nonfinite results or
  unrepresentable diagnostics produce a fixed, identity-bearing failure without
  automatic retry. Assess application effects before manually retrying; the task
  may already have run. Historical completion readers remain available.
- Separate enqueue, claim observation, submission acknowledgement, callable
  execution, receipt waiting and persistence observations in the bounded Job
  latency fixture. Preserve raw phase timestamps, deliberate hold time and the
  distinction between observed boundaries and internal Ray/database timings.
- **Breaking:** Refuse execution and retry of historical tasks without a captured
  RuntimeEnv identity instead of resolving today's default environment. Existing
  history remains readable; enqueue new work explicitly under current settings.

- **Breaking:** Retire independently bound inline Ray Job payload execution.
  `--payload-b64` now refuses even valid `rq1` requests before application setup;
  current `rq2` stored request references remain supported. Drain old producers
  before upgrading. Historical readers and strict-family rejection remain.
- **Breaking:** Reject durable workflow leaves that carry a task or workflow
  identity without a bound nested request, before application setup or progress
  publication. Current strict requests and standalone workflows remain supported;
  drain old producers before the coordinated Beta upgrade.

- **Breaking:** Refuse unversioned Ray Job payloads and positional Core
  durable-task submissions before application setup. Current independently
  bound requests remain supported. Drain old work and stop old writers before
  upgrading; rejected or uncertain work is never silently replayed. Historical
  data readers and standalone nested workflow execution are preserved.
- Match the polling qualification control and fast cases at three tasks each,
  with bounded SQL/HTTP completion-window observations and a disposable hosted
  Linux runner. These fixture measurements do not establish production speedup
  or isolate every execution phase.
- Bound small terminal workflow graph preparation to finite input bytes, values,
  depth, nodes and edges, and use the canonical in-memory preparer instead of
  acquiring SQLite spill storage. Preserve stored topology/detail, redaction and
  attempt ownership. The default terminal publisher uses this preparation path;
  its lifetime admission bounds are described above.
- **Breaking:** Admin dashboard links now require an explicit Django
  `RAY_DASHBOARD_URL` setting. The implicit localhost fallback is removed.
  Configure an address reachable from the operator's browser; local port-forward
  users must also set it explicitly. Reverse-proxy base paths are preserved and
  job/task identifiers are URL-encoded. Missing or invalid addresses show
  configuration guidance instead of broken links. See the
  [upgrade guide](deployment/upgrading-from-0.5.md).
- Replace commitlint with released YAGA 0.2.0 for the required `Commit Messages`
  Action, local hook and Make commands, preserving the existing structural rules.
  Add isolated commit/title spelling checks with pinned Typos 1.50.2. Trusted
  same-repository Dependabot PRs retain their narrow commit-policy exemption;
  repository spelling and ordinary CI still apply. Node.js/npm are no longer
  needed for the commit hook.

### Fixed

- Qualify matched first and warm workflow showcases before other Ray-generation
  probe tasks. Preserve first-run graph failures, inspect rendered/API history,
  give the pair its own bounded phase before the existing shared assertion budget,
  and keep the terminal publication deadline and hosted resources unchanged.

- Add an always-present Qualification Gate that requires complete current-PR
  success for applicable application, native upgrade and latency workflows while
  retaining their path filters and reporting explicit non-applicability.

- Make application, native upgrade and latency qualification follow the latest
  exact-source CI workflow attempt rather than an obsolete aggregate check.
  Preserve failure blocking, avoid draft-to-ready cancellation races, and log
  the selected run and attempt for review.
- Preserve workflow lifecycle capacity under progress saturation by evicting
  replaceable display progress before rejecting structural or terminal updates.
  Retain observed map fanout counts and report display drops separately from
  invalid ingress. Structural data that cannot fit still fails explicitly. This
  bounds retained actor state; the default terminal publisher additionally enforces
  the lifetime node and edge admission limits described above.
- Settle workflow graph leaves from final Ray retry outcomes instead of retaining
  the first transient failure. A separate bounded metadata result preserves the
  successful invocation's preview and progress even when worker events arrive
  late. Application values remain separate and callable exceptions retain Ray's
  retry behavior. Uncertain metadata disables publication without replaying work.

- Explain disabled workflow reporting on the Admin graph endpoint when the
  current attempt has no publication. Infer only a bounded valid current policy;
  malformed, oversized and archived selections do not invent graph history.

- Timestamp task claims after selecting their locked rows so a concurrently
  committed enqueue cannot appear to start before creation. Recheck queue
  deadlines after selection and leave newly expired tasks for the bounded expiry
  sweep without starting them.

- Prevent application qualification from rejecting a heartbeat committed during
  its lease read as a future timestamp. Retain stale/future checks and emit
  fixed failure codes without exposing exception messages or RuntimeEnv data.
- Coalesce coordinator map progress behind one outstanding acknowledgement and
  one latest-value slot, including forced updates. Hand off at most one final
  value before the terminal lifecycle event. This bounds each map producer;
  the default terminal publisher additionally enforces lifetime graph admission
  across producers and retries.
- Serialize concurrent updates and terminal handoff within a shared leaf-local
  workflow progress session. Preserve its one-outstanding-call bound and coherent
  terminal counters when threads report progress or finish at the same time.
  This does not establish a workflow-wide bound across separate producers.
- Treat legacy Ray Job failures without trusted completion as `LOST` with unknown
  application effects, without fetching job logs or automatically retrying.
  Missing or malformed terminal completions retain the existing grace period,
  then become `LOST` rather than authorizing replay, even after Ray reports success.
  Preserve exact worker/job/attempt/generation/completion fences and historical
  records; current authenticated Ray Job completions and retries are unchanged.

- Explain unavailable Admin workflow graphs using the saved reporting policy and
  publication state, including unfinished runs, terminal-only or disabled
  reporting, expired detail and missing historical publications. Direct oversized
  views to retained paginated API detail where available. These messages do not
  guarantee publication or reconstruct missing historical graphs.
- Preserve precise sample search-result types and installed-wheel dependency
  checks under updated type-checker and cryptography releases.

### Added

- Add a fixed 65-step workflow qualification case that crosses the saved-plan
  node limit while checking complete authenticated API/Admin graph output.
  This covers the saved-plan limit; the separate 101-node case below covers the
  Admin graph ceiling, and Chromium observations cover rendered behavior.


- Add a fixed 101-node application qualification case for Admin display limits,
  requiring retained paginated API detail and an honest empty Admin response.
  This does not extend the default publisher's limits or establish rendered
  browser behavior.

- Extend the disposable application workload with bounded Chromium checks of
  rendered current and archived Admin graphs and reporting-policy explanations.
  Browser checks alone do not establish full release acceptance.

- Add a supported read-only worker-lease readiness API and management command
  with exact queue/hostname selection, optional worker ID, fixed JSON and exit
  codes. The Kubernetes worker example now checks lease readiness instead of
  treating the presence of Python as readiness. This does not attest Ray
  connectivity or available task capacity.
- Document a Kubernetes execution golden path, browser-facing dashboard access,
  workflow Admin expectations and private worker-owned temporary storage for
  graph preparation. Clarify that successful task execution does not guarantee
  graph publication.
- Add a [post-0.5 upgrade guide](deployment/upgrading-from-0.5.md) covering explicit
  settings, stopped writers, preserved artifacts and encryption keys, independent
  restore, rollback boundaries and deployment-specific acceptance.
- Qualify pilot workflow publication over authenticated API/Admin HTTP on cold
  Ray, covering full and terminal-only success/failure, archived retry recovery
  and cleanup. Final qualification also exercises default terminal publication.
- Add immutable 0.4.0/0.5.0 upgrade baselines and bounded hosted Linux rehearsals
  for Core, Jobs, Jobs-manager crashes and Core/Ray loss, including independent
  restore and preserved history. These fixtures do not replace final-candidate
  upgrade acceptance.
- Run pinned YAGA workflow reference/security checks and repository-wide Typos
  checks over documentation, source, tests and configuration in development and CI.
- Allow development changelog entries before the next package version is chosen;
  release validation still requires an empty `Unreleased` section.

## [0.5.0] - 2026-09-13

### Ray 2.58 baseline

- Document the unresolved [Ray Client startup race](compatibility.md#ray-client-startup-limitation)
  tracked in upstream #63202. The Ray 2.58 floor does not fix it; investigation
  and requalification are deferred to 0.6.0 or later after an upstream fix.

- Raise the required Ray version to 2.58.0, align the locked dependency, sample
  images, Ray Data recipe, CI lanes, and dormant target probe, and retain exact
  manager/head/worker runtime matching. Upgrade all components together through
  the [coordinated Beta procedure](stability.md#coordinated-beta-upgrades).
- Include upstream Dashboard log-path validation, repeated-cancellation and child-process
  cleanup fixes, plus the optional Data nested-Parquet/Lance and Serve authentication
  fixes. The [compatibility policy](compatibility.md#supported-versions) describes
  the affected boundaries; application cancellation and durable recovery fences remain.
- Owned local test runtimes now wait for their subprocesses during teardown and
  failed-start cleanup. Ray Client shutdown and production worker deadlines are unchanged.
  Compiled Graph remains disabled, and its historical cleanup evidence is not promoted
  by this dependency update.

### Sample admission and deployment security

- Recreate the sample PostgreSQL pod during profile transitions instead of
  overlapping database writers against the same persistent volume.
- Allow 6 GiB for the co-resident Ray head and 9 GiB across its namespace.
  The full profile allocates 8 GiB to its head and 2 GiB to each worker,
  retaining its total memory budget while accommodating Client and Jobs processes.
  The prior 2 GiB head limit can kill Ray 2.58 dashboard subprocesses during
  startup, leaving Jobs unavailable despite a ready Ray pod. CPU ceilings stay unchanged.
- Accept the explicit internal web Service hostname used by Prometheus and
  the co-resident loopback forward, while retaining explicit host allow-lists.
- Bound sample inputs, fanout and authenticated workload admission before
  enqueue. Separate demo authority from ordinary API access and disable stress
  routes by default. Shared request and outstanding-work budgets reject excess
  work with fixed responses and `Retry-After` headers.
- Remove reusable bootstrap credentials, require explicit superuser creation,
  and split generated credentials by component. Keep Ray and monitoring services
  private, require Ray token authentication, and use loopback-only local forwarding.

### Bounded distributed preparation

- Map/starmap construct strict requests inside their submission window and reuse
  a shared callable digest. Scatter accepts optional `max_concurrency` with its
  existing unbounded default and pickles each callable when its slot opens.
  Validated immutable request fragments are shared within one operation; exact
  wire bytes, item identities and full leaf-side validation are preserved.
  A later scatter serialization failure uses owned-child cleanup and retains the
  original error. Input/result lists and Ray argument transport are not streamed.

### Distributed failure cleanup

- Map, starmap, and scatter collectors request non-force recursive cancellation
  for outstanding owned children after submission failure, result failure, or
  caller interruption. Cleanup preserves the original exception and attempts the
  remaining siblings even if a cancellation fails. Successful ordering is
  unchanged. Cancellation does not prove quiescence, undo effects, or authorize
  automatic replay; the helpers add no blocking result drain.

### Ray Job completion polling

- Active Ray Jobs check durable completion receipts on a separate 250 ms schedule in fair
  batches of up to 32 tracked identities. Valid receipts release capacity before the slower
  recovery scan, without Jobs API polling or idle database queries. Existing lease, protocol,
  attempt, generation and cancellation fences still govern persistence and retry. Blocking
  database/storage work or recovery RPCs can still delay the single worker loop.

### Platform validation

- Linux is the supported execution target. Broad Make test commands and direct pytest selections
  containing native-Ray cases reject non-Linux execution before launching work. Windows compatibility
  is observed through a small advisory GitHub Actions packaging/import lane. Focused resource-free
  checks and host tools remain available on other developer platforms; full-suite evidence comes
  from explicitly bounded Linux execution or required exact-head hosted Linux CI.

### Upgrade from 0.4.0

- Add the [0.4-to-0.5 upgrade procedure](deployment/upgrading-0.5.md) and opt-in
  SQLite/PostgreSQL rehearsals for backup/restore, old-code reads after candidate
  writes, workflow graph data and encrypted RuntimeEnv artifacts. Jobs crash recovery
  preserves the same Job identity; Core manager-plus-Ray loss requires a visible
  `LOST` outcome before an explicit fixture retry. These checks do not certify the
  complete coordinated upgrade or safe replay of unknown external effects.
- Document the released 0.4 PostgreSQL workflow reader's read-only rollback limit:
  its topology query requires row locks and is rejected by a read-only transaction.
  Preserve the database fence instead of enabling old writers to display a graph.
- Durable backend result reads no longer import stored callable paths. They remain
  readable after a callable or queue is removed and preserve matching-task checks
  using successfully validated application declarations. Fetched results now contain
  read-only Task projections: execute new work through an explicit application Task,
  and persist a backend-alias/result-ID receipt instead of pickling a fetched Task or
  TaskResult. See [historical result reads](tasks.md#historical-result-reads).
- `RayTaskBackend.enqueue()` now rejects task/input read or write routing outside
  database alias `default` before publishing input, and pins its database writes to
  that connection. The supported [transactional receipt contract](tasks.md#transactional-enqueue-and-application-receipts)
  covers commit, rollback and savepoints; backend aliases are not database aliases.
  External objects remain outside the database transaction and require separate
  orphan cleanup. Deployments routing django-ray persistence elsewhere must adopt the
  supported default-database configuration before enqueueing.
- Private flat workflow and target implementation imports have moved without compatibility
  shims while the project remains Beta. Replace `django_ray.workflow_plans` with
  `django_ray.workflow.plans`, `django_ray.admin_workflow_graph` with
  `django_ray.workflow.admin_graph`, `django_ray.workflow_output_previews` with
  `django_ray.workflow.previews`, `django_ray.workflow_progress` with
  `django_ray.workflow.progress.runs`,
  `django_ray.workflow_progress_storage.prepare_workflow_progress_topology` with
  `django_ray.workflow.progress.preparation.prepare_workflow_progress_topology`, other
  `django_ray.workflow_progress_<name>` imports with `django_ray.workflow.progress.<name>`,
  `django_ray.ray_target_probe` with `django_ray.target.probe`, and
  `django_ray.target_<name>` imports with `django_ray.target.<name>`. The public
  `django_ray.workflows` module and persisted workflow protocols remain unchanged.
- The `0019_execution_protocol_schema` migration supports the exact published 0.4.0
  baseline at migration `0018`. It records existing executions and attempts as protocol
  `1`, but cannot prove the contract of retained nonterminal work written directly by
  pre-0.4 code. Drain, cancel, or audit that work before applying `0019`; the migration
  number alone does not prove which writer created a row.
- The seeded rollout policy remains dormant at active write protocol `1`, with legacy
  worker admission open. A code-only rollback to exact 0.4.0 retains `0019`, `0020`,
  and the legacy database defaults after upgraded task managers are stopped and
  reconciled. Reverse `0020` and then `0019` only in a separate stopped-writer
  maintenance window; reversal drops the protocol, provenance, capability, policy,
  token, and database-fence metadata.
- A preparatory private revision-checked coordination primitive now proves the database
  transition needed by a later operator adapter. It accepts closure only after its
  caller asserts that capability-unaware producers are retired and every legacy worker
  lease is durably inactive. Closing detaches inactive lease history before deleting
  the admission token; reopening never revives those identities and refuses while any
  nonterminal execution uses a protocol other than `1`. Operators must keep legacy
  admission open in this slice: it adds no supported command, mutable Admin action, or
  protocol `2` activation surface.
- Migration `0020` makes that rollback boundary persistent: while legacy admission is
  open, PostgreSQL and SQLite reject non-protocol-`1` nonterminal inserts and
  terminal-to-nonterminal transitions. PostgreSQL reopening fences execution writers
  before policy evaluation; installation refuses an already-open policy containing
  incompatible nonterminal work.
- Migration `0021` adds a dormant, attempt-scoped Ray Job request-reference column and
  types the shared payload registry as `task_input` or `ray_job_request`. Its Python and
  database default remains `task_input`, so released writers that omit the new column
  continue to register task inputs. Applying the migration alone does not activate rq2.
  Before resuming reference-only submissions, configure shared retrievable storage,
  deploy the exact final rq2 reader, retire released 0.4.0 and intermediate rq1 task
  managers, and close legacy admission through its reviewed revision/producer-retirement
  fence. Already submitted legacy/rq1 protocol-`1` jobs remain drainable; rq2 does not
  activate protocol `2`.
- Migration `0022` adds only dormant Ray-target identity, immutable policy revisions,
  and verified attestation history. Published 0.4.0 code ignores the new tables, so a
  code-only rollback retains `0022`; schema reversal is a separate stopped-writer
  operation that refuses while retained target history exists. After export or audit,
  deliberate maintenance deletion leaves the destructive reversal path available.
  Applying the migration does not assign a target to work, advertise worker capacity,
  or activate routing.
- Migration `0023` adds an unseeded, create-once relationship from an execution to one
  immutable target-policy revision. A future target-aware consumer must treat absence as
  unbound and fail closed; current workers remain target-unaware and do not consult the
  table. The row's creation time is not proof of enqueue-time selection. Current code has
  no binding writer, reader, Admin, enqueue, claim, adoption, lifecycle, routing, or
  backfill consumer, and published 0.4.0 code ignores the table. Legacy binding remains
  forbidden until #381 supplies exact mapping lineage. Both foreign keys use `PROTECT`,
  so a retained binding blocks deletion of its execution and policy revision. Activation
  remains blocked until every task and policy retention or cleanup path defines and tests
  explicit ordering; deleting a binding first is never an implicit cascade or ordinary
  task-cleanup step. Reverse `0023` only in a stopped-writer maintenance window after
  exporting or auditing and deliberately deleting every retained binding.
- Migration `0024` adds bounded backend-alias route history and a separate, initially
  empty binding-to-route-revision selection table. The private coordinator may register
  or compare-and-set append route intent for an exact latest active Ray Core policy, but
  it does not probe Ray, write or read a task binding or route selection, or activate any
  enqueue, worker, claim, adoption, lifecycle, or runtime path. Route intent is not live
  attestation, capacity, claim authorization, or work placement; an absent selection is
  unproved provenance, not a default route. Legacy 0.4 mapping remains distinct and
  deferred to #381. Both selection parents are protected, so cleanup must delete the
  selection before its binding or route revision and must delete every revision before
  its route. Reverse `0024`, then `0023`, then `0022` only through their stopped-writer,
  empty-table maintenance paths.
- Migration `0025` adds one unseeded, ephemeral current-capability row per exact
  task-manager lease incarnation and Ray target. It snapshots the lease identity and
  manager Ray/Python tuple, references one exact target policy and verified attestation,
  and uses a bounded compare-and-set revision for renewal. Current Django ORM lease deletion
  cascades to the capability while raw parent deletion remains foreign-key restricted, so
  worker-ID reuse starts without inherited capacity. The private
  coordinator supports exact Ray Core capability for a fresh `active` or `draining`
  policy and proof; draining preserves only already-pinned work and never enables a new
  route or enqueue. Ray Job remains unsupported. No production path creates, renews,
  reads, or treats the row as capacity. Existing exact-lease deletion, including supported
  Admin inactive-lease cleanup, may only fail-closed cascade-withdraw an otherwise
  unreachable row. Presence alone is never authority. Policy and attestation revisions
  remain the audit history; future execution generations must archive their own
  authenticated target evidence. KubeRay is not applicable to this dormant database-only
  slice because no production producer can create a capability row; SQLite and PostgreSQL
  migration and coordination evidence remain mandatory.
- Migration `0026` adds unseeded, immutable per-generation target execution evidence and an
  optional immutable outcome. One claim binds the exact protocol-`2` execution generation and
  required route selection to its target, current same-target policy, claim attestation,
  capability, lease-incarnation, runtime, and canonical digests. Its one-to-one outcome can
  retain authenticated completion evidence, a proven compatibility rejection, or a future
  manager's durable `UNCERTAIN` disposition with null invocation state and no claimed observed
  proof. Its insert fence requires the exact `RUNNING` task, owner, attempt, generation, and route
  selection, while complete outcomes require `claimed_at <= observed_at <= recorded_at`.
  Transport, pre-claim or future-clock observations, and malformed uncertainty are never
  fabricated as remote compatibility rejection. No production writer or reader creates or
  consumes either table. Exact 0.4.0 ignores
  them during a code-only rollback; reverse `0026` only in a stopped-writer maintenance window
  after deliberately deleting every outcome and generation claim.
- A Django-free canonical evidence codec now covers every immutable per-generation claim snapshot
  with a domain-separated digest. The positive database evidence ID remains a separate control;
  protocol `2` binds the ID and digest together in both its request and observed proof. This
  package-private codec does not persist claims or authorize execution.

### Changed

- Pull-request merges no longer depend on automated review, maintainer approval, or resolved review
  conversations in this single-maintainer repository. The review-event observer, approval publisher,
  and their policy implementation have been removed; `Commit Messages` and `CI Gate` remain the
  required merge checks.

### Fixed

- Pull-request CI again exposes one native `CI Gate` at the end of its complete job graph. The
  experimental Codex/YAGA publishers, lifecycle workflow, compatibility bridge, and scheduled repair
  runs have been removed from django-ray; provider-integration experiments belong in an isolated test
  repository and are not a required product merge check.
- Runtime dependency floors now require Django 6.0.8 and sqlparse 0.6.0, preventing fresh
  and locked installs from resolving versions covered by current security advisories. Minimum
  dependency and benchmark lanes exercise the same patched pair, while the Admin breadcrumb
  assertion accepts both Django 6.0 and 6.1's equivalent semantic markup.
- The test-only real-Ray ownership lock now opens its shared path without following symlinks or
  Windows reparse points and verifies a stable, owned regular file before writing diagnostics.
- The local KubeRay gate now validates its pinned v0.4.0 commit and tree even when tags were not
  fetched, while still rejecting a drifted tag when present, and Kubernetes URL helper targets now
  use POSIX-safe shell output syntax.
- Graceful-shutdown signals now wake adaptive worker polling within a bounded 100 ms slice, so a
  long idle backoff cannot postpone Ray cancellation handoff or lease cleanup.
- Malformed workflow plan-selection rows now fail with the bounded validation error used by
  observability readers, and signed pagination cursors expire whenever the stored summary revision
  advances so pages cannot mix publication epochs.
- The sample browser dashboard now keeps its verified bearer token only in loaded-page memory;
  reload starts unauthenticated, no token is written to browser storage, cookies, or URLs, and the
  exact storage entry used by older releases is removed without being read or restored.
- Docker build contexts now recursively re-exclude nested environment files, SQLite databases,
  and SQLite journal, WAL, and shared-memory sidecars, including after broad source inclusions;
  direct KubeRay deployment no longer removes a potentially unrelated local Kong release or routes.
- Commit-message validation now bounds mixed validation-evidence suffix scans, parses Markdown
  tables in one pass, rejects oversized generated counts and duplicate metadata markers without
  unbounded conversion or collection, and preserves leading blank headers for rejection.
- Coverage-debt tracker discovery now considers only maintainer-owned issues and the expected
  Actions bot's report comments, so public marker text cannot redirect or block the privileged
  monthly update while duplicate trusted markers still fail closed.
- Operational redaction now replaces sensitive-looking mapping keys with one fixed
  marker as well as redacting their values. Admin, API, structured logging, workflow
  previews, and Ray observability therefore no longer retain sensitive key text, and
  marker or normalized-key collisions remain fail-closed regardless of mapping order.
- The guarded local KubeRay gate now requires one exact shared rendered Ray head/worker image,
  discovers its canonical Python `3.12.X` patch by running that image's interpreter during the
  mutable images layer, and passes the exact `PYTHON_VERSION` to current and released-`v0.4.0`
  application image builds but not to `Dockerfile.ray`. This corrects the protocol-`2` probe
  precondition/runtime mismatch while the root `Dockerfile` and ordinary Compose path remain
  patch-flexible on `3.12`. Supported `py312` Ray image patch refreshes automatically rediscover
  the local image patch, while final live attestation remains authoritative over the actual pods
  and retains the exact Ray/Python tuple check before cold proof can pass.
- A mismatched Ray Jobs API submission return is now treated only as fixed,
  acceptance-uncertain evidence. Arbitrary, oversized, unhashable, or merely
  well-formed alternate values are neither retained nor logged and never become a stop
  capability for an unrelated job; reconciliation remains pinned to the durable rq2
  identity reserved before submission. Concurrent direct callers likewise cannot issue
  a second submission or clear another caller's exact reservation.
- Development checks remain compatible with the latest `ty`, and sample-only
  `django-unfold` handling now keeps its exact sample/dev and lockfile pin synchronized
  with the installed-version RuntimeEnv requirement and minimum-dependency CI, without
  stale duplicate literals.
- Contributor validation now uses fast static and focused pre-push checks plus one explicit full-gate
  checkpoint for executable package/runtime, dependency, packaging, build, CI-composition, release,
  break-glass, and required local KubeRay boundaries. Documentation-, test-, and PR/commit-metadata-only
  follow-ups no longer repeat the complete local suite; exact-head hosted `CI Gate` remains the broad
  merge proof.
- GitHub workflows now declare least-privilege token permissions, and manual TestPyPI rehearsals
  check out only the trusted default branch before proving its exact authorized candidate identity.

### Added

- A disjoint protocol-`2` Ray Core target-execution codec now binds each canonical request to a
  positive target-execution-evidence ID and digest, the canonical claim time, the selected
  target-expectation digest, and the exact claim-attestation digest. The package-private submit
  seam recomputes those controls from the complete canonical claim, verifies the exact running
  task/owner/route/generation/start and manager-runtime lineage, and requires the recorded
  attestation to bracket the claim before crossing Ray. The remote boundary compares the canonical
  expectation and full-node claim attestation, then takes a fresh bounded resource-state snapshot.
  Exact current schedulable
  node-ID-set equality plus the executing node's current session/runtime are required before
  Django setup, input loading, or application import. The result proof must echo the request-bound
  claim time. Exact proof returns a `completion`; only a fully observed mismatch may return
  `compatibility_rejection` with `application_invoked=false`. Missing observation, malformed
  result, transport failure, and an observation outside the canonical claim-to-manager-receipt
  interval remain runner uncertainty for future durable `UNCERTAIN` handling. Production remains
  on active write protocol `1` with `1..1` package support and
  worker leases: no backend enqueues protocol `2`, no worker claims it, no capability producer
  creates its generation evidence, and Ray Job remains unsupported.
- A Django-free, versioned target-attestation contract now defines bounded canonical
  target expectations, exact Ray/Python runtime tuples, per-node observations, and a
  before/after resource-state boundary. Its dormant Ray 2.56.0 probe hard-pins one
  zero-CPU observation to every live schedulable node and requires the exact cluster
  session and node set to remain stable while resource-state counters do not regress.
  The counters are recorded as an observation interval because ordinary heartbeats
  advance them; they are not claimed as a membership epoch. This slice does not add
  persistence, worker capability, claim or routing changes, and it does not claim a
  Ray Job response channel or activate blue/green handoff.
- A private dormant persistence coordinator now registers immutable exact Ray Core
  targets in `draining`, appends revision-checked `active`/`draining` policy intent, and
  records only canonical attestations that verify against the exact current policy. Ray
  Job persistence remains unsupported. Expiry status is derived from the immutable
  observation window; mismatch, unreachable, identity-drift, malformed, and expired
  outcomes never become fabricated negative history. The `retired` transition remains
  reserved for #368, and this slice adds no task, lease, claim, routing, status, renewal,
  or activation behavior.
- A dormant task-target binding schema can retain one create-once execution-to-policy
  selection relationship for a later enqueue writer. It is initially empty, has no
  production consumer, and never turns a historical policy state into target capacity or
  claim authorization. Its protected parent relationships require an explicit tested
  audit and retention order before any writer or cleanup integration can activate it.
- A dormant backend-alias route substrate retains immutable append-only route revisions
  selected through revision-checked database coordination. A separate create-once
  route-selection schema can preserve the exact route revision for an existing task
  binding while enforcing target-policy equality. No package path writes or reads that
  task provenance, and the route coordinator supplies intent only, not attestation,
  capacity, a worker capability, or runtime routing activation.

- The guarded local KubeRay final gate now certifies the supported task-manager rolling
  boundary with a manager built from the pinned released `v0.4.0` tree and the exact current
  candidate. A released capability-schema-`0` manager submits one slow protocol-`1` Ray
  Job; the current explicit schema-`1`, `1..1` manager must adopt the same persisted job,
  attempt, and generation without resubmission. A second deferred protocol-`1` row must
  remain byte-for-byte queued across that replacement and then complete through one current
  request-reference submission. A separate protocol-`2` fixture is terminal-staged while
  admission remains open, moved to `QUEUED` only after a revision-checked close, and required
  to remain unchanged and visible as unsupported before a direct strict Ray Core executor
  request rejects it prior to application invocation with its unique marker absent. Active
  write protocol remains `1`; no protocol-`2` writer or live `1..2` capability is activated.
  The same cold cluster separately proves the package-private protocol-`2` target boundary:
  exact target evidence completes, while a fully observed mismatch produces an authenticated
  compatibility rejection without invoking the marker callable.
  Passing evidence waits for exact fixture cleanup, legacy admission reopened with a
  consistent token at its next revision, removal of the ephemeral release Deployment, and
  restoration of the rendered current-manager replica count. A later run may reclaim only
  exact reserved, unambiguous interrupted gate residue. Missing ownership, foreign residue,
  an orphan live lease, or ambiguity fails closed. Recovery runs before any live task layer
  and repeats immediately before handoff certification.
- External payload retention now distinguishes durable task-input envelopes from Ray
  Job execution requests, follows the kind's exact execution-reference column, and
  retains unknown, wrong-kind, or dual-column ambiguity. Explicit retry and fresh claim
  clear the prior Ray Job tracking tuple; automatic retry retains its job ID, address,
  and request reference together until that fresh claim. Terminal, cancellation, and
  manager-loss state likewise retains the tuple for audit and cleanup. Ordinary Admin
  projections keep the opaque request reference deferred and undisplayed.

- The PostgreSQL polling benchmark now emits additive, bounded schema-v1 evidence for
  the execution-protocol claim predicate. It intercepts and shape-verifies the actual
  production priority claim SQL, compares it with a control that removes only the
  protocol range over the same exact active-write-protocol rows, counterbalances 12 timing pairs,
  and retains fixed-vocabulary `EXPLAIN ANALYZE` summaries plus signed p50/p95 deltas.
  Raw SQL and durable identifiers are omitted, existing polling result keys remain
  unchanged, and timings remain evidence rather than a flaky threshold. Portable and
  PostgreSQL coordination tests also prove that a `1..1` worker excludes protocol `2`
  claims and Ray Job reconciliation while a synthetic `1..2` worker processes both;
  production still advertises only protocol `1`.

- Bounded task-status, execution-list, execution-detail, and Django Admin reads now
  expose the immutable execution protocol, nullable creator/manager/executor package
  provenance, and whether a valid heartbeat-live lease can read that protocol. One
  frozen cutoff and SQL `EXISTS` annotation avoid per-row lease reads; package
  provenance is guarded at 128 UTF-8 bytes before transfer and presentation-redacted.
  Every public example marks `queue_capacity_attested=false` because lease queue text,
  available concurrency, Ray/Python compatibility, Ray readiness, and cluster identity
  remain unattested. Prometheus adds exactly 16 fixed
  `django_ray_tasks_by_execution_protocol_total{protocol=1|other,state=...}` series,
  including zeros, without package-version labels.

- New Ray Job submissions now use the rq2 request-reference carrier. The manager builds
  the same bounded canonical execution request from durable JSON or an opaque input
  reference, stores and registry-attaches it before opening the Ray client or uploading
  RuntimeEnv artifacts, and puts only a bounded canonical locator in
  `--request-ref-b64`. Independently bounded metadata contains fixed markers, an opaque
  coordination digest, execution protocol, request digest/size, request-reference hash,
  and exact canonical locator-token hash; it omits the public task ID, callable,
  arguments, raw RuntimeEnv identity, and credentials. The driver validates the whole
  locator binding before storage I/O and the
  loaded canonical bytes before Django setup, input hydration, or application import or
  invocation. Deterministic preparation/validation failures use fixed diagnostics and
  no automatic replay; definitely pre-submission storage outages may retry, while any
  uncertain submission retains its exact job ID/address/reference tuple. Concurrent
  public submissions share one durable reservation: only its owner may submit,
  while contenders receive a fixed uncertain result for reconciliation. Compatible
  managers selected for that execution's queue can adopt and reconcile the tuple;
  out-of-queue managers exclude it from orphan reconciliation, timeout recovery, and
  cancellation takeover before Ray status/stop I/O. Retention purges request objects
  only through the existing registry-first lock order; rq2 activation must first upgrade
  or disable older purge invocations that do not understand the request-reference
  column. Released
  unversioned payloads and rq1 remain protocol-`1` drain adapters only. This does not
  attest Ray/Python or cluster identity.
- Strict outer tasks now propagate one canonical bounded execution request through
  workflow steps, result-fold actors, and distributed map, starmap, and scatter leaves.
  Exact outer identity/protocol, boundary identity, primary and optional preview
  callable paths or opaque-byte digest, and checksummed RuntimeEnv plan identity are
  validated before Django setup and application callable import, django-ray
  `pickle.loads`, or invocation. Partial strict controls cannot downgrade to the
  released direct-call path; validated contexts remain strict through deeper nesting. A
  typed mismatch becomes a fixed outer non-retryable completion without a remote
  traceback because sibling leaves may already have effects.
  Ray has already deserialized the bootstrap and ordinary arguments at that point, so
  exact Ray/Python and cluster-instance attestation remains a separate pre-submission
  requirement. This completes the unreleased 0.5 explicit protocol-`1` contract;
  intermediate development snapshots that advertised that protocol are not a supported
  rolling cohort and must be drained before the exact final candidate.
- A read-only `django_ray_protocol_status` command now emits bounded text or canonical
  versioned JSON for the rollout policy/token relationship, live and stale-active lease
  capability aggregates, nonterminal protocol groups, protocol-only unsupported work,
  work lacking a live explicit upgraded reader, and fixed closure/rollback blockers.
  It reads one consistent database snapshot, bounds queue text before materialization,
  never mutates rollout state, and exposes no durable identities. Queue capacity, Ray
  readiness, Ray/Python or cluster identity, and capability-unaware process retirement
  remain explicitly unattested.
- A schema-first durable execution-protocol boundary records immutable protocol `1` on
  executions and attempts, advertises upgraded worker support as the bounded range
  `1` through `1`, and installs a dormant ownership fence for future protocols and the
  post-legacy boundary. Read-only Admin surfaces expose the singleton rollout policy,
  execution and attempt provenance, and worker capability ranges. Integer protocol
  versions are normative; package Semantic Versions remain diagnostic provenance only,
  and no protocol `2` writer or policy activation surface is enabled.
- Upgraded task managers now filter queued expiry and claim selection by the inclusive
  range on their exact locked worker lease, then recheck the locked execution before
  adoption or mutation. Unsupported rows remain unchanged without being mistaken for
  lease loss. The informational lease queue text and protocol capability do not attest
  per-queue capacity, Ray/Python compatibility, or target-cluster readiness.
- Ray Job reconciliation, stuck/timeout recovery, and cancellation processing now
  capture the exact live lease range before global execution scans. Unsupported active
  tracking is retired locally before a status, log, or stop call, while the durable
  execution and its source lease remain available to a compatible worker cohort.
- Package-owned producers now persist explicit metadata schema `1`, execution protocol
  `1`, and creator provenance. Compatible claims/adoptions stamp attempt-scoped manager
  provenance; terminal archival copies the exact protocol and manager/executor values,
  while retry preserves task-chain identity and clears those current attempt fields.
  Historical and unreported provenance remains null rather than being inferred.
- Package-owned cancellation, retry, expiry, and terminal lifecycle services now check
  the immutable execution protocol under the row lock before RuntimeEnv hydration,
  attempt archival, cancellation effects, or durable mutation.
  Unsupported cancellation/retry requests return a distinct bounded status, Admin
  reports them separately, and other transitions leave the row unchanged.
- Ray Core monitoring now admits only exact pending handles whose durable owner,
  attempt, generation, state, and protocol match the manager's live locked lease.
  Unsupported or stale handles retire locally before task-specific Ray polling, bulk
  monitor heartbeats include the protocol fence, and completions plus reconnect loss
  handling re-enter the lease-then-execution boundary before storage or lifecycle
  effects. This does not make driver-owned `ObjectRef` handles transferable.
- Completion consumers now support both unversioned protocol-v1 records and a strict
  flat versioned-v1 envelope carrying the exact task identity, protocol, and bounded
  executor provenance. Any reserved versioned field disables legacy fallback. Schema,
  protocol, identity, or shape mismatch cannot reach result storage or automatic retry;
  accepted executor provenance is archived atomically with the terminal attempt. A
  fixed byte/depth/node budget rejects deterministic resource-limit violations without
  replay while preserving released legacy non-finite results and long diagnostics
  within that whole-envelope boundary.
- New Ray Core submissions now carry one canonical bounded request sourced from durable
  JSON or an opaque input reference, plus independent expected task and protocol
  primitives. The by-value executor bootstrap rejects malformed, unsupported, and
  mismatched requests with a fixed non-retryable enriched completion before Django
  setup, input hydration, or application callable import/invocation. Released
  positional submissions remain the protocol-v1 compatibility path. A strict handle
  that returns no executor envelope becomes a fixed non-retryable transport failure
  without remote exception text or executor provenance. This does not attest Ray/Python
  or cluster identity.
- PostgreSQL and SQLite rollout coordination now serializes exact-0.4 execution and
  lease inserts, legacy heartbeats, and concurrent policy transitions without using
  package Semantic Versions as compatibility evidence. Callers must provide the
  policy revision they reviewed; stale revisions fail without partial mutation. A
  PostgreSQL advisory mutex serializes coordination calls, and redundant reopen checks
  avoid an execution-table lock while legacy workers remain admitted.

## [0.4.0] - 2026-08-03

### Upgrade from 0.3.1

Before starting 0.4.0 task managers:

- Pause producers so no new rows are added, and preserve queued rows for the `0016`
  policy review instead of submitting them merely to complete the upgrade. Quiesce new
  claims while already claimed Ray Jobs and active workflows finish and reconcile, or
  stop the old managers and verify remote quiescence before retrying uncertain work.
  Then stop every old task manager and workflow coordinator. Do not start 0.4.0
  processes yet.
- Back up the database. With writers stopped, run migration `0015`'s duplicate-ID
  preflight on a production-sized staging copy and budget for the unique-index build.
  Preview the queued backlog before crossing migration `0016`; decide whether existing
  queued work should receive the 24-hour default deadline or the deliberate
  `DJANGO_RAY_EXISTING_QUEUED_UNLIMITED=1` opt-out.
- Upgrade task managers, the Ray head, and every Ray worker together to Ray 2.56.0 or a
  newer compatible release. Keep task managers and the cluster on the same Ray version
  and Python minor version; do not operate a mixed Ray minor-version cluster. See
  [Compatibility and Version Policy](compatibility.md#supported-versions).
- Deploy 0.4.0 code to every producer, web/admin/retry process, task manager, and Ray
  Job or RuntimeEnv execution environment while those processes remain stopped. Apply
  django-ray migrations `0007` through `0018` with
  `python manage.py migrate django_ray`, using the chosen `0016` backlog policy. Start
  only the 0.4.0 fleet after every enqueue writer and task manager is upgraded; do not
  run old and new writers, task managers, or workflow coordinators together.
- Keep input spillover disabled until old Ray Job drivers are drained, and follow each
  feature's reader-first activation guide before enabling input spillover or schema-v3
  detail writes.
- For RuntimeEnv encryption, deploy dual-read code and distribute the retained keys to
  Django producers, task managers, retry APIs, and admin readers while writes remain
  plaintext. Do not give database-encryption keys to generic Ray nodes. Enable encrypted
  writes only after every required Django reader is ready.
- Keep schema-v3 workflow detail publication default-off. The schema-v2 coordinator
  remains the supported live writer; the stricter schema-v3 path is still an opt-in
  pilot.
- Drain pre-`0014` managers before relying on backend-alias Ray Job targets. Drain all
  targeted tasks before reversing migration `0014` or rolling back to code that does
  not preserve the immutable target.
- Before a code rollback, stop new workflow coordinators and drain active workflows.
  Retain migration `0018` during that rollback; reverse it only in a separate
  stopped-writer maintenance window because reversal drops allocation metadata.

See [Queue expiration](tasks.md#queue-expiration),
[Durable Input Storage](reference/input-storage.md#rolling-upgrade),
[Runtime Environment encryption](runtime-environments.md#roll-out-encrypted-writes),
and the detailed [migration notes](#migration) before enabling their opt-in writers.

### Development scope

- Native Windows Ray remains a best-effort development boundary; Linux is the production
  target. Real-Ray pytest sessions now take an OS-released host-wide lock across processes
  and worktrees so concurrent local clusters cannot contaminate development evidence. The
  guard fails before test execution instead of waiting, retrying, or skipping coverage.
- Supported execution remains synchronous, dynamic Ray Core, and Ray Job. The current
  unreleased development line adds durable priority scheduling, bounded worker polling,
  opt-in durable oversized inputs, coroutine tasks, workflow plan and bounded map/reduce
  improvements, and authenticated observability without changing those default execution
  paths.
- Compiled Graph compatibility policy, lifecycle, probe containment, and the guarded KubeRay
  pilot ship as experimental, default-off groundwork. No capability row or native product
  execution is enabled. Public native candidate jobs and the scheduled hosted canary were
  removed; public CI is hermetic, and native evidence is produced only by the guarded local
  KubeRay pilot. A functional native probe does not make the current profile promotable because
  Ray 2.56 teardown still violates the residual-resource invariant.
- Schema-v3 workflow-progress readers and storage are present while the production coordinator
  remains a schema-v2 live writer. A default-off, stricter pilot can additionally publish one
  admitted terminal snapshot; the bundled testproject and guarded local KubeRay gate enable and
  prove that path. Static-actor and Compiled Graph workflow strategies and a resident
  prepared-graph cache remain inactive.
- Full workflow progress remains the default. Terminal-only reporting is an actor-free,
  summary-only option; it does not enable the default-off full-detail schema-v3 pilot or
  close the remaining #79 full-mode scale boundaries. Full mode now bounds each leaf's
  application-progress producer state, while aggregate admission across forked handles
  remains open before a sampled policy can be offered.

### Added

- A checked-in security policy and issue-reporting guidance now route suspected
  vulnerabilities to GitHub's private reporting form, define the pre-1.0
  latest-release support boundary, and keep actionable exploit evidence and
  secrets out of public issues while a fix is being developed.
- Django Admin execution and archived-attempt details now offer a separate **Sensitive
  data** action to superusers or operators who hold both ordinary object
  view and the new `django_ray.view_sensitive_task_data` permission. The default page
  remains redacted. The GET-only response exposes only pattern-unredacted, terminal-inert
  projections of the authorized stored task inputs and selected execution/attempt outcome
  (including execution cancellation errors), autoescapes HTML, disables caching, rejects
  per-field values above 64 KiB in SQL, enforces a 4 MiB rendered-response ceiling, and
  never includes RuntimeEnv, completion, workflow-progress, or log payloads. Stock Django
  Admin and Unfold are both covered, with explicit action affordances, readable
  light- and dark-theme diagnostic cards, and a matching standalone response-limit
  fallback that omits Admin branding and stored diagnostic payloads.
- Workflow steps can opt into a strict operator-facing output projection with
  `step(...).with_output_preview(projector)`. Full-reporting Ray leaves validate,
  redact, and fence a small exact-JSON value before terminal schema-v3 node detail is
  published; the Admin labels it as a preview in the card's single **Output** row. Raw
  results are never inspected by default, preview failures cannot change task success,
  actor-free and local policies do not run projectors, and stored node-detail schema v1
  remains readable. The private Admin graph envelope advances to schema version 2 for
  the new exact node field. The preview is explicitly diagnostic rather than a result,
  checkpoint, retry input, selective-resume marker, or external-effect receipt.
  Stored previews are authenticated before current redaction policy is applied; a
  newly sensitive current or archived value becomes one `REDACTED` marker without
  rewriting durable bytes or degrading the whole graph. The real showcase now proves
  exact validation and reservation map projections, a non-fatal projector failure,
  and `UNAVAILABLE` output on the failed reservation leaf. Process-control exceptions
  continue to propagate across every diagnostic seam.
- A bundled, application-owned Ray Data batch-job golden path now demonstrates one
  coarse Ray Job from a server-rooted immutable JSON Lines input through a deterministic
  bounded `map_batches()` transform to attempt-scoped Parquet output and a create-only
  artifact manifest. Deployment identity plus the durable task UUID isolate databases
  that share storage; output byte/file limits run before Parquet parsing and the exact
  content identity is revalidated afterward. Same-attempt replay is immutable, later
  retries use new namespaces, and missing, changed, linked, sidecar, or partial output
  fails closed. The manifest is explicitly `artifact_complete`, not durable task
  success: application adoption additionally requires the matching execution row to be
  `SUCCEEDED`, which rejects the tested post-manifest failure window. The sample now has
  a dedicated backend/queue enforced through default-off Ray Job worker affinity,
  explicit `udf_modifying_row_count=False`, and a real management-worker probe on Ray
  2.56 across supported-minimum and newest Python. The probe now injects a
  post-manifest failure, observes django-ray archive and resubmit the durable task as a
  second distinct Ray Job, rejects the first orphan, and adopts only the successful
  fenced artifact. Retained Job metadata proves both successful outer transports while
  archived Django attempts remain the application-level failure/success authority.
  Documentation records the trusted-storage, immutable-input,
  permissions, process-atomic publication, and non-power-loss-durable boundaries rather
  than claiming database/filesystem atomicity, checkpoint/resume, or exactly-once.
- Full-reporting workflow leaf invocations now keep at most one outstanding
  application-progress acknowledgement and one canonical latest-value replacement.
  Slow acknowledgements coalesce replaceable progress locally, leaf exit makes at most
  one bounded latest-value handoff, and structural plus `STARTED`, `COMPLETED`, and
  `FAILED` evidence remains ordered and uncoalesced. `report_progress()` returning
  `True` means the validated value entered this best-effort session, not that the actor
  processed or Django persisted it. One fixed-shape secret-free producer report per
  participating leaf invocation lets the actor aggregate offers, submissions,
  supersession, local drops, producer-observed acknowledgements, and terminal-handoff
  outcomes.
  Full reporting remains acknowledgement-driven rather than time-sampled; aggregate
  multi-handle mailbox admission is still required before adding a sampled policy.
- An opt-in testproject/local-KubeRay workflow reporting benchmark now runs the
  same tiny nested workflow sequentially under full, terminal-only, and disabled
  policies with counterbalanced order. Benchmark-report schema 3 uses secret-free JSON
  to separate durable server timing, useful leaf work, processed actor ingress,
  logical progress storage, and shared lifecycle bytes. Full-mode snapshots now add
  fixed-shape saturating actor-observed cost evidence for received logical
  calls/bytes, exact-run-fenced decoded event kinds, processed delivery delay,
  ingest handling, and snapshot building without another RPC or database write.
  It also aggregates the producer reports with explicit count units and reconciles
  offered/submitted/terminal outcomes. Structural and lifecycle calls, actual network
  traffic, true aggregate mailbox depth, complete actor-lifetime resources, and
  physical PostgreSQL attribution remain explicitly outside the measurement. The
  report retains bounded executions for Admin inspection by default and can delete
  only its exact owned rows after successful validation.
- Opt-in authenticated encryption for durable RuntimeEnv snapshots, using strict
  AES-256-GCM envelopes with either a dedicated rotating key ring or an explicit
  Django-secret fallback. Readers remain plaintext/encrypted compatible; encrypted
  envelopes fail closed on corruption, unknown keys, or identity mismatch before Ray
  submission. Dual-read compatibility does not authenticate row provenance against a
  database writer. Rollout, retention, downgrade, and threat-boundary guidance
  accompanies a local KubeRay configuration that exercises encrypted writes on Django
  processes only.
- Workflow progress now crosses Ray through one canonical, identity-fenced bytes
  envelope. Producers redact and cap every event before submission, dependency
  edges are chunked, and the collector revalidates the complete run identity while
  bounding nodes, edges, recent events, retained bytes, and diagnostic counters with
  the durable V1 limits. The actor exposes only `ingest`, `snapshot`, and `disable`;
  aggregate mailbox admission, coalescing, and default schema-v3 production remain
  follow-up work.
- A boolean `WORKFLOW_PROGRESS_SCHEMA_V3_PILOT` setting, disabled by default, applies
  the `schema-v3-pilot-v1` profile to actor collection and one terminal publication:
  512 nodes, 2,048 edges, 2 MiB of topology, 1 MiB of node detail, and 4 MiB combined,
  with encoded and decoded byte ceilings. The adapter revalidates the pinned plan,
  complete actor evidence, and exact run fence, then uses the existing bounded storage
  primitives to atomically publish summary, topology, and detail. Rejected or
  truncated ingress, malformed or over-limit evidence, preparation truncation, stale
  ownership, and storage failure all refuse publication with bounded diagnostics and
  without changing the workflow result. Failed runs also wait within the existing
  bounded terminal flush deadline until every transitive prerequisite of each failed
  node is reported succeeded, preventing cross-sender actor delivery from freezing a
  causally impossible graph. Schema-v2 live writes remain the rolling compatibility
  path. The bundled testproject enables the pilot through
  `DJANGO_RAY_WORKFLOW_PROGRESS_SCHEMA_V3_PILOT`, and the guarded local KubeRay gate
  proves non-empty mutually consistent summary, topology, edges, and node detail from
  the real producer.
- Terminal schema-v3 workflow publications now have an accessible, lazy Django admin
  execution graph. Its private GET-only adapter projects only bounded redacted display
  fields, refuses partial or incoherent data, caps reads at 100 nodes, 256 edges,
  100 details, and 128 KiB, pins node links to the displayed attempt, and highlights
  failure origins with their incoming ancestor paths. Raw result, callable, argument,
  RuntimeEnv, execution, metric, event, and plan data never enter the graph response.
  The package renderer extends stock Django Admin with scoped fallback styles and does
  not depend on the testproject-only Unfold shell.
  The guarded KubeRay gate proves successful and deterministic first-attempt failed
  workflows through the schema-v3 readers and authenticated admin projection.
- A realistic testproject order-fulfillment workflow showcase now exercises repeated
  split/join stages, dynamic item validation and reservation, commercial sibling work,
  and three fulfillment sinks before finalization inside one durable execution. The
  Admin presents its graph
  in derived longest-path layers with per-node detail links. An explicitly selected,
  one-user Locust scenario submits successful three-item runs sequentially, while the
  guarded local KubeRay gate proves a 21-node, 28-edge, 12-layer one-item success and a
  deterministic single reservation failure with useful successful-ancestor context
  and pending descendants.
- A separate deterministic recovery showcase now preserves one outer task across
  three exact attempts: an early failure, a mid-workflow failure after successful
  upstream work, and a complete success. Its polling API returns bounded ordered
  attempt outcomes. The parent Admin's **Workflow execution** boundary stacks the two
  failed graphs and current successful graph in chronological order, with each attempt
  independently collapsible and the current attempt rendered exactly once. Opening an
  archived panel performs one exact attempt-scoped read, caches either its graph or
  bounded unavailable state for that page, and never follows the current run. The
  guarded local KubeRay gate proves distinct run identities with one stable workflow
  plan. The example makes the current
  replay-from-entry boundary explicit: progress is
  diagnostic rather than a checkpoint, leaf outputs are not retained in node detail,
  and replayed application steps must be idempotent. The route explicitly selects a
  dedicated `recovery-showcase` RuntimeEnv profile, fails closed if that backend,
  profile, archive, or immutable identity is unavailable, and the guarded gate proves a
  bounded content-addressed source-and-dependency bundle on generic Ray images instead
  of treating the sample project's mutable package profile as retry-safe.
- Ray Client task managers can now package readable local per-task `working_dir` and
  `py_modules` paths into Ray's content-addressed package store. This brings the same
  local-code path behavior to direct and Ray Client task managers while preserving the
  durable workflow plan's pre-upload content identity.
- Ray-native workflows can keep the default full node-progress reporting, select
  terminal-only reporting, or disable progress globally and per invocation.
  Terminal-only runs create no progress actor, node/application-progress RPC, legacy
  `progress_data` write, topology, or node-detail row. Durable success or failure makes
  one best-effort fenced schema-v3 summary publication containing pinned plan identity,
  declared counts, terminal outcome, and bounded timestamps while explicitly reporting
  zero discovered nodes and `OMITTED_BY_POLICY` detail. API and Admin readers present
  that terminal summary without topology, node-detail, or graph links. Disabled runs
  retain the outer-task lifecycle and bounded plan/strategy metadata without making the
  terminal summary attempt. The testproject and guarded local KubeRay gate exercise
  terminal-only success and deterministic failure without changing the existing
  full-reporting fixture default.
- A practical Celery migration and coexistence guide that separates direct Django
  Tasks mappings from semantic rewrites and unsupported broker behavior, provides
  copyable enqueue/result-storage recipes, and requires producer-first Celery drain
  evidence before service removal.
- A manual and monthly line-coverage debt report now records exact JSON and Markdown evidence,
  classifies every uncovered range, and idempotently updates one marked GitHub tracker comment while
  preserving the existing global, worker, Ray Job, and testproject coverage floors.
- A guarded, repeatable local Docker Desktop/Kind KubeRay final integration gate with a checked-in
  trigger matrix, one commit-bound archive for rendering and deny-by-default Docker contexts,
  private digest-checked and credential-redacted kubeconfig routing, sanitized subprocess routing,
  a local-only explicitly pinned Docker endpoint, namespace and context confinement, fail-closed
  setup before workload reconciliation, UID-owned namespace-wide application inventory, retained
  Ray pod UID/container/image identity, exact application/Ray topology and image contracts, owned and
  timeout-bounded cold Ray replacement, redirect/proxy-safe bounded API task smoke, live image-ID,
  probe, RuntimeEnv, and Prometheus checks, bounded redacted diagnostics, and explicit
  data-preservation guarantees. Prometheus discovery RBAC is now namespace-scoped to match the gate
  boundary.
- Canonical, bounded, secret-free effective workflow plan snapshots with SHA-256
  identities, per-step RuntimeEnv resolution, deterministic strategy diagnostics,
  retry pinning, future-owner cache-key and stale-owner validation helpers, and
  durable observability independent of node progress. Current workflows still execute
  through local or dynamic Ray-task
  strategies; static actors and Compiled Graph remain guarded future strategies.
  RuntimeEnv and strategy metadata use strict versioned envelopes, stale fenced runs
  fail before side effects, and local step code is snapshotted and rebound through
  Ray's package store after fenced plan pinning and before leaf submission. Local paths
  remain dynamic-only until Ray delivery can be strongly verified. Reusable eligibility
  requires an explicit or detected immutable application revision, while the current
  local and dynamic-task baseline remains compatible without one. Oversized legacy
  DAGs retain that baseline through a bounded, fingerprinted dynamic-only overflow
  snapshot instead of turning plan storage limits into execution limits. RuntimeEnv
  profile names remain transported diagnostics rather than semantic identity, build
  and container-image revisions are composed independently, and Compiled Graph
  compatibility uses the shared policy-v3 runtime, owner, submission, and channel
  decision. Retry safety is tracked separately from reusable-strategy eligibility:
  later attempts fail closed for opaque or mutable RuntimeEnv bindings that collapse
  under secret-free redaction, while content-hashed local paths and declared revision
  contracts remain retryable. No resident prepared-graph cache or drain loop is
  implemented yet.
- Opt-in bounded workflow `map_step` admission with lazy generator consumption,
  incremental ordered collection, expansion guards, aggregate progress, and bounded
  dependency-aware failure cleanup. Ordered result bytes still materialize in the
  workflow coordinator; bounded in-Ray aggregation is tracked in
  [GitHub issue #91](https://github.com/dariuszpanas/django-ray/issues/91).
- An explicit bounded-map result buffer can now retain versioned `ray.cloudpickle`
  bytes in a non-detached, resource-accounted Ray actor and forward one direct ordered
  payload reference to a downstream Ray step without coordinator decoding. Caller
  limits, the narrow placement/resource surface, actor lifetime/restart semantics,
  and the two-return protocol are fingerprinted for durable retry drift. Actor execution
  remains serial and the coordinator resolves every acknowledgement before issuing the
  next call; `max_pending_calls=2` only leaves one sender-side bookkeeping slot for Ray
  to retire the prior completed call. Because this result-buffer work remains unreleased
  and the exact bound is already fingerprinted, the change updates pre-release plan
  identity without a plan- or protocol-format version bump. Terminal and final-consumer
  memory remains O(total output); chunk/reducer transport and production benchmarking
  remain tracked separately.
- Bounded maps can now opt into a strict input-order `reduce()` contract backed by one
  resource-accounted Ray actor. Incorporation-based admission bounds out-of-order
  retention, the coordinator forwards mapped values without decoding them, and one
  direct accumulator reference replaces the complete intermediate list. Reducer
  callable and RuntimeEnv identity, initial binding schema, byte and item bounds,
  actor placement/lifetime, ordering, credits, and finalization semantics participate
  in durable plan identity; local execution remains actor-free.
- Native Django task priority scheduling with durable `-100` through `100` priorities,
  higher-value-first claims, and FIFO ordering within equal priorities.
- Validated worker polling intervals, bounded jittered idle backoff, and a PostgreSQL
  fixed-versus-adaptive polling benchmark command.
- Opt-in durable references for oversized JSON task inputs, with versioned envelopes,
  filesystem/S3/GCS retrieval, immutable retry reuse, and retention-safe cleanup.
- Versioned package observability services, bounded-cardinality Prometheus metrics,
  byte-bounded live Ray logs, and authenticated live task updates in Django admin.
- Compact, lazy workflow-execution diagnostics in Django admin replace inline plan JSON,
  verify the plan fingerprint and selection schema before presentation, bind schema-v3
  progress to the validated fingerprint, selected strategy, and reporting policy, explain
  bounded-progress availability, reveal topology actions only for useful retained
  collections, and keep complete redacted diagnostics behind authorized byte-bounded
  downloads.
- A Django Unfold-themed bundled testproject admin that shares the documentation icon and type
  treatment, adopts the landing page's sky/slate palette and graph artwork, and provides compact
  execution/attempt layouts. Reproducibly pinned development, sample-image, and RuntimeEnv
  dependencies, django-ray-specific navigation, authenticated branded-admin/static smoke coverage,
  and an optional package-side `ModelAdmin` fallback keep Unfold out of the published package's
  required dependencies.
- Coroutine-based Django tasks across sync, Ray Core, and Ray Job modes, with
  per-invocation event loops and preserved retry exception classification.
- A Ray Serve integration boundary that defers package orchestration, keeps deployment
  state separate from durable tasks, and records adoption gates for a companion package.
- A Compiled Graph ownership ADR and opt-in raw-Ray topology probe that select one
  Ray Core outer task as the initial local/direct within-run CPU-pilot owner without
  claiming production Ray Client transport or cross-schedule reuse.
- A source-bound Linux/KubeRay Compiled Graph pilot profile with digest-pinned Ray and
  KubeRay inputs, fixed CPU/shared-memory/object-store resources, contained direct and
  nested-owner probes, one-shot result and teardown checks, exact running-image
  verification, a bounded tracked-only Git archive build context, checkout-independent
  strict UTF-8 configuration and policy identities, actively capped and process-tree-contained
  subprocesses, create-response namespace and create-only RayCluster leases with unique run
  tokens and UIDs, lease-bound pod ownership, exactly bracketed KubeRay
  controller/container/readiness/restart evidence, independently pinned `fastrlock`, exact
  regular/init-container and lexical/semantic
  Ray-start-parameter observations (including KubeRay's valueless usage-stats switch), and
  an exact-profile pre-native near-neighbor rejection through the immutable image ID. A fail-closed
  retained-record path now captures the known Ray 2.56 mutable-object reclamation
  blocker only after a bounded cleanup wait, stable paired semaphore fingerprints,
  unchanged final pod and container identities, verified namespace deletion, and
  exact nested JSON types plus independent proof of zero actors, tasks, object results,
  and pilot child processes; it remains nonzero and cannot be used as promotion evidence.
  Pilot success remains unsupported candidate evidence until a separate review promotes
  the exact tuple.
- A versioned, standard-library-only Compiled Graph lifecycle reducer that separates
  session health from invocation outcome, applies complete run/invocation fencing and
  absolute outer-capped deadlines, closes fallback before preparation and replay before
  submission, accounts for one-shot outputs, and emits bounded secret-free snapshots.
  Lifecycle protocol version 1 participates in effective-plan identity; no native
  execution adapter or capability promotion is included.
- A Ray-free workflow-progress storage benchmark command, manually dispatched
  PostgreSQL 17 evidence workflow, and committed environment-tagged comparison of
  full-row, bounded, normalized, delta, external, and live-only storage models.
- A strategy-neutral bounded workflow-progress storage ADR that selects an
  always-bounded task-row summary, database-backed immutable topology pages,
  normalized latest-state detail rows, fenced publication, paginated authorized reads,
  exact V1 budgets, retention, cleanup, and schema-v1/v2 compatibility.
- Additive current/per-attempt workflow-progress summary fields, a strict canonical
  schema-v3 codec with a 16 KiB UTF-8 cap, monotonic exact-run writer primitive,
  one-query bounded v1/v2/v3 compatibility reads, bounded diagnostics, public internal
  identifier removal, and terminal lifecycle archival or derivation under the task-row
  lock. Routine Admin and bundled monitoring reads omit or defer complete progress
  payloads. The standalone writer cannot claim topology/detail pointers. The workflow
  actor remains a schema-v2 live writer, while the explicit stricter pilot may publish
  one terminal schema-v3 record; default and higher-scale activation still wait for
  the remaining ingestion, preparation, capacity, migration, and old-writer-drain work.
- Package-owned, run-scoped workflow-progress topology manifests and content-addressed
  pages, normalized bounded latest-state node rows, deterministic truncation evidence,
  sparse aggregate updates, bounded integrity verification, and exact-fence atomic
  promotion with the schema-v3 summary pointer. Intentional `DISABLED` and
  `OMITTED_BY_POLICY` reporting stays on the summary-only path and creates no empty
  detail store. Terminal expiry uses a validated 0-30 day retention setting, and a
  bounded dry-run-first management command removes only due inactive detail and old
  unpublished orphans while preserving task and attempt summaries. Authorized public
  readers are implemented, and the default-off terminal pilot is the only runtime
  topology/detail producer in the current unreleased development line. Durable rows
  and pages are bounded
  independently from preparer memory.
- A bounded workflow-progress preparation decision and non-production SQLite spill
  prototype. The exact one-shot path externalizes duplicate and reference state into a
  private, fixed-cache, no-mmap workspace with explicit item and file budgets,
  deterministic canonical output, and parent-owned abnormal-termination cleanup. It
  does not itself switch the runtime preparer or activate schema v3. The production
  delivery below now covers #141, while #142 owns composite detail preparation and #79
  still owns wire, mailbox, and producer bounds. The
  required WSL2 Linux matrix records flat memory peaks after retained caps, increasing
  external spill, exact truncation, clean source identity, and successful normal plus
  forced-termination cleanup.
- Spill-backed production topology preparation using the same canonical storage
  contract. Node and edge identity, duplicate, reference, ordering, and retained
  selection state now live in a private package-owned SQLite workspace with an 8 MiB
  cache target, disabled mmap, a 1 GiB file ceiling, explicit input-item and batch
  limits, fail-closed exhaustion, and cleanup before package capability issuance.
  The public prepared-topology type and durable bytes remain unchanged. Its legacy
  complete `observed_node_ids` compatibility field is still materialized only at
  detachment, so #142 must complete composite topology/detail preparation before #132
  can claim an end-to-end O(retained) bound. Schema-v3 workflow publication remains
  default-off and limited to the stricter terminal pilot; #79 still owns live transfer,
  mailbox, and concurrent-workspace admission limits.
- A fail-closed Ray Compiled Graph capability policy, subprocess-isolated native probe
  with a dedicated bounded control-record channel, hermetic public policy coverage, and
  guarded local KubeRay evidence tooling. Exact capability identity includes immutable
  deployment, shared-memory, and object-store profiles; the verified capability set is
  empty.
- A machine-readable review of fresh Linux Compiled Graph candidate artifacts, retaining
  exact provenance and hashes while making an explicit no-promotion decision. Release
  validation now enforces runtime/review parity and future evidence revalidation and
  quarantine gates.

### Changed

- A Ray ecosystem support and install matrix now distinguishes the
  `ray[default]>=2.56.0` Core/Jobs base, live-only Dashboard/State diagnostics, the
  tested application-owned Ray Data recipe, untested application-owned Train, Tune,
  and RLlib workloads, the separate Serve lifecycle, and disabled Compiled Graph
  groundwork. It defines bounded JSON plus immutable artifact/checkpoint URIs,
  idempotent completion manifests, explicit lifecycle/recovery ownership, and a
  Ray Client-versus-Jobs adoption path without adding package extras, adapters, APIs,
  models, or migrations. It also distinguishes django-ray workflows from the removed
  upstream `ray.workflow` package and records the current Ray Data and base-import
  evidence instead of repeating stale support claims.
- A Django-to-private-Ray-Serve guide now provides a canonical executable gateway for
  bounded authenticated online inference without writing a FastAPI ingress. It maps
  upstream timeout, application-owned overload, unavailable, model-error, and
  invalid-response outcomes into a fixed public contract; rejects redirects; and keeps
  request, response, and diagnostic data bounded. The recipe targets the private
  KubeRay `*-serve-svc` data plane and is tested against a loopback fake upstream.
  Serve configuration, replicas, health, rollout, traffic switching, and rollback
  remain application/platform-owned; no package dependency, API, model, migration, or
  deployment integration is added.
- The required Ray dependency now starts at 2.56.0 instead of 2.53.0 so a fresh
  django-ray installation cannot resolve below published upstream security fixes.
  The minimum-dependency lane, installed-wheel verification, ordinary compatibility
  guidance, and fail-closed Compiled Graph candidates use the same floor. Upgrade the
  task managers and every Ray node together before installing django-ray 0.4;
  historical 2.53.0 investigation records remain provenance, not support evidence. Two
  unused 2.53-generated Grafana snapshots were removed; the deployed stack continues
  to import dashboards generated by its running Ray head.
- Manual retry and cancellation now lock only lifecycle and workflow-fence fields.
  Accepted paths then read the exact RuntimeEnv, routing, deadline, and attempt-archive
  fields they need while the row remains locked; stale, duplicate, terminal, and other
  rejected paths never transfer those payloads. Task inputs, progress, workflow plan
  body/selection, completion, and unrelated cancellation data remain excluded. Running
  cancellation tests completion presence without loading the envelope. Durable inline
  or external inputs remain unchanged, result references still move into attempt
  history, and the compatibility retry model defers unrelated columns until after the
  transaction.
- The testproject task-status route now uses one bounded public database projection
  instead of hydrating a Django `TaskResult`. Its nullable inline arguments share a
  16 KiB pre-transfer guard, external input and result storage are never loaded, and the
  complete response is capped at 64 KiB with fixed omission metadata. Workflow and
  RuntimeEnv pollers now apply 16 KiB current result/error guards, return only bounded
  workflow-summary envelopes, and share the same 64 KiB response ceiling. Published
  schema-v3 summaries are preferred; older progress contributes sanitized aggregate
  counts without returning its complete graph. Recovery
  polling additionally guards each of at most four archived attempt errors at 4 KiB.
  These are testproject HTTP-adapter bounds; package `TaskResult` continues to return
  full application arguments, keyword arguments, and successful result data.
- The testproject cancellation route now maps only `ACCEPTED` to `202`, `NOT_FOUND` to
  `404`, and every other fixed lifecycle outcome to `409`. Its response projects only
  bounded control metadata, advertises a 4 KiB ceiling, and does not serialize task
  payloads or diagnostics.
- Admin task retry now requires an explicit signed confirmation before any selected
  row is mutated. The page warns that workflows replay from their entry node and can
  repeat external effects, distinguishes diagnostic progress/output from checkpoints,
  shows only bounded counts, expires after 15 minutes, is bound to the operator's
  current Admin session and exact state/attempt/generation/workflow identity, and caps
  one confirmation at 100 eligible rows. Failed, lost, or expired execution detail
  pages now expose the same fenced flow through a discoverable **Retry task...**
  button; other states explain why retry is unavailable, and succeeded work directs
  the operator to a fresh enqueue. Stale, replayed-after-transition, or tampered
  confirmations fail closed without queueing work. The sample retry API now returns a
  bounded `202` accepted outcome or explicit `404`/`409` reasons instead of returning
  an unchanged successful or raced execution with a misleading `200`. The detail-page
  control also uses a high-contrast border, halo, and shadow on hover so its clickability
  remains apparent in stock Django Admin and Unfold, including dark and reduced-motion
  presentations.
- The README and Getting Started guide now carry a newcomer through task definition,
  enqueue, durable result refresh, and a first-production checklist. Reliability and
  Ray ecosystem claims now state their supported boundaries, Celery migration is
  surfaced at the decision point, and the 0.3.1 upgrade sequence appears before the
  detailed unreleased history. Workflow retry guidance now states explicitly that 0.4
  replays from the entry node and directs side-effecting stages to idempotency receipts,
  an application outbox/reconciliation record, or separate durable task boundaries.
  Execution-mode guidance now states that cluster Ray Core is owned by the task
  manager's Ray Client connection and directs long or coarse connection-independent
  work to Ray Jobs.
- The direct local KubeRay exploratory profile now keeps one default/priority
  task manager and two fixed Ray workers while retaining dedicated sync and ML
  consumers, monitoring, encrypted RuntimeEnv coverage, and the complete
  guarded workflow surface. Its rendered steady state drops from 13 to 10
  running workload pods, excluding the completed setup Job, from 5.3 to 3.2
  requested CPUs, and from 7,104 to 4,800 MiB requested memory. The heavier
  Kong profile now explicitly restores two default task managers and four Ray
  workers, and local log guidance separates Django task managers from Ray
  execution processes.
- Manual TestPyPI rehearsals now validate the still-`Unreleased` candidate form
  without weakening production tag validation. Dispatches require a canonical full
  commit SHA and fail before dependency installation or build unless the input,
  dispatch, checkout, and freshly fetched `origin/main` identities agree. Production
  publication additionally requires an annotated tag resolving to that same commit.
- The authenticated one-user Locust observability demo now compares tiny nested
  workflows under full, terminal-only, and disabled reporting. Stable per-policy
  request labels separate enqueue, terminal polling, and bounded-summary reads, and
  the demo stops when a durable policy contract is missing or malformed.
- The Celery migration guide now treats Django Tasks backends as a simultaneous
  portfolio. It provides a copyable Celery-default plus django-ray configuration,
  backend-qualified result tracking, allowlisted per-submission rollout and rollback,
  durable alias-retention rules, and an explicit application-owned boundary for
  mixed-backend orchestration without presenting django-ray workflows as a generic
  cross-backend engine.
- Documentation now follows the operating system color preference by default and offers explicit
  light, dark, and automatic controls. The existing light presentation keeps a high-contrast blue
  link treatment, while the new dark presentation shares the testproject's neutral black and grey
  foundation and reserves django-ray blue for interactive accents.
- Task-attempt history now defaults to an ordered, bounded, read-only inline on its
  execution page. The standalone app-index entry is hidden by default, while existing
  authorized list/detail bookmarks remain valid; `TASK_ATTEMPT_ADMIN_MODE` can restore
  standalone navigation or enable both presentations. The same package registrations
  support Unfold and standard Django admin.
- Live task status now uses a compact card hierarchy, state badge, and clearly labelled
  workflow topology actions in both admin implementations. Task detail pages intentionally
  omit the raw durable RuntimeEnv snapshot because arbitrary environment values and package
  URIs can contain credentials; the profile and content hash remain available for correlation.
  Execution rows are otherwise read-only: queue, priority, lifecycle, generation, and worker
  ownership remain visible, while controlled writes use the fenced Retry and Cancel actions.
- Persisted RuntimeEnv snapshots now cross one storage seam and fail closed when an
  identified row is missing, malformed, unsupported, unknown-key, authentication-failed,
  noncanonical, or hash-mismatched. Sync, Ray Core, and Ray Job workers classify the
  failure as permanent before submission. Manual and automatic retry paths verify under
  the lifecycle row lock before attempt archival or metadata reset, while exact
  no-profile/no-hash legacy rows keep their default-resolution compatibility. Plaintext
  writes remain the compatibility default; encrypted envelopes use the same boundary.
- `make test-xdist` provides an ordinary four-worker local speed path for the
  default-resource subset. Markers identify tests that own real Ray, live-cluster, or
  PostgreSQL resources; they do not create CI shards or cross-test coordination, and
  supported-Python CI remains non-xdist.
- CI retains one visible test job per supported Python version and cancels superseded
  pull-request workflows as a unit. Public hosted native Compiled Graph candidate jobs
  and the scheduled canary are removed; native evidence now belongs exclusively to the
  guarded local KubeRay pilot.
- Local KubeRay handoffs now retain concise semantic validation summaries with the exact command,
  cold-Ray decision, source-tree match, behavior, and preservation outcomes instead of copying raw
  image IDs, pod hashes, cluster UIDs, and checksums into commits and pull requests. The complete
  bounded secret-free evidence block remains available at runtime for focused diagnostics.
- Queue names now serve only as workload-isolation boundaries and no longer imply
  scheduling precedence.
- Commit-history validation now requires descriptive body context without prescribing section
  headings, rejects development placeholders, and documents the final history review required
  before rebase merges.
- Worker heartbeat, completion, reconciliation, timeout, cancellation, and lease
  cleanup schedules now remain independent from idle claim polling.
- Workflow metadata inspection no longer imports or initializes Ray before execution
  actually needs it.
- Legacy `ray_core:<pk>` task handles remain readable throughout the current unreleased
  development line. Reconstructed PK-only handles now fail closed for low-level polling
  and cancellation when a pending submission occupies that row; identity-aware task
  controls remain supported. A future removal still requires explicit release notes and
  migration guidance.

### Removed

- The pre-1.0 testproject
  `GET /api/cluster/workflows/{task_id}/graph` complete-graph endpoint has been removed
  without a compatibility alias. Clients should use the bounded workflow summary,
  topology-node, topology-edge, node-detail-page, and indexed-node routes. Existing
  schema-v1/v2 database rows remain unchanged and aggregate-readable, and the private
  bounded Admin graph remains available.
- The pre-1.0 testproject live-node adapter at
  `GET /api/cluster/workflows/{task_id}/nodes/{node_id}` and arbitrary bulk retry adapter
  at `POST /api/executions/reset` have been removed without aliases. Use the authorized
  durable indexed `node-detail` read, exact-ID retry endpoint, or bounded signed Django
  Admin retry confirmation. The package live-node helper remains available for
  separately authorized application integrations.
- The manual paired/aggregate pytest-xdist retention experiment and its phased
  coverage, fixed-topology taxonomy extensions, residue checks, timing aggregation,
  and artifact tooling have been removed. `make test-xdist` remains one configurable
  ordinary pytest invocation, while the supported-Python matrix and serial
  external-resource jobs are unchanged. Retained serial inventory now uses internal
  test-suite evidence schema 4; the dated baseline remains immutable.

### Fixed

- The authenticated testproject exact execution lookup now uses one explicit public
  database projection instead of hydrating a complete execution row. Inline result and
  error values are guarded at 64 KiB before transfer, external result references are
  acknowledged without storage access, and fixed omission reasons distinguish stored,
  external, and rendered-response limits. Across the list and exact lookup, malformed,
  deep, or conversion-failing result JSON becomes one fixed `[REDACTED]` marker instead
  of returning undecoded source text. The exact response is capped at 256 KiB; ordinary
  renderer exceptions use the same fixed bounded `503` fallback without swallowing
  process-control exceptions. Detail responses disable caching and MIME sniffing.
  SQLite and PostgreSQL byte semantics, exact boundary behavior, and unsupported
  databases are covered explicitly.
- Ordinary execution and archived-attempt Admin details now use explicit column
  allowlists and database byte guards before diagnostic text can reach Python on
  SQLite or PostgreSQL. Values above the 4,096-character/16 KiB ordinary-field
  ceiling become a fixed omission notice, rendered pages have aggregate byte
  ceilings and disable caching, malformed stored JSON fails closed with a fixed
  diagnostic-free notice, ordinary template-render failures return a fixed bounded
  `503` without swallowing process-control exceptions, and the package ceiling includes
  in-place template-response middleware changes and post-render replacement responses.
  Live-status polling applies the same guarded error read. Immutable change URLs accept
  only `GET` and `HEAD`; inapplicable stock history and delete routes are absent, and
  their direct URL shapes return `404` before an execution or attempt query.
  Contextual attempt history renders at most the newest 25 rows, states the exact
  shown and omitted counts, and links to the paginated attempt list where every
  retained row still has an exact bounded detail. The privileged Sensitive data
  views retain their separate authorization and existing 64 KiB/4 MiB bounds.
- Read-only execution and archived-attempt details no longer advertise Django
  Admin's empty `LogEntry` history page. Durable task attempt and workflow
  diagnostics remain unchanged, while the permission-gated **Sensitive data**
  action stays as a standalone object tool in stock Django Admin and Unfold.
- Package-owned management commands now treat exception and Ray control-plane
  text as untrusted console diagnostics. Worker connection, lease, heartbeat,
  reconnect, polling, reconciliation, retry, shutdown, result-storage, and Ray
  status paths apply a 4 KiB console cap after the shared bounded terminal-safe
  matcher, so output truncation and mixed control finals cannot bypass configured
  patterns. Exception class labels and provider messages enter that matcher as one
  value; type-only benchmark and input-purge diagnostics match the validated label
  without materializing a provider message. Successful task status uses a fixed
  marker instead of traversing the application result again. Workflow audits and
  polling benchmark failures use the same boundary, machine-readable benchmark
  schemas and ordinary identifiers remain stable, and resource summaries redact
  custom names while retaining numeric counts. Structured cleanup logging keeps
  its shared lazy exception boundary. Worker and cancellation lifecycle paths use
  a fixed fallback when an exception message cannot be rendered, without changing
  durable success, cancellation, or reconciliation semantics; durable diagnostic
  fields remain protected by their existing authorization boundary rather than
  being rewritten as console output.
- Stock Django Admin execution detail pages now wrap long task object labels in
  both the native subtitle and breadcrumb. The rule is scoped to the custom
  execution change page, preserving durable identities, unrelated Admin pages,
  Unfold presentation, and existing inline/table scrolling without creating
  document-level mobile overflow.
- Django task-result IDs are now globally unique at the database boundary. Enqueue
  retries a proven UUIDv4 collision a small bounded number of times, recomputes the
  task-ID-bound RuntimeEnv snapshot, and otherwise fails before creating claimable
  work. Unrelated integrity failures are not retried, and this does not add enqueue
  deduplication or exactly-once semantics.
- Fresh workflow runs now reserve a database-unique opaque namespace and advance a
  non-resetting row sequence, then encode both injectively as UUIDv8. Forced namespace
  collisions are retried only for the named database constraint, so repeated random
  candidates cannot alias another retained execution and unrelated integrity failures
  are not masked. Fresh allocation no longer accepts a caller-selected identity; exact
  coordinator reclaim is a separate operation that preserves its existing snapshot-reset
  and run-storage behavior. Migration `0018_workflow_run_allocation` retains active legacy
  run IDs with a null namespace and sequence zero for exact reclaim, while the first fresh
  allocation advances past a derived collision. A persistent database default keeps
  pre-migration enqueue writers compatible with the schema-first window and a code-only
  rollback while assigning their rows sequence zero. Drain old workflow coordinators
  and workers before starting 0.4 processes; mixed old/new coordinators are outside the
  strengthened guarantee. Bounded namespace or sequence exhaustion fails closed with a
  secret-free diagnostic.
- The mandatory runtime graph now requires `pyasn1>=0.6.4`, excluding the three
  high-severity resource-exhaustion advisories published for `pyasn1<=0.6.3`
  (`CVE-2026-59884`, `CVE-2026-59885`, and `CVE-2026-59886`). A pinned
  fail-closed runtime-only `pip-audit` check covers the exact locked default and
  optional-extra non-development graph in the full local gate, every supported Python
  version on Linux plus Python 3.12 on Windows in blocking CI and again before release
  package building. The hashed requirements export is cross-checked against a locked
  CycloneDX graph before scanning, without claiming that django-ray directly decodes
  attacker-controlled ASN.1.
- Queued tasks now snapshot a 24-hour wait budget by default and become terminal
  `EXPIRED` before Ray submission when their indexed absolute deadline is due. Backend
  aliases may choose a positive `QUEUE_TIMEOUT_SECONDS` or explicit `None` for an
  unlimited backlog; retries receive a fresh deadline while pre-submission handoff does
  not. Apply migration `0016_raytaskexecution_queue_expiration` before starting upgraded
  workers.
- Task-manager workers now acquire their lease row before Ray initialization or task
  claims. Exact SQLite/PostgreSQL primary-key collisions receive bounded fresh-ID
  retries with identity-derived logging and polling jitter rebuilt after each retry;
  retained in-flight task claims also reserve an ID after Admin lease cleanup, and
  unrelated database failures abort startup. Heartbeats, queue-expiry and claim checks,
  and shutdown release are fenced by the original host, PID, start time, active state,
  and lease freshness. Expired, inactive, deleted, or replaced ownership is irrevocably
  lost. Recovery locks leases in deterministic order before the execution, validates
  the exact live adopter, and serializes timeout, LOST, cancellation, and Ray Job
  terminal effects with ownership transfer and attempt archival. Sync and Ray Core
  terminal writes and monitor heartbeats require the command's captured owner; Ray Job
  mutations revalidate the complete live lease after read-only status and log RPCs.
  Public cancellation remains durable best-effort intent rather than exactly-once
  interruption. Once ownership loss is detected, the worker performs no further queue
  mutation, completion polling, claims, cancellation, or reconciliation. Benchmark
  cleanup uses exact acquired lease identities, release database failures remain
  distinct from fence misses, and signal-driven handoff revalidates the complete live
  lease before an unsubmitted-task requeue, Ray Core stop, or Ray Job owner release. A
  handoff database failure cannot skip later lease and Ray cleanup. Ray Core stop waits
  at most five seconds, records timeout as indeterminate, and retires only the exact
  tracked ObjectRef so a late control return cannot affect a replacement attempt. A
  process-wide one-request cap prevents permanently blocked Ray Client cancellation
  calls from accumulating daemon threads across runner reconnects. A valid exact owner
  that receives a mismatched Ray Job submission identity quiesces
  the untracked observed capability before the durable reservation under the
  lease-to-execution fence and consumes any durable completion before closing the
  channel; a stale or transferred submitter stops only the untracked observed
  capability. Supported Admin bulk lease deactivation and inactive deletion share the
  worker-ID lock order used by recovery; generic lease deletion is disabled so it
  cannot bypass that fence, and view-only Admin users cannot invoke either controlled
  action.
- External result retrieval now fails closed unless a reference has the exact canonical
  scheme, authority, digest-derived path/key, query, and byte count for the configured
  filesystem, S3, or GCS namespace. A configuration-bound migration reader retains the
  raw object-key encoding emitted by v0.2/v0.3. Provider/stat sizes and bounded raw reads
  are byte-count and SHA-256 verified before UTF-8 decode; concurrent filesystem writers
  atomically install complete objects, including on volumes without hard-link support,
  without replacing corrupt content. S3 and GCS writes are also create-only, collision
  reuse requires an integrity-verified read, GCS reads pin the checked generation, and
  cleanup deletes only the verified S3 ETag or GCS generation. Startup validates active
  and retained namespaces, while bounded errors omit references, payloads,
  credentials, and backend exception chains. Task-input references now share that
  exact pre-client grammar, keep malformed query tokens out of durable tracebacks,
  and dispatch historical reads and cleanup to configured retained schemes. Startup
  also rejects identical input/result filesystem roots, S3 endpoint/bucket/prefix
  namespaces, or GCS bucket/prefix namespaces, preventing input retention from
  deleting a still-referenced result. Execution Admin reference fields now use the
  same bounded redaction as attempt diagnostics.
- Ray status, log, traceback, lost-task, and cancellation diagnostics now preserve raw
  redaction evidence in protected task and attempt fields while every ordinary
  package-owned Admin, API, graph, structured-log, observability, and Django
  `TaskResult.errors` / `TaskError.traceback` projection removes bounded terminal
  controls before redaction and display limits. Privileged task-data views keep
  printable text pattern-unredacted but still render controls inert.
  Traceback and graph failure text retains escaped line
  separation with safe wrapping, while control-split secret markers still fail closed
  under redaction. The bounded parser remains linear for unterminated control strings;
  CAN/SUB cancellation retains subsequent visible text across every 7-bit and C1
  control-string form. Structured mapping keys and logging placeholders follow the same
  normalization and fail-closed redaction boundary, normalized key collisions cannot
  replace redactions or enter workflow-progress storage, disabled log levels remain
  lazy, and UNKNOWN Ray Job console details are normalized and redacted. Unsafe Unicode
  format/bidi controls are inert while emoji shaping and private-use glyphs remain
  printable; matching still ignores default-ignorable characters. A startup-validated
  bounded pattern program evaluates every accepted pattern consistently across terminal
  representations, applies an aggregate 250,000-unit matcher ceiling plus structured
  item/text limits, and fails closed rather than enumerating terminal interpretations.
  Its bounded character and transition caches keep repeated diagnostics fast, while
  high-entropy input stops deterministically. Pattern iterables stop at their count cap;
  rejected sources are neither echoed nor retained through exception chaining. A frozen
  Unicode 16.0 safety table keeps projection stable across supported Python versions.
  Oversized low-level text fails closed before projection.
  Unsupported zero-width, backreference, lookaround, flag-changing, or otherwise
  non-regular configured expressions now fail startup by entry index without echoing the
  source; documented consuming expressions retain case-insensitive search semantics.
  Logging arguments and adapter/call-time fields share aggregate traversal budgets,
  non-string mapping keys expose type only, and traceback-controlled text can select only
  an import-free built-in exception class for Django `TaskError`. Workflow output
  previews distinguish harmless terminal
  normalization from policy redaction/truncation, opaque node identities are rejected
  rather than rewritten, and entrypoint persistence failures use the same redacting
  structured logger.
- `django_ray_worker --all-queues` now discovers and deduplicates queues across
  every configured django-ray backend alias while ignoring Celery and other
  backends. Queue selectors and explicit execution-mode flags are mutually
  exclusive, so mixed-backend deployments cannot silently omit Ray work or
  accept contradictory worker arguments. Ray Core mode also rejects
  `--all-queues` across incompatible per-alias cluster targets.
- Workflow execution graphs now keep every dependency connector neutral when a
  downstream node fails. Danger emphasis is limited to the originating failed
  node, so successful ancestors, dependency-propagated failures, and unrelated
  paths no longer turn the graph red.
- Graph cards now label structural paths as `Node ID` and show an explicit
  state-derived `Output` availability value. Pending, running, failed, and
  completed-without-retained-value states are unambiguous without exposing or
  fabricating internal node results.
- Kubernetes adoption guidance now identifies every checked-in manifest and overlay as an
  evaluation or maintainer-validation asset rather than a production-ready stack. It explains the
  fail-closed `DJANGO_DEPLOYMENT_MODE=production` setting without treating it as topology
  certification, documents the shared-Secret and sample-service hazards, emits that boundary before
  every in-repository Kubernetes Make mutator, and replaces promotion of `k8s/base` with an explicit
  production architecture checklist.
- Monthly coverage-debt reporting now separates default-resource tests from the manifest-owned,
  skip-forbidden local-Ray lane, excludes the default-off Compiled Graph probe, appends both phases
  into one line-coverage report, and retains capped phase logs and source-fenced timing evidence.
  Internal 20-minute and 15-minute process-tree deadlines keep a failing hosted runtime inside the
  existing 45-minute workflow ceiling without weakening the global, worker, Ray Job, or tracker
  contracts. Subprocess output is continuously drained into a bounded in-memory tail instead of an
  unbounded temporary file, post-launcher descendants are terminated and fail closed, and missing
  or invalid local-Ray timing evidence fails the phase.
- Local environment bootstrap now selects the available Python 3.12 patch release instead of
  requiring an unavailable historical patch, so `uv` and `make` commands work in fresh development
  containers and continue receiving compatible Python patch updates.
- Documentation now uses the rich `docs/README.md` as its single homepage source.
  Removing the competing `docs/index.md` prevents Zensical's undefined duplicate-index
  resolution from replacing the published product landing page with a source-orientation
  stub on hosted Linux builds.
- The PostgreSQL evidence manifest now includes the priority-migration contract already
  executed by the blocking serial database target, and a repository test keeps those two
  path selections identical. Contributor guidance now points to live inventory commands
  instead of embedding test totals that drift as coverage grows. The supported-Python
  matrix and ordinary local pytest-xdist workflow are unchanged.
- The guarded local Compiled Graph pilot now derives the installed django-ray
  expectation from archived project metadata and rejects an active dependency
  profile that disagrees with the source package version. Project version bumps
  can no longer leave the documented pilot failing against a duplicated stale
  literal before KubeRay execution. Historical records remain self-consistent
  against their embedded profile, while new evidence must match current tracked
  assets; no retained evidence is changed and no capability is promoted.
- The authenticated low-resource Locust demo now grants its active scenario a
  bounded graceful-stop window after the five-minute scheduling period. The
  window exceeds the longest scenario polling deadline, preventing a final
  enqueued task or workflow-summary check from being silently abandoned while
  the run still exits successfully.
- The headless Locust observability demo now also requires one complete ordered
  task-family tour before it can exit successfully. Interactive observation can
  still stop early, while documentation distinguishes Django task-manager logs
  from Ray worker logs and states that the stack and completed rows are retained.
- Live-cluster fault scenarios now keep one visible serial CI job and one disposable Ray
  cluster while executing in fresh pytest processes with individual hard deadlines,
  diagnostic thread dumps, and explicit node-ID timing markers. A bounded host-side
  preflight now proves the Ray Client proxy and per-client backend without propagating
  the runner's implicit `uv run` environment into generic cluster containers, while
  bounded, credential-redacted internal Ray Client error logs remain available before
  cleanup. The package-free submission smoke now installs the testproject's declared
  remote dependencies explicitly rather than receiving testproject-only packages such
  as Unfold from the CI driver. A Ray Client disconnect can no longer contaminate the
  following cancellation scenario or hide its blocked phase behind the aggregate job
  timeout.
- Full-reporting Ray workflows now retain and retry one delayed terminal progress
  snapshot within the configurable total flush deadline, allowing progress-actor
  startup or queued leaf events to complete after execution finishes. If a current
  terminal run still has no admitted schema-v3 summary, bounded Admin and API readers
  report `MISSING` instead of presenting an empty topology; the workflow outcome is
  unchanged and full-detail schema-v3 publication remains a default-off pilot.
- The bundled testproject no longer exposes direct execution-row deletion. Removing a
  running row could orphan Ray work from its durable lifecycle owner, while deleting a
  terminal row would not constitute complete external-result or workflow-detail
  cleanup. Example integrations now keep reads plus fenced cancellation and retry
  without presenting model deletion as a lifecycle operation.
- The repository-root and published `llms.txt` agent guides now share one exact
  content contract, restoring current workflow bounds, schema-v3 pilot status,
  numeric priority behavior, Celery migration, durable-input, and RuntimeEnv
  encryption guidance while preventing the tracked copies from drifting again.
- Changelog integrity checks now keep all post-release work under `Unreleased`, match
  dated headings and comparison chains to the complete Git tag inventory, and preserve
  one fully validated release-candidate path before its tag is cut.
- Read the Docs layouts now reserve fixed-footer clearance in the page footer and both
  independently scrolling navigation sidebars, keeping the final navigation rows above
  the hosted EthicalAds footer at desktop and narrow widths.
- The tracked Locust harness now authenticates with a secret-safe environment token and provides
  a deterministic one-user observability demo that follows lightweight default, priority, sync,
  cluster/workflow, RuntimeEnv, and ML tasks to terminal state. Quick, moderate, historical
  18-user, and stress profiles select their intended classes explicitly instead of activating an
  accidental broad weighted mix, and stress tasks no longer shadow their submission helpers.
- Ray Job task claims and retries now preserve the immutable cluster target selected
  by a Django Tasks backend alias instead of clearing it with stale submission-handle
  metadata. New tasks snapshot the global django-ray address when an alias does not
  override it. The selected target also takes precedence over Ray's ambient address
  variables when clients are constructed.
- Public cancellation and retry examples now use package-owned, attempt-and-generation
  fenced, row-locked control services. Queued cancellation archives the attempt
  immediately; running cancellation remains a best-effort worker request, and terminal
  or racing completion cannot be overwritten by a stale API or admin save. A Ray Job
  stop response of `false` is recorded as `NOT_APPLICABLE` instead of incorrectly
  claiming that interruption was requested.
- Ray Job submission now reserves a deterministic per-execution job ID and selected
  cluster address before making the remote request. Accepted requests whose responses
  are lost retain that exact identity for reconciliation instead of starting a duplicate;
  definite pre-request failures release the reservation, and post-request tracking
  failures retain the durable capability without automatic retry. Ownership-only
  handoff drops the expired submitter's local tracker without stopping the adopted job,
  while genuine identity replacement receives an exact stop.
- A stale Ray Job whose status remains `UNKNOWN` now consumes a valid durable
  completion first. Otherwise it becomes `LOST` only after the stuck-task timeout,
  receives an exact best-effort stop, persists that outcome before manual retry can
  proceed, and is never retried automatically. Expired malformed or invalid envelopes
  receive the same treatment while Ray still reports `PENDING` or `RUNNING`; normal
  failure/retry handling is reserved for terminal Ray states. Failure, success, stop,
  grace-expiry, and timeout decisions now revalidate the observed completion envelope
  so publication during status, log, or cancellation work wins the next reconciliation
  pass. Reconciliation consumes that envelope even while Ray still reports the wrapper
  as running; cancellation returns `COMPLETION_PENDING` and timeout recovery leaves the
  row untouched when publication already won.
- Address-pinned Ray Job version checks and lifecycle status, stop, and log requests
  now have a five-second HTTP timeout. Status timeouts reconcile as `UNKNOWN`; stop
  timeouts persist as `INDETERMINATE` instead of holding an execution row lock
  indefinitely. Ray Client, `auto`, and GCS address discovery now occurs before the
  row lock; the prepared exact-stop capability executes only after ownership and
  identity are revalidated.
- Minimum-supported `django-ninja` versions now render the bundled testproject
  responses correctly.
- PostgreSQL cancellation and terminal coordination now fence updates by execution
  generation.
- The bundled testproject dashboard now retains a successfully verified operator-supplied bearer
  token in tab-scoped `sessionStorage`, so statistics, smoke-task enqueue, metrics, and execution
  views remain authenticated across reloads. It clears credentials rejected with 401 or explicitly
  forgotten and never embeds them in rendered HTML or long-lived browser storage.
- Ray Client task submission now keeps the pre-RuntimeEnv bootstrap import-free on generic Ray
  images and discards failed remote-function definitions before retrying.
- Kubernetes web probes now send explicit `Host` headers that match each production or local
  allow-list without admitting dynamic pod IPs or wildcard hosts.
- The bundled Prometheus configuration no longer scrapes task-manager pods on a
  nonexistent port. Ray process metrics remain separate from authenticated,
  database-backed django-ray application metrics, with a deployment target-health
  acceptance check for that boundary.

### Migration

- Apply migrations `0007` through `0018` before starting upgraded workers:
  `python manage.py migrate django_ray`.
- Drain and stop every Ray Job task manager running `0.3.1`-or-older code before
  starting code from this development line. Let in-flight jobs finish and reconcile,
  or explicitly verify remote quiescence before retrying them; do not run a mixed
  old/new worker fleet. The deterministic pre-reserved submission ID, `UNKNOWN`
  no-auto-retry policy, and completion-envelope fences form one lifecycle recovery
  protocol.
- `0007_raytaskexecution_priority` adds task priority and gives existing rows the
  neutral default `0`.
- `0008_raytaskexecution_priority_constraint` enforces the `-100` through `100`
  database range. It is intentionally non-atomic: PostgreSQL adds the constraint as
  `NOT VALID` and then validates it, while other databases add the check directly.
  Its PostgreSQL operations are rerunnable.
- `0009_taskinputpayload_and_input_reference` adds the durable input
  registry and nullable task reference. Existing inline inputs remain valid; keep
  spillover opt-in until upgraded code is deployed and old Ray Job drivers are drained.
- `0010_raytaskexecution_workflow_run_id` adds nullable workflow-run identity without
  rewriting legacy progress. `0011_raytaskexecution_workflow_plan`
  adds nullable plan identity, selection, and pinned-attempt fields, so old rows and
  rolling old writers remain valid.
- `0012_workflow_progress_summary` adds nullable current/per-attempt schema-v3 summary
  fields reader-first. It does not modify legacy `progress_data`.
- `0013_workflow_progress_detail_storage` adds reader-first run, manifest, page, link,
  and normalized-detail tables without backfilling or reinterpreting legacy snapshots.
  They remain default-dormant except for accepted opt-in terminal-pilot publications.
  Reverse the migration only after disabling schema-v3 publication and exporting
  retained detail needed for audit; reversal deletes those package-owned tables.
- `0014_raytaskexecution_ray_target_address` adds a nullable immutable Ray Job routing
  target. New enqueues snapshot their effective alias-or-global address. New task
  managers lazily preserve a legacy non-`"auto"` Ray Job `ray_address` under the claim
  or retry lock without promoting Ray Core handle metadata; legacy `"auto"` remains on
  the global fallback because old writers used it even without an alias target. Drain
  pre-`0014` task managers before relying on alias routing and drain targeted tasks
  before reversing the migration.
- `0015_raytaskexecution_task_id_unique` rejects ambiguous legacy duplicate task IDs
  without changing rows, then makes the public Django task-result ID globally unique.
  Keep producers and task managers stopped while resolving any bounded preflight
  diagnostic and applying the constraint. On a large execution table, measure the
  preflight and unique-index build on a production-sized staging copy and plan database
  capacity plus a maintenance window; this is not a zero-downtime migration. Reversal
  removes the uniqueness guarantee.
- Before `0016_raytaskexecution_queue_expiration`, stop old workers and preview the
  existing queued backlog as documented in [Queue expiration](tasks.md#queue-expiration).
  The migration gives queued rows a deadline one day after their latest stored
  eligibility time and snapshots the 24-hour policy on other existing executions for
  future retries. Set `DJANGO_RAY_EXISTING_QUEUED_UNLIMITED=1` only when the existing
  queued backlog was intentionally durable. Upgraded workers expire due rows without Ray
  submission. Pause enqueue traffic for the migration and upgrade every enqueue producer
  before resuming it: old writers cannot populate a deliberate policy snapshot. Do not run
  a mixed old/new worker fleet because old workers do not honor the deadline. Reversing
  `0016` maps `EXPIRED` execution and attempt rows to `FAILED` before dropping the policy
  fields while leaving the `0015` task-ID uniqueness guarantee intact; review all
  still-queued work before starting older workers because they have no deadline fence.
- `0017_raytaskexecution_sensitive_data_permission` adds the
  `django_ray.view_sensitive_task_data` model permission without rewriting task rows.
  Apply it before granting the incident-response role; remove any temporary user or
  group grants when an investigation ends.
- `0018_workflow_run_allocation` adds a nullable workflow-run namespace and a non-null
  allocation sequence with a persistent database default of zero. That default permits
  old enqueue writers to omit the new fields during a schema-first rollout or code-only
  rollback. Drain older workflow coordinators before starting 0.4 code. Before a code
  rollback, stop new coordinators and drain active workflows; retain `0018` for that
  rollback and reverse it only in a separate stopped-writer maintenance window because
  reversal drops allocation metadata.
- Keep the schema-v3 pilot disabled by default until the documented activation gates
  are complete. The current schema-v2 coordinator remains the live compatibility
  writer for full reporting; opt-in full-detail terminal publication is limited to the
  documented pilot profile until the remaining ingestion, preparation, capacity,
  migration, and old-writer-drain work is complete. Terminal-only summary publication
  does not enable that detail producer and requires no migration.

## [0.3.1] - 2026-07-18

### Added

- Repository contribution and automated-agent guidance for branch naming, Conventional Commits,
  worktree safety, validation reporting, and optional local Obsidian project memory.
- Explicit `make fix` and CI-equivalent `make ci` developer targets.
- Per-task timeout configuration through the Django Tasks backend.
- Durable execution-generation, completion-envelope, cancellation, and per-attempt history fields,
  with additive migrations and admin visibility.
- Runtime validation for worker scheduling, retry, result-storage, and redaction settings.
- Redaction of sensitive operational data in logs, task metadata, admin views, and sample endpoints.
- Release-version and installed-wheel validation for reproducible package releases.

### Changed

- Local coverage now enforces the same 95% global floor and targeted module floors as CI.
- `make all`, `make lint`, and `make check` are non-mutating; formatting and automatic fixes require
  explicit targets.
- Ray Job completion now uses a durable completion envelope rather than task logs, and timed-out jobs
  receive a best-effort remote stop request before a fenced terminal update.
- Ray Core distributed helpers cache remote definitions, validate inputs, and support bounded
  in-flight submissions while preserving result order.
- Worker shutdown, runner control boundaries, persisted Ray addresses, and stale-task reconciliation
  are more durable across restarts and retries.
- Sample Docker and Kubernetes deployments now use safer defaults and explicit migration/setup flows;
  the sample dependencies are available through the `sample` extra.
- CI pins the release tooling and enforces descriptive Conventional Commit history, including a
  non-empty body and a 72-character line limit for every PR commit.

### Fixed

- Make the tracked Docker quickstart a migrated, authenticated Compose application: web, worker,
  one-shot migration, and bounded smoke services now share PostgreSQL; CI proves fail-closed bearer
  authentication, enqueue, worker execution, and result retrieval with disposable credentials.
- Recover task lifecycle edge cases without allowing stale attempts to overwrite newer execution state.
- Keep Ray Job outcomes independent of operational log output.
- Avoid leaking credentials, tokens, and large result payloads through operator-facing output.
- Use an absolute README logo URL so the PyPI-rendered project page resolves the SVG correctly.

Applications upgrading from 0.3.0 must run the new Django migrations before starting 0.3.1 workers.
No public API or legacy Ray Core handle format was removed in this release; legacy-format removal is
deferred to a future release with explicit migration guidance.

## [0.3.0] - 2026-07-04

### Added

- Performance, compatibility, and `llms.txt` guidance.
- Python 3.14, minimum-direct dependency, and latest dependency CI coverage.
- Ray-native workflow signatures with `step`, `chain`, `group`, and dynamic
  `map_step` primitives.
- Local workflow execution fallback for sync workers and unit tests.
- Per-step Django bootstrap opt-in and Ray resource options.
- Live workflow progress snapshots with node states, counts, and recent events.
- Test-project endpoints for simple fan-out and nested fast/slow workflow examples.
- `TASK_MONITOR_HEARTBEAT_SECONDS` setting for controlling in-flight task
  heartbeat persistence.
- Named RuntimeEnv profiles with inheritance, startup validation, and backend-alias
  selection through Django Tasks.
- Immutable RuntimeEnv JSON and SHA-256 identity persisted on each task execution.
- Per-workflow-step RuntimeEnv profile and inline environment overrides.
- Test-project RuntimeEnv probe and cold-versus-cached benchmark endpoints.
- UI-ready workflow graph snapshots containing stable nodes, dependency edges,
  runtime environment identity, and Ray execution identifiers.
- Application-level `report_progress()` for long-running workflow leaves.
- Workflow graph, node-state, and bounded Ray log-tail example endpoints.
- Ray Job workflow drivers now carry durable task context and lazily initialize
  Ray so they produce the same graph/progress snapshots as Ray Core workflows.

### Changed

- Documentation examples are now complete, file-scoped, and aligned with the public
  result refresh, queue priority, workflow, and RuntimeEnv APIs.
- Ray Core durable tasks now use a module-level remote executor instead of defining
  and serializing a nested remote function for every submission.
- Ray Core monitor heartbeats are written in one batch at a configurable interval
  instead of on every 100 ms polling iteration.
- The KubeRay example now uses the upstream Ray image for head and worker
  containers; project code and Python dependencies arrive through RuntimeEnv.
- Workflow progress persistence now follows coordinator revisions instead of
  writing an unchanged snapshot every polling interval.
- Workflow leaf output now uses structured, correlation-friendly logging.
- Ray Core converts trusted local RuntimeEnv code paths into content-addressed
  GCS package URIs before per-task submission; local uploads now fail early with
  a clear message when attempted through Ray Client.
- Ray Client submissions serialize the outer bootstrap executor by value, allowing
  generic Ray head images to apply the task RuntimeEnv before importing django-ray.

## [0.2.0] - 2026-05-15

### Added

- Pluggable oversized result storage backends:
  - `RESULT_STORAGE_BACKEND="digest"` (default metadata-only pointer)
  - `RESULT_STORAGE_BACKEND="filesystem"` with `RESULT_STORAGE_FILESYSTEM_PATH`
  - `RESULT_STORAGE_BACKEND="s3"` with `RESULT_STORAGE_S3_BUCKET` (+ optional prefix/region/endpoint)
  - `RESULT_STORAGE_BACKEND="gcs"` with `RESULT_STORAGE_GCS_BUCKET` (+ optional prefix)
- Filesystem-backed `result_reference` format (`resultfs://...`) for retrievable oversized payloads.
- Object-storage `result_reference` formats (`s3://...`, `gs://...`) for retrievable oversized payloads.
- Result storage reference documentation: `docs/reference/result-storage.md`.
- Opt-in live Ray cluster fault-injection integration suite:
  - `tests/integration/test_live_failure_injection.py`
  - configured by `DJANGO_RAY_LIVE_CLUSTER_TESTS`, `DJANGO_RAY_LIVE_RAY_ADDRESS`, `DJANGO_RAY_LIVE_MIN_NODES`.
- Optional package extras for result storage SDKs:
  - `django-ray[s3]`
  - `django-ray[gcs]`
  - `django-ray[object-storage]`
- Explicit documentation of at-least-once execution semantics and idempotency
  requirements for side-effecting tasks.
- Dedicated manual GitHub Actions workflow for live cluster fault tests:
  - `.github/workflows/live-cluster.yml`
  - default CI now excludes `live_cluster` tests.
- Zensical documentation toolchain:
  - `zensical.toml` site configuration
  - strict docs build workflow: `.github/workflows/docs.yml`
  - Make targets for docs build/serve.
- Read the Docs configuration for building the Zensical site as a custom static HTML build.
- KubeRay operator integration assets for Kubernetes:
  - `k8s/overlays/kuberay-kind/ray-cluster-kuberay.yaml` (`RayCluster` + dashboard service)
  - `k8s/overlays/kuberay-kind/` local kind overlay (removes legacy static Ray Deployments from base)
  - Make targets for install/deploy/delete/status using KubeRay.

### Changed

- Worker oversized result handling now routes through configurable storage backends and
  falls back to digest-only references if backend persistence fails at runtime.
- `RayTaskBackend.get_result()` now reloads retrievable oversized payloads from
  `result_reference` when `result_data` is empty.
- Ray Job reconciliation now adopts orphaned persisted jobs from inactive workers before
  falling back to timeout-based stuck recovery.
- Ray Core reconnect cleanup now routes stale in-flight tasks through the normal retry policy.
- Ray-dependent integration tests now skip cleanly when local embedded Ray cannot start.
- Versioned docs deployment is deferred; docs currently build as a single Zensical site.

## [0.1.1] - 2026-01-20

### Fixed

- Documentation and README link corrections.

## [0.1.0] - 2026-01-19

Initial release.

### Added

- **Django Tasks Integration**: Ray-based backend for Django 6's native Tasks framework
- **Multiple Execution Modes**:
  - `--sync`: Direct execution without Ray (for testing)
  - `--local`: Local Ray cluster via `@ray.remote`
  - `--cluster`: Remote Ray cluster via `@ray.remote`
  - Default: Ray Job Submission API (process isolation)
- **Database-Backed Reliability**:
  - Task state tracking in PostgreSQL/SQLite
  - Automatic retries with exponential backoff
  - Configurable retry exception denylist
  - Stuck task detection and recovery
- **Worker Management**:
  - `django_ray_worker` management command
  - Worker lease coordination for distributed deployments
  - Graceful shutdown handling
  - Concurrent task processing
- **Django Admin Integration**:
  - Task execution monitoring
  - Manual retry and cancel actions
  - Ray Dashboard deep links
  - Color-coded task states
- **Kubernetes Deployment**:
  - Kustomize manifests for K8s deployment
  - TLS support for Ray cluster communication
  - PostgreSQL and Ray cluster configuration
  - Prometheus/Grafana monitoring setup
- **Distributed Computing Utilities**:
  - `parallel_map` for parallel task execution
  - `scatter_gather` for heterogeneous parallel tasks
  - Full Django ORM access from Ray workers

### Requirements

- Python 3.12 or 3.13
- Django 6.0+
- Ray 2.53.0+
- PostgreSQL (recommended) or SQLite

[Unreleased]: https://github.com/dariuszpanas/django-ray/compare/v0.9.0...HEAD
[0.9.0]: https://github.com/dariuszpanas/django-ray/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/dariuszpanas/django-ray/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/dariuszpanas/django-ray/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/dariuszpanas/django-ray/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/dariuszpanas/django-ray/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/dariuszpanas/django-ray/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/dariuszpanas/django-ray/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/dariuszpanas/django-ray/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/dariuszpanas/django-ray/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/dariuszpanas/django-ray/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/dariuszpanas/django-ray/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/dariuszpanas/django-ray/releases/tag/v0.1.0
