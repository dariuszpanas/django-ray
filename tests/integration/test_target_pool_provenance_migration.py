"""Migration compatibility for #700 Slice 2 target pool & attempt provenance."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.postgresql,
    pytest.mark.sqlite_compatible,
]


def _existing_trigger_names() -> set[str]:
    with connection.cursor() as cursor:
        if connection.vendor == "sqlite":
            cursor.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        elif connection.vendor == "postgresql":
            cursor.execute("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")
        else:  # pragma: no cover - unsupported DB backend
            return set()
        return {row[0] for row in cursor.fetchall()}


def _existing_index_names(table_name: str) -> set[str]:
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, table_name)
    return {name for name, info in constraints.items() if info.get("index")}


def test_target_pool_and_attempt_provenance_migration_is_additive_reversible_and_keeps_triggers() -> (
    None
):
    migrate_from = [("django_ray", "0029_lease_engine_and_hot_indexes")]
    migrate_to = [("django_ray", "0030_ray_target_pool_and_attempt_provenance")]
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes("django_ray")
    executor.migrate(migrate_from)
    try:
        triggers_before = _existing_trigger_names()
        assert "ray_attempt_immutable_0019" in triggers_before
        if connection.vendor == "postgresql":
            assert "ray_exec_immutable_0019" in triggers_before

        old_apps = executor.loader.project_state(migrate_from).apps
        old_execution = old_apps.get_model("django_ray", "RayTaskExecution")
        old_attempt = old_apps.get_model("django_ray", "TaskAttempt")

        legacy_exec = old_execution.objects.create(
            task_id="pool-prov-before-0030",
            callable_path="testproject.tasks.add_numbers",
            ray_target_address="http://legacy-head:8265",
            ray_address="http://legacy-head:8265",
            created_at=datetime.now(UTC),
        )
        legacy_attempt = old_attempt.objects.create(
            execution_id=legacy_exec.pk,
            attempt_number=1,
            state="FAILED",
            error_message="before 0030",
            created_at=datetime.now(UTC),
        )

        # Forward migration to 0030 must not rebuild tables or drop any trigger.
        executor = MigrationExecutor(connection)
        executor.migrate(migrate_to)
        triggers_after_up = _existing_trigger_names()
        assert triggers_after_up == triggers_before

        new_apps = executor.loader.project_state(migrate_to).apps
        new_execution = new_apps.get_model("django_ray", "RayTaskExecution")
        new_attempt = new_apps.get_model("django_ray", "TaskAttempt")

        pool_field = new_execution._meta.get_field("ray_target_pool")
        target_key_field = new_execution._meta.get_field("ray_target_key")
        assert pool_field.null is True
        assert pool_field.blank is True
        assert pool_field.max_length == 2500
        assert target_key_field.null is True
        assert target_key_field.blank is True
        assert target_key_field.max_length == 64

        for field_name in ("execution_generation", "ray_target_key", "ray_job_id", "ray_address"):
            field = new_attempt._meta.get_field(field_name)
            assert field.null is True
            assert field.blank is True
            assert field.editable is False

        assert "ray_task_target_key_idx" in _existing_index_names(new_execution._meta.db_table)

        migrated_exec = new_execution.objects.get(pk=legacy_exec.pk)
        assert migrated_exec.ray_target_pool is None
        assert migrated_exec.ray_target_key is None
        assert migrated_exec.ray_target_address == "http://legacy-head:8265"

        migrated_attempt = new_attempt.objects.get(pk=legacy_attempt.pk)
        assert migrated_attempt.execution_generation is None
        assert migrated_attempt.ray_target_key is None
        assert migrated_attempt.ray_job_id is None
        assert migrated_attempt.ray_address is None

        # Rolling-upgrade compatibility: pre-0030 writers still insert cleanly after 0030.
        rolling_exec = old_execution.objects.create(
            task_id="pool-prov-rolling-writer",
            callable_path="testproject.tasks.add_numbers",
            ray_address="http://rolling-head:8265",
            created_at=datetime.now(UTC),
        )
        rolling_attempt = old_attempt.objects.create(
            execution_id=rolling_exec.pk,
            attempt_number=1,
            state="SUCCEEDED",
            created_at=datetime.now(UTC),
        )
        assert new_execution.objects.get(pk=rolling_exec.pk).ray_target_pool is None
        assert new_attempt.objects.get(pk=rolling_attempt.pk).ray_target_key is None

        # New writer persists pool intent and attempt provenance cleanly.
        pooled_exec = new_execution.objects.create(
            task_id="pool-prov-new-writer",
            callable_path="testproject.tasks.add_numbers",
            ray_target_pool='["gpu-a","gpu-b"]',
            ray_target_key="gpu-a",
            ray_job_id="raysubmit_0030",
            ray_address="https://ray-gpu-a.internal:8265",
            created_at=datetime.now(UTC),
        )
        pooled_attempt = new_attempt.objects.create(
            execution_id=pooled_exec.pk,
            attempt_number=1,
            execution_generation=2,
            ray_target_key="gpu-a",
            ray_job_id="raysubmit_0030",
            ray_address="https://ray-gpu-a.internal:8265",
            state="SUCCEEDED",
            created_at=datetime.now(UTC),
        )
        assert pooled_attempt.ray_target_key == "gpu-a"

        # Reverse migration back to 0029 drops new columns & index cleanly while keeping rows & triggers.
        executor = MigrationExecutor(connection)
        executor.migrate(migrate_from)
        triggers_after_down = _existing_trigger_names()
        assert triggers_after_down == triggers_before

        reverted_apps = executor.loader.project_state(migrate_from).apps
        reverted_execution = reverted_apps.get_model("django_ray", "RayTaskExecution")
        reverted_attempt = reverted_apps.get_model("django_ray", "TaskAttempt")
        assert "ray_target_pool" not in {f.name for f in reverted_execution._meta.get_fields()}
        assert "ray_target_key" not in {f.name for f in reverted_execution._meta.get_fields()}
        assert "ray_task_target_key_idx" not in _existing_index_names(
            reverted_execution._meta.db_table
        )
        assert {
            "execution_generation",
            "ray_target_key",
            "ray_job_id",
            "ray_address",
        }.isdisjoint({f.name for f in reverted_attempt._meta.get_fields()})
        assert (
            reverted_execution.objects.get(pk=legacy_exec.pk).ray_address
            == "http://legacy-head:8265"
        )
        assert reverted_attempt.objects.get(pk=legacy_attempt.pk).state == "FAILED"
    finally:
        MigrationExecutor(connection).migrate(latest)
