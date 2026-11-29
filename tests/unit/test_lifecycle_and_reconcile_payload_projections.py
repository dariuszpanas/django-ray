"""SQL projection and signal parity tests for deferred maintenance/lifecycle payloads (#718)."""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from io import StringIO
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from django.db import connection
from django.tasks.signals import task_finished, task_started
from django.test.utils import CaptureQueriesContext

from django_ray.backends import RayTaskResult
from django_ray.execution_protocol import ExecutionProtocolRange
from django_ray.lifecycle import (
    cancel_task,
    expire_queued_tasks,
    record_failure,
    record_lost,
    start_task,
    succeed_task,
)
from django_ray.management.commands.django_ray_worker import Command
from django_ray.models import RayTaskExecution, TaskAttempt, TaskState
from django_ray.runner.base import SubmissionHandle
from django_ray.runner.cancellation import (
    CancellationOutcome,
    CancellationOutcomeStatus,
    PreparedRemoteCancellation,
)
from django_ray.runner.ray_core import RayCoreCompletion, RayCoreHandle
from django_ray.runtime.runtime_env import normalize_runtime_env
from django_ray.worker import (
    CLAIM_DEFERRED_FIELDS,
    DEFERRED_MAINTENANCE_SCAN_FIELDS,
    get_task_deferred,
    prefetch_tasks_deferred,
)
from django_ray.worker.reconciler import _prefetch_active_reconciliation_page

PROTOCOLS = ExecutionProtocolRange(1, 2)
_LARGE_BLOB = "x" * 16_384


_CORE_HEAVY_PAYLOAD_FIELDS = frozenset(
    {
        "args_json",
        "kwargs_json",
        "runtime_env_json",
        "workflow_plan_json",
        "workflow_plan_selection",
        "progress_data",
    }
)


def _execution_select_columns(queries: CaptureQueriesContext) -> list[set[str]]:
    table = RayTaskExecution._meta.db_table
    pattern = re.compile(rf'"{re.escape(table)}"\."([a-z0-9_]+)"')
    results: list[set[str]] = []
    for entry in queries.captured_queries:
        sql = entry["sql"]
        upper = sql.lstrip().upper()
        if not upper.startswith("SELECT"):
            continue
        if f'FROM "{table}"' not in sql:
            continue
        select_clause = sql.split("FROM", 1)[0]
        results.append(set(pattern.findall(select_clause)))
    return results


def _seed_heavy_task(
    task_id: str,
    *,
    state: str = TaskState.RUNNING,
    worker_id: str | None = "proj-worker",
    ray_job_id: str | None = None,
    queue_deadline_at: datetime | None = None,
) -> RayTaskExecution:
    now = datetime.now(UTC)
    normalized_env = normalize_runtime_env({"env_vars": {"MARKER": "keep"}})
    return RayTaskExecution.objects.create(
        task_id=task_id,
        callable_path="testproject.tasks.add_numbers",
        queue_name="default",
        state=state,
        attempt_number=1,
        execution_generation=1 if state != TaskState.QUEUED else 0,
        claimed_by_worker=worker_id if state != TaskState.QUEUED else None,
        ray_job_id=ray_job_id,
        started_at=now - timedelta(seconds=5) if state != TaskState.QUEUED else None,
        last_heartbeat_at=now - timedelta(seconds=5) if state != TaskState.QUEUED else None,
        queue_deadline_at=queue_deadline_at,
        args_json=json.dumps([10, 20, _LARGE_BLOB]),
        kwargs_json=json.dumps({"label": _LARGE_BLOB}),
        runtime_env_json=normalized_env.serialized,
        runtime_env_hash=normalized_env.digest,
        workflow_plan_json=json.dumps({"blob": _LARGE_BLOB}),
        workflow_plan_selection=json.dumps({"blob": _LARGE_BLOB}),
        progress_data=json.dumps({"blob": _LARGE_BLOB}),
        result_data=json.dumps({"old": _LARGE_BLOB}),
        completion_data=None,
        error_message=_LARGE_BLOB,
        error_traceback=_LARGE_BLOB,
        cancellation_error=_LARGE_BLOB,
    )


