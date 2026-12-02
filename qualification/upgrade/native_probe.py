"""A fresh installed-version process; no synthetic terminal task transitions."""

from __future__ import annotations

import base64
import json
import signal
import subprocess
import sys
import time
from pathlib import Path

TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "LOST", "EXPIRED"}
PAYLOAD = "native-upgrade:" + "x" * 2048


def snapshot(fields=None, expected=None):
    from django.apps import apps
    from django.core.serializers.json import DjangoJSONEncoder
    from django.db.models import Model

    from django_ray.models import RayTaskExecution, TaskAttempt

    class Encoder(DjangoJSONEncoder):
        def default(self, o):
            if isinstance(o, (bytes, memoryview)):
                return {"base64": base64.b64encode(o).decode()}
            return super().default(o)

    models: list[type[Model]] = [RayTaskExecution, TaskAttempt]
    models.extend(
        model
        for model in apps.get_app_config("django_ray").get_models()
        if model.__name__.startswith("WorkflowProgress")
    )
    result = {}
    for model in models:
        if fields is not None and model.__name__ not in fields:
            continue
        names = fields[model.__name__] if fields else [f.attname for f in model._meta.fields]
        query = model.objects.order_by("pk")
        if expected is not None:
            query = query.filter(
                pk__in=[row[model._meta.pk.attname] for row in expected[model.__name__]["rows"]]
            )
        result[model.__name__] = {"fields": names, "rows": list(query.values(*names))}
    return json.loads(json.dumps(result, cls=Encoder))


def read_history(root, history_file="history.json"):
    from django.conf import settings
    from django.tasks import task_backends

    from django_ray.input_storage import load_task_input
    from django_ray.models import RayTaskExecution
    from django_ray.result_storage import load_result_reference

    expected = json.loads((root / history_file).read_text())
    ids = [r["task_id"] for r in expected["RayTaskExecution"]["rows"]]
    fields = {name: value["fields"] for name, value in expected.items()}
    assert snapshot(fields, expected) == expected, "historical rows changed"
    for identity in ids:
        row = RayTaskExecution.objects.get(task_id=identity)
        if settings.RUNNER == "ray_job":
            from django_ray.conf.settings import get_settings
            from django_ray.runtime.runtime_env import (
                RuntimeEnvSnapshotError,
                runtime_env_for_execution,
            )

            envelope = json.loads(row.runtime_env_json)
            assert envelope["format"] == "django-ray.runtime-env.encrypted"
            resolved = runtime_env_for_execution(row)
            assert resolved.spec["env_vars"]["QUALIFICATION_RUNTIME_MARKER"] == "delivered"
            assert Path(resolved.spec["working_dir"]).name == "runtime.zip"
            # Missing and wrong retained keys must reject before invocation.
            for keys in ({}, {"fixture": "A" * 43}):
                config = dict(get_settings(), RUNTIME_ENV_ENCRYPTION_KEYS=keys)
                try:
                    runtime_env_for_execution(row, config=config)
                except RuntimeEnvSnapshotError:
                    pass
                else:
                    raise AssertionError("invalid RuntimeEnv key was accepted")
        assert row.input_reference
        args, kwargs = load_task_input(
            args_json=row.args_json,
            kwargs_json=row.kwargs_json,
            input_reference=row.input_reference,
        )
        assert args[1] == PAYLOAD and kwargs == {}
        if args[0] == "success":
            from qualification.upgrade.native_workflow import read_graph

            assert row.workflow_run_id is not None
            read_graph(row)
        result = task_backends["default"].get_result(identity)
        assert result.id == identity
        if row.state == "SUCCEEDED":
            assert row.result_reference
            assert json.loads(load_result_reference(row.result_reference)) == {
                "value": 42,
                "payload": PAYLOAD,
            }
    assert snapshot(fields, expected) == expected, "history reads changed stored records"
    return len(ids)


