# Ray-Native Workflows

Workflow graph leaves settle from their final Ray outcome after retries. A
successful retry clears the transient error and retains the successful
invocation's bounded output preview and progress. Delayed invocation events
cannot overwrite settled detail. The coordinator observes a separate metadata
reference, not the application result. Pending metadata is capped by the selected
topology-node limit; each marker obeys the progress event byte limits. One
producer retains at most one additional bounded latest event for that marker.
Missing, invalid or uncertain metadata disables graph publication without
cancelling or retrying successful application work. These bounds do not establish
aggregate admission across live progress producers. Full reporting uses bounded
terminal graphs by default; live graph updates remain unsupported.

django-ray workflows combine one durable Django task with low-overhead Ray-native
steps. The outer task is queued, retried, cancelled, and recorded in the database.
Internal workflow steps are submitted directly to Ray and exchange intermediate
values through Ray object references without creating a database row per step.

This is unrelated to the removed upstream `ray.workflow` package. See the
[Ray Ecosystem Support and Install Matrix](ray-ecosystem.md#ray-workflows) for that
distinction and the durable boundary for optional Ray components.

This model is intended for fan-out workloads where database-backed dispatch would
cost more than the individual units of work.

`WorkflowSignature` objects are reusable definition builders. They are not durable
execution plans, and a logically static `chain` or `group` is not automatically a
compiled graph. The maintained [workflow-plan contract](workflow-plans.md) separates
definitions, immutable plans, per-run invocations, logical work, physical actors, and
execution strategies while preserving this public API.

## Requirements

For a first Kubernetes integration of ordinary durable background work, start with
[Ray Job](worker-modes.md#ray-job), including its retrievable input storage and
application dependency delivery requirements. The following Ray Core example is
the alternative for bounded work where lower submission latency justifies a
connection-owned lifetime. Changing transport does not enable workflow graphs.

Cluster Ray Core is the lowest-latency remote path for bounded workflows while the
task-manager Ray Client connection remains part of the workload lifetime. A disconnect
beyond Ray's reconnect grace period terminates its in-flight work; an outer retry
replays the workflow rather than resuming completed leaves. Ray Job mode also supports
workflows and is the safer starting point for long or coarse work that must continue
independently of the submitting connection: its isolated driver connects back to Ray
lazily before submitting leaves. Local execution is available for sync workers and
unit tests. See [worker execution modes](worker-modes.md#cluster-ray-core).

```python
DJANGO_RAY = {
    "RAY_ADDRESS": "ray://ray-head:10001",
    "RUNNER": "ray_core",  # Lowest submission overhead.
}
```

Start a worker normally, or select the cluster explicitly:

```bash
python manage.py django_ray_worker --cluster=ray://ray-head:10001
```

## Complete Dynamic Fan-Out

The following is one complete `myapp/workflows.py` module. Every callable is defined at
module scope so Ray workers can import it:

```python
from django.tasks import task

from django_ray.workflows import chain, map_step, step


def build_items(count: int) -> list[int]:
    return list(range(count))


def calculate(value: int) -> dict[str, int]:
    # Stand-in for one independently expensive API or compute operation.
    checksum = sum((value * number) % 97 for number in range(500_000))
    return {"value": value, "checksum": checksum}


def summarize(results: list[dict[str, int]]) -> dict[str, int]:
    return {
        "items": len(results),
        "checksum": sum(result["checksum"] for result in results),
    }


calculation = chain(
    step(build_items),
    map_step(calculate, ray_options={"num_cpus": 0.25}).with_limits(
        max_concurrency=16,
        max_items=10_000,
    ),
    step(summarize),
)


@task(queue_name="default")
def calculate_batch(count: int) -> dict[str, int]:
    return calculation.run(count)
```

Calling `calculate_batch.enqueue(20)` creates one durable `RayTaskExecution`. Once it
starts, `build_items`, every `calculate` call, and `summarize` are connected inside
Ray. After its input iterable resolves, the bounded `map_step` consumes that iterable
lazily, keeps at most 16 map items submitted at once, incrementally resolves them, and
returns results in input order.

For a Kubernetes sync, the same shape is typically `list_namespaces → map(sync one
namespace) → summarize`. Keep client creation or discovery outside the smallest inner
resource loop where possible, and batch resources when each API operation is shorter
than Ray submission overhead.

## What to expect in Django Admin

`calculate_batch.enqueue(20)` creates one durable task row. The workflow's leaf
steps run within that task; they do not each create a Django task row with a
separate retry or result lifecycle. Inspect the outer task for its durable state,
attempt and final result. Open **Workflow execution** for workflow diagnostics.

With default `full` reporting, the execution graph becomes available after the
workflow finishes and its bounded publication succeeds. It is a **terminal** view;
running workflows do not expose a live execution graph. Ordinary package and sample
installations use the same publication path without a schema-selection setting.

If a graph is missing, check these conditions in order:

1. The task ran a django-ray workflow in Ray. Sync/local-fallback execution does
   not publish the Ray workflow graph, and an ordinary task is not a workflow.
2. The workflow has finished. During execution, task status remains available.
3. The run used `full` reporting. `terminal_only` intentionally provides a summary
   without node detail; `disabled` provides no workflow progress publication.
4. Publication completed and retained complete detail within the Admin limits:
   100 nodes, 256 edges, 100 detail records and a 128 KiB response. Missing,
   expired, truncated or oversized data does not produce a partial graph.
5. You are viewing the intended attempt. Historical graphs require a retained
   terminal publication for that attempt; upgrading does not backfill older runs.

A successful task with no graph is possible: observability publication is
best-effort and does not replace the task result. Do not rerun a side-effecting
task solely to recover a visualization without checking its idempotency.
A `publication_failed` warning identifies an observation failure, not a failed
application result. Inspect its bounded diagnostic and storage availability. The
small default terminal adapter prepares admitted graphs in memory; it does not
require a SQLite temporary workspace. Larger preparation tools have separate
[temporary-storage requirements](reference/settings.md#temporary-storage-for-full-workflow-publication).

When the saved summary identifies the reason, Admin explains whether the workflow
is unfinished, reporting was disabled or terminal-only, or detail expired or went
missing. If no supported summary exists, Admin cannot infer which reporting settings
were active for that attempt. It shows the general publication checklist instead of
promising that waiting or changing today's settings will recover an old graph.

The [progress contract](#graph-and-progress-schema) describes historical reads,
retention and incomplete-publication states. Changing today's settings cannot
recover detail that an earlier run did not retain.

## Bound Dynamic Fan-Out

Call `with_limits()` on a map signature when its input cardinality is data-dependent:

```python
sync_namespaces = map_step(
    sync_namespace,
    ray_options={"num_cpus": 0.25},
).with_limits(
    max_concurrency=8,
    max_items=500,
    cancel_timeout_seconds=1.0,
)
```

`max_concurrency` is an admission window. At most that many map-item result references
are retained while Ray work is pending, and results are collected as individual items
finish. Fast items can therefore make room without waiting for an earlier slow item,
while the final list remains in input order. The window counts **map items**, not every
physical task in a nested signature. A mapped `group` with three branches and a window
of eight can have up to 24 branch tasks plus its bounded per-item collectors submitted.
A nested dynamic map needs its own `with_limits()` contract; an outer window cannot cap
the number of leaves expanded inside one map item.

Lazy admission begins only after `map_step` calls `executor.resolve()` for its input. If
an upstream Ray task returns a list or inventory, that task still produces the complete
value and Ray transfers and deserializes it into the workflow coordinator before the
first map item is admitted. Only an iterator that is already available locally is pulled
one item at a time by the admission loop. For pull-driven paginated external sources, see
`django_ray.workflow.paged_input` below.

For every admitted item, django-ray retains the terminal result reference and the
physical dependency references created by its nested `chain` or `group`. Those cleanup
references are released as soon as the item result is collected, so their peak remains
the admission window multiplied by the signature's fixed physical width.

`max_items` is an expansion safety limit. Sized inputs that exceed it fail before any
leaf is submitted. For a generator, detecting overflow requires reading item
`max_items + 1`; work completed before that discovery is not rolled back. Use idempotent
leaves when iteration, retries, or cancellation can overlap external side effects.

On the first leaf, iterator, or collection failure, django-ray stops reading new items,
requests cancellation for every retained physical reference belonging to the failed and
pending items, and waits up to `cancel_timeout_seconds` for them to become terminal. It
does not assume that cancelling a final task also cancels its Ray input dependencies.
The default deadline is one second. The original exception is always re-raised.
References still pending after the deadline are released rather than making cleanup wait
indefinitely; an uncooperative running leaf may consequently finish after the workflow
has failed. The deadline bounds only Ray cancellation and drain waiting. It does not
bound input deserialization or arbitrary user iterator cleanup such as a generator's
`close()` method.

Bounded maps use one aggregate `kind="map"` progress node with submitted, completed,
in-flight, and input-exhaustion counters. Their physical item nodes are intentionally
omitted from the live workflow graph. This keeps observability proportional to the
declared workflow rather than to a 10k- or 50k-item expansion. For the same reason,
`report_progress()` returns `False` inside those physical item leaves; the aggregate map
counters remain available.

Incremental collection bounds pending references, not total result bytes. The ordered
result list is still materialized in the workflow coordinator before it is placed back
in Ray, so coordinator memory remains proportional to total output size. Use
`with_result_buffer()`, `reduce()`, or the bounded chunked transport helpers below when
intermediate output size dominates coordinator memory.

### Opt-in Ray result buffer

When the next stage is a Ray step, a bounded map can keep its complete intermediate
list out of the outer workflow coordinator:

```python
sync_resources = chain(
    step(list_namespaces),
    map_step(sync_namespace, ray_options={"num_cpus": 0.25})
    .with_limits(max_concurrency=8, max_items=500)
    .with_result_buffer(
        max_serialized_bytes=64 * 1024 * 1024,
        actor_options={
            "num_cpus": 0.25,
            "memory": 128 * 1024 * 1024,
            "resources": {"workflow_result_buffer": 1},
            "scheduling_strategy": "SPREAD",
        },
    ),
    step(summarize_sync),
)
```

This is an explicit transport selection. `max_concurrency`, `max_items`, and
`max_serialized_bytes` must all be positive caller-declared limits. `actor_options`
must explicitly set `num_cpus > 0` and an integer `memory` request at least as large
as `max_serialized_bytes`. The only optional version 1 actor fields are a bounded
positive `resources` mapping and `scheduling_strategy="DEFAULT"` or `"SPREAD"`;
unknown fields are rejected instead of being forwarded to Ray.
Every requested custom resource must be advertised by an eligible cluster node. If
it is unavailable, the ready handshake intentionally remains pending while ordinary
progress flushing and cancellation stay live, and no map leaf effects begin.

The non-detached actor has fixed `max_restarts=0`, `max_task_retries=0`,
`max_concurrency=1`, and `max_pending_calls=2`. django-ray waits for its ready
acknowledgement through normal progress-flushing resolution before admitting leaf
side effects. The leaf admission window remains at `max_concurrency`, but the outer
coordinator uses `ray.wait(..., fetch_local=False)` to select a ready leaf without
decoding it. It then submits and completely resolves one small append acknowledgement
before issuing another actor call. The second pending-call slot only gives Ray room to
retire a completed prior call from the sender handle's bookkeeping before accepting its
successor. It does not permit concurrent protocol transitions, multiple unacknowledged
calls, or an extra retained result. Map payloads are never resolved by the coordinator.

The byte limit counts bytes actually retained by the version 1 `ray.cloudpickle`
codec using pickle protocol 5. An append serializes first, checks the prospective item
and byte totals, and mutates retained state only when both remain within their bounds.
This is not a limit on decoded Python heap size, transient serialization memory, Ray
wire bytes, or object-store bytes. The scheduler `memory` request accounts for actor
placement but is not a hard process-memory limit.

Finalization returns the ordered Python list and a small acknowledgement as two direct
Ray returns. It does not call `ray.put()` inside the actor and does not nest an
`ObjectRef` inside another return. The coordinator proves both returns are materialized,
resolves only the acknowledgement, kills the actor best effort, and passes the one
unresolved payload reference to the downstream Ray step. Append and finalization waits
continue flushing ordinary workflow progress.

If the buffered map is terminal, `run()` necessarily resolves that final reference and
the coordinator still uses O(total output) memory. A downstream step also materializes
the complete ordered list and therefore uses O(total output) consumer memory, while the
object store holds the final object. The actor itself transiently decodes the complete
list during finalization. Chunked/reducer transport primitives live in
`django_ray.workflow.map_transport` for future executor integration.

A version 1 result-buffer map cannot be nested inside a dynamic map; plan
materialization rejects that topology before actor or leaf effects so actor
multiplication stays explicit. Local execution preserves input order, `max_items`, and
ordinary leaf failure behavior without creating an actor. It validates and fingerprints
the buffer selection but does not retain, cloudpickle, or measure results against
`max_serialized_bytes`; that byte limit is specifically the Ray actor's retained-byte
contract and is enforced only during Ray execution. Maps that do not call
`with_result_buffer()` retain their existing bounded or eager transport exactly.
Cleanup cancels pending or resolving leaf references plus their captured nested
dependencies, then discards the serialized bytes retained by the actor and kills it
best effort on failure or cancellation. Non-detached ownership also cleans the actor
when its owner dies, but the protocol makes no cleanup, recovery, or durability
guarantee after node loss.

### Opt-in ordered result fold

When a workflow needs one compact summary rather than the complete mapped list, call
`reduce()` on a bounded map:

```python
sync_resources = chain(
    step(list_namespaces),
    map_step(sync_namespace, ray_options={"num_cpus": 0.25})
    .with_limits(max_concurrency=8, max_items=500)
    .reduce(
        step(
            merge_sync_summary,
            runtime_env="kubernetes-sync",
        ),
        initial=empty_sync_summary,
        max_serialized_bytes=8 * 1024 * 1024,
        actor_options={
            "num_cpus": 0.25,
            "memory": 16 * 1024 * 1024,
            "scheduling_strategy": "SPREAD",
        },
    ),
    step(store_sync_summary),
)
```

`reduce()` changes the map result from `list[item]` to one accumulator. It requires
positive `max_concurrency`, `max_items`, and `max_serialized_bytes` limits, an explicit
`initial` value (including explicit `None` when appropriate), the same narrow
resource-accounted `actor_options` accepted by `with_result_buffer()`, and exactly one
`Step` reducer. The reducer contract is a strict input-order left fold:

```python
reducer(accumulator, item, *bound_args, **bound_kwargs) -> accumulator
```

The reducer must be synchronous and return a concrete non-generator value. Reducer Ray
task options are rejected because it runs inside the fold actor, not as a separate Ray
task. Its importable callable identity, Django bootstrap flag, bound-argument schema,
and resolved effective RuntimeEnv are applied to and fingerprinted with that actor.
Actor-internal calls do not create per-item progress nodes, and `report_progress()` or
durable workflow task context inside the reducer is unsupported in version 1. Reducers
should be pure: retries or failures do not provide exactly-once reducer side effects.

The initial accumulator is invocation data. Its value is cloudpickled and validated by
the actor before any mapper leaf is admitted, but it is never persisted in the effective
plan or included in the plan fingerprint. The plan records only the required initial
binding schema. Local execution also cloudpickle round-trips the initial value before
leaves so every run receives a fresh decoded accumulator, and it imports and validates
the reducer before mapper effects. A reducer supplied only by a RuntimeEnv is therefore
Ray-only. Local mode does not create an actor or enforce the Ray retained-byte limit.

Leaves may finish in any order, but the actor keeps its accumulator serialized and folds
only the next contiguous input index. Admission credits are replenished only when items
are incorporated. If the earliest item is slow, no more than
`min(max_items - 1, max_concurrency - 1)` later results can be retained, and no more than
`max_concurrency` mapper references remain admitted. This head-of-line backpressure is
intentional: the reducer need not be associative or commutative, so a parallel tree
reduction would change behavior.

The actor still executes protocol transitions serially with `max_concurrency=1`, and the
coordinator completely resolves each small acknowledgement before issuing the next
transition. `max_pending_calls=2` leaves one per-handle bookkeeping slot for Ray to retire
a completed prior call without rejecting its successor; it does not permit two
fold transitions to execute concurrently.

`max_serialized_bytes` covers the serialized accumulator plus serialized out-of-order
items retained by the actor. Initial, individual item, resulting accumulator, and
combined-state checks are transactional: state changes only after the complete
contiguous fold candidate succeeds. Overflow can still be completion-order-sensitive.
For example, an early large out-of-order result may fail the combined-state check before
the missing earlier item can reduce the accumulator. A schedule-independent byte limit
would require a different deferred/backpressure protocol. The limit does not hard-cap
temporary decoded actor heap, reducer working memory, serialization scratch space, Ray
wire bytes, or object-store bytes. Ray's scheduler `memory` request remains placement
accounting rather than process enforcement.

The coordinator waits for leaves with `ray.wait(..., fetch_local=False)`, resolves only
small protocol acknowledgements, and never decodes mapped items or the intermediate
accumulator. Finalization returns the accumulator and acknowledgement as two direct Ray
returns; one unresolved accumulator reference becomes the single dependency of a
downstream Ray step. A terminal fold necessarily resolves that one accumulator in
`run()`, so its final size still matters, but no O(total item) list is constructed.

Fold mode and `with_result_buffer()` are mutually exclusive. A version 1 fold cannot be
nested inside a dynamic map, and its mapper cannot itself contain a dynamic map; plan
materialization rejects both shapes before actor or leaf effects. Static `chain` and
`group` mapper bodies remain supported. Mapper, reducer, actor, byte-limit, and
cancellation failures stop admission, recursively cancel pending nested dependencies
without fetching their payloads into the coordinator, discard actor state, and preserve
the original exception. Non-detached ownership and fixed no-restart semantics match the
result-buffer protocol. List-preserving chunked or hierarchical transport helpers are
provided in `django_ray.workflow.map_transport`.

Calling `map_step()` without `with_limits()` retains the original eager behavior for
compatibility. New dynamic workloads should normally choose an explicit window and an
input cap. Local execution preserves inputs, ordered outputs, limits, and failures but
runs leaves sequentially.

### Choose Concurrency and Batch Granularity

For a rate-limited Kubernetes or HTTP API, `max_concurrency` limits concurrent batches;
it does not enforce requests per second. Keep the API client's own token-bucket or
server-advertised retry policy enabled. Choose the mapped item deliberately:

- Map one namespace when discovery and reconciliation can share one client session and
  one failure boundary.
- Map one `(namespace, resource_kind)` batch when namespaces contain enough resources to
  leave cluster capacity idle.
- Batch several tiny resources into one item when a single API round trip is shorter
  than Ray submission overhead.

Start with a window no larger than the external client's connection pool, benchmark
throttling and retry rates, and increase it only while useful throughput improves. A
preceding step can construct batches; `map_step` passes each batch to one leaf and
returns one ordered result per batch.

## Chains and Groups

`chain` passes each result as the first argument to the next signature. Reusing the
module above:

```python
pipeline = chain(
    step(build_items),
    map_step(calculate),
    step(summarize),
)
```

`group` sends the same input to every child and returns an ordered result list:

```python
from django_ray.workflows import group


def minimum(values: list[int]) -> int:
    return min(values)


def maximum(values: list[int]) -> int:
    return max(values)


def total(values: list[int]) -> int:
    return sum(values)


inspect_values = chain(
    step(build_items),
    group(
        step(minimum),
        step(maximum),
        step(total),
    ),
)
```

Groups can contain chains, maps, or other groups.

## Django-Aware and Native Steps

Workflow steps are Ray-native by default and skip Django initialization. This is the
fast path for API clients, transformations, and compute that do not use Django models:

```python
step(calculate)
```

Set `django=True` when a step needs Django's app registry, ORM, settings-dependent
components, or another Django facility:

```python
def load_account_name(account_id: int) -> str:
    from myapp.models import Account

    return Account.objects.values_list("name", flat=True).get(pk=account_id)


load_account = step(load_account_name, django=True)
```

Django initialization is guarded by the app registry, so a reused Ray worker does not
initialize Django again for every step.

Use `ray_options` or `Step.with_options()` for Ray scheduling controls:

```python
gpu_calculation = step(
    calculate,
    ray_options={"num_gpus": 1, "max_retries": 2},
)
two_cpu_calculation = step(calculate).with_options(num_cpus=2)
```

Use a named RuntimeEnv profile when a leaf needs different dependencies:

```python
numpy_calculation = step(calculate, runtime_env="numpy-2-3")
```

Leaves otherwise inherit the outer durable task's environment. See
[Runtime Environments](runtime-environments.md).

## Application Progress

Long-running leaves can report progress without writing to Django directly:

```python
from django_ray.workflows import report_progress


def normalize_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    normalized = []
    for index, row in enumerate(rows, start=1):
        normalized.append({key: value.strip() for key, value in row.items()})
        if index % 100 == 0:
            report_progress(
                index,
                len(rows),
                message="Normalizing rows",
                metrics={"last_row": index},
            )
    return normalized
```

`report_progress()` is a no-op that returns `False` during local or actor-free
workflow execution. In full-reporting Ray execution, `True` means that the validated
value was accepted into the leaf's local latest-value slot. It is not proof that
the coordinator received the value or that Django persisted it.

Each reporting leaf invocation retains one bounded canonical latest value and has
no progress-actor handle. Another valid call replaces that local value without
adding a Ray call. The successful final invocation returns its value and fixed
capture counters through separate Ray metadata; the coordinator settles the node
after Ray retries finish. Failed retry invocations do not contribute capture
counters to that successful final record. Reporting or diagnostic failure remains
observational and cannot replace the callable's result or exception.

Coordinator map counters remain acknowledgement-driven, including forced updates.
Time throttling applies to ordinary updates, and each admitted map retains at most
one outstanding replaceable call plus one terminal latest-value handoff. Map
registration, edges and terminal lifecycle events remain non-coalesced. Lifetime
admission is capped at 512 nodes and 2,048 edges and is never refunded after
settlement. With at most 512 admitted map producers and a 32 KiB event limit, the
aggregate bound is 1,024 pending replaceable calls and 32 MiB of canonical data.
These are logical pending-call bounds, not cumulative traffic or a physical Ray
mailbox-memory limit. See
[reporting costs and limits](performance.md#keep-database-traffic-at-the-outer-boundary).

Metrics are bounded operational metadata: use at most 32 scalar string, number,
boolean, or null values. Keys are capped at 64 UTF-8 bytes, strings at 256 UTF-8
bytes, and the normalized mapping at 4 KiB; sensitive or oversized values are
redacted or replaced before a value can enter the replacement slot or cross Ray.

## Graph and Progress Schema

Full reporting publishes terminal schema-v3 summaries and paginated detail. New runs
do not write live graph snapshots. Custom tracking UIs should use the authorized
summary and detail readers described below rather than expect changing graph data
in `progress_data`.

Historical schema-v2 snapshots have the following shape. This is a compatibility
example, not an output produced by current workers:

```json
{
  "schema_version": 2,
  "workflow_id": "django-ray:42",
  "run_identity": {
    "schema_version": 1,
    "run_id": "2eb22ff3-5fd2-43a0-834c-d920737b584c",
    "task_execution_pk": 42,
    "attempt_number": 2,
    "execution_generation": 5
  },
  "revision": 12,
  "state": "RUNNING",
  "progress_percent": 50.0,
  "graph": {
    "nodes": [
      {
        "node_id": "0.1.m0",
        "kind": "task",
        "label": "sync_resource",
        "callable_path": "myapp.workflows.sync_resource",
        "dependencies": ["0.0"],
        "state": "RUNNING",
        "progress": {"current": 50, "total": 100, "percent": 50.0},
        "runtime_env": {"mode": "inherit", "hash": "..."},
        "execution": {
          "ray_task_id": "...",
          "ray_job_id": "...",
          "ray_node_id": "...",
          "ray_worker_id": "..."
        }
      }
    ],
    "edges": [{"source": "0.0", "target": "0.1.m0"}]
  }
}
```

In historical snapshots, node IDs identify one workflow expansion and revisions are
monotonic only within one `run_identity.run_id`. Never combine snapshots from
different run IDs, attempts or execution generations. Current publication and
paginated readers retain the same exact-run ownership fence. The independent
task-monitor heartbeat remains separate from graph publication.

Full reporting normalizes one terminal collector snapshot into the bounded summary,
immutable topology pages and latest-state node detail. New runs do not write legacy
live snapshots. Historical schema-v1/v2 data remains readable through the bounded
compatibility reader; it is not converted into a new terminal graph.

The task Admin can project one coherent terminal schema-v3 publication into an accessible
execution graph. The section stays collapsed and performs no graph request until an
operator opens it. One successful response is cached for that page; a pre-terminal
`NOT_REPORTED` response or transport failure can be retried by closing and reopening the
section. The graph is limited to 100 nodes, 256 edges, 100 detail records, and a 128 KiB
response. It reads only the first bounded page of each collection and refuses cycles,
unknown endpoints, count or publication mismatches, cursors, truncation, and over-limit
runs without rendering a partial graph.

Graph nodes are semantic links in dependency order, while the connecting artwork is
decorative and never carries outcome color. Each card labels its structural path as
`Node ID`, presents execution state separately, and has one independent `Output` row. A
node without an opted-in projector says that no preview was requested even while its
execution state is pending or running. A submitted opted-in node reports preview
`PENDING` until it publishes a terminal availability, and a failed application node is
`UNAVAILABLE`. When a preview is available, that same row labels the bounded JSON value
as a preview so it cannot be mistaken for the node identifier, execution state, or
complete task result. Labels, states, bounded progress messages, map fan-out counts,
bounded failure text, and the output-preview envelope described below are the complete
display allowlist. Callable paths, arguments, internal raw results, RuntimeEnv data, Ray
identifiers, raw metrics and events, and workflow-plan payloads are never returned by the
graph endpoint. A failed run marks each failure origin and its incoming ancestor path
without using color alone. Node links are pinned to the same retained task attempt as
the graph, and the graph summary names that page-rendered attempt. If live polling
advances the task to a newer attempt, reload the page before opening its graph. The
bounded topology and detail JSON routes remain available as explicit diagnostic
fallbacks.

When a retry succeeds after one or more failed attempts, **Workflow execution** presents
one chronological attempt-graph stack: previous failures first and the current attempt
last. Every panel is independently collapsible. Archived panels are independently lazy
and pinned to their attempt across the graph, topology, and node-detail routes. Each
archived panel makes at most one request per page, including when the bounded response is
unavailable or rejected. The current graph appears exactly once. This keeps retry history
comparable without eagerly loading hidden graphs or mixing a prior run with the current
attempt.

That graph is a full-reporting detail surface. A terminal-only run instead shows its
terminal outcome and `OMITTED_BY_POLICY` status explicitly in the live and workflow
diagnostic panels. The Admin does not render or request an execution graph and does not
offer topology or node-detail links for that summary.

### Opt-in node output previews

An importable workflow leaf may explicitly project its successful result into one
small operator-facing JSON value:

```python
from typing import Any

from django_ray.workflows import step


def fulfill_order(order_id: str) -> dict[str, Any]: ...


def preview_fulfillment(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "order_id": result["order_id"],
        "item_count": len(result["items"]),
        "status": result["status"],
    }


fulfillment = step(fulfill_order).with_output_preview(preview_fulfillment)
```

The projector must be a module-level importable callable. In full-reporting Ray
execution it runs beside the leaf only after the application callable succeeds. Its
return value may contain only exact JSON scalars, lists, and string-keyed objects. The
preview profile permits at most four nested levels, 32 aggregate items, 16 list items,
15 object entries, 64 UTF-8 bytes per key, 256 UTF-8 bytes per string, 512 canonical
JSON bytes, and 2 KiB of decoded value budget. Integer and integer-valued numbers must
fit the interoperable JSON safe range, and floating-point values must be finite. Byte
strings, tuples, sets, custom objects, callables, coroutines, Ray object references,
and actor handles are unsupported. django-ray never calls `repr()` or traverses an
unprojected task result.

The projector is trusted synchronous application code in the leaf process, so its work
counts toward leaf runtime. Keep it cheap, deterministic, side-effect-free, and
read-only with respect to the result it receives.

Terminal formatting is removed before configured redaction and before the event crosses
Ray. Formatting-only changes do not mark an output `REDACTED` or a progress event
truncated; actual policy redaction and size loss still do. Historical readers normalize
the stored preview for display while evaluating the current redaction policy against the
authenticated stored value, so formatting cannot hide a newly sensitive value.
The graph keeps one **Output** row and labels an available bounded JSON value explicitly
as a preview, separate from the **Node ID** and execution state. Its fixed envelope
reports one of `NOT_REQUESTED`, `PENDING`,
`AVAILABLE`, `REDACTED`, `TOO_LARGE`, `UNSUPPORTED`, `FAILED`, `UNAVAILABLE`, or
`OMITTED_BY_POLICY`; only `AVAILABLE` and `REDACTED` carry a value. A projector import,
execution, validation, reporting, or logging `Exception` cannot replace the successful
workflow result. Process-control exceptions such as `KeyboardInterrupt` and `SystemExit`
are not swallowed at preparation, projection, import, or logging seams. Failed
application leaves never receive a successful preview value.

This field is diagnostic only. It is not the complete task result, a checkpoint,
retry input, selective-resume marker, idempotency receipt, or proof that an external
effect committed. No executor or lifecycle path reads it to decide recovery or replay.
Keep credentials, model artifacts, documents, large datasets, and effect receipts out
of previews even when they would fit the limit; redaction is defense in depth, not an
authorization or encryption boundary.

The projector and limits profile are part of the effective-plan fingerprint, while the
workflow's declared output remains only `result`. Events and durable detail are fenced
by task, attempt, execution generation, and run ID, so a stale attempt cannot replace a
current preview. Node-detail schema version 2 adds the preview envelope; stored version
1 detail remains readable and is shown as `UNAVAILABLE` without rewriting its bytes or
digest. Readers authenticate and validate stored schema-version-2 bytes before applying
the current `REDACT_PATTERNS`. If a newer policy matches any historical preview value,
both current- and archived-attempt readers return the existing `REDACTED` marker for
that preview only. They do not reveal the old value, rewrite its payload or digest, or
degrade the rest of the graph to `CORRUPT`. Terminal-only and disabled policies create
no node-detail graph and do not run the projector. Local execution also leaves
projection disabled so local workflow semantics stay identical to the callable result.

## Workflow DSL and Dry-Run Inspection (`django_ray.workflow.dsl`)

`django_ray.workflow.dsl` (also re-exported from `django_ray.workflows`) provides an
additive, side-effect-free DSL layered on top of `WorkflowSignature` for ergonomic
composition and dry-run plan inspection. `WorkflowSignature` itself also supports `|`
(`Chain`), `&` (`Group`), and `.explain(...)` directly:

```python
from django_ray.workflows import WorkflowExpr, branch, explain_workflow, parallel, pipe, step

pipeline = (
    WorkflowExpr(build_items).map(calculate, max_concurrency=16, max_items=10_000) | summarize
)

# Or compose WorkflowSignature objects directly with |, &, and .explain():
direct = step(build_items) | (step(branch_a) & step(branch_b))

# Inspect topology, limits, RuntimeEnv profiles, stability, and plan fingerprint
# without running callables or touching Ray or the database:
print(pipeline.explain())  # or direct.explain() / explain_workflow(calculation, format="dict")

# Materialize a standard WorkflowSignature or execute directly:
signature = pipeline.build()
result = pipeline.run(4, use_ray=False)
```

Key primitives in `django_ray.workflow.dsl` (re-exported from `django_ray.workflows`):

- **`explain_workflow(workflow, *, format="text" | "dict")`**: secret-free dry-run
  inspector accepting any `WorkflowSignature`, `WorkflowExpr`, or `WorkflowBuilder`.
  Reports topology tree, canonical dotted callable paths, map bounds, RuntimeEnv profile
  names, stability classification, retry safety, and effective-plan fingerprint without
  executing user code or connecting to Ray.
- **`WorkflowExpr`**: immutable expression wrapper supporting `|` (sequential `Chain`),
  `&` (parallel `Group`), `.map(...)`, `.with_fallback(fallback_fn, exceptions=..., pass_error=...)`,
  `.explain(...)`, `.build()`, and `.run(...)`. Also accepts Django `@task` objects.
- **`pipe(*stages)`**, **`parallel(*branches)`**, and **`branch(predicate, on_true, on_false)`**:
  functional combinators with eager validation of module-level callable identities.

!!! note "Workflow helper modules outside `INSTALLED_APPS`"

    Workflow step and reducer callables are resolved against allowed module prefixes
    (derived automatically from your user apps in `INSTALLED_APPS`). If a workflow helper
    lives in a non-app module such as `myproject.workflows`, add its prefix to
    `DJANGO_RAY["ALLOWED_CALLABLE_MODULES"]`; see
    [Settings Reference](reference/settings.md#allowed_callable_modules).

## Local Execution

Signatures run locally when Ray is not initialized (`use_ray=False`). Inside an active
Ray Core worker or a Ray Job driver, omitting `use_ray` (`use_ray=None`) automatically
connects to Ray before submitting workflow leaves. Both synchronous and `async def`
workflow steps are supported and awaited automatically:

```python
result = calculation.run(4, use_ray=False)
assert result["items"] == 4
```

Set `use_ray=True` to fail instead of falling back when Ray is unavailable.

## Workflow Progress Policy

Ray workflow progress defaults to the configured
`WORKFLOW_PROGRESS_REPORTING_POLICY="full"`. Use terminal-only reporting when a
workflow needs one durable completion summary without live per-node telemetry:

```python
result = calculation.with_progress_reporting("terminal_only").run(4, use_ray=True)
```

Terminal-only reporting creates no workflow progress actor, sends no node or
application-progress RPCs, and writes no `RayTaskExecution.progress_data`. Calls to
`report_progress()` return `False`, and the workflow submits the same Ray work. The
accepted outer-task success or failure transition makes exactly one best-effort
schema-v3 summary publication after result preparation has succeeded or the durable
application error is known. It records the pinned strategy and plan fingerprint,
declared plan counts, terminal outcome, and bounded timestamps. Discovered, retained,
and node-state counts remain zero because no node execution evidence was collected.
Detail is `OMITTED_BY_POLICY`; there is no topology or node-detail revision, manifest,
page, or row.

Terminal-only publication is observational. Summary construction, validation, or
database attachment failure cannot replace the workflow result or application error.
A stale lifecycle fence accepts neither the terminal task transition nor its summary.
The authorized summary API and Admin show the terminal record explicitly, while
topology pages return empty omitted-by-policy responses and the Admin execution graph
stays unavailable.

Use disabled reporting when no workflow-progress summary is needed:

```python
result = calculation.with_progress_reporting("disabled").run(4, use_ray=True)
```

Disabled mode has the same zero-actor, zero-progress-RPC, and zero-legacy-write
behavior, but does not attempt the terminal schema-v3 summary. Both actor-free modes
preserve the durable outer task's state, result/error, retry, cancellation, recovery,
and monitor heartbeat behavior.

The bounded task summary exposes the effective policy. Authorized bounded workflow
progress readers return `availability="DISABLED"` with no fabricated summary or graph
for the current disabled run. The plan selection is the current-attempt signal, so an
active full or terminal-only run without schema v3 remains `NOT_REPORTED`, while a
terminal full or terminal-only run without its expected schema-v3 publication is
`MISSING`. Historical attempts without an archived schema-v3 summary remain
`NOT_REPORTED`. Local execution has no progress actor and is recorded as disabled
regardless of the configured Ray reporting default.

`"full"`, `"terminal_only"`, and `"disabled"` are executable policies. Sampled
and live reporting remain later work. `WORKFLOW_PROGRESS_FLUSH_SECONDS` controls
coordinator snapshot-read cadence; it does not enable live database publication.

Full reporting admits at most 512 nodes and 2,048 edges over the workflow lifetime.
Completed nodes do not return admission capacity. Exceeding either limit preserves
the application outcome and attempts a `LIMIT_EXCEEDED` summary without a partial
graph. Topology is capped at 2 MiB, detail at 1 MiB and their combination at 4 MiB,
for both encoded and decoded evidence. Events are canonical identity-bound JSON:
payloads are capped at 16 KiB, complete envelopes at 32 KiB and edge batches at 32
edges. Descriptive metadata is redacted before transport.

A reporting leaf retains one local latest-value slot and returns final metadata;
it receives no collector handle and submits no application-progress actor calls.
Failed retry invocations do not contribute successful-final-invocation capture
counters. Bounded map children have reporting suppressed and are represented by
their map node. Coordinator map producers retain one outstanding call and one
bounded final handoff. Lifetime admission limits their aggregate outstanding
replaceable calls to at most 1,024 and their canonical offered bytes to 32 MiB.
These are logical outstanding bounds, not cumulative traffic or physical Ray
mailbox, network-buffer, serialization-copy or application-memory limits.

Structural and lifecycle evidence is not coalesced. Invalid, rejected or incomplete
evidence cannot be advertised as a complete graph. Publication is observational:
its failure never authorizes replaying application work. Large-scale preparation,
sampled reporting and live visualization have separate qualification requirements.

## Durability Semantics

The outer Django task is the durability and retry boundary:

- Internal steps do not create individual Django tasks.
- Full reporting collects bounded coordinator events and final leaf outcomes, then
  makes one best-effort terminal publication. It revalidates the pinned plan and
  exact run fence before atomically promoting topology, detail and the bounded
  summary. New runs leave legacy `progress_data` empty.
- The public summary is capped at 16 KiB. Separate nullable run diagnostics retain
  fixed actor-cost, map-producer and successful-final-leaf capture counters in at most
  16 KiB of canonical ASCII JSON. They share the exact detail revision and run cleanup
  lifetime; they contain no progress values, graph or producer identities. They do
  not measure physical network traffic or Ray mailbox memory. Older runs lack these
  counters, which means unavailable evidence rather than zero cost.
- Terminal-only execution publishes one bounded summary without an actor or detail
  storage. Disabled execution publishes neither. Both preserve the outer task's
  result, exception, cancellation and retry behavior.
- Missing outcomes, preparation failure or stale ownership cannot produce a complete
  graph. The coordinator attempts an honest unavailable or limit-exceeded terminal
  summary where its ownership fence still permits publication. A lost fence or
  database failure can leave publication missing; neither changes application success.
- Under retained-byte pressure, discard replaceable display progress before
  rejecting structural or lifecycle evidence. Preserve map counts, topology,
  task states and failure detail. Fixed replaceable counters distinguish
  display eviction and dropped updates from invalid ingress.
- A workflow invocation atomically claims `workflow_run_id`. Retry, cancellation,
  timeout, LOST recovery, and a newer invocation prevent its old coordinator from
  writing again; rejected reporters drain later leaf events without persisting them.
- Before the first leaf submission, the workflow stores a bounded, secret-free
  effective-plan manifest, fingerprint, and strategy selection independently from
  progress. A retry must reproduce the pinned fingerprint and have retry-safe
  RuntimeEnv bindings, or it fails closed before submitting changed work.
- Progress includes node paths, callable labels, node states, completion counts,
  dependency edges, percent complete, explicit leaf progress, Ray execution IDs,
  runtime environment identity, and recent events.
- A leaf failure fails the outer task.
- Retrying the outer task reruns the workflow from its entry node, including previously
  completed leaves. Workflow progress, successful nodes, and output previews are
  diagnostic evidence, not checkpoints, reusable results, selective-resume records, or
  authorization to skip an external side effect. Normalized node detail does not retain
  leaf return values.
- `TaskAttempt` archives terminal task diagnostics and a bounded workflow summary;
  graph topology and node detail remain in the separately retained run storage. If a run has
  already published a canonical terminal schema-v3 summary, the same bounded value is
  archived with its attempt before retry cleanup. Otherwise, lifecycle reconciliation
  derives a terminal envelope from the last accepted running summary under the row
  lock. The outer outcome and expiry are authoritative. Success marks every discovered
  node complete; interrupted outcomes retain the last accepted counters. Invalid
  summaries and legacy complete snapshots are not copied. This keeps retry history
  bounded;
  `progress_data`, the current summary, and `workflow_run_id` otherwise describe only
  the current attempt or its latest terminal invocation.
- Cancellation of a Ray Core outer task recursively cancels its child tasks through
  Ray's normal cancellation behavior.
- The final workflow result must satisfy the same result-serialization rules as any
  django-ray task.

ADR-0004 accepts the replacement storage contract: a dedicated always-bounded
task-row summary points to immutable topology manifests/pages and normalized
latest-state node-detail rows. Changed detail rows are batch-upserted before the
run-identity-fenced summary pointer advances; each accepted detail-changing publication expires
prior cursors, while static topology is not duplicated across repeated publications or
state transitions within one run and topology version.
Authorized readers use revision-bound pagination. The ADR defines exact V1 limits,
availability states, legacy v1/v2 reads, retention, and cleanup. Its first delivery now
implements the nullable current/per-attempt summary fields, strict schema-v3 codec,
monotonic exact-run writer primitive, bounded rolling reader, and lifecycle archival.
Its second delivery adds the run-scoped topology manifests/pages, normalized
latest-state rows, bounded staging and integrity verification, sparse atomic
publication, terminal expiry, and retention/orphan cleanup. Public detail services are
implemented. The runtime publishes admitted terminal detail by default and retains
bounded legacy readers for older snapshots.
The small terminal adapter admits an exact primitive snapshot before normalization:
at most 4 MiB of canonical UTF-8 JSON, 131,072 values including keys, and depth 16.
Its existing 512-node and 2,048-edge profile bounds materialized identity state.
It uses the canonical in-memory topology/detail preparation path without acquiring
a SQLite spill workspace. Oversized or invalid snapshots are refused without a
durable candidate. These are preparation bounds, not a claim about Ray mailbox or
deserialization memory. This small terminal path does not enable live visualization
or admit workloads near the larger storage-protocol ceilings.
ADR-0005's general composite preparation path
(`prepare_workflow_progress_initial_publication()`,
`PreparedWorkflowProgressCompositeTopology`,
`PreparedWorkflowProgressInitialPublication`,
`stage_workflow_progress_initial_publication()`, and capability-verified
`persist_workflow_progress_publication(..., prepared_initial_publication=...)`) externalizes exact node/edge identity,
duplicate, reference, selection, and initial node-detail state into one private
bounded SQLite workspace without materializing unbounded Python `observed_node_ids`
(legacy `prepare_workflow_progress_topology()` caps detached `observed_node_ids` at
25,000 nodes). `SpillCapacityController` in
`django_ray.workflow.progress.spill_capacity` enforces node-local aggregate byte
reservations, workspace and per-owner quotas, filesystem free-space headroom checks,
and PID-reuse-safe janitor cleanup of proven-stale workspaces and quarantines.
This standalone controller requires a finite positive lock timeout
and finite nonnegative stale-owner grace; zero grace remains valid. NaN, either
infinity, and duration integers too large to convert to a float raise
`WorkflowProgressSpillCapacityConfigurationError` before root or lock access.
These validation rules do not activate the controller in executor admission.
Large-scale (25k/100k/250k-node) native Linux scale benchmarking remains separate
qualification work and does not block the admitted terminal path described above. See
[ADR-0004: Bounded Workflow Progress Storage](https://github.com/dariuszpanas/django-ray/blob/main/adrs/adr-0004-bounded-workflow-progress.md)
and
[ADR-0005: Bounded Workflow Progress Preparation](https://github.com/dariuszpanas/django-ray/blob/main/adrs/adr-0005-bounded-workflow-preparation.md).

Ray Core tasks already run inside an initialized Ray worker. Ray Job drivers
initialize their cluster connection lazily when a workflow first requests Ray, and
use the same durable context and progress graph protocol.

Execution strategies preserve this outer durability boundary through the whole-plan
strategy seam in `django_ray.workflow.strategy`
(`signature.with_execution_strategy(...)`, `signature.inspect_strategy(...)`,
`build_fixed_actor_graph_plan()`, and the experimental default-off
`CompiledGraphExecutionStrategy`). Compiled Graph remains an execution strategy for a
validated static actor region, not a Django task type or a flag that makes
data-dependent `map_step` expansion static. See
[Workflow Plans and Execution Strategies](workflow-plans.md).

Apply database migrations before starting upgraded workers. Migration
`0012_workflow_progress_summary` adds nullable summary fields, and migration
`0013_workflow_progress_detail_storage` adds package-owned topology and detail
tables. Neither migration rewrites existing `progress_data`; upgraded readers retain
the 64 MiB schema-v1/v2 compatibility cap. The
old pilot setting is removed: delete it before startup. Migration 0027 adds nullable
run diagnostics without backfilling historical measurements. Drain older workers
under the coordinated upgrade procedure so their live writer does not overlap the
new terminal path. Validate defaults, archived graphs and reporting policies against
the selected source before rollout.

Historical rows may have `workflow_run_id = NULL` and a nullable plan identity. A
current, fully identified workflow invocation claims a UUID and pins its plan;
upgrading does not fabricate identities for old rows. Prepared actors or graphs in
later strategies must drain when that fingerprint changes. Use the supported durable
task entrypoints to supply the strict execution request and attempt fence. A custom
`durable_task_execution()` context alone does not authorize nested Ray execution:
unbound durable contexts are rejected before creating workflow remotes.

The drain statement governs any strategy that retains prepared actor state.
`django_ray.workflow.strategy` provides per-run fixed-actor preparation, drain, and
cleanup hooks alongside fingerprint comparison and stale-owner helpers, while
cross-run resident graph ownership and operational graph caching remain deferred.

An identified context whose attempt or execution generation is stale is different: its
plan claim fails closed before local application code, progress actors, or Ray leaves
can run.

Use pure or idempotent steps when retries can repeat external side effects. An external
operation should receive a stable application idempotency key and return a durable
receipt; a database-only record cannot atomically cover a remote side effect. Split a
side-effecting stage into a separate Django task when it needs an independent durable
retry, result, cancellation, or audit boundary.

Durable selective stage resume remains a planned extension. It requires verified
intermediate outputs and side-effect receipts bound to the plan, inputs, code,
RuntimeEnv, and retry identity. `django_ray.workflow.checkpoints`
(`WorkflowCheckpointResumePlanner`,
[ADR-0007](https://github.com/dariuszpanas/django-ray/blob/main/adrs/adr-0007-durable-step-checkpoints.md))
implements the Ray-free fail-closed checkpoint envelope, side-effect classification,
and transitive dependency-cone invalidation state machine ahead of runtime storage
integration. Progress and node-output previews remain
observational rather than recovery logs: after a cluster loss, the outer task retry
remains the recovery boundary. Never infer that an external effect is safe to skip or
repeat solely from the node color or terminal state.

## Test Project Examples

The bundled test project exposes several workflow experiments in its Swagger UI:

```text
POST /api/cluster/workflow-benchmark
GET  /api/cluster/workflow-benchmark/{task_id}

POST /api/cluster/complex-workflow
POST /api/cluster/complex-workflow?failure_branch=slow&failure_item=0
POST /api/cluster/complex-workflow?reporting_policy=terminal_only
GET  /api/cluster/complex-workflow/{task_id}

POST /api/cluster/workflow-showcase
POST /api/cluster/workflow-showcase?item_count=1&work_seconds=0.01
GET  /api/cluster/workflow-showcase/{task_id}

POST /api/cluster/workflow-recovery-showcase
POST /api/cluster/workflow-recovery-showcase?item_count=1&work_seconds=0.01
GET  /api/cluster/workflow-recovery-showcase/{task_id}

GET  /api/cluster/workflows/{task_id}
GET  /api/cluster/workflows/{task_id}/topology/nodes
GET  /api/cluster/workflows/{task_id}/topology/edges
GET  /api/cluster/workflows/{task_id}/nodes
GET  /api/cluster/workflows/{task_id}/node-detail?node_id={node_id}
```

The pre-0.4.0 live-node test route at
`/api/cluster/workflows/{task_id}/nodes/{node_id}` is removed. Use the durable indexed
`node-detail` route after the same callable authorization as every other workflow read.
Applications that need live Ray state or logs can build a separately authorized surface
around the package `get_workflow_node_snapshot()` helper; the testproject does not imply
a tenant or task-owner policy for that data.

The complex example runs this nested shape:

```text
chain(
    build_config,
    group(
        chain(build_fast_items, map(fast_leaf), summarize_fast),
        chain(build_slow_items, map(slow_leaf), summarize_slow),
    ),
    summarize_workflow,
)
```

Every workflow poller above exposes only a bounded aggregate progress-summary envelope.
A published schema-v3 summary is preferred. Supported older stored progress may
contribute sanitized aggregate counts, but the poller never returns its complete
schema-v2 graph. Its exact database projection
excludes task input, RuntimeEnv snapshots, workflow plans, completion envelopes, and
other unrelated payloads. Current inline result and error diagnostics are each guarded
at 16,384 bytes before transfer, external result storage is never loaded, and the
complete response is at most 65,536 bytes. The fixed result omission
vocabulary is `external_result_not_loaded`, `stored_result_exceeds_poll_limit`,
`malformed_inline_result`, and `encoded_response_limit`; the error vocabulary is
`stored_error_exceeds_poll_limit` and `encoded_response_limit`. A `null` reason means
the corresponding value is available. Included values still pass through the normal
presentation-redaction policy.

The bundled testproject uses the package default terminal path, so an admitted
terminal run becomes available through the bounded summary, topology-node,
topology-edge, and node-detail routes above. The guarded local KubeRay gate exercises
those routes against the real producer path and requires non-empty, mutually consistent
topology and detail.
It runs both the small successful shape and a deterministic slow-branch failure,
requires the failed task to remain on its first attempt, and verifies the authenticated
Admin graph against the same bounded publication. Open either terminal
`RayTaskExecution` in the Admin and expand **Workflow execution**, then
**Execution graph**, to inspect the dependency order. The failed fixture identifies
the originating map node and its incoming ancestor path while retaining successful
sibling context.

### Order-fulfillment showcase

The showcase endpoint is the richer visual example. It builds one order, validates
each item, joins customer and inventory context, splits reservation from commercial
analysis, joins the decision, and fans out to primary, audit, and notification sinks
before finalization. The default three-item invocation retains 25 runtime nodes and
36 edges while still using one outer `RayTaskExecution`:

```text
POST /api/cluster/workflow-showcase?item_count=3&work_seconds=0.05
GET  /api/cluster/workflow-showcase/{task_id}
```

Open that execution in the Admin to inspect the graph as longest-path layers. Every
card links to the bounded indexed node-detail reader for the same displayed attempt.
The validation map exposes exactly `item_id` and `valid`; the reservation map exposes
exactly `item_id` and `reserved_units`, while retaining `max_retries=0`. Customer-history
node `0.1.g1.0.g1` deliberately uses a failing projector so the real run proves a
successful application node remains successful while its **Output** row says the
preview failed. Other configured leaves label their bounded business summaries as
previews. The endpoint always selects full reporting; it deliberately has no
reporting-policy knob. Use the existing complex-workflow fixture when comparing full,
terminal-only, and disabled policy behavior.

The graph renderer is package-owned and extends stock Django Admin with scoped
fallback styles; Unfold remains an optional testproject-only shell rather than a
renderer dependency.

The guarded local KubeRay gate uses the smaller deterministic success:

```text
POST /api/cluster/workflow-showcase?item_count=1&work_seconds=0.01
```

That run must publish exactly 21 runtime nodes, 28 dependency edges, 12 derived
longest-path layers, 21 usable detail targets, and one durable attempt. The gate checks
the exact two map-leaf preview values and the deliberate projector-failure status rather
than accepting arbitrary serialized results. The matching failure fixture is:

```text
POST /api/cluster/workflow-showcase?item_count=1&work_seconds=0.01&failure_stage=reserve_inventory&failure_item=0
```

It fails only reservation leaf `0.5.m0`. The fulfillment decision, three sinks, and
finalizer remain pending. Commercial analysis joins reservation preparation first, so
its price, risk, recommendation, and join nodes are structurally guaranteed to have
succeeded before the selected reservation fails. This makes the Admin failure path
useful without fabricating independent durable retries for Ray-native leaves. The gate
also requires the failed reservation's preview to be `UNAVAILABLE`, while the validation
preview and successful customer-history task retain their exact safe and diagnostic-only
statuses.

To keep that successful visual workload moving slowly through a local dashboard, name
its opt-in Locust class explicitly:

```bash
export DJANGO_API_TOKEN="<local testproject token>"
uv run locust -f locustfile.py --host=http://localhost:30080 \
  --headless -u 1 -r 1 -t 5m --stop-timeout 150 WorkflowShowcaseUser
```

`WorkflowShowcaseUser` is excluded from default class discovery, fixes the population
at one user, requires each three-item success and complete 25-node/36-edge publication
before submitting the next, and never injects the expected failure fixture. The
150-second graceful-stop window covers bounded enqueue, terminal polling, final detail
validation, and scheduling margin for the scenario active at the five-minute cutoff.

### Three-attempt recovery showcase

The recovery endpoint demonstrates the outer-task retry boundary with one task ID and
one fixed, server-owned failure sequence:

```text
POST /api/cluster/workflow-recovery-showcase?item_count=1&work_seconds=0.01
GET  /api/cluster/workflow-recovery-showcase/{task_id}
```

The bundled testproject allows three durable attempts. Attempt 1 fails at
`build_order_batch`, before the branches can run. Attempt 2 starts again at
`build_order_batch`, reruns its upstream work, and fails at `join_order_inputs`.
Attempt 3 starts from the entry again and completes the full workflow. The polling
response exposes the ordered `FAILED`, `FAILED`, `SUCCEEDED` attempt history and the
bounded successful outer result, whose `recovery` field identifies attempt 3. It reads
at most four ordered attempt rows and guards each archived attempt error at 4,096 bytes;
`stored_error_exceeds_attempt_limit` and `encoded_response_limit` distinguish omitted
errors. Current result and error values keep the common 16,384-byte diagnostic guard,
and the complete recovery response remains under 65,536 bytes. Callers cannot choose
the failure stage through the API, so the example remains deterministic.

The endpoint binds this task to the testproject's `recovery-showcase` task backend
and returns `runtime_env_profile="recovery-showcase"` while polling. Local and
Compose runs content-hash the sample's source import roots. Kubernetes builds a
deterministic archive containing those sources plus the locked Django task runtime;
the Ray Client task manager uploads it as a content-addressed GCS package before
submission, so the upstream generic Ray image needs no django-ray installation.
A missing or invalid backend/profile/archive, or a profile without an immutable
retry identity, is a configuration error and returns 503; the endpoint never falls
back to the default `project` profile. This matters because `project` contains
mutable package constraints and an opaque shared archive URI. Those are valid for a
first dynamic execution but cannot prove that a later durable attempt sees identical
bytes.

Inspect each retained attempt through the bounded readers by adding
`?attempt_number=1`, `?attempt_number=2`, or `?attempt_number=3`, for example:

```text
GET /api/cluster/workflows/{task_id}?attempt_number=1
GET /api/cluster/workflows/{task_id}/nodes?attempt_number=2
```

The Admin attempt history links to each immutable attempt detail. Every archived
full-reporting attempt exposes an **Open graph for attempt #N** link pinned to that
run, so operators do not need to construct the query string themselves. A graph
identifier such as `0.3.g1.1` is the stable node path for that expansion, not a status
or task result.
The card's `Output` line reports availability only: pending and running work remains
pending, failed output is unavailable, and a succeeded value is not retained. Node
detail likewise reports execution state and bounded diagnostics rather than leaf return
values. Read the recovery endpoint's outer `result` for the durable workflow output.

This fixture deliberately uses pure, side-effect-free steps. It proves replay and
attempt fencing, not checkpointed continuation: no successful node from attempt 1 or 2
is reused by attempt 3. Applications that call external systems must make replayed
steps idempotent or implement their own durable effect/checkpoint protocol. Selective
workflow resume remains future work.

Omitting `reporting_policy` preserves the existing full-reporting fixture. Set
`reporting_policy=terminal_only` to exercise the actor-free summary path with a small
success:

```text
POST /api/cluster/complex-workflow?fast_items=2&slow_items=1&fast_seconds=0.01&slow_seconds=0.02&reporting_policy=terminal_only
```

Add `failure_branch=slow&failure_item=0` for the deterministic terminal-only failure.
Poll the returned task ID through `GET /api/cluster/workflows/{task_id}`. The response
should report the terminal outcome, pinned strategy, declared plan counts, zero
discovered nodes, and `detail.availability="OMITTED_BY_POLICY"`. Topology and
node-detail routes return empty omitted-by-policy responses, and the Admin shows no
execution graph for either fixture.

## Bounded Transport, Paged Inputs, and Concurrency Helpers

Package-owned workflow submodules provide strategy-neutral primitives for large
fan-out maps, paginated external inventories, cross-run coordination, and step
checkpoint planning:

- **List-preserving map result transport (`django_ray.workflow.map_transport`)**:
  `BoundedMapListTransportConfig`, `BoundedMapListAggregator`, and
  `DownstreamMapListHandoff` chunk contiguous leaf completions, bound out-of-order
  buffers, and compact batches of up to `branching_factor` handles into balanced
  reference trees. The default `InMemoryChunkObjectStore` joins immutable trees
  without copying payloads during compaction, including with
  `max_coordinator_live_refs=2`. Duplicate detection uses the completed prefix and
  bounded out-of-order buffer, rather than retaining every completed index.
  `finalize_downstream_handoff()` transfers ownership of its single root to the
  downstream caller; that caller must eventually call `store.release(root)`.
  Aborting the original aggregator cannot release a transferred root. Stored
  trees are balanced binary ropes; `branching_factor` controls the maximum
  compaction batch size. A leaf chunk has `tree_level=0`, and a handoff's
  `tree_depth` records the actual balanced tree height.
- **Backpressure-bounded paged map inputs (`django_ray.workflow.paged_input`)**:
  `PagedMapInputConfig`, `BoundedPagedMapInputStream`, and `PagedSourceProtocol`
  pull paginated external sources (such as Kubernetes `continue` cursors or keyset
  queries) under producer-ahead page, item, and byte caps with deterministic 0-based
  item indexing, snapshot-drift (`PagedSnapshotDriftError`) and expired-cursor
  (`PagedCursorExpiredError`) guards, bounded `Retry-After` backoff, and guaranteed
  source cleanup. A source must honor the requested `page_size`; an overfull page
  aborts the stream and clears its buffered and in-flight accounting. Throttling
  sleeps by default, with each delay capped at 60 seconds and retries limited by
  `max_throttle_retries`. Callers may inject `sleep_fn` for a custom scheduler or
  deterministic tests. These opt-in helpers do not replace executor admission or
  bound memory already allocated by a source while fetching or decoding a page.
- **Cross-run concurrency and service budgets (`django_ray.workflow.concurrency`)**:
  `ConcurrencyScopeSpec` and `WorkflowConcurrencyCoordinator` coordinate overlapping
  runs on a logical `scope_key` (`ALLOW`, `QUEUE`, `REJECT`, `COALESCE_LATEST`) using
  monotonic fencing tokens, priority/FIFO queuing, and TTL lease reclamation.
  Repeating an exact `RunOwnerIdentity` request returns its existing active lease
  or queued position without changing its queue age or superseding itself. Identity
  equality includes priority, attempt, and generation. A zero `max_queued_runs`
  rejects waiting runs under every policy, including `COALESCE_LATEST`, while a
  free active slot can still admit a run. These opt-in, in-process helpers are not
  connected to executor admission and do not provide distributed coordination.
  `ExternalServiceBudgetSpec` and `SharedServiceBudgetController` enforce shared
  concurrency and token-bucket rate budgets with per-run anti-starvation caps and
  `Retry-After` cooldowns. Lease TTL and token rate configuration must be finite,
  positive numbers: NaN, either infinity, and integers too large to convert to a
  float raise the field-specific `WorkflowConcurrencyConfigurationError` before
  registration changes any existing scope, grant, or queue state. Infinity is not
  an unlimited-TTL or unlimited-rate sentinel.
- **Fail-closed step checkpoint planning (`django_ray.workflow.checkpoints`)**:
  `CheckpointableNodeSpec`, `DurableStepCheckpointEnvelope`, and
  `WorkflowCheckpointResumePlanner` validate pinned plan fingerprints, strict
  prior-attempt/generation fences, side-effect dispositions, and transitive
  dependency-cone invalidation without importing Ray.

The map store's `merge_chunks(children)` retains independently readable child
handles. Aggregation instead requires `compact_chunks(children)`, which atomically
replaces the child roots with a parent while retaining their descendant payloads.
If compaction raises, its child handles must remain valid and no parent may be
published. A store adapter must implement this consuming operation; replacing a
subclass's storage or non-consuming merge requires updating its consuming operation
as well. There is no materializing fallback for adapters that lack it. The handle
cap counts valid outward roots owned by the aggregator, including compaction's
result. Store-owned descendant nodes are reclaimed when their last root owner is
released. Non-consuming aliases remain independent owners.
Root publication copies the outward-handle mapping, bounded by the aggregator's
handle cap when it exclusively owns its store. Shared stores and direct
non-consuming callers can retain additional roots and do not receive that
constant bound on publication work.

The in-memory store retains only the most recent 128 `released_handle_ids`;
`released_handle_count` records the full scalar total of roots actually released
or consumed. Releases of already-consumed handles are idempotent. On a callback or
store failure, aggregation aborts and attempts cleanup of its remaining resources.
Failed releases remain visible through `current_live_refs` and
`pending_leaf_releases`; explicit `abort()` can retry cleanup once the underlying
failure is resolved. Leaf-release callbacks should therefore be idempotent. A
cleanup failure does not replace the original operation error or count as a
successful release.

These helpers are opt-in building blocks; the shipped workflow executor does not
call them. Byte budgets use the caller's supplied `byte_size` or the helper's JSON
estimate, not a process-memory measurement. The default store retains output
payloads in this process, and terminal list materialization still allocates the
complete ordered output. A remote adapter owns its descendant storage and resource
admission. The helper does not establish a complete executor memory bound or finish
bounded initial workflow preparation.

## API Reference

| API | Behavior |
|---|---|
| `step(callable, *args, django=False, ray_options=None, runtime_env=None, **kwargs)` | Bind an importable callable as one workflow step |
| `step(...).with_output_preview(projector)` | Opt into one bounded, redacted diagnostic projection of a successful full-reporting Ray leaf result |
| `chain(*signatures)` | Run signatures sequentially |
| `group(*signatures)` | Fan out the same input and gather ordered results |
| `map_step(callable_or_signature, ...)` | Fan out over the preceding iterable; callable keyword arguments remain leaf arguments |
| `map_signature.with_limits(max_concurrency=None, max_items=None, cancel_timeout_seconds=1.0)` | Add bounded admission, expansion, and failure-cleanup controls |
| `bounded_map.with_result_buffer(max_serialized_bytes=..., actor_options=...)` | Opt into a resource-accounted Ray actor that forwards one ordered payload reference without coordinator decoding |
| `bounded_map.reduce(reducer, *, initial=..., max_serialized_bytes=..., actor_options=...)` | Fold bounded map outputs in strict input order inside one resource-accounted Ray actor |
| `report_progress(current, total, message=None, metrics=None)` | Report progress from a running leaf |
| `signature.run(*args, use_ray=None, **kwargs)` | Execute with Ray when initialized, otherwise locally |
| `signature.with_progress_reporting(policy).run(...)` | Execute one invocation with explicit `"full"`, `"terminal_only"`, or `"disabled"` progress reporting without reserving an application keyword |
| `signature.with_execution_strategy(policy, *, regions=(), pool_specs=None, ...).run(...)` | Execute one invocation under an explicit whole-plan strategy policy (`"auto"`, `"local"`, `"dynamic_tasks"`, `"static_actors"`, or experimental default-off `"compiled_graph"`) |
| `signature.inspect_strategy(*args, use_ray=None, requested_policy=None, ...)` | Validate whole-plan strategy selection and return bounded observability metadata without executing |
| `explain_workflow(workflow, *, format="text" \| "dict")` | Secret-free dry-run inspection of topology, limits, RuntimeEnv profiles, and plan fingerprint (`django_ray.workflow.dsl`) |
| `WorkflowExpr(target)` / `pipe(...)` / `parallel(...)` / `branch(...)` | Immutable composable DSL combinators (`\|`, `&`, `.map()`, `.with_fallback()`, `.explain()`, `.build()`, `.run()`) in `django_ray.workflow.dsl` |
