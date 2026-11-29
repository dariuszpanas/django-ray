"""Bounded composite initial-publication handoff proof inside the disposable fixture (#775).

This exercises the public composite preparation, staging, digest-bound persistence,
audit, bounded reader, sparse follow-up, rejection-without-write, and stale-fence
storage path against the disposable qualification PostgreSQL database, then removes
its synthetic task row and verifies zero leftover storage rows.
"""

from __future__ import annotations

import copy
import os
import stat
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

from django_ray.runtime.context import WorkflowRunIdentity


@contextmanager
def _private_preparation_tmpdir() -> Generator[str]:
    """Provide a private owner-only mode-0700 parent directory for SQLite preparation.

    An fsGroup-backed Kubernetes emptyDir mounted at ``/tmp`` can be root-owned,
    non-sticky mode 2777, which ``SQLitePreparationWorkspace`` intentionally
    refuses. Creating a private child and clearing inherited setgid satisfies
    the workspace ownership checks without modifying Pod manifests.
    """
    previous_tmpdir = os.environ.get("TMPDIR")
    previous_cached = tempfile.tempdir
    with tempfile.TemporaryDirectory(prefix="django-ray-composite-probe-") as probe_dir:
        if os.name == "posix":
            os.chmod(probe_dir, 0o700)
            info = os.stat(probe_dir, follow_symlinks=False)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError("Composite probe private tempdir ownership or mode is invalid")
        os.environ["TMPDIR"] = probe_dir
        tempfile.tempdir = probe_dir
        try:
            yield probe_dir
        finally:
            if previous_tmpdir is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = previous_tmpdir
            tempfile.tempdir = previous_cached


def _allow(_execution: object) -> bool:
    return True


def _probe_inputs() -> tuple[list[dict], list[dict], list[dict]]:
    nodes = [
        {
            "node_id": "step-a",
            "kind": "task",
            "label": "Composite Step A",
            "callable_path": "qualification.composite.step_a",
            "runtime_env": {},
            "ray_options": {},
        },
        {
            "node_id": "step-b",
            "kind": "map",
            "label": "Composite Map B",
            "callable_path": "qualification.composite.map_b",
            "runtime_env": {},
            "ray_options": {},
        },
        {
            "node_id": "step-c",
            "kind": "task",
            "label": "Composite Step C",
            "callable_path": "qualification.composite.step_c",
            "runtime_env": {},
            "ray_options": {},
        },
    ]
    edges = [
        {"source": "step-a", "target": "step-b"},
        {"source": "step-b", "target": "step-c"},
    ]
    details = [
        {
            "schema_version": 1,
            "node_id": "step-a",
            "invocation_identity": None,
            "state": "PENDING",
            "progress": None,
            "execution": None,
            "fanout": None,
            "started_at": None,
            "finished_at": None,
            "error": None,
            "recent_events": [],
        },
        {
            "schema_version": 1,
            "node_id": "step-b",
            "invocation_identity": None,
            "state": "RUNNING",
            "progress": None,
            "execution": None,
            "fanout": {
                "max_concurrency": 2,
                "max_items": 4,
                "submitted_items": 2,
                "completed_items": 1,
                "in_flight_items": 1,
                "input_exhausted": False,
            },
            "started_at": "2026-11-28T12:00:00Z",
            "finished_at": None,
            "error": None,
            "recent_events": [
                {
                    "event": "progress",
                    "state": "RUNNING",
                    "label": "Composite Map B",
                    "timestamp": "2026-11-28T12:00:01Z",
                }
            ],
        },
        {
            "schema_version": 1,
            "node_id": "step-c",
            "invocation_identity": None,
            "state": "PENDING",
            "progress": None,
            "execution": None,
            "fanout": None,
            "started_at": None,
            "finished_at": None,
            "error": None,
            "recent_events": [],
        },
    ]
    return nodes, edges, details


def _probe_summary(
    identity: WorkflowRunIdentity,
    *,
    summary_revision: int = 1,
    reporting_policy: str = "full",
    pending: int = 2,
    running: int = 1,
    succeeded: int = 0,
) -> dict:
    return {
        "schema_version": 3,
        "storage_protocol_version": 1,
        "run_identity": identity.as_dict(),
        "reporting_policy": reporting_policy,
        "selected_strategy": None,
        "plan_fingerprint": None,
        "limits_profile": "v1",
        "summary_revision": summary_revision,
        "topology_version": None,
        "detail_revision": None,
        "state": "RUNNING",
        "node_counts": {
            "declared": 3,
            "discovered": 3,
            "retained_topology": 0,
            "retained_detail": 0,
            "pending": pending,
            "running": running,
            "succeeded": succeeded,
            "failed": 0,
        },
        "edge_counts": {
            "declared": 2,
            "discovered": 2,
            "retained_topology": 0,
        },
        "progress_percent": 0.0,
        "timestamps": {
            "started_at": "2026-11-28T12:00:00Z",
            "updated_at": f"2026-11-28T12:00:0{summary_revision}Z",
            "finished_at": None,
        },
        "detail": {
            "availability": "NOT_REPORTED",
            "complete": False,
            "truncation_reasons": [],
        },
        "storage": {"kind": "database", "manifest_id": None},
        "retention": {"detail_days": 7, "detail_expires_at": None},
        "terminal": {"outcome": None, "finished_at": None},
    }


