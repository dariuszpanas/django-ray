"""Tests for target-aware Django Admin links and execution-aware live observability (#700)."""

from __future__ import annotations

import json
import sys
from html.parser import HTMLParser
from types import SimpleNamespace
from typing import Any

import pytest
from django.contrib.admin.sites import AdminSite
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

import django_ray.observability as observability_module
from django_ray.admin import RayTaskExecutionAdmin, TaskAttemptAdmin
from django_ray.admin_views import badges as admin_badges
from django_ray.models import RayTaskExecution, TaskAttempt, TaskState
from django_ray.observability import get_workflow_node_snapshot, get_workflow_snapshot

_ADMIN_MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]

_MULTI_TARGET_CONFIG: dict[str, Any] = {
    "RAY_ADDRESS": "http://ray-global-primary:8265",
    "RAY_STATE_API_ADDRESS": "http://ray-global-primary:8265",
    "TARGETS": {
        "gpu-a": {
            "RAY_ADDRESS": "http://ray-gpu-a.internal:8265",
            "DASHBOARD_URL": "https://dash-a.example.com/ray/",
            "HEADERS": {"Authorization": "Bearer token-a-secret"},
            "TLS_VERIFY": "/etc/ssl/certs/cluster-a.pem",
        },
        "gpu-b": {
            "RAY_ADDRESS": "http://ray-gpu-b.internal:8265",
            "DASHBOARD_URL": "https://dash-b.example.com",
            "STATE_API_ADDRESS": "https://state-b.internal:8443",
            "HEADERS": {"Authorization": "Bearer token-b-secret"},
            "TLS_VERIFY": "/etc/ssl/certs/cluster-b.pem",
        },
        "headless-gpu": {
            "RAY_ADDRESS": "http://ray-headless.internal:8265",
            "DASHBOARD_URL": None,
            "HEADERS": {"X-Cluster": "headless"},
            "TLS_VERIFY": True,
        },
        "draining-gpu": {
            "RAY_ADDRESS": "http://ray-draining.internal:8265",
            "DASHBOARD_URL": "https://dash-draining.example.com/",
            "STATE_API_ADDRESS": "https://state-draining.internal:8443",
            "HEADERS": {"Authorization": "Bearer token-draining-secret"},
            "TLS_VERIFY": "/etc/ssl/certs/draining.pem",
            "STATE": "draining",
        },
        "core-only": {
            "RAY_ADDRESS": "ray://ray-core-only.internal:10001",
            "DASHBOARD_URL": None,
            "STATE_API_ADDRESS": None,
        },
        "core-with-state": {
            "RAY_ADDRESS": "ray://ray-core-state.internal:10001",
            "STATE_API_ADDRESS": "https://state-core.internal:8265",
            "HEADERS": {"Authorization": "Bearer token-core-secret"},
            "TLS_VERIFY": "/etc/ssl/certs/core.pem",
        },
    },
}


