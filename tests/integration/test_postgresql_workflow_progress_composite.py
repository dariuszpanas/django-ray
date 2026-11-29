"""PostgreSQL transaction, fencing, and rollback verification for composite storage (#775)."""

from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from typing import Any

import pytest
from django.db import close_old_connections, connection, transaction

import django_ray.workflow.progress.preparation as preparation
import django_ray.workflow.progress.runs as runs_module
import django_ray.workflow.progress.storage as storage
from django_ray.models import (
    RayTaskExecution,
    TaskState,
    WorkflowProgressNodeDetail,
    WorkflowProgressRunStorage,
    WorkflowProgressTopologyManifest,
    WorkflowProgressTopologyManifestPage,
    WorkflowProgressTopologyPage,
    WorkflowProgressTopologySlot,
)
from django_ray.runtime.context import WorkflowRunIdentity
from django_ray.workflow.progress.reads import (
    get_workflow_progress_summary,
    list_workflow_node_details,
    list_workflow_topology_edges,
    list_workflow_topology_nodes,
)
from tests.workflow_progress_storage_helpers import (
    workflow_detail,
    workflow_node,
    workflow_summary,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.postgresql]


@pytest.fixture(autouse=True)
def _require_postgresql() -> None:
    if connection.vendor != "postgresql":
        pytest.skip("requires tests.postgres_settings and a PostgreSQL test database")


def _allow(_execution: object) -> bool:
    return True


def _pg_execution(
    *,
    task_id: str,
    run_id: str,
    state: str = TaskState.RUNNING,
) -> tuple[RayTaskExecution, WorkflowRunIdentity]:
    execution = RayTaskExecution.objects.create(
        task_id=task_id,
        callable_path="tests.integration.composite_handoff",
        state=state,
        attempt_number=1,
        execution_generation=1,
        workflow_run_id=run_id,
    )
    identity = WorkflowRunIdentity(
        task_execution_pk=execution.pk,
        attempt_number=1,
        execution_generation=1,
        run_id=run_id,
    )
    return execution, identity


def _inputs() -> tuple[list[dict[str, Any]], list[dict[str, str]], list[dict[str, Any]]]:
    nodes = [workflow_node("node-a"), workflow_node("node-b"), workflow_node("node-c")]
    edges = [
        {"source": "node-a", "target": "node-b"},
        {"source": "node-b", "target": "node-c"},
    ]
    details = [
        workflow_detail("node-a", state="PENDING"),
        workflow_detail("node-b", state="RUNNING"),
        workflow_detail("node-c", state="PENDING"),
    ]
    return nodes, edges, details


def _summary(identity: WorkflowRunIdentity, *, revision: int = 1) -> dict[str, Any]:
    summary = workflow_summary(identity, summary_revision=revision, node_count=3, running_count=1)
    edge_counts = summary["edge_counts"]
    assert isinstance(edge_counts, dict)
    edge_counts["declared"] = 2
    edge_counts["discovered"] = 2
    return summary


