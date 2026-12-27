"""Cohesive worker domain services extracted from ``django_ray_worker``.

This package is a strict acyclic layer below ``django_ray_worker.py``:
- ``__init__.py`` holds shared value types, constants, and module-attribute
  dependency resolution so test monkeypatches targeting
  ``django_ray.management.commands.django_ray_worker`` keep working without
  introducing any circular import back to the management command.
- ``claimer.py`` owns queue parsing/affinity, lease lifecycle/fencing, and task
  claiming.
- ``dispatcher.py`` owns Ray driver initialization/reconnection, synchronous
  execution via ``SyncRunner``, Ray Core / Ray Job submission, and result or
  failure persistence.
- ``reconciler.py`` owns completion decoding, Ray Core polling, and Ray Job
  reconciliation.
- ``maintenance.py`` owns bounded maintenance scans, stuck/timeout recovery,
  cancellation finalization, and expired lease cleanup.
- ``shutdown.py`` owns graceful shutdown handoff, lease release, and Ray
  disconnect.
- ``loop.py`` owns signal handling, heartbeats, ``--drain`` termination, and
  the adaptive main polling loop.
"""

from __future__ import annotations

import copy
import sys
import threading
import time
from collections.abc import Generator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.db import InterfaceError, OperationalError, close_old_connections
from django.db.models import Count

from django_ray import lease_policy
from django_ray.execution_codec import DecodedExecutionCompletion, ExecutionCompletionRejection
from django_ray.execution_protocol import ExecutionProtocolRange
from django_ray.models import RayTaskExecution, TaskState, TaskWorkerLease
from django_ray.runner.reconciliation import mark_task_lost

BUILTIN_DATETIME = datetime
DEFAULT_MARK_TASK_LOST = mark_task_lost

WORKER_ID_ALLOCATION_ATTEMPTS = 3
SHUTDOWN_WAIT_SLICE_SECONDS = 0.1
RAY_RECONNECT_INITIAL_DELAY_SECONDS = 5.0
RAY_RECONNECT_MAX_DELAY_SECONDS = 60.0
DB_BACKOFF_INITIAL_SECONDS = 0.5
DB_BACKOFF_MAX_SECONDS = 5.0
LEASE_QUEUE_NAME_MAX_LENGTH = 1024
DEFAULT_DRAIN_TIMEOUT_SECONDS = 300.0
MAX_DRAIN_TIMEOUT_SECONDS = 86_400.0
DEFAULT_CANCELLATION_INTERVAL_SECONDS = 5.0
DEFAULT_EXPIRY_SWEEP_INTERVAL_SECONDS = 5.0

CLAIM_UPDATE_FIELDS: tuple[str, ...] = (
    "state",
    "started_at",
    "last_heartbeat_at",
    "claimed_by_worker",
    "managed_with_django_ray_version",
    "execution_generation",
    "error_message",
    "error_traceback",
    "cancellation_status",
    "cancellation_error",
    "completion_data",
    "progress_data",
    "workflow_progress_summary_json",
    "workflow_run_id",
    "workflow_plan_selection",
    "ray_target_key",
    "ray_job_id",
    "ray_job_request_reference",
    "ray_target_address",
    "ray_address",
)

DEFERRED_MAINTENANCE_SCAN_FIELDS: tuple[str, ...] = (
    "args_json",
    "kwargs_json",
    "runtime_env_json",
    "workflow_plan_json",
    "progress_data",
    "result_data",
    "error_traceback",
    "error_message",
    "cancellation_error",
    "workflow_plan_selection",
    "workflow_progress_summary_json",
)

# Large payload columns unconditionally reset to ``None`` during task claiming
# before save/bulk_update, start signals, or task dispatch.
CLAIM_DEFERRED_FIELDS: tuple[str, ...] = (
    "error_message",
    "error_traceback",
    "cancellation_error",
    "completion_data",
    "progress_data",
    "workflow_progress_summary_json",
    "workflow_plan_selection",
)


class WorkerIdReservedByTaskError(Exception):
    """Signal that a retained in-flight task still owns a worker ID."""


@dataclass(frozen=True, slots=True)
class OwnedTask:
    """One execution held behind this process's exact live lease fence."""

    execution: Any
    adopted: bool
    supported_protocols: ExecutionProtocolRange


@dataclass(frozen=True, slots=True)
class InspectedExecutionCompletion:
    """One completion decoded inside the authoritative task boundary."""

    decoded: DecodedExecutionCompletion | None
    prepared_result_reference: str | None
    rejection: ExecutionCompletionRejection | None
    requires_nonretryable_disposition: bool


