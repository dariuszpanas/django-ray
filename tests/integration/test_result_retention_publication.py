"""Exercise retention between cloud result offload and manager publication."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO, StringIO
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from django_ray import result_storage
from django_ray import worker as worker_services
from django_ray.management.commands.django_ray_worker import Command
from django_ray.models import RayTaskExecution, TaskAttempt, TaskState
from django_ray.runner.ray_core import RayCoreCompletion
from django_ray.runtime import entrypoint, import_utils

_PAYLOAD = {"data": "x" * 2048}
_TASK = "tests.retention.return_large_result"


class _ProviderError(Exception):
    def __init__(self, status: int) -> None:
        self.code = status


class _S3Client:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.modified: dict[str, datetime] = {}

    def put_object(self, **kwargs: Any) -> None:
        assert kwargs["IfNoneMatch"] == "*"
        if kwargs["Key"] in self.objects:
            raise _ProviderError(412)
        self.objects[kwargs["Key"]] = kwargs["Body"]
        self.modified[kwargs["Key"]] = timezone.now()

    def head_object(self, **kwargs: Any) -> dict[str, Any]:
        if kwargs["Key"] not in self.objects:
            raise _ProviderError(404)
        return {
            "LastModified": self.modified[kwargs["Key"]],
            "ContentLength": len(self.objects[kwargs["Key"]]),
            "ETag": '"original"',
        }

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        return {**self.head_object(**kwargs), "Body": BytesIO(self.objects[kwargs["Key"]])}

    def delete_object(self, **kwargs: Any) -> None:
        assert kwargs["IfMatch"] == '"original"'
        del self.objects[kwargs["Key"]]


class _GCSBlob:
    def __init__(self) -> None:
        self.payload: bytes | None = None
        self.updated = timezone.now()
        self.generation = 0

    def upload_from_string(self, payload: bytes, **kwargs: Any) -> None:
        assert kwargs["if_generation_match"] == 0
        if self.payload is not None:
            raise _ProviderError(412)
        self.payload = payload
        self.size = len(payload)
        self.generation += 1
        self.updated = timezone.now()

    def reload(self) -> None:
        if self.payload is None:
            raise _ProviderError(404)

    def exists(self) -> bool:
        return self.payload is not None

    def download_as_bytes(self, *, start: int, end: int, if_generation_match: int) -> bytes:
        assert if_generation_match == self.generation and self.payload is not None
        return self.payload[start : end + 1]

    def delete(self, *, if_generation_match: int) -> None:
        assert if_generation_match == self.generation
        self.payload = None


@pytest.fixture(params=["s3", "gcs"])
def aged_result(
    request: pytest.FixtureRequest,
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
) -> RayTaskExecution:
    """Use real storage adapters with provider timestamps that outlive deduplication."""
    backend = request.param
    settings.DJANGO_RAY = {
        **settings.DJANGO_RAY,
        "MAX_RESULT_SIZE_BYTES": 1024,
        "MAX_TASK_ATTEMPTS": 3,
        "RESULT_STORAGE_BACKEND": backend,
        f"RESULT_STORAGE_{backend.upper()}_BUCKET": "results",
    }
    aged_at = timezone.now() - timedelta(days=60)
    client = _S3Client()
    blobs: defaultdict[str, _GCSBlob] = defaultdict(_GCSBlob)
    if backend == "s3":
        monkeypatch.setattr(result_storage, "get_or_create_s3_client", lambda **_kw: client)
    else:
        gcs = SimpleNamespace(bucket=lambda _bucket: SimpleNamespace(blob=blobs.__getitem__))
        monkeypatch.setattr(result_storage, "get_or_create_gcs_client", lambda **_kw: gcs)
    if legacy:
        storage = result_storage.get_result_storage_backend()
        reference = storage.store(serialized_result=json.dumps(_PAYLOAD))
    else:
        _, reference = entrypoint._prepare_completion_result(
            _PAYLOAD,
            task_execution_pk=None,
            attempt_number=None,
            execution_generation=None,
            allow_result_offload=True,
        )
    assert reference is not None
    for key in client.objects:
        client.modified[key] = aged_at
    for blob in blobs.values():
        blob.updated = aged_at
    return RayTaskExecution.objects.create(
        task_id="old-owner",
        callable_path=_TASK,
        state=TaskState.SUCCEEDED,
        finished_at=aged_at,
        result_reference=reference,
    )


@pytest.fixture
def legacy() -> bool:
    return False


def _purge(aged_result: RayTaskExecution) -> dict[str, int]:
    output = StringIO()
    call_command(
        "django_ray_purge_executions",
        older_than_days=30,
        delete=True,
        skip_leases=True,
        format="json",
        stdout=output,
    )
    assert not RayTaskExecution.objects.filter(pk=aged_result.pk).exists()
    counts = json.loads(output.getvalue())["counts"]
    assert counts["results_failed"] == 0
    return counts


@pytest.mark.django_db(transaction=True)
def test_unshared_aged_cloud_result_is_reclaimed(aged_result: RayTaskExecution) -> None:
    assert _purge(aged_result)["results_deleted"] == 1
    assert not result_storage.external_result_blob_exists(aged_result.result_reference)


@dataclass
class _PendingResult:
    worker: Command
    task: RayTaskExecution
    wire: str
    reference: str

    def publish(self) -> None:
        task = self.task
        if task.ray_job_id:
            self.worker.active_tasks[task.pk] = task.ray_job_id
            self.worker.active_task_identities[task.pk] = (
                task.attempt_number,
                task.execution_generation,
            )
            assert self.worker.poll_ray_job_completions() == 1
        else:
            completion = RayCoreCompletion(
                task.pk, task.attempt_number, task.execution_generation, self.wire
            )
            assert self.worker._apply_ray_core_completion(completion)
        task.refresh_from_db()


@pytest.fixture(params=["core", "job"])
def pending_result(
    request: pytest.FixtureRequest, aged_result: RayTaskExecution, monkeypatch: pytest.MonkeyPatch
) -> _PendingResult:
    """Stop after a real executor offload but before the manager consumes its receipt."""
    job = request.param == "job"
    worker = Command(stdout=StringIO())
    worker.execution_mode = "ray" if job else "local"
    worker._create_lease("default")
    task = RayTaskExecution.objects.create(
        task_id="new-owner",
        callable_path=aged_result.callable_path,
        state=TaskState.RUNNING,
        claimed_by_worker=worker.worker_id,
        ray_job_id="raysubmit_retention" if job else None,
    )
    monkeypatch.setattr(entrypoint, "bootstrap_django", lambda: None)
    monkeypatch.setattr(import_utils, "resolve_task_callable", lambda _path: lambda: _PAYLOAD)
    identity = worker._execution_completion_identity(task)
    wire = str(
        entrypoint.execute_task(
            task.callable_path,
            "[]",
            "{}",
            task_execution_pk=task.pk,
            task_id=task.task_id,
            attempt_number=task.attempt_number,
            execution_generation=task.execution_generation,
            ray_job_driver=job,
            allow_result_offload=True,
            _completion_identity=identity,
            _execution_protocol_version=task.execution_protocol_version,
        )
    )
    task.refresh_from_db()
    assert task.completion_data == (wire if job else None)
    receipt = json.loads(wire)
    assert receipt["success"] and receipt["result"] is None
    reference = receipt["result_reference"]
    assert reference != aged_result.result_reference
    assert json.loads(result_storage.load_result_reference(reference)) == _PAYLOAD
    assert task.state == TaskState.RUNNING
    return _PendingResult(worker, task, wire, reference)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
@pytest.mark.parametrize(
    "purge_first", [True, False], ids=["before-publication", "after-publication"]
)
def test_identical_cloud_result_survives_retention(
    aged_result: RayTaskExecution, pending_result: _PendingResult, purge_first: bool
) -> None:
    if purge_first:
        assert _purge(aged_result)["results_deleted"] == 1
    pending_result.publish()
    if not purge_first:
        assert _purge(aged_result)["results_deleted"] == 1

    task = pending_result.task
    assert task.state == TaskState.SUCCEEDED
    assert task.result_reference == pending_result.reference
    assert TaskAttempt.objects.get(execution=task).result_reference == task.result_reference
    assert json.loads(result_storage.load_result_reference(task.result_reference)) == _PAYLOAD


@pytest.mark.django_db(transaction=True)
def test_missing_offload_fails_without_replaying_task(pending_result: _PendingResult) -> None:
    assert result_storage.delete_result_reference(pending_result.reference)
    pending_result.publish()

    task = pending_result.task
    assert task.state == TaskState.FAILED
    assert f"Task {task.pk} completed" not in pending_result.worker.stdout.getvalue()
    assert "missing before publication" in str(task.error_message)
    assert task.attempt_number == 1
    assert task.result_reference is None
    attempt = TaskAttempt.objects.get(execution=task)
    assert attempt.state == TaskState.FAILED
    assert attempt.result_reference is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("failures", "expected_reads"), [(1, 2), (5, 3)])
def test_publication_check_retries_only_metadata(
    pending_result: _PendingResult,
    monkeypatch: pytest.MonkeyPatch,
    failures: int,
    expected_reads: int,
) -> None:
    provider, method = (
        (_S3Client, "head_object")
        if pending_result.reference.startswith("s3://")
        else (_GCSBlob, "reload")
    )
    original = getattr(provider, method)
    checks = 0

    def transient(client: Any, **kwargs: Any) -> Any:
        nonlocal checks
        checks += 1
        assert not connection.in_atomic_block
        if checks <= failures:
            raise TimeoutError
        return original(client, **kwargs)

    monkeypatch.setattr(provider, method, transient)
    pending_result.publish()
    assert checks == expected_reads
    if failures < expected_reads:
        assert pending_result.task.state == TaskState.SUCCEEDED
        assert pending_result.task.result_reference == pending_result.reference
    else:
        assert pending_result.task.state == TaskState.FAILED
        assert pending_result.task.attempt_number == 1
        assert pending_result.task.result_reference is None


@pytest.mark.django_db(transaction=True)
def test_slow_publication_check_cannot_outlive_lease(
    pending_result: _PendingResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, method = (
        (_S3Client, "head_object")
        if pending_result.reference.startswith("s3://")
        else (_GCSBlob, "reload")
    )
    original = getattr(provider, method)
    started, release, finished = Event(), Event(), Event()

    def blocked(client: Any, **kwargs: Any) -> Any:
        started.set()
        try:
            release.wait(5)
            return original(client, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(provider, method, blocked)
    monkeypatch.setattr(worker_services, "_PUBLICATION_TIMEOUT_SECONDS", 0.5)
    try:
        pending_result.publish()
        assert started.is_set() and not finished.is_set()
        assert not pending_result.worker.lease_ownership_lost
        assert "timed out" in str(pending_result.task.error_message)
    finally:
        release.set()
        assert finished.wait(2)

    # A late successful read must never publish or requeue the result.
    task = pending_result.task
    task.refresh_from_db()
    assert task.state == TaskState.FAILED
    assert task.attempt_number == 1
    assert task.result_reference is None
    assert TaskAttempt.objects.get(execution=task).state == TaskState.FAILED
