from __future__ import annotations

import json
import re
import textwrap
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from packaging.version import Version

PROJECT_ROOT = Path(__file__).parents[2]
CI_WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"
DOCS_WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "docs.yml"
RELEASE_WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "release.yml"
WORKFLOWS = PROJECT_ROOT / ".github" / "workflows"
MAKEFILE = PROJECT_ROOT / "Makefile"
TEST_SUITE_TAXONOMY = PROJECT_ROOT / ".github" / "test-suite-taxonomy.json"
CONTRIBUTING = PROJECT_ROOT / "CONTRIBUTING.md"
CONTRIBUTING_DOCS = PROJECT_ROOT / "docs" / "contributing.md"
REQUIRED_CHECK_JOBS = {
    ("ci.yml", "ci-gate"): "CI Gate",
    ("qualification-gate.yml", "qualification-gate"): "Qualification Gate",
    ("commit-messages.yml", "conventional-commits"): "Commit Messages",
}
REQUIRED_CHECK_NAMES = {"Commit Messages", "CI Gate", "Qualification Gate"}
EXPLICIT_NONBLOCKING_PR_JOBS: dict[tuple[str, str], str] = {
    ("native-shutdown-investigation.yml", "investigate"): (
        "Native shutdown sampling is diagnostic and does not replace CI Gate"
    ),
    ("native-shutdown-investigation.yml", "native-exit"): (
        "Native exit controls are manual diagnostics and do not replace CI Gate"
    ),
    ("native-shutdown-investigation.yml", "real-ray-stress"): (
        "Real Ray stress sampling is a manual diagnostic and does not replace CI Gate"
    ),
    ("windows-smoke.yml", "windows-smoke"): "Windows compatibility is hosted-only and advisory",
    ("pr-review.yml", "resolve"): (
        "Automated pull-request review verdicts publish GitHub review states"
        " without replacing CI Gate"
    ),
    ("pr-review.yml", "publish-review"): (
        "Automated pull-request review verdicts publish GitHub review states"
        " without replacing CI Gate"
    ),
}


def _workflow_paths() -> list[Path]:
    return sorted(path for path in WORKFLOWS.iterdir() if path.suffix in {".yml", ".yaml"})


def _workflow(path: Path = CI_WORKFLOW) -> dict[str, Any]:
    loaded = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(loaded, dict), path
    return loaded


def _jobs(path: Path = CI_WORKFLOW) -> dict[str, dict[str, Any]]:
    jobs = _workflow(path).get("jobs")
    assert isinstance(jobs, dict), path
    assert all(isinstance(job_id, str) and isinstance(job, dict) for job_id, job in jobs.items())
    return jobs


def _events(path: Path) -> set[str]:
    events = _workflow(path).get("on")
    if isinstance(events, str):
        return {events}
    if isinstance(events, list):
        return {event for event in events if isinstance(event, str)}
    if isinstance(events, dict):
        return {event for event in events if isinstance(event, str)}
    return set()


@pytest.mark.parametrize(
    ("workflow_name", "job_id"),
    [
        ("ci.yml", "docs"),
        ("docs.yml", "build"),
        ("release.yml", "build"),
        ("release-candidate-qualification.yml", "build"),
    ],
)
def test_changelog_tag_validation_jobs_fetch_complete_tag_inventory(
    workflow_name: str,
    job_id: str,
) -> None:
    job = _jobs(WORKFLOWS / workflow_name)[job_id]
    steps = job["steps"]
    assert isinstance(steps, list)
    checkout = next(
        step
        for step in steps
        if isinstance(step, dict) and str(step.get("uses", "")).startswith("actions/checkout@")
    )

    assert checkout["with"]["fetch-depth"] == "0"
    commands = "\n".join(
        str(step["run"]) for step in steps if isinstance(step, dict) and "run" in step
    )
    assert "scripts/validate_release.py" in commands
    assert "--development" in commands
    assert "--require-git-tags" in commands
    assert "--allow-release-candidate" in commands


def test_manual_release_is_bound_to_full_fetched_main_sha_before_build() -> None:
    workflow = _workflow(RELEASE_WORKFLOW)
    dispatch = workflow["on"]["workflow_dispatch"]
    inputs = dispatch["inputs"]
    assert inputs["candidate_sha"] == {
        "description": "Authorized full origin/main commit SHA",
        "required": "true",
        "type": "string",
    }

    steps = _jobs(RELEASE_WORKFLOW)["build"]["steps"]
    by_name = {
        str(step["name"]): step for step in steps if isinstance(step, dict) and "name" in step
    }
    input_validation = by_name["Validate manual candidate input"]
    assert input_validation["if"] == "github.event_name == 'workflow_dispatch'"
    assert input_validation["env"] == {
        "CANDIDATE_SHA": "${{ inputs.candidate_sha }}",
        "DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
        "EVENT_REF": "${{ github.ref }}",
        "EVENT_SHA": "${{ github.sha }}",
    }
    assert "^[0-9a-f]{40}$" in input_validation["run"]
    assert '"$EVENT_REF" != "refs/heads/$DEFAULT_BRANCH"' in input_validation["run"]
    assert '"$CANDIDATE_SHA" != "$EVENT_SHA"' in input_validation["run"]

    checkout = by_name["Check out manual candidate"]
    assert checkout["if"] == "github.event_name == 'workflow_dispatch'"
    assert checkout["with"] == {
        "fetch-depth": "0",
        "persist-credentials": "false",
        "ref": "${{ github.event.repository.default_branch }}",
    }

    checked_out = by_name["Confirm checked out manual candidate"]
    assert checked_out["if"] == "github.event_name == 'workflow_dispatch'"
    assert checked_out["env"] == {
        "CANDIDATE_SHA": "${{ inputs.candidate_sha }}",
        "EVENT_SHA": "${{ github.sha }}",
    }
    assert 'checked_out_sha="$(git rev-parse HEAD)"' in checked_out["run"]
    assert '"$checked_out_sha" != "$CANDIDATE_SHA"' in checked_out["run"]
    assert '"$checked_out_sha" != "$EVENT_SHA"' in checked_out["run"]

    refresh = by_name["Refresh release refs"]
    assert "git fetch --force --prune --tags origin" in refresh["run"]
    assert "+refs/heads/main:refs/remotes/origin/main" in refresh["run"]

    manual = by_name["Verify manual candidate source"]
    assert manual["if"] == "github.event_name == 'workflow_dispatch'"
    assert manual["env"] == {
        "CANDIDATE_SHA": "${{ inputs.candidate_sha }}",
        "EVENT_SHA": "${{ github.sha }}",
    }
    assert "scripts/verify_release_source.py" in manual["run"]
    assert '--manual-candidate "$CANDIDATE_SHA"' in manual["run"]
    assert '--event-sha "$EVENT_SHA"' in manual["run"]

    step_names = [
        str(step.get("name", step.get("uses", ""))) for step in steps if isinstance(step, dict)
    ]
    assert step_names.index("Validate manual candidate input") < step_names.index(
        "Check out manual candidate"
    )
    assert step_names.index("Check out manual candidate") < step_names.index(
        "Confirm checked out manual candidate"
    )
    assert step_names.index("Confirm checked out manual candidate") < step_names.index(
        "Refresh release refs"
    )
    assert step_names.index("Refresh release refs") < step_names.index(
        "Verify manual candidate source"
    )
    assert step_names.index("Verify manual candidate source") < step_names.index("Install uv")
    assert step_names.index("Verify manual candidate source") < step_names.index("Build package")
    assert _needs(_jobs(RELEASE_WORKFLOW)["build"]) == {
        "source-preflight",
        "dependency-audit",
    }


def test_manual_and_production_release_validation_remain_distinct() -> None:
    steps = _jobs(RELEASE_WORKFLOW)["build"]["steps"]
    by_name = {
        str(step["name"]): step for step in steps if isinstance(step, dict) and "name" in step
    }

    production = by_name["Verify production tag source"]
    assert production["if"] == (
        "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')"
    )
    assert '--production-tag "$RELEASE_TAG"' in production["run"]

    candidate_validation = by_name["Validate TestPyPI candidate version"]
    assert candidate_validation["if"] == "github.event_name == 'workflow_dispatch'"
    assert "--testpypi-candidate" in candidate_validation["run"]

    production_validation = by_name["Validate production release version"]
    assert production_validation["if"] == (
        "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')"
    )
    assert (
        'version="$(uv run --no-sync python scripts/validate_release.py "$RELEASE_REF")"'
        in production_validation["run"]
    )


def test_candidate_artifact_workflow_is_manual_read_only_and_never_publishes() -> None:
    workflow = _workflow(WORKFLOWS / "release-candidate-qualification.yml")
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {"version", "candidate_sha"}
    assert workflow["permissions"] == {"contents": "read", "checks": "read", "actions": "read"}
    assert set(workflow["jobs"]) == {"build", "test", "candidate-gate"}
    for job in workflow["jobs"].values():
        assert job["runs-on"] == "ubuntu-latest"
        assert 1 <= int(job["timeout-minutes"]) <= 51
        assert "environment" not in job and "permissions" not in job
        for step in job["steps"]:
            assert not any(name in str(step) for name in ("secrets.", "pypi-publish", "gh release"))
            if str(step.get("uses", "")).startswith("actions/checkout@"):
                assert step["with"]["ref"] == "${{ github.sha }}"
                assert step["with"]["persist-credentials"] == "false"
    build = workflow["jobs"]["build"]
    commands = "\n".join(step.get("run", "") for step in build["steps"])
    assert 'test "$EVENT_REF" = "refs/heads/$DEFAULT_BRANCH"' in commands
    assert 'test "$CANDIDATE_SHA" = "$EVENT_SHA"' in commands
    assert '--manual-candidate "$CANDIDATE_SHA" --event-sha "$EVENT_SHA"' in commands
    assert commands.index("verify_release_source.py") < commands.index("wait_for_ci_checkpoint.py")
    assert commands.index("wait_for_ci_checkpoint.py") < commands.index("uv build")
    assert "--testpypi-candidate" in commands
    assert commands.count("uv build") == 1
    assert "HEAD^{tree}" in commands and "sha256sum dist/*.whl dist/*.tar.gz" in commands


def test_qualification_callers_preserve_workload_time_after_the_bounded_ci_wait() -> None:
    from scripts.wait_for_ci_checkpoint import CHECKPOINT_SECONDS

    # Caller job budgets must include the prerequisite and preserve their
    # existing post-checkpoint allowance. Application additionally covers all
    # its setup, native-workload and cleanup step ceilings without truncation.
    minimum_workload_minutes = {
        ("application-qualification.yml", "ci-checkpoint"): 4,
        ("upgrade-native-qualification.yml", "ci-checkpoint"): 4,
        ("latency-qualification.yml", "latency"): 25,
        ("cancellation-qualification.yml", "cancellation"): 20,
        ("monitoring-qualification.yml", "monitoring"): 65,
        ("release-candidate-qualification.yml", "build"): 15,
    }
    callers = set()
    for path in WORKFLOWS.glob("*.yml"):
        for job_id, job in _jobs(path).items():
            for step in job.get("steps", []):
                if "scripts/wait_for_ci_checkpoint.py" not in step.get("run", ""):
                    continue
                identity = path.name, job_id
                callers.add(identity)
                wait_minutes = int(step["timeout-minutes"])
                assert CHECKPOINT_SECONDS + 60 <= wait_minutes * 60
                assert int(job["timeout-minutes"]) >= (
                    wait_minutes + minimum_workload_minutes[identity]
                )
    assert callers == set(minimum_workload_minutes)


