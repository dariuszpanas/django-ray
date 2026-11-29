"""Race-safe task lifecycle transitions and attempt history."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from django.db import DEFAULT_DB_ALIAS, transaction
from django.tasks.signals import task_finished, task_started

from django_ray import __version__ as django_ray_version
from django_ray.execution_protocol import (
    SUPPORTED_EXECUTION_PROTOCOL_RANGE,
    ExecutionProtocolRange,
)
from django_ray.models import RayTaskExecution, TaskAttempt, TaskState
from django_ray.runtime.context import WorkflowRunIdentity
from django_ray.runtime.runtime_env import runtime_env_for_execution
from django_ray.tracing import LifecycleTraceEvent, emit_task_lifecycle_span
from django_ray.workflow.progress.summary import (
    WORKFLOW_PROGRESS_TERMINAL_STATES,
    WorkflowProgressDetailAvailability,
    WorkflowProgressSummaryError,
    WorkflowProgressTruncationReason,
    deserialize_workflow_progress_summary,
    serialize_workflow_progress_summary,
)

if TYPE_CHECKING:
    from collections.abc import Iterable


class LifecycleConflictError(Exception):
    """Raised when a transition's expected current state no longer matches."""


QUEUE_EXPIRED_ERROR = "Task expired before execution after exceeding its queued-wait deadline"


_LIFECYCLE_LOCK_FIELDS = (
    "pk",
    "state",
    "attempt_number",
    "execution_generation",
    "execution_protocol_version",
)
_ATTEMPT_ARCHIVE_READ_FIELDS = (
    "execution_protocol_version",
    "managed_with_django_ray_version",
    "executor_django_ray_version",
    "ray_target_key",
    "ray_job_id",
    "ray_address",
    "started_at",
    "finished_at",
    "error_message",
    "error_traceback",
    "result_data",
    "result_reference",
    "workflow_progress_summary_json",
    "workflow_run_id",
)
_RETRY_LOCK_FIELDS = (
    *_LIFECYCLE_LOCK_FIELDS,
    "workflow_run_id",
    "workflow_plan_fingerprint",
)
_RETRY_ACCEPTED_READ_FIELDS = (
    "task_id",
    "started_at",
    "finished_at",
    "error_message",
    "error_traceback",
    "result_data",
    "result_reference",
    "workflow_progress_summary_json",
    "queue_timeout_seconds",
    "ray_target_address",
    "ray_target_pool",
    "ray_target_key",
    "ray_job_id",
    "ray_address",
    "runtime_env_profile",
    "runtime_env_json",
    "runtime_env_hash",
    "execution_protocol_version",
    "managed_with_django_ray_version",
    "executor_django_ray_version",
)


class _ExecutorDjangoRayVersionUnset:
    """Typed sentinel for lifecycle calls without completion provenance."""

    __slots__ = ()


_EXECUTOR_DJANGO_RAY_VERSION_UNSET = _ExecutorDjangoRayVersionUnset()

_NOTIFICATION_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "id",
    "task_id",
    "callable_path",
    "queue_name",
    "priority",
    "run_after",
    "ray_target_address",
    "ray_target_pool",
    "state",
    "attempt_number",
    "execution_generation",
    "created_at",
    "started_at",
    "finished_at",
    "claimed_by_worker",
    "args_json",
    "kwargs_json",
    "input_reference",
    "result_data",
    "result_reference",
    "error_message",
    "error_traceback",
    "cancellation_status",
    "cancellation_error",
)
_QUEUED_CANCEL_METADATA_READ_FIELDS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *_ATTEMPT_ARCHIVE_READ_FIELDS,
            "task_id",
            "callable_path",
            "queue_name",
            "priority",
            "run_after",
            "ray_target_address",
            "ray_target_pool",
            "created_at",
            "claimed_by_worker",
            "cancellation_status",
        )
    )
)
_QUEUED_CANCEL_READ_FIELDS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *_ATTEMPT_ARCHIVE_READ_FIELDS,
            *(field for field in _NOTIFICATION_SNAPSHOT_FIELDS if field != "id"),
        )
    )
)


_INPUT_PAYLOAD_DEFERRED_FIELDS: tuple[str, ...] = ("args_json", "kwargs_json")
_START_TASK_DEFERRED_FIELDS: tuple[str, ...] = (
    "runtime_env_json",
    "workflow_plan_json",
    "progress_data",
    "result_data",
    "completion_data",
    "error_message",
    "error_traceback",
    "cancellation_error",
    "workflow_plan_selection",
    "workflow_progress_summary_json",
)
_EXPIRE_QUEUED_DEFERRED_FIELDS: tuple[str, ...] = (
    "runtime_env_json",
    "workflow_plan_json",
    "progress_data",
    "completion_data",
    "error_message",
    "error_traceback",
    "workflow_plan_selection",
    "workflow_progress_summary_json",
)
_RECORD_LOST_DEFERRED_FIELDS: tuple[str, ...] = (
    "runtime_env_json",
    "workflow_plan_json",
    "progress_data",
    "completion_data",
    "error_message",
    "workflow_plan_selection",
)
_CANCEL_TASK_DEFERRED_FIELDS: tuple[str, ...] = (
    "runtime_env_json",
    "workflow_plan_json",
    "progress_data",
    "completion_data",
    "workflow_plan_selection",
)
_SUCCEED_TASK_DEFERRED_FIELDS: tuple[str, ...] = (
    "runtime_env_json",
    "workflow_plan_json",
    "workflow_plan_selection",
    "progress_data",
    "completion_data",
    "result_data",
    "error_message",
    "error_traceback",
    "cancellation_error",
)
_RECORD_FAILURE_DEFERRED_FIELDS: tuple[str, ...] = (
    "workflow_plan_json",
    "workflow_plan_selection",
    "progress_data",
    "completion_data",
    "error_message",
    "error_traceback",
    "cancellation_error",
)


def _has_custom_task_signal_listeners(signal: Any, builtin_logger: Any) -> bool:
    """Return whether any receiver beyond Django's built-in logger listens to ``signal``."""
    if not signal.receivers:
        return False
    from django_ray.backends import RayTaskBackend

    live_receivers = getattr(signal, "_live_receivers", None)
    if callable(live_receivers):
        sync_receivers, async_receivers = cast(
            tuple[list[Any], list[Any]],
            live_receivers(RayTaskBackend),
        )
        return bool(async_receivers) or any(
            receiver is not builtin_logger for receiver in sync_receivers
        )
    return bool(signal.has_listeners(sender=RayTaskBackend))


def _has_custom_task_started_listeners() -> bool:
    """Return whether any receiver beyond Django's built-in logger listens to ``task_started``."""
    from django.tasks.signals import log_task_started

    return _has_custom_task_signal_listeners(task_started, log_task_started)


def _has_custom_task_finished_listeners() -> bool:
    """Return whether any receiver beyond Django's built-in logger listens to ``task_finished``."""
    from django.tasks.signals import log_task_finished

    return _has_custom_task_signal_listeners(task_finished, log_task_finished)


