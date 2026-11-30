"""Cross-resource contracts for the finite application-core workload.

Chainsaw owns schema validation. These source tests protect the assertion sequence,
credential ordering, shared paths and conservative inventory bounds.
"""

from pathlib import Path

import pytest
import yaml

from qualification.application.budgets import APPLICATION_SECONDS, SHARD_STEP_SECONDS
from qualification.application.resource_profiles import chainsaw_values, select_profile
from qualification.application.run_chainsaw import CREDENTIAL_KEYS

ROOT = Path(__file__).resolve().parents[2]


def definition(profile="standard", shard="all"):
    document = yaml.safe_load(
        (ROOT / "qualification/application/core.yaml").read_text(encoding="utf-8")
    )
    values = {
        **chainsaw_values(
            select_profile(profile, "diagnostic" if profile == "constrained-ray" else "acceptance")
        ),
        "shard": shard,
    }

    def resolve(value):
        if isinstance(value, dict):
            return {key: resolve(item) for key, item in value.items()}
        if isinstance(value, list):
            return [resolve(item) for item in value]
        for key, selected in values.items():
            if value == f"($values.{key})":
                return selected
        return value

    return resolve(document)


def operations(profile="standard"):
    return [entry for step in definition(profile)["spec"]["steps"] for entry in step["try"]]


def resources(profile="standard"):
    result = {}
    for operation in operations(profile):
        if "create" not in operation:
            continue
        resource = operation["create"]["resource"]
        identity = resource["kind"], resource["metadata"]["name"]
        if identity in result:
            assert resource == result[identity], (
                "recreated resources must keep the same reviewed body"
            )
        result[identity] = resource
    return result


def templates(resource):
    if resource["kind"] in {"Deployment", "Job"}:
        return [(resource["spec"]["template"], 1)]
    if resource["kind"] == "RayCluster":
        spec = resource["spec"]
        return [(spec["headGroupSpec"]["template"], 1)] + [
            (group["template"], group["replicas"]) for group in spec["workerGroupSpecs"]
        ]
    return []


def test_profile_waits_for_assertions_around_identical_cold_replacement():
    sequence = operations()
    before = next(
        i
        for i, op in enumerate(sequence)
        if op.get("assert", {}).get("resource", {}).get("metadata", {}).get("name")
        == "assert-before"
    )
    deleted = next(i for i, op in enumerate(sequence) if "delete" in op)
    assert sequence[before]["assert"]["resource"]["status"] == {"succeeded": 1}
    assert sequence[deleted]["delete"]["ref"] == {
        "apiVersion": "ray.io/v1",
        "kind": "RayCluster",
        "name": "ray",
    }
    recreated = sequence[deleted + 1]["create"]["resource"]
    assert recreated == resources()["RayCluster", "ray"]
    after = next(
        i
        for i, op in enumerate(sequence)
        if op.get("create", {}).get("resource", {}).get("metadata", {}).get("name")
        == "assert-after"
    )
    assert before < deleted < after
    completed_after = next(
        i
        for i, op in enumerate(sequence)
        if op.get("assert", {}).get("resource", {}).get("metadata", {}).get("name")
        == "assert-after"
    )
    assert sequence[completed_after]["assert"]["resource"]["status"] == {"succeeded": 1}
    for generation, completed in (("before", before), ("after", completed_after)):
        observed = sequence[completed + 1]["command"]
        assert observed["timeout"] == "30s"
        assert observed["entrypoint"] == "python"
        assert observed["workDir"] == "../.."
        assert observed["args"] == [
            "-m",
            "qualification.application.protected_logs",
            "--context=$OBSERVATION_CONTEXT",
            "--kubeconfig-paths=$OBSERVATION_KUBECONFIG",
            "--namespace=$OBSERVATION_NAMESPACE",
            "--image=$OBSERVATION_IMAGE",
            f"--generation={generation}",
            "--shard=$OBSERVATION_SHARD",
            f"--output=$OBSERVATION_OUTPUT/{generation}-protected-logs.json",
        ]
        assert {item["name"]: item["value"] for item in observed["env"]} == {
            "OBSERVATION_NAMESPACE": "($namespace)",
            "OBSERVATION_CONTEXT": "($values.protectedLogContext)",
            "OBSERVATION_KUBECONFIG": "($values.protectedLogKubeconfigPaths)",
            "OBSERVATION_IMAGE": "($values.applicationImage)",
            "OBSERVATION_OUTPUT": "($values.protectedLogOutput)",
            "OBSERVATION_SHARD": "all",
        }
    assert sequence[-1]["assert"]["resource"]["metadata"]["name"] == "reporting-benchmark"
    assert sequence[-1]["assert"]["resource"]["status"] == {"succeeded": 1}


