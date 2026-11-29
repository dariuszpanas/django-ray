"""Resource-free unit tests for 3-shard Application Qualification convergence."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from qualification.application import converge as conv
from qualification.application import execution_witness as witness
from qualification.application import protected_logs, run_generation, run_reporting_benchmark
from qualification.application.budgets import EXECUTION_SHARDS
from qualification.application.lease_policy import FACTS as LEASE_FACTS
from qualification.application.protected_logs import FACTS as LOG_FACTS
from qualification.application.resource_profiles import select_profile
from qualification.application.result_presentation import EVIDENCE as RESULT_EVIDENCE
from qualification.application.run_chainsaw import validate_live_admin_assets
from qualification.application.run_rq2 import FACTS as RQ2_FACTS
from qualification.application.runtime_env_maintenance import FACTS as MAINTENANCE_FACTS
from qualification.application.runtime_env_refusal import CASES as REFUSAL_CASES
from qualification.application.runtime_env_refusal import FACTS as REFUSAL_FACTS
from qualification.application.workflow_fixtures import workflow_cases

HEAD = "a" * 40
TREE = "b" * 40
DIGEST = "c" * 64
IMAGE = f"localhost:5001/application-core@sha256:{DIGEST}"
BASE_IMAGE = f"localhost:5001/application-base@sha256:{'d' * 64}"
ASSET_SHA = "e" * 64
LANDING_SHA = "f" * 64


def _admin_assets(sha: str = ASSET_SHA) -> dict:
    return {
        "task_live.js": {"bytes": 4096, "sha256": sha},
        "workflow_diagnostics.js": {"bytes": 72053, "sha256": sha},
    }


def _browser_contract(policy: str = "full", attempts: int = 1, sha: str = ASSET_SHA) -> dict:
    return {
        "status": "passed",
        "policy": policy,
        "attempts_rendered": attempts,
        "javascript_errors": 0,
        "admin_assets": _admin_assets(sha),
        "diagnostics_preserved": True,
    }


def _receipt_bytes(layer: str, **fields) -> bytes:
    payload = {
        "schema_version": 1,
        "layer": layer,
        "status": "passed",
        "complete_application_gate": False,
        **fields,
    }
    return json.dumps(payload, sort_keys=True).encode()


def _first_receipt(profile: dict, *, sha: str = ASSET_SHA) -> bytes:
    uuids = (
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
    )
    trials = []
    for name, task_id in zip(("showcase-first", "showcase-warm"), uuids, strict=True):
        trials.append(
            {
                "name": name,
                "status": "passed",
                "terminal_observed": True,
                "elapsed_seconds": 1.25,
                "observations": [
                    {
                        "task_id": task_id,
                        "state": "SUCCEEDED",
                        "reporting_policy": "full",
                        "counts": {"nodes": 21, "edges": 28},
                        "api_admin_graph_match": True,
                        "fixture_graph_verified": True,
                        "complete_workflow_gate": False,
                        "admin_contract": {
                            "task_id": task_id,
                            "task_state": "SUCCEEDED",
                            "attempt_number": 1,
                            "admin_workflow": "verified",
                            "graph_status": "AVAILABLE",
                            "graph_nodes": 21,
                            "graph_edges": 28,
                            "graph_succeeded_nodes": 21,
                            "graph_preview_contract": "showcase-succeeded-verified",
                            "diagnostics_preserved": True,
                        },
                        "browser_contract": _browser_contract(sha=sha),
                    }
                ],
            }
        )
    return _receipt_bytes(
        "first_workflow_pair",
        complete_workflow_gate=False,
        ordering="before_node_probe_tasks_and_core_smoke",
        inputs={"item_count": 3, "work_seconds": 0.05},
        terminal_flush_timeout_seconds=15,
        qualification_profile=profile,
        trials=trials,
    )


def _core_receipt() -> bytes:
    task_id = "33333333-3333-4333-8333-333333333333"
    return _receipt_bytes(
        "application_core",
        lease_policy=dict.fromkeys(LEASE_FACTS, True),
        runtime_env_refusals={c: dict.fromkeys(REFUSAL_FACTS, True) for c in REFUSAL_CASES},
        runtime_env_maintenance={
            c: dict.fromkeys(facts, True) for c, facts in MAINTENANCE_FACTS.items()
        },
        ordinary_results=dict(RESULT_EVIDENCE),
        api={"task_id": task_id},
        executions=[
            {"task_id": task_id, "execution_id": 1},
            {"task_id": "44444444-4444-4444-8444-444444444444", "execution_id": 2},
        ],
        state_api_selection={
            "schema_version": 1,
            "execution_id": 1,
            "query_count": 4,
            "explicit_api_server_address": True,
            "explicit_ray_address": True,
            "configured_api_server_address": True,
            "configured_ray_address": True,
        },
        protected_runtime={
            "api_clear": True,
            "row_ids": [1, 2, 3],
            "started_at": "2026-11-28T00:00:00Z",
        },
    )


def _workflows_receipt(*, sha: str = ASSET_SHA) -> bytes:
    observations = {}
    for case in workflow_cases():
        attempts = [{"state": state} for state in case.states]
        attempts[-1]["browser_contract"] = _browser_contract(
            policy=case.policy, attempts=len(case.states), sha=sha
        )
        observations[case.name] = attempts
    return _receipt_bytes(
        "workflow_api_admin",
        complete_workflow_gate=False,
        publisher="default_terminal",
        observations=observations,
    )


def _rq2_receipt(generation: str) -> bytes:
    return _receipt_bytes(
        "application_rq2",
        generation=generation,
        budget_seconds=180,
        assertions=dict.fromkeys(RQ2_FACTS, True),
    )


def _showcase_receipt(generation: str, *, sha: str = ASSET_SHA) -> bytes:
    from qualification.application.showcase_failure import FACTS as SHOWCASE_FACTS

    task_id = "55555555-5555-4555-8555-555555555555"
    return _receipt_bytes(
        "application_showcase_failure",
        complete_workflow_gate=False,
        generation=generation,
        failed_stage=None,
        observation={
            "task_id": task_id,
            "state": "FAILED",
            "reporting_policy": "full",
            "counts": {"nodes": 16, "edges": 21},
            "api_admin_graph_match": True,
            "fixture_graph_verified": True,
            "complete_workflow_gate": False,
            "showcase_failure": dict.fromkeys(SHOWCASE_FACTS, True),
            "run_identity": {"attempt_number": 1},
            "admin_contract": {
                "topology_nodes": 16,
                "topology_edges": 21,
                "node_details": 16,
                "graph_nodes": 16,
                "graph_edges": 21,
                "graph_pending_nodes": 0,
                "graph_running_nodes": 0,
                "graph_succeeded_nodes": 15,
                "graph_failed_nodes": 1,
                "graph_failure_path_nodes": 16,
                "graph_failure_origins": 1,
                "graph_incoming_failure_edges": 1,
                "graph_available_previews": 13,
                "graph_failed_previews": 1,
                "graph_unavailable_previews": 1,
                "graph_preview_contract": "showcase-failed-verified",
                "diagnostics_preserved": True,
            },
            "browser_contract": _browser_contract(sha=sha),
        },
    )


def _protocol_receipt(generation: str) -> bytes:
    from qualification.application.run_protocol import FACTS

    return _receipt_bytes(
        "application_protocol",
        generation=generation,
        budget_seconds=120,
        assertions=dict.fromkeys(FACTS, True),
        failure_phase=None,
        failure_type=None,
        cleanup_failed=False,
    )


def _reporting_receipt() -> bytes:
    samples = [
        {"policy": policy, "repetition": rep}
        for rep in (1, 2, 3)
        for policy in ("full", "terminal_only", "disabled")
    ]
    return _receipt_bytes(
        "workflow_reporting_benchmark",
        report={
            "schema_version": 4,
            "benchmark": "django-ray-live-workflow-reporting-policies",
            "configuration": {"repetitions": 3, "terminal_publisher": "package_default"},
            "environment": {"database_vendor": "postgresql"},
            "samples": samples,
            "cleanup": {
                "requested": True,
                "status": "completed",
                "execution_rows_deleted": 9,
                "retained_for_admin_inspection": False,
            },
        },
    )


def _protected_log_receipt(generation: str) -> bytes:
    return _receipt_bytes(
        "application_protected_logs",
        generation=generation,
        assertions=dict.fromkeys(LOG_FACTS, True),
    )


@pytest.fixture
def sharded_workspace(tmp_path):
    profile = select_profile("standard", "acceptance")
    build_dir = tmp_path / "application-build"
    build_dir.mkdir()
    (build_dir / "source.txt").write_text(f"{HEAD}\n{TREE}\n", encoding="ascii")
    (build_dir / "source.sha256").write_text(f"{'1' * 64}  source.tar\n", encoding="ascii")
    (build_dir / "resource-profile.txt").write_text("standard\n", encoding="ascii")
    (build_dir / "validation-intent.txt").write_text("acceptance\n", encoding="ascii")
    (build_dir / "images.json").write_text(
        json.dumps(
            [
                {"RepoDigests": [BASE_IMAGE], "RootFS": {"Layers": ["sha256:base1"]}},
                {
                    "RepoDigests": [IMAGE],
                    "RootFS": {"Layers": ["sha256:base1", "sha256:core2"]},
                },
            ]
        ),
        encoding="utf-8",
    )

    shards_dir = tmp_path / "application-shards"
    for index, shard in enumerate(EXECUTION_SHARDS, 1):
        sdir = shards_dir / shard
        sdir.mkdir(parents=True)
        pod_uid = f"00000000-0000-4000-8000-00000000000{index}"
        web_runtime = {
            "pod": f"django-web-abc{index}",
            "uid": pod_uid,
            "container": "web",
            "image": IMAGE,
            "image_id": f"containerd://{IMAGE}",
            "ready": True,
            "restarts": 0,
        }
        landing = {
            "schema_version": 1,
            "status": "passed",
            "asset": "testproject/landing.js",
            "path": "/static/testproject/landing.js",
            "bytes": 1234,
            "sha256": LANDING_SHA,
            "pod": web_runtime["pod"],
            "uid": web_runtime["uid"],
            "container": "web",
        }
        setup_bytes = _receipt_bytes(
            "application_setup",
            postgresql_major=17,
            migrations_applied=True,
            static_collected=True,
            administrator_created=True,
            archives={"source": {"sha256": "2" * 64}, "recovery": {"sha256": "3" * 64}},
        )
        (sdir / "setup.json").write_bytes(setup_bytes)
        before_nodes = _receipt_bytes("generic_ray_nodes")
        after_nodes = _receipt_bytes(
            "generic_ray_nodes",
            cold_replacement=True,
            previous_receipt_sha256=hashlib.sha256(before_nodes).hexdigest(),
        )
        (sdir / "before-nodes.json").write_bytes(before_nodes)
        (sdir / "after-nodes.json").write_bytes(after_nodes)
        (sdir / "producers.json").write_text(
            json.dumps(
                [
                    {
                        "pod": f"pod-{shard}",
                        "uid": pod_uid,
                        "container": "assertions",
                        "image_id": IMAGE,
                    }
                ]
            ),
            encoding="utf-8",
        )
        (sdir / "runner.json").write_text(
            json.dumps({"ImageOS": "ubuntu26", "ImageVersion": "20261122.9"}),
            encoding="utf-8",
        )
        summary = {
            "status": "passed",
            "shard": shard,
            "namespace": f"django-ray-core-secret{index}",
            "namespace_uid": pod_uid,
            "namespace_removed": True,
            "image": IMAGE,
            "source_tree": TREE,
            "cold_ray": "required",
            "qualification_profile": profile,
            "complete_application_gate": False,
            "worker_images": {"schema_version": 1, "modes": {"sync": {}, "ml": {}}}
            if shard == "rq2-workers"
            else None,
            "web_runtime": web_runtime,
            "landing_asset": landing,
        }
        (sdir / "summary.json").write_text(json.dumps(summary), encoding="utf-8")

        if shard == "core":
            for gen in ("before", "after"):
                (sdir / f"{gen}-first.json").write_bytes(_first_receipt(profile))
                (sdir / f"{gen}-core.json").write_bytes(_core_receipt())
                (sdir / f"{gen}-showcase.json").write_bytes(_showcase_receipt(gen))
                (sdir / f"{gen}-protocol.json").write_bytes(_protocol_receipt(gen))
                (sdir / f"{gen}-protected-logs.json").write_bytes(_protected_log_receipt(gen))
            (sdir / "reporting.json").write_bytes(_reporting_receipt())
        elif shard == "workflows":
            for gen in ("before", "after"):
                (sdir / f"{gen}-workflows.json").write_bytes(_workflows_receipt())
        elif shard == "rq2-workers":
            for gen in ("before", "after"):
                (sdir / f"{gen}-rq2.json").write_bytes(_rq2_receipt(gen))

    output_dir = tmp_path / "application-evidence"
    return tmp_path, build_dir, shards_dir, output_dir


def test_converge_assembles_all_20_receipts_and_passes_witness_v2(sharded_workspace):
    tmp_path, build_dir, shards_dir, output_dir = sharded_workspace
    converged = conv.converge(build_dir=build_dir, shards_dir=shards_dir, output_dir=output_dir)
    assert converged["status"] == "passed"
    assert converged["mode"] == "sharded"
    assert "namespace" not in converged
    assert set(converged["shards"]) == set(EXECUTION_SHARDS)
    expected_files = {f"{name}.json" for name in witness.RECEIPT_NAMES}
    assert {path.name for path in output_dir.iterdir()} == expected_files

    event_path = tmp_path / "event.json"
    event_path.write_text(
        json.dumps(
            {
                "repository": {"id": 790856348, "full_name": "dariuszpanas/django-ray"},
                "sender": {"id": 15094983},
                "pull_request": {
                    "number": 840,
                    "user": {"id": 15094983},
                    "base": {"sha": "9" * 40, "repo": {"id": 790856348}},
                    "head": {"sha": HEAD, "repo": {"id": 790856348}},
                },
            }
        ),
        encoding="utf-8",
    )
    env = {
        "GITHUB_REPOSITORY": "dariuszpanas/django-ray",
        "GITHUB_REPOSITORY_ID": "790856348",
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_ACTOR_ID": "15094983",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_SHA": "8" * 40,
        "GITHUB_WORKFLOW_SHA": "8" * 40,
        "GITHUB_WORKFLOW_REF": "dariuszpanas/django-ray/.github/workflows/qualification-gate.yml@refs/pull/840/merge",
        "SOURCE_SHA": HEAD,
        "RESOURCE_PROFILE": "standard",
        "VALIDATION_INTENT": "acceptance",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "ImageOS": "ubuntu26",
        "ImageVersion": "20261122.9",
        "WITNESS_ARTIFACT_ID": "99",
        "WITNESS_ARTIFACT_DIGEST": "7" * 64,
        **dict.fromkeys(("WITNESS_STEP_" + step.upper() for step in witness.STEPS), "success"),
    }
    record = witness.produce(env, event_path=event_path, temporary=tmp_path)
    assert record["status"] == "passed"
    assert record["schema_version"] == 2
    assert record["failures"] == []
    assert len(record["receipt_files"]) == 25
    assert set(record["shards"]) == set(EXECUTION_SHARDS)


@pytest.mark.parametrize(
    "tamper",
    [
        "missing_shard",
        "failed_shard",
        "source_tree",
        "image",
        "landing_hash",
        "archive_hash",
        "cold_nodes_workflows",
        "admin_asset_mismatch",
        "missing_worker_images",
        "bad_runner",
    ],
)
def test_converge_rejects_cross_shard_mismatches_fail_closed(sharded_workspace, tamper):
    _tmp, build_dir, shards_dir, output_dir = sharded_workspace
    if tamper == "missing_shard":
        for child in (shards_dir / "rq2-workers").iterdir():
            child.unlink()
        (shards_dir / "rq2-workers").rmdir()
    elif tamper == "failed_shard":
        p = shards_dir / "workflows/summary.json"
        d = json.loads(p.read_text())
        d["status"] = "failed"
        p.write_text(json.dumps(d))
    elif tamper == "source_tree":
        p = shards_dir / "workflows/summary.json"
        d = json.loads(p.read_text())
        d["source_tree"] = "0" * 40
        p.write_text(json.dumps(d))
    elif tamper == "image":
        p = shards_dir / "rq2-workers/summary.json"
        d = json.loads(p.read_text())
        d["image"] = f"localhost:5001/application-core@sha256:{'0' * 64}"
        p.write_text(json.dumps(d))
    elif tamper == "landing_hash":
        p = shards_dir / "workflows/summary.json"
        d = json.loads(p.read_text())
        d["landing_asset"]["sha256"] = "0" * 64
        p.write_text(json.dumps(d))
    elif tamper == "archive_hash":
        p = shards_dir / "rq2-workers/setup.json"
        d = json.loads(p.read_text())
        d["archives"]["recovery"]["sha256"] = "0" * 64
        p.write_text(json.dumps(d))
    elif tamper == "cold_nodes_workflows":
        p = shards_dir / "workflows/after-nodes.json"
        d = json.loads(p.read_text())
        d["previous_receipt_sha256"] = "0" * 64
        p.write_text(json.dumps(d))
    elif tamper == "admin_asset_mismatch":
        (shards_dir / "workflows/before-workflows.json").write_bytes(
            _workflows_receipt(sha="0" * 64)
        )
    elif tamper == "missing_worker_images":
        p = shards_dir / "rq2-workers/summary.json"
        d = json.loads(p.read_text())
        d["worker_images"] = None
        p.write_text(json.dumps(d))
    elif tamper == "bad_runner":
        (shards_dir / "core/runner.json").write_text(json.dumps({"ImageOS": "bad\nval"}))

    with pytest.raises(ValueError):
        conv.converge(build_dir=build_dir, shards_dir=shards_dir, output_dir=output_dir)


def test_converge_cli_and_stdlib_startup(sharded_workspace, tmp_path):
    _tmp, build_dir, shards_dir, output_dir = sharded_workspace
    assert (
        conv.main(
            [
                "--build-dir",
                str(build_dir),
                "--shards-dir",
                str(shards_dir),
                "--output",
                str(output_dir),
            ]
        )
        == 0
    )
    # Second run onto existing output directory fails closed.
    assert (
        conv.main(
            [
                "--build-dir",
                str(build_dir),
                "--shards-dir",
                str(shards_dir),
                "--output",
                str(output_dir),
            ]
        )
        == 1
    )
    script = (
        "import runpy, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "sys.argv = ['qualification.application.converge', '--help']\n"
        "try:\n"
        "    runpy.run_module('qualification.application.converge', run_name='__main__')\n"
        "except SystemExit as e:\n"
        "    assert e.code == 0\n"
        "assert not any(m in sys.modules for m in ('django', 'django_ray', 'ray', 'yaml'))\n"
    )
    res = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res.returncode == 0, res.stderr


def test_shard_generation_commands_and_non_core_skips(capsys, tmp_path):
    for shard, expected in (
        ("core", ["first", "nodes", "core", "showcase", "protocol"]),
        ("workflows", ["nodes", "workflows"]),
        ("rq2-workers", ["nodes", "rq2"]),
    ):
        cmds = run_generation.generation_commands(
            "before", "http://django-web:8000", Path("/credentials/token"), shard=shard
        )
        assert [name for name, _ in cmds] == expected
    assert protected_logs.main(["--shard", "workflows"]) == 0
    assert protected_logs.main(["--shard", "rq2-workers"]) == 0
    assert (
        run_reporting_benchmark.main(
            ["--shard", "workflows", "--output", str(tmp_path / "ignored.json")]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {
        "reporting_benchmark": "skipped",
        "shard": "workflows",
    }
    validate_live_admin_assets({}, shard="rq2-workers")


def test_converge_resolves_latest_shard_attempt_across_partial_reruns(sharded_workspace, tmp_path):
    import shutil

    _tmp, build_dir, flat_shards, _output_dir = sharded_workspace
    downloaded = tmp_path / "downloaded-shards"
    downloaded.mkdir()
    run_id = 46219999999
    shutil.copytree(flat_shards / "core", downloaded / f"application-shard-core-{run_id}-1")
    shutil.copytree(
        flat_shards / "rq2-workers", downloaded / f"application-shard-rq2-workers-{run_id}-1"
    )
    # Simulate workflows failing on attempt 1 and passing on partial rerun attempt 2.
    failed_attempt = downloaded / f"application-shard-workflows-{run_id}-1"
    failed_attempt.mkdir()
    (failed_attempt / "summary.json").write_text(json.dumps({"status": "failed"}), encoding="utf-8")
    shutil.copytree(
        flat_shards / "workflows", downloaded / f"application-shard-workflows-{run_id}-2"
    )

    output_dir = tmp_path / "out"
    assert (
        conv.main(
            [
                "--build-dir",
                str(build_dir),
                "--shards-dir",
                str(downloaded),
                "--run-id",
                str(run_id),
                "--max-attempt",
                "2",
                "--output",
                str(output_dir),
            ]
        )
        == 0
    )
    summary = json.loads((output_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "passed"
    assert set(summary["shards"]) == {"core", "workflows", "rq2-workers"}

    # Attempt exceeding --max-attempt fails closed.
    with pytest.raises(ValueError, match="exceeds current attempt"):
        conv.converge(
            build_dir=build_dir,
            shards_dir=downloaded,
            output_dir=tmp_path / "out-max",
            run_id=run_id,
            max_attempt=1,
        )

    # Providing only one of run_id / max_attempt fails closed.
    with pytest.raises(ValueError, match="provided together"):
        conv.converge(
            build_dir=build_dir,
            shards_dir=downloaded,
            output_dir=tmp_path / "out-half",
            run_id=run_id,
        )

    # Stray / mismatched run_id artifact directory fails closed.
    (downloaded / "application-shard-core-999-1").mkdir()
    with pytest.raises(ValueError, match="Unexpected shard artifact directory"):
        conv.converge(
            build_dir=build_dir,
            shards_dir=downloaded,
            output_dir=tmp_path / "out-stray",
            run_id=run_id,
            max_attempt=2,
        )