def verify_deployed_composite_publication() -> dict:
    """Exercise the public composite storage handoff on the disposable DB and clean up."""
    if os.environ.get("DJANGO_SETTINGS_MODULE") != "testproject.settings_qualification":
        raise ValueError("Composite publication probe requires disposable qualification settings")

    from django.utils import timezone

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
    from django_ray.workflow.progress import preparation, storage
    from django_ray.workflow.progress.reads import (
        get_workflow_node_detail,
        get_workflow_progress_summary,
        list_workflow_node_details,
        list_workflow_topology_edges,
        list_workflow_topology_nodes,
    )

    now = timezone.now()
    run_id = str(uuid4())
    execution = RayTaskExecution.objects.create(
        task_id=str(uuid4()),
        callable_path="qualification.application.workflow_composite.probe",
        queue_name="qualification-composite-probe",
        state=TaskState.RUNNING,
        attempt_number=1,
        execution_generation=1,
        workflow_run_id=run_id,
        started_at=now,
        last_heartbeat_at=now,
    )
    execution_pk = execution.pk
    try:
        with _private_preparation_tmpdir():
            identity = WorkflowRunIdentity(
                task_execution_pk=execution_pk,
                attempt_number=1,
                execution_generation=1,
                run_id=run_id,
            )
            nodes, edges, details = _probe_inputs()
            pub = preparation.prepare_workflow_progress_initial_publication(
                identity,
                1,
                nodes,
                edges,
                details,
                reporting_policy="full",
            )
            if hasattr(pub.topology, "observed_node_ids"):
                raise ValueError("Composite topology unexpectedly materialized observed_node_ids")

            # 1. Rejection without write before staging (copied pair).
            try:
                storage.stage_workflow_progress_initial_publication(replace(pub))
            except storage.WorkflowProgressStorageError:
                pass
            else:
                raise ValueError("Composite staging accepted a copied pair")
            if WorkflowProgressRunStorage.objects.filter(execution_id=execution_pk).exists():
                raise ValueError("Rejected composite staging wrote storage state")

            # 2. Stage and verify idempotent re-stage.
            manifest_id = storage.stage_workflow_progress_initial_publication(pub)
            if manifest_id is None:
                raise ValueError("Composite staging did not produce a manifest")
            if storage.stage_workflow_progress_initial_publication(pub) != manifest_id:
                raise ValueError("Repeated composite staging returned a different manifest")

            # 3. Wrong policy, conflicting sparse arg, and digest mismatch fail without writes.
            try:
                storage.persist_workflow_progress_publication(
                    identity,
                    _probe_summary(identity, reporting_policy="sampled"),
                    manifest_id=manifest_id,
                    prepared_initial_publication=pub,
                )
            except storage.WorkflowProgressStorageConflictError:
                pass
            else:
                raise ValueError("Composite persistence accepted a mismatched reporting policy")

            try:
                storage.persist_workflow_progress_publication(
                    identity,
                    _probe_summary(identity),
                    manifest_id=manifest_id,
                    prepared_initial_publication=pub,
                    remove_node_ids=["step-a"],
                )
            except storage.WorkflowProgressStorageError:
                pass
            else:
                raise ValueError("Composite persistence accepted conflicting sparse arguments")

            alt_nodes = copy.deepcopy(nodes)
            alt_nodes[0]["label"] = "Composite Step X"
            pub_alt = preparation.prepare_workflow_progress_initial_publication(
                identity,
                1,
                alt_nodes,
                edges,
                details,
                reporting_policy="full",
            )
            try:
                storage.persist_workflow_progress_publication(
                    identity,
                    _probe_summary(identity),
                    manifest_id=manifest_id,
                    prepared_initial_publication=pub_alt,
                )
            except storage.WorkflowProgressStorageIntegrityError:
                pass
            else:
                raise ValueError("Composite persistence accepted a mismatched manifest digest")

            if WorkflowProgressNodeDetail.objects.filter(
                run_storage__execution_id=execution_pk
            ).exists():
                raise ValueError("Rejected composite persistence wrote detail rows")

            # 4. Persist through the public composite handoff and verify digest, audit, and readers.
            result = storage.persist_workflow_progress_publication(
                identity,
                _probe_summary(identity),
                manifest_id=manifest_id,
                prepared_initial_publication=pub,
            )
            if (
                not result.accepted
                or result.changed_node_count != 3
                or result.removed_node_count != 0
            ):
                raise ValueError("Composite persistence failed to publish expected nodes")

            manifest = WorkflowProgressTopologyManifest.objects.get(pk=manifest_id)
            if (
                manifest.slot != WorkflowProgressTopologySlot.CURRENT
                or manifest.manifest_digest != pub.topology.manifest_digest
            ):
                raise ValueError(
                    "Stored manifest digest or slot did not bind prepared composite topology"
                )

            audit = storage.audit_workflow_progress_detail_storage(identity)
            if audit.node_count != 3 or audit.detail_revision != 1 or audit.topology_version != 1:
                raise ValueError("Composite storage audit returned unexpected aggregates")

            execution.refresh_from_db()
            public_summary = get_workflow_progress_summary(execution, authorize=_allow)
            if (
                public_summary["availability"] != "AVAILABLE"
                or list_workflow_topology_nodes(execution, authorize=_allow)["returned_count"] != 3
                or list_workflow_topology_edges(execution, authorize=_allow)["returned_count"] != 2
                or list_workflow_node_details(execution, authorize=_allow)["returned_count"] != 3
            ):
                raise ValueError("Bounded readers did not match composite-published state")
            node_b = get_workflow_node_detail(execution, "step-b", authorize=_allow)
            if not node_b["found"] or node_b["item"]["fanout"]["submitted_items"] != 2:
                raise ValueError("Composite map node detail was not readable")

            # 5. Subsequent sparse update remains compatible.
            sparse_detail = dict(details[0])
            sparse_detail["state"] = "SUCCEEDED"
            sparse_detail["started_at"] = "2026-11-28T12:00:00Z"
            sparse_detail["finished_at"] = "2026-11-28T12:00:02Z"
            sparse_record = storage.prepare_workflow_progress_node_detail(
                sparse_detail,
                identity=identity,
            )
            sparse_result = storage.persist_workflow_progress_publication(
                identity,
                _probe_summary(identity, summary_revision=2, pending=1, running=1, succeeded=1),
                manifest_id=manifest_id,
                detail_records=[sparse_record],
            )
            if not sparse_result.accepted or sparse_result.changed_node_count != 1:
                raise ValueError("Sparse follow-up failed on composite-published run")

            # 6. Stale-run fence refuses staging and persistence after state transition.
            RayTaskExecution.objects.filter(pk=execution_pk).update(state=TaskState.SUCCEEDED)
            stale_pub = preparation.prepare_workflow_progress_initial_publication(
                identity,
                2,
                nodes,
                edges,
                details,
                reporting_policy="full",
            )
            if storage.stage_workflow_progress_initial_publication(stale_pub) is not None:
                raise ValueError("Composite staging accepted a stale execution")
            stale_res = storage.persist_workflow_progress_publication(
                identity,
                _probe_summary(identity, summary_revision=3),
                manifest_id=manifest_id,
                prepared_initial_publication=pub,
            )
            if stale_res.accepted:
                raise ValueError("Composite persistence accepted a stale execution")
    finally:
        RayTaskExecution.objects.filter(pk=execution_pk).delete()

    if (
        RayTaskExecution.objects.filter(pk=execution_pk).exists()
        or WorkflowProgressRunStorage.objects.filter(execution_id=execution_pk).exists()
        or WorkflowProgressTopologyManifest.objects.filter(
            run_storage__execution_id=execution_pk
        ).exists()
        or WorkflowProgressTopologyPage.objects.filter(
            run_storage__execution_id=execution_pk
        ).exists()
        or WorkflowProgressTopologyManifestPage.objects.filter(
            manifest__run_storage__execution_id=execution_pk
        ).exists()
        or WorkflowProgressNodeDetail.objects.filter(
            run_storage__execution_id=execution_pk
        ).exists()
    ):
        raise ValueError("Composite publication probe left durable rows behind")

    return {
        "scope": "composite_storage_handoff",
        "staged_and_persisted": True,
        "manifest_digest_bound": True,
        "readers_and_audit_verified": True,
        "sparse_followup_verified": True,
        "rejections_without_write": True,
        "stale_fence_verified": True,
        "cleanup_verified": True,
    }
