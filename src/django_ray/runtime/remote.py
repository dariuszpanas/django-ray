"""Module-level Ray executors shared by task and workflow submissions."""

from __future__ import annotations

import copy
import json
import logging
import sys
import time
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any, cast

from django_ray.runtime.context import (
    WORKFLOW_PROGRESS_SCHEMA_VERSION,
)
from django_ray.workflow.progress.capture_diagnostics import TerminalCaptureCounters
from django_ray.workflow.progress.limits import (
    canonical_workflow_progress_retained_size,
    workflow_progress_retained_state_size,
)
from django_ray.workflow.progress.protocol import (
    WORKFLOW_PROGRESS_LIMITS_V1,
    WorkflowProgressEvent,
    WorkflowProgressEventKind,
    WorkflowProgressLimits,
    WorkflowProgressProtocolError,
    decode_workflow_progress_event,
    prepare_workflow_progress_event,
    send_workflow_progress_event,
)

_COST_SCHEMA_VERSION = 1
_PRODUCER_SCHEMA_VERSION = 1
_PRODUCER_COUNTER_FIELDS = (
    "offered",
    "submitted",
    "superseded",
    "locally_dropped",
    "acknowledged",
    "actor_rejected",
    "ack_failed",
    "pending_acknowledgements",
)
_PRODUCER_TERMINAL_HANDOFFS = (
    "not_needed",
    "submitted",
    "failed",
    "actor_unavailable",
)
_PENDING_PREVIEW_TERMINAL_RESERVE_BYTES = len("UNAVAILABLE") - len("PENDING")


def _wall_time_ns() -> int:
    return time.perf_counter_ns()


def _process_cpu_ns() -> int:
    return time.process_time_ns()


def _utc_time_us() -> int:
    return time.time_ns() // 1_000


def _event_timestamp_us(value: str) -> int:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    delta = parsed - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 24 * 60 * 60 + delta.seconds) * 1_000_000 + delta.microseconds


def _logger_writes_to_stream(
    base_logger: logging.Logger,
    stream: Any,
    *,
    level: int = logging.INFO,
) -> bool:
    """Return True if ``base_logger``, an active ancestor, or ``lastResort`` writes to ``stream``."""
    found_handler = False
    current: logging.Logger | None = base_logger
    while current is not None:
        for handler in current.handlers:
            found_handler = True
            if (
                isinstance(handler, logging.StreamHandler)
                and handler.stream is stream
                and handler.level <= level
            ):
                return True
        if not current.propagate:
            break
        current = current.parent
    if not found_handler and level >= logging.WARNING:
        last_resort = logging.lastResort
        if (
            isinstance(last_resort, logging.StreamHandler)
            and last_resort.stream is stream
            and last_resort.level <= level
        ):
            return True
    return False


def _emit_remote_task_lifecycle_log(
    task_execution_pk: int,
    message: str,
    *,
    is_error: bool = False,
    callable_path: str | None = None,
) -> None:
    """Emit structured remote task logs while preserving Ray stdout/stderr stream markers."""
    from django_ray.logging import get_logger
    from django_ray.redaction import redact_text

    safe_message = redact_text(message)
    task_logger = get_logger(
        "django_ray.runtime.remote",
        component="remote_task",
        django_task_execution_pk=task_execution_pk,
        callable_path=callable_path,
    )
    level = logging.ERROR if is_error else logging.INFO
    if is_error:
        task_logger.error(safe_message)
    else:
        task_logger.info(safe_message)

    stream = sys.stderr if is_error else sys.stdout
    if not _logger_writes_to_stream(task_logger.logger, stream, level=level):
        stream.write(f"{safe_message}\n")
        stream.flush()


