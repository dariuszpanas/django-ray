"""Unit tests for #700 Slice 2: RAY_TARGETS backend pools and attempt provenance."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import CommandError
from django.tasks import task as django_task
from django.tasks.signals import task_started

from django_ray.backends import (
    RayTaskBackend,
    _resolve_backend_alias_for_queue,
    build_task_context,
    build_task_context_for_active_execution,
)
from django_ray.conf.defaults import TARGET_POOL_MAX_TARGETS
from django_ray.conf.targets import (
    decode_target_pool,
    encode_target_pool,
    normalize_target_pool,
)
from django_ray.lifecycle import (
    cancel_task,
    expire_queued_tasks,
    promote_legacy_ray_target,
    record_failure,
    record_lost,
    request_task_cancellation,
    request_task_retry,
    retry_task,
    start_task,
    succeed_task,
)
from django_ray.models import RayTaskExecution, TaskAttempt, TaskState, TaskWorkerLease
from django_ray.observability import get_attempt_history, get_task_summary
from django_ray.ray_job_protocol import STRICT_RAY_JOB_REQUEST_REFERENCE_SUBMISSION_ID_PREFIX
from django_ray.ray_job_request_storage import release_ray_job_request_reservation
from django_ray.runner.base import SubmissionHandle
from django_ray.runtime.context import durable_task_execution
from django_ray.runtime.runtime_env import resolve_runtime_env_profile, runtime_env_for_storage
from django_ray.worker.claimer import (
    claim_and_process_tasks,
    handoff_unsubmitted_task,
    load_ray_backend_queue_configuration,
    parse_queues,
)
from django_ray.worker.dispatcher import persist_submission_tracking, release_submission_tracking


@django_task
def _sample_pool_task(value: int) -> int:
    return value + 1


def _two_cluster_targets() -> dict[str, dict[str, Any]]:
    return {
        "gpu-a": {
            "RAY_ADDRESS": "https://ray-gpu-a.internal:8265",
            "DASHBOARD_URL": "https://dash-gpu-a.example.com",
            "WEIGHT": 2,
            "PRIORITY": 0,
            "STATE": "active",
        },
        "gpu-b": {
            "RAY_ADDRESS": "https://ray-gpu-b.internal:8265",
            "DASHBOARD_URL": None,
            "WEIGHT": 1,
            "PRIORITY": 1,
            "STATE": "active",
        },
    }


def test_target_pool_normalize_encode_decode_roundtrip_and_rejections() -> None:
    config = {"TARGETS": _two_cluster_targets()}
    normalized = normalize_target_pool(["gpu-a", "gpu-b"], config=config)
    assert normalized == ("gpu-a", "gpu-b")

    encoded = encode_target_pool(normalized)
    assert encoded == '["gpu-a","gpu-b"]'
    assert decode_target_pool(encoded) == ("gpu-a", "gpu-b")
    assert decode_target_pool(None) == ()
    assert decode_target_pool("") == ()

    # normalize_target_pool rejections
    for bad in ("gpu-a", b"gpu-a", 123, {"gpu-a"}, []):
        with pytest.raises(ImproperlyConfigured):
            normalize_target_pool(bad, config=config)

    too_many = [f"t-{i}" for i in range(TARGET_POOL_MAX_TARGETS + 1)]
    with pytest.raises(ImproperlyConfigured, match="at most"):
        normalize_target_pool(too_many, config=config)

    with pytest.raises(ImproperlyConfigured, match="must match"):
        normalize_target_pool(["GPU_BAD"], config=config)
    with pytest.raises(ImproperlyConfigured, match="must match"):
        normalize_target_pool([123], config=config)
    with pytest.raises(ImproperlyConfigured, match="duplicate"):
        normalize_target_pool(["gpu-a", "gpu-a"], config=config)
    with pytest.raises(ImproperlyConfigured, match="unknown Ray target"):
        normalize_target_pool(["gpu-a", "gpu-missing"], config=config)

    # encode_target_pool rejections
    for bad_seq in ("gpu-a", b"gpu-a", 42, [], too_many):
        with pytest.raises(ValueError):
            encode_target_pool(bad_seq)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="invalid Ray target key"):
        encode_target_pool(["BAD"])
    with pytest.raises(ValueError, match="duplicate Ray target key"):
        encode_target_pool(["gpu-a", "gpu-a"])

    # decode_target_pool rejections
    with pytest.raises(ValueError, match="JSON string"):
        decode_target_pool(123)  # type: ignore[arg-type]
    for bad_json in (
        "{not-json",
        "{}",
        "[]",
        '["BAD_KEY"]',
        "[123]",
        '["gpu-a","gpu-a"]',
        "[" + ",".join(f'"t-{i}"' for i in range(TARGET_POOL_MAX_TARGETS + 1)) + "]",
    ):
        with pytest.raises(ValueError):
            decode_target_pool(bad_json)


@pytest.mark.django_db
def test_backend_ray_targets_enqueue_persists_pool_intent_without_address_pinning(
    settings: Any,
) -> None:
    settings.DJANGO_RAY = {
        "RUNNER": "ray_job",
        "RAY_ADDRESS": "http://legacy-default:8265",
        "TARGETS": _two_cluster_targets(),
    }

    backend = RayTaskBackend(
        "gpu_pool",
        {
            "QUEUES": ["default"],
            "OPTIONS": {
                "RAY_TARGETS": ["gpu-a", "gpu-b"],
                "RAY_JOB_ONLY": True,
            },
        },
    )
    assert backend.ray_target_keys == ("gpu-a", "gpu-b")
    assert backend.ray_target_pool == '["gpu-a","gpu-b"]'
    assert backend.ray_target_address is None
    assert backend.ray_address is None

    result = backend.enqueue(_sample_pool_task, (41,), {})
    execution = RayTaskExecution.objects.get(task_id=result.id)
    assert execution.ray_target_pool == '["gpu-a","gpu-b"]'
    assert execution.ray_target_address is None
    assert execution.ray_target_key is None
    assert execution.ray_address is None

    # Mutual exclusion with RAY_ADDRESS fails fast.
    with pytest.raises(ImproperlyConfigured, match="cannot configure both"):
        RayTaskBackend(
            "conflict",
            {
                "OPTIONS": {
                    "RAY_ADDRESS": "http://legacy-default:8265",
                    "RAY_TARGETS": ["gpu-a"],
                }
            },
        )

    # Unknown target key fails fast.
    with pytest.raises(ImproperlyConfigured, match="unknown Ray target"):
        RayTaskBackend(
            "missing_target",
            {"OPTIONS": {"RAY_TARGETS": ["gpu-a", "unknown-cluster"]}},
        )


@pytest.mark.django_db
def test_shared_queue_alias_disambiguation_uses_ray_target_pool(
    settings: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    settings.DJANGO_RAY = {
        "RUNNER": "ray_job",
        "RAY_ADDRESS": "http://legacy-default:8265",
        "TARGETS": {
            **_two_cluster_targets(),
            "cpu-a": {"RAY_ADDRESS": "https://ray-cpu-a.internal:8265"},
        },
    }
    settings.TASKS = {
        "default": {
            "BACKEND": "django_ray.backends.RayTaskBackend",
            "QUEUES": ["shared"],
            "OPTIONS": {"RAY_TARGETS": ["cpu-a"]},
        },
        "gpu": {
            "BACKEND": "django_ray.backends.RayTaskBackend",
            "QUEUES": ["shared"],
            "OPTIONS": {"RAY_TARGETS": ["gpu-a", "gpu-b"]},
        },
        "malformed": {
            "BACKEND": "django_ray.backends.RayTaskBackend",
            "QUEUES": ["shared"],
            "OPTIONS": {"RAY_TARGETS": "not-a-sequence"},
        },
    }

    assert (
        _resolve_backend_alias_for_queue(
            "shared",
            ray_target_pool='["gpu-a","gpu-b"]',
        )
        == "gpu"
    )

    execution = RayTaskExecution.objects.create(
        task_id="pool-alias-ctx-1",
        callable_path=f"{__name__}._sample_pool_task",
        queue_name="shared",
        state=TaskState.QUEUED,
        ray_target_pool='["gpu-a","gpu-b"]',
        ray_target_address=None,
    )
    ctx = build_task_context(execution, task=_sample_pool_task, args=[1], kwargs={})
    assert ctx.task_result.backend == "gpu"

    with durable_task_execution(
        task_pk=execution.pk,
        task_id=execution.task_id,
        attempt_number=1,
        execution_generation=1,
    ):
        active_ctx = build_task_context_for_active_execution(
            _sample_pool_task,
            args=[1],
            kwargs={},
        )
    assert active_ctx.task_result.backend == "gpu"

    seen_backends: list[str] = []

    def _on_started(sender: Any, task_result: Any, **kwargs: Any) -> None:
        seen_backends.append(str(task_result.backend))

    task_started.connect(_on_started, sender=RayTaskBackend)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            assert start_task(execution, worker_id="worker-pool-alias") is True
    finally:
        task_started.disconnect(_on_started, sender=RayTaskBackend)
    assert seen_backends == ["gpu"]


@pytest.mark.django_db
def test_claimer_configuration_handles_ray_targets_pools(settings: Any) -> None:
    settings.DJANGO_RAY = {
        "RUNNER": "ray_job",
        "RAY_ADDRESS": "http://legacy-default:8265",
        "TARGETS": _two_cluster_targets(),
    }
    settings.TASKS = {
        "gpu": {
            "BACKEND": "django_ray.backends.RayTaskBackend",
            "QUEUES": ["gpu"],
            "OPTIONS": {"RAY_TARGETS": ["gpu-a", "gpu-b"]},
        }
    }

    class _FakeCommand:
        def __init__(self) -> None:
            self._ray_backend_queue_configuration = None
            self._ray_job_queue_affinity = None
            self.stdout = SimpleNamespace(write=lambda _msg: None)
            self.style = SimpleNamespace(NOTICE=lambda s: s)

        def _load_ray_backend_queue_configuration(self) -> Any:
            return load_ray_backend_queue_configuration(self)

        def _load_ray_job_queue_affinity(self) -> Any:
            from django_ray.worker.claimer import load_ray_job_queue_affinity

            return load_ray_job_queue_affinity(self)

        def _requested_worker_family(self, opts: dict[str, Any]) -> str:
            from django_ray.worker.claimer import requested_worker_family

            return requested_worker_family(self, opts)

        def _enforce_queue_affinity(
            self,
            queues: list[str],
            *,
            worker_family: str,
            allow_filter: bool,
        ) -> list[str]:
            from django_ray.worker.claimer import enforce_queue_affinity

            return enforce_queue_affinity(
                self,
                queues,
                worker_family=worker_family,
                allow_filter=allow_filter,
            )

    cmd = _FakeCommand()
    config = load_ray_backend_queue_configuration(cmd)
    assert config.queues == ("gpu",)
    assert config.ray_targets_by_alias == {"gpu": None}
    assert parse_queues(cmd, {"all_queues": True, "ray_job": True}) == ["gpu"]

    # Ray Core --all-queues without --local/--cluster rejects pool-only alias.
    settings.DJANGO_RAY = {**settings.DJANGO_RAY, "RUNNER": "ray_core"}
    cmd._ray_backend_queue_configuration = None
    with pytest.raises(CommandError, match="require a non-empty RAY_ADDRESS"):
        parse_queues(cmd, {"all_queues": True})

    # Conflicting RAY_ADDRESS + RAY_TARGETS fails with CommandError.
    settings.TASKS = {
        "bad": {
            "BACKEND": "django_ray.backends.RayTaskBackend",
            "QUEUES": ["gpu"],
            "OPTIONS": {
                "RAY_ADDRESS": "http://legacy:8265",
                "RAY_TARGETS": ["gpu-a"],
            },
        }
    }
    cmd._ray_backend_queue_configuration = None
    with pytest.raises(CommandError, match="cannot configure both"):
        load_ray_backend_queue_configuration(cmd)

    # Unknown target key in RAY_TARGETS fails with CommandError.
    settings.TASKS = {
        "bad_target": {
            "BACKEND": "django_ray.backends.RayTaskBackend",
            "QUEUES": ["gpu"],
            "OPTIONS": {"RAY_TARGETS": ["missing-target"]},
        }
    }
    cmd._ray_backend_queue_configuration = None
    with pytest.raises(CommandError, match="unknown Ray target"):
        load_ray_backend_queue_configuration(cmd)


@pytest.mark.django_db
def test_lifecycle_archives_attempt_provenance_and_resets_target_key_without_pinning_pool() -> None:
    now = datetime.now(UTC)
    stored_env = runtime_env_for_storage(resolve_runtime_env_profile(None), task_id="prov-retry-1")
    execution = RayTaskExecution.objects.create(
        task_id="prov-retry-1",
        callable_path="tasks.run",
        state=TaskState.RUNNING,
        attempt_number=1,
        execution_generation=3,
        claimed_by_worker="worker-1",
        started_at=now,
        last_heartbeat_at=now,
        ray_target_pool='["gpu-a","gpu-b"]',
        ray_target_address=None,
        ray_target_key="gpu-a",
        ray_job_id="raysubmit_attempt1",
        ray_address="https://ray-gpu-a.internal:8265",
        runtime_env_profile=stored_env.profile,
        runtime_env_json=stored_env.serialized,
        runtime_env_hash=stored_env.digest,
    )

    # promote_legacy_ray_target must NEVER pin a pooled execution onto one attempt's address.
    assert promote_legacy_ray_target(execution) is False
    assert execution.ray_target_address is None

    # Automatic retry via record_failure(retry=True) archives Attempt 1 and clears attempt fields.
    assert (
        record_failure(
            execution,
            error_message="transient worker OOM",
            retry=True,
            expected_attempt_number=1,
            expected_execution_generation=3,
        )
        is True
    )
    execution.refresh_from_db()
    assert execution.state == TaskState.QUEUED
    assert execution.attempt_number == 2
    assert execution.execution_generation == 4
    assert execution.ray_target_pool == '["gpu-a","gpu-b"]'
    assert execution.ray_target_address is None
    assert execution.ray_target_key is None
    assert execution.ray_job_id is None
    assert execution.ray_address is None

    attempt_1 = TaskAttempt.objects.get(execution=execution, attempt_number=1)
    assert attempt_1.state == TaskState.FAILED
    assert attempt_1.execution_generation == 3
    assert attempt_1.ray_target_key == "gpu-a"
    assert attempt_1.ray_job_id == "raysubmit_attempt1"
    assert attempt_1.ray_address == "https://ray-gpu-a.internal:8265"

    # Attempt 2 runs on failover cluster gpu-b and fails terminally, then manual retry runs.
    assert start_task(execution, worker_id="worker-2") is True
    execution.refresh_from_db()
    assert execution.execution_generation == 5
    execution.ray_target_key = "gpu-b"
    execution.ray_job_id = "raysubmit_attempt2"
    execution.ray_address = "https://ray-gpu-b.internal:8265"
    execution.save(update_fields=["ray_target_key", "ray_job_id", "ray_address"])

    assert (
        record_failure(
            execution,
            error_message="gpu-b node preempted",
            retry=False,
            expected_attempt_number=2,
            expected_execution_generation=5,
        )
        is True
    )
    attempt_2 = TaskAttempt.objects.get(execution=execution, attempt_number=2)
    assert attempt_2.execution_generation == 5
    assert attempt_2.ray_target_key == "gpu-b"
    assert attempt_2.ray_job_id == "raysubmit_attempt2"
    assert attempt_2.ray_address == "https://ray-gpu-b.internal:8265"

    retry_result = request_task_retry(
        execution,
        expected_attempt_number=2,
        expected_execution_generation=5,
    )
    assert retry_result.accepted is True
    execution.refresh_from_db()
    assert execution.state == TaskState.QUEUED
    assert execution.attempt_number == 3
    assert execution.ray_target_pool == '["gpu-a","gpu-b"]'
    assert execution.ray_target_address is None
    assert execution.ray_target_key is None
    assert execution.ray_job_id is None
    assert execution.ray_address is None

    # Attempt 3 succeeds on gpu-a; summary and attempt history expose logical target/job only.
    assert start_task(execution, worker_id="worker-3") is True
    execution.refresh_from_db()
    execution.ray_target_key = "gpu-a"
    execution.ray_job_id = "raysubmit_attempt3"
    execution.ray_address = "https://ray-gpu-a.internal:8265"
    execution.save(update_fields=["ray_target_key", "ray_job_id", "ray_address"])
    assert (
        succeed_task(
            execution,
            result_data="42",
            result_reference=None,
            expected_attempt_number=3,
        )
        is True
    )

    attempt_3 = TaskAttempt.objects.get(execution=execution, attempt_number=3)
    assert attempt_3.execution_generation == 7
    assert attempt_3.ray_target_key == "gpu-a"
    assert attempt_3.ray_job_id == "raysubmit_attempt3"
    assert attempt_3.ray_address == "https://ray-gpu-a.internal:8265"

    summary = get_task_summary(execution)
    assert summary["ray_target_key"] == "gpu-a"
    assert summary["ray_job_id"] == "raysubmit_attempt3"
    assert "ray_address" not in summary

    history = get_attempt_history(execution)
    assert [
        (a["attempt_number"], a["execution_generation"], a["ray_target_key"], a["ray_job_id"])
        for a in history["attempts"]
    ] == [
        (1, 3, "gpu-a", "raysubmit_attempt1"),
        (2, 5, "gpu-b", "raysubmit_attempt2"),
        (3, 7, "gpu-a", "raysubmit_attempt3"),
    ]
    assert all("ray_address" not in a for a in history["attempts"])


@pytest.mark.django_db
def test_legacy_single_address_retry_still_promotes_ray_target_address() -> None:
    now = datetime.now(UTC)
    stored_env = runtime_env_for_storage(
        resolve_runtime_env_profile(None), task_id="legacy-promote-1"
    )
    legacy = RayTaskExecution.objects.create(
        task_id="legacy-promote-1",
        callable_path="tasks.run",
        state=TaskState.FAILED,
        attempt_number=1,
        execution_generation=2,
        started_at=now,
        finished_at=now,
        ray_target_pool=None,
        ray_target_address=None,
        ray_job_id="raysubmit_legacy",
        ray_address="https://legacy-head.internal:8265",
        runtime_env_profile=stored_env.profile,
        runtime_env_json=stored_env.serialized,
        runtime_env_hash=stored_env.digest,
    )

    retried = retry_task(legacy)
    assert retried is not None
    retried.refresh_from_db()
    assert retried.ray_target_address == "https://legacy-head.internal:8265"
    assert retried.ray_address is None
    assert retried.ray_job_id is None

    archived = TaskAttempt.objects.get(execution=legacy, attempt_number=1)
    assert archived.execution_generation == 2
    assert archived.ray_target_key is None
    assert archived.ray_job_id == "raysubmit_legacy"
    assert archived.ray_address == "https://legacy-head.internal:8265"


@pytest.mark.django_db
def test_cancel_lost_expire_claim_handoff_and_reservation_release_handle_target_key() -> None:
    now = datetime.now(UTC)

    # 1. Queued cancellation archives attempt without deferred-query errors.
    queued_cancel = RayTaskExecution.objects.create(
        task_id="prov-queued-cancel",
        callable_path="tasks.run",
        state=TaskState.QUEUED,
        attempt_number=1,
        execution_generation=0,
        ray_target_pool='["gpu-a"]',
    )
    cancel_res = request_task_cancellation(queued_cancel.pk)
    assert cancel_res.accepted is True
    queued_attempt = TaskAttempt.objects.get(execution=queued_cancel, attempt_number=1)
    assert queued_attempt.execution_generation == 0
    assert queued_attempt.ray_target_key is None
    assert queued_attempt.ray_job_id is None
    assert queued_attempt.ray_address is None

    # 2. CANCELLING -> CANCELLED preserves observed handle diagnostics.
    cancelling = RayTaskExecution.objects.create(
        task_id="prov-cancelling",
        callable_path="tasks.run",
        state=TaskState.CANCELLING,
        attempt_number=1,
        execution_generation=2,
        claimed_by_worker="w-c",
        started_at=now,
        ray_target_key="gpu-b",
        ray_job_id="raysubmit_cancel",
        ray_address="https://ray-gpu-b.internal:8265",
    )
    assert cancel_task(cancelling, expected_worker_id="w-c") is True
    cancelled_attempt = TaskAttempt.objects.get(execution=cancelling, attempt_number=1)
    assert cancelled_attempt.execution_generation == 2
    assert cancelled_attempt.ray_target_key == "gpu-b"
    assert cancelled_attempt.ray_job_id == "raysubmit_cancel"
    assert cancelled_attempt.ray_address == "https://ray-gpu-b.internal:8265"

    # 3. LOST preserves observed handle diagnostics.
    lost = RayTaskExecution.objects.create(
        task_id="prov-lost",
        callable_path="tasks.run",
        state=TaskState.RUNNING,
        attempt_number=1,
        execution_generation=4,
        claimed_by_worker="w-lost",
        started_at=now,
        last_heartbeat_at=now,
        ray_target_key="gpu-a",
        ray_job_id="raysubmit_lost",
        ray_address="https://ray-gpu-a.internal:8265",
    )
    assert record_lost(lost, error_message="worker lost") is True
    lost_attempt = TaskAttempt.objects.get(execution=lost, attempt_number=1)
    assert lost_attempt.execution_generation == 4
    assert lost_attempt.ray_target_key == "gpu-a"
    assert lost_attempt.ray_job_id == "raysubmit_lost"
    assert lost_attempt.ray_address == "https://ray-gpu-a.internal:8265"

    # 4. EXPIRED archives execution_generation cleanly.
    expired = RayTaskExecution.objects.create(
        task_id="prov-expired",
        callable_path="tasks.run",
        queue_name="exp-q",
        state=TaskState.QUEUED,
        attempt_number=1,
        execution_generation=0,
        queue_deadline_at=now,
    )
    assert expire_queued_tasks(["exp-q"], now=now) == (expired.pk,)
    expired_attempt = TaskAttempt.objects.get(execution=expired, attempt_number=1)
    assert expired_attempt.execution_generation == 0
    assert expired_attempt.ray_target_key is None

    # 5. persist_submission_tracking and release_submission_tracking round-trip ray_target_key.
    reserved = RayTaskExecution.objects.create(
        task_id="prov-release-dispatcher",
        callable_path="tasks.run",
        state=TaskState.RUNNING,
        attempt_number=1,
        execution_generation=1,
        claimed_by_worker="w-disp",
        started_at=now,
        last_heartbeat_at=now,
        ray_target_pool='["gpu-a","gpu-b"]',
    )
    handle = SubmissionHandle(
        ray_job_id="raysubmit_rel1",
        ray_address="https://ray-gpu-a.internal:8265",
        submitted_at=now,
        ray_target_key="gpu-a",
    )
    assert (
        persist_submission_tracking(
            None,
            reserved,
            handle,
            expected_worker_id="w-disp",
            expected_attempt_number=1,
            expected_execution_generation=1,
            expected_ray_job_id=None,
        )
        is True
    )
    reserved.refresh_from_db()
    assert reserved.ray_target_key == "gpu-a"
    # Mismatched ray_target_key must not release the reservation.
    mismatched_handle = SubmissionHandle(
        ray_job_id="raysubmit_rel1",
        ray_address="https://ray-gpu-a.internal:8265",
        submitted_at=now,
        ray_target_key=None,
    )
    assert (
        release_submission_tracking(
            None,
            reserved,
            mismatched_handle,
            expected_worker_id="w-disp",
            expected_attempt_number=1,
            expected_execution_generation=1,
        )
        is False
    )
    assert (
        release_submission_tracking(
            None,
            reserved,
            handle,
            expected_worker_id="w-disp",
            expected_attempt_number=1,
            expected_execution_generation=1,
        )
        is True
    )
    reserved.refresh_from_db()
    assert reserved.ray_target_key is None
    assert reserved.ray_job_id is None
    assert reserved.ray_address is None
    assert reserved.ray_target_pool == '["gpu-a","gpu-b"]'

    # 6. release_ray_job_request_reservation clears ray_target_key + job handle.
    active_worker_id = "w-rq2-release"
    TaskWorkerLease.objects.create(
        worker_id=active_worker_id,
        hostname="host",
        pid=1234,
        queue_name="default",
        is_active=True,
        last_heartbeat_at=now,
    )
    rq2_job_id = f"{STRICT_RAY_JOB_REQUEST_REFERENCE_SUBMISSION_ID_PREFIX}{'a' * 64}"
    rq2_exec = RayTaskExecution.objects.create(
        task_id="prov-release-rq2",
        callable_path="tasks.run",
        state=TaskState.RUNNING,
        attempt_number=1,
        execution_generation=1,
        claimed_by_worker=active_worker_id,
        started_at=now,
        last_heartbeat_at=now,
        ray_target_pool='["gpu-a","gpu-b"]',
        ray_target_key="gpu-b",
        ray_job_id=rq2_job_id,
        ray_address="https://ray-gpu-b.internal:8265",
        ray_job_request_reference=None,
    )
    rq2_handle = SubmissionHandle(
        ray_job_id=rq2_job_id,
        ray_address="https://ray-gpu-b.internal:8265",
        submitted_at=now,
        ray_target_key="gpu-b",
    )
    assert (
        release_ray_job_request_reservation(
            rq2_exec,
            rq2_handle,
            expected_reference=None,
        )
        is True
    )
    rq2_exec.refresh_from_db()
    assert rq2_exec.ray_target_key is None
    assert rq2_exec.ray_job_id is None
    assert rq2_exec.ray_address is None

    # 7. claim_and_process_tasks and handoff_unsubmitted_task clear ray_target_key.
    stale_queued = RayTaskExecution.objects.create(
        task_id="prov-claim-clear",
        callable_path="tasks.run",
        queue_name="claim-q",
        state=TaskState.QUEUED,
        attempt_number=1,
        execution_generation=0,
        ray_target_pool='["gpu-a","gpu-b"]',
        ray_target_key="gpu-a",
        ray_job_id="raysubmit_stale",
        ray_address="https://ray-gpu-a.internal:8265",
    )
    processed: list[RayTaskExecution] = []

    class _FakeClaimCommand:
        shutdown_requested = False
        drain_mode = False
        lease_identity = SimpleNamespace(worker_id=active_worker_id)
        worker_id = active_worker_id
        ray_core_runner = None
        active_tasks: dict[int, Any] = {}
        sync_mode = False
        execution_mode = "ray"
        lease_ownership_lost = False
        stdout = SimpleNamespace(write=lambda _m: None)
        style = SimpleNamespace(NOTICE=lambda s: s, WARNING=lambda s: s)

        def _active_worker_family(self) -> str:
            return "ray_job"

        def _enforce_queue_affinity(
            self,
            queues: Any,
            *,
            worker_family: str,
            allow_filter: bool,
        ) -> list[str]:
            return list(queues)

        def _lock_authoritative_leases(self, **_kwargs: Any) -> Any:
            return TaskWorkerLease.objects.get(worker_id=active_worker_id)

        def _explicit_protocol_range(self, _lease: Any) -> Any:
            from django_ray.execution_protocol import SUPPORTED_EXECUTION_PROTOCOL_RANGE

            return SUPPORTED_EXECUTION_PROTOCOL_RANGE

        def process_task(self, task: RayTaskExecution) -> None:
            processed.append(task)

        def _authoritative_task_owner(self, task: RayTaskExecution, **_kwargs: Any) -> Any:
            from contextlib import nullcontext

            current = RayTaskExecution.objects.get(pk=task.pk)
            return nullcontext(SimpleNamespace(execution=current))

    cmd = _FakeClaimCommand()
    claimed_count = claim_and_process_tasks(cmd, ["claim-q"], concurrency=1)
    assert claimed_count == 1
    assert len(processed) == 1
    stale_queued.refresh_from_db()
    assert stale_queued.state == TaskState.RUNNING
    assert stale_queued.ray_target_key is None
    assert stale_queued.ray_job_id is None
    assert stale_queued.ray_address is None
    assert stale_queued.ray_target_address is None
    assert stale_queued.ray_target_pool == '["gpu-a","gpu-b"]'

    stale_queued.ray_target_key = "gpu-b"
    stale_queued.save(update_fields=["ray_target_key"])
    handoff_unsubmitted_task(cmd, stale_queued)
    stale_queued.refresh_from_db()
    assert stale_queued.state == TaskState.QUEUED
    assert stale_queued.ray_target_key is None
    assert stale_queued.ray_job_id is None
    assert stale_queued.ray_address is None


@pytest.mark.django_db
def test_ray_job_runner_honors_ray_target_pool_and_fails_closed_without_legacy_fallback(
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pooled executions select active pool targets and never fall back to global RAY_ADDRESS."""
    from django_ray.runner.errors import (
        RayJobRequestPreparationError,
        RayJobRequestPreparationRejection,
    )
    from django_ray.runner.ray_job import RayJobRunner
    from django_ray.worker.dispatcher import build_submission_handle, submit_task_to_ray_core

    now = datetime.now(UTC)
    targets = _two_cluster_targets()
    settings.DJANGO_RAY = {
        "RUNNER": "ray_job",
        "RAY_ADDRESS": "http://legacy-default:8265",
        "TARGETS": targets,
    }
    runner = RayJobRunner(cluster_address="http://legacy-default:8265")

    worker_id = "w-pool-route"
    TaskWorkerLease.objects.create(
        worker_id=worker_id,
        hostname="host",
        pid=2345,
        queue_name="default",
        is_active=True,
        last_heartbeat_at=now,
    )
    stored_env = runtime_env_for_storage(resolve_runtime_env_profile(None), task_id="pool-route-1")
    execution = RayTaskExecution.objects.create(
        task_id="pool-route-1",
        callable_path="tasks.run",
        state=TaskState.RUNNING,
        attempt_number=1,
        execution_generation=1,
        claimed_by_worker=worker_id,
        started_at=now,
        last_heartbeat_at=now,
        ray_target_pool='["gpu-a","gpu-b"]',
        ray_target_address=None,
        args_json="[]",
        kwargs_json="{}",
        runtime_env_profile=stored_env.profile,
        runtime_env_json=stored_env.serialized,
        runtime_env_hash=stored_env.digest,
    )

    # First active target in pool is selected (never http://legacy-default:8265).
    handle = runner.submission_handle(execution)
    assert handle.ray_address == "https://ray-gpu-a.internal:8265"
    assert handle.ray_target_key == "gpu-a"

    # Draining gpu-a diverts new selection to active gpu-b.
    settings.DJANGO_RAY = {
        "RUNNER": "ray_job",
        "RAY_ADDRESS": "http://legacy-default:8265",
        "TARGETS": {
            "gpu-a": {**targets["gpu-a"], "STATE": "draining"},
            "gpu-b": {**targets["gpu-b"], "STATE": "active"},
        },
    }
    diverted = runner.submission_handle(execution)
    assert diverted.ray_address == "https://ray-gpu-b.internal:8265"
    assert diverted.ray_target_key == "gpu-b"

    # Rejects reserving a handle outside the pool (legacy fallback) or for a draining target.
    legacy_handle = SubmissionHandle(
        ray_job_id=runner.submission_id(execution),
        ray_address="http://legacy-default:8265",
        submitted_at=now,
        ray_target_key=None,
    )
    with pytest.raises(RayJobRequestPreparationError) as err:
        runner._reserve_public_submission(
            execution,
            legacy_handle,
            callable_path="tasks.run",
            args_json="[]",
            kwargs_json="{}",
            input_reference=None,
        )
    assert err.value.classification is RayJobRequestPreparationRejection.BINDING_MISMATCH

    draining_handle = SubmissionHandle(
        ray_job_id=runner.submission_id(execution),
        ray_address="https://ray-gpu-a.internal:8265",
        submitted_at=now,
        ray_target_key="gpu-a",
    )
    with pytest.raises(RayJobRequestPreparationError) as err:
        runner._reserve_public_submission(
            execution,
            draining_handle,
            callable_path="tasks.run",
            args_json="[]",
            kwargs_json="{}",
            input_reference=None,
        )
    assert err.value.classification is RayJobRequestPreparationRejection.BINDING_MISMATCH

    # Valid active pool handle reserves cleanly and persists ray_target_key + ray_address.
    assert (
        runner._reserve_public_submission(
            execution,
            diverted,
            callable_path="tasks.run",
            args_json="[]",
            kwargs_json="{}",
            input_reference=None,
        )
        is True
    )
    execution.refresh_from_db()
    assert execution.ray_target_key == "gpu-b"
    assert execution.ray_address == "https://ray-gpu-b.internal:8265"

    # Even after gpu-b transitions to draining, the already-reserved row stays sticky.
    settings.DJANGO_RAY = {
        "RUNNER": "ray_job",
        "RAY_ADDRESS": "http://legacy-default:8265",
        "TARGETS": {
            "gpu-a": {**targets["gpu-a"], "STATE": "draining"},
            "gpu-b": {**targets["gpu-b"], "STATE": "draining"},
        },
    }
    sticky = runner.submission_handle(execution)
    assert sticky.ray_address == "https://ray-gpu-b.internal:8265"
    assert sticky.ray_target_key == "gpu-b"
    assert (
        runner._reserve_public_submission(
            execution,
            sticky,
            callable_path="tasks.run",
            args_json="[]",
            kwargs_json="{}",
            input_reference=None,
        )
        is False
    )

    # Unreserved pooled task fails closed when all targets in the pool are draining or corrupted.
    unreserved = RayTaskExecution.objects.create(
        task_id="pool-route-all-draining",
        callable_path="tasks.run",
        state=TaskState.RUNNING,
        attempt_number=1,
        execution_generation=1,
        claimed_by_worker=worker_id,
        ray_target_pool='["gpu-a","gpu-b"]',
        ray_target_address=None,
    )
    with pytest.raises(RayJobRequestPreparationError) as err:
        runner.submission_handle(unreserved)
    assert err.value.classification is RayJobRequestPreparationRejection.CONFIGURATION

    unreserved.ray_target_pool = "{corrupted"
    with pytest.raises(RayJobRequestPreparationError) as err:
        runner.submission_handle(unreserved)
    assert err.value.classification is RayJobRequestPreparationRejection.CONFIGURATION

    # Reconstructed handles & runner control calls propagate target_key.
    rebuilt = build_submission_handle(None, execution, execution.ray_job_id or "raysubmit_x")
    assert rebuilt.ray_target_key == "gpu-b"
    seen_client_calls: list[tuple[str | None, str | None]] = []

    class _FakeClient:
        def get_job_info(self, _job_id: str) -> Any:
            return SimpleNamespace(status="RUNNING", message=None, metadata={})

        def get_job_logs(self, _job_id: str) -> str:
            return "hello"

        def stop_job(self, _job_id: str) -> bool:
            return True

    def _capture_get_client(
        ray_address: str | None = None,
        *,
        target_key: str | None = None,
    ) -> _FakeClient:
        seen_client_calls.append((ray_address, target_key))
        return _FakeClient()

    monkeypatch.setattr(runner, "_get_client", _capture_get_client)
    assert runner.get_status(rebuilt).status.value == "RUNNING"
    assert runner.get_logs(rebuilt) == "hello"
    assert runner.cancel(rebuilt) is True
    assert seen_client_calls == [
        ("https://ray-gpu-b.internal:8265", "gpu-b"),
        ("https://ray-gpu-b.internal:8265", "gpu-b"),
        ("https://ray-gpu-b.internal:8265", "gpu-b"),
    ]

    # Ray Core dispatcher refuses pooled RAY_TARGETS tasks non-retryably.
    core_failures: list[dict[str, Any]] = []
    fake_core_cmd = SimpleNamespace(
        worker_id=worker_id,
        _fenced_handle_task_failure=lambda _task, **kwargs: core_failures.append(kwargs),
    )
    submit_task_to_ray_core(fake_core_cmd, execution)
    assert len(core_failures) == 1
    assert core_failures[0]["retryable"] is False
    assert "RAY_TARGETS" in core_failures[0]["error_message"]
