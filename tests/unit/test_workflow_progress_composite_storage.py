"""Unit and storage-boundary tests for composite initial-publication handoff (#775)."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connections

import django_ray.workflow.progress.preparation as preparation
import django_ray.workflow.progress.publication as publication_module
import django_ray.workflow.progress.runs as runs_module
import django_ray.workflow.progress.storage as storage
from django_ray.models import (
    RayTaskExecution,
    TaskState,
    WorkflowProgressNodeDetail,
    WorkflowProgressRunStorage,
    WorkflowProgressTopologyManifest,
    WorkflowProgressTopologyPage,
    WorkflowProgressTopologySlot,
)
from django_ray.runtime.context import WorkflowRunIdentity
from django_ray.workflow.progress.reads import (
    get_workflow_node_detail,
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


def _allow(_execution: object) -> bool:
    return True


def _execution(
    *,
    task_id: str = "composite-storage-task",
    run_id: str = "00000000-0000-0000-0000-000000000775",
    state: str = TaskState.RUNNING,
    attempt_number: int = 1,
    execution_generation: int = 1,
    using: str = "default",
) -> RayTaskExecution:
    return RayTaskExecution.objects.using(using).create(
        task_id=task_id,
        callable_path="tests.unit.test_workflows.increment",
        state=state,
        attempt_number=attempt_number,
        execution_generation=execution_generation,
        workflow_run_id=run_id,
    )


def _identity(execution: RayTaskExecution) -> WorkflowRunIdentity:
    assert execution.workflow_run_id is not None
    return WorkflowRunIdentity(
        task_execution_pk=execution.pk,
        attempt_number=execution.attempt_number,
        execution_generation=execution.execution_generation,
        run_id=str(execution.workflow_run_id),
    )


def _map_node(node_id: str) -> dict[str, Any]:
    return {
        "node_id": node_id,
        "kind": "map",
        "label": f"Map {node_id}",
        "callable_path": "app.jobs.map_items",
        "runtime_env": {},
        "ray_options": {},
    }


def _map_detail(node_id: str, *, state: str = "RUNNING") -> dict[str, Any]:
    record = workflow_detail(node_id, state=state)
    record["fanout"] = {
        "max_concurrency": 2,
        "max_items": 10,
        "submitted_items": 4,
        "completed_items": 2,
        "in_flight_items": 2,
        "input_exhausted": False,
    }
    record["recent_events"] = [
        {
            "event": "progress",
            "state": "RUNNING",
            "label": f"Map {node_id}",
            "timestamp": "2026-07-20T12:00:01Z",
        }
    ]
    return record


def _summary_for(
    identity: WorkflowRunIdentity,
    *,
    summary_revision: int = 1,
    node_count: int = 3,
    edge_count: int = 2,
    running_count: int = 1,
    reporting_policy: str = "full",
    availability: str = "NOT_REPORTED",
) -> dict[str, Any]:
    summary = workflow_summary(
        identity,
        summary_revision=summary_revision,
        node_count=node_count,
        running_count=running_count,
    )
    summary["reporting_policy"] = reporting_policy
    edge_counts = summary["edge_counts"]
    assert isinstance(edge_counts, dict)
    edge_counts["declared"] = edge_count
    edge_counts["discovered"] = edge_count
    detail_block = summary["detail"]
    assert isinstance(detail_block, dict)
    detail_block["availability"] = availability
    return summary


def _graph_inputs() -> tuple[list[dict[str, Any]], list[dict[str, str]], list[dict[str, Any]]]:
    nodes = [
        workflow_node("node-a"),
        _map_node("node-b"),
        workflow_node("node-c"),
    ]
    edges = [
        {"source": "node-a", "target": "node-b"},
        {"source": "node-b", "target": "node-c"},
    ]
    details = [
        workflow_detail("node-a", state="PENDING"),
        _map_detail("node-b", state="RUNNING"),
        workflow_detail("node-c", state="PENDING"),
    ]
    return nodes, edges, details


def _db_counts(*, using: str = "default") -> dict[str, int]:
    return {
        "run_storage": WorkflowProgressRunStorage.objects.using(using).count(),
        "manifests": WorkflowProgressTopologyManifest.objects.using(using).count(),
        "pages": WorkflowProgressTopologyPage.objects.using(using).count(),
        "details": WorkflowProgressNodeDetail.objects.using(using).count(),
    }


def _stored_snapshot(execution: RayTaskExecution, *, using: str = "default") -> dict[str, Any]:
    execution.refresh_from_db(using=using)
    run_storage = WorkflowProgressRunStorage.objects.using(using).get(execution=execution)
    manifest = WorkflowProgressTopologyManifest.objects.using(using).get(
        run_storage=run_storage,
        slot=WorkflowProgressTopologySlot.CURRENT,
    )
    pages = list(
        WorkflowProgressTopologyPage.objects.using(using)
        .filter(run_storage=run_storage)
        .order_by("collection", "digest")
        .values("collection", "digest", "item_count", "encoded_bytes", "decoded_bytes", "payload")
    )
    details = list(
        WorkflowProgressNodeDetail.objects.using(using)
        .filter(run_storage=run_storage)
        .order_by("node_key")
        .values(
            "node_key",
            "node_id",
            "state",
            "truncated",
            "digest",
            "encoded_bytes",
            "decoded_bytes",
            "event_count",
            "payload",
        )
    )
    summary = json.loads(execution.workflow_progress_summary_json or "{}")
    # Strip run-specific identity & manifest UUID when comparing two separate runs.
    comparable_summary = {
        key: value for key, value in summary.items() if key not in {"run_identity", "storage"}
    }
    comparable_summary["storage_kind"] = summary["storage"]["kind"]
    return {
        "topology_version": manifest.topology_version,
        "node_count": manifest.node_count,
        "edge_count": manifest.edge_count,
        "encoded_bytes": manifest.encoded_bytes,
        "decoded_bytes": manifest.decoded_bytes,
        "truncation_reasons": manifest.truncation_reasons,
        "pages": pages,
        "details": details,
        "detail_revision": run_storage.detail_revision,
        "detail_node_count": run_storage.detail_node_count,
        "detail_encoded_bytes": run_storage.detail_encoded_bytes,
        "detail_decoded_bytes": run_storage.detail_decoded_bytes,
        "detail_event_count": run_storage.detail_event_count,
        "detail_truncated_count": run_storage.detail_truncated_count,
        "detail_truncation_reasons": run_storage.detail_truncation_reasons,
        "summary": comparable_summary,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("reporting_policy", "detail_slice"),
    [
        ("full", slice(None)),
        ("sampled", slice(0, 2)),
        ("terminal_only", slice(0, 2)),
    ],
)
def test_composite_storage_handoff_matches_legacy_canonical_bytes_counts_and_summary(
    reporting_policy: str,
    detail_slice: slice,
) -> None:
    nodes, edges, details = _graph_inputs()
    selected_details = details[detail_slice]

    # Run 1: composite route (no observed_node_ids materialized).
    comp_exec = _execution(
        task_id=f"composite-parity-{reporting_policy}",
        run_id="00000000-0000-0000-0000-000000000701",
    )
    comp_id = _identity(comp_exec)
    comp_pub = preparation.prepare_workflow_progress_initial_publication(
        comp_id,
        1,
        nodes,
        edges,
        selected_details,
        reporting_policy=reporting_policy,
    )
    assert not hasattr(comp_pub.topology, "observed_node_ids")

    comp_manifest_id = storage.stage_workflow_progress_initial_publication(comp_pub)
    assert comp_manifest_id is not None
    # Idempotent repeat staging before persistence returns the exact same manifest ID.
    assert storage.stage_workflow_progress_initial_publication(comp_pub) == comp_manifest_id

    comp_summary = _summary_for(comp_id, reporting_policy=reporting_policy)
    comp_result = storage.persist_workflow_progress_publication(
        comp_id,
        comp_summary,
        manifest_id=comp_manifest_id,
        prepared_initial_publication=comp_pub,
    )
    assert comp_result.accepted is True
    assert comp_result.summary is not None
    assert comp_result.changed_node_count == len(selected_details)
    assert comp_result.removed_node_count == 0
    assert comp_result.summary["storage"]["manifest_id"] == comp_manifest_id

    # Run 2: legacy route for byte/count/summary parity.
    leg_exec = _execution(
        task_id=f"legacy-parity-{reporting_policy}",
        run_id="00000000-0000-0000-0000-000000000702",
    )
    leg_id = _identity(leg_exec)
    leg_topo = preparation.prepare_workflow_progress_topology(leg_id, 1, nodes, edges)
    leg_detail = storage.prepare_workflow_progress_detail(
        selected_details,
        topology=leg_topo,
        reporting_policy=reporting_policy,
    )
    leg_manifest_id = storage.stage_workflow_progress_topology(leg_topo)
    assert leg_manifest_id is not None
    leg_result = storage.persist_workflow_progress_publication(
        leg_id,
        _summary_for(leg_id, reporting_policy=reporting_policy),
        manifest_id=leg_manifest_id,
        prepared_topology=leg_topo,
        prepared_detail=leg_detail,
    )
    assert leg_result.accepted is True

    assert _stored_snapshot(comp_exec) == _stored_snapshot(leg_exec)

    # Audit & bounded readers work identically on the composite-published run.
    audit = storage.audit_workflow_progress_detail_storage(comp_id)
    assert audit.node_count == len(selected_details)
    assert audit.detail_revision == 1
    assert audit.topology_version == 1

    public_summary = get_workflow_progress_summary(comp_exec, authorize=_allow)
    assert public_summary is not None
    assert public_summary["availability"] == (
        "AVAILABLE" if reporting_policy == "full" else "TRUNCATED"
    )
    assert list_workflow_topology_nodes(comp_exec, authorize=_allow)["returned_count"] == 3
    assert list_workflow_topology_edges(comp_exec, authorize=_allow)["returned_count"] == 2
    assert list_workflow_node_details(comp_exec, authorize=_allow)["returned_count"] == len(
        selected_details
    )
    node_b = get_workflow_node_detail(comp_exec, "node-b", authorize=_allow)
    assert node_b["found"] is True
    assert node_b["item"]["fanout"]["submitted_items"] == 4


@pytest.mark.django_db
def test_composite_rejects_copied_mixed_mutated_and_wrong_types_without_writes() -> None:
    execution = _execution(task_id="composite-reject-capability")
    identity = _identity(execution)
    nodes, edges, details = _graph_inputs()

    pub_one = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes, edges, details
    )
    pub_two = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes, edges, details
    )

    # Legacy staging and persistence reject composite types directly.
    with pytest.raises(storage.WorkflowProgressStorageError):
        storage.stage_workflow_progress_topology(pub_one.topology)  # type: ignore[arg-type]
    with pytest.raises(storage.WorkflowProgressStorageError):
        storage.stage_workflow_progress_topology(pub_one)  # type: ignore[arg-type]

    # Non-composite values rejected by composite staging.
    leg_topo = preparation.prepare_workflow_progress_topology(identity, 1, nodes, edges)
    with pytest.raises(storage.WorkflowProgressStorageError):
        storage.stage_workflow_progress_initial_publication(leg_topo)  # type: ignore[arg-type]

    tampered_scalar = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes, edges, details
    )
    object.__setattr__(
        tampered_scalar.detail,
        "observed_count",
        float(tampered_scalar.detail.observed_count),
    )

    tampered_policy = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes, edges, details
    )
    object.__setattr__(tampered_policy, "reporting_policy", "sampled")

    tampered_digest = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes, edges, details
    )
    object.__setattr__(tampered_digest.topology, "manifest_digest", "0" * 64)

    forged = storage.PreparedWorkflowProgressInitialPublication(
        topology=pub_one.topology,
        detail=pub_one.detail,
        reporting_policy="full",
    )

    invalid_pairs = [
        replace(pub_one),
        copy.copy(pub_one),
        copy.deepcopy(pub_one),
        replace(pub_one, detail=pub_two.detail),
        replace(pub_one, topology=pub_two.topology),
        tampered_scalar,
        tampered_policy,
        tampered_digest,
        forged,
    ]
    for candidate in invalid_pairs:
        with pytest.raises(storage.WorkflowProgressStorageError):
            storage.stage_workflow_progress_initial_publication(candidate)
    assert _db_counts() == {"run_storage": 0, "manifests": 0, "pages": 0, "details": 0}

    # Stage a valid candidate once, then confirm persistence rejects every invalid pair
    # without writing any detail rows or promoting the manifest.
    manifest_id = storage.stage_workflow_progress_initial_publication(pub_one)
    assert manifest_id is not None
    summary = _summary_for(identity)
    counts_after_stage = _db_counts()

    with pytest.raises(storage.WorkflowProgressStorageError):
        storage.persist_workflow_progress_publication(
            identity,
            summary,
            manifest_id=manifest_id,
            prepared_topology=pub_one.topology,  # type: ignore[arg-type]
        )

    for candidate in invalid_pairs:
        with pytest.raises(storage.WorkflowProgressStorageError):
            storage.persist_workflow_progress_publication(
                identity,
                summary,
                manifest_id=manifest_id,
                prepared_initial_publication=candidate,
            )

    assert _db_counts() == counts_after_stage
    manifest = WorkflowProgressTopologyManifest.objects.get(pk=manifest_id)
    assert manifest.slot == WorkflowProgressTopologySlot.PENDING
    execution.refresh_from_db()
    assert execution.workflow_progress_summary_json is None


@pytest.mark.django_db
def test_composite_rejects_wrong_identity_policy_and_conflicting_arguments_without_writes() -> None:
    exec_one = _execution(
        task_id="composite-conflict-1",
        run_id="00000000-0000-0000-0000-000000000711",
    )
    exec_two = _execution(
        task_id="composite-conflict-2",
        run_id="00000000-0000-0000-0000-000000000712",
    )
    id_one = _identity(exec_one)
    id_two = _identity(exec_two)
    nodes, edges, details = _graph_inputs()

    pub_one = preparation.prepare_workflow_progress_initial_publication(
        id_one, 1, nodes, edges, details, reporting_policy="full"
    )
    manifest_id = storage.stage_workflow_progress_initial_publication(pub_one)
    assert manifest_id is not None
    counts_after_stage = _db_counts()

    # Wrong identity rejected before any write.
    with pytest.raises(storage.WorkflowProgressStorageError, match="identity"):
        storage.persist_workflow_progress_publication(
            id_two,
            _summary_for(id_two),
            manifest_id=manifest_id,
            prepared_initial_publication=pub_one,
        )

    # Mismatched reporting policies rejected before any write.
    for wrong_policy in ("sampled", "terminal_only", "disabled"):
        with pytest.raises(storage.WorkflowProgressStorageConflictError):
            storage.persist_workflow_progress_publication(
                id_one,
                _summary_for(id_one, reporting_policy=wrong_policy),
                manifest_id=manifest_id,
                prepared_initial_publication=pub_one,
            )

    # Summary-only / omitted availability rejected even when reporting_policy matches.
    pub_term = preparation.prepare_workflow_progress_initial_publication(
        id_one, 1, nodes, edges, details[:1], reporting_policy="terminal_only"
    )
    with pytest.raises(storage.WorkflowProgressStorageConflictError, match="summary-only"):
        storage.persist_workflow_progress_publication(
            id_one,
            _summary_for(
                id_one,
                reporting_policy="terminal_only",
                availability="OMITTED_BY_POLICY",
            ),
            manifest_id=manifest_id,
            prepared_initial_publication=pub_term,
        )

    # Conflicting legacy arguments rejected before any write.
    leg_topo = preparation.prepare_workflow_progress_topology(id_one, 1, nodes, edges)
    leg_detail = storage.prepare_workflow_progress_detail(details, topology=leg_topo)
    with pytest.raises(storage.WorkflowProgressStorageError, match="legacy"):
        storage.persist_workflow_progress_publication(
            id_one,
            _summary_for(id_one),
            manifest_id=manifest_id,
            prepared_initial_publication=pub_one,
            prepared_topology=leg_topo,
        )
    with pytest.raises(storage.WorkflowProgressStorageError, match="legacy"):
        storage.persist_workflow_progress_publication(
            id_one,
            _summary_for(id_one),
            manifest_id=manifest_id,
            prepared_initial_publication=pub_one,
            prepared_detail=leg_detail,
        )

    # Conflicting sparse arguments rejected before any write.
    sparse_record = storage.prepare_workflow_progress_node_detail(
        workflow_detail("node-a", state="RUNNING"),
        identity=id_one,
    )
    with pytest.raises(storage.WorkflowProgressStorageError, match="sparse"):
        storage.persist_workflow_progress_publication(
            id_one,
            _summary_for(id_one),
            manifest_id=manifest_id,
            prepared_initial_publication=pub_one,
            detail_records=[sparse_record],
        )
    with pytest.raises(storage.WorkflowProgressStorageError, match="sparse"):
        storage.persist_workflow_progress_publication(
            id_one,
            _summary_for(id_one),
            manifest_id=manifest_id,
            prepared_initial_publication=pub_one,
            remove_node_ids=["node-a"],
        )

    assert _db_counts() == counts_after_stage
    assert WorkflowProgressTopologyManifest.objects.get(pk=manifest_id).slot == (
        WorkflowProgressTopologySlot.PENDING
    )
    exec_one.refresh_from_db()
    assert exec_one.workflow_progress_summary_json is None


@pytest.mark.django_db
def test_composite_binds_target_manifest_digest_even_when_structure_and_size_match() -> None:
    execution = _execution(task_id="composite-digest-binding")
    identity = _identity(execution)
    nodes_a, edges, details = _graph_inputs()
    # Change only one character in node-a's label: identical node_ids, kinds, edges,
    # and exact encoded/decoded byte lengths — ONLY manifest_digest & page digest differ.
    nodes_b = copy.deepcopy(nodes_a)
    nodes_b[0]["label"] = "Node node-X"
    assert len(nodes_b[0]["label"]) == len(nodes_a[0]["label"])

    pub_a = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes_a, edges, details
    )
    pub_b = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes_b, edges, details
    )
    assert pub_a.topology.node_ids == pub_b.topology.node_ids
    assert pub_a.topology.node_kinds == pub_b.topology.node_kinds
    assert pub_a.topology.edges == pub_b.topology.edges
    assert pub_a.topology.encoded_bytes == pub_b.topology.encoded_bytes
    assert pub_a.topology.manifest_digest != pub_b.topology.manifest_digest

    manifest_id = storage.stage_workflow_progress_initial_publication(pub_a)
    assert manifest_id is not None

    # Staging a conflicting pending composite topology raises ConflictError.
    with pytest.raises(storage.WorkflowProgressStorageConflictError):
        storage.stage_workflow_progress_initial_publication(pub_b)

    # Persisting pub_b against pub_a's manifest fails on manifest_digest binding.
    with pytest.raises(storage.WorkflowProgressStorageIntegrityError, match="conflicts"):
        storage.persist_workflow_progress_publication(
            identity,
            _summary_for(identity),
            manifest_id=manifest_id,
            prepared_initial_publication=pub_b,
        )

    assert WorkflowProgressNodeDetail.objects.count() == 0
    assert WorkflowProgressTopologyManifest.objects.get(pk=manifest_id).slot == (
        WorkflowProgressTopologySlot.PENDING
    )
    execution.refresh_from_db()
    assert execution.workflow_progress_summary_json is None


@pytest.mark.django_db
def test_composite_stale_run_fences_post_initial_conflict_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Stale execution never stages.
    finished = _execution(
        task_id="composite-stale-stage",
        run_id="00000000-0000-0000-0000-000000000721",
        state=TaskState.SUCCEEDED,
    )
    finished_id = _identity(finished)
    nodes, edges, details = _graph_inputs()
    finished_pub = preparation.prepare_workflow_progress_initial_publication(
        finished_id, 1, nodes, edges, details
    )
    assert storage.stage_workflow_progress_initial_publication(finished_pub) is None
    assert _db_counts() == {"run_storage": 0, "manifests": 0, "pages": 0, "details": 0}

    # 2. Stale execution after staging returns accepted=False without writes.
    stale_exec = _execution(
        task_id="composite-stale-persist",
        run_id="00000000-0000-0000-0000-000000000722",
    )
    stale_id = _identity(stale_exec)
    stale_pub = preparation.prepare_workflow_progress_initial_publication(
        stale_id, 1, nodes, edges, details
    )
    stale_manifest_id = storage.stage_workflow_progress_initial_publication(stale_pub)
    assert stale_manifest_id is not None
    RayTaskExecution.objects.filter(pk=stale_exec.pk).update(execution_generation=2)

    stale_result = storage.persist_workflow_progress_publication(
        stale_id,
        _summary_for(stale_id),
        manifest_id=stale_manifest_id,
        prepared_initial_publication=stale_pub,
    )
    assert stale_result.accepted is False
    assert WorkflowProgressNodeDetail.objects.count() == 0
    assert WorkflowProgressTopologyManifest.objects.get(pk=stale_manifest_id).slot == (
        WorkflowProgressTopologySlot.PENDING
    )

    # 3. Mid-transaction persistence failure rolls back all writes atomically.
    rb_exec = _execution(
        task_id="composite-rollback",
        run_id="00000000-0000-0000-0000-000000000723",
    )
    rb_id = _identity(rb_exec)
    rb_pub = preparation.prepare_workflow_progress_initial_publication(
        rb_id, 1, nodes, edges, details
    )
    rb_manifest_id = storage.stage_workflow_progress_initial_publication(rb_pub)
    assert rb_manifest_id is not None

    original_assign = runs_module._assign_workflow_progress_summary_locked
    monkeypatch.setattr(
        runs_module,
        "_assign_workflow_progress_summary_locked",
        lambda *_args, **_kwargs: False,
    )
    with pytest.raises(storage.WorkflowProgressStorageConflictError, match="lost ownership"):
        storage.persist_workflow_progress_publication(
            rb_id,
            _summary_for(rb_id),
            manifest_id=rb_manifest_id,
            prepared_initial_publication=rb_pub,
        )
    monkeypatch.setattr(
        runs_module,
        "_assign_workflow_progress_summary_locked",
        original_assign,
    )
    rb_storage = WorkflowProgressRunStorage.objects.get(execution=rb_exec)
    assert rb_storage.detail_revision is None
    assert rb_storage.detail_node_count == 0
    assert WorkflowProgressNodeDetail.objects.filter(run_storage=rb_storage).count() == 0
    assert WorkflowProgressTopologyManifest.objects.get(pk=rb_manifest_id).slot == (
        WorkflowProgressTopologySlot.PENDING
    )
    rb_exec.refresh_from_db()
    assert rb_exec.workflow_progress_summary_json is None

    # 4. Now persist succeeds, subsequent sparse update succeeds, and repeat composite fails.
    ok_result = storage.persist_workflow_progress_publication(
        rb_id,
        _summary_for(rb_id),
        manifest_id=rb_manifest_id,
        prepared_initial_publication=rb_pub,
    )
    assert ok_result.accepted is True

    # Follow-up sparse update works on top of the composite-published run.
    sparse_payload = workflow_detail("node-a", state="SUCCEEDED")
    sparse_payload["started_at"] = "2026-07-20T12:00:00Z"
    sparse_payload["finished_at"] = "2026-07-20T12:00:01Z"
    sparse_update = storage.prepare_workflow_progress_node_detail(
        sparse_payload,
        identity=rb_id,
    )
    sparse_summary = _summary_for(rb_id, summary_revision=2, running_count=1)
    sparse_summary["node_counts"]["pending"] = 1
    sparse_summary["node_counts"]["succeeded"] = 1
    sparse_result = storage.persist_workflow_progress_publication(
        rb_id,
        sparse_summary,
        manifest_id=rb_manifest_id,
        detail_records=[sparse_update],
    )
    assert sparse_result.accepted is True
    assert sparse_result.changed_node_count == 1

    # Post-initial composite staging and persistence are rejected without mutation.
    rb_pub_v2 = preparation.prepare_workflow_progress_initial_publication(
        rb_id, 2, nodes, edges, details
    )
    with pytest.raises(storage.WorkflowProgressStorageConflictError):
        storage.stage_workflow_progress_initial_publication(rb_pub_v2)
    with pytest.raises(storage.WorkflowProgressStorageConflictError):
        storage.persist_workflow_progress_publication(
            rb_id,
            _summary_for(rb_id, summary_revision=3),
            manifest_id=rb_manifest_id,
            prepared_initial_publication=rb_pub,
        )


def test_composite_preserves_explicit_non_default_database_alias(
    tmp_path: Path,
    django_db_setup: Any,
    django_db_blocker: Any,
) -> None:
    del django_db_setup
    secondary_db = tmp_path / "secondary.sqlite3"
    with django_db_blocker.unblock():
        databases = copy.deepcopy(connections.databases)
        databases["secondary"] = {
            **databases["default"],
            "NAME": str(secondary_db),
        }
        connections.databases["secondary"] = databases["secondary"]
        try:
            call_command("migrate", "django_ray", database="secondary", verbosity=0)
            baseline_default = _db_counts(using="default")
            sec_exec = _execution(
                task_id="composite-secondary-alias",
                run_id="00000000-0000-0000-0000-000000000731",
                using="secondary",
            )
            sec_id = _identity(sec_exec)
            nodes, edges, details = _graph_inputs()
            pub = preparation.prepare_workflow_progress_initial_publication(
                sec_id, 1, nodes, edges, details
            )

            manifest_id = storage.stage_workflow_progress_initial_publication(
                pub,
                using="secondary",
            )
            assert manifest_id is not None
            assert _db_counts(using="default") == baseline_default

            result = storage.persist_workflow_progress_publication(
                sec_id,
                _summary_for(sec_id),
                manifest_id=manifest_id,
                prepared_initial_publication=pub,
                using="secondary",
            )
            assert result.accepted is True
            assert _db_counts(using="default") == baseline_default
            assert _db_counts(using="secondary") == {
                "run_storage": 1,
                "manifests": 1,
                "pages": 2,
                "details": 3,
            }
            sec_exec.refresh_from_db(using="secondary")
            assert sec_exec.workflow_progress_summary_json is not None
            audit = storage.audit_workflow_progress_detail_storage(sec_id, using="secondary")
            assert audit.node_count == 3
            assert audit.detail_revision == 1
        finally:
            connections["secondary"].close()
            connections._connections.__dict__.pop("secondary", None)
            connections.databases.pop("secondary", None)


@pytest.mark.django_db
def test_bounded_terminal_and_summary_only_paths_remain_compatible() -> None:
    from tests.unit.test_workflow_progress_publication import (
        _execution as terminal_execution,
    )
    from tests.unit.test_workflow_progress_publication import (
        _snapshot as terminal_snapshot,
    )

    # Summary-only path remains intact.
    sum_exec = _execution(
        task_id="composite-compat-summary-only",
        run_id="00000000-0000-0000-0000-000000000741",
    )
    sum_id = _identity(sum_exec)
    summary_only = _summary_for(
        sum_id,
        node_count=1,
        edge_count=0,
        running_count=0,
        reporting_policy="terminal_only",
        availability="OMITTED_BY_POLICY",
    )
    assert runs_module.persist_workflow_progress_summary(sum_id, summary_only) is True
    assert WorkflowProgressRunStorage.objects.filter(execution=sum_exec).count() == 0

    # Bounded terminal path remains intact.
    _term_exec, term_id = terminal_execution()
    res = publication_module.publish_terminal_workflow_progress(
        term_id, terminal_snapshot(term_id), detail_days=7
    )
    assert res.accepted is True
    assert res.reason is publication_module.WorkflowProgressPilotReason.PUBLISHED


@pytest.mark.django_db
def test_composite_staging_rolls_back_on_mid_transaction_stale_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution = _execution(
        task_id="composite-stage-race-rollback",
        run_id="00000000-0000-0000-0000-000000000751",
    )
    identity = _identity(execution)
    nodes, edges, details = _graph_inputs()
    pub = preparation.prepare_workflow_progress_initial_publication(
        identity, 1, nodes, edges, details
    )

    original_matches = storage._stored_manifest_matches_prepared

    def flip_after_verify(manifest: Any, topology: Any, *, using: str) -> bool:
        matched = original_matches(manifest, topology, using=using)
        RayTaskExecution.objects.using(using).filter(pk=execution.pk).update(
            state=TaskState.SUCCEEDED
        )
        return matched

    monkeypatch.setattr(storage, "_stored_manifest_matches_prepared", flip_after_verify)
    assert storage.stage_workflow_progress_initial_publication(pub) is None
    assert _db_counts() == {"run_storage": 0, "manifests": 0, "pages": 0, "details": 0}


@pytest.mark.django_db
def test_composite_rejects_db_tampered_manifest_digest_and_supports_truncated_topology(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Direct DB tampering of stored manifest_digest is rejected without detail writes.
    exec_tamper = _execution(
        task_id="composite-db-digest-tamper",
        run_id="00000000-0000-0000-0000-000000000752",
    )
    id_tamper = _identity(exec_tamper)
    nodes, edges, details = _graph_inputs()
    pub = preparation.prepare_workflow_progress_initial_publication(
        id_tamper, 1, nodes, edges, details
    )
    manifest_id = storage.stage_workflow_progress_initial_publication(pub)
    assert manifest_id is not None
    WorkflowProgressTopologyManifest.objects.filter(pk=manifest_id).update(manifest_digest="0" * 64)
    with pytest.raises(storage.WorkflowProgressStorageIntegrityError):
        storage.persist_workflow_progress_publication(
            id_tamper,
            _summary_for(id_tamper),
            manifest_id=manifest_id,
            prepared_initial_publication=pub,
        )
    assert (
        WorkflowProgressNodeDetail.objects.filter(run_storage__execution=exec_tamper).count() == 0
    )

    # 2. Truncated composite topology (observed > retained, no observed_node_ids) persists
    #    with exact truncation metadata and observed counts.
    monkeypatch.setattr(storage, "WORKFLOW_PROGRESS_TOPOLOGY_NODE_MAX_ITEMS", 2)
    exec_trunc = _execution(
        task_id="composite-truncated",
        run_id="00000000-0000-0000-0000-000000000753",
    )
    id_trunc = _identity(exec_trunc)
    trunc_pub = preparation.prepare_workflow_progress_initial_publication(
        id_trunc, 1, nodes, edges, details, reporting_policy="full"
    )
    assert not hasattr(trunc_pub.topology, "observed_node_ids")
    assert trunc_pub.topology.observed_node_count == 3
    assert trunc_pub.topology.retained_node_count == 2
    assert "node_count_limit" in trunc_pub.topology.truncation_reasons

    trunc_manifest_id = storage.stage_workflow_progress_initial_publication(trunc_pub)
    assert trunc_manifest_id is not None
    trunc_result = storage.persist_workflow_progress_publication(
        id_trunc,
        _summary_for(id_trunc),
        manifest_id=trunc_manifest_id,
        prepared_initial_publication=trunc_pub,
    )
    assert trunc_result.accepted is True
    assert trunc_result.summary is not None
    assert trunc_result.summary["node_counts"]["discovered"] == 3
    assert trunc_result.summary["node_counts"]["retained_topology"] == 2
    assert trunc_result.summary["node_counts"]["retained_detail"] == 2
    assert trunc_result.summary["detail"]["availability"] == "TRUNCATED"
    assert "node_count_limit" in trunc_result.summary["detail"]["truncation_reasons"]