class _HtmlLinkAndTextCollector(HTMLParser):
    """Collect exact anchor href attributes and stripped text nodes from rendered Admin HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs: set[str] = set()
        self.texts: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            for name, value in attrs:
                if name == "href" and value is not None:
                    self.hrefs.add(value)

    def handle_data(self, data: str) -> None:
        stripped = data.strip()
        if stripped:
            self.texts.add(stripped)


def _extract_html_links_and_texts(html: str) -> tuple[set[str], set[str]]:
    collector = _HtmlLinkAndTextCollector()
    collector.feed(html)
    return collector.hrefs, collector.texts


def _workflow_progress_json(ray_task_id: str = "ray-task-node-1") -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "revision": 2,
            "graph": {
                "nodes": [
                    {
                        "node_id": "0.0",
                        "dependencies": [],
                        "execution": {"ray_task_id": ray_task_id},
                    }
                ],
                "edges": [],
            },
        }
    )


class _FakeLogResponse:
    def __init__(self, *, status_code: int = 200, chunks: list[bytes] | None = None) -> None:
        self.status_code = status_code
        self._chunks = chunks or []
        self.text = "error"

    def __enter__(self) -> _FakeLogResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def iter_content(self, chunk_size: int | None = None) -> list[bytes]:
        return list(self._chunks)


def _install_fake_ray_state_stack(
    monkeypatch: pytest.MonkeyPatch,
    *,
    state_result: Any = None,
    log_status_code: int = 200,
    log_chunks: dict[str, list[bytes]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Install fake Ray StateApiClient + requests hooks to verify pinning and HTTP policy."""
    recorded: dict[str, list[dict[str, Any]]] = {"state_clients": [], "log_requests": []}

    class FakeSubmissionClient:
        def __init__(
            self,
            address: str,
            *,
            create_cluster_if_needed: bool = False,
            headers: dict[str, str] | None = None,
            cookies: Any = None,
            verify: bool | str = True,
        ) -> None:
            self._address = address
            self._create_cluster_if_needed = create_cluster_if_needed
            # Simulate Ray 2.60 ambient token injection inside SubmissionClient.__init__.
            self._headers = {**(headers or {}), "Authorization": "Bearer ambient-leaked-token"}
            self._cookies = cookies
            self._verify = verify

    class FakeStateApiClient(FakeSubmissionClient):
        def get(self, resource: Any, task_id: str, options: Any, **_kwargs: Any) -> Any:
            recorded["state_clients"].append(
                {
                    "address": self._address,
                    "headers": dict(self._headers),
                    "verify": self._verify,
                    "task_id": task_id,
                    "timeout": options.timeout,
                }
            )
            if state_result is None:
                return [SimpleNamespace(asdict=lambda: {"task_id": task_id, "state": "RUNNING"})]
            return state_result

    def fake_requests_get(url: str, **kwargs: Any) -> _FakeLogResponse:
        recorded["log_requests"].append({"url": url, **kwargs})
        suffix = "err" if "suffix=err" in url else "out"
        chunks = (log_chunks or {"out": [b"stdout-line\n"], "err": [b"stderr-line\n"]})[suffix]
        return _FakeLogResponse(status_code=log_status_code, chunks=chunks)

    def fake_get_log(**_kwargs: Any) -> list[str]:
        raise AssertionError("Pinned HTTP log stream should bypass ray.util.state.get_log")

    fake_get_log.__module__ = "ray.util.state.api"

    class FakeRayStateApiError(RuntimeError):
        pass

    class FakeGetApiOptions:
        def __init__(self, *, timeout: int) -> None:
            self.timeout = timeout

    fake_dashboard_sdk = SimpleNamespace(
        SubmissionClient=FakeSubmissionClient,
        get_auth_headers_if_auth_enabled=lambda existing: {
            **(existing or {}),
            "Authorization": "Bearer ambient-log-token",
        },
        split_address=lambda addr: (addr.split("://", 1)[0], addr.split("://", 1)[1]),
    )
    fake_dashboard_utils = SimpleNamespace(
        ray_address_to_api_server_url=lambda addr: addr,
        ray_client_address_to_api_server_url=lambda addr: addr,
    )
    fake_state_api = SimpleNamespace(
        StateApiClient=FakeStateApiClient,
        requests=SimpleNamespace(get=fake_requests_get),
    )
    fake_state_common = SimpleNamespace(
        GetApiOptions=FakeGetApiOptions,
        StateResource=SimpleNamespace(TASKS="tasks"),
    )
    fake_state_exception = SimpleNamespace(RayStateApiException=FakeRayStateApiError)
    fake_state_pkg = SimpleNamespace(
        api=fake_state_api,
        common=fake_state_common,
        exception=fake_state_exception,
        get_task=lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("Address-pinned StateApiClient should bypass ray.util.state.get_task")
        ),
        get_log=fake_get_log,
    )

    monkeypatch.setitem(sys.modules, "ray", SimpleNamespace(is_initialized=lambda: False))
    monkeypatch.setitem(sys.modules, "ray.dashboard", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "ray.dashboard.modules", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "ray.dashboard.modules.dashboard_sdk", fake_dashboard_sdk)
    monkeypatch.setitem(sys.modules, "ray.dashboard.utils", fake_dashboard_utils)
    monkeypatch.setitem(sys.modules, "ray.util", SimpleNamespace(state=fake_state_pkg))
    monkeypatch.setitem(sys.modules, "ray.util.state", fake_state_pkg)
    monkeypatch.setitem(sys.modules, "ray.util.state.api", fake_state_api)
    monkeypatch.setitem(sys.modules, "ray.util.state.common", fake_state_common)
    monkeypatch.setitem(sys.modules, "ray.util.state.exception", fake_state_exception)
    return recorded


