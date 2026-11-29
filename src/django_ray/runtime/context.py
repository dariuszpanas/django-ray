"""Execution context shared by durable tasks and nested workflows."""

from __future__ import annotations

import json
import math
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from django_ray.workflow.progress.limits import (
    WORKFLOW_PROGRESS_LIMITS_V1,
    WorkflowProgressLimits,
)

if TYPE_CHECKING:
    from datetime import datetime

    from django_ray.execution_codec import ExecutionIdentity

WORKFLOW_PROGRESS_SCHEMA_VERSION = 2
WORKFLOW_RUN_IDENTITY_SCHEMA_VERSION = 1
WORKFLOW_INVOCATION_IDENTITY_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class DurableTaskContext:
    """Identity inherited by workflows running inside one durable task."""

    task_pk: int
    attempt_number: int | None = None
    execution_generation: int | None = None
    runtime_env_profile: str | None = None
    runtime_env_hash: str = ""
    runtime_env_plan_identity: dict[str, Any] | None = None
    ray_job_driver: bool = False
    compiled_graph_submission_transport: str | None = None
    task_id: str | None = None
    execution_protocol_version: int | None = None
    strict_execution_request: bool = False
    read_only_replay: bool = False
    queue_name: str | None = None
    priority: int | None = None
    run_after: datetime | None = None
    backend_alias: str | None = None