def test_profile_preserves_finite_serial_execution_and_assertion_commands():
    test = definition()
    assert test["apiVersion"] == "chainsaw.kyverno.io/v1alpha1"
    assert test["kind"] == "Test"
    assert len(test["spec"]["steps"]) == 16
    for generation in ("before", "after"):
        job = resources()["Job", f"assert-{generation}"]
        assert job["spec"]["parallelism"] == job["spec"]["completions"] == 1
        assert job["spec"]["backoffLimit"] == 0
        assert job["spec"]["activeDeadlineSeconds"] == 1290
        command = job["spec"]["template"]["spec"]["containers"][0]["command"]
        assert command == [
            "python",
            "-m",
            "qualification.application.run_generation",
            "--generation",
            generation,
            "--shard",
            "all",
            "--base-url",
            "http://django-web:8000",
            "--token-file",
            "/credentials/DJANGO_API_TOKEN",
        ]
        assertion = next(
            op["assert"]
            for op in operations()
            if op.get("assert", {}).get("resource", {}).get("metadata", {}).get("name")
            == f"assert-{generation}"
        )
        assert assertion["timeout"] == "1305s"
    assert resources()["Job", "reporting-benchmark"]["spec"]["activeDeadlineSeconds"] == 600
    config = yaml.safe_load((ROOT / "qualification/application/chainsaw.yaml").read_text())
    assert config["spec"]["timeouts"]["assert"] == "600s"


def test_profile_uses_public_foreground_cleanup_configuration():
    config = yaml.safe_load((ROOT / "qualification/application/chainsaw.yaml").read_text())
    assert config["spec"]["cleanup"] == {"skipDelete": True}
    assert config["spec"]["execution"] == {"failFast": True, "parallel": 1}
    assert config["spec"]["deletion"] == {"propagation": "Foreground"}
    assert (
        next(op["delete"] for op in operations() if "delete" in op)["deletionPropagationPolicy"]
        == "Foreground"
    )
    for resource in resources().values():
        if resource["kind"] == "PersistentVolumeClaim":
            assert resource["spec"]["storageClassName"] == "($values.storageClass)"


@pytest.mark.parametrize("profile, expected_cpu", [("standard", 3400), ("constrained-ray", 2750)])
def test_profile_bounds_source_inventory_including_init(profile, expected_cpu):
    # Compare a conservative sum of unique resources, not just concurrent Jobs.
    cpu, memory, scratch, pods, storage = 0, 0, 0, 0, 0

    def mib(value):
        assert value.endswith(("Mi", "Gi"))
        return int(value[:-2]) * (1024 if value.endswith("Gi") else 1)

    for resource in resources(profile).values():
        if resource["kind"] == "PersistentVolumeClaim":
            storage += mib(resource["spec"]["resources"]["requests"]["storage"])
        for template, replicas in templates(resource):
            spec = template["spec"]
            regular = [c["resources"]["limits"] for c in spec["containers"]]
            init = [c["resources"]["limits"] for c in spec.get("initContainers", [])]
            for dimension in ("cpu", "memory", "ephemeral-storage"):
                convert = (
                    (lambda value: int(value.removesuffix("m"))) if dimension == "cpu" else mib
                )
                peak = max(
                    [
                        sum(convert(item[dimension]) for item in regular),
                        *(convert(item[dimension]) for item in init),
                    ]
                )
                if dimension == "cpu":
                    cpu += replicas * peak
                elif dimension == "memory":
                    memory += replicas * peak
                else:
                    scratch += replicas * peak
            pods += replicas
    assert (cpu, memory, scratch, pods, storage) == (expected_cpu, 10240, 3456, 8, 1408)
    assert cpu <= 4000 and memory <= 10240 and scratch <= 8192 and pods <= 8 and storage <= 16384


