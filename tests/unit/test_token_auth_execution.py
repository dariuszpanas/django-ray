"""Unit tests for Ray token authentication hardening and target auth settings."""

from __future__ import annotations

import io
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests
from django.core.exceptions import ImproperlyConfigured

import django_ray.runner.ray_job as ray_job_module
from django_ray.conf.targets import (
    RayTargetHttpPolicy,
    TargetAuthTokenError,
    TargetHttpPolicyAmbiguityError,
    format_ray_authentication_error,
    is_ray_authentication_error,
    parse_targets_config,
    read_target_auth_token_file,
    resolve_target_http_policy,
)
from django_ray.management.commands.django_ray_worker import Command
from django_ray.management.diagnostics import render_console_diagnostic
from django_ray.models import RayTaskExecution, TaskState
from django_ray.observability import _address_pinned_log_stream, _address_pinned_state_client
from django_ray.redaction import redact_text
from django_ray.runner.base import JobStatus, SubmissionHandle
from django_ray.runner.cancellation import CancellationOutcomeStatus
from django_ray.runner.errors import RayJobSubmissionUncertainError
from django_ray.runner.ray_job import RayJobRunner, clear_job_client_cache
from django_ray.runner.target_pool import (
    clear_target_pool_state,
    is_failover_eligible_pre_submit_error,
)
from django_ray.runtime.runtime_env import normalize_runtime_env
from django_ray.runtime.serialization import serialize_args
from django_ray.worker.dispatcher import (
    check_ray_connection,
    init_cluster_ray,
    init_local_ray,
    initialize_ray_execution,
    reconnect_ray,
    submit_task_to_ray,
)


def _empty_runtime_env_fields() -> dict[str, str]:
    snapshot = normalize_runtime_env({})
    return {
        "runtime_env_json": snapshot.serialized,
        "runtime_env_hash": snapshot.digest,
    }


def _http_error(status_code: int, text: str = "denied") -> requests.exceptions.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    response._content = text.encode("utf-8")
    return requests.exceptions.HTTPError(f"{status_code} {text}", response=response)


def _ray_auth_error(status_code: int = 403) -> Exception:
    from ray.exceptions import AuthenticationError

    if status_code == 401:
        return AuthenticationError(
            "Authentication required: missing token\n\nSet RAY_AUTH_TOKEN or ~/.ray/auth_token."
        )
    if status_code == 403:
        return AuthenticationError("Authentication failed: invalid token\n\nCheck RAY_AUTH_TOKEN.")
    return AuthenticationError("Generic auth failure mentioning token secret123")