@dataclass(frozen=True)
class RayBackendQueueConfiguration:
    """Validated queue ownership needed before a worker may claim work."""

    aliases: tuple[str, ...]
    queues: tuple[str, ...]
    queues_by_alias: Mapping[str, tuple[str, ...]]
    ray_targets_by_alias: Mapping[str, str | None]


@dataclass(frozen=True)
class RayJobQueueAffinity:
    """Raw opt-in queue reservations that do not import unrelated backends."""

    aliases_by_queue: Mapping[str, tuple[str, ...]]


def command_dep(target: Any, name: str, default: Any) -> Any:
    """Resolve a module-level dependency from the command's defining module.

    Looking up attributes via ``sys.modules`` preserves compatibility with
    unit tests that monkeypatch globals on ``django_ray_worker`` while keeping
    the ``django_ray.worker`` package free of circular imports.
    """
    if target is None:
        return default
    module_name = target.__module__ if isinstance(target, type) else type(target).__module__
    module = sys.modules.get(module_name)
    if module is None:
        return default
    return getattr(module, name, default)


def task_model(command: Any) -> Any:
    """Return the active ``RayTaskExecution`` model class."""
    return command_dep(command, "RayTaskExecution", RayTaskExecution)


def lease_model(command: Any) -> Any:
    """Return the active ``TaskWorkerLease`` model class."""
    return command_dep(command, "TaskWorkerLease", TaskWorkerLease)


def is_transient_db_error(error: BaseException) -> bool:
    """Return whether a database or lease-policy error is transient."""
    if isinstance(error, (OperationalError, InterfaceError)):
        return True
    return isinstance(error, lease_policy.LeasePolicyError) and error.reason in {
        "lease_policy_busy",
        "lease_policy_unavailable",
    }


def close_old_db_connections(command: Any | None = None) -> None:
    """Close obsolete or unusable Django DB connections safely between loop cycles."""
    from django.db import connections

    close_fn = command_dep(command, "close_old_connections", close_old_connections)
    if close_fn is close_old_connections:
        try:
            for conn in connections.all(initialized_only=True):
                if conn.in_atomic_block:
                    continue
                conn.close_if_unusable_or_obsolete()
        except RuntimeError as error:
            if "Database access not allowed" in str(error):
                return
            raise
        return
    try:
        close_fn()
    except RuntimeError as error:
        if "Database access not allowed" in str(error):
            return
        raise


def in_flight_task_count(command: Any) -> int:
    """Return the number of tasks currently tracked in flight by this worker."""
    runner = getattr(command, "ray_core_runner", None)
    ray_core_pending = int(getattr(runner, "pending_count", 0) or 0) if runner is not None else 0
    active_tasks = getattr(command, "active_tasks", None)
    ray_job_active = len(active_tasks) if active_tasks is not None else 0
    return ray_job_active + ray_core_pending


def active_queue_task_counts(command: Any, queues: Sequence[str]) -> tuple[int, int]:
    """Return ``(queued_count, active_running_or_cancelling_count)`` for ``queues``."""
    queue_list = list(queues)
    if not queue_list:
        return 0, 0
    task_cls = task_model(command)
    rows = (
        task_cls.objects.filter(
            queue_name__in=queue_list,
            state__in=(TaskState.QUEUED, TaskState.RUNNING, TaskState.CANCELLING),
        )
        .values("state")
        .annotate(total=Count("pk"))
    )
    queued_count = 0
    active_count = 0
    for row in rows:
        state = row["state"]
        total = int(row["total"] or 0)
        if state == TaskState.QUEUED:
            queued_count += total
        else:
            active_count += total
    return queued_count, active_count


_PUBLICATION_TIMEOUT_SECONDS = 15.0
# SDK calls can keep running after a timeout. Bound those stragglers even
# when an endpoint stops responding for an entire batch of completions.
_PUBLICATION_READS = threading.BoundedSemaphore(4)