def test_postgresql_composite_stage_persist_audit_and_sparse_followup() -> None:
    execution, identity = _pg_execution(
        task_id="pg-composite-roundtrip",
        run_id="00000000-0000-0000-0000-000000007751",
    )
    nodes, edges, details = _inputs()
    pub = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes, edges, details, reporting_policy="full"
    )
    assert not hasattr(pub.topology, "observed_node_ids")

    # Copied pair rejected without creating any PostgreSQL rows.
    with pytest.raises(storage.WorkflowProgressStorageError):
        storage.stage_workflow_progress_initial_publication(replace(pub))
    assert not WorkflowProgressRunStorage.objects.filter(execution=execution).exists()

    manifest_id = storage.stage_workflow_progress_initial_publication(pub)
    assert manifest_id is not None
    assert storage.stage_workflow_progress_initial_publication(pub) == manifest_id

    # Digest mismatch rejected cleanly on PostgreSQL without write.
    nodes_alt = copy.deepcopy(nodes)
    nodes_alt[0]["label"] = "Node node-X"
    pub_alt = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes_alt, edges, details, reporting_policy="full"
    )
    with pytest.raises(storage.WorkflowProgressStorageIntegrityError):
        storage.persist_workflow_progress_publication(
            identity,
            _summary(identity),
            manifest_id=manifest_id,
            prepared_initial_publication=pub_alt,
        )
    assert WorkflowProgressNodeDetail.objects.filter(run_storage__execution=execution).count() == 0

    result = storage.persist_workflow_progress_publication(
        identity,
        _summary(identity),
        manifest_id=manifest_id,
        prepared_initial_publication=pub,
    )
    assert result.accepted is True
    assert result.changed_node_count == 3

    manifest = WorkflowProgressTopologyManifest.objects.get(pk=manifest_id)
    assert manifest.slot == WorkflowProgressTopologySlot.CURRENT
    assert manifest.manifest_digest == pub.topology.manifest_digest

    audit = storage.audit_workflow_progress_detail_storage(identity)
    assert audit.node_count == 3
    assert audit.detail_revision == 1
    assert get_workflow_progress_summary(execution, authorize=_allow)["availability"] == "AVAILABLE"
    assert list_workflow_topology_nodes(execution, authorize=_allow)["returned_count"] == 3
    assert list_workflow_topology_edges(execution, authorize=_allow)["returned_count"] == 2
    assert list_workflow_node_details(execution, authorize=_allow)["returned_count"] == 3

    # Follow-up sparse update commits cleanly on PostgreSQL.
    sparse_payload = workflow_detail("node-a", state="SUCCEEDED")
    sparse_payload["started_at"] = "2026-07-20T12:00:00Z"
    sparse_payload["finished_at"] = "2026-07-20T12:00:01Z"
    sparse_record = storage.prepare_workflow_progress_node_detail(
        sparse_payload,
        identity=identity,
    )
    sparse_summary = _summary(identity, revision=2)
    sparse_summary["node_counts"]["pending"] = 1
    sparse_summary["node_counts"]["succeeded"] = 1
    sparse_res = storage.persist_workflow_progress_publication(
        identity,
        sparse_summary,
        manifest_id=manifest_id,
        detail_records=[sparse_record],
    )
    assert sparse_res.accepted is True
    assert sparse_res.changed_node_count == 1

    # Deleting the execution cascades cleanly on PostgreSQL despite RESTRICT page links.
    execution_pk = execution.pk
    RayTaskExecution.objects.filter(pk=execution_pk).delete()
    assert not RayTaskExecution.objects.filter(pk=execution_pk).exists()
    assert not WorkflowProgressRunStorage.objects.filter(execution_id=execution_pk).exists()
    assert not WorkflowProgressTopologyManifest.objects.filter(
        run_storage__execution_id=execution_pk
    ).exists()
    assert not WorkflowProgressTopologyPage.objects.filter(
        run_storage__execution_id=execution_pk
    ).exists()
    assert not WorkflowProgressTopologyManifestPage.objects.filter(
        manifest__run_storage__execution_id=execution_pk
    ).exists()
    assert not WorkflowProgressNodeDetail.objects.filter(
        run_storage__execution_id=execution_pk
    ).exists()


def test_postgresql_composite_rollback_and_concurrent_lock_fencing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution, identity = _pg_execution(
        task_id="pg-composite-rollback-fence",
        run_id="00000000-0000-0000-0000-000000007752",
    )
    nodes, edges, details = _inputs()
    pub = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes, edges, details
    )
    manifest_id = storage.stage_workflow_progress_initial_publication(pub)
    assert manifest_id is not None

    # 1. PostgreSQL transactional rollback leaves manifest PENDING and zero details.
    original_assign = runs_module._assign_workflow_progress_summary_locked
    monkeypatch.setattr(
        runs_module,
        "_assign_workflow_progress_summary_locked",
        lambda *_args, **_kwargs: False,
    )
    with pytest.raises(storage.WorkflowProgressStorageConflictError):
        storage.persist_workflow_progress_publication(
            identity,
            _summary(identity),
            manifest_id=manifest_id,
            prepared_initial_publication=pub,
        )
    monkeypatch.setattr(
        runs_module,
        "_assign_workflow_progress_summary_locked",
        original_assign,
    )
    run_storage = WorkflowProgressRunStorage.objects.get(execution=execution)
    assert run_storage.detail_revision is None
    assert WorkflowProgressNodeDetail.objects.filter(run_storage=run_storage).count() == 0
    assert WorkflowProgressTopologyManifest.objects.get(pk=manifest_id).slot == (
        WorkflowProgressTopologySlot.PENDING
    )

    # 2. Concurrent PostgreSQL row lock blocks composite persistence until ownership flips,
    #    at which point persistence returns accepted=False cleanly with zero writes.
    locked = Barrier(2)

    def flip_state_under_lock() -> None:
        close_old_connections()
        try:
            with transaction.atomic():
                row = RayTaskExecution.objects.select_for_update().get(pk=execution.pk)
                locked.wait(timeout=10)
                row.state = TaskState.SUCCEEDED
                row.save(update_fields=["state"])
        finally:
            close_old_connections()

    def attempt_persist() -> storage.WorkflowProgressPublicationResult:
        close_old_connections()
        try:
            locked.wait(timeout=10)
            return storage.persist_workflow_progress_publication(
                identity,
                _summary(identity),
                manifest_id=manifest_id,
                prepared_initial_publication=pub,
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_flip = pool.submit(flip_state_under_lock)
        f_persist = pool.submit(attempt_persist)
        f_flip.result(timeout=15)
        outcome = f_persist.result(timeout=15)

    assert outcome.accepted is False
    assert WorkflowProgressNodeDetail.objects.filter(run_storage=run_storage).count() == 0
    assert WorkflowProgressTopologyManifest.objects.get(pk=manifest_id).slot == (
        WorkflowProgressTopologySlot.PENDING
    )
    execution.refresh_from_db()
    assert execution.workflow_progress_summary_json is None
    assert execution.state == TaskState.SUCCEEDED
    assert json.loads(json.dumps(outcome.accepted)) is False
