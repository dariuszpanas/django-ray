"""Converge parallel Application Qualification shard receipts into one verified bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
from pathlib import Path

from qualification.application import landing_asset as landing_asset_contract
from qualification.application.budgets import EXECUTION_SHARDS
from qualification.application.protected_logs import validate_receipt as validate_log_receipt
from qualification.application.resource_profiles import select_profile
from qualification.application.run_chainsaw import (
    SHARD_RECEIPTS,
    parse_receipts,
    validate_live_admin_assets,
    validate_web_runtime,
)

MAX_JSON_BYTES = 512 * 1024
RUNNER_VALUE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
CANONICAL_OWNER: dict[str, tuple[str, ...]] = {
    "core": (
        "setup",
        "reporting",
        "before-first",
        "before-nodes",
        "before-core",
        "before-showcase",
        "before-protocol",
        "after-first",
        "after-nodes",
        "after-core",
        "after-showcase",
        "after-protocol",
    ),
    "workflows": ("before-workflows", "after-workflows"),
    "rq2-workers": ("before-rq2", "after-rq2"),
}


def _read_regular_bytes(path: Path, *, limit: int = MAX_JSON_BYTES) -> bytes:
    if any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError(f"Symlink not permitted: {path.name}")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Not a regular file: {path.name}")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if not 0 < len(raw) <= limit:
        raise ValueError(f"File empty or exceeds byte bound: {path.name}")
    return raw


def _read_runner_observation(shard_dir: Path) -> dict[str, str | None]:
    path = shard_dir / "runner.json"
    if not path.exists():
        return {"ImageOS": None, "ImageVersion": None}
    raw = json.loads(_read_regular_bytes(path, limit=4096))
    if not isinstance(raw, dict) or not set(raw) <= {"ImageOS", "ImageVersion"}:
        raise ValueError("Invalid shard runner observation")
    observed: dict[str, str | None] = {}
    for key in ("ImageOS", "ImageVersion"):
        value = raw.get(key)
        if value is not None and (
            type(value) is not str or RUNNER_VALUE_RE.fullmatch(value) is None
        ):
            raise ValueError(f"Invalid shard runner field: {key}")
        observed[key] = value
    return observed


def _read_build_identity(build_dir: Path) -> tuple[str, str, str, dict]:
    source_lines = (
        _read_regular_bytes(build_dir / "source.txt", limit=256).decode("ascii").splitlines()
    )
    if len(source_lines) != 2 or any(
        re.fullmatch(r"[0-9a-f]{40}", line) is None for line in source_lines
    ):
        raise ValueError("Build source identity is invalid")
    head_sha, tree_sha = source_lines
    images = json.loads(_read_regular_bytes(build_dir / "images.json", limit=65536))
    if not isinstance(images, list) or len(images) != 2:
        raise ValueError("Build image identity is invalid")
    base_layers = images[0].get("RootFS", {}).get("Layers")
    core_layers = images[1].get("RootFS", {}).get("Layers")
    if (
        not isinstance(base_layers, list)
        or not base_layers
        or not isinstance(core_layers, list)
        or core_layers[: len(base_layers)] != base_layers
    ):
        raise ValueError("Application image does not inherit verified source base")
    refs = images[1].get("RepoDigests")
    if (
        not isinstance(refs, list)
        or len(refs) != 1
        or type(refs[0]) is not str
        or re.fullmatch(r"localhost:5001/application-core@sha256:[0-9a-f]{64}", refs[0]) is None
    ):
        raise ValueError("Build application image digest is invalid")
    profile_name = (
        _read_regular_bytes(build_dir / "resource-profile.txt", limit=64).decode("ascii").strip()
    )
    intent = (
        _read_regular_bytes(build_dir / "validation-intent.txt", limit=64).decode("ascii").strip()
    )
    profile = select_profile(profile_name, intent)
    return head_sha, tree_sha, refs[0], profile


def _verify_cold_nodes(shard_dir: Path) -> None:
    before_raw = _read_regular_bytes(shard_dir / "before-nodes.json", limit=16384)
    after_raw = _read_regular_bytes(shard_dir / "after-nodes.json", limit=16384)
    parse_receipts(before_raw, ("before-nodes",))
    parse_receipts(after_raw, ("after-nodes",))
    after = json.loads(after_raw)
    if (
        after.get("cold_replacement") is not True
        or after.get("previous_receipt_sha256") != hashlib.sha256(before_raw).hexdigest()
    ):
        raise ValueError("Shard cold Ray generation is not bound to its original receipt")


def _resolve_shard_dirs(
    shards_dir: Path, *, run_id: int | None = None, max_attempt: int | None = None
) -> dict[str, Path]:
    if any(item.is_symlink() for item in (shards_dir, *shards_dir.parents)):
        raise ValueError("Symlink not permitted for shards directory")
    if not shards_dir.is_dir():
        raise ValueError("Missing shard evidence root directory")
    if (run_id is None) != (max_attempt is None):
        raise ValueError("Both --run-id and --max-attempt must be provided together")
    if run_id is None:
        resolved: dict[str, Path] = {}
        for shard in EXECUTION_SHARDS:
            shard_dir = shards_dir / shard
            if shard_dir.is_symlink() or not shard_dir.is_dir():
                raise ValueError(f"Missing shard evidence directory: {shard}")
            resolved[shard] = shard_dir
        return resolved
    assert max_attempt is not None
    for value in (run_id, max_attempt):
        if type(value) is not int or not 1 <= value <= 2**63 - 1:
            raise ValueError("Invalid run or attempt identifier")
    pattern = re.compile(
        rf"^application-shard-({'|'.join(EXECUTION_SHARDS)})-{run_id}-([1-9][0-9]{{0,18}})$"
    )
    latest: dict[str, tuple[int, Path]] = {}
    for entry in sorted(shards_dir.iterdir(), key=lambda item: item.name):
        if entry.is_symlink() or not entry.is_dir():
            raise ValueError(f"Unexpected shard artifact entry: {entry.name}")
        match = pattern.fullmatch(entry.name)
        if match is None:
            raise ValueError(f"Unexpected shard artifact directory: {entry.name}")
        shard_name = match.group(1)
        attempt = int(match.group(2))
        if attempt > max_attempt:
            raise ValueError(f"Shard artifact attempt exceeds current attempt: {entry.name}")
        previous = latest.get(shard_name)
        if previous is None or attempt > previous[0]:
            latest[shard_name] = (attempt, entry)
    resolved = {}
    for shard in EXECUTION_SHARDS:
        if shard not in latest:
            raise ValueError(f"Missing shard evidence directory: {shard}")
        resolved[shard] = latest[shard][1]
    return resolved


def converge(
    *,
    build_dir: Path,
    shards_dir: Path,
    output_dir: Path,
    run_id: int | None = None,
    max_attempt: int | None = None,
) -> dict:
    """Validate all three parallel shards and write the unified 20-file evidence bundle."""
    _head_sha, expected_tree, expected_image, expected_profile = _read_build_identity(build_dir)
    shard_dirs = _resolve_shard_dirs(shards_dir, run_id=run_id, max_attempt=max_attempt)
    output_dir.mkdir(parents=True, exist_ok=False)

    assembled_receipts: dict[str, bytes] = {}
    combined_producers: list[dict] = []
    shard_summaries: dict[str, dict] = {}
    shard_records: dict[str, dict] = {}
    baseline_archives: dict | None = None
    baseline_landing: tuple[str, int, str] | None = None

    for shard in EXECUTION_SHARDS:
        shard_dir = shard_dirs[shard]
        summary = json.loads(_read_regular_bytes(shard_dir / "summary.json", limit=65536))
        if (
            not isinstance(summary, dict)
            or summary.get("status") != "passed"
            or summary.get("shard") != shard
            or summary.get("namespace_removed") is not True
            or summary.get("source_tree") != expected_tree
            or summary.get("image") != expected_image
            or summary.get("cold_ray") != "required"
            or summary.get("complete_application_gate") is not False
            or summary.get("qualification_profile") != expected_profile
        ):
            raise ValueError(f"Shard summary failed convergence checks: {shard}")

        web_runtime = summary.get("web_runtime")
        validate_web_runtime(web_runtime, expected_image)
        landing = summary.get("landing_asset")
        landing_asset_contract.validate_bound_record(landing, web_runtime)
        landing_identity = (landing["path"], landing["bytes"], landing["sha256"])
        if baseline_landing is None:
            baseline_landing = landing_identity
        elif landing_identity != baseline_landing:
            raise ValueError("Landing asset identity differs across shards")

        setup_raw = _read_regular_bytes(shard_dir / "setup.json", limit=16384)
        parse_receipts(setup_raw, ("setup",))
        setup_obj = json.loads(setup_raw)
        archives = setup_obj.get("archives")
        if (
            not isinstance(archives, dict)
            or setup_obj.get("migrations_applied") is not True
            or setup_obj.get("static_collected") is not True
        ):
            raise ValueError(f"Shard setup receipt is incomplete: {shard}")
        if baseline_archives is None:
            baseline_archives = archives
        elif archives != baseline_archives:
            raise ValueError("Runtime archives differ across shards")

        _verify_cold_nodes(shard_dir)

        expected_names = {
            name for _container, names in SHARD_RECEIPTS[shard].values() for name in names
        }
        for name in sorted(expected_names):
            raw = _read_regular_bytes(shard_dir / f"{name}.json")
            parse_receipts(raw, (name,), expected_profile=expected_profile)
            if name in CANONICAL_OWNER[shard]:
                assembled_receipts[name] = raw
                (output_dir / f"{name}.json").write_bytes(raw)

        producers = json.loads(_read_regular_bytes(shard_dir / "producers.json", limit=65536))
        if (
            not isinstance(producers, list)
            or not producers
            or any(not isinstance(item, dict) for item in producers)
        ):
            raise ValueError(f"Shard producer inventory is invalid: {shard}")
        for item in producers:
            combined_producers.append({"shard": shard, **item})

        shard_summaries[shard] = summary
        shard_records[shard] = {
            "status": "passed",
            "namespace_removed": True,
            "cold_ray_verified": True,
            "runner": _read_runner_observation(shard_dir),
        }

    # Copy and validate protected-log receipts from the core shard.
    core_dir = shard_dirs["core"]
    for generation in ("before", "after"):
        raw = _read_regular_bytes(core_dir / f"{generation}-protected-logs.json", limit=2048)
        validate_log_receipt(json.loads(raw), generation)
        (output_dir / f"{generation}-protected-logs.json").write_bytes(raw)

    # Require identical live Admin JS asset identities across core (first/showcase) & workflows.
    validate_live_admin_assets(assembled_receipts, shard="all")

    worker_images = shard_summaries["rq2-workers"].get("worker_images")
    if not isinstance(worker_images, dict) or not worker_images:
        raise ValueError("Worker image observation is missing from rq2-workers shard")

    (output_dir / "producers.json").write_text(
        json.dumps(combined_producers, indent=2), encoding="utf-8"
    )
    converged_summary = {
        "status": "passed",
        "mode": "sharded",
        "namespace_removed": True,
        "source_tree": expected_tree,
        "image": expected_image,
        "cold_ray": "required",
        "qualification_profile": expected_profile,
        "complete_application_gate": False,
        "worker_images": worker_images,
        "web_runtime": shard_summaries["core"]["web_runtime"],
        "landing_asset": shard_summaries["core"]["landing_asset"],
        "shards": shard_records,
    }
    (output_dir / "summary.json").write_text(
        json.dumps(converged_summary, indent=2), encoding="utf-8"
    )
    return converged_summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--shards-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-id", type=int, default=None)
    parser.add_argument("--max-attempt", type=int, default=None)
    args = parser.parse_args(argv)
    try:
        converge(
            build_dir=args.build_dir.resolve(),
            shards_dir=args.shards_dir.resolve(),
            output_dir=args.output.resolve(),
            run_id=args.run_id,
            max_attempt=args.max_attempt,
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Application shard convergence failed: {error}", flush=True)
        return 1
    print("Application shard convergence passed (3 shards verified).", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
