"""Smoke-test an installed django-ray wheel and its package contents."""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import io
import json
import tarfile
import zipfile
from datetime import timedelta
from email.parser import Parser
from pathlib import Path
from tempfile import TemporaryDirectory

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

TRANSITIVE_SECURITY_FLOORS = {
    "certifi": "2026.10.19",
    "filelock": "4.2.1",
    "msgpack": "1.2.3",
    "multidict": "6.9.1",
    "opentelemetry-api": "1.45.1",
    "urllib3": "2.8.0",
    "virtualenv": "21.14.13",
}

EXPECTED_TARGET_MODULE_FILES = {
    "django_ray/target/__init__.py",
    "django_ray/target/attestation.py",
    "django_ray/target/capabilities.py",
    "django_ray/target/coordination.py",
    "django_ray/target/execution_codec.py",
    "django_ray/target/execution_evidence.py",
    "django_ray/target/probe.py",
    "django_ray/target/routing.py",
}
EXPECTED_WORKFLOW_MODULE_FILES = {
    "django_ray/workflows.py",
    "django_ray/workflow/__init__.py",
    "django_ray/workflow/_types.py",
    "django_ray/workflow/admin_graph.py",
    "django_ray/workflow/checkpoints.py",
    "django_ray/workflow/concurrency.py",
    "django_ray/workflow/contracts.py",
    "django_ray/workflow/dsl.py",
    "django_ray/workflow/map_transport.py",
    "django_ray/workflow/paged_input.py",
    "django_ray/workflow/plans.py",
    "django_ray/workflow/previews.py",
    "django_ray/workflow/strategy.py",
    "django_ray/workflow/progress/__init__.py",
    "django_ray/workflow/progress/cleanup.py",
    "django_ray/workflow/progress/limits.py",
    "django_ray/workflow/progress/preparation.py",
    "django_ray/workflow/progress/producer.py",
    "django_ray/workflow/progress/protocol.py",
    "django_ray/workflow/progress/publication.py",
    "django_ray/workflow/progress/reads.py",
    "django_ray/workflow/progress/runs.py",
    "django_ray/workflow/progress/spill_capacity.py",
    "django_ray/workflow/progress/storage.py",
    "django_ray/workflow/progress/summary.py",
    "django_ray/workflow/progress/terminal_input.py",
    "django_ray/workflow/progress/capture_diagnostics.py",
    "django_ray/workflow/progress/reporting_diagnostics.py",
    "django_ray/workflow/progress/terminal_capture.py",
}
EXPECTED_FILES = {
    "django_ray/__init__.py",
    "django_ray/admin.py",
    "django_ray/execution_codec.py",
    "django_ray/execution_protocol.py",
    "django_ray/ray_job_protocol.py",
    "django_ray/ray_job_request_storage.py",
    "django_ray/protocol_coordination.py",
    "django_ray/protocol_status.py",
    "django_ray/doctor/__init__.py",
    "django_ray/doctor/__main__.py",
    "django_ray/doctor/contracts.py",
    "django_ray/doctor/probe.py",
    "django_ray/doctor/runner.py",
    "django_ray/doctor/supervisor.py",
    "django_ray/management/commands/django_ray_doctor.py",
    *EXPECTED_TARGET_MODULE_FILES,
    *EXPECTED_WORKFLOW_MODULE_FILES,
    "django_ray/models.py",
    "django_ray/runtime/runtime_env_encryption.py",
    "django_ray/static/django_ray/admin/diagnostics.css",
    "django_ray/static/django_ray/admin/task_live.css",
    "django_ray/static/django_ray/admin/task_live.js",
    "django_ray/static/django_ray/admin/workflow_diagnostics.js",
    "django_ray/static/django_ray/admin/sensitive_task_data.css",
    "django_ray/static/django_ray/admin/sensitive_task_data_theme.js",
    "django_ray/templates/admin/django_ray/sensitive_task_data.html",
    "django_ray/templates/admin/django_ray/sensitive_task_data_limit.html",
    "django_ray/templates/admin/django_ray/raytaskexecution/change_form.html",
    "django_ray/templates/admin/django_ray/taskattempt/change_form.html",
    "django_ray/migrations/0001_initial.py",
    "django_ray/migrations/0014_raytaskexecution_ray_target_address.py",
    "django_ray/migrations/0015_raytaskexecution_task_id_unique.py",
    "django_ray/migrations/0016_raytaskexecution_queue_expiration.py",
    "django_ray/migrations/0017_raytaskexecution_sensitive_data_permission.py",
    "django_ray/migrations/0018_workflow_run_allocation.py",
    "django_ray/migrations/0019_execution_protocol_schema.py",
    "django_ray/migrations/0020_legacy_open_rollback_fence.py",
    "django_ray/migrations/0021_ray_job_request_reference.py",
    "django_ray/migrations/0022_ray_target_persistence.py",
    "django_ray/migrations/0023_ray_task_target_binding.py",
    "django_ray/migrations/0024_ray_target_routes.py",
    "django_ray/migrations/0025_ray_worker_target_capabilities.py",
    "django_ray/migrations/0026_ray_task_target_execution_evidence.py",
    "django_ray/migrations/0027_workflow_reporting_diagnostics.py",
    "django_ray/migrations/0028_worker_lease_policy.py",
    "django_ray/migrations/0029_lease_engine_and_hot_indexes.py",
    "django_ray/migrations/0030_ray_target_pool_and_attempt_provenance.py",
    "django_ray/_blob_storage.py",
    "django_ray/_result_tasks.py",
    "django_ray/_storage_types.py",
    "django_ray/admin_views/__init__.py",
    "django_ray/admin_views/actions.py",
    "django_ray/admin_views/badges.py",
    "django_ray/admin_views/diagnostics.py",
    "django_ray/admin_views/sensitive.py",
    "django_ray/conf/__init__.py",
    "django_ray/conf/defaults.py",
    "django_ray/conf/settings.py",
    "django_ray/conf/targets.py",
    "django_ray/conf/validation.py",
    "django_ray/decorators.py",
    "django_ray/lease_policy.py",
    "django_ray/tracing.py",
    "django_ray/worker/__init__.py",
    "django_ray/worker/claimer.py",
    "django_ray/worker/dispatcher.py",
    "django_ray/worker/loop.py",
    "django_ray/worker/maintenance.py",
    "django_ray/worker/reconciler.py",
    "django_ray/worker/shutdown.py",
    "django_ray/management/commands/django_ray_lease_policy.py",
    "django_ray/management/commands/django_ray_purge_executions.py",
    "django_ray/management/commands/django_ray_replay.py",
    "django_ray/management/commands/django_ray_runtime_env.py",
    "django_ray/management/runtime_env_cursor.py",
    "django_ray/management/runtime_env_maintenance.py",
    "django_ray/management/commands/django_ray_worker.py",
    "django_ray/management/commands/django_ray_purge_inputs.py",
    "django_ray/management/purge_cursor.py",
    "django_ray/management/commands/django_ray_protocol_status.py",
    "django_ray/management/commands/django_ray_worker_ready.py",
    "django_ray/worker_readiness.py",
    "django_ray/runner/ray_core.py",
    "django_ray/runner/ray_job.py",
    "django_ray/runner/target_pool.py",
    "django_ray/runtime/entrypoint.py",
    "django_ray/runtime/remote.py",
}
EXPECTED_MIGRATION_LEAF = (
    "django_ray",
    "0030_ray_target_pool_and_attempt_provenance",
)


