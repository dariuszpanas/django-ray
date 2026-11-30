"""Tests for #700 Slice 4: target pool selector, circuit breaker, and pre-submit failover."""

from __future__ import annotations

import socket
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from django.core.exceptions import ImproperlyConfigured

from django_ray.conf.targets import parse_targets_config
from django_ray.conf.validation import validate_settings
from django_ray.models import RayTaskExecution, TaskState, TaskWorkerLease
from django_ray.runner.base import JobStatus, SubmissionHandle
from django_ray.runner.errors import (
    RayJobRequestPreparationError,
    RayJobRequestPreparationRejection,
    RayJobSubmissionUncertainError,
    TargetPoolUnavailableError,
)
from django_ray.runner.ray_job import RayJobRunner, clear_job_client_cache
from django_ray.runner.target_pool import (
    TargetPoolSelector,
    clear_target_pool_state,
    get_default_target_pool_selector,
    is_failover_eligible_pre_submit_error,
)
from django_ray.runtime.runtime_env import (
    RuntimeEnvSnapshotError,
    resolve_runtime_env_profile,
    runtime_env_for_storage,
)
from django_ray.worker.dispatcher import submit_task_to_ray


@pytest.fixture(autouse=True)
def _reset_pool_and_clients() -> Any:
    clear_target_pool_state()
    clear_job_client_cache()
    yield
    clear_target_pool_state()
    clear_job_client_cache()


def _pool_targets() -> dict[str, dict[str, Any]]:
    return {
        "gpu-a": {
            "RAY_ADDRESS": "https://ray-gpu-a.internal:8265",
            "WEIGHT": 3,
            "PRIORITY": 0,
            "STATE": "active",
        },
        "gpu-b": {
            "RAY_ADDRESS": "https://ray-gpu-b.internal:8265",
            "WEIGHT": 1,
            "PRIORITY": 0,
            "STATE": "active",
        },
        "gpu-backup": {
            "RAY_ADDRESS": "https://ray-gpu-backup.internal:8265",
            "WEIGHT": 1,
            "PRIORITY": 10,
            "STATE": "active",
        },
        "gpu-draining": {
            "RAY_ADDRESS": "https://ray-gpu-draining.internal:8265",
            "WEIGHT": 10,
            "PRIORITY": -10,
            "STATE": "draining",
        },
    }


def _create_claimed_pooled_execution(
    *,
    task_id: str,
    pool_json: str = '["gpu-a","gpu-b","gpu-backup"]',
    worker_id: str = "worker-failover-1",
) -> RayTaskExecution:
    now = datetime.now(UTC)
    TaskWorkerLease.objects.get_or_create(
        worker_id=worker_id,
        defaults={
            "hostname": "worker-host",
            "pid": 4242,
            "queue_name": "default",
            "is_active": True,
            "last_heartbeat_at": now,
        },
    )
    stored_env = runtime_env_for_storage(resolve_runtime_env_profile(None), task_id=task_id)
    return RayTaskExecution.objects.create(
        task_id=task_id,
        callable_path="testproject.tasks.add_numbers",
        state=TaskState.RUNNING,
        attempt_number=1,
        execution_generation=1,
        claimed_by_worker=worker_id,
        started_at=now,
        last_heartbeat_at=now,
        ray_target_pool=pool_json,
        ray_target_address=None,
        args_json="[1, 2]",
        kwargs_json="{}",
        runtime_env_profile=stored_env.profile,
        runtime_env_json=stored_env.serialized,
        runtime_env_hash=stored_env.digest,
    )


def _http_error(status_code: int) -> requests.exceptions.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    return requests.exceptions.HTTPError(f"HTTP {status_code}", response=response)


class TestFailoverSettingsValidation:
    """Validate TARGET_FAILOVER_* settings bounds and types."""

    def test_valid_failover_settings_pass(self) -> None:
        validate_settings(
            {
                "TARGET_FAILOVER_COOLDOWN_SECONDS": 0.0,
                "TARGET_FAILOVER_MAX_CANDIDATES": 1,
                "TARGET_FAILOVER_BUDGET_SECONDS": 0.5,
            }
        )
        validate_settings(
            {
                "TARGET_FAILOVER_COOLDOWN_SECONDS": 3600.0,
                "TARGET_FAILOVER_MAX_CANDIDATES": 32,
                "TARGET_FAILOVER_BUDGET_SECONDS": 300.0,
            }
        )

    @pytest.mark.parametrize(
        "override",
        [
            {"TARGET_FAILOVER_COOLDOWN_SECONDS": -1.0},
            {"TARGET_FAILOVER_COOLDOWN_SECONDS": 3601.0},
            {"TARGET_FAILOVER_COOLDOWN_SECONDS": True},
            {"TARGET_FAILOVER_COOLDOWN_SECONDS": float("nan")},
            {"TARGET_FAILOVER_MAX_CANDIDATES": 0},
            {"TARGET_FAILOVER_MAX_CANDIDATES": 33},
            {"TARGET_FAILOVER_MAX_CANDIDATES": True},
            {"TARGET_FAILOVER_MAX_CANDIDATES": 2.5},
            {"TARGET_FAILOVER_BUDGET_SECONDS": 0.1},
            {"TARGET_FAILOVER_BUDGET_SECONDS": 301.0},
            {"TARGET_FAILOVER_BUDGET_SECONDS": False},
            {"TARGET_FAILOVER_BUDGET_SECONDS": float("inf")},
        ],
    )
    def test_invalid_failover_settings_raise(self, override: dict[str, Any]) -> None:
        with pytest.raises(ImproperlyConfigured):
            validate_settings(override)