def _check_executor_publication(command: Any, reference: str) -> None:
    """Keep slow cloud metadata reads from consuming the worker's lease."""
    from django_ray.result_storage import (
        ResultStorageError,
        _parse_result_reference,
        _verify_cloud_publication,
    )

    if not reference.startswith(("s3://", "gs://")):
        return
    metadata = _parse_result_reference(reference, allow_encoding_legacy=True)
    if metadata.publication_id is None:
        return  # Historical digest locators retain offline validation.

    lease_seconds = float(command._lease_policy_seconds or 60)
    if time.monotonic() - command._last_successful_heartbeat_monotonic >= lease_seconds / 3:
        if not command._update_lease_heartbeat():
            raise ResultStorageError("Cannot renew worker lease before publication")
    deadline = time.monotonic() + min(_PUBLICATION_TIMEOUT_SECONDS, lease_seconds / 3)
    outcome: Future[None] = Future()

    def read_metadata() -> None:
        # Only the manager thread holds the reference fence and touches
        # Django rows. A late response cannot change the terminal decision.
        try:
            _verify_cloud_publication(reference, metadata, deadline=deadline)
        except BaseException as error:
            outcome.set_exception(error)
        else:
            outcome.set_result(None)
        finally:
            _PUBLICATION_READS.release()

    if not _PUBLICATION_READS.acquire(blocking=False):
        raise ResultStorageError("Too many pending result metadata checks")
    try:
        threading.Thread(target=read_metadata, name="django-ray-result-check", daemon=True).start()
    except BaseException:
        _PUBLICATION_READS.release()
        raise
    try:
        outcome.result(timeout=max(0.0, deadline - time.monotonic()))
    except TimeoutError:
        raise ResultStorageError("Executor result metadata check timed out") from None
    if time.monotonic() >= deadline:
        raise ResultStorageError("Executor result metadata check timed out")


@contextmanager
def fenced_external_result_persistence(
    command: Any,
    task: Any,
    result_value: Any,
    *,
    result_reference: str | None,
    reverify_and_restore: bool = False,
) -> Generator[Exception | None, None, None]:
    """Hold ``result_reference_fence`` outside DB transactions and row locks.

    Enforces a single global lock order (``result_reference_fence`` before
    ``transaction.atomic()``/``select_for_update()``) across worker completion
    handlers, ``store_and_succeed_task``, ``succeed_task``, and
    ``django_ray_purge_executions``, and keeps the in-process fence held until
    after commit on SQLite. When ``reverify_and_restore=True``, verifies the
    external blob still exists inside the fence and restores it if a concurrent
    retention purge evicted an aged/deduplicated object prior to fence entry.
    An executor-only cloud receipt is verified without attempting restoration.
    """
    from django_ray.lifecycle import result_reference_fence
    from django_ray.result_storage import (
        ResultStorageError,
        external_result_blob_exists,
        is_external_result_reference,
    )

    if not isinstance(result_reference, str) or not is_external_result_reference(result_reference):
        yield None
        return

    db_alias = getattr(getattr(task, "_state", None), "db", None) or "default"
    with result_reference_fence(result_reference, using=db_alias):
        restore_error: Exception | None = None
        try:
            if not reverify_and_restore:
                _check_executor_publication(command, result_reference)
            else:
                try:
                    blob_present = external_result_blob_exists(result_reference)
                except ResultStorageError:
                    blob_present = True
                if not blob_present:
                    staging = copy.copy(task)
                    staging.result_data = None
                    staging.result_reference = None
                    command._store_task_result(staging, result_value)
        except Exception as error:
            restore_error = error
        yield restore_error


def can_prefetch_maintenance_page(command: Any) -> bool:
    """Use batched page prefetch only when ``_maintenance_snapshot`` is unpatched."""
    bound = getattr(command, "_maintenance_snapshot", None)
    default = getattr(type(command), "_maintenance_snapshot", None)
    return bound is not None and getattr(bound, "__func__", None) is default


def prefetch_maintenance_page(
    command: Any,
    kind: str,
    queryset: Any,
    candidates: Sequence[Any],
    active_worker_ids: set[str],
) -> dict[int, Any] | None:
    """Fetch one bounded page of maintenance candidates in a single ``IN`` query."""
    if not can_prefetch_maintenance_page(command):
        return None
    eligible_pks = [
        candidate.pk
        for candidate in candidates
        if candidate.usable
        and not (
            (
                kind == "orphan"
                and (candidate.owner == command.worker_id or candidate.owner in active_worker_ids)
            )
            or (
                kind != "orphan"
                and candidate.owner != command.worker_id
                and candidate.owner in active_worker_ids
            )
        )
    ]
    if len(eligible_pks) <= 1:
        return None
    selected = command._defer_maintenance_scan_fields(queryset.filter(pk__in=eligible_pks))
    if kind == "running":
        selected = selected.defer("completion_data")
    try:
        return {int(row.pk): row for row in selected}
    except Exception:
        return None