def _verify_canonical_module_layout(files: set[str]) -> None:
    target_files = {
        path
        for path in files
        if path.endswith(".py")
        and (
            path.startswith(("django_ray/target/", "django_ray/target_"))
            or path == "django_ray/ray_target_probe.py"
        )
    }
    workflow_files = {
        path
        for path in files
        if path.endswith(".py")
        and (path.startswith("django_ray/workflow") or path == "django_ray/admin_workflow_graph.py")
    }

    for package, actual, expected in (
        ("target", target_files, EXPECTED_TARGET_MODULE_FILES),
        ("workflow", workflow_files, EXPECTED_WORKFLOW_MODULE_FILES),
    ):
        missing = sorted(expected - actual)
        unexpected = sorted(actual - expected)
        if missing or unexpected:
            raise RuntimeError(
                f"wheel {package} module layout mismatch: "
                f"missing={missing!r}, unexpected={unexpected!r}"
            )


def _verify_ray_security_floor(requirements: list[str], *, source: str) -> None:
    ray_requirements = [
        "".join(requirement.split()).lower().replace("_", "-")
        for requirement in requirements
        if requirement.partition(";")[0]
        .strip()
        .lower()
        .replace("_", "-")
        .startswith("ray[default]")
    ]
    if ray_requirements != ["ray[default]>=2.60.1"]:
        raise RuntimeError(
            f"{source} must contain exactly one ray[default]>=2.60.1 runtime security floor"
        )