def test_cancellation_evidence_is_required_only_after_its_rehearsal_starts() -> None:
    job = _jobs(WORKFLOWS / "cancellation-qualification.yml")["cancellation"]
    execution = next(step for step in job["steps"] if step.get("id") == "cancellation_rehearsal")
    assert "280s" in execution["run"]
    upload = job["steps"][-1]
    assert upload["if"] == (
        'always() && contains(fromJSON(\'["success", "failure", "cancelled"]\'), '
        "steps.cancellation_rehearsal.outcome)"
    )
    assert upload["with"]["if-no-files-found"] == "error"


def test_candidate_artifact_matrix_verifies_both_installs_and_their_actual_dependencies() -> None:
    job = _jobs(WORKFLOWS / "release-candidate-qualification.yml")["test"]
    assert _needs(job) == {"build"}
    assert "if" not in job
    assert job["strategy"] == {
        "fail-fast": "false",
        "matrix": {"python-version": ["3.12", "3.13", "3.14"]},
    }
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    assert "sha256sum --check candidate-evidence/SHA256SUMS" in commands
    assert commands.index("sha256sum --check") < commands.index("uv pip install")
    assert "scripts/audit_runtime_dependencies.py" in commands
    assert "for kind in wheel sdist; do" in commands
    assert 'uv venv --python "$PYTHON_VERSION" "$RUNNER_TEMP/candidate-$kind"' in commands
    assert 'uv pip check --python "$interpreter"' in commands
    assert '"$interpreter" -I scripts/verify_wheel.py' in commands
    assert 'uv pip list --python "$interpreter" --format json' in commands
    assert "scripts/installed_candidate_requirements.py" in commands
    assert "python -m scripts.retry_pypi_audit" in commands
    assert "--strict --disable-pip --no-deps" in commands
    assert commands.index("scripts.retry_pypi_audit") < commands.index("success.txt")


@pytest.mark.parametrize("failure", [None, "skipped-build", "skipped-test", "missing", "source"])
def test_candidate_artifact_gate_requires_each_current_source_matrix_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    job = _jobs(WORKFLOWS / "release-candidate-qualification.yml")["candidate-gate"]
    assert job["if"] == "always()" and _needs(job) == {"build", "test"}
    run = job["steps"][-1]["run"]
    script = run.split("python3 - <<'PY'\n", 1)[1].split("\nPY", 1)[0]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BUILD_RESULT", "skipped" if failure == "skipped-build" else "success")
    monkeypatch.setenv("TEST_RESULT", "skipped" if failure == "skipped-test" else "success")
    monkeypatch.setenv("SOURCE_SHA", "a" * 40)
    for version in ("3.12", "3.13", "3.14"):
        root = tmp_path / "candidate-results" / f"release-candidate-evidence-python-{version}"
        root.mkdir(parents=True)
        if failure != "missing" or version != "3.13":
            (root / "success.txt").write_text(version)
        source = "b" * 40 if failure == "source" and version == "3.13" else "a" * 40
        (root / "source.txt").write_text(source + "\n" + "c" * 40 + "\n")
    if failure is None:
        exec(compile(script, "<candidate-artifact-gate>", "exec"), {})
    else:
        with pytest.raises((SystemExit, FileNotFoundError)):
            exec(compile(script, "<candidate-artifact-gate>", "exec"), {})


def _needs(job: dict[str, Any]) -> set[str]:
    needs = job.get("needs", [])
    if isinstance(needs, str):
        return {needs}
    assert isinstance(needs, list)
    assert all(isinstance(job_id, str) for job_id in needs)
    return set(cast(list[str], needs))


def test_workflows_declare_least_privilege_token_permissions() -> None:
    for path in _workflow_paths():
        permissions = _workflow(path).get("permissions")
        assert isinstance(permissions, dict), path

    for path in (CI_WORKFLOW, DOCS_WORKFLOW, RELEASE_WORKFLOW):
        assert _workflow(path)["permissions"] == {"contents": "read"}

    release_jobs = _jobs(RELEASE_WORKFLOW)
    assert release_jobs["publish-testpypi"]["permissions"] == {"id-token": "write"}
    assert release_jobs["publish-pypi"]["permissions"] == {"id-token": "write"}
    assert release_jobs["github-release"]["permissions"] == {"contents": "write"}


def test_native_shutdown_actor_control_keeps_fixed_selection_and_deadlines() -> None:
    workflow = _workflow(WORKFLOWS / "native-shutdown-investigation.yml")
    job = workflow["jobs"]["investigate"]
    steps = {step["name"]: step for step in job["steps"] if "name" in step}
    sampler_name = "Observe bounded fresh-interpreter shutdowns"
    control_name = "Observe existing actor and cancellation shutdowns"
    control = steps[control_name]
    run = control["run"]

    assert workflow["permissions"] == {"contents": "read"}
    debugger = steps["Install native shutdown debugger"]
    assert debugger["run"] == "sudo --non-interactive python3 scripts/install_ci_debugger.py"
    assert debugger["timeout-minutes"] == "3"
    assert "scripts/install_ci_debugger.py" in workflow["on"]["pull_request"]["paths"]
    assert "tests/unit/test_install_ci_debugger.py" in workflow["on"]["pull_request"]["paths"]
    assert "continue-on-error" not in debugger
    assert list(steps).index("Install native shutdown debugger") < list(steps).index(
        "Verify diagnostic machinery"
    )
    assert job["timeout-minutes"] == "43"
    assert steps[sampler_name]["timeout-minutes"] == "21"
    assert control["timeout-minutes"] == "10"
    assert list(steps).index(sampler_name) < list(steps).index(control_name)
    assert list(steps).index(control_name) < list(steps).index("Retain bounded diagnostic evidence")
    assert control["shell"] == "bash"
    assert "if" not in control
    assert "continue-on-error" not in control
    assert "set -euo pipefail" in run
    assert "for attempt in 1 2 3; do" in run
    assert "timeout --signal=TERM --kill-after=10s 180s" in run
    assert 'scripts/observe_pytest_exit.py --native-debug -- "${cases[@]}"' in run
    assert "--cov=src --cov-report=term --cov-fail-under=0" in run
    assert re.findall(r'"(tests/[^"\s]+::[^"\s]+)"', run) == [
        "tests/unit/test_workflow_progress_producer.py::"
        "test_real_ray_map_progress_has_one_pending_call_and_final_handoff",
        "tests/unit/test_result_buffer.py::"
        "test_real_ray_overflow_stops_admission_and_preserves_actor_error",
        "tests/unit/test_distributed.py::TestDistributedWithRay::"
        "test_failed_fanout_stops_sibling_and_preserves_primary_error",
    ]
    assert 'tail -c 262144 | tee "artifacts/native-shutdown-investigation/actor-control-' in run
    assert "|| true" not in run
    assert "investigate_pytest_shutdown.py" not in run

    stress_job = workflow["jobs"]["real-ray-stress"]
    assert stress_job["if"] == (
        "github.event_name == 'workflow_dispatch' && inputs.probe == 'real-ray-stress'"
    )
    assert stress_job["timeout-minutes"] == "30"
    assert stress_job["strategy"]["matrix"] == {"python-version": ["3.12", "3.13", "3.14"]}
    stress_steps = {step["name"]: step for step in stress_job["steps"] if "name" in step}
    assert stress_steps["Install native debugger"]["run"] == (
        "sudo --non-interactive python3 scripts/install_ci_debugger.py"
    )
    assert (
        "--probe real-ray-stress" in stress_steps["Observe bounded repeated real_ray runs"]["run"]
    )
    assert stress_steps["Retain bounded stress evidence"]["if"] == "always()"


def test_release_never_checks_out_dispatch_input_or_persists_credentials() -> None:
    jobs = _jobs(RELEASE_WORKFLOW)
    checkout_steps = [
        step
        for job in jobs.values()
        for step in job.get("steps", [])
        if isinstance(step, dict) and str(step.get("uses", "")).startswith("actions/checkout@")
    ]

    assert checkout_steps
    for checkout in checkout_steps:
        checkout_with = checkout.get("with", {})
        assert checkout_with.get("persist-credentials") == "false"
        checkout_ref = str(checkout_with.get("ref", ""))
        assert "inputs." not in checkout_ref
        assert "github.event.inputs" not in checkout_ref

    for job_id in ("source-preflight", "build"):
        steps = jobs[job_id]["steps"]
        by_name = {
            str(step["name"]): step for step in steps if isinstance(step, dict) and "name" in step
        }
        manual_checkout = by_name["Check out manual candidate"]
        assert manual_checkout["with"]["ref"] == ("${{ github.event.repository.default_branch }}")
        order = [str(step.get("name", step.get("uses", ""))) for step in steps]
        assert order.index("Confirm checked out manual candidate") < order.index(
            "Verify manual candidate source"
        )


def _gate_job() -> dict[str, Any]:
    return _jobs()["ci-gate"]


def _gate_script() -> str:
    steps = _gate_job().get("steps")
    assert isinstance(steps, list)
    gate_step = next(
        step
        for step in steps
        if isinstance(step, dict) and step.get("name") == "Require every blocking CI job to succeed"
    )
    run = gate_step.get("run")
    assert isinstance(run, str)
    script = run.split("python3 - <<'PY'\n", maxsplit=1)[1].split("\nPY", maxsplit=1)[0]
    return textwrap.dedent(script)


def _execute_gate(monkeypatch: pytest.MonkeyPatch, results: dict[str, str]) -> None:
    payload = {job_id: {"result": result} for job_id, result in results.items()}
    monkeypatch.setenv("BLOCKING_JOB_RESULTS_JSON", json.dumps(payload))
    exec(compile(_gate_script(), "<ci-gate>", "exec"))


def _all_successful_results() -> dict[str, str]:
    return dict.fromkeys(_needs(_gate_job()), "success")


