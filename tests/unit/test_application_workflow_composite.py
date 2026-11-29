"""Unit tests for the deployed composite initial-publication qualification probe (#775)."""

from __future__ import annotations

import pytest

from django_ray.models import RayTaskExecution, WorkflowProgressRunStorage
from qualification.application.workflow_composite import verify_deployed_composite_publication


def test_composite_probe_requires_qualification_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "testproject.settings")
    with pytest.raises(ValueError, match="disposable qualification settings"):
        verify_deployed_composite_publication()


@pytest.mark.django_db
def test_composite_probe_verifies_handoff_and_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "testproject.settings_qualification")
    before_tasks = RayTaskExecution.objects.count()
    before_storage = WorkflowProgressRunStorage.objects.count()

    receipt = verify_deployed_composite_publication()

    assert receipt == {
        "scope": "composite_storage_handoff",
        "staged_and_persisted": True,
        "manifest_digest_bound": True,
        "readers_and_audit_verified": True,
        "sparse_followup_verified": True,
        "rejections_without_write": True,
        "stale_fence_verified": True,
        "cleanup_verified": True,
    }
    assert RayTaskExecution.objects.count() == before_tasks
    assert WorkflowProgressRunStorage.objects.count() == before_storage