def _is_lifecycle_tracing_enabled() -> bool:
    """Return whether opt-in lifecycle tracing is active without touching the DB."""
    from django_ray.tracing import _resolve_lifecycle_coordinator

    coordinator = _resolve_lifecycle_coordinator()
    return bool(coordinator is not None and coordinator.config.enabled)


def _queued_cancel_read_fields() -> tuple[str, ...]:
    """Select the narrowest DB projection required for a ``QUEUED`` cancellation.

    Keep the ``FOR UPDATE`` lock projection minimal; scalar notification
    metadata is hydrated post-commit outside the row lock when needed.
    """
    if _has_custom_task_finished_listeners():
        return _QUEUED_CANCEL_READ_FIELDS
    if _is_lifecycle_tracing_enabled():
        return _QUEUED_CANCEL_METADATA_READ_FIELDS
    return _ATTEMPT_ARCHIVE_READ_FIELDS


def _capture_notification_snapshot(execution: RayTaskExecution) -> dict[str, Any]:
    """Capture already-loaded fields without triggering deferred DB queries."""
    raw = execution.__dict__
    snapshot: dict[str, Any] = {}
    for field_name in _NOTIFICATION_SNAPSHOT_FIELDS:
        if field_name in raw:
            snapshot[field_name] = raw[field_name]
    if "id" not in snapshot and execution.pk is not None:
        snapshot["id"] = execution.pk
    return snapshot


def _schedule_lifecycle_notification(
    event: LifecycleTraceEvent,
    execution: RayTaskExecution,
    *,
    using: str | None = None,
) -> None:
    """Schedule post-commit Django 6 task signal and optional tracing span."""
    db_alias = using or execution._state.db or DEFAULT_DB_ALIAS
    snapshot = _capture_notification_snapshot(execution)

    def _post_commit() -> None:
        needs_hydration = (
            snapshot.get("task_id") is None
            and snapshot.get("id") is not None
            and (
                (event == "started" and bool(task_started.receivers))
                or (event == "finished" and _has_custom_task_finished_listeners())
                or _is_lifecycle_tracing_enabled()
            )
        )
        if needs_hydration:
            try:
                scalar_meta = (
                    RayTaskExecution.objects.using(db_alias)
                    .filter(pk=snapshot["id"])
                    .values(
                        "task_id",
                        "callable_path",
                        "queue_name",
                        "priority",
                        "run_after",
                        "ray_target_address",
                        "ray_target_pool",
                        "created_at",
                        "claimed_by_worker",
                        "cancellation_status",
                    )
                    .first()
                )
                if scalar_meta is not None:
                    for key, value in scalar_meta.items():
                        snapshot.setdefault(key, value)
            except Exception:
                pass
        try:
            from django_ray.backends import (
                RayTaskBackend,
                _build_signal_task_result,
                _emit_task_signal,
            )

            task_result = _build_signal_task_result(snapshot)
            signal = task_started if event == "started" else task_finished
            _emit_task_signal(
                signal,
                sender=RayTaskBackend,
                task_result=task_result,
                event_name=event,
            )
        except Exception:
            pass
        try:
            trace_obj = SimpleNamespace(
                pk=snapshot.get("id"),
                id=snapshot.get("id"),
                task_id=snapshot.get("task_id"),
                queue_name=snapshot.get("queue_name"),
                state=snapshot.get("state"),
                attempt_number=snapshot.get("attempt_number", 1),
                execution_generation=snapshot.get("execution_generation", 0),
                cancellation_status=snapshot.get("cancellation_status"),
            )
            emit_task_lifecycle_span(event, trace_obj)
        except Exception:
            pass

    transaction.on_commit(_post_commit, using=db_alias)


def notify_task_started(
    execution: RayTaskExecution,
    *,
    using: str | None = None,
) -> None:
    """Schedule post-commit ``task_started`` signal and ``started`` trace span."""
    _schedule_lifecycle_notification("started", execution, using=using)


def notify_task_finished(
    execution: RayTaskExecution,
    *,
    using: str | None = None,
) -> None:
    """Schedule post-commit ``task_finished`` signal and ``finished`` trace span."""
    _schedule_lifecycle_notification("finished", execution, using=using)


def start_task(
    execution: RayTaskExecution | int,
    *,
    worker_id: str,
    started_at: datetime | None = None,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
    supported_protocols: ExecutionProtocolRange = SUPPORTED_EXECUTION_PROTOCOL_RANGE,
) -> bool:
    """Atomically transition a ``QUEUED`` task to ``RUNNING`` and emit ``task_started``."""
    execution_id = execution.pk if isinstance(execution, RayTaskExecution) else execution
    claim_now = started_at or datetime.now(UTC)
    filters: dict[str, Any] = {"pk": execution_id, "state": TaskState.QUEUED}
    if expected_attempt_number is not None:
        filters["attempt_number"] = expected_attempt_number
    if expected_execution_generation is not None:
        filters["execution_generation"] = expected_execution_generation

    defer_fields = (
        _START_TASK_DEFERRED_FIELDS
        if _has_custom_task_started_listeners()
        else (*_START_TASK_DEFERRED_FIELDS, *_INPUT_PAYLOAD_DEFERRED_FIELDS)
    )
    with transaction.atomic():
        current = (
            RayTaskExecution.objects.select_for_update()
            .filter(**filters)
            .defer(*defer_fields)
            .first()
        )
        if current is None:
            return False
        if not supported_protocols.supports(int(current.execution_protocol_version)):
            return False
        current.state = TaskState.RUNNING
        current.started_at = claim_now
        current.last_heartbeat_at = claim_now
        current.claimed_by_worker = worker_id
        current.managed_with_django_ray_version = django_ray_version
        current.execution_generation = int(current.execution_generation) + 1
        current.error_message = None
        current.error_traceback = None
        current.cancellation_status = None
        current.cancellation_error = None
        current.completion_data = None
        current.progress_data = None
        current.workflow_progress_summary_json = None
        current.workflow_run_id = None
        current.workflow_plan_selection = None
        promote_legacy_ray_target(current)
        current.ray_target_key = None
        current.ray_job_id = None
        current.ray_job_request_reference = None
        current.ray_address = None
        current.save(
            update_fields=[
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
            ]
        )
        if isinstance(execution, RayTaskExecution):
            execution.__dict__.update(current.__dict__)
        notify_task_started(current)
        return True


def _locked_execution(
    execution_id: int,
    *,
    fields: tuple[str, ...],
) -> RayTaskExecution | None:
    """Lock one row while selecting only the lifecycle fields this path needs."""
    try:
        return RayTaskExecution.objects.select_for_update().only(*fields).get(pk=execution_id)
    except RayTaskExecution.DoesNotExist:
        return None