@pytest.mark.django_db
def test_active_reconciliation_batches_page_in_one_deferred_query_and_retires_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = Command(stdout=StringIO())
    command.worker_id = "active-batch-worker"
    tasks = [
        _seed_heavy_task(
            f"active-batch-{index}",
            worker_id=command.worker_id,
            ray_job_id=f"raysubmit_active_batch_{index}",
        )
        for index in range(35)
    ]
    missing_pk = int(tasks[-1].pk) + 9999
    command.active_tasks = {task.pk: str(task.ray_job_id) for task in tasks}
    command.active_tasks[missing_pk] = "raysubmit_deleted_row"
    command.active_task_identities = {task.pk: (1, 1) for task in tasks}
    command.active_task_identities[missing_pk] = (1, 1)

    monkeypatch.setattr(command, "_authoritative_protocol_range_for_scan", lambda: PROTOCOLS)
    monkeypatch.setattr("django_ray.runner.ray_job.RayJobRunner", Mock())
    reconciled_deferred: list[set[str]] = []

    def fake_reconcile(task: RayTaskExecution, *_args: Any, **_kwargs: Any) -> None:
        reconciled_deferred.append(task.get_deferred_fields())

    monkeypatch.setattr(command, "_reconcile_ray_job_task", fake_reconcile)

    # First page (32 tasks) loads all active rows in ONE deferred IN query (not 32 SELECT *).
    with CaptureQueriesContext(connection) as first_queries:
        command.reconcile_tasks()

    assert len(reconciled_deferred) == 32
    assert all(set(DEFERRED_MAINTENANCE_SCAN_FIELDS) <= fields for fields in reconciled_deferred)
    active_selects = [
        cols
        for cols, entry in zip(
            _execution_select_columns(first_queries),
            [
                q
                for q in first_queries.captured_queries
                if q["sql"].lstrip().upper().startswith("SELECT")
                and f'FROM "{RayTaskExecution._meta.db_table}"' in q["sql"]
            ],
            strict=True,
        )
        if " IN (" in entry["sql"] and "NOT (" not in entry["sql"]
    ]
    assert len(active_selects) == 1
    assert active_selects[0].isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)

    # Second page (3 live tasks + 1 deleted PK) also batches cleanly and retires the missing PK.
    with CaptureQueriesContext(connection) as second_queries:
        command.reconcile_tasks()
    assert len(reconciled_deferred) == 35
    assert missing_pk not in command.active_tasks
    for cols in _execution_select_columns(second_queries):
        assert cols.isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)

    # Single-PK fallback (.get) also defers all maintenance payload columns.
    single_task = tasks[0]
    command.active_tasks = {single_task.pk: str(single_task.ray_job_id)}
    command.active_task_identities = {single_task.pk: (1, 1)}
    command._active_reconciliation_cursor = 0
    command._active_reconciliation_cycle_end = 0
    reconciled_deferred.clear()
    with CaptureQueriesContext(connection) as single_queries:
        command.reconcile_tasks()
    assert len(reconciled_deferred) == 1
    assert set(DEFERRED_MAINTENANCE_SCAN_FIELDS) <= reconciled_deferred[0]
    for cols in _execution_select_columns(single_queries):
        assert cols.isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)

    # Non-QuerySet mock fallback returns None without raising.
    fake_cls = Mock()
    fake_cls.objects.filter.return_value = [single_task]
    assert _prefetch_active_reconciliation_page(command, fake_cls, [1, 2], PROTOCOLS) is None


@pytest.mark.django_db
def test_authoritative_task_owner_and_store_and_succeed_defer_payload_columns() -> None:
    command = Command(stdout=StringIO())
    command.worker_id = "owner-defer-worker"
    command._create_lease("default")
    task = _seed_heavy_task(
        "owner-defer-001",
        worker_id=command.worker_id,
        ray_job_id="raysubmit_owner_defer_001",
    )

    with CaptureQueriesContext(connection) as owner_queries:
        with command._authoritative_task_owner(
            task,
            expected_state=TaskState.RUNNING,
            allow_takeover=False,
            require_completion_data_match=True,
        ) as owned:
            assert owned is not None
            assert set(DEFERRED_MAINTENANCE_SCAN_FIELDS) <= owned.execution.get_deferred_fields()

    owner_selects = _execution_select_columns(owner_queries)
    assert len(owner_selects) == 1
    assert owner_selects[0].isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)

    with CaptureQueriesContext(connection) as succeed_queries:
        persisted = command._store_and_succeed_task(
            task,
            {"ok": True},
            _already_locked=False,
            expected_ray_job_id="raysubmit_owner_defer_001",
            expected_claimed_by_worker=command.worker_id,
            expected_attempt_number=1,
            expected_execution_generation=1,
            expected_completion_data=None,
            require_completion_data_match=True,
        )

    assert persisted is True
    succeed_selects = _execution_select_columns(succeed_queries)
    assert len(succeed_selects) == 2
    # Outer lock defers all maintenance payload columns; inner succeed_task also omits completion_data.
    assert succeed_selects[0].isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)
    assert succeed_selects[1].isdisjoint(
        {
            "args_json",
            "kwargs_json",
            "runtime_env_json",
            "workflow_plan_json",
            "workflow_plan_selection",
            "progress_data",
            "completion_data",
            "result_data",
            "error_message",
            "error_traceback",
            "cancellation_error",
        }
    )