def transition_crash_lease_policy(*, restore=False):
    """Use the operator command only between stopped candidate fixture cohorts."""
    from io import StringIO

    from django.core.management import call_command

    from django_ray.models import RayTaskExecution, TaskWorkerLease

    # This database belongs only to the finite native fixture. No old/current
    # manager can overlap either call, and the command independently refuses
    # active leases (including stale ones) and RUNNING/CANCELLING tasks.
    assert not RayTaskExecution.objects.exclude(state__in=TERMINAL).exists()
    history = snapshot()
    leases = list(TaskWorkerLease.objects.order_by("pk").values())
    output = StringIO()
    expected_seconds, seconds, expected_revision = (6, 60, 2) if restore else (60, 6, 1)
    call_command(
        "django_ray_lease_policy",
        set_seconds=seconds,
        expected_seconds=expected_seconds,
        expected_revision=expected_revision,
        all_lease_users_stopped=True,
        stdout=output,
        stderr=StringIO(),
    )
    assert len(output.getvalue().encode()) <= 1024
    report = json.loads(output.getvalue())
    assert report == {
        "schema_version": 1,
        "scope": "worker_lease_policy",
        "status": "mismatch" if restore else "matched",
        "configured_seconds": 6,
        "lease_seconds": seconds,
        "revision": expected_revision + 1,
    }
    assert snapshot() == history, "lease policy transition changed history"
    assert list(TaskWorkerLease.objects.order_by("pk").values()) == leases
    assert not TaskWorkerLease.objects.filter(is_active=True).exists()
    return {
        "expected_seconds": expected_seconds,
        "expected_revision": expected_revision,
        "lease_seconds": seconds,
        "revision": report["revision"],
        "history_preserved": True,
        "leases_preserved": True,
        "active_leases": 0,
        "nonterminal": 0,
    }