def _load_locked_execution_fields(
    execution: RayTaskExecution,
    *,
    fields: tuple[str, ...],
) -> None:
    """Load one exact projection after this transaction has locked the row."""
    database = execution._state.db or "default"
    values = RayTaskExecution.objects.using(database).filter(pk=execution.pk).values(*fields).get()
    for field, value in values.items():
        setattr(execution, field, value)


def _refresh_queue_deadline(
    execution: RayTaskExecution,
    *,
    queued_at: datetime,
    run_after: datetime | None,
) -> None:
    """Give a newly queued attempt its full snapshotted wait budget."""
    if execution.queue_timeout_seconds is None:
        execution.queue_deadline_at = None
        return
    eligibility_at = max(queued_at, run_after) if run_after is not None else queued_at
    execution.queue_deadline_at = eligibility_at + timedelta(
        seconds=int(execution.queue_timeout_seconds)
    )


def promote_legacy_ray_target(execution: RayTaskExecution) -> bool:
    """Preserve an old Ray Job route without adopting Ray Core handle metadata.

    Call this while the execution row is locked and before clearing its mutable
    submission handle. A missing job ID identifies a never-submitted legacy row;
    submitted Ray Job IDs use Ray's package-owned ``raysubmit_`` prefix.
    Pooled executions (``ray_target_pool`` set) intentionally re-select from
    their target pool on each attempt and are never pinned to one address.
    """
    if execution.ray_target_address or getattr(execution, "ray_target_pool", None):
        return False
    address = execution.ray_address
    if not address or address == "auto":
        return False
    job_id = execution.ray_job_id
    if job_id and not str(job_id).startswith("raysubmit_"):
        return False
    execution.ray_target_address = address
    return True


class TaskCancellationRequestStatus(StrEnum):
    """Bounded result of requesting cancellation for one durable execution."""

    ACCEPTED = "ACCEPTED"
    ALREADY_REQUESTED = "ALREADY_REQUESTED"
    ALREADY_TERMINAL = "ALREADY_TERMINAL"
    COMPLETION_PENDING = "COMPLETION_PENDING"
    NOT_FOUND = "NOT_FOUND"
    STALE_ATTEMPT = "STALE_ATTEMPT"
    STALE_GENERATION = "STALE_GENERATION"
    UNSUPPORTED_PROTOCOL = "UNSUPPORTED_PROTOCOL"
    INVALID_STATE = "INVALID_STATE"


@dataclass(frozen=True)
class TaskCancellationRequestResult:
    """Stable cancellation-request result without authorization policy."""

    status: TaskCancellationRequestStatus
    execution_id: int
    state: str | None
    attempt_number: int | None
    execution_generation: int | None

    @property
    def accepted(self) -> bool:
        """Return whether this call owns the cancellation transition."""
        return self.status is TaskCancellationRequestStatus.ACCEPTED


class TaskRetryRequestStatus(StrEnum):
    """Bounded result of requesting one manual durable-task retry."""

    ACCEPTED = "ACCEPTED"
    NOT_RETRYABLE = "NOT_RETRYABLE"
    NOT_FOUND = "NOT_FOUND"
    STALE_ATTEMPT = "STALE_ATTEMPT"
    STALE_GENERATION = "STALE_GENERATION"
    STALE_WORKFLOW_IDENTITY = "STALE_WORKFLOW_IDENTITY"
    UNSUPPORTED_PROTOCOL = "UNSUPPORTED_PROTOCOL"


@dataclass(frozen=True)
class TaskRetryRequestResult:
    """Stable manual-retry result without authorization or execution payloads."""

    status: TaskRetryRequestStatus
    execution_id: int
    state: str | None
    attempt_number: int | None
    execution_generation: int | None

    @property
    def accepted(self) -> bool:
        """Return whether this call queued the replacement attempt."""
        return self.status is TaskRetryRequestStatus.ACCEPTED


def _canonical_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _attempt_workflow_progress_summary(execution: RayTaskExecution) -> str | None:
    """Return or derive one canonical terminal summary owned by this attempt."""
    if execution.workflow_run_id is None:
        return None
    serialized = execution.workflow_progress_summary_json
    if serialized is None:
        return None
    identity = WorkflowRunIdentity(
        task_execution_pk=execution.pk,
        attempt_number=execution.attempt_number,
        execution_generation=execution.execution_generation,
        run_id=str(execution.workflow_run_id),
    )
    try:
        summary = deserialize_workflow_progress_summary(
            serialized,
            expected_identity=identity,
        )
        canonical = serialize_workflow_progress_summary(summary, expected_identity=identity)
        if canonical != serialized:
            return None
        terminal_summary_matches = (
            summary["state"] == execution.state
            and summary["terminal"]["outcome"] == execution.state
        )
        if terminal_summary_matches:
            if summary["detail_revision"] is None or execution.finished_at is None:
                return cast(str, serialized)
            reported_finished_at = datetime.fromisoformat(
                summary["terminal"]["finished_at"][:-1] + "+00:00"
            )
            outer_finished_at = cast(datetime, execution.finished_at)
            if outer_finished_at.tzinfo is None:
                outer_finished_at = outer_finished_at.replace(tzinfo=UTC)
            if outer_finished_at.astimezone(UTC) <= reported_finished_at:
                return cast(str, serialized)
        if execution.state not in WORKFLOW_PROGRESS_TERMINAL_STATES:
            return None

        terminal_at = cast(datetime | None, execution.finished_at) or datetime.now(UTC)
        previous_updated_at = datetime.fromisoformat(
            summary["timestamps"]["updated_at"][:-1] + "+00:00"
        )
        if terminal_at.tzinfo is None:
            terminal_at = terminal_at.replace(tzinfo=UTC)
        terminal_at = max(terminal_at.astimezone(UTC), previous_updated_at)
        terminal_timestamp = _canonical_utc(terminal_at)
        previous_state = summary["state"]
        summary["summary_revision"] = int(summary["summary_revision"]) + 1
        summary["state"] = execution.state
        if execution.state == TaskState.SUCCEEDED:
            discovered = int(summary["node_counts"]["discovered"])
            summary["node_counts"].update(
                pending=0,
                running=0,
                succeeded=discovered,
                failed=0,
            )
            summary["progress_percent"] = 100.0
            detail = summary["detail"]
            if (
                previous_state != TaskState.SUCCEEDED
                and summary["detail_revision"] is not None
                and detail["availability"]
                in {
                    WorkflowProgressDetailAvailability.AVAILABLE.value,
                    WorkflowProgressDetailAvailability.TRUNCATED.value,
                }
            ):
                reasons = set(detail["truncation_reasons"])
                reasons.add(WorkflowProgressTruncationReason.TERMINAL_STATE_UNREPORTED.value)
                summary["detail"] = {
                    "availability": WorkflowProgressDetailAvailability.TRUNCATED.value,
                    "complete": False,
                    "truncation_reasons": sorted(reasons),
                }
        summary["timestamps"]["updated_at"] = terminal_timestamp
        summary["timestamps"]["finished_at"] = terminal_timestamp
        summary["terminal"] = {
            "outcome": execution.state,
            "finished_at": terminal_timestamp,
        }
        if summary["detail_revision"] is not None:
            summary["retention"]["detail_expires_at"] = _canonical_utc(
                terminal_at + timedelta(days=int(summary["retention"]["detail_days"]))
            )
        derived = serialize_workflow_progress_summary(summary, expected_identity=identity)
        execution.workflow_progress_summary_json = derived
        if execution.finished_at is None:
            execution.finished_at = terminal_at
        execution.save(update_fields=["workflow_progress_summary_json"])
        return derived
    except (OverflowError, WorkflowProgressSummaryError):
        return None