@pytest.mark.django_db
def test_lifecycle_transitions_omit_large_payload_columns_without_custom_listeners() -> None:
    now = datetime.now(UTC)

    # 1. start_task omits all 12 unused payload columns.
    queued = _seed_heavy_task("lc-defer-start", state=TaskState.QUEUED)
    with CaptureQueriesContext(connection) as start_queries:
        assert start_task(queued, worker_id="w-start", started_at=now) is True
    start_selects = _execution_select_columns(start_queries)
    assert len(start_selects) == 1
    assert start_selects[0].isdisjoint(
        {
            "args_json",
            "kwargs_json",
            "runtime_env_json",
            "workflow_plan_json",
            "workflow_plan_selection",
            "progress_data",
            "result_data",
            "completion_data",
            "error_message",
            "error_traceback",
            "cancellation_error",
            "workflow_progress_summary_json",
        }
    )

    # 2. expire_queued_tasks (multi-row batch) omits huge payloads across all locked rows.
    expired_tasks = [
        _seed_heavy_task(
            f"lc-defer-expire-{i}",
            state=TaskState.QUEUED,
            queue_deadline_at=now - timedelta(seconds=10),
        )
        for i in range(5)
    ]
    with CaptureQueriesContext(connection) as expire_queries:
        expired_ids = expire_queued_tasks(("default",), now=now, limit=10)
    assert set(expired_ids) == {t.pk for t in expired_tasks}
    expire_selects = _execution_select_columns(expire_queries)
    assert len(expire_selects) == 1
    assert expire_selects[0].isdisjoint(
        {
            "args_json",
            "kwargs_json",
            "runtime_env_json",
            "workflow_plan_json",
            "workflow_plan_selection",
            "progress_data",
            "completion_data",
            "error_message",
            "error_traceback",
            "workflow_progress_summary_json",
        }
    )

    # 3. record_lost omits unused payloads without triggering lazy loads.
    lost = _seed_heavy_task("lc-defer-lost", state=TaskState.RUNNING)
    with CaptureQueriesContext(connection) as lost_queries:
        assert record_lost(lost, error_message="worker lost") is True
    lost_selects = _execution_select_columns(lost_queries)
    assert len(lost_selects) == 1
    assert lost_selects[0].isdisjoint(
        {
            "args_json",
            "kwargs_json",
            "runtime_env_json",
            "workflow_plan_json",
            "workflow_plan_selection",
            "progress_data",
            "completion_data",
            "error_message",
            "cancellation_error",
        }
    )

    # 4. cancel_task omits unused payloads without triggering lazy loads.
    cancelling = _seed_heavy_task("lc-defer-cancel", state=TaskState.CANCELLING)
    with CaptureQueriesContext(connection) as cancel_queries:
        assert cancel_task(cancelling, cancellation_status="REQUESTED") is True
    cancel_selects = _execution_select_columns(cancel_queries)
    assert len(cancel_selects) == 1
    assert cancel_selects[0].isdisjoint(
        {
            "args_json",
            "kwargs_json",
            "runtime_env_json",
            "workflow_plan_json",
            "workflow_plan_selection",
            "progress_data",
            "completion_data",
        }
    )

    # 5. succeed_task omits unused payloads without triggering lazy loads.
    running_ok = _seed_heavy_task("lc-defer-succeed", state=TaskState.RUNNING)
    with CaptureQueriesContext(connection) as ok_queries:
        assert succeed_task(running_ok, result_data='{"ok":1}', result_reference=None) is True
    ok_selects = _execution_select_columns(ok_queries)
    assert len(ok_selects) == 1
    assert ok_selects[0].isdisjoint(
        {
            "args_json",
            "kwargs_json",
            "runtime_env_json",
            "workflow_plan_json",
            "workflow_plan_selection",
            "progress_data",
            "completion_data",
            "result_data",
            "error_message",
            "error_traceback",
            "cancellation_error",
        }
    )

    # 6. record_failure(retry=False) omits runtime_env_json and input payloads.
    fail_terminal = _seed_heavy_task("lc-defer-fail-term", state=TaskState.RUNNING)
    with CaptureQueriesContext(connection) as fail_term_queries:
        assert record_failure(fail_terminal, error_message="boom", retry=False) is True
    fail_term_selects = _execution_select_columns(fail_term_queries)
    assert len(fail_term_selects) == 1
    assert fail_term_selects[0].isdisjoint(
        {
            "args_json",
            "kwargs_json",
            "runtime_env_json",
            "workflow_plan_json",
            "workflow_plan_selection",
            "progress_data",
            "completion_data",
            "error_message",
            "error_traceback",
            "cancellation_error",
        }
    )

    # 7. record_failure(retry=True) keeps runtime_env_json loaded (0 extra SELECT queries)
    #    while still omitting args_json, kwargs_json, and other unused payloads.
    fail_retry = _seed_heavy_task("lc-defer-fail-retry", state=TaskState.RUNNING)
    with CaptureQueriesContext(connection) as fail_retry_queries:
        assert record_failure(fail_retry, error_message="retryable", retry=True) is True
    fail_retry_selects = _execution_select_columns(fail_retry_queries)
    assert len(fail_retry_selects) == 1
    assert "runtime_env_json" in fail_retry_selects[0]
    assert fail_retry_selects[0].isdisjoint(
        {
            "args_json",
            "kwargs_json",
            "workflow_plan_json",
            "workflow_plan_selection",
            "progress_data",
            "completion_data",
            "error_message",
            "error_traceback",
            "cancellation_error",
        }
    )
    assert TaskAttempt.objects.filter(execution=fail_retry, attempt_number=1).exists()