class TestPreSubmitErrorClassifier:
    """Verify exact classification of failover-eligible pre-submit transport errors."""

    @pytest.mark.parametrize(
        "exc",
        [
            ConnectionRefusedError("connection refused"),
            ConnectionResetError("reset by peer"),
            TimeoutError("connect timed out"),
            socket.gaierror("name resolution failed"),
            requests.exceptions.ConnectionError("refused"),
            requests.exceptions.ConnectTimeout("connect timeout"),
            requests.exceptions.ReadTimeout("read timeout"),
            _http_error(502),
            _http_error(503),
            _http_error(504),
            RuntimeError("Request failed with status code 502: Bad Gateway."),
            RuntimeError("Request failed with status code 503: Service Unavailable."),
            RuntimeError("Request failed with status code 504: Gateway Timeout."),
        ],
    )
    def test_transient_transport_and_gateway_errors_are_eligible(self, exc: BaseException) -> None:
        assert is_failover_eligible_pre_submit_error(exc) is True

    @pytest.mark.parametrize(
        "exc",
        [
            requests.exceptions.SSLError("certificate verify failed"),
            _http_error(400),
            _http_error(401),
            _http_error(403),
            _http_error(404),
            _http_error(500),
            RuntimeError("Request failed with status code 401: Unauthorized."),
            RuntimeError("Request failed with status code 404: Not Found."),
            RuntimeError("Request failed with status code 500: Internal Error."),
            RuntimeError("Version check returned 404. Please ensure..."),
            ValueError("bad argument"),
            FileNotFoundError("/missing/ca.pem"),
            RayJobRequestPreparationError(RayJobRequestPreparationRejection.STORAGE_UNAVAILABLE),
            RayJobSubmissionUncertainError("rq2_abc", "in flight"),
        ],
    )
    def test_non_transport_ssl_auth_and_client_errors_are_ineligible(
        self,
        exc: BaseException,
    ) -> None:
        assert is_failover_eligible_pre_submit_error(exc) is False

    def test_ray_version_check_wrapped_ssl_error_is_rejected_not_failed_over(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Real Ray SubmissionClient wraps requests.SSLError in ConnectionError(__context__)."""
        from ray.dashboard.modules.dashboard_sdk import SubmissionClient

        client = SubmissionClient.__new__(SubmissionClient)
        client._address = "https://ray-gpu-a.internal:8265"
        monkeypatch.setattr(
            client,
            "_do_request",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED")
            ),
        )
        with pytest.raises(ConnectionError) as exc_info:
            client._check_connection_and_version(min_version="2.0")

        assert isinstance(exc_info.value.__context__, requests.exceptions.SSLError)
        assert is_failover_eligible_pre_submit_error(exc_info.value) is False


class TestTargetPoolSelector:
    """Verify priority tiers, SWRR weights, draining exclusion, and circuit-breaker probing."""

    def test_priority_tiers_smooth_weights_and_draining_exclusion(self) -> None:
        now = 100.0
        selector = TargetPoolSelector(clock=lambda: now)
        configured = parse_targets_config({"TARGETS": _pool_targets()})
        pool = ("gpu-draining", "gpu-a", "gpu-b", "gpu-backup")

        # 4 calls with gpu-a(weight=3, prio=0), gpu-b(weight=1, prio=0), gpu-backup(prio=10),
        # gpu-draining(draining, prio=-10) -> draining is excluded; tier 0 splits exactly 3:1
        # with lower-preference backup tier 10 always last.
        picks: list[list[str]] = []
        for _ in range(4):
            candidates = selector.select_candidates(pool, configured, max_candidates=4)
            picks.append([c.target.key for c in candidates])

        assert [p[0] for p in picks] == ["gpu-a", "gpu-a", "gpu-b", "gpu-a"]
        assert all("gpu-draining" not in p for p in picks)
        assert all(p[-1] == "gpu-backup" for p in picks)

        # Max candidates cap trims lower tiers.
        capped = selector.select_candidates(pool, configured, max_candidates=2)
        assert len(capped) == 2

        # All draining / missing pool returns empty (caller must fail closed).
        assert selector.select_candidates(("gpu-draining", "missing"), configured) == []

    def test_circuit_breaker_cooldown_single_flight_probe_and_address_rebind(self) -> None:
        clock_value = [100.0]
        selector = TargetPoolSelector(clock=lambda: clock_value[0])
        configured = parse_targets_config({"TARGETS": _pool_targets()})
        pool = ("gpu-a", "gpu-backup")

        # Trip gpu-a into 30s cooldown.
        selector.record_failure(
            "gpu-a",
            configured["gpu-a"].canonical_ray_address,
            cooldown_seconds=30.0,
        )
        assert selector.is_in_cooldown("gpu-a", configured["gpu-a"].canonical_ray_address) is True

        # While in cooldown, gpu-a is skipped straight to healthy gpu-backup.
        clock_value[0] = 115.0
        during = selector.select_candidates(pool, configured, max_candidates=4)
        assert [c.target.key for c in during] == ["gpu-backup"]
        assert during[0].is_probe is False

        # Rebinding gpu-a to a brand-new address immediately starts closed (no stale poison).
        rebound_targets = parse_targets_config(
            {
                "TARGETS": {
                    **_pool_targets(),
                    "gpu-a": {
                        "RAY_ADDRESS": "https://ray-gpu-a-v2.internal:8265",
                        "WEIGHT": 3,
                        "PRIORITY": 0,
                    },
                }
            }
        )
        rebound = selector.select_candidates(pool, rebound_targets, max_candidates=2)
        assert rebound[0].target.key == "gpu-a"
        assert rebound[0].is_probe is False

        # Once cooldown expires (t=130.0), first caller claims the single half-open probe slot.
        clock_value[0] = 130.0
        probe_caller = selector.select_candidates(pool, configured, max_candidates=2)
        assert probe_caller[0].target.key == "gpu-a"
        assert probe_caller[0].is_probe is True

        # Concurrent caller while probe is in flight skips gpu-a straight to gpu-backup.
        concurrent_caller = selector.select_candidates(pool, configured, max_candidates=2)
        assert [c.target.key for c in concurrent_caller] == ["gpu-backup"]

        # Releasing probe without settling frees the slot for the next caller.
        selector.release_probe("gpu-a", configured["gpu-a"].canonical_ray_address)
        second_probe = selector.select_candidates(pool, configured, max_candidates=2)
        assert second_probe[0].target.key == "gpu-a"
        assert second_probe[0].is_probe is True

        # Probe success closes the circuit permanently.
        selector.record_success("gpu-a", configured["gpu-a"].canonical_ray_address)
        assert selector.is_in_cooldown("gpu-a", configured["gpu-a"].canonical_ray_address) is False
        after_recovery = selector.select_candidates(pool, configured, max_candidates=2)
        assert after_recovery[0].target.key == "gpu-a"
        assert after_recovery[0].is_probe is False

    def test_all_targets_in_cooldown_returns_single_earliest_expiring_target(self) -> None:
        clock_value = [200.0]
        selector = TargetPoolSelector(clock=lambda: clock_value[0])
        configured = parse_targets_config({"TARGETS": _pool_targets()})
        pool = ("gpu-a", "gpu-b")

        # Fail gpu-a at t=200 (expires 230), gpu-b at t=205 (expires 235).
        selector.record_failure(
            "gpu-a", configured["gpu-a"].canonical_ray_address, cooldown_seconds=30.0
        )
        clock_value[0] = 205.0
        selector.record_failure(
            "gpu-b", configured["gpu-b"].canonical_ray_address, cooldown_seconds=30.0
        )

        # At t=210 both are in cooldown -> returns 1 earliest-expiring target (gpu-a).
        clock_value[0] = 210.0
        fallback = selector.select_candidates(pool, configured, max_candidates=4)
        assert [c.target.key for c in fallback] == ["gpu-a"]
        assert fallback[0].is_probe is False

        # Cooldown=0 disables circuit breaker cleanly.
        selector.record_failure(
            "gpu-a", configured["gpu-a"].canonical_ray_address, cooldown_seconds=0.0
        )
        assert selector.is_in_cooldown("gpu-a", configured["gpu-a"].canonical_ray_address) is False

    def test_selector_bounds_circuit_and_tier_cache_size(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import django_ray.runner.target_pool as tp

        monkeypatch.setattr(tp, "_MAX_CIRCUIT_ENTRIES", 2)
        monkeypatch.setattr(tp, "_MAX_TIER_STATES", 1)
        selector = TargetPoolSelector(clock=lambda: 10.0)
        configured = parse_targets_config({"TARGETS": _pool_targets()})

        selector.record_failure("gpu-a", "https://a:8265", cooldown_seconds=30.0)
        selector.record_failure("gpu-b", "https://b:8265", cooldown_seconds=30.0)
        selector.record_failure("gpu-backup", "https://c:8265", cooldown_seconds=30.0)
        assert selector.is_in_cooldown("gpu-a", "https://a:8265") is False
        assert selector.is_in_cooldown("gpu-backup", "https://c:8265") is True

        selector.clear()
        selector.select_candidates(("gpu-a", "gpu-b"), configured)
        selector.select_candidates(("gpu-b", "gpu-a"), configured)
        assert len(selector._tier_weights) == 1

    def test_single_flight_probe_excludes_occupied_slots_from_fallback(self) -> None:
        clock_value = [100.0]
        selector = TargetPoolSelector(clock=lambda: clock_value[0])
        configured = parse_targets_config({"TARGETS": _pool_targets()})

        # One-target pool: trip gpu-a, expire cooldown, first caller claims probe slot.
        selector.record_failure(
            "gpu-a", configured["gpu-a"].canonical_ray_address, cooldown_seconds=30.0
        )
        clock_value[0] = 130.0
        first = selector.select_candidates(("gpu-a",), configured, max_candidates=2)
        assert len(first) == 1
        assert first[0].target.key == "gpu-a"
        assert first[0].is_probe is True

        # Concurrent caller on the same one-target pool must NOT stampede gpu-a;
        # it receives retryable TargetPoolUnavailableError instead of fallback selection.
        with pytest.raises(TargetPoolUnavailableError, match="half-open probes"):
            selector.select_candidates(("gpu-a",), configured, max_candidates=2)

        # Two-target pool: gpu-a probe is occupied while gpu-b is still cooling down ->
        # fallback excludes occupied gpu-a and selects only cooling-down gpu-b.
        clock_value[0] = 135.0
        selector.record_failure(
            "gpu-b", configured["gpu-b"].canonical_ray_address, cooldown_seconds=30.0
        )
        fallback = selector.select_candidates(("gpu-a", "gpu-b"), configured, max_candidates=2)
        assert [c.target.key for c in fallback] == ["gpu-b"]
        assert fallback[0].is_probe is False

        # Once gpu-b's cooldown also expires and its probe slot is claimed, a third caller
        # sees both active targets probing and raises TargetPoolUnavailableError.
        clock_value[0] = 165.0
        # Keep gpu-a probe occupied by renewing it first.
        selector.record_failure(
            "gpu-a", configured["gpu-a"].canonical_ray_address, cooldown_seconds=1.0
        )
        clock_value[0] = 167.0
        claimed = selector.select_candidates(("gpu-a", "gpu-b"), configured, max_candidates=2)
        assert {c.target.key for c in claimed} == {"gpu-a", "gpu-b"}
        assert all(c.is_probe for c in claimed)
        with pytest.raises(TargetPoolUnavailableError):
            selector.select_candidates(("gpu-a", "gpu-b"), configured, max_candidates=2)


@pytest.mark.django_db
class TestPublicRayJobRunnerPreSubmitFailover:
    """Verify transparent same-attempt failover and strict boundaries in RayJobRunner.submit()."""

    def test_public_submit_fails_over_on_pre_submit_ping_and_upload_errors_same_attempt(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
            "TARGET_FAILOVER_COOLDOWN_SECONDS": 60.0,
            "TARGET_FAILOVER_MAX_CANDIDATES": 4,
            "TARGET_FAILOVER_BUDGET_SECONDS": 15.0,
        }
        runner = RayJobRunner(cluster_address="http://legacy-default:8265")
        execution = _create_claimed_pooled_execution(task_id="pub-failover-1")

        client_calls: list[tuple[str, str | None]] = []
        submitted_targets: list[tuple[str, str]] = []

        class _UploadFailClient:
            def _upload_working_dir_if_needed(self, _spec: dict[str, Any]) -> None:
                raise RuntimeError("Request failed with status code 503: Service Unavailable.")

            def _upload_py_modules_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def submit_job(self, **_kwargs: Any) -> str:
                raise AssertionError("submit_job must not be called after upload 503")

        class _HealthyClient:
            def __init__(self, address: str) -> None:
                self._address = address

            def _upload_working_dir_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def _upload_py_modules_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def submit_job(self, **kwargs: Any) -> str:
                submitted_targets.append((self._address, kwargs["submission_id"]))
                return str(kwargs["submission_id"])

        def fake_get_client(
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            assert ray_address is not None
            client_calls.append((ray_address, target_key))
            if target_key == "gpu-a":
                raise ConnectionRefusedError("gpu-a refused")
            if target_key == "gpu-b":
                return _UploadFailClient()
            return _HealthyClient(ray_address)

        monkeypatch.setattr(runner, "_get_client", fake_get_client)

        handle = runner.submit(execution, "testproject.tasks.add_numbers", (1, 2), {})

        # Tried gpu-a (ping refused) -> gpu-b (upload 503) -> succeeded on gpu-backup in attempt #1!
        assert [tk for _, tk in client_calls] == ["gpu-a", "gpu-b", "gpu-backup"]
        assert handle.ray_target_key == "gpu-backup"
        assert handle.ray_address == "https://ray-gpu-backup.internal:8265"
        assert len(submitted_targets) == 1
        assert submitted_targets[0][0] == "https://ray-gpu-backup.internal:8265"

        execution.refresh_from_db()
        assert execution.attempt_number == 1
        assert execution.execution_generation == 1
        assert execution.ray_target_key == "gpu-backup"
        assert execution.ray_address == "https://ray-gpu-backup.internal:8265"
        assert execution.ray_job_id == handle.ray_job_id
        assert execution.ray_job_request_reference is not None

        # Both gpu-a and gpu-b are now in cooldown; next task skips straight to gpu-backup!
        client_calls.clear()
        execution2 = _create_claimed_pooled_execution(task_id="pub-failover-2")
        handle2 = runner.submit(execution2, "testproject.tasks.add_numbers", (1, 2), {})
        assert [tk for _, tk in client_calls] == ["gpu-backup"]
        assert handle2.ray_target_key == "gpu-backup"

    def test_public_submit_never_fails_over_after_request_started(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
        }
        runner = RayJobRunner(cluster_address="http://legacy-default:8265")
        execution = _create_claimed_pooled_execution(task_id="pub-uncertain-1")

        client_calls: list[str | None] = []

        class _UncertainSubmitClient:
            def _upload_working_dir_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def _upload_py_modules_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def submit_job(self, **_kwargs: Any) -> str:
                raise TimeoutError("timed out waiting for submit_job response")

        def fake_get_client(
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            client_calls.append(target_key)
            return _UncertainSubmitClient()

        monkeypatch.setattr(runner, "_get_client", fake_get_client)

        with pytest.raises(RayJobSubmissionUncertainError):
            runner.submit(execution, "testproject.tasks.add_numbers", (1, 2), {})

        # Strictly stayed on gpu-a; NEVER touched gpu-b or released gpu-a reservation.
        assert client_calls == ["gpu-a"]
        execution.refresh_from_db()
        assert execution.ray_target_key == "gpu-a"
        assert execution.ray_address == "https://ray-gpu-a.internal:8265"
        assert execution.ray_job_id is not None

    def test_public_submit_does_not_fail_over_on_ssl_or_auth_errors(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
        }
        runner = RayJobRunner(cluster_address="http://legacy-default:8265")
        execution = _create_claimed_pooled_execution(task_id="pub-ssl-no-failover")
        client_calls: list[str | None] = []

        def fake_get_client(
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            client_calls.append(target_key)
            raise requests.exceptions.SSLError("certificate verify failed")

        monkeypatch.setattr(runner, "_get_client", fake_get_client)

        with pytest.raises(requests.exceptions.SSLError):
            runner.submit(execution, "testproject.tasks.add_numbers", (1, 2), {})

        assert client_calls == ["gpu-a"]
        execution.refresh_from_db()
        assert execution.ray_target_key is None
        assert execution.ray_job_id is None
        assert execution.ray_address is None
        assert (
            get_default_target_pool_selector().is_in_cooldown(
                "gpu-a", "https://ray-gpu-a.internal:8265"
            )
            is False
        )

    def test_public_submit_does_not_fail_over_when_real_ray_client_wraps_ssl_error(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ray.dashboard.modules.dashboard_sdk import SubmissionClient

        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
        }
        seen_addresses: list[str] = []

        def fake_do_request(self: Any, *_args: Any, **_kwargs: Any) -> Any:
            seen_addresses.append(str(getattr(self, "_address", "")))
            raise requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED")

        monkeypatch.setattr(SubmissionClient, "_do_request", fake_do_request)

        runner = RayJobRunner(cluster_address="http://legacy-default:8265")
        execution = _create_claimed_pooled_execution(task_id="pub-wrapped-ssl-no-failover")

        with pytest.raises(ConnectionError) as exc_info:
            runner.submit(execution, "testproject.tasks.add_numbers", (1, 2), {})

        assert isinstance(exc_info.value.__context__, requests.exceptions.SSLError)
        assert seen_addresses == ["https://ray-gpu-a.internal:8265"]
        execution.refresh_from_db()
        assert execution.ray_target_key is None
        assert execution.ray_job_id is None
        assert execution.ray_address is None
        assert (
            get_default_target_pool_selector().is_in_cooldown(
                "gpu-a", "https://ray-gpu-a.internal:8265"
            )
            is False
        )

    def test_draining_target_remains_usable_for_status_cancel_and_logs(
        self,
        settings: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "TARGETS": _pool_targets(),
        }
        runner = RayJobRunner(cluster_address="http://legacy-default:8265")
        seen_clients: list[tuple[str, str | None]] = []

        class _DrainingControlClient:
            def get_job_info(self, _job_id: str) -> Any:
                return SimpleNamespace(status="RUNNING", message=None, metadata={})

            def stop_job(self, _job_id: str) -> bool:
                return True

            def get_job_logs(self, _job_id: str) -> str:
                return "draining job log"

        def fake_get_client(
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            assert ray_address is not None
            seen_clients.append((ray_address, target_key))
            return _DrainingControlClient()

        monkeypatch.setattr(runner, "_get_client", fake_get_client)
        handle = SubmissionHandle(
            ray_job_id="rq2_draining_job",
            ray_address="https://ray-gpu-draining.internal:8265",
            submitted_at=datetime.now(UTC),
            ray_target_key="gpu-draining",
        )

        assert runner.get_status(handle).status is JobStatus.RUNNING
        assert runner.cancel(handle) is True
        assert runner.get_logs(handle) == "draining job log"
        assert seen_clients == [
            ("https://ray-gpu-draining.internal:8265", "gpu-draining"),
            ("https://ray-gpu-draining.internal:8265", "gpu-draining"),
            ("https://ray-gpu-draining.internal:8265", "gpu-draining"),
        ]

    def test_public_submit_respects_failover_budget_and_skips_mid_failover_draining_target(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        targets = _pool_targets()
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": targets,
            "TARGET_FAILOVER_BUDGET_SECONDS": 15.0,
        }
        runner = RayJobRunner(cluster_address="http://legacy-default:8265")
        execution = _create_claimed_pooled_execution(task_id="pub-mid-drain")
        client_calls: list[str | None] = []

        class _OkClient:
            def _upload_working_dir_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def _upload_py_modules_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def submit_job(self, **kwargs: Any) -> str:
                return str(kwargs["submission_id"])

        def fake_get_client(
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            client_calls.append(target_key)
            if target_key == "gpu-a":
                # Simulate operator flipping gpu-b to draining while gpu-a fails.
                settings.DJANGO_RAY = {
                    **settings.DJANGO_RAY,
                    "TARGETS": {
                        **targets,
                        "gpu-b": {**targets["gpu-b"], "STATE": "draining"},
                    },
                }
                raise ConnectionRefusedError("gpu-a down")
            return _OkClient()

        monkeypatch.setattr(runner, "_get_client", fake_get_client)

        handle = runner.submit(execution, "testproject.tasks.add_numbers", (1, 2), {})
        # Skipped gpu-b (now draining) and succeeded on gpu-backup.
        assert client_calls == ["gpu-a", "gpu-backup"]
        assert handle.ray_target_key == "gpu-backup"

    def test_public_submit_stops_failover_when_budget_is_exhausted(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import django_ray.runner.ray_job as ray_job_module

        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
            "TARGET_FAILOVER_BUDGET_SECONDS": 1.0,
        }
        runner = RayJobRunner(cluster_address="http://legacy-default:8265")
        execution = _create_claimed_pooled_execution(task_id="pub-budget-exhausted")
        clock_ticks = iter([100.0, 102.0, 103.0])
        monkeypatch.setattr(ray_job_module.time, "monotonic", lambda: next(clock_ticks))
        client_calls: list[str | None] = []

        def fake_get_client(
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            client_calls.append(target_key)
            raise TimeoutError("connect timed out")

        monkeypatch.setattr(runner, "_get_client", fake_get_client)

        with pytest.raises(TimeoutError, match="connect timed out"):
            runner.submit(execution, "testproject.tasks.add_numbers", (1, 2), {})

        assert client_calls == ["gpu-a"]
        execution.refresh_from_db()
        assert execution.ray_job_id is None
        assert execution.ray_target_key is None

    def test_cached_job_client_verify_connection_evicts_and_fails_over_on_dead_head(
        self,
        settings: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import django_ray.runner.ray_job as ray_job_module

        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "TARGETS": _pool_targets(),
        }
        ping_fails = [False]
        closed = []

        class _CachedFakeClient:
            _client_ray_version = "2.60.1"

            def __init__(self) -> None:
                self._session = SimpleNamespace(close=lambda: closed.append(True))

            def _check_connection_and_version(self, **_kwargs: Any) -> None:
                if ping_fails[0]:
                    raise ConnectionRefusedError("cached head died")

        fake_client = _CachedFakeClient()
        pool_key = ray_job_module._job_client_pool_key(
            "https://ray-gpu-a.internal:8265",
            isolated=True,
            header_fp=(),
            verify_fp=("bool", True),
        )
        ray_job_module._JOB_CLIENT_POOL[pool_key] = fake_client

        # Healthy verify_connection=True reuses the cached warm client.
        reused = ray_job_module._address_pinned_job_client(
            "https://ray-gpu-a.internal:8265",
            target_key="gpu-a",
            verify_connection=True,
        )
        assert reused is fake_client

        # Once the head dies, verify_connection=True raises BEFORE submit_job and evicts cache!
        ping_fails[0] = True
        with pytest.raises(ConnectionRefusedError, match="cached head died"):
            ray_job_module._address_pinned_job_client(
                "https://ray-gpu-a.internal:8265",
                target_key="gpu-a",
                verify_connection=True,
            )
        assert pool_key not in ray_job_module._JOB_CLIENT_POOL
        assert closed == [True]


class _FakeWorkerCommand:
    """Minimal worker command harness exercising real DB reservation/release paths."""

    def __init__(self, *, worker_id: str = "worker-failover-1") -> None:
        self.worker_id = worker_id
        self.lease_identity = None
        self.lease_ownership_lost = False
        self.shutdown_requested = False
        self.active_tasks: dict[int, str] = {}
        self.active_task_identities: dict[int, tuple[int, int]] = {}
        self.failures: list[dict[str, Any]] = []
        self.confirmation_losses: list[dict[str, Any]] = []
        self.mismatches: list[dict[str, Any]] = []
        self.messages: list[str] = []
        self.stdout = SimpleNamespace(write=lambda msg: self.messages.append(str(msg)))
        self.style = SimpleNamespace(
            WARNING=lambda text: text,
            SUCCESS=lambda text: text,
            ERROR=lambda text: text,
        )

    def _fenced_persist_submission_tracking(
        self,
        task: RayTaskExecution,
        handle: SubmissionHandle,
        *,
        expected_worker_id: str | None,
        expected_attempt_number: int,
        expected_execution_generation: int,
        expected_ray_job_id: str | None,
    ) -> bool:
        from django_ray.worker.dispatcher import persist_submission_tracking

        return persist_submission_tracking(
            self,
            task,
            handle,
            expected_worker_id=expected_worker_id,
            expected_attempt_number=expected_attempt_number,
            expected_execution_generation=expected_execution_generation,
            expected_ray_job_id=expected_ray_job_id,
        )

    def _fenced_handle_task_failure(self, task: RayTaskExecution, **kwargs: Any) -> None:
        self.failures.append({"task_pk": task.pk, **kwargs})

    def _handle_ray_job_confirmation_loss(
        self,
        task: RayTaskExecution,
        _runner: Any,
        handle: SubmissionHandle,
        **kwargs: Any,
    ) -> None:
        self.confirmation_losses.append({"task_pk": task.pk, "handle": handle, **kwargs})

    def _handle_mismatched_ray_job_submission(
        self,
        task: RayTaskExecution,
        _runner: Any,
        reserved_handle: SubmissionHandle,
        handle: SubmissionHandle,
        **kwargs: Any,
    ) -> None:
        self.mismatches.append(
            {
                "task_pk": task.pk,
                "reserved": reserved_handle,
                "returned": handle,
                **kwargs,
            }
        )


@pytest.mark.django_db
class TestWorkerSubmitTaskToRayFailover:
    """Verify worker submit_task_to_ray() pre-submit failover and safety fences."""

    def test_worker_fails_over_same_attempt_and_skips_cooled_down_target(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
            "TARGET_FAILOVER_COOLDOWN_SECONDS": 60.0,
            "TARGET_FAILOVER_MAX_CANDIDATES": 4,
            "TARGET_FAILOVER_BUDGET_SECONDS": 15.0,
        }
        client_calls: list[str | None] = []

        class _OkClient:
            def _upload_working_dir_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def _upload_py_modules_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def submit_job(self, **kwargs: Any) -> str:
                return str(kwargs["submission_id"])

        def fake_get_client(
            self: RayJobRunner,
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            client_calls.append(target_key)
            if target_key == "gpu-a":
                raise ConnectionRefusedError("gpu-a refused")
            return _OkClient()

        monkeypatch.setattr(RayJobRunner, "_get_client", fake_get_client)

        cmd = _FakeWorkerCommand()
        task1 = _create_claimed_pooled_execution(task_id="worker-failover-1")
        submit_task_to_ray(cmd, task1)

        assert client_calls == ["gpu-a", "gpu-b"]
        assert cmd.failures == []
        assert cmd.confirmation_losses == []
        task1.refresh_from_db()
        assert task1.attempt_number == 1
        assert task1.execution_generation == 1
        assert task1.ray_target_key == "gpu-b"
        assert task1.ray_address == "https://ray-gpu-b.internal:8265"
        assert task1.ray_job_id is not None
        assert cmd.active_tasks[task1.pk] == task1.ray_job_id

        # Second task skips cooled-down gpu-a straight to gpu-b (zero connect attempt to gpu-a).
        client_calls.clear()
        task2 = _create_claimed_pooled_execution(task_id="worker-failover-2")
        submit_task_to_ray(cmd, task2)
        assert client_calls == ["gpu-b"]
        task2.refresh_from_db()
        assert task2.ray_target_key == "gpu-b"

    def test_worker_retains_original_target_on_uncertain_submit_job(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
        }
        client_calls: list[str | None] = []

        class _UncertainClient:
            def _upload_working_dir_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def _upload_py_modules_if_needed(self, _spec: dict[str, Any]) -> None:
                return None

            def submit_job(self, **_kwargs: Any) -> str:
                raise ConnectionResetError("connection dropped after sending submit_job")

        def fake_get_client(
            self: RayJobRunner,
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            client_calls.append(target_key)
            return _UncertainClient()

        monkeypatch.setattr(RayJobRunner, "_get_client", fake_get_client)

        cmd = _FakeWorkerCommand()
        task = _create_claimed_pooled_execution(task_id="worker-uncertain-1")
        submit_task_to_ray(cmd, task)

        assert client_calls == ["gpu-a"]
        assert cmd.failures == []
        assert cmd.confirmation_losses == []
        task.refresh_from_db()
        assert task.ray_target_key == "gpu-a"
        assert task.ray_address == "https://ray-gpu-a.internal:8265"
        assert task.ray_job_id is not None

    def test_worker_all_targets_down_reports_retryable_failure_and_clears_reservation(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
            "TARGET_FAILOVER_COOLDOWN_SECONDS": 60.0,
        }
        client_calls: list[str | None] = []

        def fake_get_client(
            self: RayJobRunner,
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            client_calls.append(target_key)
            raise ConnectionRefusedError(f"{target_key} unreachable")

        monkeypatch.setattr(RayJobRunner, "_get_client", fake_get_client)

        cmd = _FakeWorkerCommand()
        task = _create_claimed_pooled_execution(
            task_id="worker-all-down-1",
            pool_json='["gpu-a","gpu-b"]',
        )
        submit_task_to_ray(cmd, task)

        assert client_calls == ["gpu-a", "gpu-b"]
        assert len(cmd.failures) == 1
        assert cmd.failures[0]["retryable"] is None
        assert "unreachable" in cmd.failures[0]["error_message"]
        task.refresh_from_db()
        assert task.ray_target_key is None
        assert task.ray_job_id is None
        assert task.ray_address is None
        assert task.pk not in cmd.active_tasks

    def test_worker_stops_failover_if_reservation_release_fails_due_to_cancellation(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
        }
        client_calls: list[str | None] = []

        def fake_get_client(
            self: RayJobRunner,
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            client_calls.append(target_key)
            # Simulate cancellation arriving while candidate 0's ping is in flight.
            RayTaskExecution.objects.filter(task_id="worker-cancel-race-1").update(
                state=TaskState.CANCELLING
            )
            raise ConnectionRefusedError("gpu-a refused")

        monkeypatch.setattr(RayJobRunner, "_get_client", fake_get_client)

        cmd = _FakeWorkerCommand()
        task = _create_claimed_pooled_execution(task_id="worker-cancel-race-1")
        submit_task_to_ray(cmd, task)

        # Must NOT touch gpu-b when releasing gpu-a failed the exact-state CAS!
        assert client_calls == ["gpu-a"]
        assert len(cmd.confirmation_losses) == 1
        assert cmd.failures == []

    def test_worker_stops_failover_cleanly_on_graceful_shutdown(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
        }
        cmd = _FakeWorkerCommand()
        client_calls: list[str | None] = []

        def fake_get_client(
            self: RayJobRunner,
            ray_address: str | None = None,
            *,
            target_key: str | None = None,
        ) -> Any:
            client_calls.append(target_key)
            cmd.shutdown_requested = True
            raise ConnectionRefusedError("gpu-a refused")

        monkeypatch.setattr(RayJobRunner, "_get_client", fake_get_client)

        task = _create_claimed_pooled_execution(task_id="worker-shutdown-mid-failover")
        submit_task_to_ray(cmd, task)

        # Stopped cleanly after releasing gpu-a; no failure recorded so shutdown handoff requeues.
        assert client_calls == ["gpu-a"]
        assert cmd.failures == []
        assert cmd.confirmation_losses == []
        task.refresh_from_db()
        assert task.ray_job_id is None
        assert task.ray_target_key is None
        assert task.ray_address is None

    def test_worker_does_not_fail_over_on_nonretryable_snapshot_or_configuration_error(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
        }
        cmd = _FakeWorkerCommand()

        def fake_submit_durable(self: RayJobRunner, **_kwargs: Any) -> SubmissionHandle:
            raise RuntimeEnvSnapshotError("invalid local working_dir")

        monkeypatch.setattr(RayJobRunner, "submit_durable", fake_submit_durable)

        task = _create_claimed_pooled_execution(task_id="worker-snapshot-err")
        submit_task_to_ray(cmd, task)

        assert len(cmd.failures) == 1
        assert cmd.failures[0]["retryable"] is False
        task.refresh_from_db()
        assert task.ray_job_id is None
        assert task.ray_target_key is None

        # All-draining pool fails closed as non-retryable CONFIGURATION before reservation.
        cmd2 = _FakeWorkerCommand()
        draining_task = _create_claimed_pooled_execution(
            task_id="worker-all-draining",
            pool_json='["gpu-draining"]',
        )
        submit_task_to_ray(cmd2, draining_task)
        assert len(cmd2.failures) == 1
        assert cmd2.failures[0]["retryable"] is False
        assert "configuration" in cmd2.failures[0]["error_message"]

    def test_worker_and_public_report_retryable_unavailability_when_probe_occupied(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy-default:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": _pool_targets(),
        }
        selector = get_default_target_pool_selector()
        configured = parse_targets_config(settings.DJANGO_RAY)
        # Put gpu-a into an already-expired cooldown and claim its single-flight probe slot.
        import time as _t

        selector.record_failure(
            "gpu-a",
            configured["gpu-a"].canonical_ray_address,
            cooldown_seconds=1.0,
            now=_t.monotonic() - 10.0,
        )
        claimed = selector.select_candidates(("gpu-a",), configured, claim_probe=True)
        assert claimed[0].is_probe is True

        # Ensure RayJobRunner never contacts gpu-a while the probe is occupied.
        monkeypatch.setattr(
            RayJobRunner,
            "_get_client",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not stampede")),
        )

        # Public submit raises retryable TargetPoolUnavailableError without reserving row.
        runner = RayJobRunner(cluster_address="http://legacy-default:8265")
        pub_task = _create_claimed_pooled_execution(
            task_id="pub-probe-occupied",
            pool_json='["gpu-a"]',
        )
        with pytest.raises(TargetPoolUnavailableError):
            runner.submit(pub_task, "testproject.tasks.add_numbers", (1, 2), {})
        pub_task.refresh_from_db()
        assert pub_task.ray_job_id is None
        assert pub_task.ray_target_key is None

        # Worker submit records a RETRYABLE failure (retryable=None), not CONFIGURATION.
        cmd = _FakeWorkerCommand()
        worker_task = _create_claimed_pooled_execution(
            task_id="worker-probe-occupied",
            pool_json='["gpu-a"]',
        )
        submit_task_to_ray(cmd, worker_task)
        assert len(cmd.failures) == 1
        assert cmd.failures[0]["retryable"] is None
        assert cmd.failures[0]["exception_type"] == "TargetPoolUnavailableError"
        worker_task.refresh_from_db()
        assert worker_task.ray_job_id is None
        assert worker_task.ray_target_key is None
