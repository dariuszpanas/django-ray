"""Unit tests for named DJANGO_RAY['TARGETS'] config and isolated HTTP policy (#700)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured

from django_ray.conf.settings import check_django_ray_settings, validate_settings
from django_ray.conf.targets import (
    TargetHttpPolicyAmbiguityError,
    canonical_target_address,
    get_target_config,
    iter_target_trusted_addresses,
    parse_targets_config,
    resolve_target_http_policy,
)
from django_ray.observability import (
    WorkflowObservabilityError,
    _address_pinned_state_client,
    get_ray_task_logs,
    get_ray_task_state,
)
from django_ray.runner.ray_job import (
    RayJobRunner,
    _address_pinned_job_client,
    clear_job_client_cache,
    get_trusted_ray_addresses,
    validate_trusted_ray_address,
)


def test_parse_targets_config_valid_multi_cluster_and_redacts_headers_from_repr(
    tmp_path: Path,
) -> None:
    ca_bundle = str(tmp_path / "cluster-a-ca.pem")
    config: dict[str, Any] = {
        "RAY_ADDRESS": "auto",
        "TARGETS": {
            "primary-k8s": {
                "RAY_ADDRESS": "https://ray-a.internal:8265",
                "DASHBOARD_URL": "https://dashboard-a.example.com/",
                "STATE_API_ADDRESS": "https://state-a.internal:8265",
                "HEADERS": {
                    "Authorization": "Bearer super-secret-token-a",
                    "X-Cluster-Tenant": "team-a",
                },
                "TLS_VERIFY": ca_bundle,
                "WEIGHT": 80,
                "PRIORITY": 0,
                "STATE": "active",
            },
            "gpu-headless": {
                "RAY_ADDRESS": "http://10.0.2.15:8265",
                "DASHBOARD_URL": None,
                "WEIGHT": 20,
                "PRIORITY": 10,
                "STATE": "draining",
            },
            "ray-client-only": {
                "RAY_ADDRESS": "ray://ray-c.internal:10001",
                "HEADERS": None,
                "TLS_VERIFY": False,
            },
            "host-port-target": {
                "RAY_ADDRESS": "ray-d.internal:6379",
                "STATE_API_ADDRESS": "http://ray-d.internal:8265",
            },
            "auto-target": {
                "RAY_ADDRESS": "auto",
            },
        },
    }
    validate_settings(config)
    parsed = parse_targets_config(config)
    assert set(parsed) == {
        "primary-k8s",
        "gpu-headless",
        "ray-client-only",
        "host-port-target",
        "auto-target",
    }

    primary = parsed["primary-k8s"]
    assert primary.canonical_ray_address == "https://ray-a.internal:8265"
    assert primary.dashboard_url == "https://dashboard-a.example.com"
    assert primary.effective_state_api_address == "https://state-a.internal:8265"
    assert primary.tls_verify == ca_bundle
    assert primary.weight == 80
    assert primary.priority == 0
    assert primary.state == "active"
    assert primary.http_policy.headers_dict() == {
        "Authorization": "Bearer super-secret-token-a",
        "X-Cluster-Tenant": "team-a",
    }
    assert "super-secret-token-a" not in repr(primary)
    assert "super-secret-token-a" not in repr(primary.http_policy)

    headless = parsed["gpu-headless"]
    assert headless.dashboard_url is None
    assert headless.effective_state_api_address == "http://10.0.2.15:8265"
    assert headless.state == "draining"

    client_only = parsed["ray-client-only"]
    assert client_only.effective_state_api_address is None
    assert client_only.http_policy.headers_dict() == {}
    assert client_only.tls_verify is False

    assert parsed["host-port-target"].canonical_ray_address == "ray-d.internal:6379"
    assert parsed["auto-target"].canonical_ray_address == "auto"

    assert get_target_config(config, "primary-k8s") == primary
    assert get_target_config(config, "") is None
    assert get_target_config(config, "unknown") is None
    assert list(iter_target_trusted_addresses(config)) == [
        "https://ray-a.internal:8265",
        "https://state-a.internal:8265",
        "http://10.0.2.15:8265",
        "ray://ray-c.internal:10001",
        "ray-d.internal:6379",
        "http://ray-d.internal:8265",
        "auto",
    ]
    assert canonical_target_address("https://RAY-A.INTERNAL:8265/") == "https://ray-a.internal:8265"
    assert canonical_target_address("http://[::1]:8265/") == "http://[::1]:8265"
    assert canonical_target_address("bad uri") is None


@pytest.mark.parametrize(
    "targets_value",
    [
        "not-a-mapping",
        {"UPPERCASE": {"RAY_ADDRESS": "http://ray-a:8265"}},
        {"-leading-dash": {"RAY_ADDRESS": "http://ray-a:8265"}},
        {"a" * 65: {"RAY_ADDRESS": "http://ray-a:8265"}},
        {"bad": "not-a-dict"},
        {"bad": {}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "HEADER": {}}},
        {"bad": {"RAY_ADDRESS": ""}},
        {"bad": {"RAY_ADDRESS": "http://user:pass@ray-a:8265"}},
        {"bad": {"RAY_ADDRESS": "ftp://ray-a:8265"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265?q=1"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265/../secret"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265/a\\b"}},
        {"bad": {"RAY_ADDRESS": "http://:8265"}},
        {"bad": {"RAY_ADDRESS": "ray://ray-a:10001/path"}},
        {"bad": {"RAY_ADDRESS": "ray-a"}},
        {"bad": {"RAY_ADDRESS": "ray-a:99999"}},
        {"bad": {"RAY_ADDRESS": "[::1]:8265/extra"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:99999"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "DASHBOARD_URL": 123}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "DASHBOARD_URL": "ray://ray-a:10001"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "DASHBOARD_URL": "https://:8265"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "DASHBOARD_URL": "https://u:p@dash.local"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "DASHBOARD_URL": "https://dash.local?x=1"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "DASHBOARD_URL": "https://dash.local/a/../b"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "DASHBOARD_URL": "https://dash.local/..\\a"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "STATE_API_ADDRESS": "ray://ray-a:10001"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "STATE_API_ADDRESS": "http://ray-a:99999"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "HEADERS": ["not-a-map"]}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "HEADERS": {"Bad Header": "v"}}},
        {
            "bad": {
                "RAY_ADDRESS": "http://ray-a:8265",
                "HEADERS": {"Authorization": "Bearer a", "authorization": "Bearer b"},
            }
        },
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "HEADERS": {"X-Test": "bad\r\nInject: 1"}}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "HEADERS": {"X-Test": 123}}},
        {
            "bad": {
                "RAY_ADDRESS": "http://ray-a:8265",
                "HEADERS": {f"X-H-{i}": "v" for i in range(65)},
            }
        },
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "TLS_VERIFY": 1}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "TLS_VERIFY": "   "}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "TLS_VERIFY": "/etc/ca.pem\x00"}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "WEIGHT": True}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "WEIGHT": 0}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "WEIGHT": 10001}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "PRIORITY": False}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "PRIORITY": 101}},
        {"bad": {"RAY_ADDRESS": "http://ray-a:8265", "STATE": "paused"}},
    ],
)
def test_validate_targets_config_rejects_invalid_entries(targets_value: Any) -> None:
    with pytest.raises(ImproperlyConfigured):
        validate_settings({"RAY_ADDRESS": "auto", "TARGETS": targets_value})


def test_system_check_warns_when_named_target_disables_tls_verify(settings: Any) -> None:
    assert parse_targets_config(None) == {}
    assert resolve_target_http_policy({"TARGETS": {}}, address=None) is None
    assert (
        resolve_target_http_policy(
            {"TARGETS": {"a": {"RAY_ADDRESS": "http://ray-a:8265"}}},
            address="bad uri",
        )
        is None
    )
    settings.DJANGO_RAY = {
        "RAY_ADDRESS": "auto",
        "RESULT_STORAGE_BACKEND": "filesystem",
        "RESULT_STORAGE_FILESYSTEM_PATH": "/tmp/results",
        "TARGETS": {
            "verified-a": {"RAY_ADDRESS": "https://ray-a:8265", "TLS_VERIFY": True},
            "unverified-b": {"RAY_ADDRESS": "https://ray-b:8265", "TLS_VERIFY": False},
        },
    }
    checks = check_django_ray_settings()
    w004 = [msg for msg in checks if msg.id == "django_ray.W004"]
    assert len(w004) == 1
    assert "unverified-b" in w004[0].msg
    assert "verified-a" not in w004[0].msg

    settings.DJANGO_RAY["TARGETS"]["unverified-b"]["TLS_VERIFY"] = True
    assert [msg for msg in check_django_ray_settings() if msg.id == "django_ray.W004"] == []


def test_resolve_target_http_policy_fails_closed_on_conflicting_shared_address() -> None:
    conflicting = {
        "TARGETS": {
            "cluster-a": {
                "RAY_ADDRESS": "https://shared-ray:8265",
                "HEADERS": {"Authorization": "Bearer token-a"},
            },
            "cluster-b": {
                "RAY_ADDRESS": "https://shared-ray:8265",
                "HEADERS": {"Authorization": "Bearer token-b"},
            },
        }
    }
    with pytest.raises(TargetHttpPolicyAmbiguityError, match="cluster-a, cluster-b"):
        resolve_target_http_policy(conflicting, address="https://shared-ray:8265")

    # Explicit target_key disambiguates cleanly.
    policy_a = resolve_target_http_policy(conflicting, target_key="cluster-a")
    assert policy_a is not None
    assert policy_a.headers_dict() == {"Authorization": "Bearer token-a"}

    # Unknown explicit target_key fails closed.
    with pytest.raises(ImproperlyConfigured, match="unknown Ray target"):
        resolve_target_http_policy(conflicting, target_key="missing")
    with pytest.raises(ImproperlyConfigured, match="unknown Ray target"):
        resolve_target_http_policy({}, target_key="missing")

    # Identical policies on the same address resolve without error.
    identical = {
        "TARGETS": {
            "alias-1": {
                "RAY_ADDRESS": "https://shared-ray:8265",
                "HEADERS": {"X-Shared": "same"},
                "TLS_VERIFY": True,
            },
            "alias-2": {
                "RAY_ADDRESS": "https://shared-ray:8265",
                "HEADERS": {"x-shared": "same"},
                "TLS_VERIFY": True,
            },
        }
    }
    resolved = resolve_target_http_policy(identical, address="https://shared-ray:8265")
    assert resolved is not None
    assert resolved.pool_fingerprint() == (
        (("x-shared", "same"),),
        ("bool", True),
    )

    # Unmatched address returns None (legacy single-cluster mode).
    assert resolve_target_http_policy(identical, address="https://other:8265") is None


def test_trusted_ray_addresses_include_named_targets(settings: Any) -> None:
    settings.DJANGO_RAY = {
        "RAY_ADDRESS": "http://primary:8265",
        "TARGETS": {
            "eu-west": {
                "RAY_ADDRESS": "https://ray-eu.internal:8265/",
                "STATE_API_ADDRESS": "https://state-eu.internal:8265/",
            }
        },
    }
    trusted = get_trusted_ray_addresses()
    expected_addresses = {
        "http://primary:8265",
        "https://ray-eu.internal:8265",
        "https://state-eu.internal:8265",
    }
    assert isinstance(trusted, frozenset)
    assert expected_addresses.issubset(trusted)
    assert validate_trusted_ray_address("https://ray-eu.internal:8265") == (
        "https://ray-eu.internal:8265"
    )


def test_job_client_isolates_per_target_headers_tls_and_pool_without_ambient_bleed(
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from ray.dashboard.modules import dashboard_sdk
    from ray.job_submission import JobSubmissionClient

    ca_a = tmp_path / "ca-a.pem"
    ca_a.write_text("dummy", encoding="utf-8")
    ca_b = tmp_path / "ca-b.pem"
    ca_b.write_text("dummy", encoding="utf-8")

    settings.DJANGO_RAY = {
        "RAY_ADDRESS": "https://legacy-single:8265",
        "TARGETS": {
            "cluster-a": {
                "RAY_ADDRESS": "https://ray-a.internal:8265",
                "HEADERS": {"Authorization": "Bearer token-a", "X-Cluster": "a"},
                "TLS_VERIFY": str(ca_a),
            },
            "cluster-b": {
                "RAY_ADDRESS": "https://ray-b.internal:8265",
                "HEADERS": {},
                "TLS_VERIFY": str(ca_b),
            },
        },
    }

    # Simulate an active process-global Ray ambient token (e.g. RAY_AUTH_MODE=token).
    monkeypatch.setattr(
        dashboard_sdk,
        "get_auth_headers_if_auth_enabled",
        lambda user_headers=None: (
            {}
            if user_headers and any(k.lower() == "authorization" for k in user_headers)
            else {"Authorization": "Bearer ambient-leaked-token"}
        ),
    )
    monkeypatch.setattr(
        JobSubmissionClient,
        "_check_connection_and_version",
        lambda self, **_kwargs: None,
    )
    clear_job_client_cache()
    try:
        # Force SSL context creation not to fail on dummy PEM contents.
        monkeypatch.setattr(
            dashboard_sdk.ssl,
            "create_default_context",
            lambda **_kwargs: object(),
        )
        # Allow pooling in this test by restoring module check on _check_connection_and_version.
        client_a = _address_pinned_job_client("https://ray-a.internal:8265", use_cache=False)
        client_b = _address_pinned_job_client("https://ray-b.internal:8265", use_cache=False)
        client_legacy = _address_pinned_job_client("https://legacy-single:8265", use_cache=False)

        assert client_a._headers == {"Authorization": "Bearer token-a", "X-Cluster": "a"}
        assert client_a._verify == str(ca_a)

        # Target B explicitly declared HEADERS={} -> MUST NOT inherit ambient token or token-a.
        assert client_b._headers == {}
        assert client_b._verify == str(ca_b)

        # Legacy unnamed target preserves ambient token behavior for backward compatibility.
        assert client_legacy._headers == {"Authorization": "Bearer ambient-leaked-token"}
        assert client_legacy._verify is True

        # Pool keys isolate distinct header/TLS combinations on the same URL.
        c1 = _address_pinned_job_client(
            "https://ray-a.internal:8265",
            headers={"Authorization": "Bearer tok-1"},
            tls_verify=True,
            use_cache=True,
        )
        c2 = _address_pinned_job_client(
            "https://ray-a.internal:8265",
            headers={"Authorization": "Bearer tok-2"},
            tls_verify=True,
            use_cache=True,
        )
        c3 = _address_pinned_job_client(
            "https://ray-a.internal:8265",
            headers={"Authorization": "Bearer tok-1"},
            tls_verify=False,
            use_cache=True,
        )
        assert c1 is not c2
        assert c1 is not c3
        assert c1._headers == {"Authorization": "Bearer tok-1"}
        assert c2._headers == {"Authorization": "Bearer tok-2"}
        assert c3._verify is False

        # RayJobRunner._get_client threads target_key cleanly.
        runner = RayJobRunner(cluster_address="https://ray-a.internal:8265")
        via_runner = runner._get_client("https://ray-a.internal:8265", target_key="cluster-a")
        assert via_runner._headers == {"Authorization": "Bearer token-a", "X-Cluster": "a"}
        assert via_runner._verify == str(ca_a)
    finally:
        clear_job_client_cache()


def test_state_and_log_apis_isolate_per_target_headers_and_tls(
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from ray.dashboard.modules import dashboard_sdk
    from ray.util.state import api as state_api

    ca_a = tmp_path / "state-ca-a.pem"
    ca_a.write_text("dummy", encoding="utf-8")
    settings.DJANGO_RAY = {
        "RAY_ADDRESS": "https://legacy-single:8265",
        "RAY_STATE_API_ADDRESS": "https://legacy-single:8265",
        "TARGETS": {
            "cluster-a": {
                "RAY_ADDRESS": "https://ray-a.internal:8265",
                "HEADERS": {"Authorization": "Bearer state-token-a"},
                "TLS_VERIFY": str(ca_a),
            },
            "cluster-b": {
                "RAY_ADDRESS": "https://ray-b.internal:8265",
                "HEADERS": {},
                "TLS_VERIFY": False,
            },
            "ray-only": {
                "RAY_ADDRESS": "ray://ray-only.internal:10001",
            },
        },
    }

    monkeypatch.setattr(
        dashboard_sdk,
        "get_auth_headers_if_auth_enabled",
        lambda user_headers=None: (
            {}
            if user_headers and any(k.lower() == "authorization" for k in user_headers)
            else {"Authorization": "Bearer ambient-state-token"}
        ),
    )
    monkeypatch.setattr(
        dashboard_sdk.ssl,
        "create_default_context",
        lambda **_kwargs: object(),
    )

    state_client_a = _address_pinned_state_client(
        "https://ray-a.internal:8265",
        target_key="cluster-a",
    )
    state_client_b = _address_pinned_state_client(
        "https://ray-b.internal:8265",
        target_key="cluster-b",
    )
    state_client_legacy = _address_pinned_state_client("https://legacy-single:8265")

    assert state_client_a._headers == {
        "Authorization": "Bearer state-token-a",
        "Content-Type": "application/json",
    }
    assert state_client_a._verify == str(ca_a)

    # Target B gets Content-Type only — ZERO ambient token bleed.
    assert state_client_b._headers == {"Content-Type": "application/json"}
    assert state_client_b._verify is False

    # Legacy unnamed target keeps ambient token behavior.
    assert state_client_legacy._headers == {
        "Content-Type": "application/json",
        "Authorization": "Bearer ambient-state-token",
    }

    # get_ray_task_state resolves effective_state_api_address from target_key.
    captured_get_calls: list[tuple[str, dict[str, str], Any]] = []

    def fake_state_get(self: Any, resource: Any, task_id: str, options: Any, **_kw: Any) -> list:
        del resource, options
        captured_get_calls.append((self._address, dict(self._headers), self._verify))
        return [{"task_id": task_id, "state": "FINISHED"}]

    monkeypatch.setattr(state_api.StateApiClient, "get", fake_state_get)
    result = get_ray_task_state("abc123", target_key="cluster-a")
    assert result == [{"task_id": "abc123", "state": "FINISHED"}]
    assert captured_get_calls == [
        (
            "https://ray-a.internal:8265",
            {"Authorization": "Bearer state-token-a", "Content-Type": "application/json"},
            str(ca_a),
        )
    ]

    # get_ray_task_logs isolates headers and TLS verify per target.
    log_requests: list[tuple[str, dict[str, Any]]] = []

    class _FakeResponse:
        status_code = 200
        text = ""

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def iter_content(self, chunk_size: int | None = None) -> list[bytes]:
            del chunk_size
            return [b"line\n"]

    def fake_requests_get(url: str, **kwargs: Any) -> _FakeResponse:
        log_requests.append((url, kwargs))
        return _FakeResponse()

    monkeypatch.setattr(state_api.requests, "get", fake_requests_get)
    logs_a = get_ray_task_logs("abc123", target_key="cluster-a")
    logs_b = get_ray_task_logs("abc123", target_key="cluster-b")
    assert logs_a == {"out": "line\n", "err": "line\n"}
    assert logs_b == {"out": "line\n", "err": "line\n"}
    assert len(log_requests) == 4
    assert log_requests[0][0].startswith("https://ray-a.internal:8265/api/v0/logs/file?")
    assert log_requests[0][1]["headers"] == {"Authorization": "Bearer state-token-a"}
    assert log_requests[0][1]["verify"] == str(ca_a)
    assert log_requests[2][0].startswith("https://ray-b.internal:8265/api/v0/logs/file?")
    assert log_requests[2][1]["headers"] == {}
    assert log_requests[2][1]["verify"] is False

    # Unknown target_key, non-HTTP target without STATE_API_ADDRESS, or
    # mismatched (target_key, address) pairs all fail closed.
    with pytest.raises(WorkflowObservabilityError):
        get_ray_task_state("abc123", target_key="unknown-cluster")
    with pytest.raises(WorkflowObservabilityError):
        get_ray_task_logs("abc123", target_key="ray-only")
    with pytest.raises(WorkflowObservabilityError):
        get_ray_task_state(
            "abc123",
            address="https://ray-b.internal:8265",
            target_key="cluster-a",
        )
    with pytest.raises(WorkflowObservabilityError):
        get_ray_task_logs(
            "abc123",
            address="https://ray-b.internal:8265",
            target_key="cluster-a",
        )


def test_resolve_target_http_policy_rejects_mismatched_target_key_and_address() -> None:
    config = {
        "TARGETS": {
            "cluster-a": {
                "RAY_ADDRESS": "https://ray-a.internal:8265",
                "STATE_API_ADDRESS": "https://state-a.internal:8265",
                "HEADERS": {"Authorization": "Bearer secret-a"},
            },
            "cluster-b": {
                "RAY_ADDRESS": "https://ray-b.internal:8265",
                "HEADERS": {"Authorization": "Bearer secret-b"},
            },
        }
    }

    assert (
        resolve_target_http_policy(
            config,
            target_key="cluster-a",
            address="https://RAY-A.internal:8265/",
        )
        is not None
    )
    assert (
        resolve_target_http_policy(
            config,
            target_key="cluster-a",
            address="https://state-a.internal:8265",
        )
        is not None
    )

    with pytest.raises(ImproperlyConfigured, match="does not belong to target 'cluster-a'"):
        resolve_target_http_policy(
            config,
            target_key="cluster-a",
            address="https://ray-b.internal:8265",
        )


def test_targets_parse_ipv6_host_port_and_http_urls() -> None:
    targets = parse_targets_config(
        {
            "TARGETS": {
                "ipv6-gcs": {
                    "RAY_ADDRESS": "[::1]:6379",
                    "STATE_API_ADDRESS": "https://[::1]:8265/",
                    "DASHBOARD_URL": "https://[::1]:8265/",
                }
            }
        }
    )

    target = targets["ipv6-gcs"]
    assert target.canonical_ray_address == "[::1]:6379"
    assert target.canonical_state_api_address == "https://[::1]:8265"
    assert target.dashboard_url == "https://[::1]:8265"


def test_logs_resolve_http_policy_via_resolved_endpoint_when_ray_address_is_gcs(
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
) -> None:
    from ray.util.state import api as state_api

    settings.DJANGO_RAY = {
        "RUNNER": "ray_job",
        "RAY_ADDRESS": "http://default.internal:8265",
        "ALLOWED_RAY_ADDRESSES": ["127.0.0.1:6379"],
        "TARGETS": {
            "resolved-target": {
                "RAY_ADDRESS": "https://resolved-state.internal:8265",
                "HEADERS": {"Authorization": "Bearer resolved-secret"},
                "TLS_VERIFY": False,
            }
        },
    }

    captured: list[dict[str, Any]] = []

    class _FakeResponse:
        status_code = 200
        text = ""

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def iter_content(self, chunk_size: int | None = None) -> list[bytes]:
            return [b"ok\n"]

    class _FakeRequests:
        @staticmethod
        def get(url: str, **kwargs: Any) -> _FakeResponse:
            captured.append(kwargs)
            return _FakeResponse()

    monkeypatch.setattr(
        "django_ray.runner.ray_job._resolve_submission_address",
        lambda _addr: "https://resolved-state.internal:8265",
    )
    monkeypatch.setattr(state_api, "requests", _FakeRequests)

    logs = get_ray_task_logs("abc123", address="127.0.0.1:6379")
    assert logs == {"out": "ok\n", "err": "ok\n"}
    assert captured[0]["headers"] == {"Authorization": "Bearer resolved-secret"}
    assert captured[0]["verify"] is False


def test_job_client_pool_separates_ambient_and_isolated_clients_under_token_auth(
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
) -> None:
    """Ambient legacy clients and empty-header named targets never share a pool entry."""
    import ray
    import ray._raylet as raylet
    from ray.dashboard import utils as dashboard_utils
    from ray.dashboard.modules import dashboard_sdk

    from django_ray.runner import ray_job as ray_job_module

    clear_job_client_cache()
    settings.DJANGO_RAY = {
        "RUNNER": "ray_job",
        "RAY_ADDRESS": "http://127.0.0.1:8265",
        "TARGETS": {
            "local-isolated": {
                "RAY_ADDRESS": "127.0.0.1:6379",
            }
        },
    }

    class _FakeTokenLoader:
        @classmethod
        def instance(cls) -> _FakeTokenLoader:
            return cls()

        def get_token_for_http_header(self) -> dict[str, str]:
            return {"Authorization": "Bearer ambient-cluster-token"}

    class _FakeVersionResponse:
        status_code = 200
        text = ""

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "version": ray.__version__,
                "ray_version": ray.__version__,
                "ray_commit": "test",
            }

    version_headers: list[dict[str, str]] = []

    def _fake_request(method: str, url: str, **kwargs: Any) -> _FakeVersionResponse:
        version_headers.append(dict(kwargs.get("headers") or {}))
        return _FakeVersionResponse()

    monkeypatch.setattr(
        "ray._private.authentication.http_token_authentication.auth_utils.is_token_auth_enabled",
        lambda: True,
    )
    monkeypatch.setattr(raylet, "AuthenticationTokenLoader", _FakeTokenLoader)
    monkeypatch.setattr(
        dashboard_utils,
        "ray_address_to_api_server_url",
        lambda _addr: "http://127.0.0.1:8265",
    )
    monkeypatch.setattr(dashboard_sdk.requests, "request", _fake_request)

    try:
        assert ray_job_module._client_auth_header_fingerprint(dashboard_sdk) == (
            ("authorization", "Bearer ambient-cluster-token"),
        )

        # Legacy unnamed client loads the ambient token and caches under ambient mode.
        legacy_client = _address_pinned_job_client("http://127.0.0.1:8265")
        legacy_client_cached = _address_pinned_job_client("http://127.0.0.1:8265")
        assert legacy_client is legacy_client_cached
        assert legacy_client._headers == {"Authorization": "Bearer ambient-cluster-token"}

        # Named target resolving to the same HTTP endpoint with empty HEADERS must not
        # reuse the ambient-auth client or send the ambient token.
        isolated_client = _address_pinned_job_client(
            "127.0.0.1:6379",
            target_key="local-isolated",
        )
        isolated_client_cached = _address_pinned_job_client(
            "127.0.0.1:6379",
            target_key="local-isolated",
        )
        assert isolated_client is isolated_client_cached
        assert isolated_client is not legacy_client
        assert isolated_client._headers == {}
        assert version_headers == [
            {"Authorization": "Bearer ambient-cluster-token"},
            {},
        ]
        assert len(ray_job_module._JOB_CLIENT_POOL) == 2
        assert {key[1] for key in ray_job_module._JOB_CLIENT_POOL} == {"ambient", "isolated"}
    finally:
        clear_job_client_cache()