@pytest.mark.django_db(transaction=True)
def test_lifecycle_transitions_preserve_input_payloads_for_custom_signal_listeners() -> None:
    now = datetime.now(UTC)
    started_results: list[RayTaskResult] = []
    finished_results: list[RayTaskResult] = []

    def on_started(sender: Any, task_result: RayTaskResult, **kwargs: Any) -> None:
        del sender, kwargs
        started_results.append(task_result)

    def on_finished(sender: Any, task_result: RayTaskResult, **kwargs: Any) -> None:
        del sender, kwargs
        finished_results.append(task_result)

    task_started.connect(on_started)
    task_finished.connect(on_finished)
    try:
        t_start = _seed_heavy_task("sig-start", state=TaskState.QUEUED)
        t_start.args_json = json.dumps([1, 2])
        t_start.kwargs_json = json.dumps({"k": "start"})
        t_start.save(update_fields=["args_json", "kwargs_json"])
        with CaptureQueriesContext(connection) as start_queries:
            assert start_task(t_start, worker_id="w-sig", started_at=now) is True
        assert _execution_select_columns(start_queries)[0].isdisjoint(
            {"runtime_env_json", "workflow_plan_json", "progress_data", "completion_data"}
        )

        t_expire = _seed_heavy_task(
            "sig-expire",
            state=TaskState.QUEUED,
            queue_deadline_at=now - timedelta(seconds=5),
        )
        t_expire.args_json = json.dumps([3])
        t_expire.kwargs_json = json.dumps({"k": "expire"})
        t_expire.save(update_fields=["args_json", "kwargs_json"])
        assert expire_queued_tasks(("default",), now=now, limit=10) == (t_expire.pk,)

        t_lost = _seed_heavy_task("sig-lost", state=TaskState.RUNNING)
        t_lost.args_json = json.dumps([4])
        t_lost.kwargs_json = json.dumps({"k": "lost"})
        t_lost.save(update_fields=["args_json", "kwargs_json"])
        assert record_lost(t_lost, error_message="lost-sig") is True

        t_cancel = _seed_heavy_task("sig-cancel", state=TaskState.CANCELLING)
        t_cancel.args_json = json.dumps([5])
        t_cancel.kwargs_json = json.dumps({"k": "cancel"})
        t_cancel.save(update_fields=["args_json", "kwargs_json"])
        assert cancel_task(t_cancel, cancellation_status="REQUESTED") is True

        t_ok = _seed_heavy_task("sig-ok", state=TaskState.RUNNING)
        t_ok.args_json = json.dumps([6])
        t_ok.kwargs_json = json.dumps({"k": "ok"})
        t_ok.save(update_fields=["args_json", "kwargs_json"])
        assert succeed_task(t_ok, result_data='{"v":6}', result_reference=None) is True

        t_fail = _seed_heavy_task("sig-fail", state=TaskState.RUNNING)
        t_fail.args_json = json.dumps([7])
        t_fail.kwargs_json = json.dumps({"k": "fail"})
        t_fail.save(update_fields=["args_json", "kwargs_json"])
        assert record_failure(t_fail, error_message="fail-sig", retry=False) is True
    finally:
        task_started.disconnect(on_started)
        task_finished.disconnect(on_finished)

    assert len(started_results) == 1
    assert started_results[0].args == [1, 2]
    assert started_results[0].kwargs == {"k": "start"}

    by_id = {result.id: result for result in finished_results}
    assert by_id["sig-expire"].args == [3] and by_id["sig-expire"].kwargs == {"k": "expire"}
    assert by_id["sig-lost"].args == [4] and by_id["sig-lost"].kwargs == {"k": "lost"}
    assert by_id["sig-cancel"].args == [5] and by_id["sig-cancel"].kwargs == {"k": "cancel"}
    assert by_id["sig-ok"].args == [6] and by_id["sig-ok"].kwargs == {"k": "ok"}
    assert by_id["sig-fail"].args == [7] and by_id["sig-fail"].kwargs == {"k": "fail"}