def _prepare_terminal_only_workflow_progress_summary(
    execution: RayTaskExecution,
) -> str | None:
    """Prepare one summary at the accepted durable success or failure transition."""
    if (
        execution.state not in {TaskState.SUCCEEDED, TaskState.FAILED}
        or execution.workflow_run_id is None
        or not isinstance(execution.workflow_plan_fingerprint, str)
        or execution.workflow_progress_summary_json is not None
        or not isinstance(execution.workflow_plan_json, str)
        or not isinstance(execution.workflow_plan_selection, str)
    ):
        return None

    try:
        from django_ray.conf.settings import get_settings
        from django_ray.workflow.plans import (
            PLAN_DOMAIN_SEPARATOR,
            PLAN_FORMAT,
            PLAN_FORMAT_VERSION,
            effective_plan_selection_reporting_policy,
            validate_plan_selection_manifest,
        )
        from django_ray.workflow.progress.publication import (
            prepare_terminal_only_workflow_progress_summary,
        )

        selection = validate_plan_selection_manifest(json.loads(execution.workflow_plan_selection))
        if effective_plan_selection_reporting_policy(selection) != "terminal_only":
            return None
        selected_strategy = selection["selected_strategy"]
        if not isinstance(selected_strategy, str):
            return None

        expected_fingerprint = (
            "sha256:"
            + hashlib.sha256(
                PLAN_DOMAIN_SEPARATOR + execution.workflow_plan_json.encode("utf-8")
            ).hexdigest()
        )
        if execution.workflow_plan_fingerprint != expected_fingerprint:
            return None

        plan = json.loads(execution.workflow_plan_json)
        if (
            not isinstance(plan, dict)
            or plan.get("plan_format") != PLAN_FORMAT
            or plan.get("plan_format_version") != PLAN_FORMAT_VERSION
        ):
            return None
        nodes = plan.get("nodes")
        edges = plan.get("edges")
        if not isinstance(nodes, list) or not isinstance(edges, list):
            return None
        snapshot = plan.get("snapshot")
        if isinstance(snapshot, dict):
            declared_nodes = snapshot.get("observed_node_count")
            declared_edges = snapshot.get("observed_edge_count")
        else:
            declared_nodes = None
            declared_edges = None
        if (
            type(declared_nodes) is not int
            or declared_nodes < 0
            or type(declared_edges) is not int
            or declared_edges < 0
        ):
            declared_nodes = len(nodes)
            declared_edges = len(edges)

        finished_at = execution.finished_at or datetime.now(UTC)
        started_at = execution.started_at or finished_at
        if started_at > finished_at:
            started_at = finished_at
        identity = WorkflowRunIdentity(
            task_execution_pk=execution.pk,
            attempt_number=execution.attempt_number,
            execution_generation=execution.execution_generation,
            run_id=str(execution.workflow_run_id),
        )
        summary = prepare_terminal_only_workflow_progress_summary(
            identity,
            plan_fingerprint=execution.workflow_plan_fingerprint,
            selected_strategy=selected_strategy,
            declared_node_count=declared_nodes,
            declared_edge_count=declared_edges,
            outcome=execution.state,
            started_at=started_at.timestamp(),
            finished_at=finished_at.timestamp(),
            detail_days=int(get_settings().get("WORKFLOW_PROGRESS_DETAIL_RETENTION_DAYS", 7)),
        )
        return serialize_workflow_progress_summary(
            summary,
            expected_identity=identity,
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:
        return None


def _persist_terminal_only_workflow_progress_summary(
    execution: RayTaskExecution,
    *,
    serialized_summary: str,
    attempt_number: int,
    execution_generation: int,
    run_id: str,
    outcome: str,
    retain_as_current: bool,
) -> bool:
    """Attach one logical summary without weakening the core lifecycle write."""
    try:
        with transaction.atomic():
            archived = TaskAttempt.objects.filter(
                execution_id=execution.pk,
                attempt_number=attempt_number,
                state=outcome,
                workflow_progress_summary_json__isnull=True,
            ).update(workflow_progress_summary_json=serialized_summary)
            if archived != 1:
                raise RuntimeError("terminal-only attempt summary fence was rejected")
            if retain_as_current:
                current = RayTaskExecution.objects.filter(
                    pk=execution.pk,
                    state=outcome,
                    attempt_number=attempt_number,
                    execution_generation=execution_generation,
                    workflow_run_id=run_id,
                    workflow_progress_summary_json__isnull=True,
                ).update(workflow_progress_summary_json=serialized_summary)
                if current != 1:
                    raise RuntimeError("terminal-only current summary fence was rejected")
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:
        return False
    if retain_as_current:
        execution.workflow_progress_summary_json = serialized_summary
    return True


def _record_attempt(execution: RayTaskExecution) -> None:
    """Persist the current execution snapshot before it is overwritten."""
    defaults = {
        "execution_generation": execution.execution_generation,
        "execution_protocol_version": execution.execution_protocol_version,
        "managed_with_django_ray_version": execution.managed_with_django_ray_version,
        "executor_django_ray_version": execution.executor_django_ray_version,
        "ray_target_key": execution.ray_target_key,
        "ray_job_id": execution.ray_job_id,
        "ray_address": execution.ray_address,
        "state": execution.state,
        "started_at": execution.started_at,
        "finished_at": execution.finished_at,
        "error_message": execution.error_message,
        "error_traceback": execution.error_traceback,
        "result_data": execution.result_data,
        "result_reference": execution.result_reference,
    }
    workflow_progress_summary = _attempt_workflow_progress_summary(execution)
    from django_ray.workflow.progress.storage import (
        stamp_workflow_progress_detail_expiry_locked,
    )

    stamp_workflow_progress_detail_expiry_locked(
        execution,
        workflow_progress_summary,
    )
    if workflow_progress_summary is not None:
        defaults["workflow_progress_summary_json"] = workflow_progress_summary
    TaskAttempt.objects.only("pk", "created_at").update_or_create(
        execution=execution,
        attempt_number=execution.attempt_number,
        defaults=defaults,
    )


def _request_task_cancellation(
    execution_id: int,
    *,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
    supported_protocols: ExecutionProtocolRange,
) -> TaskCancellationRequestResult:
    """Request cancellation under the durable execution row lock.

    Authorization belongs to the caller. A queued execution is cancelled and
    archived immediately. A running execution moves to ``CANCELLING`` so its
    worker can request best-effort backend interruption and finalize it. The
    request is rejected as ``COMPLETION_PENDING`` when the Ray Job entrypoint
    has already published its terminal envelope for worker reconciliation. The
    optional attempt and generation fences prevent a stale caller from
    controlling either a replacement attempt or a replacement execution.
    """
    with transaction.atomic():
        current = _locked_execution(execution_id, fields=_LIFECYCLE_LOCK_FIELDS)
        if current is None:
            return TaskCancellationRequestResult(
                status=TaskCancellationRequestStatus.NOT_FOUND,
                execution_id=execution_id,
                state=None,
                attempt_number=None,
                execution_generation=None,
            )

        state = str(current.state)
        attempt_number = int(current.attempt_number)
        generation = int(current.execution_generation)
        if expected_attempt_number is not None and attempt_number != expected_attempt_number:
            return TaskCancellationRequestResult(
                status=TaskCancellationRequestStatus.STALE_ATTEMPT,
                execution_id=execution_id,
                state=state,
                attempt_number=attempt_number,
                execution_generation=generation,
            )
        if (
            expected_execution_generation is not None
            and generation != expected_execution_generation
        ):
            return TaskCancellationRequestResult(
                status=TaskCancellationRequestStatus.STALE_GENERATION,
                execution_id=execution_id,
                state=state,
                attempt_number=attempt_number,
                execution_generation=generation,
            )

        if not supported_protocols.supports(int(current.execution_protocol_version)):
            return TaskCancellationRequestResult(
                status=TaskCancellationRequestStatus.UNSUPPORTED_PROTOCOL,
                execution_id=execution_id,
                state=state,
                attempt_number=attempt_number,
                execution_generation=generation,
            )

        if current.state == TaskState.QUEUED:
            _load_locked_execution_fields(current, fields=_queued_cancel_read_fields())
            current.state = TaskState.CANCELLED
            current.finished_at = datetime.now(UTC)
            _record_attempt(current)
            current.save(update_fields=["state", "finished_at"])
            notify_task_finished(current)
            return TaskCancellationRequestResult(
                status=TaskCancellationRequestStatus.ACCEPTED,
                execution_id=execution_id,
                state=TaskState.CANCELLED,
                attempt_number=attempt_number,
                execution_generation=generation,
            )

        if current.state == TaskState.RUNNING:
            database = current._state.db or "default"
            completion_pending = (
                RayTaskExecution.objects.using(database)
                .filter(
                    pk=execution_id,
                    completion_data__isnull=False,
                )
                .exists()
            )
            if completion_pending:
                return TaskCancellationRequestResult(
                    status=TaskCancellationRequestStatus.COMPLETION_PENDING,
                    execution_id=execution_id,
                    state=TaskState.RUNNING,
                    attempt_number=attempt_number,
                    execution_generation=generation,
                )
            current.state = TaskState.CANCELLING
            current.save(update_fields=["state"])
            return TaskCancellationRequestResult(
                status=TaskCancellationRequestStatus.ACCEPTED,
                execution_id=execution_id,
                state=TaskState.CANCELLING,
                attempt_number=attempt_number,
                execution_generation=generation,
            )

        if current.state == TaskState.CANCELLING:
            status = TaskCancellationRequestStatus.ALREADY_REQUESTED
        elif current.state in {
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.LOST,
            TaskState.EXPIRED,
        }:
            status = TaskCancellationRequestStatus.ALREADY_TERMINAL
        else:
            status = TaskCancellationRequestStatus.INVALID_STATE
        return TaskCancellationRequestResult(
            status=status,
            execution_id=execution_id,
            state=state,
            attempt_number=attempt_number,
            execution_generation=generation,
        )


def request_task_cancellation(
    execution_id: int,
    *,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
) -> TaskCancellationRequestResult:
    """Request cancellation under the package execution-protocol boundary."""
    return _request_task_cancellation(
        execution_id,
        expected_attempt_number=expected_attempt_number,
        expected_execution_generation=expected_execution_generation,
        supported_protocols=SUPPORTED_EXECUTION_PROTOCOL_RANGE,
    )


def _request_task_retry(
    execution: RayTaskExecution | int,
    *,
    allowed_states: Iterable[str] = (
        TaskState.FAILED,
        TaskState.CANCELLED,
        TaskState.LOST,
        TaskState.EXPIRED,
    ),
    next_attempt_at: Any | None = None,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
    expected_workflow_identity: tuple[str | None, str | None] | None = None,
    supported_protocols: ExecutionProtocolRange,
) -> tuple[TaskRetryRequestResult, RayTaskExecution | None]:
    """Apply one retry request and retain its bounded transition outcome."""
    execution_id = execution.pk if isinstance(execution, RayTaskExecution) else execution
    allowed = tuple(allowed_states)
    with transaction.atomic():
        current = _locked_execution(execution_id, fields=_RETRY_LOCK_FIELDS)
        if current is None:
            return (
                TaskRetryRequestResult(
                    status=TaskRetryRequestStatus.NOT_FOUND,
                    execution_id=execution_id,
                    state=None,
                    attempt_number=None,
                    execution_generation=None,
                ),
                None,
            )
        state = str(current.state)
        attempt_number = int(current.attempt_number)
        generation = int(current.execution_generation)
        if expected_attempt_number is not None and attempt_number != expected_attempt_number:
            return (
                TaskRetryRequestResult(
                    status=TaskRetryRequestStatus.STALE_ATTEMPT,
                    execution_id=execution_id,
                    state=state,
                    attempt_number=attempt_number,
                    execution_generation=generation,
                ),
                None,
            )
        if expected_execution_generation is not None and generation != (
            expected_execution_generation
        ):
            return (
                TaskRetryRequestResult(
                    status=TaskRetryRequestStatus.STALE_GENERATION,
                    execution_id=execution_id,
                    state=state,
                    attempt_number=attempt_number,
                    execution_generation=generation,
                ),
                None,
            )
        if expected_workflow_identity is not None:
            current_workflow_identity = (
                str(current.workflow_run_id) if current.workflow_run_id is not None else None,
                (
                    str(current.workflow_plan_fingerprint)
                    if current.workflow_plan_fingerprint is not None
                    else None
                ),
            )
        else:
            current_workflow_identity = None
        if current_workflow_identity != expected_workflow_identity:
            return (
                TaskRetryRequestResult(
                    status=TaskRetryRequestStatus.STALE_WORKFLOW_IDENTITY,
                    execution_id=execution_id,
                    state=state,
                    attempt_number=attempt_number,
                    execution_generation=generation,
                ),
                None,
            )
        if not supported_protocols.supports(int(current.execution_protocol_version)):
            return (
                TaskRetryRequestResult(
                    status=TaskRetryRequestStatus.UNSUPPORTED_PROTOCOL,
                    execution_id=execution_id,
                    state=state,
                    attempt_number=attempt_number,
                    execution_generation=generation,
                ),
                None,
            )
        if current.state not in allowed:
            return (
                TaskRetryRequestResult(
                    status=TaskRetryRequestStatus.NOT_RETRYABLE,
                    execution_id=execution_id,
                    state=state,
                    attempt_number=attempt_number,
                    execution_generation=generation,
                ),
                None,
            )
        _load_locked_execution_fields(current, fields=_RETRY_ACCEPTED_READ_FIELDS)
        runtime_env_for_execution(current)
        _record_attempt(current)
        current.state = TaskState.QUEUED
        current.attempt_number = attempt_number + 1
        current.execution_generation = generation + 1
        current.run_after = next_attempt_at
        _refresh_queue_deadline(
            current,
            queued_at=datetime.now(UTC),
            run_after=next_attempt_at,
        )
        current.result_data = None
        current.result_reference = None
        current.progress_data = None
        current.workflow_progress_summary_json = None
        current.workflow_run_id = None
        current.workflow_plan_selection = None
        current.completion_data = None
        current.error_message = None
        current.error_traceback = None
        current.started_at = None
        current.finished_at = None
        current.last_heartbeat_at = None
        current.claimed_by_worker = None
        current.managed_with_django_ray_version = None
        current.executor_django_ray_version = None
        promote_legacy_ray_target(current)
        current.ray_target_key = None
        current.ray_job_id = None
        current.ray_job_request_reference = None
        current.ray_address = None
        current.cancellation_status = None
        current.cancellation_error = None
        current.save(
            update_fields=[
                "state",
                "attempt_number",
                "execution_generation",
                "run_after",
                "queue_deadline_at",
                "result_data",
                "result_reference",
                "progress_data",
                "workflow_progress_summary_json",
                "workflow_run_id",
                "workflow_plan_selection",
                "completion_data",
                "error_message",
                "error_traceback",
                "started_at",
                "finished_at",
                "last_heartbeat_at",
                "claimed_by_worker",
                "managed_with_django_ray_version",
                "executor_django_ray_version",
                "ray_target_key",
                "ray_job_id",
                "ray_job_request_reference",
                "ray_target_address",
                "ray_address",
                "cancellation_status",
                "cancellation_error",
            ]
        )
        return (
            TaskRetryRequestResult(
                status=TaskRetryRequestStatus.ACCEPTED,
                execution_id=execution_id,
                state=TaskState.QUEUED,
                attempt_number=int(current.attempt_number),
                execution_generation=int(current.execution_generation),
            ),
            current,
        )


def request_task_retry(
    execution: RayTaskExecution | int,
    *,
    allowed_states: Iterable[str] = (
        TaskState.FAILED,
        TaskState.CANCELLED,
        TaskState.LOST,
        TaskState.EXPIRED,
    ),
    next_attempt_at: Any | None = None,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
    expected_workflow_identity: tuple[str | None, str | None] | None = None,
) -> TaskRetryRequestResult:
    """Request a retry and return a bounded reason for the locked outcome.

    Authorization belongs to the caller. The optional attempt, generation, and
    workflow identity fences distinguish a stale request from a current row that
    is not retryable. RuntimeEnv verification failures remain exceptions so an
    adapter can map them to one fixed redaction-safe response.
    """
    result, _execution = _request_task_retry(
        execution,
        allowed_states=allowed_states,
        next_attempt_at=next_attempt_at,
        expected_attempt_number=expected_attempt_number,
        expected_execution_generation=expected_execution_generation,
        expected_workflow_identity=expected_workflow_identity,
        supported_protocols=SUPPORTED_EXECUTION_PROTOCOL_RANGE,
    )
    return result


def retry_task(
    execution: RayTaskExecution | int,
    *,
    allowed_states: Iterable[str] = (
        TaskState.FAILED,
        TaskState.CANCELLED,
        TaskState.LOST,
        TaskState.EXPIRED,
    ),
    next_attempt_at: Any | None = None,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
    expected_workflow_identity: tuple[str | None, str | None] | None = None,
) -> RayTaskExecution | None:
    """Queue a failed execution while retaining the historical return contract.

    The row lock makes retries from the admin, API, and workers mutually
    exclusive. ``None`` means another transition won the race, the current
    state is not retryable, or an optional attempt/generation/workflow fence
    is stale. New adapters that need the bounded rejection reason should use
    :func:`request_task_retry`. The workflow identity tuple contains the run
    ID followed by the plan fingerprint; pass ``(None, None)`` to fence an
    execution that has no workflow identity.
    """
    _result, retried = _request_task_retry(
        execution,
        allowed_states=allowed_states,
        next_attempt_at=next_attempt_at,
        expected_attempt_number=expected_attempt_number,
        expected_execution_generation=expected_execution_generation,
        expected_workflow_identity=expected_workflow_identity,
        supported_protocols=SUPPORTED_EXECUTION_PROTOCOL_RANGE,
    )
    return retried


def record_failure(
    execution: RayTaskExecution,
    *,
    error_message: str,
    error_traceback: str | None = None,
    retry: bool,
    next_attempt_at: Any | None = None,
    expected_ray_job_id: str | None = None,
    expected_claimed_by_worker: str | None = None,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
    expected_completion_data: str | None = None,
    require_completion_data_match: bool = False,
    cancellation_status: str | None = None,
    cancellation_error: str | None = None,
    supported_protocols: ExecutionProtocolRange = SUPPORTED_EXECUTION_PROTOCOL_RANGE,
    _executor_django_ray_version: str | None | _ExecutorDjangoRayVersionUnset = (
        _EXECUTOR_DJANGO_RAY_VERSION_UNSET
    ),
) -> bool:
    """Persist a failure and optionally queue the next attempt atomically."""
    with transaction.atomic():
        filters: dict[str, Any] = {"pk": execution.pk, "state": TaskState.RUNNING}
        if expected_ray_job_id is not None:
            filters["ray_job_id"] = expected_ray_job_id
        if expected_claimed_by_worker is not None:
            filters["claimed_by_worker"] = expected_claimed_by_worker
        if expected_attempt_number is not None:
            filters["attempt_number"] = expected_attempt_number
        if expected_execution_generation is not None:
            filters["execution_generation"] = expected_execution_generation
        if require_completion_data_match:
            filters["completion_data"] = expected_completion_data
        defer_fields = _RECORD_FAILURE_DEFERRED_FIELDS
        if not retry:
            defer_fields = (*defer_fields, "runtime_env_json")
        if retry or not _has_custom_task_finished_listeners():
            defer_fields = (*defer_fields, *_INPUT_PAYLOAD_DEFERRED_FIELDS)
        current = (
            RayTaskExecution.objects.select_for_update()
            .filter(**filters)
            .defer(*defer_fields)
            .first()
        )
        if current is None:
            return False
        if not supported_protocols.supports(int(current.execution_protocol_version)):
            return False
        if retry:
            runtime_env_for_execution(current)

        if isinstance(_executor_django_ray_version, str):
            current.executor_django_ray_version = _executor_django_ray_version
        current.error_message = error_message
        current.error_traceback = error_traceback
        current.cancellation_status = cancellation_status
        current.cancellation_error = cancellation_error
        current.finished_at = datetime.now(UTC)
        current.state = TaskState.FAILED
        terminal_only_summary = _prepare_terminal_only_workflow_progress_summary(current)
        terminal_attempt_number = int(current.attempt_number)
        terminal_execution_generation = int(current.execution_generation)
        terminal_run_id = str(current.workflow_run_id)
        _record_attempt(current)
        if retry:
            current.state = TaskState.QUEUED
            current.attempt_number = int(current.attempt_number) + 1
            current.execution_generation = int(current.execution_generation) + 1
            current.run_after = next_attempt_at
            _refresh_queue_deadline(
                current,
                queued_at=datetime.now(UTC),
                run_after=next_attempt_at,
            )
            promote_legacy_ray_target(current)
            current.started_at = None
            current.finished_at = None
            current.last_heartbeat_at = None
            current.claimed_by_worker = None
            current.managed_with_django_ray_version = None
            current.executor_django_ray_version = None
            current.ray_target_key = None
            current.ray_job_id = None
            current.ray_job_request_reference = None
            current.ray_address = None
            current.result_data = None
            current.result_reference = None
            current.progress_data = None
            current.workflow_progress_summary_json = None
            current.workflow_run_id = None
            current.workflow_plan_selection = None
            current.completion_data = None
            current.error_message = None
            current.error_traceback = None
            current.cancellation_status = None
            current.cancellation_error = None
            save_fields = [
                "state",
                "attempt_number",
                "execution_generation",
                "run_after",
                "queue_deadline_at",
                "error_message",
                "error_traceback",
                "cancellation_status",
                "cancellation_error",
                "started_at",
                "finished_at",
                "last_heartbeat_at",
                "claimed_by_worker",
                "managed_with_django_ray_version",
                "executor_django_ray_version",
                "ray_target_key",
                "ray_job_id",
                "ray_job_request_reference",
                "ray_target_address",
                "ray_address",
                "result_data",
                "result_reference",
                "progress_data",
                "workflow_progress_summary_json",
                "workflow_run_id",
                "workflow_plan_selection",
                "completion_data",
            ]
        else:
            current.state = TaskState.FAILED
            save_fields = [
                "state",
                "finished_at",
                "error_message",
                "error_traceback",
                "cancellation_status",
                "cancellation_error",
                "executor_django_ray_version",
                "workflow_progress_summary_json",
            ]
        current.save(update_fields=save_fields)
        if terminal_only_summary is not None:
            _persist_terminal_only_workflow_progress_summary(
                current,
                serialized_summary=terminal_only_summary,
                attempt_number=terminal_attempt_number,
                execution_generation=terminal_execution_generation,
                run_id=terminal_run_id,
                outcome=TaskState.FAILED,
                retain_as_current=not retry,
            )
        execution.__dict__.update(current.__dict__)
        if not retry:
            notify_task_finished(current)
        return True


def expire_queued_tasks(
    queue_names: Iterable[str],
    *,
    now: datetime,
    limit: int = 100,
    supported_protocols: ExecutionProtocolRange = SUPPORTED_EXECUTION_PROTOCOL_RANGE,
) -> tuple[int, ...]:
    """Terminalize one bounded locked batch whose queue deadline is due."""
    if limit <= 0:
        return ()
    defer_fields = (
        _EXPIRE_QUEUED_DEFERRED_FIELDS
        if _has_custom_task_finished_listeners()
        else (*_EXPIRE_QUEUED_DEFERRED_FIELDS, *_INPUT_PAYLOAD_DEFERRED_FIELDS)
    )
    with transaction.atomic():
        candidates = (
            RayTaskExecution.objects.select_for_update(skip_locked=True)
            .filter(
                state=TaskState.QUEUED,
                queue_name__in=tuple(queue_names),
                queue_deadline_at__isnull=False,
                queue_deadline_at__lte=now,
                execution_protocol_version__gte=supported_protocols.minimum,
                execution_protocol_version__lte=supported_protocols.maximum,
            )
            .defer(*defer_fields)
        )
        rows = list(candidates.order_by("queue_deadline_at", "pk")[:limit])
        expired: list[int] = []
        for current in rows:
            current.state = TaskState.EXPIRED
            current.finished_at = now
            current.error_message = QUEUE_EXPIRED_ERROR
            current.error_traceback = None
            _record_attempt(current)
            if current.pk is not None:
                expired.append(current.pk)
        if len(rows) == 1:
            rows[0].save(update_fields=["state", "finished_at", "error_message", "error_traceback"])
        elif rows:
            RayTaskExecution.objects.bulk_update(
                rows,
                ["state", "finished_at", "error_message", "error_traceback"],
            )
        for current in rows:
            notify_task_finished(current)
        return tuple(expired)


def record_lost(
    execution: RayTaskExecution,
    *,
    error_message: str,
    expected_completion_data: str | None = None,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
    supported_protocols: ExecutionProtocolRange = SUPPORTED_EXECUTION_PROTOCOL_RANGE,
) -> bool:
    """Persist a LOST transition and its bounded terminal attempt summary."""
    filters: dict[str, Any] = {
        "pk": execution.pk,
        "state": TaskState.RUNNING,
        # LOST recovery is based on an observed lack of activity. Revalidate
        # that exact observation after acquiring the row lock so a stale
        # detector cannot overwrite a concurrent heartbeat or orphan adoption.
        "claimed_by_worker": execution.claimed_by_worker,
        "ray_job_id": execution.ray_job_id,
        "last_heartbeat_at": execution.last_heartbeat_at,
        "completion_data": expected_completion_data,
    }
    if expected_attempt_number is not None:
        filters["attempt_number"] = expected_attempt_number
    if expected_execution_generation is not None:
        filters["execution_generation"] = expected_execution_generation
    defer_fields = (
        _RECORD_LOST_DEFERRED_FIELDS
        if _has_custom_task_finished_listeners()
        else (*_RECORD_LOST_DEFERRED_FIELDS, *_INPUT_PAYLOAD_DEFERRED_FIELDS, "cancellation_error")
    )
    with transaction.atomic():
        current = (
            RayTaskExecution.objects.select_for_update()
            .filter(**filters)
            .defer(*defer_fields)
            .first()
        )
        if current is None:
            return False
        if not supported_protocols.supports(int(current.execution_protocol_version)):
            return False
        current.state = TaskState.LOST
        current.finished_at = datetime.now(UTC)
        current.error_message = error_message
        _record_attempt(current)
        current.save(update_fields=["state", "finished_at", "error_message"])
        execution.__dict__.update(current.__dict__)
        notify_task_finished(current)
        return True


def result_reference_fence(
    reference: str,
    *,
    using: str = DEFAULT_DB_ALIAS,
):
    """Coordinate concurrent result publication and retention purge per reference.

    Holds a process-local re-entrant lock and, on PostgreSQL, a database
    advisory lock keyed by the canonical reference so workers publishing a
    deduplicated blob and purgers reclaiming aged blobs cannot interleave
    deletion with live row persistence.
    """
    from contextlib import contextmanager

    from django.db import connections

    from django_ray.result_storage import _in_process_result_reference_lock

    @contextmanager
    def _fence():
        with _in_process_result_reference_lock(reference) as (key1, key2):
            conn = connections[using]
            if getattr(conn, "vendor", None) == "postgresql":
                if not conn.in_atomic_block:
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT pg_advisory_lock(%s, %s)", [key1, key2])
                    try:
                        yield
                    finally:
                        try:
                            with conn.cursor() as cursor:
                                cursor.execute("SELECT pg_advisory_unlock(%s, %s)", [key1, key2])
                        except Exception:
                            pass
                else:
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [key1, key2])
                    yield
            else:
                yield

    return _fence()