def _verify_archive_metadata(metadata_text: str, *, expected_version: str, source: str) -> None:
    metadata = Parser().parsestr(metadata_text)
    if metadata.get("Name") != "django-ray":
        raise RuntimeError(f"{source} has unexpected package name {metadata.get('Name')!r}")
    if metadata.get("Version") != expected_version:
        raise RuntimeError(
            f"{source} metadata version {metadata.get('Version')!r} != {expected_version!r}"
        )
    _verify_ray_security_floor(metadata.get_all("Requires-Dist", []), source=source)
    _verify_transitive_security_floors(metadata.get_all("Requires-Dist", []), source=source)


def _verify_transitive_security_floors(requirements: list[str], *, source: str) -> None:
    """Published requirements must exclude vulnerable mandatory Ray dependencies."""
    parsed = [Requirement(requirement) for requirement in requirements]
    for name, floor in TRANSITIVE_SECURITY_FLOORS.items():
        matching = [
            requirement for requirement in parsed if canonicalize_name(requirement.name) == name
        ]
        if (
            len(matching) != 1
            or matching[0].marker is not None
            or matching[0].url is not None
            or matching[0].extras
            or str(matching[0].specifier) != f">={floor}"
        ):
            raise RuntimeError(
                f"{source} must contain exactly one unconditional {name}>={floor} security floor"
            )