def _can_use_deferred_task_lookup(task_cls: Any) -> bool:
    """Return True when ``task_cls.objects`` is an unpatched Django manager."""
    from django.db.models.manager import BaseManager

    manager = getattr(task_cls, "objects", None)
    if not isinstance(manager, BaseManager):
        return False
    manager_dict = getattr(manager, "__dict__", {})
    manager_type = type(manager)
    for attr in ("get", "filter", "all"):
        cls_attr = getattr(manager_type, attr, None)
        if not callable(cls_attr) or not getattr(cls_attr, "__module__", "").startswith(
            "django.db.models"
        ):
            return False
        if attr in manager_dict:
            bound = manager_dict[attr]
            if getattr(bound, "__func__", None) is not cls_attr or (
                getattr(bound, "__self__", None) is not manager
            ):
                return False
    return True


def get_task_deferred(command: Any, task_cls: Any, task_pk: int) -> Any:
    """Fetch one task by PK while deferring heavy maintenance payload fields.

    Falls back to ``task_cls.objects.get(pk=task_pk)`` when the manager or its
    ``get`` method is patched or mocked in unit tests.
    """
    from django.db.models import QuerySet

    if _can_use_deferred_task_lookup(task_cls):
        base = task_cls.objects.all()
        if isinstance(base, QuerySet):
            defer_fn = getattr(command, "_defer_maintenance_scan_fields", None)
            selected = (
                defer_fn(base)
                if callable(defer_fn)
                else base.defer(*DEFERRED_MAINTENANCE_SCAN_FIELDS)
            )
            return selected.get(pk=task_pk)
    return task_cls.objects.get(pk=task_pk)


def prefetch_tasks_deferred(
    command: Any,
    task_cls: Any,
    task_pks: Sequence[int],
) -> dict[int, Any] | None:
    """Fetch multiple tasks by PK in one deferred ``IN`` query.

    Returns ``None`` for empty/single-item inputs, patched/mock managers, or
    transient query errors so callers fall back cleanly to single-row lookups.
    """
    unique_pks = list(dict.fromkeys(task_pks))
    if len(unique_pks) <= 1 or not _can_use_deferred_task_lookup(task_cls):
        return None
    from django.db.models import QuerySet

    try:
        base = task_cls.objects.filter(pk__in=unique_pks)
        if not isinstance(base, QuerySet):
            return None
        defer_fn = getattr(command, "_defer_maintenance_scan_fields", None)
        selected = (
            defer_fn(base) if callable(defer_fn) else base.defer(*DEFERRED_MAINTENANCE_SCAN_FIELDS)
        )
        return {int(row.pk): row for row in selected}
    except Exception:
        return None


__all__ = [
    "BUILTIN_DATETIME",
    "CLAIM_DEFERRED_FIELDS",
    "CLAIM_UPDATE_FIELDS",
    "DB_BACKOFF_INITIAL_SECONDS",
    "DB_BACKOFF_MAX_SECONDS",
    "DEFAULT_CANCELLATION_INTERVAL_SECONDS",
    "DEFAULT_DRAIN_TIMEOUT_SECONDS",
    "DEFAULT_EXPIRY_SWEEP_INTERVAL_SECONDS",
    "DEFAULT_MARK_TASK_LOST",
    "DEFERRED_MAINTENANCE_SCAN_FIELDS",
    "InspectedExecutionCompletion",
    "LEASE_QUEUE_NAME_MAX_LENGTH",
    "MAX_DRAIN_TIMEOUT_SECONDS",
    "OwnedTask",
    "RAY_RECONNECT_INITIAL_DELAY_SECONDS",
    "RAY_RECONNECT_MAX_DELAY_SECONDS",
    "RayBackendQueueConfiguration",
    "RayJobQueueAffinity",
    "SHUTDOWN_WAIT_SLICE_SECONDS",
    "WORKER_ID_ALLOCATION_ATTEMPTS",
    "WorkerIdReservedByTaskError",
    "active_queue_task_counts",
    "can_prefetch_maintenance_page",
    "close_old_db_connections",
    "command_dep",
    "fenced_external_result_persistence",
    "get_task_deferred",
    "in_flight_task_count",
    "is_transient_db_error",
    "lease_model",
    "prefetch_maintenance_page",
    "prefetch_tasks_deferred",
    "task_model",
]