def succeed_task(
    execution: RayTaskExecution,
    *,
    result_data: str | None,
    result_reference: str | None,
    expected_ray_job_id: str | None = None,
    expected_claimed_by_worker: str | None = None,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
    expected_completion_data: str | None = None,
    require_completion_data_match: bool = False,
    supported_protocols: ExecutionProtocolRange = SUPPORTED_EXECUTION_PROTOCOL_RANGE,
    _executor_django_ray_version: str | None | _ExecutorDjangoRayVersionUnset = (
        _EXECUTOR_DJANGO_RAY_VERSION_UNSET
    ),
) -> bool:
    """Persist a successful terminal transition with stale-write protection."""
    filters: dict[str, Any] = {"pk": execution.pk, "state": TaskState.RUNNING}
    if expected_ray_job_id is not None:
        filters["ray_job_id"] = expected_ray_job_id
    if expected_claimed_by_worker is not None:
        filters["claimed_by_worker"] = expected_claimed_by_worker
    if expected_attempt_number is not None:
        filters["attempt_number"] = expected_attempt_number
    if expected_execution_generation is not None:
        filters["execution_generation"] = expected_execution_generation
    if require_completion_data_match:
        filters["completion_data"] = expected_completion_data
    from contextlib import nullcontext

    from django_ray.result_storage import is_external_result_reference

    db_alias = execution._state.db or DEFAULT_DB_ALIAS
    fence_ctx = (
        result_reference_fence(result_reference, using=db_alias)
        if isinstance(result_reference, str) and is_external_result_reference(result_reference)
        else nullcontext()
    )
    defer_fields = (
        _SUCCEED_TASK_DEFERRED_FIELDS
        if _has_custom_task_finished_listeners()
        else (*_SUCCEED_TASK_DEFERRED_FIELDS, *_INPUT_PAYLOAD_DEFERRED_FIELDS)
    )
    with fence_ctx, transaction.atomic(using=db_alias):
        current = (
            RayTaskExecution.objects.using(db_alias)
            .select_for_update()
            .filter(**filters)
            .defer(*defer_fields)
            .first()
        )
        if current is None:
            return False
        if not supported_protocols.supports(int(current.execution_protocol_version)):
            return False
        if isinstance(_executor_django_ray_version, str):
            current.executor_django_ray_version = _executor_django_ray_version
        current.state = TaskState.SUCCEEDED
        current.finished_at = datetime.now(UTC)
        current.result_data = result_data
        current.result_reference = result_reference
        current.error_message = None
        current.error_traceback = None
        terminal_only_summary = _prepare_terminal_only_workflow_progress_summary(current)
        terminal_attempt_number = int(current.attempt_number)
        terminal_execution_generation = int(current.execution_generation)
        terminal_run_id = str(current.workflow_run_id)
        _record_attempt(current)
        current.save(
            update_fields=[
                "state",
                "finished_at",
                "result_data",
                "result_reference",
                "error_message",
                "error_traceback",
                "executor_django_ray_version",
                "workflow_progress_summary_json",
            ]
        )
        if terminal_only_summary is not None:
            _persist_terminal_only_workflow_progress_summary(
                current,
                serialized_summary=terminal_only_summary,
                attempt_number=terminal_attempt_number,
                execution_generation=terminal_execution_generation,
                run_id=terminal_run_id,
                outcome=TaskState.SUCCEEDED,
                retain_as_current=True,
            )
        execution.__dict__.update(current.__dict__)
        notify_task_finished(current)
        return True