class TestTargetAuthTokenConfigAndFileLoading:
    """Validate AUTH_TOKEN and AUTH_TOKEN_PATH settings, redaction, and rotation."""

    def test_auth_token_folds_bearer_header_and_hides_from_repr(self) -> None:
        secret = "tok-super-secret-value-987654"
        config = {
            "TARGETS": {
                "eu": {
                    "RAY_ADDRESS": "https://ray-eu.internal:8265",
                    "AUTH_TOKEN": secret,
                    "HEADERS": {"X-Tenant": "eu"},
                }
            }
        }
        parsed = parse_targets_config(config)
        target = parsed["eu"]

        assert secret not in repr(target)
        assert secret not in repr(target.http_policy)
        headers = target.http_policy.headers_dict()
        assert headers == {"X-Tenant": "eu", "Authorization": f"Bearer {secret}"}
        assert target.http_policy.pool_fingerprint() == (
            (("authorization", f"Bearer {secret}"), ("x-tenant", "eu")),
            ("bool", True),
        )

    def test_auth_token_path_reads_strips_and_hot_rotates_on_disk(self, tmp_path: Path) -> None:
        token_file = tmp_path / "ray-token"
        token_file.write_text("  first-token-v1\r\n", encoding="utf-8")

        config = {
            "TARGETS": {
                "gpu": {
                    "RAY_ADDRESS": "https://ray-gpu.internal:8265",
                    "AUTH_TOKEN_PATH": str(token_file),
                    "HEADERS": {"X-Region": "us"},
                }
            }
        }
        parsed = parse_targets_config(config)
        policy = parsed["gpu"].http_policy

        assert "first-token-v1" not in repr(parsed["gpu"])
        assert "first-token-v1" not in repr(policy)
        assert policy.headers_dict() == {
            "X-Region": "us",
            "Authorization": "Bearer first-token-v1",
        }
        assert policy.pool_fingerprint() == (
            (("x-region", "us"),),
            ("bool", True),
            ("auth_token_path", str(token_file)),
        )

        # Rotate the token file on disk and verify immediate pickup without restart.
        token_file.write_text("rotated-token-v2\n", encoding="utf-8")
        assert policy.headers_dict() == {
            "X-Region": "us",
            "Authorization": "Bearer rotated-token-v2",
        }

    def test_shared_address_conflicting_auth_token_path_fails_closed(self, tmp_path: Path) -> None:
        config = {
            "TARGETS": {
                "a": {
                    "RAY_ADDRESS": "https://shared.internal:8265",
                    "AUTH_TOKEN_PATH": str(tmp_path / "tok-a"),
                },
                "b": {
                    "RAY_ADDRESS": "https://shared.internal:8265",
                    "AUTH_TOKEN_PATH": str(tmp_path / "tok-b"),
                },
            }
        }
        with pytest.raises(TargetHttpPolicyAmbiguityError):
            resolve_target_http_policy(config, address="https://shared.internal:8265")

    @pytest.mark.parametrize(
        "bad_spec",
        [
            {"RAY_ADDRESS": "https://ray.internal:8265", "AUTH_TOKEN": ""},
            {"RAY_ADDRESS": "https://ray.internal:8265", "AUTH_TOKEN": 123},
            {"RAY_ADDRESS": "https://ray.internal:8265", "AUTH_TOKEN": "has space"},
            {"RAY_ADDRESS": "https://ray.internal:8265", "AUTH_TOKEN": "line\nbreak"},
            {"RAY_ADDRESS": "https://ray.internal:8265", "AUTH_TOKEN": "x" * 9000},
            {"RAY_ADDRESS": "https://ray.internal:8265", "AUTH_TOKEN_PATH": ""},
            {"RAY_ADDRESS": "https://ray.internal:8265", "AUTH_TOKEN_PATH": "   "},
            {"RAY_ADDRESS": "https://ray.internal:8265", "AUTH_TOKEN_PATH": 123},
            {"RAY_ADDRESS": "https://ray.internal:8265", "AUTH_TOKEN_PATH": "/bad\x00path"},
            {"RAY_ADDRESS": "https://ray.internal:8265", "AUTH_TOKEN_PATH": "/bad\npath"},
            {
                "RAY_ADDRESS": "https://ray.internal:8265",
                "AUTH_TOKEN": "tok-a",
                "AUTH_TOKEN_PATH": "/var/run/ray/token",
            },
            {
                "RAY_ADDRESS": "https://ray.internal:8265",
                "AUTH_TOKEN": "tok-a",
                "HEADERS": {"authorization": "Bearer tok-b"},
            },
            {
                "RAY_ADDRESS": "https://ray.internal:8265",
                "AUTH_TOKEN_PATH": "/var/run/ray/token",
                "HEADERS": {"Authorization": "Bearer tok-b"},
            },
        ],
    )
    def test_invalid_auth_token_configurations_rejected_without_leaking_values(
        self,
        bad_spec: dict[str, Any],
    ) -> None:
        with pytest.raises(ImproperlyConfigured) as exc_info:
            parse_targets_config({"TARGETS": {"primary": bad_spec}})
        msg = str(exc_info.value)
        assert "tok-a" not in msg
        assert "tok-b" not in msg
        assert "has space" not in msg

    def test_read_target_auth_token_file_errors_are_secret_free_and_unredacted(
        self,
        tmp_path: Path,
    ) -> None:
        missing = tmp_path / "missing-secret-file"
        with pytest.raises(TargetAuthTokenError) as missing_exc:
            read_target_auth_token_file(str(missing), target_key="primary")
        assert str(missing) not in str(missing_exc.value)
        assert redact_text(str(missing_exc.value)) == str(missing_exc.value)

        oversized = tmp_path / "huge"
        oversized.write_bytes(b"a" * (16 * 1024 + 5))
        with pytest.raises(TargetAuthTokenError) as oversized_exc:
            read_target_auth_token_file(str(oversized), target_key="primary")
        assert redact_text(str(oversized_exc.value)) == str(oversized_exc.value)

        bad_utf8 = tmp_path / "bad-utf8"
        bad_utf8.write_bytes(b"\xff\xfe\x00")
        with pytest.raises(TargetAuthTokenError) as utf8_exc:
            read_target_auth_token_file(str(bad_utf8), target_key="primary")
        assert redact_text(str(utf8_exc.value)) == str(utf8_exc.value)

        empty_file = tmp_path / "empty"
        empty_file.write_text("  \r\n\t ", encoding="utf-8")
        with pytest.raises(TargetAuthTokenError) as empty_exc:
            read_target_auth_token_file(str(empty_file), target_key="primary")
        assert redact_text(str(empty_exc.value)) == str(empty_exc.value)

        bad_chars = tmp_path / "bad-chars"
        bad_chars.write_text("secret-part1 secret-part2\n", encoding="utf-8")
        with pytest.raises(TargetAuthTokenError) as chars_exc:
            read_target_auth_token_file(str(bad_chars), target_key="primary")
        assert "secret-part1" not in str(chars_exc.value)
        assert redact_text(str(chars_exc.value)) == str(chars_exc.value)