@pytest.mark.parametrize("profile", ["standard", "constrained-ray"])
def test_ray_profile_controls_both_identical_generations_and_receipt_environment(profile):
    inventory = resources(profile)
    expected = select_profile(profile, "diagnostic")
    cluster = inventory["RayCluster", "ray"]["spec"]
    for role, group in (
        ("head", cluster["headGroupSpec"]),
        ("worker", cluster["workerGroupSpecs"][0]),
    ):
        wanted = expected["requested_ray_resources"][role]
        assert group["rayStartParams"]["num-cpus"] == str(wanted["logical_cpus"])
        container = group["template"]["spec"]["containers"][0]
        assert container["resources"]["requests"]["cpu"] == wanted["cpu_request"]
        assert container["resources"]["limits"]["cpu"] == wanted["cpu_limit"]
    config = inventory["ConfigMap", "application-config"]["data"]
    assert config["DJANGO_RAY_QUALIFICATION_RESOURCE_PROFILE"] == profile
    assert config["DJANGO_RAY_QUALIFICATION_VALIDATION_INTENT"] == (
        "diagnostic" if profile == "constrained-ray" else "acceptance"
    )
    for generation in ("before", "after"):
        container = inventory["Job", f"assert-{generation}"]["spec"]["template"]["spec"][
            "containers"
        ][0]
        assert {"configMapRef": {"name": "application-config"}} in container["envFrom"]


@pytest.mark.parametrize("profile", ["standard", "constrained-ray"])
def test_owned_web_fixture_disables_only_request_count_recycling(profile):
    inventory = resources(profile)
    config = inventory["ConfigMap", "application-config"]["data"]
    assert {key: value for key, value in config.items() if key.startswith("GUNICORN_")} == {
        "GUNICORN_WORKERS": "1",
        "GUNICORN_THREADS": "2",
        "GUNICORN_MAX_REQUESTS": "0",
        "GUNICORN_MAX_REQUESTS_JITTER": "0",
        "GUNICORN_WORKER_TMP_DIR": "/tmp",
        "GUNICORN_ACCESS_LOGFILE": "off",
    }
    web = inventory["Deployment", "django-web"]["spec"]["template"]["spec"]["containers"][0]
    assert web["args"] == ["web"]
    assert {"configMapRef": {"name": "application-config"}} in web["envFrom"]
    assert not any(item["name"].startswith("GUNICORN_") for item in web["env"])