def _contains_key(value: object, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(_contains_key(child, key) for child in value.values())
    if isinstance(value, list):
        return any(_contains_key(child, key) for child in value)
    return False


def test_ci_gate_covers_every_pr_ci_job() -> None:
    jobs = _jobs()
    gate = jobs["ci-gate"]
    blocking = set(jobs) - {"build", "ci-gate"}

    assert gate["name"] == "CI Gate"
    assert gate["if"] == "always()"
    assert gate["steps"][0]["env"]["BLOCKING_JOB_RESULTS_JSON"] == "${{ toJSON(needs) }}"
    assert _needs(gate) == blocking | {"build"}
    assert _needs(jobs["build"]) == blocking


def test_ci_runs_the_broad_matrix_for_every_open_pr_push() -> None:
    workflow = _workflow()
    assert workflow["on"]["pull_request"] == {
        "branches": ["main"],
        "types": ["opened", "synchronize", "reopened"],
    }
    assert "run-name" not in workflow


def test_manual_ci_has_no_obsolete_xdist_retention_controls_or_jobs() -> None:
    workflow = _workflow()
    assert workflow["on"]["workflow_dispatch"] == ""
    assert {
        "pytest-xdist-benchmark-pair",
        "pytest-xdist-benchmark-aggregate",
    }.isdisjoint(_jobs())

    source = CI_WORKFLOW.read_text(encoding="utf-8")
    for obsolete in (
        "xdist_benchmark_mode",
        "xdist_benchmark_sample",
        "xdist_benchmark_order",
        "xdist_benchmark_pair_run_ids",
        "test-cov-phased",
        "test_suite_benchmark.py",
    ):
        assert obsolete not in source


def test_obsolete_xdist_retention_harness_is_absent() -> None:
    makefile = MAKEFILE.read_text(encoding="utf-8")
    assert "test-cov-phased" not in makefile
    assert "_test-cov-phased-body" not in makefile
    assert "TEST_SUITE_PHASED_" not in makefile

    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "artifacts/test-suite-phased-coverage/" not in gitignore
    assert "artifacts/pytest-xdist-" not in gitignore

    for relative in (
        "scripts/ray_residue.py",
        "scripts/test_suite_benchmark.py",
        "tests/unit/test_ray_residue.py",
        "tests/unit/test_test_suite_benchmark.py",
    ):
        assert not (PROJECT_ROOT / relative).exists()


def test_minimum_dependency_lane_pins_local_xdist_dependency() -> None:
    minimum_install = next(
        step
        for step in _jobs()["dependency-compatibility"]["steps"]
        if step.get("name") == "Install minimum supported dependencies"
    )
    assert '"pytest-xdist==3.8.0"' in minimum_install["run"]


def test_minimum_dependency_lane_pins_sample_extra_dependencies() -> None:
    minimum_install = next(
        step
        for step in _jobs()["dependency-compatibility"]["steps"]
        if step.get("name") == "Install minimum supported dependencies"
    )
    install_command = minimum_install["run"]

    assert '-e ".[sample]"' in install_command
    assert install_command.count('"gunicorn==23.0"') == 1
    assert '"django-unfold==' not in install_command


def test_minimum_dependency_lane_pins_runtime_encryption_dependency() -> None:
    """The minimum lane must exercise the declared cryptography compatibility floor."""
    minimum_install = next(
        step
        for step in _jobs()["dependency-compatibility"]["steps"]
        if step.get("name") == "Install minimum supported dependencies"
    )

    assert '"cryptography==42.0.8"' in minimum_install["run"]


def test_dependency_security_floor_and_runtime_audit_are_blocking() -> None:
    minimum_install = next(
        step
        for step in _jobs()["dependency-compatibility"]["steps"]
        if step.get("name") == "Install minimum supported dependencies"
    )
    audit_job = _jobs()["dependency-audit"]
    audit_command = next(
        step["run"]
        for step in audit_job["steps"]
        if step.get("name") == "Audit locked runtime dependencies"
    )

    assert '"pyasn1==0.6.5"' in minimum_install["run"]
    assert '"ray[default]==2.60.1"' in minimum_install["run"]
    assert '"django==6.0.8"' in minimum_install["run"]
    assert '"certifi==2026.10.19"' in minimum_install["run"]
    assert '"multidict==6.9.1"' in minimum_install["run"]
    assert '"opentelemetry-api==1.45.1"' in minimum_install["run"]
    assert '"sqlparse==0.6.0"' in minimum_install["run"]
    assert '"urllib3==2.8.0"' in minimum_install["run"]
    assert '"filelock==4.2.1"' in minimum_install["run"]
    assert '"msgpack==1.2.3"' in minimum_install["run"]
    assert '"virtualenv==21.14.13"' in minimum_install["run"]
    assert '"pip-audit==2.10.1"' in minimum_install["run"]
    assert audit_job["name"] == "Runtime Dependency Audit (ubuntu-latest, Python 3.12)"
    assert audit_job["runs-on"] == "ubuntu-latest"
    assert audit_job["timeout-minutes"] == "10"
    assert "strategy" not in audit_job
    audit_install = next(
        step["run"]
        for step in audit_job["steps"]
        if step.get("name") == "Install locked audit dependencies"
    )
    assert audit_install == "uv sync --locked --only-group dev --no-install-project --python 3.12"
    assert audit_command == (
        "uv run --no-sync --python 3.12 python scripts/audit_runtime_dependencies.py"
    )
    assert "dependency-audit" in _needs(_jobs()["build"])
    assert "dependency-audit" in _needs(_gate_job())


def test_windows_compatibility_is_small_hosted_and_advisory() -> None:
    path = WORKFLOWS / "windows-smoke.yml"
    job = _jobs(path)["windows-smoke"]
    assert job["runs-on"] == "windows-latest"
    assert job["timeout-minutes"] == "10"
    assert "strategy" not in job
    assert _workflow(path)["permissions"] == {"contents": "read"}
    commands = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert "uv sync --frozen --python 3.12" in commands
    assert "from django_ray.backends import RayTaskBackend" in commands
    assert "DJANGO_RAY={'RAY_ADDRESS': 'local'}" in commands
    assert "assert not ray.is_initialized()" in commands
    assert "uv build" in commands
    assert "scripts/audit_runtime_dependencies.py" in commands
    for forbidden in ("ray.init(", "pytest", "make ci", "docker", "kubectl"):
        assert forbidden not in commands
    assert "windows-smoke" not in _needs(_gate_job())
    assert "windows-smoke" not in _needs(_jobs(RELEASE_WORKFLOW)["build"])


@pytest.mark.parametrize(
    ("workflow_name", "job_id"),
    [
        ("ci.yml", "postgresql-coordination"),
        ("polling-benchmark.yml", "benchmark"),
        ("workflow-progress-benchmark.yml", "benchmark"),
    ],
)
def test_postgresql_workflows_pin_patched_django_and_sqlparse(
    workflow_name: str,
    job_id: str,
) -> None:
    install = next(
        step["run"]
        for step in _jobs(WORKFLOWS / workflow_name)[job_id]["steps"]
        if step.get("name") == "Install dependencies with PostgreSQL support"
    )

    assert '"django==6.0.8" "sqlparse==0.6.0"' in install


def test_release_dependency_audit_rechecks_every_supported_environment() -> None:
    audit_job = _jobs(RELEASE_WORKFLOW)["dependency-audit"]
    audit_steps = {
        str(step["name"]): step
        for step in audit_job["steps"]
        if isinstance(step, dict) and "name" in step
    }

    assert audit_job["name"] == (
        "Runtime Dependency Audit (${{ matrix.os }}, Python ${{ matrix.python-version }})"
    )
    assert audit_job["runs-on"] == "${{ matrix.os }}"
    assert audit_job["timeout-minutes"] == "10"
    assert audit_job["strategy"] == {
        "fail-fast": "false",
        "matrix": {
            "include": [
                {"os": "ubuntu-latest", "python-version": "3.12"},
                {"os": "ubuntu-latest", "python-version": "3.13"},
                {"os": "ubuntu-latest", "python-version": "3.14"},
            ]
        },
    }
    assert audit_steps["Check out release candidate"]["with"]["ref"] == "${{ github.sha }}"
    assert audit_steps["Install locked audit dependencies"]["run"] == (
        "uv sync --locked --only-group dev --no-install-project "
        "--python ${{ matrix.python-version }}"
    )
    assert audit_steps["Audit locked runtime dependencies"]["run"] == (
        "uv run --no-sync --python ${{ matrix.python-version }} "
        "python scripts/audit_runtime_dependencies.py"
    )
    assert _needs(audit_job) == {"source-preflight"}
    assert _needs(_jobs(RELEASE_WORKFLOW)["build"]) == {
        "source-preflight",
        "dependency-audit",
    }


def test_release_source_preflight_runs_before_any_dependency_installation() -> None:
    jobs = _jobs(RELEASE_WORKFLOW)
    preflight = jobs["source-preflight"]
    steps = preflight["steps"]
    step_names = [str(step["name"]) for step in steps]
    commands = "\n".join(str(step.get("run", "")) for step in steps)

    assert preflight["name"] == "Verify Release Source"
    assert "Install uv" not in step_names
    assert "Install dependencies" not in step_names
    assert "uv sync" not in commands
    assert "scripts/verify_release_source.py" in commands
    assert step_names.index("Validate manual candidate input") < step_names.index(
        "Check out manual candidate"
    )
    assert step_names.index("Check out manual candidate") < step_names.index(
        "Confirm checked out manual candidate"
    )
    assert step_names.index("Confirm checked out manual candidate") < step_names.index(
        "Refresh release refs"
    )
    assert step_names.index("Refresh release refs") < step_names.index(
        "Verify manual candidate source"
    )
    assert _needs(jobs["dependency-audit"]) == {"source-preflight"}
    assert _needs(jobs["build"]) == {"source-preflight", "dependency-audit"}


def test_supported_python_matrix_keeps_visible_interpreter_boundaries() -> None:
    test_job = _jobs()["test"]
    strategy = test_job["strategy"]
    matrix = strategy["matrix"]
    steps = {
        step["name"]: step
        for step in test_job["steps"]
        if isinstance(step, dict) and isinstance(step.get("name"), str)
    }

    assert test_job["name"] == "Test (Python ${{ matrix.python-version }})"
    assert test_job["timeout-minutes"] == "20"
    assert test_job["env"]["PYTHONFAULTHANDLER"] == "1"
    assert test_job["env"]["RAY_ENABLE_UV_RUN_RUNTIME_ENV"] == "0"
    assert test_job["env"]["COVERAGE_CORE"] == "sysmon"
    assert test_job["env"]["COVERAGE_GLOBAL_MIN"] == "95"
    assert strategy["fail-fast"] == "false"
    assert matrix == {"python-version": ["3.12", "3.13", "3.14"]}
    portable = steps["Run portable tests with pyrn"]
    assert "if" not in portable
    assert portable["uses"] == "dariuszpanas/pyrn@b18675119ce9a938adea679ba98607eea738ba3b"
    assert portable["with"]["command"] == "run"
    assert portable["with"]["workers"] == "4"
    assert portable["with"]["role"] == "verify"
    assert portable["with"]["tier"] == (
        "${{ (matrix.python-version == '3.13' && github.event_name == 'pull_request') "
        "&& 'strict' || 'full' }}"
    )
    assert (
        portable["with"]["tia"]
        == "${{ matrix.python-version == '3.13' && github.event_name == 'pull_request' }}"
    )
    assert portable["with"]["base"] == (
        "${{ (matrix.python-version == '3.13' && github.event_name == 'pull_request') "
        "&& github.event.pull_request.base.sha || '' }}"
    )
    assert portable["with"]["cov-sysmon"] == (
        "${{ matrix.python-version != '3.13' || github.event_name != 'pull_request' }}"
    )
    assert portable["with"]["cov-out"] == (
        "${{ (matrix.python-version != '3.13' || github.event_name != 'pull_request') "
        "&& '.coverage' || '' }}"
    )
    assert portable["with"]["cov-fail-under"] == (
        "${{ (matrix.python-version != '3.13' || github.event_name != 'pull_request') "
        "&& '0' || '' }}"
    )
    assert portable["with"]["fail-on-empty"] == (
        "${{ !(matrix.python-version == '3.13' && github.event_name == 'pull_request') }}"
    )
    assert (
        portable["with"]["markers"]
        == "not live_cluster and not real_ray and not tooling and (not postgresql or sqlite_compatible)"
    )
    real_ray_default = steps["Run real_ray tests"]
    real_ray_native = steps["Run real_ray tests with native diagnostics"]
    assert real_ray_default["if"] == (
        "matrix.python-version == '3.12' || github.event_name == 'pull_request'"
    )
    assert real_ray_native["if"] == (
        "matrix.python-version != '3.12' && github.event_name != 'pull_request'"
    )
    assert real_ray_default["env"]["DJANGO_RAY_SHARED_LOCAL_RAY"] == "1"
    assert real_ray_default["env"]["COLLECT_COVERAGE"] == "${{ matrix.python-version != '3.13' }}"
    assert real_ray_native["env"]["DJANGO_RAY_SHARED_LOCAL_RAY"] == "1"
    assert "observe_pytest_exit.py --" in real_ray_default["run"]
    assert '-m "real_ray and not live_cluster"' in real_ray_default["run"]
    assert "--cov-append" in real_ray_default["run"]
    assert "--cov-fail-under=${COVERAGE_GLOBAL_MIN}" in real_ray_default["run"]
    assert real_ray_default["run"].strip().endswith("-v")
    assert "observe_pytest_exit.py --native-debug --" in real_ray_native["run"]
    assert '-m "real_ray and not live_cluster"' in real_ray_native["run"]
    assert "--cov-append" in real_ray_native["run"]
    assert "--cov-fail-under=${{ env.COVERAGE_GLOBAL_MIN }}" in real_ray_native["run"]
    assert real_ray_native["run"].strip().endswith("-v")
    assert real_ray_default["env"]["RAY_TMPDIR"] == "/tmp/dr-ci-${{ matrix.python-version }}"
    assert real_ray_native["env"]["RAY_TMPDIR"] == "/tmp/dr-ci-${{ matrix.python-version }}"
    failure_diag = steps["Show bounded real_ray failure diagnostics"]
    assert failure_diag["if"] == "failure()"
    assert failure_diag["env"]["RAY_TMPDIR"] == "/tmp/dr-ci-${{ matrix.python-version }}"
    assert "--dump-ray-logs" in failure_diag["run"]
    assert "scripts/bounded_redact.py" in failure_diag["run"]
    debugger = steps["Install native shutdown debugger"]
    smoke = steps["Verify native shutdown diagnostics"]
    assert (
        debugger["if"]
        == smoke["if"]
        == "matrix.python-version != '3.12' && github.event_name != 'pull_request'"
    )
    assert debugger["timeout-minutes"] == "3"
    assert debugger["run"] == "sudo --non-interactive python3 scripts/install_ci_debugger.py"
    assert "continue-on-error" not in debugger
    assert smoke["timeout-minutes"] == "2"
    assert smoke["env"]["DJANGO_RAY_REQUIRE_NATIVE_DEBUGGER"] == "1"
    assert smoke["uses"] == "dariuszpanas/pyrn@b18675119ce9a938adea679ba98607eea738ba3b"
    assert smoke["with"]["command"] == "run"
    assert smoke["with"]["workers"] == "1"
    assert smoke["with"]["tier"] == "full"
    assert smoke["with"]["quiet"] == "true"
    assert smoke["with"]["targets"] == "tests/unit/test_observe_pytest_exit.py"
    names = list(steps)
    assert (
        names.index("Install native shutdown debugger")
        < names.index("Verify native shutdown diagnostics")
        < names.index("Run portable tests with pyrn")
        < names.index("Run real_ray tests with native diagnostics")
    )
    test_commands = "\n".join(
        str(step.get("run", "")) for step in test_job["steps"] if isinstance(step, dict)
    )
    assert "test-cov-phased" not in test_commands
    assert "test-xdist" not in test_commands
    assert "pytest -n" not in test_commands
    assert "--execution xdist" not in test_commands


def test_python315_compatibility_is_blocking_and_uses_an_isolated_installed_wheel() -> None:
    """Partial interpreter evidence must not silently become full Ray support."""
    job = _jobs()["python315-compatibility"]
    assert job["name"] == "Python 3.15 Compatibility (without Ray Core)"
    assert job["if"] == "github.event_name != 'pull_request_target'"
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == "10"
    assert "strategy" not in job
    assert "python315-compatibility" in _needs(_jobs()["build"])
    assert "python315-compatibility" in _needs(_gate_job())

    steps = job["steps"]
    checkout = next(
        step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")
    )
    assert checkout["with"] == {
        "persist-credentials": "false",
        "ref": "${{ github.event.pull_request.head.sha || github.sha }}",
    }
    by_name = {step["name"]: step for step in steps if "name" in step}
    assert by_name["Set up stable Python 3.15"]["run"] == "uv python install 3.15"
    assert by_name["Build distributions on Python 3.15"]["run"] == (
        'uv build --python 3.15 --out-dir "$RUNNER_TEMP/python315-dist"'
    )
    prepare = by_name["Prepare isolated compatibility environment without Ray"]["run"]
    assert 'uv venv --python 3.15 "$RUNNER_TEMP/python315-venv"' in prepare
    assert "scripts/check_python315_compatibility.py \\\n" in prepare
    assert '--write-requirements "$RUNNER_TEMP/python315-requirements.txt"' in prepare
    assert '--requirement "$RUNNER_TEMP/python315-requirements.txt"' in prepare
    assert '--no-deps "$RUNNER_TEMP"/python315-dist/*.whl' in prepare
    verify = by_name["Check Python 3.15 compatibility without Ray"]["run"]
    assert verify == (
        '"$RUNNER_TEMP/python315-venv/bin/python" scripts/check_python315_compatibility.py '
        '--dist-dir "$RUNNER_TEMP/python315-dist"'
    )
    commands = "\n".join(str(step.get("run", "")) for step in steps)
    assert "uv sync" not in commands
    assert "--smoke" not in commands
    assert "--with-editable" not in commands
    assert "--prerelease" not in commands


def test_ray_data_golden_path_runs_real_optional_dependency_endpoints() -> None:
    job = _jobs()["ray-data-golden-path"]
    assert job["name"] == "Ray Data Golden Path"
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == "10"
    assert "strategy" not in job
    assert job["env"]["RAY_DATA_VERSION"] == "2.61.0"

    by_name = {
        step["name"]: step
        for step in job["steps"]
        if isinstance(step, dict) and isinstance(step.get("name"), str)
    }
    py312 = by_name["Run the real Ray Data boundary (Python 3.12)"]
    py314 = by_name["Run the real Ray Data boundary (Python 3.14)"]
    assert "if" not in py312
    assert py314["if"] == "github.event_name != 'pull_request'"
    for version, step in (("3.12", py312), ("3.14", py314)):
        assert f"uv run --isolated --no-project --python {version}" in step["run"]
        assert '--with-editable ".[sample]"' in step["run"]
        assert '--with "ray[data]==${{ env.RAY_DATA_VERSION }}"' in step["run"]
        assert "python scripts/ray_data_golden_path_probe.py" in step["run"]

    lock = tomllib.loads((PROJECT_ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked_ray = Version(
        next(package["version"] for package in lock["package"] if package["name"] == "ray")
    )
    assert Version(job["env"]["RAY_DATA_VERSION"]) <= locked_ray


def test_proven_external_test_jobs_remain_separate_and_visible() -> None:
    jobs = _jobs()
    testproject = jobs["testproject"]
    live_cluster = jobs["live-cluster"]
    postgresql = jobs["postgresql-coordination"]

    assert testproject["name"] == "Testproject & Tooling"
    assert testproject["if"] == "github.event_name != 'pull_request_target'"
    assert testproject["env"]["DJANGO_RAY_REQUIRE_KUSTOMIZE_PROBE_TESTS"] == "1"
    steps = {step.get("name"): step for step in testproject["steps"]}
    assert "Restore pyrn CAS cache" not in steps
    assert "Save pyrn CAS cache" not in steps
    tooling = steps["Run tooling tests with pyrn"]
    assert tooling["uses"] == "dariuszpanas/pyrn@b18675119ce9a938adea679ba98607eea738ba3b"
    assert tooling["with"]["tier"] == (
        "${{ github.event_name == 'pull_request' && 'strict' || 'full' }}"
    )
    assert tooling["with"]["tia"] == "${{ github.event_name == 'pull_request' }}"
    assert tooling["with"]["cache"] == "false"
    assert "cache-dir" not in tooling["with"]
    assert tooling["with"]["fail-on-empty"] == "${{ github.event_name != 'pull_request' }}"
    assert tooling["with"]["extra-args"] == "-p no:locust"
    assert (
        tooling["with"]["markers"]
        == "tooling and not repo_policy and not live_cluster and not real_ray and (not postgresql or sqlite_compatible)"
    )
    repo_policy = steps["Run repo-policy tests without TIA or cache"]
    assert repo_policy["uses"] == "dariuszpanas/pyrn@b18675119ce9a938adea679ba98607eea738ba3b"
    assert repo_policy["with"]["tier"] == "full"
    assert repo_policy["with"]["tia"] == "false"
    assert repo_policy["with"]["cache"] == "false"
    assert (
        repo_policy["with"]["markers"]
        == "repo_policy and not live_cluster and not real_ray and (not postgresql or sqlite_compatible)"
    )
    deps_steps = {step.get("name"): step for step in jobs["dependency-compatibility"]["steps"]}
    assert "git checkout -- uv.lock" in deps_steps["Resolve and install latest dependencies"]["run"]
    assert "pyrn-env-marker" in deps_steps["Fingerprint resolved environment"]["run"]
    env_check = deps_steps["Check dependency environment marker"]
    assert env_check["if"] == "github.event_name == 'pull_request'"
    assert env_check["uses"] == "actions/cache/restore@55cc8345863c7cc4c66a329aec7e433d2d1c52a9"
    assert env_check["with"]["path"] == "${{ runner.temp }}/pyrn-env-marker"
    assert env_check["with"]["lookup-only"] == "true"
    deps_run = deps_steps["Run tests"]
    assert deps_run["uses"] == "dariuszpanas/pyrn@b18675119ce9a938adea679ba98607eea738ba3b"
    assert deps_run["with"]["cache"] == "false"
    assert "cache-dir" not in deps_run["with"]
    assert deps_run["with"]["fail-on-empty"] == (
        "${{ !(github.event_name == 'pull_request' "
        "&& steps.restore-env-marker.outputs.cache-matched-key != '') }}"
    )
    assert deps_run["with"]["extra-args"] == "-p no:locust"
    assert deps_run["with"]["tia"] == (
        "${{ github.event_name == 'pull_request' "
        "&& steps.restore-env-marker.outputs.cache-matched-key != '' }}"
    )
    env_save = deps_steps["Save dependency environment marker"]
    assert env_save["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    assert env_save["uses"] == "actions/cache/save@55cc8345863c7cc4c66a329aec7e433d2d1c52a9"
    assert env_save["with"]["path"] == "${{ runner.temp }}/pyrn-env-marker"
    assert steps["Validate sample project"] == {
        "name": "Validate sample project",
        "run": "uv run make test-testproject",
    }
    assert steps["Install sample extra dependencies"] == {
        "name": "Install sample extra dependencies",
        "run": "uv sync --frozen --extra sample",
    }
    assert steps["Verify bounded single-worker recycle mechanism"] == {
        "name": "Verify bounded single-worker recycle mechanism",
        "timeout-minutes": "2",
        "env": {"REQUIRE_HTTP_RECYCLE_PROOF": "1"},
        "uses": "dariuszpanas/pyrn@b18675119ce9a938adea679ba98607eea738ba3b",
        "with": {
            "command": "run",
            "repo": ".",
            "python": ".venv/bin/python",
            "workers": "1",
            "role": "verify",
            "tier": "full",
            "quiet": "true",
            "no-capture": "true",
            "metrics-kv": "false",
            "targets": "tests/unit/test_http_recycle_probe.py",
        },
    }
    assert live_cluster["name"] == "Live Cluster Fault Tests"
    assert "concurrency" not in live_cluster
    assert postgresql["name"] == "PostgreSQL Coordination & Polling"
    pg_steps = {step.get("name"): step for step in postgresql["steps"]}
    pg_run_step = pg_steps["Run PostgreSQL coordination and polling tests"]
    assert pg_run_step["env"] == {"COVERAGE_CORE": "sysmon"}
    assert pg_run_step["uses"] == "dariuszpanas/pyrn@b18675119ce9a938adea679ba98607eea738ba3b"
    assert pg_run_step["with"]["command"] == "run"
    assert pg_run_step["with"]["workers"] == "1"
    assert pg_run_step["with"]["tier"] == "full"
    assert pg_run_step["with"]["markers"] == "postgresql"
    assert pg_run_step["with"]["targets"] == "tests"
    assert pg_run_step["with"]["cov-sysmon"] == "true"
    assert pg_run_step["with"]["cov-source"] == "src"
    assert pg_run_step["with"]["cov-config"] == "pyproject.toml"
    assert pg_run_step["with"]["cov-report"].splitlines() == [
        "xml:coverage-postgres.xml",
        "term",
    ]
    assert pg_run_step["with"]["cov-fail-under"] == "0"
    assert pg_run_step["with"]["fail-on-empty"] == "true"
    pg_upload_step = pg_steps["Upload PostgreSQL coverage evidence"]
    assert pg_upload_step["if"] == "always()"
    assert pg_upload_step["with"]["path"] == "coverage-postgres.xml"
    postgres_target = re.search(
        r"(?m)^test-postgres:\n(?P<recipe>(?:\t.*\n)+)",
        MAKEFILE.read_text(encoding="utf-8"),
    )
    assert postgres_target is not None
    postgres_recipe = postgres_target.group("recipe")
    assert "$(PYRN) run --repo . -w 1 --role verify --tier full" in postgres_recipe
    assert "--fail-on-empty tests -m postgresql -vv --durations=20" in postgres_recipe
    taxonomy = json.loads(TEST_SUITE_TAXONOMY.read_text(encoding="utf-8"))
    postgresql_lane = next(
        lane for lane in taxonomy["ci_lanes"] if lane["id"] == "postgresql-evidence"
    )

    assert postgresql_lane["selection"] == {
        "paths": ["tests"],
        "include_markers": ["postgresql"],
    }
    for required_pg_module in (
        "tests/integration/test_input_payload_migration.py",
        "tests/integration/test_lease_policy_postgresql.py",
        "tests/integration/test_phase3_fault_matrix.py",
        "tests/integration/test_ray_routing_migration.py",
        "tests/integration/test_runtime_env_maintenance_postgresql.py",
        "tests/integration/test_execution_protocol_schema_migration.py",
        "tests/integration/test_protocol_coordination.py",
        "tests/integration/test_ray_target_route_migration.py",
        "tests/integration/test_ray_target_routing_coordination.py",
        "tests/integration/test_ray_worker_target_capabilities.py",
        "tests/integration/test_ray_worker_target_capability_migration.py",
        "tests/integration/test_workflow_plan_migration.py",
        "tests/integration/test_workflow_progress_detail_storage_migration.py",
        "tests/integration/test_workflow_progress_migration.py",
        "tests/integration/test_workflow_progress_summary_migration.py",
        "tests/integration/test_workflow_reporting_diagnostics_migration.py",
        "tests/integration/test_workflow_run_allocation_migration.py",
        "tests/integration/test_trigger_retention.py",
    ):
        assert "pytest.mark.postgresql" in (PROJECT_ROOT / required_pg_module).read_text(
            encoding="utf-8"
        )

    schema_migrations = next(
        domain
        for domain in taxonomy["domains"]
        if domain["id"] == "schema-migrations-and-bootstrap"
    )
    assert (
        "tests/integration/test_execution_protocol_schema_migration.py"
        in schema_migrations["selection"]["paths"]
    )
    assert (
        "tests/integration/test_workflow_run_allocation_migration.py"
        in schema_migrations["selection"]["paths"]
    )
    assert (
        "tests/integration/test_ray_target_route_migration.py"
        in schema_migrations["selection"]["paths"]
    )
    assert (
        "tests/integration/test_ray_worker_target_capability_migration.py"
        in schema_migrations["selection"]["paths"]
    )
    coordination = next(
        domain
        for domain in taxonomy["domains"]
        if domain["id"] == "coordination-polling-and-recovery"
    )
    assert "tests/integration/test_protocol_coordination.py" in coordination["selection"]["paths"]
    assert (
        "tests/integration/test_ray_target_routing_coordination.py"
        in coordination["selection"]["paths"]
    )
    assert (
        "tests/integration/test_ray_worker_target_capabilities.py"
        in coordination["selection"]["paths"]
    )
    repository_policy = next(
        domain for domain in taxonomy["domains"] if domain["id"] == "repository-policy-and-release"
    )
    assert "tests/unit/test_verify_wheel.py" in repository_policy["selection"]["paths"]


def test_testproject_inventory_matches_the_executed_make_selection() -> None:
    target = re.search(
        r"(?m)^test-testproject:\n(?P<recipe>(?:\t.*\n)+)",
        MAKEFILE.read_text(encoding="utf-8"),
    )
    assert target is not None
    paths = re.findall(r"tests/[^\s\\]+\.py", target.group("recipe"))
    assert len(paths) == len(set(paths))
    taxonomy = json.loads(TEST_SUITE_TAXONOMY.read_text(encoding="utf-8"))
    lane = next(lane for lane in taxonomy["ci_lanes"] if lane["id"] == "testproject-contract")

    assert lane["selection"] == {"paths": paths, "exclude_markers": ["postgresql"]}
    assert re.findall(r'-m "([^"]+)"', target.group("recipe")) == ["not postgresql"]
    assert "tests/unit/test_ray_data_golden_path.py" in paths
    assert lane["skip_policy"]["mode"] == "forbid"


def test_live_cluster_scenarios_are_process_isolated_bounded_and_visible() -> None:
    live_cluster = _jobs()["live-cluster"]
    assert live_cluster["env"]["PYTHONUNBUFFERED"] == "1"
    assert live_cluster["env"]["RAY_ENABLE_UV_RUN_RUNTIME_ENV"] == "0"
    indexed_steps = {
        step.get("name"): (index, step)
        for index, step in enumerate(live_cluster["steps"])
        if isinstance(step, dict)
    }
    python_pin_index, python_pin_step = indexed_steps["Pin exact cluster Python"]
    python_setup_index, python_setup_step = indexed_steps["Set up Python"]
    install_index = indexed_steps["Install dependencies"][0]
    readiness_index, readiness_step = indexed_steps["Verify Ray Client readiness"]
    pyrn_setup_index, pyrn_setup_step = indexed_steps["Set up pyrn"]
    scenario_index, step = indexed_steps["Run isolated live cluster fault scenarios"]
    assert (
        python_pin_index
        < python_setup_index
        < install_index
        < readiness_index
        < pyrn_setup_index
        < scenario_index
    )
    assert pyrn_setup_step["uses"] == "dariuszpanas/pyrn@b18675119ce9a938adea679ba98607eea738ba3b"
    assert pyrn_setup_step["with"] == {
        "command": "doctor",
        "repo": ".",
        "python": ".venv/bin/python",
        "role": "verify",
    }

    python_pin = python_pin_step["run"]
    assert "docker exec ray-head python" in python_pin
    assert "docker exec ray-worker python" in python_pin
    assert "^3\\.12\\.[0-9]+$" in python_pin
    assert '"$head_python" != "$worker_python"' in python_pin
    assert "DJANGO_RAY_LIVE_PYTHON=$head_python" in python_pin
    assert '>> "$GITHUB_ENV"' in python_pin
    assert python_setup_step["run"] == 'uv python install "$DJANGO_RAY_LIVE_PYTHON"'
    install_dependencies = indexed_steps["Install dependencies"][1]["run"]
    assert 'uv sync --frozen --python "$DJANGO_RAY_LIVE_PYTHON"' in install_dependencies
    assert ".venv/bin/python -c" in install_dependencies
    assert '"$client_python" != "$DJANGO_RAY_LIVE_PYTHON"' in install_dependencies

    readiness = readiness_step["run"]
    assert readiness_step["timeout-minutes"] == "3"
    assert "for attempt in 1 2; do" in readiness
    assert readiness.count('.venv/bin/python - "$attempt"') == 1
    assert "timeout --signal=TERM --kill-after=5s 70s" in readiness
    assert "RAY_CLIENT_INITIAL_CONNECTION_TIMEOUT_S=3" in readiness
    assert "RAY_CLIENT_MAX_CONNECTION_TIMEOUT_S=3" in readiness
    assert "faulthandler.dump_traceback_later(45)" in readiness
    assert 'address=os.environ["DJANGO_RAY_LIVE_RAY_ADDRESS"]' in readiness
    assert 'os.environ["DJANGO_RAY_LIVE_MIN_NODES"]' in readiness
    assert 'node.get("Alive")' in readiness
    assert "@ray.remote" in readiness
    assert "ray.get(readiness_probe.remote(), timeout=10)" in readiness
    assert "ray.shutdown()" in readiness
    assert "RAY_CLIENT_READINESS_START attempt=$attempt/2" in readiness
    assert "RAY_CLIENT_READINESS_CONNECTED" in readiness
    assert "RAY_CLIENT_READINESS_PASS attempt=$attempt/2" in readiness
    assert "::warning title=Ray Client readiness retry::" in readiness
    assert "::error title=Ray Client readiness exhausted::" in readiness
    assert '"$readiness_ready" -eq 1' in readiness
    assert '"$readiness_ready" -ne 1' in readiness
    assert readiness.count("sleep 2") == 1
    assert readiness.count("sleep ") == 1
    assert "&" not in readiness
    assert "pytest" not in readiness
    assert "uv run" not in readiness
    assert readiness_step.get("continue-on-error") is None

    command = step["run"]
    scenarios = (
        "tests/integration/test_live_failure_injection.py::"
        "TestLiveFailureInjection::"
        "test_target_attestation_probes_every_package_free_ray_client_node",
        "tests/integration/test_live_failure_injection.py::"
        "TestLiveFailureInjection::"
        "test_ray_core_runner_submits_project_code_to_generic_cluster",
        "tests/integration/test_live_failure_injection.py::"
        "TestLiveFailureInjection::"
        "test_disconnect_retries_pending_ray_core_task",
        "tests/integration/test_live_failure_injection.py::"
        "TestLiveFailureInjection::"
        "test_cancellation_finalizes_live_pending_task",
    )

    assert command.count("pyrn run --repo . --python .venv/bin/python") == 1
    assert 'for scenario in "${live_cluster_scenarios[@]}"; do' in command
    scenario_block = re.search(
        r"^live_cluster_scenarios=\(\n(?P<body>.*?)^\)\n",
        command,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert scenario_block is not None
    scenario_lines = tuple(
        line.strip() for line in scenario_block.group("body").splitlines() if line.strip()
    )
    assert all(re.fullmatch(r'"[^"]+"', line) for line in scenario_lines)
    declared_scenarios = tuple(line[1:-1] for line in scenario_lines)
    assert declared_scenarios == scenarios
    assert "timeout --signal=TERM --kill-after=15s 165s" in command
    assert "-w 1 --role verify --tier full --test-timeout 180" in command
    assert "--fail-on-empty" in command
    assert '"$scenario" -m live_cluster -vv -s' in command
    assert "-o faulthandler_timeout=90 -- --setup-show" in command
    assert "LIVE_CLUSTER_SCENARIO_START node_id=$scenario" in command
    assert "LIVE_CLUSTER_SCENARIO_PASS node_id=$scenario" in command
    assert "::error title=Live cluster scenario timed out::" in command
    assert "180-second hard ceiling; elapsed ${elapsed_seconds}s" in command
    assert '"$status" -eq 137 && "$elapsed_seconds" -ge 180' in command
    assert "reached the 180-second forced-kill ceiling" in command
    assert "::error title=Live cluster scenario was killed early::" in command
    assert "received SIGKILL before the timeout ceiling" in command
    assert "::error title=Live cluster scenario failed::" in command
    assert "uv run" not in command
    assert re.search(r"(?<!\S)-n(?:=?(?:auto|logical|\d+))?(?:\s|$)", command) is None
    assert re.search(r"(?<!\S)--numprocesses(?:[=\s]|$)", command) is None
    assert re.search(r"(?<!\S)--dist(?:[=\s]|$)", command) is None
    assert "strategy" not in live_cluster

    diagnostics_index, diagnostics_step = indexed_steps["Show bounded Ray Client diagnostics"]
    logs_index, logs_step = indexed_steps["Show Ray container logs"]
    cleanup_index, cleanup_step = indexed_steps["Remove Ray containers"]
    assert scenario_index < diagnostics_index < logs_index < cleanup_index
    assert diagnostics_step["if"] == "always()"
    diagnostics = diagnostics_step["run"]
    assert "/tmp/ray/session_latest/logs/ray_client_server*.err*" in diagnostics
    assert '[[ -s "$path" ]] || continue' in diagnostics
    assert 'tail -n 400 "$path"' in diagnostics
    assert "scripts/bounded_redact.py" in diagnostics
    assert "--max-chars 65536" in diagnostics
    secret_env_names = (
        "DJANGO_API_TOKEN",
        "DJANGO_SECRET_KEY",
        "DATABASE_URL",
        "DATABASE_PASSWORD",
        "POSTGRES_PASSWORD",
        "GITHUB_TOKEN",
        "RAY_AUTH_TOKEN",
        "RAY_JOB_HEADERS",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    )
    assert diagnostics.count("--secret-env") == len(secret_env_names)
    for secret_env_name in secret_env_names:
        assert f"--secret-env {secret_env_name}" in diagnostics
    start_cluster = indexed_steps["Start a two-node Ray cluster"][1]["run"]
    assert 'echo "::add-mask::$RAY_AUTH_TOKEN"' in start_cluster
    assert re.search(r"(?<!\S)-e(?:[=\s]|$)", start_cluster) is None
    assert re.search(r"(?<!\S)--env=", start_cluster) is None
    passed_env_vars = re.findall(r"(?<!\S)--env\s+([A-Z0-9_]+)(?=\s|$)", start_cluster)
    assert passed_env_vars == [
        "RAY_AUTH_MODE",
        "RAY_AUTH_TOKEN",
        "RAY_AUTH_MODE",
        "RAY_AUTH_TOKEN",
    ]
    assert len(re.findall(r"(?<!\S)--env(?:\s|$)", start_cluster)) == len(passed_env_vars)
    assert "--env-file" not in start_cluster
    assert logs_step["if"] == "always()"
    assert "docker logs ray-head || true" in logs_step["run"]
    assert "docker logs ray-worker || true" in logs_step["run"]
    assert cleanup_step["if"] == "always()"
    assert "docker rm --force ray-worker ray-head || true" in cleanup_step["run"]
    assert "docker network rm django-ray-live-cluster || true" in cleanup_step["run"]


def test_package_job_smokes_the_installed_wheel_without_a_new_matrix() -> None:
    package_job = _jobs()["build"]
    steps = {
        step["name"]: step
        for step in package_job["steps"]
        if isinstance(step, dict) and isinstance(step.get("name"), str)
    }

    assert "strategy" not in package_job
    smoke = steps["Verify distribution metadata, installed wheel, and migrations"]["run"]
    assert "--isolated --no-project --python 3.12" in smoke
    assert '--with "$wheel"' in smoke
    assert "scripts/verify_wheel.py" in smoke
    assert "--dist-dir dist" in smoke
    assert '"$(uv version --short)"' in smoke


def test_release_matrix_verifies_wheel_and_sdist_metadata() -> None:
    release_job = _jobs(RELEASE_WORKFLOW)["test"]
    steps = {
        step["name"]: step
        for step in release_job["steps"]
        if isinstance(step, dict) and isinstance(step.get("name"), str)
    }

    verify_step = steps["Verify distribution metadata and installed wheel"]
    smoke = verify_step["run"]
    assert verify_step["env"] == {"RELEASE_VERSION": "${{ needs.build.outputs.version }}"}
    assert "scripts/verify_wheel.py" in smoke
    assert "--dist-dir dist" in smoke
    assert '--version "$RELEASE_VERSION"' in smoke
    assert "${{" not in smoke


def test_pr_concurrency_isolates_commit_message_head_revisions() -> None:
    ci = _workflow()
    commit_messages = _workflow(WORKFLOWS / "commit-messages.yml")

    assert ci["concurrency"] == {
        "group": "ci-${{ github.event.pull_request.number || github.run_id }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    assert commit_messages["concurrency"] == {
        "group": (
            "commit-messages-${{ github.event.pull_request.number }}-"
            "${{ github.event.pull_request.head.sha }}"
        ),
        "cancel-in-progress": "true",
    }


def test_retired_review_merge_gate_assets_are_absent() -> None:
    retired = {
        WORKFLOWS / "codex-review-v1.yml",
        WORKFLOWS / "codex-review.yml",
        WORKFLOWS / "maintainer-approval-event.yml",
        WORKFLOWS / "maintainer-approval.yml",
        WORKFLOWS / "review-policy-event.yml",
        WORKFLOWS / "review-policy.yml",
        PROJECT_ROOT / "scripts" / "check_pr_review_policy.py",
        PROJECT_ROOT / "scripts" / "publish_maintainer_approval.py",
    }

    assert all(not path.exists() for path in retired)


def test_public_workflows_do_not_invoke_native_compiled_graph() -> None:
    assert not (WORKFLOWS / "compiled-graph-canary.yml").exists()
    forbidden = {
        "django_ray.runtime.compiled_graph_probe",
        "scripts/compiled_session_topology_probe.py",
        "--candidate-native",
        "--unsafe-native",
        "DJANGO_RAY_ALLOW_UNSAFE_COMPILED_GRAPH_PROBE",
        "DJANGO_RAY_RUN_COMPILED_SESSION_TOPOLOGY_PROBE",
    }

    for path in _workflow_paths():
        workflow = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in workflow, (path.name, token)


def test_required_check_names_are_globally_unique() -> None:
    for (workflow_name, job_id), check_name in REQUIRED_CHECK_JOBS.items():
        required_job = _jobs(WORKFLOWS / workflow_name)[job_id]
        assert required_job.get("name") == check_name

    check_names = [
        job.get("name")
        for path in _workflow_paths()
        for job in _jobs(path).values()
        if isinstance(job.get("name"), str)
    ]

    for required_name in set(REQUIRED_CHECK_JOBS.values()):
        assert check_names.count(required_name) == 1
    assert _jobs(CI_WORKFLOW)["ci-gate"]["name"] == "CI Gate"


def test_blocking_ci_jobs_cannot_tolerate_job_or_step_failures() -> None:
    blocking_jobs = {(CI_WORKFLOW.name, job_id): job for job_id, job in _jobs().items()}
    for workflow_job in REQUIRED_CHECK_JOBS:
        workflow_name, job_id = workflow_job
        blocking_jobs[workflow_job] = _jobs(WORKFLOWS / workflow_name)[job_id]

    for workflow_job, job in blocking_jobs.items():
        assert not _contains_key(job, "continue-on-error"), workflow_job


def test_pull_request_jobs_are_gated_required_or_explicitly_nonblocking() -> None:
    gate_needs = _needs(_gate_job())
    observed_nonblocking: set[tuple[str, str]] = set()

    for path in _workflow_paths():
        if not _events(path) & {"pull_request", "pull_request_target"}:
            continue
        for job_id, job in _jobs(path).items():
            key = (path.name, job_id)
            if key in REQUIRED_CHECK_JOBS:
                assert job.get("name") == REQUIRED_CHECK_JOBS[key]
                continue
            gated = (path == CI_WORKFLOW and job_id in gate_needs) or (
                path.name == "qualification-gate.yml"
                and job_id in _needs(_jobs(path)["qualification-gate"])
            )
            nonblocking = key in EXPLICIT_NONBLOCKING_PR_JOBS
            assert sum((gated, nonblocking)) == 1, key
            if nonblocking:
                observed_nonblocking.add(key)

    assert observed_nonblocking == set(EXPLICIT_NONBLOCKING_PR_JOBS)


def test_ci_gate_accepts_only_complete_success(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    results = _all_successful_results()

    _execute_gate(monkeypatch, results)

    output = capsys.readouterr().out
    assert set(output.splitlines()) == {f"{job_id}: success" for job_id in results}


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", "timed_out"])
@pytest.mark.parametrize("job_id", ["lint", "python315-compatibility"])
def test_ci_gate_rejects_every_non_success_result(
    monkeypatch: pytest.MonkeyPatch,
    result: str,
    job_id: str,
) -> None:
    results = _all_successful_results()
    results[job_id] = result

    with pytest.raises(SystemExit, match=rf"CI Gate blocked: {job_id}={result}"):
        _execute_gate(monkeypatch, results)


def test_ci_gate_fails_closed_without_dependency_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit, match="CI Gate blocked: no blocking job results"):
        _execute_gate(monkeypatch, {})


def test_ci_gate_rejects_partial_or_unexpected_result_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    partial = _all_successful_results()
    partial.pop("build")
    with pytest.raises(SystemExit, match="missing=build; unexpected=-"):
        _execute_gate(monkeypatch, partial)

    unexpected = _all_successful_results() | {"unreviewed-job": "success"}
    with pytest.raises(SystemExit, match="missing=-; unexpected=unreviewed-job"):
        _execute_gate(monkeypatch, unexpected)


def test_required_and_nonblocking_workflows_are_documented() -> None:
    documents = [
        CONTRIBUTING.read_text(encoding="utf-8"),
        CONTRIBUTING_DOCS.read_text(encoding="utf-8"),
    ]
    combined = "".join(documents)

    for documentation in documents:
        for check_name in REQUIRED_CHECK_NAMES:
            assert f"`{check_name}`" in documentation
        for retired_gate in (
            "`Maintainer Approval`",
            "`Review Policy Event`",
            "native required review-conversation resolution",
        ):
            assert retired_gate not in documentation

    assert "guarded local KubeRay" in combined
    assert "benchmark workflows" in combined
    for reason in EXPLICIT_NONBLOCKING_PR_JOBS.values():
        assert reason.strip()
        assert all(reason in " ".join(documentation.split()) for documentation in documents)


def test_yaga_required_reads_trusted_policy_without_pr_checkout() -> None:
    path = WORKFLOWS / "commit-messages.yml"
    workflow = _workflow(path)
    assert set(workflow["on"]) == {"pull_request_target"}
    assert workflow["permissions"] == {"contents": "read"}
    assert "github.event.pull_request.head.sha" in workflow["concurrency"]["group"]
    steps = _jobs(path)["conventional-commits"]["steps"]
    checkout = steps[0]
    assert "ref" not in checkout["with"]
    assert checkout["with"]["persist-credentials"] == "false"
    fetch = steps[1]
    assert "refs/pull/${PR_NUMBER}/head:${pr_ref}" in fetch["run"]
    assert 'test "$(git rev-parse "$pr_ref")" = "$PR_HEAD_SHA"' in fetch["run"]
    yaga_action = "dariuszpanas/yaga@213c7dcc9a81cc6e5a702f2a0614ad81be661687"
    assert steps[3]["with"] == {"trusted-config": ".yaga.toml"}
    assert steps[3]["uses"] == yaga_action
    assert steps[4]["uses"] == yaga_action
    assert steps[4]["with"] == {
        "check": "pr-description",
        "policy": ".yaga/description-policy.toml",
    }
    assert "dependabot[bot]" in steps[4]["if"]


def test_yaga_pr_review_verdict_uses_pinned_action_without_pr_checkout() -> None:
    yaga_action = "dariuszpanas/yaga@213c7dcc9a81cc6e5a702f2a0614ad81be661687"
    review_policy = tomllib.loads(
        (PROJECT_ROOT / ".yaga" / "agent-review-policy.toml").read_text(encoding="utf-8")
    )["agent-review"]
    assert review_policy == {
        "version": 1,
        "required-version": ">=0.7.2",
        "required": ["codex"],
    }
    description_policy = tomllib.loads(
        (PROJECT_ROOT / ".yaga" / "description-policy.toml").read_text(encoding="utf-8")
    )
    assert description_policy["description-policy-version"] == 1
    assert description_policy["required-version"] == ">=0.7.2"

    verdict = _workflow(WORKFLOWS / "pr-review.yml")
    assert set(verdict["on"]) == {"pull_request_target", "workflow_run"}
    assert verdict["permissions"] == {"contents": "read"}
    jobs = verdict["jobs"]
    assert jobs["resolve"]["permissions"] == {}
    publish = jobs["publish-review"]
    assert publish["permissions"] == {
        "contents": "read",
        "pull-requests": "write",
        "issues": "write",
        "checks": "read",
    }
    checkout, admission, triage, evaluate = publish["steps"]
    assert "ref" not in checkout["with"]
    assert checkout["with"]["persist-credentials"] == "false"
    assert admission["id"] == "admission"
    assert "if" not in admission
    assert admission["run"] == "python3 -I -S scripts/check_pr_review_admission.py"
    assert admission["env"] == {
        "GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
        "PR_NUMBER": "${{ needs.resolve.outputs.pull_request_number }}",
    }
    assert triage["uses"] == yaga_action
    assert "if" not in triage
    assert "continue-on-error" not in triage
    assert triage["with"] == {
        "check": "pr-triage",
        "policy": ".github/pr-triage-policy.toml",
        "pr": "${{ needs.resolve.outputs.pull_request_number }}",
        "repo": "${{ github.repository }}",
        "publish-comment": "true",
        "github-token": "${{ secrets.GITHUB_TOKEN }}",
    }
    assert evaluate["if"] == "steps.admission.outputs.allowed == 'true'"
    assert evaluate["uses"] == yaga_action
    assert evaluate["with"]["check"] == "pr-review"
    assert evaluate["with"]["policy"] == ".yaga/agent-review-policy.toml"
    assert evaluate["with"]["triage-policy"] == ".github/pr-triage-policy.toml"
    assert evaluate["with"]["submit-review"] == "both"

    wake = _workflow(WORKFLOWS / "pr-review-wake.yml")
    assert set(wake["on"]) == {"issue_comment", "pull_request_review", "workflow_dispatch"}
    assert wake["permissions"] == {}
    assert wake["jobs"]["wake"]["permissions"] == {}


def test_triage_policy_binds_owner_repository_and_refreshes_review_decisions() -> None:
    policy = tomllib.loads(
        (PROJECT_ROOT / ".github" / "pr-triage-policy.toml").read_text(encoding="utf-8")
    )
    assert policy == {
        "triage-policy-version": 1,
        "host": "github.com",
        "repository-id": 790856348,
        "maintainer-user-ids": [15094983],
        "comment-author-id": 41898282,
        "duplicate-candidates": 5,
    }
    verdict = _workflow(WORKFLOWS / "pr-review.yml")
    assert "edited" in verdict["on"]["pull_request_target"]["types"]
    resolver = verdict["jobs"]["resolve"]["steps"][0]["run"]
    assert '"pull_request_review"' in resolver
    wake = _workflow(WORKFLOWS / "pr-review-wake.yml")
    assert wake["on"]["pull_request_review"]["types"] == ["submitted", "edited", "dismissed"]
    condition = wake["jobs"]["wake"]["if"]
    assert "github.event.review.user.login != 'github-actions[bot]'" in condition
    assert "github.event.review.user.type == 'User'" in condition
    assert "actions/checkout" not in json.dumps(wake)


def test_yaga_required_explicitly_skips_trusted_dependabot_policy() -> None:
    config = tomllib.loads((PROJECT_ROOT / ".yaga.toml").read_text(encoding="utf-8"))
    assert config["commit"]["dependabot-pull-requests"] == "skip"


def test_yaga_required_requires_pinned_spelling_without_author_allowlist() -> None:
    config = tomllib.loads((PROJECT_ROOT / ".yaga.toml").read_text(encoding="utf-8"))
    assert config["commit"]["typos"] == "check"
    assert not config["commit"].get("skip-pull-request-authors")
    steps = _jobs(WORKFLOWS / "commit-messages.yml")["conventional-commits"]["steps"]
    install = steps[2]["run"]
    assert 'mktemp -d "$RUNNER_TEMP/typos.XXXXXX"' in install
    assert "v1.50.2/typos-v1.50.2-x86_64-unknown-linux-musl.tar.gz" in install
    assert "abcb3e257c7c2abeff4d903f7fe68071357637605bdb283ce2251f44bc70dc09" in install
    assert "sha256sum --check" in install


def test_native_upgrade_runs_bounded_recipes_after_exact_source_checkpoint() -> None:
    document = _workflow(WORKFLOWS / "upgrade-native-qualification.yml")
    assert document["permissions"] == {"contents": "read", "checks": "read", "actions": "read"}
    assert set(document["on"]) == {"workflow_call", "workflow_dispatch"}
    assert set(document["jobs"]) == {"ci-checkpoint", "native", "upgrade-native-gate"}

    checkpoint_job = document["jobs"]["ci-checkpoint"]
    assert checkpoint_job["runs-on"] == "ubuntu-latest"
    assert int(checkpoint_job["timeout-minutes"]) >= 40
    checkpoint_checkout = checkpoint_job["steps"][0]["with"]
    assert checkpoint_checkout["ref"] == checkpoint_job["env"]["SOURCE_SHA"]
    assert checkpoint_checkout["persist-credentials"] == "false"
    assert checkpoint_job["steps"][1]["run"] == "python scripts/wait_for_ci_checkpoint.py"

    job = document["jobs"]["native"]
    assert int(job["timeout-minutes"]) >= 40
    assert job["strategy"]["max-parallel"] == "4"
    assert job["strategy"]["fail-fast"] == "false"
    assert job["strategy"]["matrix"]["include"] == [
        {"recipe": "native", "service": "native"},
        {"recipe": "jobs", "service": "jobs"},
        {"recipe": "jobs-crash", "service": "jobs"},
        {"recipe": "core-loss", "service": "native"},
    ]
    assert job["env"]["DJANGO_RAY_UPGRADE_BASELINE"] == "0.8.0"
    steps = job["steps"]
    checkout = steps[0]["with"]
    assert checkout["ref"] == job["env"]["SOURCE_SHA"]
    assert checkout["persist-credentials"] == "false"
    commands = "\n".join(step.get("run", "") for step in steps)
    assert "docker compose build" in commands
    assert "1200s" in commands
    cleanup = next(step for step in steps if step.get("name") == "Remove owned test resources")
    assert cleanup["if"] == "always()"
    assert "docker compose down --timeout 20 --remove-orphans" in cleanup["run"]
    assert (
        "docker ps -aq --filter label=com.docker.compose.project=upgrade-native-qualification"
        in cleanup["run"]
    )
    upload = steps[-1]
    assert upload["if"] == "always() && steps.native_rehearsal.outcome != 'skipped'"
    assert upload["with"]["name"] == "upgrade-native-qualification-${{ matrix.recipe }}"

    gate = document["jobs"]["upgrade-native-gate"]
    assert gate["if"] == "always()"
    assert _needs(gate) == {"ci-checkpoint", "native"}
    gate_step = gate["steps"][0]
    assert gate_step["env"] == {
        "CI_CHECKPOINT_RESULT": "${{ needs.ci-checkpoint.result }}",
        "NATIVE_RESULT": "${{ needs.native.result }}",
    }
    assert 'CI_CHECKPOINT_RESULT" != "success"' in gate_step["run"]
    assert 'NATIVE_RESULT" != "success"' in gate_step["run"]


def test_data_upgrade_covers_current_and_historical_reviewed_baselines() -> None:
    from qualification.upgrade.contract import BASELINES

    job = _jobs(WORKFLOWS / "upgrade-qualification.yml")["data"]
    assert job["strategy"]["matrix"]["baseline"] == list(BASELINES)
    assert job["env"]["DJANGO_RAY_UPGRADE_BASELINE"] == "${{ matrix.baseline }}"
    assert job["steps"][-1]["with"]["name"] == "upgrade-data-qualification-${{ matrix.baseline }}"


def test_workflows_pin_explicit_setup_uv_and_align_makefile_pyrn_version() -> None:
    setup_uv_versions: set[str] = set()
    for path in _workflow_paths():
        for job in _jobs(path).values():
            for step in job.get("steps", []):
                if not isinstance(step, dict):
                    continue
                if not str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
                    continue
                version = str(step.get("with", {}).get("version", ""))
                assert re.fullmatch(r"\d+\.\d+\.\d+", version), (path.name, version)
                setup_uv_versions.add(version)
    assert len(setup_uv_versions) == 1, sorted(setup_uv_versions)

    ci_pyrn_versions = set(
        re.findall(
            r"dariuszpanas/pyrn@[0-9a-f]{40}\s+#\s+v(\d+\.\d+\.\d+)",
            CI_WORKFLOW.read_text(encoding="utf-8"),
        )
    )
    makefile_pyrn_match = re.search(
        r"PYRN\s*\?=\s*uvx\s+--isolated\s+pyrn==(\d+\.\d+\.\d+)",
        MAKEFILE.read_text(encoding="utf-8"),
    )
    assert makefile_pyrn_match is not None
    assert ci_pyrn_versions == {makefile_pyrn_match.group(1)}
    prefix = f"pyrn-env-{makefile_pyrn_match.group(1)}-"
    jobs = _jobs()
    dep_steps = {step.get("name"): step for step in jobs["dependency-compatibility"]["steps"]}
    restore = dep_steps["Check dependency environment marker"]["with"]
    assert restore["key"].startswith(prefix)
    assert restore["restore-keys"].splitlines() == [
        restore["key"].removesuffix("${{ github.sha }}")
    ]
    assert dep_steps["Save dependency environment marker"]["with"]["key"] == restore["key"]
    for job_name, job in jobs.items():
        for step in job.get("steps", []):
            if not isinstance(step, dict):
                continue
            if str(step.get("uses", "")).startswith("dariuszpanas/pyrn@"):
                assert step.get("with", {}).get("cache", "false") != "true", (
                    job_name,
                    step.get("name"),
                )

    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev_deps = pyproject["dependency-groups"]["dev"]
    assert "pytest>=8.4.0" in dev_deps
    min_install = next(
        step["run"]
        for step in jobs["dependency-compatibility"]["steps"]
        if isinstance(step, dict) and step.get("name") == "Install minimum supported dependencies"
    )
    assert '"pytest==8.4.0"' in min_install


def test_pyrn_config_declares_external_resource_serial_and_taint_contracts() -> None:
    from tests.conftest import EXTERNAL_RESOURCE_FIXTURE_MARKERS

    pyrn_cfg = tomllib.loads((PROJECT_ROOT / ".pyrn.toml").read_text(encoding="utf-8"))
    runner = pyrn_cfg["runner"]

    assert runner["pure_collection_hooks"] == [
        "tests/conftest.py",
        "scripts/pytest_taxonomy.py",
    ]
    assert set(runner["serial_markers"]) >= {"real_ray", "live_cluster", "postgresql"}
    assert set(runner["tainted_markers"]) >= {
        "real_ray",
        "live_cluster",
        "postgresql",
        "compiled_graph_opt_in",
    }
    assert set(runner["tainted_fixtures"]) >= set(EXTERNAL_RESOURCE_FIXTURE_MARKERS) | {
        "live_server"
    }


def test_linux_test_dockerfile_provisions_all_stage_executables() -> None:
    from scripts import linux_test_plan as plan

    dockerfile = (PROJECT_ROOT / "testing" / "linux" / "Dockerfile").read_text(encoding="utf-8")
    image_support = (PROJECT_ROOT / "testing" / "linux" / "image_support.py").read_text(
        encoding="utf-8"
    )
    for package in ("git", "make", "nodejs", "npm"):
        assert package in dockerfile
    assert "/usr/local/bin/kubectl" in dockerfile
    for tool in ("python", "uv", "uvx", "node", "npm", "git", "make", "kubectl"):
        assert f'("{tool}",' in image_support

    static_commands = plan.commands(plan.stage_by_id("static"))
    assert ["make", "workflow-check"] in static_commands
    assert ["make", "spelling-check"] in static_commands


def test_repo_scanning_tooling_tests_are_exempt_from_tia() -> None:
    from tests.conftest import REPO_POLICY_TEST_PREFIXES, TOOLING_TEST_PREFIXES

    fs_tokens = (
        "rglob(",
        "glob(",
        "read_text(",
        "read_bytes(",
        "ast.parse(",
        "subprocess.run(",
        "PROJECT_ROOT",
        "REPO_ROOT",
        "ROOT /",
    )
    repo_refs = (
        "parents[2]",
        "parents[1]",
        "PROJECT_ROOT",
        "REPO_ROOT",
        '"src/',
        "'src/",
        '"scripts/',
        "'scripts/",
        '"testproject/',
        "'testproject/",
        '".github/',
        "'.github/",
        '"docs/',
        "'docs/",
        '"k8s/',
        "'k8s/",
        '"Makefile"',
        "'Makefile'",
        '"pyproject.toml"',
        "'pyproject.toml'",
        '"testing/',
        "'testing/",
        '"qualification/',
        "'qualification/",
        '"Dockerfile',
        "'Dockerfile",
        '".yaga',
        "'.yaga",
    )
    missing: list[str] = []
    for path in sorted((PROJECT_ROOT / "tests" / "unit").glob("test_*.py")):
        if not any(path.stem.startswith(prefix) for prefix in TOOLING_TEST_PREFIXES):
            continue
        source = path.read_text(encoding="utf-8")
        if any(tok in source for tok in fs_tokens) and any(ref in source for ref in repo_refs):
            if not any(path.stem.startswith(prefix) for prefix in REPO_POLICY_TEST_PREFIXES):
                missing.append(path.stem)
    assert missing == []
    for required_repo_policy in (
        "test_admin_decomposition",
        "test_cli_docs_parity",
        "test_k8s_security_manifests",
        "test_worker_drain_and_decomposition",
    ):
        assert required_repo_policy in TOOLING_TEST_PREFIXES
        assert required_repo_policy in REPO_POLICY_TEST_PREFIXES


def test_ci_and_makefile_enforce_declared_per_module_coverage_floors() -> None:
    test_steps = {
        step["name"]: step
        for step in _jobs()["test"]["steps"]
        if isinstance(step, dict) and isinstance(step.get("name"), str)
    }
    floor_step = test_steps["Enforce declared per-module coverage floors"]
    assert floor_step["if"] == "matrix.python-version == '3.12'"
    assert "scripts/coverage_debt.py check-floors" in floor_step["run"]
    assert "coverage json" in floor_step["run"]

    makefile = MAKEFILE.read_text(encoding="utf-8")
    assert "coverage-floors:\n" in makefile
    assert "scripts/coverage_debt.py check-floors" in makefile
    assert "$(MAKE) coverage-floors" in makefile
    assert "default: Ray Job API mode" not in makefile
    assert "ray://localhost:10001" not in makefile


def test_real_ray_ci_discovery_uses_marker_collection_not_substring_scan() -> None:
    steps = {
        step["name"]: step
        for step in _jobs()["test"]["steps"]
        if isinstance(step, dict) and isinstance(step.get("name"), str)
    }
    for name in ("Run real_ray tests", "Run real_ray tests with native diagnostics"):
        run = steps[name]["run"]
        assert "scripts.test_suite_inventory" in run
        assert "collect_tests" in run
        assert "in p.read_text(" not in run


def test_k8s_makefile_avoids_windows_redirection_and_guards_mutating_targets() -> None:
    k8s_mk = (PROJECT_ROOT / "mk" / "k8s.mk").read_text(encoding="utf-8")
    assert ">NUL" not in k8s_mk
    for target in (
        "k8s-deploy",
        "k8s-deploy-local",
        "k8s-deploy-tls",
        "k8s-uninstall-kuberay",
        "k8s-delete-kuberay-kind",
        "k8s-delete",
    ):
        header = next(line for line in k8s_mk.splitlines() if line.startswith(f"{target}:"))
        assert "k8s-require-local-context" in header, target


def test_all_javascript_suites_are_registered_in_taxonomy() -> None:
    taxonomy = json.loads(TEST_SUITE_TAXONOMY.read_text(encoding="utf-8"))
    browser_overlap = next(
        entry
        for entry in taxonomy["overlap_candidates"]
        if entry["id"] == "bundled-browser-contract"
    )
    registered = set(browser_overlap["paths"])
    js_suites = {
        path.relative_to(PROJECT_ROOT).as_posix()
        for path in (PROJECT_ROOT / "tests" / "javascript").glob("*.test.mjs")
    }
    assert js_suites <= registered
    testproject_lane = next(
        lane for lane in taxonomy["ci_lanes"] if lane["id"] == "testproject-contract"
    )
    assert "tests/unit/test_admin_live_polling.py" in testproject_lane["selection"]["paths"]