@dataclass(frozen=True)
class WorkflowRunIdentity:
    """Immutable identity for one workflow run in a durable task execution."""

    task_execution_pk: int
    attempt_number: int
    execution_generation: int
    run_id: str

    @classmethod
    def create(cls, task_context: DurableTaskContext) -> WorkflowRunIdentity | None:
        """Create an unclaimed compatibility identity when context is fenceable.

        Fresh durable ownership is allocated by ``allocate_workflow_run()``. A value
        returned here cannot bootstrap ownership through the reclaim-only claim API.
        """
        if (
            task_context.read_only_replay
            or task_context.attempt_number is None
            or task_context.execution_generation is None
        ):
            return None
        return cls(
            task_execution_pk=task_context.task_pk,
            attempt_number=task_context.attempt_number,
            execution_generation=task_context.execution_generation,
            run_id=str(uuid4()),
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the versioned JSON representation stored with snapshots."""
        return {
            "schema_version": WORKFLOW_RUN_IDENTITY_SCHEMA_VERSION,
            "run_id": self.run_id,
            "task_execution_pk": self.task_execution_pk,
            "attempt_number": self.attempt_number,
            "execution_generation": self.execution_generation,
        }


@dataclass(frozen=True)
class WorkflowInvocationIdentity:
    """Immutable identity for one invocation inside a workflow run."""

    run_identity: WorkflowRunIdentity
    invocation_id: str

    @classmethod
    def create(cls, run_identity: WorkflowRunIdentity) -> WorkflowInvocationIdentity:
        """Create an invocation identity nested under ``run_identity``."""
        return cls(run_identity=run_identity, invocation_id=str(uuid4()))

    @property
    def task_execution_pk(self) -> int:
        """Return the durable task primary key from the enclosing run."""
        return self.run_identity.task_execution_pk

    @property
    def attempt_number(self) -> int:
        """Return the durable attempt number from the enclosing run."""
        return self.run_identity.attempt_number

    @property
    def execution_generation(self) -> int:
        """Return the execution fence from the enclosing run."""
        return self.run_identity.execution_generation

    @property
    def run_id(self) -> str:
        """Return the enclosing workflow-run identifier."""
        return self.run_identity.run_id

    def as_dict(self) -> dict[str, Any]:
        """Return the versioned, flattened five-field identity."""
        return {
            "schema_version": WORKFLOW_INVOCATION_IDENTITY_SCHEMA_VERSION,
            "task_execution_pk": self.task_execution_pk,
            "attempt_number": self.attempt_number,
            "execution_generation": self.execution_generation,
            "run_id": self.run_id,
            "invocation_id": self.invocation_id,
        }


@dataclass(frozen=True)
class WorkflowStepContext:
    """Progress channel available to a running workflow leaf."""

    progress_actor: Any | None
    node_id: str
    run_identity: dict[str, Any] | None = None
    progress_limits: WorkflowProgressLimits = WORKFLOW_PROGRESS_LIMITS_V1
    producer: Any | None = None


_current_task: ContextVar[DurableTaskContext | None] = ContextVar(
    "django_ray_durable_task",
    default=None,
)
_current_workflow_step: ContextVar[WorkflowStepContext | None] = ContextVar(
    "django_ray_workflow_step",
    default=None,
)


def get_current_task_execution_pk() -> int | None:
    """Return the durable task primary key for the current Ray execution."""
    context = _current_task.get()
    return context.task_pk if context is not None else None


def get_current_task_context() -> DurableTaskContext | None:
    """Return metadata for the current durable task."""
    return _current_task.get()


def require_strict_task_execution_context(
    context: DurableTaskContext | None = None,
) -> DurableTaskContext:
    """Return an explicitly strict, fully fenceable durable task context."""
    from django_ray.execution_codec import (
        ExecutionIdentity,
        NestedExecutionRequestRejected,
        NestedExecutionRequestRejection,
        is_valid_execution_identity,
        nested_runtime_env_digests,
    )
    from django_ray.execution_protocol import SUPPORTED_EXECUTION_PROTOCOL_RANGE

    current = _current_task.get() if context is None else context
    identity = (
        ExecutionIdentity(
            task_execution_pk=current.task_pk,
            task_id=current.task_id,
            attempt_number=current.attempt_number,
            execution_generation=current.execution_generation,
        )
        if current is not None
        else None
    )
    protocol = current.execution_protocol_version if current is not None else None
    invalid = (
        current is None
        or current.strict_execution_request is not True
        or not is_valid_execution_identity(identity)
        or type(protocol) is not int
        or not SUPPORTED_EXECUTION_PROTOCOL_RANGE.supports(protocol)
        or not isinstance(current.runtime_env_plan_identity, dict)
    )
    if not invalid:
        try:
            nested_runtime_env_digests(current.runtime_env_plan_identity)
        except NestedExecutionRequestRejected:
            invalid = True
    if invalid:
        raise NestedExecutionRequestRejected(
            NestedExecutionRequestRejection.MISSING_CONTEXT
        ) from None
    assert current is not None
    return current


def nested_execution_identity(
    context: DurableTaskContext | None = None,
) -> tuple[ExecutionIdentity, int]:
    """Return the exact outer identity and protocol inherited by nested work."""
    from django_ray.execution_codec import ExecutionIdentity

    current = require_strict_task_execution_context(context)
    return (
        ExecutionIdentity(
            task_execution_pk=current.task_pk,
            task_id=cast(str, current.task_id),
            attempt_number=cast(int, current.attempt_number),
            execution_generation=cast(int, current.execution_generation),
        ),
        cast(int, current.execution_protocol_version),
    )


def get_current_workflow_run_identity() -> dict[str, Any] | None:
    """Return a detached workflow-run identity inside a running leaf."""
    context = _current_workflow_step.get()
    if context is None or context.run_identity is None:
        return None
    return dict(context.run_identity)


@contextmanager
def durable_task_execution(
    task_pk: int,
    *,
    task_id: str | None = None,
    execution_protocol_version: int | None = None,
    attempt_number: int | None = None,
    execution_generation: int | None = None,
    runtime_env_profile: str | None = None,
    runtime_env_hash: str = "",
    runtime_env_plan_identity: dict[str, Any] | None = None,
    ray_job_driver: bool = False,
    compiled_graph_submission_transport: str | None = None,
    strict_execution_request: bool = False,
    read_only_replay: bool = False,
    queue_name: str | None = None,
    priority: int | None = None,
    run_after: datetime | None = None,
    backend_alias: str | None = None,
) -> Generator[None, None, None]:
    """Expose a durable task identity to nested workflow coordination."""
    token = _current_task.set(
        DurableTaskContext(
            task_pk=task_pk,
            task_id=task_id,
            execution_protocol_version=execution_protocol_version,
            attempt_number=attempt_number,
            execution_generation=execution_generation,
            runtime_env_profile=runtime_env_profile,
            runtime_env_hash=runtime_env_hash,
            runtime_env_plan_identity=(
                json.loads(json.dumps(runtime_env_plan_identity))
                if runtime_env_plan_identity is not None
                else None
            ),
            ray_job_driver=ray_job_driver,
            compiled_graph_submission_transport=compiled_graph_submission_transport,
            strict_execution_request=strict_execution_request,
            read_only_replay=read_only_replay,
            queue_name=queue_name,
            priority=priority,
            run_after=run_after,
            backend_alias=backend_alias,
        )
    )
    try:
        yield
    finally:
        _current_task.reset(token)


@contextmanager
def workflow_step_execution(
    progress_actor: Any | None,
    node_id: str,
    run_identity: dict[str, Any] | None = None,
    progress_limits: WorkflowProgressLimits = WORKFLOW_PROGRESS_LIMITS_V1,
    *,
    capture_terminal: bool = False,
) -> Generator[WorkflowStepContext | None, None, None]:
    """Expose the progress actor to code running inside one workflow step."""
    if progress_actor is None and run_identity is None:
        yield None
        return

    producer = None
    if capture_terminal and run_identity is not None:
        from django_ray.workflow.progress.terminal_capture import TerminalWorkflowProgressCapture

        producer = TerminalWorkflowProgressCapture(run_identity, node_id, limits=progress_limits)
    elif progress_actor is not None and run_identity is not None:
        from django_ray.workflow.progress.producer import WorkflowProgressProducerSession

        producer = WorkflowProgressProducerSession(
            progress_actor,
            run_identity,
            node_id,
            limits=progress_limits,
        )
    context = WorkflowStepContext(
        progress_actor=progress_actor,
        node_id=node_id,
        run_identity=run_identity,
        progress_limits=progress_limits,
        producer=producer,
    )
    token = _current_workflow_step.set(context)
    try:
        yield context
    finally:
        try:
            if producer is not None:
                report = producer.finish()
                if not capture_terminal and isinstance(report, dict) and report["offered"]:
                    from django_ray.workflow.progress.protocol import (
                        WorkflowProgressEventKind,
                        send_workflow_progress_event,
                    )

                    try:
                        send_workflow_progress_event(
                            progress_actor,
                            run_identity,
                            WorkflowProgressEventKind.PRODUCER_REPORT,
                            report,
                            limits=progress_limits,
                        )
                    except Exception:
                        # Producer diagnostics are best-effort observability and
                        # must not replace the application result or error.
                        pass
        except Exception:
            # A producer-session failure must not mask the callable outcome.
            pass
        finally:
            _current_workflow_step.reset(token)


def report_workflow_progress(
    current: int | float,
    total: int | float,
    *,
    message: str | None = None,
    metrics: dict[str, Any] | None = None,
) -> bool:
    """Report application-level progress from inside a workflow step."""
    context = _current_workflow_step.get()
    if context is None or (context.progress_actor is None and context.producer is None):
        return False
    if context.run_identity is None:
        raise AssertionError("a workflow progress actor requires a complete run identity")
    if context.producer is None:
        return False
    if isinstance(total, bool) or not isinstance(total, (int, float)) or not math.isfinite(total):
        raise ValueError("total must be a finite number")
    if total <= 0:
        raise ValueError("total must be greater than zero")
    if (
        isinstance(current, bool)
        or not isinstance(current, (int, float))
        or not math.isfinite(current)
    ):
        raise ValueError("current must be a finite number")
    if current < 0 or current > total:
        raise ValueError("current must be between zero and total")
    return context.producer.offer(
        current,
        total,
        message=message,
        metrics=metrics,
    )