@pytest.mark.django_db
def test_orphan_reconciliation_batches_page_in_one_deferred_query_and_honors_snapshot_patch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = Command(stdout=StringIO())
    command.worker_id = "orphan-batch-worker"
    command._create_lease("default")
    peer = Command(stdout=StringIO())
    peer.worker_id = "orphan-live-peer"
    peer._create_lease("default")

    orphans = [
        _seed_heavy_task(
            f"orphan-batch-{index}",
            worker_id="dead-orphan-owner",
            ray_job_id=f"raysubmit_orphan_batch_{index}",
        )
        for index in range(6)
    ]
    _seed_heavy_task(
        "orphan-peer-owned",
        worker_id=peer.worker_id,
        ray_job_id="raysubmit_orphan_peer_owned",
    )
    _seed_heavy_task(
        "orphan-self-owned",
        worker_id=command.worker_id,
        ray_job_id="raysubmit_orphan_self_owned",
    )

    monkeypatch.setattr("django_ray.runner.ray_job.RayJobRunner", Mock())
    adopted_deferred: list[set[str]] = []

    def fake_adopt(task: RayTaskExecution, *, now: datetime) -> bool:
        del now
        adopted_deferred.append(task.get_deferred_fields())
        return False

    monkeypatch.setattr(command, "_adopt_orphaned_ray_job_task", fake_adopt)

    with CaptureQueriesContext(connection) as queries:
        command.reconcile_tasks(queues=["default"])

    assert len(adopted_deferred) == len(orphans)
    assert all(set(DEFERRED_MAINTENANCE_SCAN_FIELDS) <= fields for fields in adopted_deferred)

    table = RayTaskExecution._meta.db_table
    orphan_select_entries = [
        entry
        for entry in queries.captured_queries
        if entry["sql"].lstrip().upper().startswith("SELECT") and f'FROM "{table}"' in entry["sql"]
    ]
    orphan_prefetch_queries = [
        entry
        for entry in orphan_select_entries
        if f'"{table}"."id" IN (' in entry["sql"] and "NOT (" not in entry["sql"]
    ]
    orphan_single_pk_queries = [
        entry
        for entry in orphan_select_entries
        if f'"{table}"."id" =' in entry["sql"] and "LIMIT 1" in entry["sql"]
    ]
    assert len(orphan_prefetch_queries) == 1
    assert orphan_single_pk_queries == []
    for cols in _execution_select_columns(queries):
        assert cols.isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)
    prefetch_cols = _execution_select_columns(
        cast(
            CaptureQueriesContext,
            SimpleNamespace(captured_queries=orphan_prefetch_queries),
        )
    )[0]
    assert "completion_data" in prefetch_cols

    # When _maintenance_snapshot is patched on the instance, orphan prefetch disables cleanly.
    patched_calls: list[int] = []
    original_snapshot = command._maintenance_snapshot

    def spy_snapshot(kind: str, queryset: Any, candidate: Any) -> Any:
        patched_calls.append(candidate.pk)
        return original_snapshot(kind, queryset, candidate)

    monkeypatch.setattr(command, "_maintenance_snapshot", spy_snapshot)
    adopted_deferred.clear()
    command.reconcile_tasks(queues=["default"])
    assert patched_calls == [task.pk for task in orphans]


