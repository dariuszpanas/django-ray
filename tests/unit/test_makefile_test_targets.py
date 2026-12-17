from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
MAKEFILE = ROOT / "Makefile"


def _target_body(makefile: str, target: str) -> str:
    body = re.split(rf"^{re.escape(target)}:\n", makefile, maxsplit=1, flags=re.MULTILINE)[1]
    return body.split("\n# ", maxsplit=1)[0]


def test_xdist_target_parallelizes_only_ordinary_local_tests() -> None:
    makefile = MAKEFILE.read_text(encoding="utf-8")
    target = _target_body(makefile, "test-xdist")
    phony_targets = next(
        line for line in makefile.splitlines() if line.startswith(".PHONY:")
    ).split()

    assert "TEST_XDIST_WORKERS ?= 4" in makefile
    assert "test-xdist" in phony_targets
    assert target.strip("\n").splitlines() == [
        "\tpython scripts/require_linux.py",
        "\tpytest -n $(TEST_XDIST_WORKERS) --max-worker-restart=0 \\",
        '\t\t-m "not real_ray and not live_cluster and not postgresql"',
    ]
    assert "--dist" not in target


def test_ci_target_uses_pyrn_and_remains_independent_of_local_xdist() -> None:
    makefile = MAKEFILE.read_text(encoding="utf-8")
    target = _target_body(makefile, "ci")

    assert "$(PYRN) run --repo ." in target
    assert "test-xdist" not in target
    assert "pytest -n" not in target
    assert "--execution xdist" not in target


def test_primary_make_test_targets_use_pyrn() -> None:
    makefile = MAKEFILE.read_text(encoding="utf-8")
    for name in (
        "test",
        "test-unit",
        "test-integration",
        "test-postgres",
        "test-testproject",
        "test-cov",
        "ci",
    ):
        target = _target_body(makefile, name)
        assert "$(PYRN) run --repo ." in target, name


def test_postgres_target_uses_marker_driven_discovery_for_all_pg_tests() -> None:
    makefile = MAKEFILE.read_text(encoding="utf-8")
    target = _target_body(makefile, "test-postgres")

    assert target.strip("\n").splitlines() == [
        "\tpython scripts/require_linux.py",
        "\t$(PYRN) run --repo . -w 1 --role verify --tier full --test-timeout 180 \\",
        "\t\t--fail-on-empty tests -m postgresql -vv --durations=20",
    ]
    for migration_test in (
        "tests/integration/test_ray_task_target_execution_evidence_migration.py",
        "tests/integration/test_ray_worker_target_capability_migration.py",
        "tests/integration/test_trigger_retention.py",
    ):
        assert "pytest.mark.postgresql" in (ROOT / migration_test).read_text(encoding="utf-8")


def _single_target_lines(makefile: str, target: str) -> list[str]:
    body = re.split(rf"^{re.escape(target)}:\n", makefile, maxsplit=1, flags=re.MULTILINE)[1]
    lines: list[str] = []
    for line in body.splitlines():
        if not line.startswith("\t"):
            break
        lines.append(line)
    return lines


def test_pyrn_tia_and_qualify_targets_match_pyrn_080_contract() -> None:
    makefile = MAKEFILE.read_text(encoding="utf-8")
    phony_targets = {
        target
        for line in makefile.splitlines()
        if line.startswith(".PHONY:")
        for target in line.split()[1:]
    }
    tia_lines = _single_target_lines(makefile, "test-pyrn-tia")
    qualify_lines = _single_target_lines(makefile, "pyrn-qualify")

    assert "pyrn-qualify" in phony_targets
    assert tia_lines == [
        '\t$(PYRN) run --repo . --tia --base "$(COMMIT_BASE)" --role agent --tier strict \\',
        "\t\t--allow-empty -w auto --metrics-kv \\",
        '\t\t-m "not real_ray and not live_cluster and not postgresql"',
    ]
    assert qualify_lines == [
        "\tpython scripts/require_linux.py",
        '\t$(PYRN) qualify --repo . -w auto -- -m "not real_ray and not live_cluster and not postgresql"',
    ]


@pytest.mark.parametrize(
    "target",
    [
        "ci",
        "test",
        "test-cov",
        "test-unit",
        "test-integration",
        "test-xdist",
        "test-postgres",
        "test-testproject",
        "coverage-debt",
        "pyrn-qualify",
    ],
)
def test_heavy_targets_reject_non_linux_before_launching_work(target: str) -> None:
    body = _target_body(MAKEFILE.read_text(encoding="utf-8"), target)
    assert body.strip().splitlines()[0] == "python scripts/require_linux.py"