def run_work(root, *, check_completion_encoding=False):
    import ray
    from django.conf import settings
    from django.core.management import call_command
    from django.db import connection, connections

    from django_ray.lifecycle import request_task_cancellation, retry_task
    from django_ray.models import RayTaskExecution, TaskWorkerLease
    from qualification.upgrade.native_tasks import controlled

    for name in (
        "retry-again",
        "success-invocations",
        *(
            f"{prefix}-{case}"
            for prefix in ("started", "release")
            for case in ("success", "failure", "retry", "cancelled")
        ),
    ):
        (root / name).unlink(missing_ok=True)
    call_command("migrate", verbosity=0)
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA journal_mode=WAL")
            assert cursor.fetchone() == ("wal",)
    tasks = {
        case: controlled.enqueue(case, PAYLOAD)
        for case in ("success", "failure", "retry", "cancelled")
    }
    ids = [task.id for task in tasks.values()]
    # The inventory is deliberately read-only. Actual old managers, not a fixture
    # update, must settle these rows before backup can proceed.
    before = snapshot()
    assert RayTaskExecution.objects.filter(task_id__in=ids, state="QUEUED").count() == 4
    assert snapshot() == before
    cancelled = RayTaskExecution.objects.get(task_id=tasks["cancelled"].id)
    outcome = request_task_cancellation(
        cancelled.pk,
        expected_attempt_number=cancelled.attempt_number,
        expected_execution_generation=cancelled.execution_generation,
    )
    assert outcome.state == "CANCELLED"
    manager = None
    crash = {}
    encoding_failure = None
    worker_modes = None
    log = (root / "manager.log").open("wb")

    def start_manager():
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "django",
                "django_ray_worker",
                *(["--cluster", "auto"] if settings.RUNNER == "ray_core" else []),
                "--concurrency",
                "1",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
        )

    def start_ray():
        ray.init(
            address="local",
            num_cpus=1,
            num_gpus=0,
            object_store_memory=128 * 1024 * 1024,
            include_dashboard=settings.RUNNER == "ray_job",
        )

    def stop_ray():
        import psutil

        children = psutil.Process().children(recursive=True)
        ray.shutdown()
        _, alive = psutil.wait_procs(children, timeout=15)
        assert not [p for p in alive if p.status() != psutil.STATUS_ZOMBIE]

    try:
        start_ray()
        manager = start_manager()

        def wait(predicate):
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if manager.poll() is not None:
                    raise RuntimeError("manager exited during work")
                if value := predicate():
                    return value
                time.sleep(0.1)
            raise TimeoutError("native upgrade observation timed out")

        wait(lambda: (root / "started-success").exists())
        before = snapshot()
        assert RayTaskExecution.objects.get(task_id=tasks["success"].id).state == "RUNNING"
        assert snapshot() == before
        if settings.CRASH_MANAGER:
            original = RayTaskExecution.objects.get(task_id=tasks["success"].id)
            identity = (original.ray_job_id, original.attempt_number, original.execution_generation)
            assert original.claimed_by_worker
            if settings.RUNNER == "ray_job":
                assert identity[0]
            manager.kill()
            assert manager.wait(timeout=10) == -signal.SIGKILL
            stopped = RayTaskExecution.objects.get(pk=original.pk)
            assert (
                stopped.state == "RUNNING"
                and stopped.claimed_by_worker == original.claimed_by_worker
            )
            assert (root / "success-invocations").read_text() == "x"
            if settings.RUNNER == "ray_core":
                # A Core ObjectRef is not an adoptable Job capability. Retire
                # every old Ray child before an explicit side-effect-free retry.
                stop_ray()
                start_ray()
            manager = start_manager()
            if settings.RUNNER == "ray_job":
                adopted = wait(
                    lambda: (
                        RayTaskExecution.objects.filter(pk=original.pk, state="RUNNING")
                        .exclude(claimed_by_worker=original.claimed_by_worker)
                        .exclude(claimed_by_worker__isnull=True)
                        .first()
                    )
                )
                assert (
                    adopted.ray_job_id,
                    adopted.attempt_number,
                    adopted.execution_generation,
                ) == identity
                crash = {
                    "signal": "SIGKILL",
                    "running_blocker_preserved": True,
                    "owner_changed": True,
                    "same_job_attempt_generation": True,
                }
            else:
                lost = wait(
                    lambda: RayTaskExecution.objects.filter(pk=original.pk, state="LOST").first()
                )
                assert (lost.attempt_number, lost.execution_generation) == identity[1:]
                assert (root / "success-invocations").read_text() == "x"
                assert not (root / "release-success").exists()
                retried = retry_task(
                    lost.pk,
                    allowed_states=("LOST",),
                    expected_attempt_number=lost.attempt_number,
                    expected_execution_generation=lost.execution_generation,
                )
                assert retried is not None
                assert retried.attempt_number == lost.attempt_number + 1
                assert retried.execution_generation == lost.execution_generation + 1
                crash = {
                    "signal": "SIGKILL",
                    "running_blocker_preserved": True,
                    "old_ray_children_retired": True,
                    "lost_without_automatic_retry": True,
                    "explicit_retry_new_attempt_generation": True,
                    "retry_then_claim_generation_advances": 2,
                }
        for case in ("success", "failure", "retry"):
            (root / f"release-{case}").touch()
        wait(
            lambda: RayTaskExecution.objects.filter(
                task_id=tasks["retry"].id, state="FAILED"
            ).exists()
        )
        retry = RayTaskExecution.objects.get(task_id=tasks["retry"].id)
        (root / "retry-again").touch()
        assert (
            retry_task(
                retry,
                expected_attempt_number=retry.attempt_number,
                expected_execution_generation=retry.execution_generation,
            )
            is not None
        )
        wait(
            lambda: (
                RayTaskExecution.objects.filter(task_id__in=ids, state__in=TERMINAL).count() == 4
            )
        )
        states = {
            case: RayTaskExecution.objects.get(task_id=task.id).state
            for case, task in tasks.items()
        }
        assert states == {
            "success": "SUCCEEDED",
            "failure": "FAILED",
            "retry": "SUCCEEDED",
            "cancelled": "CANCELLED",
        }
        assert not (root / "started-cancelled").exists()
        if settings.CRASH_MANAGER:
            completed = RayTaskExecution.objects.get(task_id=tasks["success"].id)
            if settings.RUNNER == "ray_job":
                assert (
                    completed.ray_job_id,
                    completed.attempt_number,
                    completed.execution_generation,
                ) == identity
                invocations = 1
            else:
                assert (completed.attempt_number, completed.execution_generation) == (
                    identity[1] + 1,
                    identity[2] + 2,
                )
                invocations = 2
            assert (root / "success-invocations").read_text() == "x" * invocations
            crash["application_invocations"] = invocations
        if settings.RUNNER == "ray_job":
            for case in ("success", "failure", "retry"):
                assert RayTaskExecution.objects.get(task_id=tasks[case].id).ray_job_id
        if check_completion_encoding:
            from django_ray.execution_codec import (
                ExecutionCompletionSource,
                ExecutionIdentity,
                decode_execution_completion,
            )

            marker = root / "encoding-invocations"
            assert not marker.exists()
            encoded_task = controlled.enqueue("completion-encoding", PAYLOAD)
            wait(
                lambda: RayTaskExecution.objects.filter(
                    task_id=encoded_task.id, state__in=TERMINAL
                ).exists()
            )
            row = RayTaskExecution.objects.get(task_id=encoded_task.id)
            assert row.state == "FAILED" and row.attempt_number == 1
            assert marker.read_text() == "x"
            assert row.error_message == (
                "Task completion could not be encoded (non-finite float). "
                "Application effects may have occurred; assess them before manually retrying."
            )
            assert not row.error_traceback
            if settings.RUNNER == "ray_job":
                decoded = decode_execution_completion(
                    row.completion_data,
                    expected_identity=ExecutionIdentity(
                        row.pk, str(row.task_id), row.attempt_number, row.execution_generation
                    ),
                    expected_execution_protocol_version=row.execution_protocol_version,
                )
                assert decoded.source is ExecutionCompletionSource.ACCEPTED_VERSIONED_V1
                assert decoded.completion.retryable is False
                assert decoded.completion.success is False
                assert decoded.completion.exception_type == "RayExecutionCompletionEncodingError"
            encoding_failure = {
                "state": row.state,
                "application_invocations": 1,
                "attempt_number": row.attempt_number,
                "identity_bearing_job_completion": settings.RUNNER == "ray_job",
            }
        if (
            check_completion_encoding
            and settings.RUNNER == "ray_core"
            and not settings.CRASH_MANAGER
        ):
            from qualification.upgrade.worker_modes import run as observe_worker_modes

            assert settings.WORKER_MODE_PROBE is True
            # Reuse this owned Ray process only after the original CLI manager
            # is gone. The additional managers never overlap each other.
            manager.send_signal(signal.SIGINT)
            assert manager.wait(timeout=10) == 128 + signal.SIGINT
            worker_modes = observe_worker_modes(snapshot)
    finally:
        try:
            if manager is not None:
                stop_signal = signal.SIGINT if settings.RUNNER == "ray_core" else signal.SIGTERM
                if manager.poll() is None:
                    manager.send_signal(stop_signal)
                try:
                    manager.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    manager.kill()
                    manager.wait(timeout=5)
                    raise
                # Native Ray replaces the SIGTERM handler. SIGINT retains the
                # manager's graceful drain/shutdown handler on both versions.
                assert manager.returncode == 128 + stop_signal, manager.returncode
        finally:
            # Ray 2.56 has no wait_for_processes argument. Observe the owned
            # descendants explicitly so old Ray cannot overlap the next phase.
            stop_ray()
            log.close()
    assert not TaskWorkerLease.objects.filter(is_active=True).exists()
    assert not RayTaskExecution.objects.exclude(state__in=TERMINAL).exists()
    connections.close_all()
    return {
        "states": states,
        "queued_blockers": 4,
        "running_blocker": True,
        "manager_exit": manager.returncode,
        "active_leases": 0,
        "nonterminal": 0,
        "runner": settings.RUNNER,
        "manager_crash": crash,
        "completion_encoding_failure": encoding_failure,
        "worker_modes": worker_modes,
    }