def test_hosted_profile_rejection_precedes_build_and_reaches_the_runner():
    workflow = yaml.load(
        (ROOT / ".github/workflows/application-qualification.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["resource_profile"]["default"] == "standard"
    assert inputs["resource_profile"]["options"] == ["standard", "constrained-ray"]
    assert set(workflow["jobs"]) == {"ci-checkpoint", "build", "shard", "converge"}
    build_job = workflow["jobs"]["build"]
    shard_job = workflow["jobs"]["shard"]
    assert shard_job["timeout-minutes"] == "55"
    assert shard_job["strategy"]["matrix"]["shard"] == ["core", "workflows", "rq2-workers"]
    native_step = next(
        step
        for step in shard_job["steps"]
        if step.get("name") == "Run the native application core test"
    )
    assert APPLICATION_SECONDS == 2820
    assert int(native_step["timeout-minutes"]) * 60 == SHARD_STEP_SECONDS
    assert "github.event_name == 'workflow_dispatch'" in build_job["env"]["RESOURCE_PROFILE"]
    assert build_job["env"]["RESOURCE_PROFILE"].endswith("|| 'standard' }}")
    build_scripts = [step.get("run", "") for step in build_job["steps"]]
    validation = next(i for i, script in enumerate(build_scripts) if "select_profile(" in script)
    build = next(i for i, script in enumerate(build_scripts) if "docker run" in script)
    assert validation < build
    assert (
        "select_profile(os.environ['RESOURCE_PROFILE'], os.environ['VALIDATION_INTENT'])"
        in build_scripts[validation]
    )
    shard_scripts = [step.get("run", "") for step in shard_job["steps"]]
    command = next(
        script for script in shard_scripts if "qualification.application.run_chainsaw" in script
    )
    assert '--validation-intent "$VALIDATION_INTENT"' in command
    assert '--resource-profile "$RESOURCE_PROFILE"' in command
    assert '--shard "$APPLICATION_SHARD"' in command


def test_profile_credentials_precede_the_composed_secret():
    keys = set(CREDENTIAL_KEYS)
    for resource in resources().values():
        for template, _ in templates(resource):
            spec = template["spec"]
            for container in spec["containers"] + spec.get("initContainers", []):
                if container["name"] in {"postgres", "ray-tmp"}:
                    continue
                env = container["env"]
                names = [item["name"] for item in env]
                for key in ("DJANGO_SECRET_KEY_PART_ONE", "DJANGO_SECRET_KEY_PART_TWO"):
                    assert key in keys
                    assert names.index(key) < names.index("DJANGO_SECRET_KEY")
                    assert env[names.index(key)]["valueFrom"]["secretKeyRef"]["key"] == key
                assert (
                    env[names.index("DJANGO_SECRET_KEY")]["value"]
                    == "$(DJANGO_SECRET_KEY_PART_ONE)$(DJANGO_SECRET_KEY_PART_TWO)"
                )


def test_profile_mounts_same_archive_read_only_outside_setup():
    inventory = resources()
    config = inventory["ConfigMap", "application-config"]["data"]
    assert config["DJANGO_RAY_RECOVERY_WORKING_DIR"] == "/runtime/recovery.zip"
    web = inventory["Deployment", "django-web"]["spec"]["template"]["spec"]
    setup = web["initContainers"][0]
    assert setup["command"][-4:] == [
        "--receipt",
        "/receipts/setup.json",
        "--rq2-root",
        "/receipts/rq2",
    ]
    assert any(
        mount == {"name": "receipts", "mountPath": "/receipts", "readOnly": False}
        for mount in setup["volumeMounts"]
    )
    assert not any(mount["name"] == "receipts" for mount in web["containers"][0]["volumeMounts"])
    for resource in inventory.values():
        for template, _ in templates(resource):
            spec = template["spec"]
            assert spec["automountServiceAccountToken"] is False
            assert spec["securityContext"]["runAsNonRoot"] is True
            for container in spec["containers"] + spec.get("initContainers", []):
                assert container["securityContext"]["readOnlyRootFilesystem"] is True
                assert container["securityContext"]["allowPrivilegeEscalation"] is False
                assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
                if container["name"] not in {"postgres", "ray-tmp"}:
                    runtime = next(
                        mount for mount in container["volumeMounts"] if mount["name"] == "runtime"
                    )
                    assert runtime["mountPath"] == "/runtime"
                    assert runtime["readOnly"] is (container["name"] != "setup")
            for volume in spec["volumes"]:
                assert not set(volume) & {"hostPath", "projected"}


def test_ray_workers_use_private_temporary_storage_without_new_credentials():
    for template, _ in templates(resources()["RayCluster", "ray"]):
        spec = template["spec"]
        initializer = spec["initContainers"][0]
        worker = spec["containers"][0]
        assert initializer["name"] == "ray-tmp"
        assert initializer["image"] == worker["image"]
        assert not {"env", "envFrom"} & initializer.keys()
        assert initializer["volumeMounts"] == [
            {"name": "tmp", "mountPath": "/tmp", "readOnly": False}
        ]
        assert {"name": "TMPDIR", "value": "/tmp/workflow"} in worker["env"]
        command = initializer["command"]
        assert command[:2] == ["python", "-c"]
        assert "os.mkdir(path, 0o700)" in command[2]
        # mkdir beneath an fsGroup directory can inherit setgid. Clear it and
        # prove ownership/mode before any Ray process starts using this path.
        assert "os.chmod(path, 0o700)" in command[2]
        assert "info.st_uid == os.geteuid()" in command[2]
        assert "stat.S_IMODE(info.st_mode) == 0o700" in command[2]


def test_jobs_storage_is_one_scoped_shared_receipt_mount_on_both_generations():
    inventory = resources()
    selected = [template for template, _ in templates(inventory["RayCluster", "ray"])]
    selected += [
        inventory["Job", f"assert-{generation}"]["spec"]["template"]
        for generation in ("before", "after")
    ]
    for template in selected:
        spec = template["spec"]
        assert {"name": "receipts", "persistentVolumeClaim": {"claimName": "receipts"}} in spec[
            "volumes"
        ]
        mounts = spec["containers"][0]["volumeMounts"]
        assert {
            "name": "receipts",
            "mountPath": "/rq2",
            "subPath": "rq2",
            "readOnly": False,
        } in mounts
        assert {"name": "runtime", "mountPath": "/runtime", "readOnly": True} in mounts
    # Core's persistent manager retains its original queue, config and mounts.
    core = inventory["Deployment", "django-manager"]["spec"]["template"]["spec"]
    assert not any(mount["mountPath"] == "/rq2" for mount in core["containers"][0]["volumeMounts"])


def test_profile_uses_fixed_generic_ray_and_postgresql_images():
    for resource in resources().values():
        assert "namespace" not in resource["metadata"]
        for template, _ in templates(resource):
            for container in template["spec"]["containers"] + template["spec"].get(
                "initContainers", []
            ):
                image = container["image"]
                assert image == "($values.applicationImage)" or "@sha256:" in image
                if container["name"].startswith("ray-"):
                    assert image.startswith("rayproject/ray@sha256:")
    for resource in resources().values():
        if resource["kind"] == "Service":
            assert resource["spec"]["type"] == "ClusterIP"
            assert resource["spec"]["clusterIP"] == "None"
            assert not set(resource["spec"]) & {"externalIPs", "externalName"}


def test_profile_enables_ray_token_auth_across_both_generations():
    inventory = resources()
    config = inventory["ConfigMap", "application-config"]["data"]
    assert config["RAY_AUTH_MODE"] == "token"
    assert "RAY_AUTH_TOKEN" in CREDENTIAL_KEYS
    for resource in inventory.values():
        for template, _ in templates(resource):
            spec = template["spec"]
            for container in spec["containers"] + spec.get("initContainers", []):
                env_from = container.get("envFrom", [])
                if container["name"] in {"postgres", "ray-tmp"}:
                    assert {"configMapRef": {"name": "application-config"}} not in env_from
                    assert {"secretRef": {"name": "application-credentials"}} not in env_from
                else:
                    assert {"configMapRef": {"name": "application-config"}} in env_from
                    assert {"secretRef": {"name": "application-credentials"}} in env_from
                if container["name"] in {"ray-head", "ray-worker"}:
                    # KubeRay clones explicit container.env (not envFrom) into the
                    # injected wait-gcs-ready worker init container.
                    env = {item["name"]: item for item in container.get("env", [])}
                    assert env["RAY_AUTH_MODE"] == {"name": "RAY_AUTH_MODE", "value": "token"}
                    assert env["RAY_AUTH_TOKEN"] == {
                        "name": "RAY_AUTH_TOKEN",
                        "valueFrom": {
                            "secretKeyRef": {
                                "name": "application-credentials",
                                "key": "RAY_AUTH_TOKEN",
                            }
                        },
                    }