class TestAuthErrorClassificationAndFormatting:
    """Verify 401/403 detection, chain walking, redaction survival, and non-failover."""

    def test_detects_direct_and_wrapped_auth_errors_and_rejects_non_auth(self) -> None:
        auth_401 = _ray_auth_error(401)
        auth_403 = _ray_auth_error(403)
        wrapped_cause = RuntimeError("outer")
        wrapped_cause.__cause__ = auth_403
        wrapped_ctx = ConnectionError("wrapper")
        wrapped_ctx.__context__ = auth_401
        wrapped_arg = RuntimeError(auth_403)
        token_file_err = TargetAuthTokenError("Ray target auth file could not be read")

        for exc in (
            auth_401,
            auth_403,
            wrapped_cause,
            wrapped_ctx,
            wrapped_arg,
            _http_error(401),
            _http_error(403),
            token_file_err,
        ):
            assert is_ray_authentication_error(exc) is True
            assert is_failover_eligible_pre_submit_error(exc) is False

        for non_auth in (
            _http_error(404),
            _http_error(503),
            ConnectionRefusedError("refused"),
            ValueError("bad"),
        ):
            assert is_ray_authentication_error(non_auth) is False

    def test_formatted_diagnostics_never_collapse_to_redacted_or_leak_secrets(self) -> None:
        # Raw Ray AuthenticationError messages contain "token" and collapse under redact_text.
        raw_403 = _ray_auth_error(403)
        assert redact_text(str(raw_403)) == "[REDACTED]"

        from ray.exceptions import AuthenticationError

        diag_401 = format_ray_authentication_error(_ray_auth_error(401))
        diag_401_v261 = format_ray_authentication_error(
            AuthenticationError(
                "Token authentication is enabled on this client, but it has no token "
                "or the cluster has token authentication disabled. To connect to a "
                "cluster with token authentication, run `ray get-auth-token`."
            )
        )
        diag_403 = format_ray_authentication_error(raw_403, target_key="eu-west")
        diag_http_401 = format_ray_authentication_error(_http_error(401, "secret-token-xyz"))
        diag_http_403 = format_ray_authentication_error(_http_error(403, "secret-token-xyz"))
        diag_generic = format_ray_authentication_error(_ray_auth_error(0))
        diag_file = format_ray_authentication_error(
            TargetAuthTokenError("Ray target auth file could not be read for target 'eu-west'")
        )

        assert "HTTP 401" in diag_401
        assert "HTTP 401" in diag_401_v261
        assert "HTTP 403" in diag_403 and "'eu-west'" in diag_403
        assert "HTTP 401" in diag_http_401 and "secret-token-xyz" not in diag_http_401
        assert "HTTP 403" in diag_http_403 and "secret-token-xyz" not in diag_http_403
        assert "secret123" not in diag_generic
        assert diag_file == "Ray target auth file could not be read for target 'eu-west'"

        for diag in (
            diag_401,
            diag_401_v261,
            diag_403,
            diag_http_401,
            diag_http_403,
            diag_generic,
            diag_file,
        ):
            assert redact_text(diag) == diag
            assert render_console_diagnostic(diag) == diag

    def test_isolated_clients_skip_ambient_token_raise_without_authorization_header(
        self,
        settings: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ray.dashboard.modules import dashboard_sdk
        from ray.dashboard.modules.dashboard_sdk import SubmissionClient
        from ray.exceptions import AuthenticationError

        def _strict_261_auth_headers(user_headers: dict[str, str]) -> dict[str, str]:
            if any(key.lower() == "authorization" for key in user_headers):
                return {}
            raise AuthenticationError(
                "Token authentication is enabled on this client, but it has no token "
                "or the cluster has token authentication disabled."
            )

        settings.DJANGO_RAY = {
            **getattr(settings, "DJANGO_RAY", {}),
            "TARGETS": {
                "disabled-cluster": {
                    "RAY_ADDRESS": "https://disabled.internal:8265",
                    "HEADERS": {},
                },
                "proxy-header-cluster": {
                    "RAY_ADDRESS": "https://proxy.internal:8265",
                    "HEADERS": {"X-Ray-Authorization": "Bearer proxy-secret"},
                },
            },
        }
        monkeypatch.setattr(
            dashboard_sdk,
            "get_auth_headers_if_auth_enabled",
            _strict_261_auth_headers,
        )
        monkeypatch.setattr(
            SubmissionClient,
            "_check_connection_and_version",
            lambda self, **_kwargs: None,
        )
        clear_job_client_cache()
        try:
            job_empty = ray_job_module._address_pinned_job_client(
                "https://disabled.internal:8265",
                target_key="disabled-cluster",
                use_cache=False,
            )
            job_proxy = ray_job_module._address_pinned_job_client(
                "https://proxy.internal:8265",
                target_key="proxy-header-cluster",
                use_cache=False,
            )
            state_empty = _address_pinned_state_client(
                "https://disabled.internal:8265",
                target_key="disabled-cluster",
            )
            state_proxy = _address_pinned_state_client(
                "https://proxy.internal:8265",
                target_key="proxy-header-cluster",
            )

            assert job_empty._headers == {}
            assert job_proxy._headers == {"X-Ray-Authorization": "Bearer proxy-secret"}
            assert state_empty._headers == {"Content-Type": "application/json"}
            assert state_proxy._headers == {
                "X-Ray-Authorization": "Bearer proxy-secret",
                "Content-Type": "application/json",
            }
        finally:
            clear_job_client_cache()


@pytest.mark.django_db
class TestRayJobRunnerAuthHardening:
    """Verify client eviction, non-uncertain 401/403 handling, and hot token rotation."""

    @pytest.fixture(autouse=True)
    def _clean_state(self) -> Any:
        clear_job_client_cache()
        clear_target_pool_state()
        yield
        clear_job_client_cache()
        clear_target_pool_state()

    def test_submit_job_auth_error_evicts_client_and_is_not_wrapped_as_uncertain(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://127.0.0.1:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
        }
        execution = RayTaskExecution.objects.create(
            task_id="auth-403-submit-job",
            callable_path="testproject.tasks.add_numbers",
            queue_name="default",
            state=TaskState.RUNNING,
            claimed_by_worker="worker-auth",
            args_json=serialize_args([1, 2]),
            kwargs_json=serialize_args({}),
            **_empty_runtime_env_fields(),
            attempt_number=1,
            execution_generation=1,
        )
        runner = RayJobRunner(cluster_address="http://127.0.0.1:8265")
        evicted: list[Any] = []
        fake_client = MagicMock()
        fake_client._address = "http://127.0.0.1:8265"
        fake_client._upload_working_dir_if_needed.return_value = None
        fake_client._upload_py_modules_if_needed.return_value = None
        fake_client.submit_job.side_effect = _ray_auth_error(403)

        monkeypatch.setattr(runner, "_get_client", lambda *_a, **_kw: fake_client)
        monkeypatch.setattr(ray_job_module, "_evict_job_client", lambda c: evicted.append(c))

        with pytest.raises(Exception) as exc_info:
            runner.submit(execution, "testproject.tasks.add_numbers", (1, 2), {})

        assert not isinstance(exc_info.value, RayJobSubmissionUncertainError)
        assert is_ray_authentication_error(exc_info.value)
        assert evicted == [fake_client]
        execution.refresh_from_db()
        assert execution.ray_job_id is None
        assert execution.ray_job_request_reference is None

    def test_pre_submit_upload_auth_error_evicts_client(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://127.0.0.1:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
        }
        execution = RayTaskExecution.objects.create(
            task_id="auth-401-upload",
            callable_path="testproject.tasks.add_numbers",
            queue_name="default",
            state=TaskState.RUNNING,
            claimed_by_worker="worker-auth",
            args_json=serialize_args([1, 2]),
            kwargs_json=serialize_args({}),
            **_empty_runtime_env_fields(),
            attempt_number=1,
            execution_generation=1,
        )
        runner = RayJobRunner(cluster_address="http://127.0.0.1:8265")
        evicted: list[Any] = []
        fake_client = MagicMock()
        fake_client._address = "http://127.0.0.1:8265"
        fake_client._upload_working_dir_if_needed.side_effect = _ray_auth_error(401)

        monkeypatch.setattr(runner, "_get_client", lambda *_a, **_kw: fake_client)
        monkeypatch.setattr(ray_job_module, "_evict_job_client", lambda c: evicted.append(c))

        with pytest.raises(Exception) as exc_info:
            runner.submit(execution, "testproject.tasks.add_numbers", (1, 2), {})

        assert is_ray_authentication_error(exc_info.value)
        assert evicted == [fake_client]

    def test_status_cancel_and_logs_evict_client_and_format_auth_errors(
        self,
        settings: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://127.0.0.1:8265",
        }
        runner = RayJobRunner(cluster_address="http://127.0.0.1:8265")
        handle = SubmissionHandle(
            ray_job_id="rq2_auth_test",
            ray_address="http://127.0.0.1:8265",
            submitted_at=datetime.now(UTC),
            ray_target_key="primary",
        )
        evicted: list[Any] = []
        fake_client = MagicMock()
        fake_client.get_job_info.side_effect = _ray_auth_error(403)
        fake_client.stop_job.side_effect = _ray_auth_error(401)
        fake_client.get_job_logs.side_effect = _ray_auth_error(403)

        monkeypatch.setattr(runner, "_get_client", lambda *_a, **_kw: fake_client)
        monkeypatch.setattr(ray_job_module, "_evict_job_client", lambda c: evicted.append(c))

        info = runner.get_status(handle)
        assert info.status == JobStatus.UNKNOWN
        assert info.message is not None
        assert "HTTP 403" in info.message
        assert redact_text(info.message) == info.message

        cancel_outcome = runner.cancel_prepared_with_status(handle, fake_client)
        assert cancel_outcome.status == CancellationOutcomeStatus.INDETERMINATE
        assert cancel_outcome.message is not None
        assert "HTTP 401" in cancel_outcome.message
        assert redact_text(cancel_outcome.message) == cancel_outcome.message

        assert runner.get_logs(handle) is None
        assert evicted == [fake_client, fake_client, fake_client]

        # prepare_cancellation() auth error is also formatted cleanly.
        monkeypatch.setattr(
            runner,
            "prepare_cancellation",
            lambda _h: (_ for _ in ()).throw(_ray_auth_error(403)),
        )
        prep_outcome = runner.cancel_with_status(handle)
        assert prep_outcome.status == CancellationOutcomeStatus.INDETERMINATE
        assert prep_outcome.message is not None
        assert "HTTP 403" in prep_outcome.message
        assert redact_text(prep_outcome.message) == prep_outcome.message

    def test_job_client_rotates_immediately_when_auth_token_path_updates(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ray.dashboard.modules.dashboard_sdk import SubmissionClient

        token_file = tmp_path / "mounted-token"
        token_file.write_text("token-gen-1\n", encoding="utf-8")
        monkeypatch.setenv("RAY_AUTH_MODE", "token")
        monkeypatch.setenv("RAY_AUTH_TOKEN", "wrong-ambient-token")

        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "https://ray-rot.internal:8265",
            "TARGETS": {
                "rot": {
                    "RAY_ADDRESS": "https://ray-rot.internal:8265",
                    "AUTH_TOKEN_PATH": str(token_file),
                }
            },
        }
        seen_headers: list[dict[str, str]] = []

        def fake_version_check(self: Any, *_a: Any, **_kw: Any) -> None:
            seen_headers.append(dict(getattr(self, "_headers", {}) or {}))

        monkeypatch.setattr(SubmissionClient, "_check_connection_and_version", fake_version_check)

        client1 = ray_job_module._address_pinned_job_client(
            "https://ray-rot.internal:8265",
            target_key="rot",
        )
        assert client1._headers == {"Authorization": "Bearer token-gen-1"}

        token_file.write_text("token-gen-2\n", encoding="utf-8")
        client2 = ray_job_module._address_pinned_job_client(
            "https://ray-rot.internal:8265",
            target_key="rot",
        )
        assert client2 is not client1
        assert client2._headers == {"Authorization": "Bearer token-gen-2"}
        assert seen_headers == [
            {"Authorization": "Bearer token-gen-1"},
            {"Authorization": "Bearer token-gen-2"},
        ]


class TestObservabilityAuthTokenIntegration:
    """Verify State API and Log API honor AUTH_TOKEN / AUTH_TOKEN_PATH and sanitize 401/403."""

    def test_state_client_and_log_stream_use_target_auth_token_and_handle_401(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ray.util.state import api as state_api
        from ray.util.state.exception import RayStateApiException

        token_file = tmp_path / "obs-token"
        token_file.write_text("obs-secret-123\n", encoding="utf-8")
        settings.DJANGO_RAY = {
            "TARGETS": {
                "obs": {
                    "RAY_ADDRESS": "https://ray-obs.internal:8265",
                    "AUTH_TOKEN_PATH": str(token_file),
                }
            }
        }
        client = _address_pinned_state_client("https://ray-obs.internal:8265", target_key="obs")
        assert client._headers["Authorization"] == "Bearer obs-secret-123"
        assert client._headers["Content-Type"] == "application/json"

        class _FakeResponse:
            status_code = 403
            text = "Forbidden: invalid token secret-echo"

            def __enter__(self) -> _FakeResponse:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

        monkeypatch.setattr(state_api.requests, "get", lambda *_a, **_kw: _FakeResponse())
        stream = _address_pinned_log_stream(
            "https://ray-obs.internal:8265",
            task_id="abc",
            tail=10,
            suffix="out",
            timeout=5,
            headers={"Authorization": "Bearer obs-secret-123"},
        )
        with pytest.raises(RayStateApiException) as exc_info:
            list(stream)
        assert "HTTP 403" in str(exc_info.value)
        assert "secret-echo" not in str(exc_info.value)
        assert redact_text(str(exc_info.value)) == str(exc_info.value)


@pytest.mark.django_db
class TestWorkerAuthHardeningAndDiagnostics:
    """Verify non-burning Ray Job auth handoff, backoff, and Ray Core/Client diagnostics."""

    @pytest.mark.parametrize("use_cli", [False, True], ids=["settings", "cli"])
    def test_ray_job_worker_defers_and_backs_off_without_burning_attempts(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        use_cli: bool,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_core" if use_cli else "ray_job",
            "RAY_ADDRESS": "http://127.0.0.1:8265",
            "MAX_TASK_ATTEMPTS": 3,
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
        }
        out = io.StringIO()
        cmd = Command(stdout=out, stderr=io.StringIO())
        now = 100.0
        monkeypatch.setattr(
            "django_ray.management.commands.django_ray_worker.time",
            SimpleNamespace(monotonic=lambda: now, time=lambda: now),
        )
        monkeypatch.setattr(ray_job_module, "_RUNTIME_TRUSTED_RAY_ADDRESSES", set())
        monkeypatch.setattr(cmd, "setup_signal_handlers", lambda: None)
        monkeypatch.setattr(cmd, "_initialize_ray_execution", lambda: None)
        monkeypatch.setattr(cmd, "run_loop", lambda **kwargs: None)
        monkeypatch.setattr(cmd, "shutdown", lambda: None)
        parser = cmd.create_parser("django", "django_ray_worker")
        cmd.handle(**vars(parser.parse_args(["--ray-job"] if use_cli else [])))
        assert cmd._active_worker_family() == "ray_job"
        initial_delay = cmd._ray_job_auth_backoff_delay

        task1 = RayTaskExecution.objects.create(
            task_id="auth-no-burn-1",
            callable_path="testproject.tasks.add_numbers",
            queue_name="default",
            state=TaskState.QUEUED,
            args_json=serialize_args([2, 3]),
            kwargs_json=serialize_args({}),
            **_empty_runtime_env_fields(),
            attempt_number=1,
            execution_generation=1,
        )
        task2 = RayTaskExecution.objects.create(
            task_id="auth-no-burn-2",
            callable_path="testproject.tasks.add_numbers",
            queue_name="default",
            state=TaskState.QUEUED,
            args_json=serialize_args([4, 5]),
            kwargs_json=serialize_args({}),
            **_empty_runtime_env_fields(),
            attempt_number=1,
            execution_generation=1,
        )

        submit_calls = 0

        def fake_submit_durable(self: Any, **_kw: Any) -> Any:
            nonlocal submit_calls
            submit_calls += 1
            raise _http_error(403)

        monkeypatch.setattr(RayJobRunner, "submit_durable", fake_submit_durable)

        # Claim batch of 2: task1 hits 403 -> hands off + activates backoff; task2 handed off immediately.
        claimed = cmd.claim_and_process_tasks(["default"], concurrency=2)
        assert claimed == 2
        assert submit_calls == 1
        assert cmd._is_ray_job_auth_claim_ready() is False
        assert cmd._ray_job_auth_backoff_until == now + initial_delay
        assert cmd._ray_job_auth_backoff_delay > initial_delay

        for task in (task1, task2):
            task.refresh_from_db()
            assert task.state == TaskState.QUEUED
            assert task.attempt_number == 1
            assert task.ray_job_id is None
            assert task.ray_job_request_reference is None
            assert task.claimed_by_worker is None

        rendered = out.getvalue()
        assert "Ray cluster authentication failed" in rendered
        assert "HTTP 403" in rendered
        assert "[REDACTED]" not in rendered

        # Queue deadlines still apply while submissions are paused.
        RayTaskExecution.objects.filter(pk=task2.pk).update(queue_deadline_at=datetime.now(UTC))
        cmd.expiry_sweep_interval = 1.0
        now += 1.0
        assert cmd.claim_and_process_tasks(["default"], concurrency=2) == 1
        task2.refresh_from_db()
        assert task2.state == TaskState.EXPIRED
        now = cmd._ray_job_auth_backoff_until - 0.01
        assert cmd.claim_and_process_tasks(["default"], concurrency=2) == 0
        assert submit_calls == 1
        task1.refresh_from_db()
        assert task1.execution_generation == 2

        # The first successful submission at the deadline resets the exponential delay.
        now = cmd._ray_job_auth_backoff_until
        assert cmd._is_ray_job_auth_claim_ready() is True

        def fake_submit_ok(self: Any, task_execution: Any, **_kw: Any) -> SubmissionHandle:
            return self.submission_handle(task_execution)

        monkeypatch.setattr(RayJobRunner, "submit_durable", fake_submit_ok)
        assert cmd.claim_and_process_tasks(["default"], concurrency=1) == 1
        task1.refresh_from_db()
        assert task1.state == TaskState.RUNNING
        assert task1.ray_job_id is not None
        assert task1.attempt_number == 1
        assert cmd._ray_job_auth_backoff_until == 0.0
        assert cmd._ray_job_auth_backoff_delay == initial_delay

    def test_pooled_submit_auth_error_hands_off_and_stub_falls_back_to_clean_diagnostic(
        self,
        settings: Any,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings.DJANGO_RAY = {
            "RUNNER": "ray_job",
            "RAY_ADDRESS": "http://legacy:8265",
            "INPUT_STORAGE_BACKEND": "filesystem",
            "INPUT_STORAGE_FILESYSTEM_PATH": str(tmp_path / "inputs"),
            "TARGETS": {
                "gpu-a": {
                    "RAY_ADDRESS": "https://ray-gpu-a.internal:8265",
                    "AUTH_TOKEN": "bad-token-secret",
                }
            },
        }
        out = io.StringIO()
        cmd = Command(stdout=out, stderr=io.StringIO())
        cmd.execution_mode, _ = cmd._get_default_execution_mode(settings.DJANGO_RAY)
        cmd._create_lease("default")

        task = RayTaskExecution.objects.create(
            task_id="pooled-auth-no-burn",
            callable_path="testproject.tasks.add_numbers",
            queue_name="default",
            state=TaskState.RUNNING,
            claimed_by_worker=cmd.worker_id,
            ray_target_pool='["gpu-a"]',
            args_json=serialize_args([1, 2]),
            kwargs_json=serialize_args({}),
            **_empty_runtime_env_fields(),
            attempt_number=1,
            execution_generation=1,
        )
        monkeypatch.setattr(
            RayJobRunner,
            "_get_client",
            lambda *_a, **_kw: (_ for _ in ()).throw(_ray_auth_error(401)),
        )

        submit_task_to_ray(cmd, task)
        task.refresh_from_db()
        assert task.state == TaskState.QUEUED
        assert task.attempt_number == 1
        assert task.ray_job_id is None
        assert "HTTP 401" in out.getvalue()
        assert "bad-token-secret" not in out.getvalue()

        # Minimal stub command without _handoff_unsubmitted_task receives clean unredacted failure.
        failures: list[dict[str, Any]] = []
        stub_task = RayTaskExecution.objects.create(
            task_id="stub-auth-fallback",
            callable_path="testproject.tasks.add_numbers",
            queue_name="default",
            state=TaskState.RUNNING,
            claimed_by_worker=cmd.worker_id,
            args_json=serialize_args([1, 2]),
            kwargs_json=serialize_args({}),
            **_empty_runtime_env_fields(),
            attempt_number=1,
            execution_generation=1,
        )
        stub = SimpleNamespace(
            worker_id=cmd.worker_id,
            lease_identity=cmd.lease_identity,
            lease_ownership_lost=False,
            active_tasks={},
            active_task_identities={},
            stdout=io.StringIO(),
            style=cmd.style,
            _fenced_persist_submission_tracking=cmd._fenced_persist_submission_tracking,
            _lock_authoritative_leases=cmd._lock_authoritative_leases,
            _explicit_protocol_range=cmd._explicit_protocol_range,
            _authoritative_task_owner=cmd._authoritative_task_owner,
            _fenced_handle_task_failure=lambda _t, **kw: failures.append(kw),
        )
        submit_task_to_ray(stub, stub_task)
        assert len(failures) == 1
        assert "HTTP 401" in failures[0]["error_message"]
        assert redact_text(failures[0]["error_message"]) == failures[0]["error_message"]

    def test_ray_client_timeout_and_local_readonly_home_produce_actionable_diagnostics(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import ray

        out = io.StringIO()
        cmd = Command(stdout=out, stderr=io.StringIO())
        cmd._ray_init_timeout = 0.05

        monkeypatch.setattr(ray, "is_initialized", lambda: False)
        monkeypatch.setattr(
            "django_ray.worker.dispatcher._call_ray_init_with_timeout",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                TimeoutError("Ray init timed out after 0.05s")
            ),
        )
        with pytest.raises(TimeoutError) as client_exc:
            init_cluster_ray(cmd, "ray://127.0.0.1:10001")
        assert "RAY_AUTH_MODE" in str(client_exc.value)
        assert redact_text(str(client_exc.value)) == str(client_exc.value)

        # Direct GCS timeout preserves base timeout without Ray Client hint.
        with pytest.raises(TimeoutError) as gcs_exc:
            init_cluster_ray(cmd, "127.0.0.1:6379")
        assert "RAY_AUTH_MODE" not in str(gcs_exc.value)

        # --local PermissionError on ~/.ray yields actionable non-redacted hint.
        monkeypatch.setattr(
            ray,
            "init",
            lambda **_kw: (_ for _ in ()).throw(
                PermissionError(13, "Permission denied", "/nonexistent/.ray/auth_token")
            ),
        )
        with pytest.raises(PermissionError) as perm_exc:
            init_local_ray(cmd)
        assert "~/.ray" in str(perm_exc.value)
        assert redact_text(str(perm_exc.value)) == str(perm_exc.value)

        # Unrelated PermissionError is re-raised untouched.
        monkeypatch.setattr(
            ray,
            "init",
            lambda **_kw: (_ for _ in ()).throw(PermissionError(13, "Permission denied", "/tmp/x")),
        )
        with pytest.raises(PermissionError) as other_perm:
            init_local_ray(cmd)
        assert "~/.ray" not in str(other_perm.value)

    def test_ray_core_init_and_reconnect_format_authentication_errors_without_redacting(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import ray

        out = io.StringIO()
        cmd = Command(stdout=out, stderr=io.StringIO())
        cmd.execution_mode = "cluster"
        cmd.cluster_address = "127.0.0.1:6379"
        monkeypatch.setattr(
            cmd,
            "_init_cluster_ray",
            lambda _addr: (_ for _ in ()).throw(_ray_auth_error(403)),
        )
        initialize_ray_execution(cmd)
        assert "Ray cluster authentication failed" in out.getvalue()
        assert "[REDACTED]" not in out.getvalue()

        # check_ray_connection + reconnect_ray also keep auth errors unredacted.
        out2 = io.StringIO()
        cmd2 = Command(stdout=out2, stderr=io.StringIO())
        cmd2.execution_mode = "cluster"
        cmd2.cluster_address = "127.0.0.1:6379"
        monkeypatch.setattr(ray, "is_initialized", lambda: True)
        monkeypatch.setattr(
            cmd2,
            "_get_ray_cluster_resources_with_timeout",
            lambda **_kw: (_ for _ in ()).throw(_ray_auth_error(403)),
        )
        monkeypatch.setattr(cmd2, "_reconnect_ray", lambda: None)
        check_ray_connection(cmd2)
        assert "Ray cluster authentication failed" in out2.getvalue()
        assert "[REDACTED]" not in out2.getvalue()

        out3 = io.StringIO()
        cmd3 = Command(stdout=out3, stderr=io.StringIO())
        cmd3.execution_mode = "cluster"
        cmd3.cluster_address = "127.0.0.1:6379"
        monkeypatch.setattr(ray, "is_initialized", lambda: False)
        monkeypatch.setattr(cmd3, "_wait_for_reconnect_delay", lambda *_a, **_kw: (0.0, 0.0))
        monkeypatch.setattr(cmd3, "_maybe_renew_lease_during_reconnect", lambda **_kw: (0.0, 0.0))
        monkeypatch.setattr(
            cmd3,
            "_init_cluster_ray",
            lambda _addr: (_ for _ in ()).throw(_ray_auth_error(401)),
        )
        reconnect_ray(cmd3)
        assert "HTTP 401" in out3.getvalue()
        assert "[REDACTED]" not in out3.getvalue()


def test_ray_target_http_policy_repr_and_defaults() -> None:
    policy = RayTargetHttpPolicy(
        target_key="p",
        headers=(("Authorization", "Bearer top-secret"),),
        tls_verify=True,
        auth_token_path="/run/secrets/ray-auth",
    )
    assert "top-secret" not in repr(policy)
    assert os.sep not in repr(policy)