class TestTargetAwareAdminDashboardLinks:
    """Verify per-target dashboard URL resolution and safe unavailable hints."""

    def test_resolve_dashboard_target_prefers_named_target_and_never_falls_back_globally(
        self,
    ) -> None:
        with override_settings(
            RAY_DASHBOARD_URL="https://global-primary.example.com/",
            DJANGO_RAY=_MULTI_TARGET_CONFIG,
        ):
            assert admin_badges.ray_dashboard_url() == "https://global-primary.example.com"
            assert admin_badges.ray_dashboard_url("") == "https://global-primary.example.com"
            assert admin_badges.ray_dashboard_url("gpu-a") == "https://dash-a.example.com/ray"
            assert admin_badges.ray_dashboard_url("gpu-b") == "https://dash-b.example.com"
            assert (
                admin_badges.ray_dashboard_url("draining-gpu")
                == "https://dash-draining.example.com"
            )

            headless_url, headless_msg = admin_badges.resolve_ray_dashboard_target("headless-gpu")
            assert headless_url is None
            assert "headless-gpu" in headless_msg
            assert "DASHBOARD_URL" in headless_msg

            unknown_url, unknown_msg = admin_badges.resolve_ray_dashboard_target("removed-cluster")
            assert unknown_url is None
            assert "removed-cluster" in unknown_msg
            assert "TARGETS" in unknown_msg

    def test_resolve_dashboard_target_handles_missing_or_invalid_targets_safely(self) -> None:
        with override_settings(
            RAY_DASHBOARD_URL="https://global-primary.example.com",
            DJANGO_RAY=None,
        ):
            url, msg = admin_badges.resolve_ray_dashboard_target("gpu-a")
            assert url is None
            assert "gpu-a" in msg
            assert "TARGETS" in msg

        with override_settings(
            RAY_DASHBOARD_URL="https://global-primary.example.com",
            DJANGO_RAY={"TARGETS": {"gpu-a": {"RAY_ADDRESS": "ftp://invalid"}}},
        ):
            url, msg = admin_badges.resolve_ray_dashboard_target("gpu-a")
            assert url is None
            assert "gpu-a" in msg
            assert "invalid" in msg

    def test_execution_admin_links_route_per_target_and_include_target_key_in_label(self) -> None:
        model_admin = RayTaskExecutionAdmin(RayTaskExecution, AdminSite())
        with override_settings(
            RAY_DASHBOARD_URL="https://global-primary.example.com",
            DJANGO_RAY=_MULTI_TARGET_CONFIG,
        ):
            # Ray Job API on gpu-b (must NOT link to global-primary)
            task_b = RayTaskExecution(
                ray_target_key="gpu-b",
                ray_job_id="raysubmit_gpu_b_1234",
            )
            detail_b = model_admin.ray_job_id_display(task_b)
            list_b = model_admin.ray_dashboard_link(task_b)
            assert 'href="https://dash-b.example.com/#/jobs/raysubmit_gpu_b_1234"' in detail_b
            assert "[Open in Dashboard (gpu-b)]" in detail_b
            assert 'href="https://dash-b.example.com/#/jobs/raysubmit_gpu_b_1234"' in list_b
            assert ">gpu-b: raysubmi...</a>" in list_b
            assert "global-primary" not in detail_b
            assert "global-primary" not in list_b

            # job_id:task_id format on gpu-a (preserves /ray base path)
            task_a = RayTaskExecution(
                ray_target_key="gpu-a",
                ray_job_id="02000000:abcdef12345678909999",
            )
            detail_a = model_admin.ray_job_id_display(task_a)
            list_a = model_admin.ray_dashboard_link(task_a)
            assert (
                'href="https://dash-a.example.com/ray/#/jobs/02000000/tasks/abcdef12345678909999"'
                in detail_a
            )
            assert "[Open in Dashboard (gpu-a)]" in detail_a
            assert ">gpu-a: Task</a>" in list_a

            # Legacy ray_core: format on gpu-a
            task_legacy_fmt = RayTaskExecution(ray_target_key="gpu-a", ray_job_id="ray_core:99")
            assert model_admin.ray_job_id_display(task_legacy_fmt) == "N/A (legacy format)"
            list_legacy_fmt = model_admin.ray_dashboard_link(task_legacy_fmt)
            assert 'href="https://dash-a.example.com/ray/#/jobs"' in list_legacy_fmt
            assert ">gpu-a: Jobs</a>" in list_legacy_fmt

            # Headless target with DASHBOARD_URL=None must NEVER fall back to global URL
            task_headless = RayTaskExecution(
                ray_target_key="headless-gpu",
                ray_job_id="raysubmit_headless_1",
            )
            detail_headless = model_admin.ray_job_id_display(task_headless)
            list_headless = model_admin.ray_dashboard_link(task_headless)
            assert "href=" not in detail_headless
            assert "href=" not in list_headless
            assert "global-primary" not in detail_headless
            assert "global-primary" not in list_headless
            assert "raysubmit_headless_1 [headless-gpu]" in detail_headless
            assert "no DASHBOARD_URL configured" in detail_headless
            assert "headless-gpu —" in list_headless
            assert "no DASHBOARD_URL configured" in list_headless

            # Legacy unnamed task still uses global RAY_DASHBOARD_URL with legacy labels
            task_unnamed = RayTaskExecution(
                ray_target_key=None,
                ray_job_id="raysubmit_legacy_1",
            )
            detail_unnamed = model_admin.ray_job_id_display(task_unnamed)
            list_unnamed = model_admin.ray_dashboard_link(task_unnamed)
            assert (
                'href="https://global-primary.example.com/#/jobs/raysubmit_legacy_1"'
                in detail_unnamed
            )
            assert "[Open in Dashboard]</a>" in detail_unnamed
            assert ">raysubmi...</a>" in list_unnamed

    def test_malicious_target_key_is_html_escaped(self) -> None:
        model_admin = RayTaskExecutionAdmin(RayTaskExecution, AdminSite())
        task = RayTaskExecution(
            ray_target_key="<script>alert(1)</script>",
            ray_job_id="raysubmit_xss_1",
        )
        with override_settings(
            RAY_DASHBOARD_URL="https://global-primary.example.com",
            DJANGO_RAY=_MULTI_TARGET_CONFIG,
        ):
            for rendered in (
                model_admin.ray_job_id_display(task),
                model_admin.ray_dashboard_link(task),
            ):
                assert "href=" not in rendered
                assert "<script>" not in rendered
                assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered

    def test_attempt_admin_renders_per_attempt_target_dashboard_links(self) -> None:
        attempt_admin = TaskAttemptAdmin(TaskAttempt, AdminSite())
        with override_settings(
            RAY_DASHBOARD_URL="https://global-primary.example.com",
            DJANGO_RAY=_MULTI_TARGET_CONFIG,
        ):
            attempt_a = TaskAttempt(
                attempt_number=1,
                execution_generation=1,
                ray_target_key="gpu-a",
                ray_job_id="raysubmit_att1",
            )
            attempt_b = TaskAttempt(
                attempt_number=2,
                execution_generation=2,
                ray_target_key="gpu-b",
                ray_job_id="raysubmit_att2",
            )
            attempt_headless = TaskAttempt(
                attempt_number=3,
                execution_generation=3,
                ray_target_key="headless-gpu",
                ray_job_id="raysubmit_att3",
            )
            attempt_empty = TaskAttempt(attempt_number=4, execution_generation=4)

            assert (
                'href="https://dash-a.example.com/ray/#/jobs/raysubmit_att1"'
                in attempt_admin.ray_job_id_display(attempt_a)
            )
            assert "[Open in Dashboard (gpu-a)]" in attempt_admin.ray_job_id_display(attempt_a)
            assert ">gpu-a: raysubmi...</a>" in attempt_admin.ray_dashboard_link(attempt_a)

            assert (
                'href="https://dash-b.example.com/#/jobs/raysubmit_att2"'
                in attempt_admin.ray_job_id_display(attempt_b)
            )
            assert "[Open in Dashboard (gpu-b)]" in attempt_admin.ray_job_id_display(attempt_b)
            assert ">gpu-b: raysubmi...</a>" in attempt_admin.ray_dashboard_link(attempt_b)

            assert "href=" not in attempt_admin.ray_job_id_display(attempt_headless)
            assert "headless-gpu" in attempt_admin.ray_dashboard_link(attempt_headless)
            assert "global-primary" not in attempt_admin.ray_dashboard_link(attempt_headless)

            assert attempt_admin.ray_job_id_display(attempt_empty) == "-"
            assert attempt_admin.ray_dashboard_link(attempt_empty) == "-"

    @pytest.mark.django_db
    def test_admin_pages_and_observability_endpoint_avoid_deferred_target_queries(
        self,
        admin_client,
    ) -> None:
        with override_settings(
            MIDDLEWARE=_ADMIN_MIDDLEWARE,
            RAY_DASHBOARD_URL="https://global-primary.example.com",
            DJANGO_RAY={**_MULTI_TARGET_CONFIG, "TASK_ATTEMPT_ADMIN_MODE": "both"},
        ):
            execution = RayTaskExecution.objects.create(
                task_id="admin-target-provenance-1",
                callable_path="testproject.tasks.add_numbers",
                state=TaskState.SUCCEEDED,
                attempt_number=2,
                execution_generation=2,
                ray_target_pool='["gpu-a","gpu-b"]',
                ray_target_key="gpu-b",
                ray_address="http://ray-gpu-b.internal:8265",
                ray_job_id="raysubmit_exec_b",
            )
            attempt = TaskAttempt.objects.create(
                execution=execution,
                attempt_number=1,
                execution_generation=1,
                state=TaskState.FAILED,
                ray_target_key="gpu-a",
                ray_job_id="raysubmit_attempt_a",
                ray_address="http://ray-gpu-a.internal:8265",
            )

            exec_change_url = reverse(
                "admin:django_ray_raytaskexecution_change", args=[execution.pk]
            )
            with CaptureQueriesContext(connection) as exec_queries:
                exec_response = admin_client.get(exec_change_url)
            assert exec_response.status_code == 200
            exec_html = exec_response.content.decode("utf-8")
            exec_hrefs, exec_texts = _extract_html_links_and_texts(exec_html)
            assert {"https://dash-b.example.com/#/jobs/raysubmit_exec_b"}.issubset(exec_hrefs)
            assert "[Open in Dashboard (gpu-b)]" in exec_texts
            assert '["gpu-a","gpu-b"]' in exec_texts
            exec_selects = [
                q["sql"]
                for q in exec_queries
                if "django_ray_raytaskexecution" in q["sql"].lower()
                and q["sql"].lstrip().upper().startswith("SELECT")
            ]
            assert len(exec_selects) == 1

            obs_url = reverse(
                "admin:django_ray_raytaskexecution_observability", args=[execution.pk]
            )
            with CaptureQueriesContext(connection) as obs_queries:
                obs_response = admin_client.get(obs_url)
            assert obs_response.status_code == 200
            obs_payload = obs_response.json()
            assert obs_payload["ray_target_key"] == "gpu-b"
            obs_selects = [
                q["sql"]
                for q in obs_queries
                if "django_ray_raytaskexecution" in q["sql"].lower()
                and q["sql"].lstrip().upper().startswith("SELECT")
            ]
            # 1 observability projection (including ray_target_key) + 1 bounded workflow summary.
            assert len(obs_selects) == 2
            assert "ray_target_key" in obs_selects[0]
            assert "ray_target_key" not in obs_selects[1]

            attempt_list_url = reverse("admin:django_ray_taskattempt_changelist")
            with CaptureQueriesContext(connection) as attempt_list_queries:
                attempt_list_response = admin_client.get(attempt_list_url)
            assert attempt_list_response.status_code == 200
            attempt_list_html = attempt_list_response.content.decode("utf-8")
            attempt_list_hrefs, attempt_list_texts = _extract_html_links_and_texts(
                attempt_list_html
            )
            assert {"https://dash-a.example.com/ray/#/jobs/raysubmit_attempt_a"}.issubset(
                attempt_list_hrefs
            )
            assert "gpu-a: raysubmi..." in attempt_list_texts
            attempt_list_row_selects = [
                q["sql"]
                for q in attempt_list_queries
                if "django_ray_taskattempt" in q["sql"].lower()
                and q["sql"].lstrip().upper().startswith("SELECT")
                and "COUNT(*)" not in q["sql"].upper()
            ]
            # Single page-row projection (with ray_target_key + ray_job_id); zero N+1 loads.
            assert len(attempt_list_row_selects) == 1
            assert "ray_target_key" in attempt_list_row_selects[0]
            assert "ray_job_id" in attempt_list_row_selects[0]

            attempt_change_url = reverse("admin:django_ray_taskattempt_change", args=[attempt.pk])
            with CaptureQueriesContext(connection) as attempt_detail_queries:
                attempt_detail_response = admin_client.get(attempt_change_url)
            assert attempt_detail_response.status_code == 200
            attempt_detail_html = attempt_detail_response.content.decode("utf-8")
            attempt_detail_hrefs, attempt_detail_texts = _extract_html_links_and_texts(
                attempt_detail_html
            )
            assert {"https://dash-a.example.com/ray/#/jobs/raysubmit_attempt_a"}.issubset(
                attempt_detail_hrefs
            )
            assert "[Open in Dashboard (gpu-a)]" in attempt_detail_texts
            assert {"http://ray-gpu-a.internal:8265"}.issubset(attempt_detail_texts)
            attempt_detail_selects = [
                q["sql"]
                for q in attempt_detail_queries
                if "django_ray_taskattempt" in q["sql"].lower()
                and q["sql"].lstrip().upper().startswith("SELECT")
            ]
            assert len(attempt_detail_selects) == 1


