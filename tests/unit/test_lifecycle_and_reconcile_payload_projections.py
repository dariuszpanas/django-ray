"""SQL projection and signal parity tests for deferred maintenance/lifecycle payloads (#718)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import Any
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
from django_ray.runtime.runtime_env import normalize_runtime_env
from django_ray.worker import DEFERRED_MAINTENANCE_SCAN_FIELDS
from django_ray.worker.reconciler import _prefetch_active_reconciliation_page

PROTOCOLS = ExecutionProtocolRange(1, 2)
_LARGE_BLOB = "x" * 16_384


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