def main():
    if len(sys.argv) != 4 or not __debug__:
        raise SystemExit("expected phase, installed module and receipt")
    phase, expected_module, receipt = sys.argv[1:]
    if phase not in {
        "baseline-run",
        "baseline-read",
        "candidate-read",
        "candidate-run",
        "candidate-legacy-failure",
        "baseline-post-write",
    }:
        raise SystemExit("invalid native upgrade phase")
    import django_ray

    assert str(Path(django_ray.__file__).resolve()) == expected_module
    from qualification.upgrade.contract import BASELINE_VERSION, CANDIDATE_VERSION

    assert django_ray.__version__ == (
        CANDIDATE_VERSION if phase.startswith("candidate") else BASELINE_VERSION
    )
    import django

    carrier_refusal = None
    if phase == "candidate-read":
        from qualification.upgrade.carriers import verify_retired_carriers

        carrier_refusal = verify_retired_carriers()
    django.setup()
    from django.conf import settings
    from django.core.management import call_command

    root = settings.ROOT
    observations = {}
    if phase == "candidate-legacy-failure":
        from qualification.upgrade.legacy_failure import run

        Path(receipt).write_text(
            json.dumps(
                {
                    "phase": phase,
                    "version": django_ray.__version__,
                    "module": expected_module,
                    "observations": run(root),
                }
            )
        )
        return

    if carrier_refusal is not None:
        observations["retired_carriers"] = carrier_refusal
    if phase == "baseline-post-write":
        from django.db import connection
        from django.db.migrations.recorder import MigrationRecorder

        with connection.cursor() as cursor:
            if connection.vendor == "sqlite":
                cursor.execute("PRAGMA query_only=ON")
                cursor.execute("PRAGMA query_only")
                assert cursor.fetchone() == (1,)
            else:
                cursor.execute("SET default_transaction_read_only=on")
                cursor.execute("SHOW default_transaction_read_only")
                assert cursor.fetchone() == ("on",)
        for migration_name in (
            "0027_workflow_reporting_diagnostics",
            "0028_worker_lease_policy",
            "0029_lease_engine_and_hot_indexes",
            "0030_ray_target_pool_and_attempt_provenance",
        ):
            assert (
                MigrationRecorder.Migration.objects.filter(
                    app="django_ray", name=migration_name
                ).count()
                == 1
            )
        observations["post_write_tasks_read"] = read_history(root, "candidate-history.json")
        assert observations["post_write_tasks_read"] == 9
        observations["database_read_only"] = True
        observations["migrations_retained"] = True
    if phase == "candidate-read":
        call_command("migrate", verbosity=0)
    if phase != "baseline-run":
        observations["historical_tasks"] = read_history(root)
    if phase.endswith("-run"):
        if phase == "candidate-run" and settings.CRASH_MANAGER:
            observations["lease_policy"] = {
                "before_crash": transition_crash_lease_policy(),
            }
        observations.update(run_work(root, check_completion_encoding=phase == "candidate-run"))
        if phase == "candidate-run" and settings.CRASH_MANAGER:
            # run_work has proved manager/Ray exit and a fully settled cohort.
            # Restore the default for subsequent fresh candidate processes.
            observations["lease_policy"]["after_drain"] = transition_crash_lease_policy(
                restore=True
            )
        if phase == "baseline-run":
            (root / "history.json").write_text(json.dumps(snapshot()))
            observations["historical_tasks"] = read_history(root)
        else:
            original = json.loads((root / "history.json").read_text())
            fields = {name: value["fields"] for name, value in original.items()}
            (root / "candidate-history.json").write_text(json.dumps(snapshot(fields)))
    if settings.RUNNER == "ray_job":
        observations["encrypted_runtime_env_preserved"] = True
        observations["missing_and_wrong_keys_rejected"] = True
    from django.db import connection

    graph_refused = phase == "baseline-post-write" and connection.vendor == "postgresql"
    observations["workflow_graphs_read"] = (
        0 if graph_refused else (2 if phase == "baseline-post-write" else 1)
    )
    observations["read_only_graph_lock_refused"] = graph_refused
    Path(receipt).write_text(
        json.dumps(
            {
                "phase": phase,
                "version": django_ray.__version__,
                "module": expected_module,
                "observations": observations,
            }
        )
    )


def _manager_log_tail(log: Path) -> str:
    """Bound content read at observed EOF before decoding the diagnostic suffix."""
    maximum_chars = 65_536
    try:
        with log.open("rb") as stream:
            end = stream.seek(0, 2)
            size = min(end, 4 * maximum_chars + 3)
            stream.seek(end - size)
            raw = stream.read(size)
    except OSError:
        return "<manager log unavailable>"
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    return text[-maximum_chars:]


def _run_with_diagnostics() -> None:
    try:
        main()
    except Exception:
        from django.conf import settings

        print(_manager_log_tail(settings.ROOT / "manager.log"), flush=True)
        raise


if __name__ == "__main__":
    _run_with_diagnostics()