def cancel_task(
    execution: RayTaskExecution,
    *,
    expected_worker_id: str | None = None,
    expected_ray_job_id: str | None = None,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
    allowed_states: Iterable[str] = (TaskState.CANCELLING,),
    expected_completion_data: str | None = None,
    require_completion_data_match: bool = False,
    cancellation_status: str | None = None,
    cancellation_error: str | None = None,
    supported_protocols: ExecutionProtocolRange = SUPPORTED_EXECUTION_PROTOCOL_RANGE,
) -> bool:
    """Finalize a cancellation and preserve the cancelled attempt."""
    with transaction.atomic():
        filters: dict[str, Any] = {
            "pk": execution.pk,
            "state__in": tuple(allowed_states),
        }
        if expected_worker_id is not None:
            filters["claimed_by_worker"] = expected_worker_id
        if expected_ray_job_id is not None:
            filters["ray_job_id"] = expected_ray_job_id
        if expected_attempt_number is not None:
            filters["attempt_number"] = expected_attempt_number
        if expected_execution_generation is not None:
            filters["execution_generation"] = expected_execution_generation
        if require_completion_data_match:
            filters["completion_data"] = expected_completion_data
        defer_fields = (
            _CANCEL_TASK_DEFERRED_FIELDS
            if _has_custom_task_finished_listeners()
            else (*_CANCEL_TASK_DEFERRED_FIELDS, *_INPUT_PAYLOAD_DEFERRED_FIELDS)
        )
        current = (
            RayTaskExecution.objects.select_for_update()
            .filter(**filters)
            .defer(*defer_fields)
            .first()
        )
        if current is None:
            return False
        if not supported_protocols.supports(int(current.execution_protocol_version)):
            return False
        current.state = TaskState.CANCELLED
        current.finished_at = datetime.now(UTC)
        if cancellation_status is not None:
            current.cancellation_status = cancellation_status
        if cancellation_error is not None or cancellation_status is not None:
            current.cancellation_error = cancellation_error
        _record_attempt(current)
        current.save(
            update_fields=[
                "state",
                "finished_at",
                "cancellation_status",
                "cancellation_error",
            ]
        )
        execution.__dict__.update(current.__dict__)
        notify_task_finished(current)
        return True
