# Worker Execution Modes

The task-manager process always claims durable work from Django's database. Its
execution mode determines how that work reaches Ray.

For how these transports compose with Data, Train, Tune, RLlib, Serve, and Compiled
Graph, see the [Ray Ecosystem Support and Install Matrix](ray-ecosystem.md).

## Comparison

For a new Kubernetes integration running ordinary durable background jobs, start
with **Ray Job**. Its isolated driver can continue independently of the submitting
task-manager connection. Configure retrievable input storage and deliver your
application dependencies to the Ray driver and workers as described below and in
the [Kubernetes guide](deployment/kubernetes.md). Start with one queue and one
task manager, verify a small task end to end, then set concurrency for the available
cluster capacity.

Choose Cluster Ray Core when measured startup overhead warrants it and your bounded
work can accept the connection-owned lifetime described below. Sync and Local Ray
Core remain useful development modes. These choices do not change the Django task
enqueue API, and none automatically enables the Admin workflow graph. See
[workflow visibility](workflows.md#what-to-expect-in-django-admin).

| Mode | Command | Best fit | Relative startup cost |
|---|---|---|---|
| Sync | `--sync` | Tests and debugging | Lowest |
| Local Ray Core | `--local` *(or default `RUNNER="ray_core"` with `RAY_ADDRESS="auto"`)* | Development and one-machine execution | Low after Ray starts |
| Cluster Ray Core | `--cluster=ray://host:10001` | Bounded low-latency workflows with a connection-owned lifetime | Low |
| Ray Job | `--ray-job` *(or `RUNNER="ray_job"`)* | Isolated, coarse, or long-running jobs | Highest |

Without a mode flag, `django_ray_worker` uses `DJANGO_RAY["RUNNER"]` (`"ray_core"` by default).
If `RUNNER="ray_core"` and no mode flag is supplied, `RAY_ADDRESS="auto"` selects local mode and
a cluster address selects cluster mode. Pass `--ray-job` or set `RUNNER="ray_job"` to run the
Ray Job Submission API runner.

Both synchronous and coroutine Django tasks (as well as `async def` workflow steps and
`distributed.py` callables) are supported in every mode. A coroutine gets one fresh event loop
for its invocation; the task manager itself remains synchronous and continues to own claims,
heartbeats, retries, and reconciliation.

## Sync

```bash
python manage.py django_ray_worker --queue=default --sync
```

No running Ray cluster is required. Tasks execute in the task-manager process, one at
a time, which makes breakpoints and deterministic tests straightforward. Ray-native
workflow signatures use their local fallback, so sync mode does not demonstrate
parallel speedup or Ray failure behavior.

Coroutine tasks are awaited to completion on their per-task loop. While that loop is
running, the same sync worker cannot perform coordination work or interrupt the task.
Cancellation and timeout decisions are applied after control returns, matching the
existing limitation for long-running synchronous callables.

## Local Ray Core

```bash
python manage.py django_ray_worker --queue=default --local
```

The task manager starts a local Ray runtime, and the dashboard is normally available at
http://127.0.0.1:8265. Use this for development, workflow tests, and single-machine
parallelism.

Coroutine tasks run on the reused Ray worker but do not reuse an event loop from a
previous task. Await all child work before returning; detached `asyncio` tasks are not
durable Ray or Django tasks.

## Cluster Ray Core

```bash
python manage.py django_ray_worker \
  --queue=default \
  --cluster=ray://ray-head.example:10001
```

The task manager submits functions through Ray Client. Worker processes are reused,
workflow leaves exchange object references directly, and there is no separate Ray Job
driver per durable task. This is the lowest-overhead remote mode for bounded short
tasks, high throughput, and multi-stage workflows when the task-manager connection is
operated as part of the workload lifetime.

Cluster-mode workers retain the selected command address when constructing a
Ray Core runner during startup, reconnect or submission. If the connection
disappears between the command's check and runner construction, any initialization
by that constructor uses the same address instead of independently choosing the
ambient `RAY_ADDRESS` or `auto`. This preserves the selected connection argument;
it does not attest the identity of an already-connected runtime or provide a
target fence across every later Ray call.
If cluster-mode construction has no selected address, it refuses before creating
a runner instead of falling back to the environment.

Standalone `RayCoreRunner()` calls retain their environment/default lookup, and
local-mode initialization keeps its existing discovery and helper configuration.
Initialization failures retain the existing control flow: startup continues to
the worker loop for recovery, reconnect tries at most five times, and a missing
runner's constructor failure during submission reaches the worker's outer cleanup.

Ray Client is not an independent job lifecycle. An unexpected disconnect receives a
30-second reconnect grace period by default; Ray's
`RAY_CLIENT_RECONNECT_GRACE_PERIOD` environment variable can change it. If the task
manager cannot reconnect, Ray drops that client's references and documents the result
as terminating its in-flight workload. django-ray retains the outer database row and
can reconcile or retry it, but retry starts a new attempt: it does not resume completed
leaves, prove an external side effect did not happen, or roll anything back. Keep the
task-manager connection stable, bound the work, and make effects idempotent. Ray's own
[Ray Client guidance](https://docs.ray.io/en/latest/cluster/running-applications/job-submission/ray-client.html)
recommends Ray Jobs for long-running work and documents architectural limitations for
Train and Tune over Ray Client. django-ray has not validated Train, Tune, RLlib, or
other component-owned lifecycles on this transport. Keep them off Ray Client unless
their own integration evidence establishes the complete lifecycle; use an
application-owned Ray Job or the component's normal operator instead.

## Ray Job

```bash
python manage.py django_ray_worker --queue=default --ray-job
```

With `--ray-job` or `DJANGO_RAY["RUNNER"] = "ray_job"`, each durable task is submitted through
Ray's Job Submission API and gets an isolated driver process. Ray-native workflows and
`parallel_map()` are supported: when `use_ray=None` inside a Ray Job driver, django-ray
automatically connects to the local cluster (`ray.init(address="auto")`) before submitting leaves.

Choose Ray Job when driver isolation, independent logs, a long or coarse job lifecycle,
or execution independent of the submitting task-manager connection is more valuable
than startup latency. An accepted Ray Job still does not survive every driver or
cluster failure; its application checkpoints and outer retry contract remain explicit.
Avoid it for thousands of tiny tasks.

Coroutine tasks use the same encoded entrypoint and completion envelope as synchronous
tasks. The isolated driver owns the per-task loop, and a Ray Job stop request terminates
that driver rather than preserving detached coroutine children.

Ray Job task managers require a retrievable `INPUT_STORAGE_BACKEND`, even when argument
spillover is disabled. New rq2 submissions store the complete canonical request there,
bind its reference to the durable row, and pass only a bounded locator plus opaque
identity/protocol/content metadata to Ray. The driver validates the locator before
storage I/O and the retrieved canonical request before Django setup, input hydration, or
application callable import/invocation; a compatible replacement task manager can
reconcile the same persisted job ID and reference. Unversioned payloads and the
earlier strict rq1 inline carrier are rejected before application setup in 0.6.0;
they are not accepted execution adapters. Historical data stays readable, and
retained reconciliation does not authorize replay or a mixed-version rollout.
Remaining Beta releases use the
[coordinated upgrade procedure](stability.md#coordinated-beta-upgrades):
drain on the old version, stop old writers and update components together.
Strict rejection or a strict terminal driver without an exact completion is never
automatically retried. The rejection exit code is diagnostic rather than proof of
execution phase, and Ray Job logs are not compatibility authority. Nested workflow,
fold, and distributed application boundaries inherit the strict identity/protocol
fence; exact Ray/Python/cluster attestation remains separate.

## Distributed Utilities

`parallel_map()`, `parallel_starmap()`, and `scatter_gather()` work in local, cluster,
and Ray Job execution. Their callables must be serializable; module-level functions are
the reliable pattern:

```python
# myapp/tasks.py
from django.tasks import task

from django_ray.runtime.distributed import parallel_map


def process_one(item_id: int) -> dict[str, int | bool]:
    return {"id": item_id, "processed": True}


@task(queue_name="default")
def process_batch(item_ids: list[int]) -> list[dict[str, int | bool]]:
    return parallel_map(process_one, item_ids, max_concurrency=16)
```

Available helpers:

- `parallel_map(func, items)` applies one callable to every item.
- `parallel_starmap(func, argument_tuples)` unpacks positional arguments.
- `scatter_gather(calls)` executes heterogeneous call tuples.
- `get_num_workers()` reports the current Ray worker-node count.
- `get_ray_resources()` reports cluster resources.

Distributed helper remote wrappers are cached per process, so repeated calls do not
register a new Ray function definition. `max_concurrency` must be at least `1` when
provided, and resource requests (`num_cpus`/`num_gpus`) must be finite and non-negative.
`parallel_starmap()` requires argument tuples, while `scatter_gather()` requires
`(callable, args_tuple, kwargs_dict)` entries. Bounded calls use a sliding submission
window and still return results in input order.

All three helpers accept keyword-only `max_concurrency=None`; an integer selects
the maximum outstanding submission window. The default still submits all calls.
Request construction and scatter callable pickling happen as a slot becomes
available. Strict operations validate and detach their invariant request context
once; map/starmap hash their shared callable once, while scatter binds each
prepared callable separately. Every leaf still validates its full exact request
before callable unpickling or application setup. The wire schema is unchanged.

Callability, resource/window values and all argument tuple/dictionary shapes are
checked before submission. Map/starmap pickle their shared callable before any
child starts. Scatter can discover a later callable's serialization error after
earlier children started; it preserves that error and applies the owned-child
cleanup below. It does not retry those children automatically.

This bounds additional unscheduled request preparation, not the entire helper's
memory. Inputs are still a materialized sequence, results are still an ordered
list, and each item's arguments, callable bytes and Ray transport allocations
need application sizing. The helper retains at most one callable digest cache
entry for the current operation. Use an explicit window for large fanouts.

If submission, result collection, or the caller is interrupted, the helpers make
one best-effort `ray.cancel(ref, force=False, recursive=True)` request for each
still-unready submitted result they still own. They retain the original
exception, stop submitting new items, and do not replay work. Consumed results,
already-ready tasks, and unrelated task references are excluded before
cancellation so already-finished or already-failed tasks are not cancelled.

Cleanup does not wait for children to drain or force-kill workers. Its number of
cancellation requests is bounded by the outstanding submission window (all
submitted calls when no limit was selected), but a Ray cancellation RPC has no
additional wall-clock timeout here. A request is not proof that application code
or its descendants have stopped, and previously completed effects are not undone.
Use application idempotency and reconciliation before retrying uncertain work.
These are synchronous list-returning helpers; they expose no generator-close API.
See [Ray's cancellation semantics](https://docs.ray.io/en/latest/ray-core/api/doc/ray.cancel.html).

For dependent stages and UI-visible graphs, prefer
[Ray-native workflows](workflows.md).

## Choose an Execution Model

| Main concern | Start with |
|---|---|
| deterministic tests or stepping through Python | Sync |
| development on one machine | Local Ray Core |
| bounded low-latency work while the task-manager connection remains stable | Cluster Ray Core |
| long/coarse work or a driver independent of the task-manager connection | Ray Job |

Ray Core is the performance default. Ray Job is deliberately more expensive: choose it
because isolation is worth the cost, not merely because it is the configuration
default.

## See Also

- [Performance](performance.md) for workload-size and batching guidance
- [Runtime Environments](runtime-environments.md) for environment startup cost
- [Kubernetes Deployment](deployment/kubernetes.md) for local evaluation and the production
  architecture checklist
- [Multi-Cluster and Headless GPU Deployments](deployment/multi-cluster.md) for pull-based
  per-island `ray_core` workers (including `--include-dashboard=false` GPU hosts) versus
  centralized `ray_job` target pools (`RAY_TARGETS`)