def _fixed_legacy_request_rejection(classification: str) -> str:
    """Return a bounded non-retryable fallback when identity is untrusted."""
    return json.dumps(
        {
            "success": False,
            "result": None,
            "result_reference": None,
            "error": f"execution request rejected: {classification}",
            "traceback": None,
            "exception_type": "RayExecutionRequestIncompatible",
            "retryable": False,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _execute_target_bound_django_task_remote(
    serialized_request: str,
    *,
    expected_task_execution_pk: int | None,
    expected_task_id: str | None,
    expected_attempt_number: int | None,
    expected_execution_generation: int | None,
    expected_target_execution_evidence_id: int | None,
    expected_target_execution_evidence_digest: str | None,
    expected_target_execution_claimed_at: datetime | None,
    expected_target_expectation_digest: str | None,
    expected_claim_attestation_digest: str | None,
) -> str:
    """Execute one dormant protocol-2 request after remote target verification."""
    from django_ray import __version__
    from django_ray.execution_codec import ExecutionIdentity
    from django_ray.execution_protocol import TARGET_EXECUTION_PROTOCOL_VERSION
    from django_ray.target.execution_codec import (
        TargetExecutionCompatibilityRejection,
        TargetExecutionCompletion,
        decode_target_application_completion,
        decode_target_execution_request,
        encode_target_execution_result,
    )

    expected_identity = ExecutionIdentity(
        task_execution_pk=cast(int, expected_task_execution_pk),
        task_id=cast(str, expected_task_id),
        attempt_number=cast(int, expected_attempt_number),
        execution_generation=cast(int, expected_execution_generation),
    )
    # Any malformed request or disagreement with the duplicated submission
    # controls raises through Ray. Without a trustworthy full observation the
    # manager must retain uncertainty, not assert a compatibility rejection.
    request = decode_target_execution_request(
        serialized_request,
        expected_identity=expected_identity,
        expected_target_execution_evidence_id=cast(int, expected_target_execution_evidence_id),
        expected_target_execution_evidence_digest=cast(
            str, expected_target_execution_evidence_digest
        ),
        expected_target_execution_claimed_at=cast(datetime, expected_target_execution_claimed_at),
        expected_target_expectation_digest=cast(str, expected_target_expectation_digest),
        expected_claim_attestation_digest=cast(str, expected_claim_attestation_digest),
    )

    from django_ray.target.probe import (
        RayTargetExecutionCompatibilityError,
        verify_ray_target_execution,
    )

    try:
        observed_target = verify_ray_target_execution(request)
    except RayTargetExecutionCompatibilityError as error:
        return encode_target_execution_result(
            TargetExecutionCompatibilityRejection(
                identity=request.identity,
                execution_protocol_version=TARGET_EXECUTION_PROTOCOL_VERSION,
                target_execution_evidence_id=request.target_execution_evidence_id,
                target_execution_evidence_digest=request.target_execution_evidence_digest,
                target_execution_claimed_at=request.target_execution_claimed_at,
                target_expectation_digest=request.target_expectation_digest,
                claim_attestation_digest=request.claim_attestation_digest,
                executor_django_ray_version=__version__,
                observed_target=error.observed_target,
                compatibility_reason=error.reason,
            )
        )

    # These imports are the first application/Django execution seams. The
    # target verifier above has already checked attestation integrity and TTL,
    # local session/runtime/node membership, and the current schedulable set.
    from django_ray.redaction import redact_text
    from django_ray.runtime.context import durable_task_execution
    from django_ray.runtime.entrypoint import execute_task

    _emit_remote_task_lifecycle_log(
        request.identity.task_execution_pk,
        f"[Task {request.identity.task_execution_pk}] Starting: {request.callable_path}",
        callable_path=request.callable_path,
    )
    with durable_task_execution(
        request.identity.task_execution_pk,
        task_id=request.identity.task_id,
        execution_protocol_version=request.execution_protocol_version,
        attempt_number=request.identity.attempt_number,
        execution_generation=request.identity.execution_generation,
        runtime_env_profile=request.runtime_env_profile,
        runtime_env_hash=request.runtime_env_hash,
        runtime_env_plan_identity=request.runtime_env_plan_identity,
        compiled_graph_submission_transport=request.compiled_graph_submission_transport,
        strict_execution_request=True,
    ):
        # Protocol 2 owns the only trusted identity wrapper. ``execute_task``
        # intentionally emits its raw v1-shaped application body here; the
        # strict outer encoder normalizes and bounds it before returning.
        raw_application_result = execute_task(
            request.callable_path,
            request.serialized_args,
            request.serialized_kwargs,
            input_reference=request.input_reference,
            allow_result_offload=True,
            _strict_encoding=True,
        )
    serialized_application_result: object = (
        str(raw_application_result)
        if isinstance(raw_application_result, str)
        else raw_application_result
    )
    application_completion = decode_target_application_completion(serialized_application_result)
    result = encode_target_execution_result(
        TargetExecutionCompletion(
            identity=request.identity,
            execution_protocol_version=TARGET_EXECUTION_PROTOCOL_VERSION,
            target_execution_evidence_id=request.target_execution_evidence_id,
            target_execution_evidence_digest=request.target_execution_evidence_digest,
            target_execution_claimed_at=request.target_execution_claimed_at,
            target_expectation_digest=request.target_expectation_digest,
            claim_attestation_digest=request.claim_attestation_digest,
            executor_django_ray_version=__version__,
            observed_target=observed_target,
            application_completion=application_completion,
        )
    )
    if application_completion.success:
        _emit_remote_task_lifecycle_log(
            request.identity.task_execution_pk,
            f"[Task {request.identity.task_execution_pk}] SUCCESS",
            callable_path=request.callable_path,
        )
    else:
        _emit_remote_task_lifecycle_log(
            request.identity.task_execution_pk,
            f"[Task {request.identity.task_execution_pk}] FAILED: "
            f"{redact_text(application_completion.error)}",
            is_error=True,
            callable_path=request.callable_path,
        )
    return result


def execute_django_task_remote(
    request_or_callable_path: str,
    args_json: str | None = None,
    kwargs_json: str | None = None,
    task_id: int | None = None,
    runtime_env_profile: str | None = None,
    runtime_env_hash: str = "",
    input_reference: str | None = None,
    attempt_number: int | None = None,
    execution_generation: int | None = None,
    runtime_env_plan_identity: dict[str, Any] | None = None,
    compiled_graph_submission_transport: str | None = None,
    *,
    expected_task_execution_pk: int | None = None,
    expected_task_id: str | None = None,
    expected_attempt_number: int | None = None,
    expected_execution_generation: int | None = None,
    expected_execution_protocol_version: int | None = None,
    expected_target_execution_evidence_id: int | None = None,
    expected_target_execution_evidence_digest: str | None = None,
    expected_target_execution_claimed_at: datetime | None = None,
    expected_target_expectation_digest: str | None = None,
    expected_claim_attestation_digest: str | None = None,
    _target_execution_transport: bool = False,
) -> str:
    """Execute one durable task through the strict or released-v1 boundary."""
    if _target_execution_transport is True:
        from django_ray.execution_protocol import TARGET_EXECUTION_PROTOCOL_VERSION

        if (
            args_json is not None
            or kwargs_json is not None
            or expected_execution_protocol_version != TARGET_EXECUTION_PROTOCOL_VERSION
        ):
            from django_ray.target.execution_codec import (
                TargetExecutionRequestDecodeError,
                TargetExecutionRequestRejection,
            )

            raise TargetExecutionRequestDecodeError(
                TargetExecutionRequestRejection.INVALID
            ) from None
    if (args_json is None) != (kwargs_json is None):
        return _fixed_legacy_request_rejection("legacy_request")
    if args_json is None and kwargs_json is None:
        from django_ray.execution_protocol import TARGET_EXECUTION_PROTOCOL_VERSION

        if (
            _target_execution_transport is True
            and expected_execution_protocol_version == TARGET_EXECUTION_PROTOCOL_VERSION
        ):
            return _execute_target_bound_django_task_remote(
                request_or_callable_path,
                expected_task_execution_pk=expected_task_execution_pk,
                expected_task_id=expected_task_id,
                expected_attempt_number=expected_attempt_number,
                expected_execution_generation=expected_execution_generation,
                expected_target_execution_evidence_id=expected_target_execution_evidence_id,
                expected_target_execution_evidence_digest=(
                    expected_target_execution_evidence_digest
                ),
                expected_target_execution_claimed_at=expected_target_execution_claimed_at,
                expected_target_expectation_digest=expected_target_expectation_digest,
                expected_claim_attestation_digest=expected_claim_attestation_digest,
            )
        from django_ray import __version__
        from django_ray.execution_codec import (
            ExecutionIdentity,
            ExecutionRequestDecodeError,
            ExecutionRequestEncodeError,
            decode_execution_request,
            encode_execution_request_rejection,
        )

        expected_identity = ExecutionIdentity(
            task_execution_pk=cast(int, expected_task_execution_pk),
            task_id=cast(str, expected_task_id),
            attempt_number=cast(int, expected_attempt_number),
            execution_generation=cast(int, expected_execution_generation),
        )
        try:
            request = decode_execution_request(
                request_or_callable_path,
                expected_identity=expected_identity,
                expected_execution_protocol_version=expected_execution_protocol_version,
            )
        except ExecutionRequestDecodeError as error:
            try:
                return encode_execution_request_rejection(
                    expected_identity=expected_identity,
                    expected_execution_protocol_version=cast(
                        int, expected_execution_protocol_version
                    ),
                    executor_django_ray_version=__version__,
                    classification=error.classification,
                )
            except ExecutionRequestEncodeError:
                return _fixed_legacy_request_rejection(error.classification.value)

        from django_ray.redaction import redact_text
        from django_ray.runtime.context import durable_task_execution
        from django_ray.runtime.entrypoint import execute_task

        _emit_remote_task_lifecycle_log(
            request.identity.task_execution_pk,
            f"[Task {request.identity.task_execution_pk}] Starting: {request.callable_path}",
            callable_path=request.callable_path,
        )
        with durable_task_execution(
            request.identity.task_execution_pk,
            task_id=request.identity.task_id,
            execution_protocol_version=request.execution_protocol_version,
            attempt_number=request.identity.attempt_number,
            execution_generation=request.identity.execution_generation,
            runtime_env_profile=request.runtime_env_profile,
            runtime_env_hash=request.runtime_env_hash,
            runtime_env_plan_identity=request.runtime_env_plan_identity,
            compiled_graph_submission_transport=request.compiled_graph_submission_transport,
            strict_execution_request=True,
        ):
            result = execute_task(
                request.callable_path,
                request.serialized_args,
                request.serialized_kwargs,
                input_reference=request.input_reference,
                _completion_identity=request.identity,
                _execution_protocol_version=request.execution_protocol_version,
                allow_result_offload=True,
            )

        if hasattr(result, "completion_success"):
            succeeded = bool(result.completion_success)
            error_message = getattr(result, "completion_error", None)
        else:
            parsed = json.loads(result)
            succeeded = bool(parsed.get("success"))
            error_message = parsed.get("error")
        if succeeded:
            _emit_remote_task_lifecycle_log(
                request.identity.task_execution_pk,
                f"[Task {request.identity.task_execution_pk}] SUCCESS",
                callable_path=request.callable_path,
            )
        else:
            _emit_remote_task_lifecycle_log(
                request.identity.task_execution_pk,
                f"[Task {request.identity.task_execution_pk}] FAILED: {redact_text(error_message)}",
                is_error=True,
                callable_path=request.callable_path,
            )
        return str(result)

    # Old positional durable-task carriers are outside the coordinated Beta
    # execution boundary. Never bootstrap or trust their submitted identity.
    return _fixed_legacy_request_rejection("legacy_request")


def _nested_task_execution(request: Any | None) -> Any:
    """Install a strict leaf context, or preserve a standalone call."""
    if request is None:
        return nullcontext()

    from django_ray.runtime.compiled_graph import CompiledGraphSubmissionTransport
    from django_ray.runtime.context import durable_task_execution

    profile = request.runtime_env_plan_identity.get("profile")
    return durable_task_execution(
        request.outer_identity.task_execution_pk,
        task_id=request.outer_identity.task_id,
        execution_protocol_version=request.execution_protocol_version,
        attempt_number=request.outer_identity.attempt_number,
        execution_generation=request.outer_identity.execution_generation,
        runtime_env_profile=profile if isinstance(profile, str) else None,
        runtime_env_hash="",
        runtime_env_plan_identity=request.runtime_env_plan_identity,
        compiled_graph_submission_transport=(
            CompiledGraphSubmissionTransport.DIRECT_RAY_CORE.value
        ),
        strict_execution_request=True,
    )


def _decode_workflow_step_request(
    serialized: str | None,
    *,
    callable_path: str,
    output_preview_path: str | None,
    expected_outer_task_execution_pk: int | None,
    expected_outer_task_id: str | None,
    expected_outer_attempt_number: int | None,
    expected_outer_execution_generation: int | None,
    expected_execution_protocol_version: int | None,
    expected_workflow_run_id: str | None,
    expected_node_id: str | None,
    expected_runtime_env_plan_digest: str | None,
    expected_runtime_env_transport_digest: str | None,
) -> Any | None:
    """Fence a strict workflow leaf before setup/import, or return no context."""
    from django_ray.execution_codec import (
        ExecutionIdentity,
        NestedCallableBindingKind,
        NestedExecutionBoundaryKind,
        NestedExecutionRequestRejected,
        NestedExecutionRequestRejection,
        NestedWorkflowBoundaryIdentity,
        assert_nested_callable_binding,
        decode_nested_execution_request,
    )

    expectations = (
        expected_outer_task_execution_pk,
        expected_outer_task_id,
        expected_outer_attempt_number,
        expected_outer_execution_generation,
        expected_execution_protocol_version,
        expected_workflow_run_id,
        expected_node_id,
        expected_runtime_env_plan_digest,
        expected_runtime_env_transport_digest,
    )
    if serialized is None:
        if any(value is not None for value in expectations):
            raise NestedExecutionRequestRejected(
                NestedExecutionRequestRejection.MISSING_CONTEXT
            ) from None
        return None
    if any(value is None for value in expectations):
        raise NestedExecutionRequestRejected(
            NestedExecutionRequestRejection.MISSING_CONTEXT
        ) from None

    expected_identity = ExecutionIdentity(
        task_execution_pk=expected_outer_task_execution_pk,
        task_id=expected_outer_task_id,
        attempt_number=expected_outer_attempt_number,
        execution_generation=expected_outer_execution_generation,
    )
    expected_boundary = NestedWorkflowBoundaryIdentity(
        workflow_run_id=expected_workflow_run_id,
        node_id=expected_node_id,
    )
    request = decode_nested_execution_request(
        serialized,
        expected_outer_identity=expected_identity,
        expected_execution_protocol_version=expected_execution_protocol_version,
        expected_boundary_kind=NestedExecutionBoundaryKind.WORKFLOW_STEP,
        expected_boundary_identity=expected_boundary,
        expected_callable_binding_kind=NestedCallableBindingKind.PATH,
        expected_callable_binding=callable_path,
        expected_output_preview_callable_path=output_preview_path,
        expected_runtime_env_plan_digest=expected_runtime_env_plan_digest,
        expected_runtime_env_transport_digest=expected_runtime_env_transport_digest,
    )
    assert_nested_callable_binding(request, callable_path=callable_path)
    return request


def _assert_workflow_step_transport(
    request: Any,
    *,
    task_execution_pk: int | None,
    node_id: str,
    workflow_run_identity: dict[str, Any] | None,
) -> None:
    """Bind separately transported progress fields to the strict request."""
    from django_ray.execution_codec import (
        NestedExecutionRequestRejected,
        NestedExecutionRequestRejection,
        NestedWorkflowBoundaryIdentity,
    )

    boundary = request.boundary_identity
    if (
        not isinstance(boundary, NestedWorkflowBoundaryIdentity)
        or type(node_id) is not str
        or boundary.node_id != node_id
    ):
        raise NestedExecutionRequestRejected(
            NestedExecutionRequestRejection.BOUNDARY_MISMATCH
        ) from None
    identity = request.outer_identity
    if type(task_execution_pk) is not int or identity.task_execution_pk != task_execution_pk:
        raise NestedExecutionRequestRejected(
            NestedExecutionRequestRejection.IDENTITY_MISMATCH
        ) from None
    if workflow_run_identity is None:
        return
    expected_run_identity = {
        "schema_version": 1,
        "run_id": boundary.workflow_run_id,
        "task_execution_pk": identity.task_execution_pk,
        "attempt_number": identity.attempt_number,
        "execution_generation": identity.execution_generation,
    }
    if (
        type(workflow_run_identity) is not dict
        or len(workflow_run_identity) != len(expected_run_identity)
        or any(type(key) is not str for key in workflow_run_identity)
        or set(workflow_run_identity) != set(expected_run_identity)
        or type(workflow_run_identity["schema_version"]) is not int
        or type(workflow_run_identity["run_id"]) is not str
        or type(workflow_run_identity["task_execution_pk"]) is not int
        or type(workflow_run_identity["attempt_number"]) is not int
        or type(workflow_run_identity["execution_generation"]) is not int
        or workflow_run_identity != expected_run_identity
    ):
        raise NestedExecutionRequestRejected(
            NestedExecutionRequestRejection.BOUNDARY_MISMATCH
        ) from None


def execute_workflow_step_remote(
    callable_path: str,
    bootstrap_django: bool,
    bound_args: tuple[Any, ...],
    bound_kwargs: dict[str, Any],
    input_kwargs: dict[str, Any],
    task_execution_pk: int | None,
    progress_actor: Any | None,
    node_id: str,
    *input_args: Any,
    output_preview_path: str | None = None,
    workflow_run_identity: dict[str, Any] | None = None,
    workflow_progress_limits: WorkflowProgressLimits = WORKFLOW_PROGRESS_LIMITS_V1,
    return_outcome_marker: bool = False,
    nested_execution_request: str | None = None,
    expected_outer_task_execution_pk: int | None = None,
    expected_outer_task_id: str | None = None,
    expected_outer_attempt_number: int | None = None,
    expected_outer_execution_generation: int | None = None,
    expected_execution_protocol_version: int | None = None,
    expected_workflow_run_id: str | None = None,
    expected_node_id: str | None = None,
    expected_runtime_env_plan_digest: str | None = None,
    expected_runtime_env_transport_digest: str | None = None,
    allowed_callable_modules: Sequence[str] | None = None,
) -> Any:
    """Execute one strict durable leaf or a standalone workflow call."""
    if type(return_outcome_marker) is not bool:
        raise TypeError("return_outcome_marker must be a boolean")
    request = _decode_workflow_step_request(
        nested_execution_request,
        callable_path=callable_path,
        output_preview_path=output_preview_path,
        expected_outer_task_execution_pk=expected_outer_task_execution_pk,
        expected_outer_task_id=expected_outer_task_id,
        expected_outer_attempt_number=expected_outer_attempt_number,
        expected_outer_execution_generation=expected_outer_execution_generation,
        expected_execution_protocol_version=expected_execution_protocol_version,
        expected_workflow_run_id=expected_workflow_run_id,
        expected_node_id=expected_node_id,
        expected_runtime_env_plan_digest=expected_runtime_env_plan_digest,
        expected_runtime_env_transport_digest=expected_runtime_env_transport_digest,
    )
    if request is None and (task_execution_pk is not None or workflow_run_identity is not None):
        from django_ray.execution_codec import (
            NestedExecutionRequestRejected,
            NestedExecutionRequestRejection,
        )

        raise NestedExecutionRequestRejected(
            NestedExecutionRequestRejection.MISSING_CONTEXT
        ) from None
    if request is not None:
        _assert_workflow_step_transport(
            request,
            task_execution_pk=task_execution_pk,
            node_id=node_id,
            workflow_run_identity=workflow_run_identity,
        )
    with _nested_task_execution(request):
        return _execute_workflow_step(
            callable_path,
            bootstrap_django,
            bound_args,
            bound_kwargs,
            input_kwargs,
            (
                request.outer_identity.task_execution_pk
                if request is not None
                else task_execution_pk
            ),
            progress_actor,
            node_id,
            *input_args,
            output_preview_path=output_preview_path,
            workflow_run_identity=workflow_run_identity,
            workflow_progress_limits=workflow_progress_limits,
            return_outcome_marker=return_outcome_marker,
            allowed_callable_modules=allowed_callable_modules,
        )


def _execute_workflow_step(
    callable_path: str,
    bootstrap_django: bool,
    bound_args: tuple[Any, ...],
    bound_kwargs: dict[str, Any],
    input_kwargs: dict[str, Any],
    task_execution_pk: int | None,
    progress_actor: Any | None,
    node_id: str,
    *input_args: Any,
    output_preview_path: str | None = None,
    workflow_run_identity: dict[str, Any] | None = None,
    workflow_progress_limits: WorkflowProgressLimits = WORKFLOW_PROGRESS_LIMITS_V1,
    return_outcome_marker: bool = False,
    allowed_callable_modules: Sequence[str] | None = None,
) -> Any:
    """Run a workflow step after its outer boundary has been selected."""
    from django_ray.runtime.entrypoint import (
        _close_stale_db_connections,
        _invoke_task_callable,
    )

    if bootstrap_django:
        from django_ray.runtime.entrypoint import bootstrap_django as setup_django

        setup_django()
    _close_stale_db_connections()

    from django_ray.logging import configure_default_logging, get_logger
    from django_ray.runtime import import_utils
    from django_ray.runtime.context import workflow_step_execution

    allowlist_ctx = (
        import_utils.active_allowed_callable_modules(allowed_callable_modules)
        if allowed_callable_modules is not None
        else nullcontext()
    )
    with allowlist_ctx:
        workflow_resolver = import_utils.resolve_workflow_callable
        if allowed_callable_modules is None:
            callable_obj = workflow_resolver(callable_path)
        else:
            callable_obj = workflow_resolver(
                callable_path,
                allowed_modules=allowed_callable_modules,
            )
        kwargs = {**input_kwargs, **bound_kwargs}
        label = callable_path.rsplit(".", 1)[-1]
        execution = _ray_execution_metadata()
        configure_default_logging()
        logger = get_logger(
            "django_ray.workflow",
            component="workflow_step",
            django_task_execution_pk=task_execution_pk,
            workflow_node_id=node_id,
            callable_path=callable_path,
            workflow_run_id=(workflow_run_identity or {}).get("run_id"),
            workflow_attempt_number=(workflow_run_identity or {}).get("attempt_number"),
            workflow_execution_generation=(workflow_run_identity or {}).get("execution_generation"),
            **execution,
        )
        _send_step_progress_event(
            progress_actor,
            workflow_run_identity,
            WorkflowProgressEventKind.STARTED,
            {
                "node_id": node_id,
                "label": label,
                "execution": execution,
            },
            limits=workflow_progress_limits,
        )
        logger.debug("Workflow step started")
        try:
            with workflow_step_execution(
                progress_actor,
                node_id,
                workflow_run_identity,
                workflow_progress_limits,
                capture_terminal=return_outcome_marker and progress_actor is None,
            ) as step_context:
                result = _invoke_task_callable(callable_obj, [*input_args, *bound_args], kwargs)
        except BaseException as error:
            nested_rejection = None
            if isinstance(error, Exception):
                from django_ray.execution_codec import (
                    find_nested_execution_request_rejection,
                )

                nested_rejection = find_nested_execution_request_rejection(error)
            try:
                failure_payload = {
                    "node_id": node_id,
                    "label": label,
                    "error": str(nested_rejection or error),
                }
            except Exception:
                failure_payload = {
                    "node_id": node_id,
                    "label": label,
                    "error": "Workflow step failed",
                }
            _send_step_progress_event(
                progress_actor,
                workflow_run_identity,
                WorkflowProgressEventKind.FAILED,
                failure_payload,
                limits=workflow_progress_limits,
            )
            if nested_rejection is not None:
                try:
                    logger.error("Workflow step rejected nested execution request")
                except Exception:
                    pass
                raise nested_rejection from None
            logger.exception("Workflow step failed")
            raise
        finally:
            _close_stale_db_connections()
        output_preview = None
        if output_preview_path is not None:
            from django_ray.workflow.previews import (
                WorkflowOutputPreviewAvailability,
                project_workflow_output_preview,
                unavailable_workflow_output_preview,
            )

            try:
                if allowed_callable_modules is None:
                    projector = workflow_resolver(output_preview_path)
                else:
                    projector = workflow_resolver(
                        output_preview_path,
                        allowed_modules=allowed_callable_modules,
                    )
            except Exception:
                output_preview = unavailable_workflow_output_preview(
                    WorkflowOutputPreviewAvailability.FAILED
                )
            else:
                output_preview = project_workflow_output_preview(projector, result)
            _send_step_progress_event(
                progress_actor,
                workflow_run_identity,
                WorkflowProgressEventKind.OUTPUT_PREVIEW,
                {
                    "node_id": node_id,
                    "output_preview": output_preview,
                },
                limits=workflow_progress_limits,
            )
            if output_preview["availability"] not in {"AVAILABLE", "REDACTED"}:
                try:
                    logger.warning(
                        "Workflow output preview unavailable",
                        extra={"output_preview_availability": output_preview["availability"]},
                    )
                except Exception:
                    pass
    _send_step_progress_event(
        progress_actor,
        workflow_run_identity,
        WorkflowProgressEventKind.COMPLETED,
        {
            "node_id": node_id,
            "label": label,
        },
        limits=workflow_progress_limits,
    )
    logger.debug("Workflow step completed")
    if return_outcome_marker:
        # A second logical result follows Ray's final retry outcome. Its bounded
        # canonical detail is independent of delivery order on worker handles.
        # A metadata failure must never retry an already successful callable.
        marker = None
        try:
            progress = None
            capture_detail = {}
            if step_context is not None and step_context.producer is not None:
                progress_wire = step_context.producer.terminal_progress_wire()
                if progress_wire is not None:
                    progress_event = decode_workflow_progress_event(
                        progress_wire,
                        expected_run_identity=workflow_run_identity,
                        limits=workflow_progress_limits,
                    )
                    if progress_event.truncated:
                        raise ValueError("Final workflow progress is incomplete")
                    progress = progress_event.payload
                if progress_actor is None:
                    capture_detail["capture_report"] = step_context.producer.finish()
            marker = prepare_workflow_progress_event(
                workflow_run_identity,
                WorkflowProgressEventKind.NODE_SETTLED,
                {
                    "node_id": node_id,
                    "state": "SUCCEEDED",
                    "error": None,
                    "execution": execution,
                    "progress": progress,
                    "output_preview": output_preview,
                    **capture_detail,
                },
                limits=workflow_progress_limits,
            )
        except Exception:
            pass
        return result, marker
    return result


def _send_step_progress_event(
    progress_actor: Any | None,
    workflow_run_identity: dict[str, Any] | None,
    kind: WorkflowProgressEventKind,
    payload: dict[str, Any],
    *,
    limits: WorkflowProgressLimits,
) -> None:
    """Report one leaf event without making observability task-critical."""
    if progress_actor is None or workflow_run_identity is None:
        return
    try:
        send_workflow_progress_event(
            progress_actor,
            workflow_run_identity,
            kind,
            payload,
            limits=limits,
        )
    except Exception:
        return


def _ray_execution_metadata() -> dict[str, Any]:
    """Return identifiers from an already-running Ray process without importing Ray."""
    ray: Any = sys.modules.get("ray")
    if ray is None:
        return {}
    try:
        if not ray.is_initialized():
            return {}
        context = ray.get_runtime_context()
        return {
            "ray_task_id": str(context.get_task_id()),
            "ray_job_id": str(context.get_job_id()),
            "ray_node_id": str(context.get_node_id()),
            "ray_worker_id": str(context.get_worker_id()),
            "assigned_resources": context.get_assigned_resources(),
        }
    except (AttributeError, RuntimeError, AssertionError):
        return {}


def collect_workflow_results_remote(*values: Any) -> list[Any]:
    """Collect Ray-resolved top-level arguments into an ordered list."""
    return list(values)


class _WorkflowProgressCollector:
    """Private bounded state machine behind the three-method Ray actor."""

    def __init__(
        self,
        initialization_event: bytes,
        *,
        limits: WorkflowProgressLimits = WORKFLOW_PROGRESS_LIMITS_V1,
    ) -> None:
        handler_wall_started = _wall_time_ns()
        handler_cpu_started = _process_cpu_ns()
        event = decode_workflow_progress_event(initialization_event, limits=limits)
        if event.kind is not WorkflowProgressEventKind.INITIALIZED:
            raise WorkflowProgressProtocolError(
                "workflow progress actor requires an initialized event"
            )

        self.started_at = time.time()
        self.updated_at = self.started_at
        self._limits = limits
        self._cost_counter_max = limits.identity_max_integer
        self.task_execution_pk = int(event.run_identity["task_execution_pk"])
        self.run_identity = copy.deepcopy(event.run_identity)
        self.accepting_updates = True
        self.plan_summary = copy.deepcopy(event.payload["plan"])
        self.revision = 0
        self.nodes: dict[str, dict[str, Any]] = {}
        # At most one entry per retained node; no invocation or retry history.
        self._settled_nodes: set[str] = set()
        self.edges: set[tuple[str, str]] = set()
        self.events: list[dict[str, Any]] = []
        self._node_sizes: dict[str, int] = {}
        self._edge_sizes: dict[tuple[str, str], int] = {}
        self._event_sizes: list[int] = []
        self._node_payload_bytes = 0
        self._edge_payload_bytes = 0
        self._event_payload_bytes = 0
        self._pending_output_preview_count = 0
        self._map_counter_reserve_bytes = 0
        self._replaceable = {"evicted_nodes": 0, "evicted_events": 0, "dropped_updates": 0}
        self._plan_size = canonical_workflow_progress_retained_size(self.plan_summary)
        self._retained_bytes = workflow_progress_retained_state_size(
            plan_bytes=self._plan_size,
            node_bytes=0,
            node_count=0,
            edge_bytes=0,
            edge_count=0,
            event_bytes=0,
            event_count=0,
        )
        if self._retained_bytes > self._retained_bytes_limit:
            raise WorkflowProgressProtocolError(
                "workflow progress initialization exceeds the retained-byte limit"
            )

        self._accepted = 1
        self._rejected = 0
        self._truncated = int(event.truncated)
        self._accepted_by_kind = {kind.value: 0 for kind in WorkflowProgressEventKind}
        self._accepted_by_kind[WorkflowProgressEventKind.INITIALIZED.value] = 1
        self._rejected_by_reason = {
            "protocol_error": 0,
            "fence_mismatch": 0,
            "unexpected_initialized": 0,
            "node_limit": 0,
            "edge_limit": 0,
            "retained_bytes_limit": 0,
        }
        self._cost = self._initial_cost(
            initialization_event,
            handler_wall_ns=max(0, _wall_time_ns() - handler_wall_started),
            handler_cpu_ns=max(0, _process_cpu_ns() - handler_cpu_started),
        )
        self._producer: dict[str, Any] = {
            "schema_version": _PRODUCER_SCHEMA_VERSION,
            "saturated": False,
            "reports": 0,
            **dict.fromkeys(_PRODUCER_COUNTER_FIELDS, 0),
            "terminal_handoffs": dict.fromkeys(
                _PRODUCER_TERMINAL_HANDOFFS,
                0,
            ),
        }
        self._capture = TerminalCaptureCounters(limits=self._limits)

    @staticmethod
    def _empty_kind_counters() -> dict[str, int]:
        return {kind.value: 0 for kind in WorkflowProgressEventKind}

    def _initial_cost(
        self,
        initialization_event: bytes,
        *,
        handler_wall_ns: int,
        handler_cpu_ns: int,
    ) -> dict[str, Any]:
        cost: dict[str, Any] = {
            "schema_version": _COST_SCHEMA_VERSION,
            "saturated": False,
            "initialization": {
                "wire_bytes": 0,
                "handler_wall_ns": 0,
                "handler_cpu_ns": 0,
            },
            "ingest": {
                "calls_received": 0,
                "wire_bytes_received": 0,
                "decoded_calls": 0,
                "post_disable_calls": 0,
                "decoded_by_kind": self._empty_kind_counters(),
                "handler_wall_ns_total": 0,
                "handler_wall_ns_max": 0,
                "handler_cpu_ns_total": 0,
                "handler_cpu_ns_max": 0,
            },
            "delivery_delay": {
                "samples": 0,
                "total_us": 0,
                "max_us": 0,
                "negative_clock_samples": 0,
            },
            "snapshot": {
                "calls": 0,
                "build_wall_ns_total": 0,
                "build_wall_ns_max": 0,
                "build_cpu_ns_total": 0,
                "build_cpu_ns_max": 0,
            },
        }
        self._cost = cost
        self._set_cost_counter(
            cost["initialization"],
            "wire_bytes",
            len(initialization_event),
        )
        self._set_cost_counter(
            cost["initialization"],
            "handler_wall_ns",
            handler_wall_ns,
        )
        self._set_cost_counter(
            cost["initialization"],
            "handler_cpu_ns",
            handler_cpu_ns,
        )
        return cost

    def _bounded_cost_value(self, value: int) -> int:
        if value >= self._cost_counter_max:
            if value > self._cost_counter_max:
                self._cost["saturated"] = True
            return self._cost_counter_max
        return value

    def _set_cost_counter(
        self,
        section: dict[str, Any],
        field: str,
        value: int,
    ) -> None:
        section[field] = self._bounded_cost_value(max(0, value))

    def _add_cost_counter(
        self,
        section: dict[str, Any],
        field: str,
        increment: int,
    ) -> None:
        current = int(section[field])
        increment = max(0, increment)
        if increment == 0:
            return
        if current >= self._cost_counter_max or increment > self._cost_counter_max - current:
            section[field] = self._cost_counter_max
            self._cost["saturated"] = True
            return
        section[field] = current + increment

    def _observe_cost_max(
        self,
        section: dict[str, Any],
        field: str,
        value: int,
    ) -> None:
        bounded = self._bounded_cost_value(max(0, value))
        section[field] = max(int(section[field]), bounded)

    def _record_ingest_handler_cost(
        self,
        *,
        wall_started: int,
        cpu_started: int,
    ) -> None:
        wall_ns = max(0, _wall_time_ns() - wall_started)
        cpu_ns = max(0, _process_cpu_ns() - cpu_started)
        ingest = self._cost["ingest"]
        self._add_cost_counter(ingest, "handler_wall_ns_total", wall_ns)
        self._observe_cost_max(ingest, "handler_wall_ns_max", wall_ns)
        self._add_cost_counter(ingest, "handler_cpu_ns_total", cpu_ns)
        self._observe_cost_max(ingest, "handler_cpu_ns_max", cpu_ns)

    def _record_delivery_delay(self, event: WorkflowProgressEvent, received_at_us: int) -> None:
        delay_us = received_at_us - _event_timestamp_us(event.occurred_at)
        delivery = self._cost["delivery_delay"]
        if delay_us < 0:
            self._add_cost_counter(delivery, "negative_clock_samples", 1)
            return
        self._add_cost_counter(delivery, "samples", 1)
        self._add_cost_counter(delivery, "total_us", delay_us)
        self._observe_cost_max(delivery, "max_us", delay_us)

    def _add_producer_counter(
        self,
        section: dict[str, Any],
        field: str,
        increment: int,
    ) -> None:
        current = int(section[field])
        if increment == 0:
            return
        if current >= self._counter_max or increment > self._counter_max - current:
            section[field] = self._counter_max
            self._producer["saturated"] = True
            return
        section[field] = current + increment

    def _aggregate_producer_report(self, event: WorkflowProgressEvent) -> None:
        report = event.payload
        if report["saturated"]:
            self._producer["saturated"] = True
        self._add_producer_counter(
            self._producer,
            "reports",
            1,
        )
        for field in _PRODUCER_COUNTER_FIELDS:
            self._add_producer_counter(
                self._producer,
                field,
                int(report[field]),
            )
        terminal_handoff = cast(
            dict[str, Any],
            self._producer["terminal_handoffs"],
        )
        self._add_producer_counter(
            terminal_handoff,
            str(report["terminal_handoff"]),
            1,
        )

    @property
    def _node_limit(self) -> int:
        return self._limits.topology_node_max_items

    @property
    def _edge_limit(self) -> int:
        return self._limits.topology_edge_max_items

    @property
    def _retained_bytes_limit(self) -> int:
        return self._limits.combined_max_decoded_bytes

    @property
    def _recent_event_limit(self) -> int:
        return self._limits.recent_event_max_items

    @property
    def _counter_max(self) -> int:
        return self._limits.identity_max_integer

    def _touch(self) -> None:
        self.revision = min(self._counter_max, self.revision + 1)
        self.updated_at = time.time()

    def _increment_counter(self, attribute: str) -> None:
        value = int(getattr(self, attribute))
        setattr(self, attribute, min(self._counter_max, value + 1))

    def _reject(self, reason: str) -> bool:
        self._increment_counter("_rejected")
        self._rejected_by_reason[reason] = min(
            self._counter_max,
            self._rejected_by_reason[reason] + 1,
        )
        return False

    def _accept(self, event: WorkflowProgressEvent) -> bool:
        self._increment_counter("_accepted")
        kind = event.kind.value
        self._accepted_by_kind[kind] = min(
            self._counter_max,
            self._accepted_by_kind[kind] + 1,
        )
        if event.truncated:
            self._increment_counter("_truncated")
        self._touch()
        return True

    def _placeholder(self, node_id: str, label: str | None = None) -> dict[str, Any]:
        from django_ray.workflow.previews import (
            WorkflowOutputPreviewAvailability,
            unavailable_workflow_output_preview,
        )

        return {
            "node_id": node_id,
            "kind": "task",
            "label": label or node_id,
            "callable_path": None,
            "dependencies": [],
            "runtime_env": {"mode": "inherit"},
            "ray_options": {},
            "state": "PENDING",
            "progress": None,
            "execution": {},
            "started_at": None,
            "finished_at": None,
            "error": None,
            "output_preview": unavailable_workflow_output_preview(
                WorkflowOutputPreviewAvailability.NOT_REQUESTED
            ),
        }

    def _candidate_node(self, node_id: str, label: str | None = None) -> dict[str, Any]:
        node = self.nodes.get(node_id)
        return copy.deepcopy(node) if node is not None else self._placeholder(node_id, label)

    def _recent_event(
        self,
        node: dict[str, Any],
        event: str,
        occurred_at: float,
    ) -> dict[str, Any]:
        return {
            "node_id": node["node_id"],
            "event": event,
            "state": node["state"],
            "label": node["label"],
            "timestamp": occurred_at,
        }

    def _commit(
        self,
        *,
        node_updates: dict[str, dict[str, Any]] | None = None,
        edge_additions: set[tuple[str, str]] | None = None,
        recent_event: dict[str, Any] | None = None,
        discard_progress: bool = False,
    ) -> str | None:
        node_updates = {} if node_updates is None else dict(node_updates)
        edge_additions = set() if edge_additions is None else edge_additions
        evicted_nodes = 0
        if discard_progress:
            for node_id, previous in self.nodes.items():
                candidate = node_updates.get(node_id, previous)
                if candidate["progress"] is not None:
                    node_updates[node_id] = {**candidate, "progress": None}
                    evicted_nodes += 1
        new_node_count = sum(node_id not in self.nodes for node_id in node_updates)
        if len(self.nodes) + new_node_count > self._node_limit:
            return "node_limit"
        new_edges = edge_additions - self.edges
        if len(self.edges) + len(new_edges) > self._edge_limit:
            return "edge_limit"

        node_sizes = {
            node_id: canonical_workflow_progress_retained_size(node)
            for node_id, node in node_updates.items()
        }
        edge_sizes = {
            edge: canonical_workflow_progress_retained_size({"source": edge[0], "target": edge[1]})
            for edge in new_edges
        }
        retained_events = [
            (event, size)
            for event, size in zip(self.events, self._event_sizes, strict=True)
            if not discard_progress or event["event"] != "PROGRESS"
        ]
        candidate_events = [event for event, _size in retained_events]
        candidate_event_sizes = [size for _event, size in retained_events]
        event_payload_bytes = sum(candidate_event_sizes)
        evicted_events = len(self.events) - len(candidate_events)
        if recent_event is not None and self._recent_event_limit:
            candidate_events.append(recent_event)
            recent_event_size = canonical_workflow_progress_retained_size(recent_event)
            candidate_event_sizes.append(recent_event_size)
            event_payload_bytes += recent_event_size
            excess = len(candidate_events) - self._recent_event_limit
            if excess > 0:
                event_payload_bytes -= sum(candidate_event_sizes[:excess])
                del candidate_events[:excess]
                del candidate_event_sizes[:excess]

        node_payload_bytes = self._node_payload_bytes
        pending_output_preview_count = self._pending_output_preview_count
        map_counter_reserve_bytes = self._map_counter_reserve_bytes
        for node_id, size in node_sizes.items():
            node_payload_bytes += size - self._node_sizes.get(node_id, 0)
            previous = self.nodes.get(node_id)
            map_counter_reserve_bytes += self._map_counter_reserve(node_updates[node_id])
            if previous is not None:
                map_counter_reserve_bytes -= self._map_counter_reserve(previous)
            if previous is not None and previous["output_preview"]["availability"] == "PENDING":
                pending_output_preview_count -= 1
            if node_updates[node_id]["output_preview"]["availability"] == "PENDING":
                pending_output_preview_count += 1
        edge_payload_bytes = self._edge_payload_bytes + sum(edge_sizes.values())
        retained_bytes = workflow_progress_retained_state_size(
            plan_bytes=self._plan_size,
            node_bytes=node_payload_bytes,
            node_count=len(self.nodes) + new_node_count,
            edge_bytes=edge_payload_bytes,
            edge_count=len(self.edges) + len(new_edges),
            event_bytes=event_payload_bytes,
            event_count=len(candidate_events),
        )
        terminal_retained_bytes = (
            retained_bytes
            + pending_output_preview_count * _PENDING_PREVIEW_TERMINAL_RESERVE_BYTES
            + map_counter_reserve_bytes
        )
        if terminal_retained_bytes > self._retained_bytes_limit:
            return "retained_bytes_limit"

        for node_id, node in node_updates.items():
            self.nodes[node_id] = node
            self._node_sizes[node_id] = node_sizes[node_id]
        self.edges.update(new_edges)
        self._edge_sizes.update(edge_sizes)
        self.events = candidate_events
        self._event_sizes = candidate_event_sizes
        self._node_payload_bytes = node_payload_bytes
        self._edge_payload_bytes = edge_payload_bytes
        self._event_payload_bytes = event_payload_bytes
        self._retained_bytes = retained_bytes
        self._pending_output_preview_count = pending_output_preview_count
        self._map_counter_reserve_bytes = map_counter_reserve_bytes
        self._add_cost_counter(self._replaceable, "evicted_nodes", evicted_nodes)
        self._add_cost_counter(self._replaceable, "evicted_events", evicted_events)
        return None

    def _map_counter_reserve(self, node: dict[str, Any]) -> int:
        """Reserve numeric growth without erasing observed map counts on eviction."""
        if node["kind"] != "map" or node["state"] in _TERMINAL_NODE_STATES:
            return 0
        fanout = node["fanout"]
        if not isinstance(fanout, dict):
            return 0
        maximum = {
            **fanout,
            "submitted_items": self._counter_max,
            "completed_items": self._counter_max,
            "in_flight_items": self._counter_max,
            "input_exhausted": False,
        }
        return max(
            0,
            canonical_workflow_progress_retained_size(maximum)
            - canonical_workflow_progress_retained_size(fanout),
        )

    def _node_event_candidate(
        self,
        event: WorkflowProgressEvent,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
        payload = event.payload
        node_id = payload["node_id"]
        label = payload.get("label")
        node = self._candidate_node(node_id, label)
        occurred_at = _event_timestamp(event.occurred_at)
        terminal = node["state"] in _TERMINAL_NODE_STATES
        recent_event: dict[str, Any] | None = None

        if node_id in self._settled_nodes and event.kind not in {
            WorkflowProgressEventKind.NODE_REGISTERED,
            WorkflowProgressEventKind.SUBMITTED,
        }:
            return {}, None

        if event.kind is WorkflowProgressEventKind.NODE_SETTLED:
            node["state"] = payload["state"]
            node["finished_at"] = occurred_at
            if node["state"] == "SUCCEEDED":
                node["error"] = None
                node["started_at"] = node["started_at"] or occurred_at
                if payload["execution"] is not None:
                    node["execution"] = copy.deepcopy(payload["execution"])
                if payload["output_preview"] is not None:
                    node["output_preview"] = copy.deepcopy(payload["output_preview"])
                node["progress"] = None
                progress = payload["progress"]
                if progress is not None:
                    node["progress"] = {
                        "current": progress["total"],
                        "total": progress["total"],
                        "percent": 100.0,
                        "message": progress["message"],
                        "metrics": copy.deepcopy(progress["metrics"]),
                        "updated_at": occurred_at,
                    }
            else:
                node["error"] = payload["error"]
                from django_ray.workflow.previews import (
                    WorkflowOutputPreviewAvailability,
                    unavailable_workflow_output_preview,
                )

                node["output_preview"] = unavailable_workflow_output_preview(
                    WorkflowOutputPreviewAvailability.UNAVAILABLE
                )
                node["progress"] = None
            recent_event = self._recent_event(
                node, "COMPLETED" if node["state"] == "SUCCEEDED" else "FAILED", occurred_at
            )
        elif event.kind is WorkflowProgressEventKind.NODE_REGISTERED:
            node["label"] = label
            node["callable_path"] = payload["callable_path"]
            node["runtime_env"] = copy.deepcopy(payload["runtime_env"])
            node["ray_options"] = copy.deepcopy(payload["ray_options"])
        elif event.kind is WorkflowProgressEventKind.MAP_REGISTERED:
            node["kind"] = "map"
            node["label"] = label
            fanout = node.get("fanout")
            if not isinstance(fanout, dict):
                fanout = {
                    "submitted_items": 0,
                    "completed_items": 0,
                    "in_flight_items": 0,
                    "input_exhausted": False,
                }
            fanout.update(
                {
                    "max_concurrency": payload["max_concurrency"],
                    "max_items": payload["max_items"],
                }
            )
            node["fanout"] = fanout
            if not terminal:
                node["state"] = "RUNNING"
                node["started_at"] = node["started_at"] or occurred_at
                recent_event = self._recent_event(node, "STARTED", occurred_at)
        elif event.kind is WorkflowProgressEventKind.SUBMITTED:
            node["label"] = label
            node["execution"] = {
                **node["execution"],
                "ray_task_id": payload["ray_task_id"],
            }
            if not terminal:
                recent_event = self._recent_event(node, "SUBMITTED", occurred_at)
        elif event.kind is WorkflowProgressEventKind.STARTED:
            node["label"] = label
            node["execution"] = {
                **node["execution"],
                **copy.deepcopy(payload["execution"]),
            }
            node["started_at"] = node["started_at"] or occurred_at
            if not terminal:
                node["state"] = "RUNNING"
                recent_event = self._recent_event(node, "STARTED", occurred_at)
        elif event.kind is WorkflowProgressEventKind.APPLICATION_PROGRESS:
            if not terminal:
                current = payload["current"]
                total = payload["total"]
                node["progress"] = {
                    "current": current,
                    "total": total,
                    "percent": round(current / total * 100, 1),
                    "message": payload["message"],
                    "metrics": copy.deepcopy(payload["metrics"]),
                    "updated_at": occurred_at,
                }
                recent_event = self._recent_event(node, "PROGRESS", occurred_at)
        elif event.kind is WorkflowProgressEventKind.MAP_PROGRESS:
            node["kind"] = "map"
            # Registration owns the label; replaceable counters cannot grow it.
            fanout = node.get("fanout")
            if not isinstance(fanout, dict):
                fanout = {
                    "max_concurrency": None,
                    "max_items": None,
                    "submitted_items": 0,
                    "completed_items": 0,
                    "in_flight_items": 0,
                    "input_exhausted": False,
                }
            if not terminal:
                submitted = payload["submitted"]
                completed = payload["completed"]
                input_exhausted = payload["input_exhausted"]
                if node["state"] == "PENDING":
                    node["state"] = "RUNNING"
                    node["started_at"] = node["started_at"] or occurred_at
                fanout.update(
                    {
                        "submitted_items": submitted,
                        "completed_items": completed,
                        "in_flight_items": submitted - completed,
                        "input_exhausted": input_exhausted,
                    }
                )
                node["fanout"] = fanout
                if input_exhausted:
                    percent = 100.0 if submitted == 0 else round(completed / submitted * 100, 1)
                    node["progress"] = {
                        "current": completed,
                        "total": submitted,
                        "percent": percent,
                        "message": "Collecting bounded map results",
                        "metrics": copy.deepcopy(fanout),
                        "updated_at": occurred_at,
                    }
                recent_event = self._recent_event(node, "PROGRESS", occurred_at)
            else:
                node["fanout"] = fanout
        elif event.kind is WorkflowProgressEventKind.OUTPUT_PREVIEW:
            current_availability = node["output_preview"]["availability"]
            next_preview = copy.deepcopy(payload["output_preview"])
            next_availability = next_preview["availability"]
            final_availabilities = {
                "AVAILABLE",
                "REDACTED",
                "TOO_LARGE",
                "UNSUPPORTED",
                "FAILED",
                "UNAVAILABLE",
                "OMITTED_BY_POLICY",
            }
            if node["state"] != "FAILED" and current_availability not in final_availabilities:
                if next_availability in final_availabilities:
                    node["output_preview"] = next_preview
                elif (
                    next_availability == "PENDING"
                    and current_availability == "NOT_REQUESTED"
                    and node["state"] != "SUCCEEDED"
                ):
                    node["output_preview"] = next_preview
        elif event.kind is WorkflowProgressEventKind.COMPLETED:
            node["label"] = label
            if not terminal:
                node["state"] = "SUCCEEDED"
                node["finished_at"] = occurred_at
                if node["kind"] == "map":
                    fanout = node["fanout"]
                    submitted = fanout["submitted_items"]
                    fanout.update(
                        {
                            "completed_items": submitted,
                            "in_flight_items": 0,
                            "input_exhausted": True,
                        }
                    )
                if node["progress"] is not None:
                    node["progress"]["current"] = node["progress"]["total"]
                    node["progress"]["percent"] = 100.0
                    node["progress"]["updated_at"] = occurred_at
                    if node["kind"] == "map":
                        node["progress"]["metrics"] = copy.deepcopy(node["fanout"])
                recent_event = self._recent_event(node, "COMPLETED", occurred_at)
        elif event.kind is WorkflowProgressEventKind.FAILED:
            node["label"] = label
            if not terminal:
                from django_ray.workflow.previews import (
                    WorkflowOutputPreviewAvailability,
                    unavailable_workflow_output_preview,
                )

                node["state"] = "FAILED"
                node["finished_at"] = occurred_at
                node["error"] = payload["error"]
                node["output_preview"] = unavailable_workflow_output_preview(
                    WorkflowOutputPreviewAvailability.UNAVAILABLE
                )
                recent_event = self._recent_event(node, "FAILED", occurred_at)
        return {node_id: node}, recent_event

    def ingest(self, wire: bytes) -> bool:
        """Decode, fence, and atomically retain one bounded event."""
        handler_wall_started = _wall_time_ns()
        handler_cpu_started = _process_cpu_ns()
        received_at_us = _utc_time_us()
        ingest_cost = cast(dict[str, Any], self._cost["ingest"])
        self._add_cost_counter(ingest_cost, "calls_received", 1)
        if type(wire) is bytes:
            self._add_cost_counter(ingest_cost, "wire_bytes_received", len(wire))
        try:
            if not self.accepting_updates:
                self._add_cost_counter(ingest_cost, "post_disable_calls", 1)
                return False
            try:
                # Preserve the existing fence-before-payload contract. Rejected
                # wrong-run calls remain visible in received bytes/calls and
                # handler cost, but are not successful decoded-kind or delay
                # samples for this run.
                event = decode_workflow_progress_event(
                    wire,
                    expected_run_identity=self.run_identity,
                    limits=self._limits,
                )
            except WorkflowProgressProtocolError as error:
                reason = (
                    "fence_mismatch"
                    if getattr(error, "reason", None) == "fence_mismatch"
                    else "protocol_error"
                )
                return self._reject(reason)

            self._add_cost_counter(ingest_cost, "decoded_calls", 1)
            self._add_cost_counter(
                ingest_cost["decoded_by_kind"],
                event.kind.value,
                1,
            )
            self._record_delivery_delay(event, received_at_us)
            if event.kind is WorkflowProgressEventKind.INITIALIZED:
                return self._reject("unexpected_initialized")
            if event.kind is WorkflowProgressEventKind.PRODUCER_REPORT:
                self._aggregate_producer_report(event)
                return self._accept(event)
            if event.kind is WorkflowProgressEventKind.NODE_SETTLED:
                settled_node = self.nodes.get(event.payload["node_id"])
                if settled_node is None or settled_node["kind"] == "map":
                    return self._reject("protocol_error")

            replaceable = event.kind in {
                WorkflowProgressEventKind.APPLICATION_PROGRESS,
                WorkflowProgressEventKind.MAP_PROGRESS,
            }
            node_updates: dict[str, dict[str, Any]] = {}
            edge_additions: set[tuple[str, str]] = set()
            recent_event = None
            if event.kind is WorkflowProgressEventKind.EDGES_REGISTERED:
                for edge in event.payload["edges"]:
                    source = edge["source"]
                    target = edge["target"]
                    edge_additions.add((source, target))
            else:
                node_updates, recent_event = self._node_event_candidate(event)

            rejection = self._commit(
                node_updates=node_updates,
                edge_additions=edge_additions,
                recent_event=recent_event,
            )
            if rejection == "retained_bytes_limit" and replaceable:
                # A valid observational update may be dropped under pressure.
                # Keep this separate from corrupt/rejected lifecycle ingress,
                # which intentionally prevents a complete graph publication.
                if event.kind is WorkflowProgressEventKind.MAP_PROGRESS:
                    node_id = event.payload["node_id"]
                    previous = self.nodes.get(node_id)
                    # Numeric growth is reserved for retained maps. An
                    # out-of-order update can also introduce a map, so always
                    # try retaining its real counts without the display data.
                    # If that cannot fit, reject rather than silently accepting
                    # an incomplete graph or manufacturing zero fanout later.
                    minimal = {node_id: {**node_updates[node_id], "progress": None}}
                    minimal_rejection = self._commit(node_updates=minimal)
                    if minimal_rejection is not None:
                        return self._reject(minimal_rejection)
                    self._add_cost_counter(
                        self._replaceable,
                        "evicted_nodes",
                        int(previous is not None and previous["progress"] is not None),
                    )
                self._add_cost_counter(self._replaceable, "dropped_updates", 1)
                return self._accept(event)
            if rejection == "retained_bytes_limit" and not replaceable:
                # Retry atomically with replaceable display data removed. Keep
                # observed map counts, task states, topology and failure data.
                # A failed retry must leave even the progress data unchanged.
                rejection = self._commit(
                    node_updates=node_updates,
                    edge_additions=edge_additions,
                    recent_event=recent_event,
                    discard_progress=True,
                )
            if rejection is not None:
                return self._reject(rejection)
            if event.kind is WorkflowProgressEventKind.NODE_SETTLED:
                if (
                    event.payload["node_id"] not in self._settled_nodes
                    and "capture_report" in event.payload
                ):
                    self._capture.add(event.payload["capture_report"])
                self._settled_nodes.add(event.payload["node_id"])
            return self._accept(event)
        finally:
            self._record_ingest_handler_cost(
                wall_started=handler_wall_started,
                cpu_started=handler_cpu_started,
            )

    def disable(self) -> None:
        """Drain future leaf reports without mutating this obsolete snapshot."""
        self.accepting_updates = False

    def snapshot(self) -> dict[str, Any]:
        build_wall_started = _wall_time_ns()
        build_cpu_started = _process_cpu_ns()
        snapshot_cost = cast(dict[str, Any], self._cost["snapshot"])
        self._add_cost_counter(snapshot_cost, "calls", 1)
        states = [node["state"] for node in self.nodes.values()]
        completed = states.count("SUCCEEDED")
        failed = states.count("FAILED")
        total = len(states)
        terminal = completed + failed
        dependencies: dict[str, list[str]] = {node_id: [] for node_id in self.nodes}
        for source, target in self.edges:
            dependencies.setdefault(target, []).append(source)
        workflow_terminal = bool(failed or (total and terminal == total))
        nodes = []
        for node_id in sorted(self.nodes):
            node = copy.deepcopy(self.nodes[node_id])
            if workflow_terminal and node["output_preview"]["availability"] == "PENDING":
                from django_ray.workflow.previews import (
                    WorkflowOutputPreviewAvailability,
                    unavailable_workflow_output_preview,
                )

                node["output_preview"] = unavailable_workflow_output_preview(
                    WorkflowOutputPreviewAvailability.UNAVAILABLE
                )
            node["dependencies"] = sorted(dependencies.get(node_id, []))
            nodes.append(node)
        edges = [{"source": source, "target": target} for source, target in sorted(self.edges)]
        cost = copy.deepcopy(self._cost)
        snapshot = {
            "schema_version": WORKFLOW_PROGRESS_SCHEMA_VERSION,
            "workflow_id": f"django-ray:{self.task_execution_pk}",
            "run_identity": copy.deepcopy(self.run_identity),
            "plan": copy.deepcopy(self.plan_summary),
            "revision": self.revision,
            "state": "FAILED"
            if failed
            else ("SUCCEEDED" if total and terminal == total else "RUNNING"),
            "total_nodes": total,
            "completed_nodes": completed,
            "failed_nodes": failed,
            "running_nodes": states.count("RUNNING"),
            "pending_nodes": states.count("PENDING"),
            "progress_percent": round(terminal / total * 100, 1) if total else 0.0,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "graph": {
                "nodes": nodes,
                "edges": edges,
            },
            "recent_events": copy.deepcopy(self.events),
            "ingress": {
                "accepted": self._accepted,
                "rejected": self._rejected,
                "truncated": self._truncated,
                "accepted_by_kind": dict(self._accepted_by_kind),
                "rejected_by_reason": dict(self._rejected_by_reason),
                "retained_bytes": self._retained_bytes
                + (
                    self._pending_output_preview_count * _PENDING_PREVIEW_TERMINAL_RESERVE_BYTES
                    if workflow_terminal
                    else 0
                ),
                "retained_nodes": len(self.nodes),
                "retained_edges": len(self.edges),
                "cost": cost,
                "producer": copy.deepcopy(self._producer),
                **(
                    {"capture": self._capture.snapshot()}
                    if self._capture.snapshot()["reports"]
                    else {}
                ),
                "replaceable": dict(self._replaceable),
            },
        }
        build_wall_ns = max(0, _wall_time_ns() - build_wall_started)
        build_cpu_ns = max(0, _process_cpu_ns() - build_cpu_started)
        self._add_cost_counter(snapshot_cost, "build_wall_ns_total", build_wall_ns)
        self._observe_cost_max(snapshot_cost, "build_wall_ns_max", build_wall_ns)
        self._add_cost_counter(snapshot_cost, "build_cpu_ns_total", build_cpu_ns)
        self._observe_cost_max(snapshot_cost, "build_cpu_ns_max", build_cpu_ns)
        cost["saturated"] = self._cost["saturated"]
        cost_snapshot = cast(dict[str, Any], cost["snapshot"])
        for field in (
            "calls",
            "build_wall_ns_total",
            "build_wall_ns_max",
            "build_cpu_ns_total",
            "build_cpu_ns_max",
        ):
            cost_snapshot[field] = snapshot_cost[field]
        return snapshot


class WorkflowProgressActor:
    """Ingest-only Ray surface for one bounded, fenced progress collector."""

    def __init__(
        self,
        initialization_event: bytes,
        *,
        limits: WorkflowProgressLimits = WORKFLOW_PROGRESS_LIMITS_V1,
    ) -> None:
        self.__collector = _WorkflowProgressCollector(
            initialization_event,
            limits=limits,
        )

    def ingest(self, wire: bytes) -> bool:
        """Ingest one canonical event through the only data-bearing actor RPC."""
        return self.__collector.ingest(wire)

    def disable(self) -> None:
        """Disable the collector without exposing a data-mutation control."""
        self.__collector.disable()

    def snapshot(self) -> dict[str, Any]:
        """Return one detached schema-v2 snapshot and bounded diagnostics."""
        return self.__collector.snapshot()


_TERMINAL_NODE_STATES = frozenset({"SUCCEEDED", "FAILED"})


def _event_timestamp(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