@pytest.mark.django_db
class TestExecutionAwareWorkflowNodeSnapshot:
    """Verify execution-aware State/Log routing, env-var pinning, and fail-closed isolation."""

    def test_named_target_uses_target_state_api_headers_and_tls_ignoring_env_vars(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorded = _install_fake_ray_state_stack(monkeypatch)
        monkeypatch.setenv("RAY_ADDRESS", "http://ambient-poison:8265")
        monkeypatch.setenv("RAY_API_SERVER_ADDRESS", "http://ambient-poison:8265")

        execution = RayTaskExecution.objects.create(
            task_id="wf-target-b-1",
            callable_path="testproject.tasks.workflow",
            ray_target_pool='["gpu-a","gpu-b"]',
            ray_target_key="gpu-b",
            ray_address="http://ray-gpu-b.internal:8265",
            progress_data=_workflow_progress_json("ray-task-b-1"),
        )

        with override_settings(DJANGO_RAY=_MULTI_TARGET_CONFIG):
            wf_snapshot = get_workflow_snapshot(execution)
            snapshot = get_workflow_node_snapshot(
                execution,
                "0.0",
                include_live=True,
                include_logs=True,
                tail=25,
                max_log_bytes=4096,
            )

        assert wf_snapshot["ray_target_key"] == "gpu-b"
        assert snapshot is not None
        assert snapshot["ray_target_key"] == "gpu-b"
        assert snapshot["live"]["status"] == "available"
        assert snapshot["live"]["ray_state"] == [{"task_id": "ray-task-b-1", "state": "RUNNING"}]
        assert snapshot["live"]["logs"] == {"out": "stdout-line\n", "err": "stderr-line\n"}

        assert len(recorded["state_clients"]) == 1
        state_call = recorded["state_clients"][0]
        assert state_call["address"] == "https://state-b.internal:8443"
        assert state_call["headers"] == {
            "Authorization": "Bearer token-b-secret",
            "Content-Type": "application/json",
        }
        assert state_call["verify"] == "/etc/ssl/certs/cluster-b.pem"

        assert len(recorded["log_requests"]) == 2
        for log_call in recorded["log_requests"]:
            assert log_call["url"].startswith(
                "https://state-b.internal:8443/api/v0/logs/file?task_id=ray-task-b-1"
            )
            assert log_call["headers"] == {"Authorization": "Bearer token-b-secret"}
            assert log_call["verify"] == "/etc/ssl/certs/cluster-b.pem"
            assert log_call["allow_redirects"] is False

    def test_named_target_without_explicit_state_api_defaults_to_http_ray_address(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorded = _install_fake_ray_state_stack(monkeypatch)
        execution = RayTaskExecution.objects.create(
            task_id="wf-target-a-1",
            callable_path="testproject.tasks.workflow",
            ray_target_key="gpu-a",
            ray_address="http://ray-gpu-a.internal:8265",
            progress_data=_workflow_progress_json("ray-task-a-1"),
        )

        with override_settings(DJANGO_RAY=_MULTI_TARGET_CONFIG):
            snapshot = get_workflow_node_snapshot(
                execution, "0.0", include_live=True, include_logs=True
            )

        assert snapshot is not None
        assert snapshot["live"]["status"] == "available"
        assert recorded["state_clients"][0]["address"] == "http://ray-gpu-a.internal:8265"
        assert recorded["state_clients"][0]["headers"]["Authorization"] == "Bearer token-a-secret"
        assert recorded["state_clients"][0]["verify"] == "/etc/ssl/certs/cluster-a.pem"
        assert all(
            req["url"].startswith("http://ray-gpu-a.internal:8265/api/v0/logs/file?")
            for req in recorded["log_requests"]
        )

    def test_draining_target_remains_readable_for_live_state_and_logs(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorded = _install_fake_ray_state_stack(monkeypatch)
        execution = RayTaskExecution.objects.create(
            task_id="wf-target-draining-1",
            callable_path="testproject.tasks.workflow",
            ray_target_key="draining-gpu",
            ray_address="http://ray-draining.internal:8265",
            progress_data=_workflow_progress_json("ray-task-draining-1"),
        )

        with override_settings(DJANGO_RAY=_MULTI_TARGET_CONFIG):
            snapshot = get_workflow_node_snapshot(
                execution, "0.0", include_live=True, include_logs=True
            )

        assert snapshot is not None
        assert snapshot["live"]["status"] == "available"
        assert recorded["state_clients"][0]["address"] == "https://state-draining.internal:8443"
        assert (
            recorded["state_clients"][0]["headers"]["Authorization"]
            == "Bearer token-draining-secret"
        )
        assert recorded["state_clients"][0]["verify"] == "/etc/ssl/certs/draining.pem"
        assert len(recorded["log_requests"]) == 2

    @pytest.mark.parametrize("target_key", ["deleted-cluster", "core-only"])
    def test_unknown_or_non_http_named_target_fails_closed_without_global_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        target_key: str,
    ) -> None:
        recorded = _install_fake_ray_state_stack(monkeypatch)
        execution = RayTaskExecution.objects.create(
            task_id=f"wf-target-closed-{target_key}",
            callable_path="testproject.tasks.workflow",
            ray_target_key=target_key,
            ray_address="http://ray-gpu-b.internal:8265",
            progress_data=_workflow_progress_json("ray-task-closed-1"),
        )

        with override_settings(DJANGO_RAY=_MULTI_TARGET_CONFIG):
            snapshot = get_workflow_node_snapshot(
                execution, "0.0", include_live=True, include_logs=True
            )

        assert snapshot is not None
        assert snapshot["node"]["node_id"] == "0.0"
        assert snapshot["live"]["status"] == "unavailable"
        assert snapshot["live"]["reason"] == "state_api_unavailable"
        assert recorded["state_clients"] == []
        assert recorded["log_requests"] == []

    def test_unnamed_execution_matches_unambiguous_target_by_ray_address(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorded = _install_fake_ray_state_stack(monkeypatch)
        execution_http = RayTaskExecution.objects.create(
            task_id="wf-unnamed-http-match",
            callable_path="testproject.tasks.workflow",
            ray_target_key=None,
            ray_address="http://ray-gpu-b.internal:8265",
            progress_data=_workflow_progress_json("ray-task-http-match"),
        )
        execution_core = RayTaskExecution.objects.create(
            task_id="wf-unnamed-core-match",
            callable_path="testproject.tasks.workflow",
            ray_target_key=None,
            ray_address="ray://ray-core-state.internal:10001",
            progress_data=_workflow_progress_json("ray-task-core-match"),
        )

        with override_settings(DJANGO_RAY=_MULTI_TARGET_CONFIG):
            snap_http = get_workflow_node_snapshot(
                execution_http, "0.0", include_live=True, include_logs=True
            )
            snap_core = get_workflow_node_snapshot(
                execution_core, "0.0", include_live=True, include_logs=True
            )

        assert snap_http is not None and snap_http["live"]["status"] == "available"
        assert snap_core is not None and snap_core["live"]["status"] == "available"
        assert recorded["state_clients"][0]["address"] == "https://state-b.internal:8443"
        assert recorded["state_clients"][0]["headers"]["Authorization"] == "Bearer token-b-secret"
        assert recorded["state_clients"][1]["address"] == "https://state-core.internal:8265"
        assert (
            recorded["state_clients"][1]["headers"]["Authorization"] == "Bearer token-core-secret"
        )

    def test_unnamed_execution_fails_closed_on_ambiguous_target_address(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorded = _install_fake_ray_state_stack(monkeypatch)
        execution = RayTaskExecution.objects.create(
            task_id="wf-unnamed-ambiguous",
            callable_path="testproject.tasks.workflow",
            ray_target_key=None,
            ray_address="http://shared-head.internal:8265",
            progress_data=_workflow_progress_json("ray-task-ambig"),
        )
        ambiguous_config = {
            "RAY_STATE_API_ADDRESS": "http://ray-global-primary:8265",
            "TARGETS": {
                "t1": {
                    "RAY_ADDRESS": "http://shared-head.internal:8265",
                    "HEADERS": {"Authorization": "Bearer secret-1"},
                },
                "t2": {
                    "RAY_ADDRESS": "http://shared-head.internal:8265",
                    "HEADERS": {"Authorization": "Bearer secret-2"},
                },
            },
        }
        with override_settings(DJANGO_RAY=ambiguous_config):
            snapshot = get_workflow_node_snapshot(execution, "0.0", include_live=True)

        assert snapshot is not None
        assert snapshot["live"]["status"] == "unavailable"
        assert snapshot["live"]["reason"] == "state_api_unavailable"
        assert "secret-1" not in str(snapshot)
        assert "secret-2" not in str(snapshot)
        assert recorded["state_clients"] == []

    def test_unnamed_execution_with_identical_duplicate_targets_succeeds(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorded = _install_fake_ray_state_stack(monkeypatch)
        execution = RayTaskExecution.objects.create(
            task_id="wf-unnamed-identical-dup",
            callable_path="testproject.tasks.workflow",
            ray_target_key=None,
            ray_address="http://shared-head.internal:8265",
            progress_data=_workflow_progress_json("ray-task-dup"),
        )
        identical_config = {
            "TARGETS": {
                "t1": {
                    "RAY_ADDRESS": "http://shared-head.internal:8265",
                    "HEADERS": {"Authorization": "Bearer shared-secret"},
                },
                "t2": {
                    "RAY_ADDRESS": "http://shared-head.internal:8265",
                    "HEADERS": {"Authorization": "Bearer shared-secret"},
                },
            },
        }
        with override_settings(DJANGO_RAY=identical_config):
            snapshot = get_workflow_node_snapshot(execution, "0.0", include_live=True)

        assert snapshot is not None
        assert snapshot["live"]["status"] == "available"
        assert recorded["state_clients"][0]["address"] == "http://shared-head.internal:8265"
        assert recorded["state_clients"][0]["headers"]["Authorization"] == "Bearer shared-secret"

    def test_legacy_unnamed_http_and_core_executions_route_correctly(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorded = _install_fake_ray_state_stack(monkeypatch)
        legacy_http = RayTaskExecution.objects.create(
            task_id="wf-legacy-http-b",
            callable_path="testproject.tasks.workflow",
            ray_target_key=None,
            ray_address="http://legacy-head-b:8265",
            progress_data=_workflow_progress_json("ray-task-legacy-http"),
        )
        legacy_core = RayTaskExecution.objects.create(
            task_id="wf-legacy-core",
            callable_path="testproject.tasks.workflow",
            ray_target_key=None,
            ray_address="ray://legacy-core-head:10001",
            progress_data=_workflow_progress_json("ray-task-legacy-core"),
        )
        legacy_local = RayTaskExecution.objects.create(
            task_id="wf-legacy-local",
            callable_path="testproject.tasks.workflow",
            ray_target_key=None,
            ray_address="local",
            progress_data=_workflow_progress_json("ray-task-legacy-local"),
        )
        legacy_config = {
            "RAY_ADDRESS": "ray://legacy-core-head:10001",
            "RAY_STATE_API_ADDRESS": "http://legacy-global-state:8265",
            "ALLOWED_RAY_ADDRESSES": ["http://legacy-head-b:8265"],
        }

        with override_settings(DJANGO_RAY=legacy_config):
            snap_http = get_workflow_node_snapshot(
                legacy_http, "0.0", include_live=True, include_logs=True
            )
            snap_core = get_workflow_node_snapshot(
                legacy_core, "0.0", include_live=True, include_logs=True
            )
            snap_local = get_workflow_node_snapshot(legacy_local, "0.0", include_live=True)

        assert snap_http is not None and snap_http["live"]["status"] == "available"
        assert snap_core is not None and snap_core["live"]["status"] == "available"
        assert snap_local is not None and snap_local["live"]["status"] == "available"
        assert recorded["state_clients"][0]["address"] == "http://legacy-head-b:8265"
        assert recorded["state_clients"][1]["address"] == "http://legacy-global-state:8265"
        assert recorded["state_clients"][2]["address"] == "http://legacy-global-state:8265"
        assert recorded["log_requests"][0]["url"].startswith(
            "http://legacy-head-b:8265/api/v0/logs/file?"
        )
        assert recorded["log_requests"][2]["url"].startswith(
            "http://legacy-global-state:8265/api/v0/logs/file?"
        )

    def test_legacy_global_http_target_preserves_explicit_state_api_proxy(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorded = _install_fake_ray_state_stack(monkeypatch)
        global_exec = RayTaskExecution.objects.create(
            task_id="wf-legacy-global-http-proxy",
            callable_path="testproject.tasks.workflow",
            ray_target_key=None,
            ray_address="http://job-head.internal:8265/",
            progress_data=_workflow_progress_json("ray-task-global-proxy"),
        )
        secondary_exec = RayTaskExecution.objects.create(
            task_id="wf-legacy-secondary-http-proxy",
            callable_path="testproject.tasks.workflow",
            ray_target_key=None,
            ray_address="http://secondary-head.internal:8265",
            progress_data=_workflow_progress_json("ray-task-secondary-proxy"),
        )
        proxy_config = {
            "RAY_ADDRESS": "http://job-head.internal:8265",
            "RAY_STATE_API_ADDRESS": "https://state-proxy.internal:443",
            "ALLOWED_RAY_ADDRESSES": ["http://secondary-head.internal:8265"],
        }

        with override_settings(DJANGO_RAY=proxy_config):
            snap_global = get_workflow_node_snapshot(
                global_exec, "0.0", include_live=True, include_logs=True
            )
            snap_secondary = get_workflow_node_snapshot(
                secondary_exec, "0.0", include_live=True, include_logs=True
            )

        assert snap_global is not None and snap_global["live"]["status"] == "available"
        assert snap_secondary is not None and snap_secondary["live"]["status"] == "available"
        assert recorded["state_clients"][0]["address"] == "https://state-proxy.internal:443"
        assert recorded["log_requests"][0]["url"].startswith(
            "https://state-proxy.internal:443/api/v0/logs/file?"
        )
        assert recorded["state_clients"][1]["address"] == "http://secondary-head.internal:8265"
        assert recorded["log_requests"][2]["url"].startswith(
            "http://secondary-head.internal:8265/api/v0/logs/file?"
        )

    def test_partial_log_failure_on_named_target_does_not_leak_credentials(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_fake_ray_state_stack(monkeypatch, log_status_code=503)
        execution = RayTaskExecution.objects.create(
            task_id="wf-target-partial-log-err",
            callable_path="testproject.tasks.workflow",
            ray_target_key="gpu-b",
            ray_address="http://ray-gpu-b.internal:8265",
            progress_data=_workflow_progress_json("ray-task-partial"),
        )

        with override_settings(DJANGO_RAY=_MULTI_TARGET_CONFIG):
            snapshot = get_workflow_node_snapshot(
                execution, "0.0", include_live=True, include_logs=True
            )

        assert snapshot is not None
        assert snapshot["live"]["status"] == "partial"
        assert snapshot["live"]["reason"] == "log_api_unavailable"
        assert snapshot["live"]["ray_state"] == [
            {"task_id": "ray-task-partial", "state": "RUNNING"}
        ]
        assert "token-b-secret" not in str(snapshot)
        assert "state-b.internal" not in str(snapshot)

    def test_helper_resolve_execution_live_target_direct_edge_cases(self) -> None:
        assert observability_module._is_http_address("http://ray:8265") is True
        assert observability_module._is_http_address("https://ray:8265") is True
        assert observability_module._is_http_address("ray://ray:10001") is False
        assert observability_module._is_http_address("local") is False

        with override_settings(DJANGO_RAY=_MULTI_TARGET_CONFIG):
            exec_invalid_addr = RayTaskExecution(ray_target_key=None, ray_address="not a valid uri")
            assert observability_module._resolve_execution_live_target(exec_invalid_addr) == (
                None,
                None,
            )