@pytest.mark.django_db
def test_ray_core_completions_and_lost_handles_batch_deferred_lookups_and_honor_get_patch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = Command(stdout=StringIO())
    command.worker_id = "rc-batch-worker"
    command.execution_mode = "local"
    command._create_lease("default")

    tasks = [_seed_heavy_task(f"rc-batch-{i}", worker_id=command.worker_id) for i in range(4)]
    missing_pk = int(tasks[-1].pk) + 9999
    handles = [
        RayCoreHandle(
            task_pk=int(task.pk),
            object_ref=object(),
            submitted_at=datetime.now(UTC),
            task_name="add",
            attempt_number=1,
            execution_generation=1,
        )
        for task in tasks
    ]
    missing_handle = RayCoreHandle(
        task_pk=missing_pk,
        object_ref=object(),
        submitted_at=datetime.now(UTC),
        task_name="missing",
        attempt_number=1,
        execution_generation=1,
    )
    completions = [
        RayCoreCompletion(
            task_pk=int(task.pk),
            attempt_number=1,
            execution_generation=1,
            result_json=json.dumps({"success": True, "result": index}),
        )
        for index, task in enumerate(tasks)
    ] + [
        RayCoreCompletion(
            task_pk=missing_pk,
            attempt_number=1,
            execution_generation=1,
            result_json=json.dumps({"success": True, "result": -1}),
        )
    ]

    class BatchRunner:
        def __init__(self, initial: list[RayCoreHandle], ready: list[RayCoreCompletion]) -> None:
            self.pending: dict[int, RayCoreHandle] = {h.task_pk: h for h in initial}
            self.ready = list(ready)
            self.acked: list[RayCoreHandle] = []

        @property
        def pending_count(self) -> int:
            return len(self.pending)

        @property
        def pending_task_handles(self) -> tuple[RayCoreHandle, ...]:
            return tuple(self.pending.values())

        def retire_pending_handle(self, target: RayCoreHandle) -> bool:
            return self.pending.pop(target.task_pk, None) is not None

        def peek_completed(self, _handles: tuple[RayCoreHandle, ...]) -> list[RayCoreCompletion]:
            return list(self.ready)

        def acknowledge_completed(self, target: RayCoreHandle) -> None:
            self.acked.append(target)
            self.pending.pop(target.task_pk, None)

    runner = BatchRunner([*handles, missing_handle], completions)
    command.ray_core_runner = cast(Any, runner)
    # Pre-seed partition cache so poll_ray_core_tasks goes straight into completion batching.
    command._last_partitioned_handles = runner.pending_task_handles
    command._last_ray_core_authority_check = 100.0
    command.last_task_monitor_heartbeat = 100.0
    command.task_monitor_heartbeat_interval = 60.0
    monkeypatch.setattr("django_ray.worker.reconciler.stdlib_time.monotonic", lambda: 100.1)
    monkeypatch.setitem(sys.modules, "ray", SimpleNamespace(is_initialized=lambda: True))

    with CaptureQueriesContext(connection) as batch_queries:
        processed = command.poll_ray_core_tasks()

    assert processed == 5
    assert runner.pending_count == 0
    for index, task in enumerate(tasks):
        task.refresh_from_db()
        assert task.state == TaskState.SUCCEEDED
        assert task.result_data == str(index)

    table = RayTaskExecution._meta.db_table
    prefetch_in_queries = [
        entry
        for entry in batch_queries.captured_queries
        if entry["sql"].lstrip().upper().startswith("SELECT")
        and f'FROM "{table}"' in entry["sql"]
        and f'"{table}"."id" IN (' in entry["sql"]
    ]
    assert len(prefetch_in_queries) == 1
    prefetch_cols = _execution_select_columns(
        cast(CaptureQueriesContext, SimpleNamespace(captured_queries=prefetch_in_queries))
    )[0]
    assert prefetch_cols.isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)
    for cols in _execution_select_columns(batch_queries):
        assert cols.isdisjoint(_CORE_HEAVY_PAYLOAD_FIELDS)

    # Single-completion direct call also defers all maintenance scan fields.
    single_task = _seed_heavy_task("rc-single-0", worker_id=command.worker_id)
    single_completion = RayCoreCompletion(
        task_pk=int(single_task.pk),
        attempt_number=1,
        execution_generation=1,
        result_json=json.dumps({"success": True, "result": 42}),
    )
    with CaptureQueriesContext(connection) as single_queries:
        assert command._apply_ray_core_completion(single_completion) is True
    single_task.refresh_from_db()
    assert single_task.state == TaskState.SUCCEEDED
    single_selects = _execution_select_columns(single_queries)
    assert single_selects[0].isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)
    for cols in single_selects:
        assert cols.isdisjoint(_CORE_HEAVY_PAYLOAD_FIELDS)

    # terminalize_lost_ray_core_handles batches all handles in one deferred IN query.
    lost_tasks = [_seed_heavy_task(f"rc-lost-{i}", worker_id=command.worker_id) for i in range(3)]
    lost_missing_pk = int(lost_tasks[-1].pk) + 9999
    lost_handles = tuple(
        RayCoreHandle(
            task_pk=int(t.pk),
            object_ref=object(),
            submitted_at=datetime.now(UTC),
            task_name="lost",
            attempt_number=1,
            execution_generation=1,
        )
        for t in lost_tasks
    ) + (
        RayCoreHandle(
            task_pk=lost_missing_pk,
            object_ref=object(),
            submitted_at=datetime.now(UTC),
            task_name="lost-missing",
            attempt_number=1,
            execution_generation=1,
        ),
    )
    lost_runner = BatchRunner(list(lost_handles), [])
    with CaptureQueriesContext(connection) as lost_queries:
        lost_count = command._terminalize_lost_ray_core_handles(
            cast(Any, lost_runner),
            lost_handles,
            error_message="Ray disconnected",
        )
    assert lost_count == len(lost_tasks)
    assert lost_runner.pending_count == 0
    lost_in_queries = [
        entry
        for entry in lost_queries.captured_queries
        if entry["sql"].lstrip().upper().startswith("SELECT")
        and f'FROM "{table}"' in entry["sql"]
        and f'"{table}"."id" IN (' in entry["sql"]
    ]
    assert len(lost_in_queries) == 1
    lost_prefetch_cols = _execution_select_columns(
        cast(CaptureQueriesContext, SimpleNamespace(captured_queries=lost_in_queries))
    )[0]
    assert lost_prefetch_cols.isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)
    # RayConnectionError schedules a retry, so inner record_failure(retry=True) loads
    # runtime_env_json for snapshot validation while omitting all other heavy payloads.
    for cols in _execution_select_columns(lost_queries):
        assert cols.isdisjoint(_CORE_HEAVY_PAYLOAD_FIELDS - {"runtime_env_json"})

    # Manager `.get` monkeypatches bypass deferred lookup and prefetch safely.
    seen_pks: list[int] = []

    def patched_get(*, pk: int) -> RayTaskExecution:
        seen_pks.append(pk)
        return single_task

    monkeypatch.setattr(RayTaskExecution.objects, "get", patched_get)
    assert prefetch_tasks_deferred(command, RayTaskExecution, [1, 2]) is None
    assert get_task_deferred(command, RayTaskExecution, int(single_task.pk)) is single_task
    assert seen_pks == [int(single_task.pk)]

    # Restoring the original bound method onto manager.__dict__ (as pytest 8.3.x
    # monkeypatch.undo() does) still allows deferred/batched lookups afterward.
    monkeypatch.undo()
    original_bound_get = RayTaskExecution.objects.get
    RayTaskExecution.objects.__dict__["get"] = original_bound_get
    try:
        restored_batch = prefetch_tasks_deferred(
            command, RayTaskExecution, [int(tasks[0].pk), int(tasks[1].pk)]
        )
        assert restored_batch is not None
        assert set(restored_batch) == {int(tasks[0].pk), int(tasks[1].pk)}
    finally:
        RayTaskExecution.objects.__dict__.pop("get", None)

    # Non-BaseManager mocks and transient prefetch exceptions fall back cleanly.
    mock_cls = Mock()
    mock_cls.objects.get.return_value = single_task
    assert prefetch_tasks_deferred(command, mock_cls, [1, 2]) is None
    assert get_task_deferred(command, mock_cls, int(single_task.pk)) is single_task

    broken_cmd = SimpleNamespace(
        _defer_maintenance_scan_fields=lambda _qs: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert prefetch_tasks_deferred(broken_cmd, RayTaskExecution, [1, 2]) is None


@pytest.mark.django_db
def test_claim_and_process_tasks_defers_overwritten_payload_fields_without_lazy_reloads(
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Any,
) -> None:
    command = Command(stdout=StringIO())
    command.worker_id = "claim-defer-worker"
    command.execution_mode = "sync"
    command.sync_mode = True
    command._create_lease("default")
    command._last_expiry_sweep_monotonic = 100.0
    command._last_successful_heartbeat_monotonic = 100.0
    monkeypatch.setattr("django_ray.worker.claimer.stdlib_time.monotonic", lambda: 100.1)

    queued_tasks = [
        _seed_heavy_task(f"claim-defer-{index}", state=TaskState.QUEUED) for index in range(3)
    ]
    for task in queued_tasks:
        task.completion_data = json.dumps({"stale": _LARGE_BLOB})
        task.workflow_progress_summary_json = json.dumps({"stale": _LARGE_BLOB})
        task.save(update_fields=["completion_data", "workflow_progress_summary_json"])

    started_payloads: list[tuple[list[Any], dict[str, Any]]] = []
    dispatched: list[RayTaskExecution] = []

    def on_started(sender: Any, task_result: RayTaskResult, **_kwargs: Any) -> None:
        del sender
        started_payloads.append((list(task_result.args), dict(task_result.kwargs)))

    monkeypatch.setattr(command, "process_task", lambda task: dispatched.append(task))
    command.sync_mode = False
    command.execution_mode = "ray"

    task_started.connect(on_started)
    try:
        with (
            CaptureQueriesContext(connection) as claim_queries,
            django_capture_on_commit_callbacks(execute=True),
        ):
            claimed = command.claim_and_process_tasks(["default"], concurrency=3)
    finally:
        task_started.disconnect(on_started)

    assert claimed == 3
    assert len(dispatched) == 3
    assert len(started_payloads) == 3
    assert all(
        args[0] == 10 and kwargs["label"] == _LARGE_BLOB for args, kwargs in started_payloads
    )
    for task in dispatched:
        for field_name in CLAIM_DEFERRED_FIELDS:
            assert getattr(task, field_name) is None

    # Only ONE SELECT against RayTaskExecution (the claim query), with ZERO lazy reloads.
    exec_selects = _execution_select_columns(claim_queries)
    assert len(exec_selects) == 1
    assert exec_selects[0].isdisjoint(CLAIM_DEFERRED_FIELDS)
    assert {"args_json", "kwargs_json", "runtime_env_json"} <= exec_selects[0]


@pytest.mark.django_db
def test_shutdown_handoff_batches_deferred_lookups_for_ray_core_and_ray_job() -> None:
    table = RayTaskExecution._meta.db_table

    # 1. Ray Core shutdown handoff batches pending handles in one deferred IN query.
    rc_cmd = Command(stdout=StringIO())
    rc_cmd.worker_id = "shutdown-rc-worker"
    rc_cmd.execution_mode = "local"
    rc_cmd._create_lease("default")
    rc_tasks = [_seed_heavy_task(f"shut-rc-{i}", worker_id=rc_cmd.worker_id) for i in range(3)]
    rc_missing = int(rc_tasks[-1].pk) + 9999
    rc_handles = tuple(
        RayCoreHandle(
            task_pk=int(t.pk),
            object_ref=object(),
            submitted_at=datetime.now(UTC),
            task_name="shut",
            attempt_number=1,
            execution_generation=1,
        )
        for t in rc_tasks
    ) + (
        RayCoreHandle(
            task_pk=rc_missing,
            object_ref=object(),
            submitted_at=datetime.now(UTC),
            task_name="shut-missing",
            attempt_number=1,
            execution_generation=1,
        ),
    )

    class ShutdownRunner:
        pending_task_handles = rc_handles

        def drain_ready_for_shutdown(self) -> tuple[list[Any], tuple[RayCoreHandle, ...]]:
            return [], rc_handles

        def cancel_pending_with_status(self, _handle: RayCoreHandle) -> CancellationOutcome:
            return CancellationOutcome(CancellationOutcomeStatus.REQUESTED)

    rc_cmd.ray_core_runner = cast(Any, ShutdownRunner())
    with CaptureQueriesContext(connection) as rc_queries:
        rc_cmd._prepare_shutdown_handoff()

    for task in rc_tasks:
        task.refresh_from_db()
        assert task.state == TaskState.CANCELLED
    rc_in_queries = [
        entry
        for entry in rc_queries.captured_queries
        if entry["sql"].lstrip().upper().startswith("SELECT")
        and f'FROM "{table}"' in entry["sql"]
        and f'"{table}"."id" IN (' in entry["sql"]
    ]
    assert len(rc_in_queries) == 1
    rc_prefetch_cols = _execution_select_columns(
        cast(CaptureQueriesContext, SimpleNamespace(captured_queries=rc_in_queries))
    )[0]
    assert rc_prefetch_cols.isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)
    for cols in _execution_select_columns(rc_queries):
        assert cols.isdisjoint(_CORE_HEAVY_PAYLOAD_FIELDS)

    # 2. Ray Job shutdown handoff batches active tasks in one deferred IN query.
    rj_cmd = Command(stdout=StringIO())
    rj_cmd.worker_id = "shutdown-rj-worker"
    rj_cmd.execution_mode = "ray"
    rj_cmd._create_lease("default")
    rj_tasks = [
        _seed_heavy_task(
            f"shut-rj-{i}",
            worker_id=rj_cmd.worker_id,
            ray_job_id=f"raysubmit_shut_rj_{i}",
        )
        for i in range(3)
    ]
    rj_missing = int(rj_tasks[-1].pk) + 9999
    rj_cmd.active_tasks = {
        **{int(t.pk): str(t.ray_job_id) for t in rj_tasks},
        rj_missing: "raysubmit_shut_missing",
    }
    rj_cmd.active_task_identities = {
        **{int(t.pk): (1, 1) for t in rj_tasks},
        rj_missing: (1, 1),
    }

    with CaptureQueriesContext(connection) as rj_queries:
        rj_cmd._prepare_shutdown_handoff()

    assert len(rj_cmd.active_tasks) == 0
    for task in rj_tasks:
        task.refresh_from_db()
        assert task.state == TaskState.RUNNING
        assert task.claimed_by_worker is None
    rj_in_queries = [
        entry
        for entry in rj_queries.captured_queries
        if entry["sql"].lstrip().upper().startswith("SELECT")
        and f'FROM "{table}"' in entry["sql"]
        and f'"{table}"."id" IN (' in entry["sql"]
    ]
    assert len(rj_in_queries) == 1
    for cols in _execution_select_columns(rj_queries):
        assert cols.isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)


