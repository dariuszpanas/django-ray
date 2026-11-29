"""Unit tests for the deployed composite initial-publication qualification probe (#775)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from django_ray.models import RayTaskExecution, WorkflowProgressRunStorage
from qualification.application.workflow_composite import (
    _private_preparation_tmpdir,
    verify_deployed_composite_publication,
)


def test_private_preparation_tmpdir_overrides_and_restores_cached_tempdir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sentinel = str(tmp_path)
    monkeypatch.setenv("TMPDIR", sentinel)
    monkeypatch.setattr(tempfile, "tempdir", sentinel)

    with _private_preparation_tmpdir() as private_dir:
        assert private_dir != sentinel
        assert os.environ.get("TMPDIR") == private_dir
        assert tempfile.gettempdir() == private_dir
        assert Path(private_dir).is_dir()

    assert os.environ.get("TMPDIR") == sentinel
    assert tempfile.tempdir == sentinel
    assert not Path(private_dir).exists()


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