def verify_distribution_archives(dist_dir: Path, expected_version: str) -> None:
    """Verify the built wheel and sdist publish the mandatory security floors."""
    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise RuntimeError(
            "distribution directory must contain exactly one wheel and one .tar.gz sdist"
        )

    with zipfile.ZipFile(wheels[0]) as archive:
        metadata_names = [
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if len(metadata_names) != 1:
            raise RuntimeError("wheel must contain exactly one .dist-info/METADATA file")
        wheel_metadata = archive.read(metadata_names[0]).decode("utf-8")
    _verify_archive_metadata(
        wheel_metadata,
        expected_version=expected_version,
        source="wheel archive metadata",
    )

    with tarfile.open(sdists[0], mode="r:gz") as archive:
        metadata_members = [
            member
            for member in archive.getmembers()
            if member.isfile() and member.name.endswith("/PKG-INFO") and member.name.count("/") == 1
        ]
        if len(metadata_members) != 1:
            raise RuntimeError("sdist must contain exactly one root package PKG-INFO file")
        metadata_file = archive.extractfile(metadata_members[0])
        if metadata_file is None:
            raise RuntimeError("sdist PKG-INFO could not be read")
        sdist_metadata = metadata_file.read().decode("utf-8")
    _verify_archive_metadata(
        sdist_metadata,
        expected_version=expected_version,
        source="sdist archive metadata",
    )


def _verify_doctor() -> None:
    """Load the owned helper by path, including under an isolated interpreter."""
    spec = importlib.util.spec_from_file_location(
        "verify_doctor_wheel", Path(__file__).with_name("verify_doctor_wheel.py")
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Installed doctor verifier is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.verify()


def _verify_runtime_env_maintenance() -> None:
    """Use the installed package in a separate bounded Linux fixture."""
    spec = importlib.util.spec_from_file_location(
        "verify_runtime_env_maintenance_wheel",
        Path(__file__).with_name("verify_runtime_env_maintenance_wheel.py"),
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Installed RuntimeEnv maintenance verifier is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.verify()


def _verify_registered_payload_purge() -> None:
    """Exercise installed deletion only in an empty memory DB and owned storage."""
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from django.db import connection, transaction
    from django.test import override_settings
    from django.utils import timezone

    from django_ray.input_storage import prepare_task_input, register_task_input
    from django_ray.models import InputPayloadState, RayTaskExecution, TaskInputPayload, TaskState
    from django_ray.result_storage import FilesystemResultStorage

    if connection.vendor != "sqlite" or not connection.is_in_memory_db():
        raise RuntimeError("Purge wheel smoke requires an isolated in-memory SQLite database")
    if TaskInputPayload.objects.exists() or RayTaskExecution.objects.exists():
        raise RuntimeError("Purge wheel smoke requires an empty payload and execution registry")

    with TemporaryDirectory(prefix="django-ray-wheel-purge-") as directory:
        config = {
            "RAY_ADDRESS": "local",
            "MAX_INLINE_INPUT_SIZE_BYTES": 0,
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": directory,
        }
        with override_settings(DJANGO_RAY=config), transaction.atomic():
            prepared = sorted(
                (prepare_task_input([index], {}, config) for index in range(3)),
                key=lambda item: item.input_reference or "",
            )
            references: list[str] = []
            old = timezone.now() - timedelta(days=60)
            for index, item in enumerate(prepared):
                payload = register_task_input(item, config)
                if payload is None:
                    raise RuntimeError("Purge wheel smoke did not externalize its fixture")
                references.append(payload.reference)
                payload.last_used_at = old
                payload.save(update_fields=["last_used_at"])
                RayTaskExecution.objects.create(
                    task_id=f"wheel-purge-{index}",
                    callable_path="wheel_smoke.unreachable",
                    args_json=item.args_json,
                    kwargs_json=item.kwargs_json,
                    input_reference=item.input_reference,
                    state=TaskState.RUNNING if index == 2 else TaskState.SUCCEEDED,
                    finished_at=None if index == 2 else old,
                )

            def page(*, delete: bool, cursor: str | None = None) -> dict:
                output = io.StringIO()
                error_code = 0
                arguments = ["--format=json", "--max-candidates=2", "--max-details=1"]
                if delete:
                    arguments.append("--delete")
                if cursor is not None:
                    arguments.append(f"--cursor={cursor}")
                try:
                    call_command("django_ray_purge_inputs", *arguments, stdout=output)
                except CommandError as error:
                    error_code = error.returncode
                raw = output.getvalue()
                report = json.loads(raw)
                if (
                    len(raw.encode("utf-8")) > 16_384
                    or any(reference in raw for reference in references)
                    or report["schema_version"] != 1
                    or report["mode"] != ("delete" if delete else "dry-run")
                    or report["retention_days"] != 30
                    or report["counts"]["failed"] != 0
                    or report["counts"]["incomplete"] != 0
                    or len(report["details"]) > 1
                    or report["counts"]["processed"] != (2 if cursor is None else 1)
                    or error_code != (2 if cursor is None else 0)
                    or report["has_more"] != (cursor is None)
                    or bool(report["next_cursor"]) != (cursor is None)
                ):
                    raise RuntimeError("Installed purge report or continuation contract failed")
                return report

            storage = FilesystemResultStorage(directory)
            payload_files = {path.name: path for path in Path(directory).rglob("*.json")}
            if len(payload_files) != 3:
                raise RuntimeError("Purge wheel smoke did not store three distinct payload files")
            for delete in (False, True):
                first = page(delete=delete)
                second = page(delete=delete, cursor=first["next_cursor"])
                if (
                    first["cutoff"] != second["cutoff"]
                    or first["counts"]["eligible"] != 2
                    or first["counts"]["purged"] != (2 if delete else 0)
                    or second["counts"]["eligible"] != 0
                    or second["counts"]["purged"] != 0
                    or second["counts"]["retained"] != 1
                ):
                    raise RuntimeError("Installed purge did not preserve its cutoff and ownership")
                for index, item in enumerate(prepared):
                    purged = delete and index < 2
                    payload = TaskInputPayload.objects.get(pk=item.input_reference)
                    expected_state = (
                        InputPayloadState.PURGED if purged else InputPayloadState.ACTIVE
                    )
                    if (
                        payload.state != expected_state
                        or (payload.purged_at is not None) != purged
                        or payload.cleanup_error
                        or (
                            not purged
                            and storage.load(reference=item.input_reference)
                            != item.serialized_payload
                        )
                        or (purged and payload_files[f"{item.digest}.json"].exists())
                        or RayTaskExecution.objects.get(
                            task_id=f"wheel-purge-{index}"
                        ).input_reference
                        != item.input_reference
                    ):
                        raise RuntimeError(
                            "Installed purge payload or tombstone preservation failed"
                        )
            # The fixture never survives this probe, even when an assertion raises.
            transaction.set_rollback(True)
    print(
        "Verified installed bounded purge: dry-run, deletion continuation, tombstones, preservation"
    )


def _verify_rq2_reference_discriminator() -> None:
    """Read current/history locators and enforce typed installed cleanup."""
    from dataclasses import replace
    from unittest.mock import patch

    import django_ray.input_storage as input_storage
    from django_ray.execution_codec import (
        ExecutionIdentity,
        ExecutionRequest,
        encode_execution_request,
    )
    from django_ray.ray_job_request_storage import (
        RAY_JOB_REQUEST_REFERENCE_PREFIX,
        RayJobRequestLoadError,
        delete_ray_job_request_reference,
        encode_ray_job_request_locator,
        load_ray_job_request,
        prepare_ray_job_request,
    )

    request = ExecutionRequest(
        identity=ExecutionIdentity(
            task_execution_pk=1,
            task_id="installed-request-fixture",
            attempt_number=1,
            execution_generation=1,
        ),
        execution_protocol_version=1,
        callable_path="operator.add",
        transport_version=1,
        serialized_args="[1,2]",
        serialized_kwargs="{}",
        input_reference=None,
        runtime_env_profile=None,
        runtime_env_hash="a" * 64,
        runtime_env_plan_identity={},
        compiled_graph_submission_transport="ray-job",
    )
    with TemporaryDirectory(prefix="django-ray-installed-rq2-") as directory:
        config = {"INPUT_STORAGE_BACKEND": "filesystem", "INPUT_STORAGE_FILESYSTEM_PATH": directory}
        prepared = prepare_ray_job_request(encode_execution_request(request), config)
        if not prepared.reference.startswith(RAY_JOB_REQUEST_REFERENCE_PREFIX):
            raise RuntimeError("Installed request writer omitted its discriminator")
        historical = replace(
            prepared.locator,
            reference=prepared.reference.removeprefix(RAY_JOB_REQUEST_REFERENCE_PREFIX),
        )
        with patch.object(
            input_storage,
            "_storage_backend_for_reference",
            side_effect=RuntimeError("Generic deleter selected request storage"),
        ) as backend:
            try:
                input_storage.delete_input_reference(prepared.reference, config)
            except input_storage.InputPayloadValidationError:
                pass
            else:
                raise RuntimeError("Generic input deleter accepted a request reference")
            if backend.called:
                raise RuntimeError("Generic input deleter selected a request backend")
        for locator in (prepared.encoded_locator, encode_ray_job_request_locator(historical)):
            if load_ray_job_request(locator).request != request:
                raise RuntimeError("Installed request locator did not preserve payload identity")
        delete_ray_job_request_reference(prepared.reference, config)
        try:
            load_ray_job_request(prepared.encoded_locator)
        except RayJobRequestLoadError:
            pass
        else:
            raise RuntimeError("Typed request cleanup did not remove its fixture")
    if Path(directory).exists():
        raise RuntimeError("Installed request fixture cleanup was not observed")


def verify_installed_wheel(expected_version: str) -> None:
    """Check metadata, import version, migrations, command discovery, and contents."""
    distribution = importlib.metadata.distribution("django-ray")
    if distribution.version != expected_version:
        raise RuntimeError(
            f"installed metadata version {distribution.version!r} != {expected_version!r}"
        )

    import django_ray

    if django_ray.__version__ != expected_version:
        raise RuntimeError(
            f"imported __version__ {django_ray.__version__!r} != {expected_version!r}"
        )

    imported_package = Path(django_ray.__file__).resolve().parent
    distribution_package = Path(distribution.locate_file("django_ray")).resolve()
    if imported_package != distribution_package:
        raise RuntimeError(
            "imported django_ray does not come from the installed distribution: "
            f"{imported_package} != {distribution_package}"
        )

    files = {str(path).replace("\\", "/") for path in (distribution.files or ())}
    missing = sorted(EXPECTED_FILES - files)
    if missing:
        raise RuntimeError(f"wheel is missing expected files: {', '.join(missing)}")
    _verify_canonical_module_layout(files)

    runtime_unfold_requirements = [
        requirement
        for requirement in (distribution.requires or ())
        if requirement.lower().replace("_", "-").startswith("django-unfold")
        and "extra ==" not in requirement.lower()
    ]
    if runtime_unfold_requirements:
        raise RuntimeError("django-unfold must not be a required wheel dependency")

    cryptography_requirements = [
        requirement
        for requirement in (distribution.requires or ())
        if requirement.partition(";")[0]
        .strip()
        .lower()
        .replace("_", "-")
        .startswith("cryptography")
    ]
    normalized_cryptography_requirements = [
        "".join(requirement.split()).lower().replace("_", "-")
        for requirement in cryptography_requirements
    ]
    if normalized_cryptography_requirements != ["cryptography>=42.0.8"]:
        raise RuntimeError(
            "cryptography>=42.0.8 must be exactly one unconditional runtime dependency"
        )

    pyasn1_requirements = [
        "".join(requirement.split()).lower().replace("_", "-")
        for requirement in (distribution.requires or ())
        if requirement.partition(";")[0].strip().lower().replace("_", "-").startswith("pyasn1")
        and not requirement.partition(";")[0]
        .strip()
        .lower()
        .replace("_", "-")
        .startswith("pyasn1-modules")
    ]
    if pyasn1_requirements != ["pyasn1>=0.6.5"]:
        raise RuntimeError("pyasn1>=0.6.5 must be exactly one runtime security floor")
    installed_pyasn1 = Version(importlib.metadata.version("pyasn1"))
    if installed_pyasn1 < Version("0.6.5"):
        raise RuntimeError(f"installed pyasn1 {installed_pyasn1} is below the 0.6.5 security floor")

    _verify_ray_security_floor(
        list(distribution.requires or ()),
        source="installed wheel metadata",
    )
    installed_ray = Version(importlib.metadata.version("ray"))
    if installed_ray < Version("2.60.1"):
        raise RuntimeError(f"installed Ray {installed_ray} is below the 2.60.1 security floor")

    _verify_transitive_security_floors(
        list(distribution.requires or ()),
        source="installed wheel metadata",
    )
    for name, floor in TRANSITIVE_SECURITY_FLOORS.items():
        installed_version = Version(importlib.metadata.version(name))
        if installed_version < Version(floor):
            raise RuntimeError(
                f"installed {name} {installed_version} is below the {floor} security floor"
            )

    import cryptography
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    Version(cryptography.__version__)
    if len(AESGCM.generate_key(bit_length=256)) != 32:
        raise RuntimeError("cryptography runtime dependency could not be imported")

    import django
    from django.conf import settings

    if settings.configured:
        raise RuntimeError(
            "Wheel verification requires a fresh process with isolated Django settings"
        )
    settings.configure(
        SECRET_KEY="release-smoke-test",
        INSTALLED_APPS=[
            "django.contrib.admin",
            "django.contrib.auth",
            "django.contrib.contenttypes",
            "django.contrib.sessions",
            "django.contrib.messages",
            "django_ray",
        ],
        DJANGO_RAY={"RAY_ADDRESS": "local"},
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    )
    django.setup()

    from django.contrib import admin
    from django.core.management import call_command, get_commands
    from django.db import connection
    from django.db.migrations.loader import MigrationLoader
    from django.db.migrations.recorder import MigrationRecorder

    from django_ray.admin import RayTaskExecutionAdmin, TaskAttemptAdmin, TaskWorkerLeaseAdmin
    from django_ray.models import RayTaskExecution, TaskAttempt, TaskWorkerLease

    expected_admins = {
        RayTaskExecution: RayTaskExecutionAdmin,
        TaskAttempt: TaskAttemptAdmin,
        TaskWorkerLease: TaskWorkerLeaseAdmin,
    }
    for model, expected_admin in expected_admins.items():
        registered_admin = admin.site._registry.get(model)
        if not isinstance(registered_admin, expected_admin):
            raise RuntimeError(f"{model.__name__} admin was not discovered from the wheel")
        if not isinstance(registered_admin, admin.ModelAdmin):
            raise RuntimeError(f"{model.__name__} did not retain standard admin compatibility")

    expected_commands = {
        "django_ray_doctor",
        "django_ray_purge_executions",
        "django_ray_purge_inputs",
        "django_ray_protocol_status",
        "django_ray_replay",
        "django_ray_worker",
        "django_ray_worker_ready",
        "django_ray_lease_policy",
        "django_ray_runtime_env",
    }
    missing_commands = expected_commands - get_commands().keys()
    if missing_commands:
        raise RuntimeError(
            "django-ray management commands were not discovered: "
            f"{', '.join(sorted(missing_commands))}"
        )

    migration_leaves = set(MigrationLoader(connection).graph.leaf_nodes("django_ray"))
    if migration_leaves != {EXPECTED_MIGRATION_LEAF}:
        raise RuntimeError(
            "installed django_ray migration leaves do not match the release boundary: "
            f"{sorted(migration_leaves)!r}"
        )

    call_command("migrate", "django_ray", interactive=False, verbosity=0)
    applied = MigrationRecorder(connection).applied_migrations()
    if EXPECTED_MIGRATION_LEAF not in applied:
        raise RuntimeError(f"installed migration leaf was not applied: {EXPECTED_MIGRATION_LEAF!r}")

    from django_ray.models import TaskWorkerLeasePolicy

    retained_policy = list(TaskWorkerLeasePolicy.objects.values())
    lease_policy_output = io.StringIO()
    call_command("django_ray_lease_policy", stdout=lease_policy_output)
    lease_policy_report = json.loads(lease_policy_output.getvalue())
    if (
        lease_policy_report
        != {
            "schema_version": 1,
            "scope": "worker_lease_policy",
            "status": "matched",
            "configured_seconds": 60,
            "lease_seconds": 60,
            "revision": 1,
        }
        or list(TaskWorkerLeasePolicy.objects.values()) != retained_policy
    ):
        raise RuntimeError("installed lease policy status or read-only preservation failed")

    protocol_status_output = io.StringIO()
    call_command(
        "django_ray_protocol_status",
        "--json",
        stdout=protocol_status_output,
    )
    encoded_protocol_status = protocol_status_output.getvalue()
    if len(encoded_protocol_status.encode("utf-8")) > 65_536:
        raise RuntimeError("django_ray_protocol_status exceeded its output budget")
    protocol_status = json.loads(encoded_protocol_status)
    if (
        protocol_status.get("schema") != "django-ray.protocol-status"
        or protocol_status.get("schema_version") != 1
    ):
        raise RuntimeError("django_ray_protocol_status did not emit its versioned JSON schema")

    _verify_doctor()
    _verify_runtime_env_maintenance()
    _verify_registered_payload_purge()
    _verify_rq2_reference_discriminator()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--dist-dir", type=Path)
    args = parser.parse_args()
    if args.dist_dir is not None:
        verify_distribution_archives(args.dist_dir, args.version)
    verify_installed_wheel(args.version)
    archive_suffix = " and source distribution" if args.dist_dir is not None else ""
    print(f"Verified django-ray {args.version} wheel{archive_suffix}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