@pytest.mark.django_db
def test_mismatched_ray_job_submission_defers_snapshot_payload_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = Command(stdout=StringIO())
    command.worker_id = "mismatch-defer-worker"
    command.execution_mode = "ray"
    command._create_lease("default")
    task = _seed_heavy_task(
        "mismatch-defer-001",
        worker_id=command.worker_id,
        ray_job_id="raysubmit_reserved_001",
    )
    task.ray_address = "http://127.0.0.1:8265"
    task.save(update_fields=["ray_address"])
    now = datetime.now(UTC)
    reserved = SubmissionHandle(
        ray_job_id="raysubmit_reserved_001",
        ray_address="http://127.0.0.1:8265",
        submitted_at=now,
    )
    observed = SubmissionHandle(
        ray_job_id="raysubmit_observed_001",
        ray_address="http://127.0.0.1:8265",
        submitted_at=now,
    )
    monkeypatch.setattr(
        "django_ray.worker.dispatcher.default_prepare_remote_cancellation",
        lambda _runner, _handle: PreparedRemoteCancellation(supported=True),
    )
    monkeypatch.setattr(
        command,
        "_cancel_mismatched_submissions",
        lambda *_args, **_kwargs: CancellationOutcome(CancellationOutcomeStatus.REQUESTED),
    )

    with CaptureQueriesContext(connection) as mismatch_queries:
        command._handle_mismatched_ray_job_submission(
            task,
            Mock(),
            reserved_handle=reserved,
            observed_handle=observed,
            expected_worker_id=command.worker_id,
            expected_attempt_number=1,
            expected_execution_generation=1,
            error_message="Observed unexpected job id",
            exception_type="RaySubmissionIdentityMismatch",
        )

    task.refresh_from_db()
    assert task.state == TaskState.FAILED
    exec_selects = _execution_select_columns(mismatch_queries)
    assert len(exec_selects) >= 2
    # Both pre-lock snapshot reads (authoritative_snapshot and latest_snapshot) omit all 11 fields.
    assert exec_selects[0].isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)
    assert exec_selects[2].isdisjoint(DEFERRED_MAINTENANCE_SCAN_FIELDS)
    for cols in exec_selects:
        assert cols.isdisjoint(_CORE_HEAVY_PAYLOAD_FIELDS)
