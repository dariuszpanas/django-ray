"""Bounded Chromium observation for the disposable Admin workload."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import time
from contextvars import ContextVar, Token
from pathlib import Path
from urllib.parse import urlsplit

from qualification.application.run_api import ApplicationHttp

BROWSER_PYTHON = "/opt/qualification-browser/bin/python"
MAX_PACKET_BYTES = 4096
MAX_RESPONSE_BYTES = 4096
MAX_BATCH_PACKETS = 32
OBSERVE_TIMEOUT_SECONDS = 45
MAX_ASSET_BYTES = 96 * 1024
ADMIN_ASSETS = ("task_live.js", "workflow_diagnostics.js")
ADMIN_CONTENT_TYPE = 'text/javascript; charset="utf-8"'
ASSET_ROOT = Path(__file__).resolve().parents[2] / "src/django_ray/static/django_ray/admin"
ASSET_PATH = re.compile(
    r"/static/django_ray/admin/(task_live|workflow_diagnostics)(?:\.[0-9a-f]{12})?\.js"
)
_ACTIVE_BROWSER_SESSION: ContextVar[BrowserSession | None] = ContextVar(
    "qualification_browser_session", default=None
)


def source_admin_assets() -> dict[str, bytes]:
    """Read only the two bounded files from the source-derived image."""
    assets = {}
    for name in ADMIN_ASSETS:
        with (ASSET_ROOT / name).open("rb") as stream:
            body = stream.read(MAX_ASSET_BYTES + 1)
        if not 0 < len(body) <= MAX_ASSET_BYTES:
            raise ValueError("Admin source asset exceeds its bound")
        assets[name] = body
    return assets


def asset_identities(assets: dict[str, bytes]) -> dict:
    return {
        name: {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        for name, body in assets.items()
    }


def fulfill_admin_asset(route, request: ApplicationHttp, assets: dict, verified: set) -> bool:
    """Deliver one bounded live response only after exact source-byte comparison."""
    target = urlsplit(route.request.url)
    match = ASSET_PATH.fullmatch(target.path)
    if match is None:
        return False
    name = match[1] + ".js"
    if (
        (target.scheme, target.hostname, target.port or (443 if target.scheme == "https" else 80))
        != (
            "https" if request.secure else "http",
            request.hostname,
            request.port or (443 if request.secure else 80),
        )
        or route.request.method != "GET"
        or target.username is not None
        or target.password is not None
        or "?" in route.request.url
        or "#" in route.request.url
        or target.query
        or target.fragment
        or route.request.resource_type != "script"
        or name in verified
    ):
        raise ValueError("Admin asset request differs from its fixed contract")
    status, body = request(
        target.path,
        method="GET",
        headers={"Accept-Encoding": "identity"},
        response_limit=len(assets[name]),
        required_response_headers={"Content-Encoding": None, "Content-Type": ADMIN_CONTENT_TYPE},
        required_media_types=frozenset({"text/javascript", "application/javascript"}),
    )
    if status != 200 or body != assets[name]:
        raise ValueError("Served Admin asset differs from its source bytes")
    route.fulfill(status=200, content_type=ADMIN_CONTENT_TYPE, body=body)
    verified.add(name)
    return True


class BrowserObservationError(ValueError):
    """Carry only a source line, never a browser exception or DOM value."""

    def __init__(self, line: int | None = None):
        super().__init__("Rendered Admin verification failed")
        self.line = line


def terminal_only_explanation_visible(text: str) -> bool:
    """Recognize the actual server explanation, without accepting missing detail."""
    expected = (
        "A terminal workflow summary is available; topology and node detail were "
        "omitted by the terminal-only reporting policy."
    )
    return expected in " ".join(text.split())


def validate_packet(packet: dict) -> None:
    """Validate the finite fixture contract before launching a browser."""
    ApplicationHttp(packet["origin"])
    if type(packet["execution_pk"]) is not int or packet["execution_pk"] < 1:
        raise ValueError("Browser observation requires an execution identity")
    if packet["policy"] not in {"full", "terminal_only", "disabled"}:
        raise ValueError("Browser observation requires a known policy")
    if not re.fullmatch(r"[A-Za-z0-9_]+=[A-Za-z0-9]+", packet["cookie"]):
        raise ValueError("Browser observation requires a disposable session")
    attempts = packet["attempts"]
    if not isinstance(attempts, list) or not 1 <= len(attempts) <= 3:
        raise ValueError("Browser observation requires bounded attempt history")
    for attempt in attempts:
        if attempt["state"] not in {"SUCCEEDED", "FAILED"}:
            raise ValueError("Browser observation requires terminal attempts")
        status = attempt["admin_status"]
        expected_status = "AVAILABLE" if packet["policy"] == "full" else "UNAVAILABLE"
        if status not in {expected_status, "LIMIT_EXCEEDED"}:
            raise ValueError("Browser status contradicts reporting policy")
        if status == "LIMIT_EXCEEDED" and (
            packet["policy"] != "full" or attempt["nodes"] != 101 or attempt["edges"] != 100
        ):
            raise ValueError("Browser display-limit case must retain its fixed API graph")
        for key, maximum in (("nodes", 101 if status == "LIMIT_EXCEEDED" else 100), ("edges", 256)):
            count = attempt[key]
            if type(count) is not int or not 0 <= count <= maximum:
                raise ValueError("Browser observation exceeds graph bounds")
        if (packet["policy"] == "full") != (attempt["nodes"] > 0):
            raise ValueError("Browser graph count contradicts reporting policy")
        pending = attempt.get("pending_nodes", 0)
        if type(pending) is not int or not 0 <= pending <= attempt["nodes"]:
            raise ValueError("Browser pending count exceeds graph bounds")
        if pending and (attempt["state"] != "FAILED" or status != "AVAILABLE"):
            raise ValueError("Only available failed graphs may retain unstarted nodes")


def _build_packet(
    request: ApplicationHttp,
    *,
    execution_pk: int,
    policy: str,
    observations: list[dict],
    admin_cookie: str,
) -> tuple[bytes, dict]:
    host = request.hostname
    if ":" in host:
        host = f"[{host}]"
    port = f":{request.port}" if request.port is not None else ""
    packet = {
        "origin": f"{'https' if request.secure else 'http'}://{host}{port}",
        "execution_pk": execution_pk,
        "policy": policy,
        "cookie": admin_cookie,
        "attempts": [
            {
                "state": item["state"],
                "nodes": (item["counts"] if "counts" in item else item["api_counts"])["nodes"],
                "edges": (item["counts"] if "counts" in item else item["api_counts"])["edges"],
                "pending_nodes": item.get("admin_contract", {}).get("graph_pending_nodes", 0),
                "admin_status": item.get(
                    "admin_status", "AVAILABLE" if policy == "full" else "UNAVAILABLE"
                ),
            }
            for item in observations
        ],
    }
    validate_packet(packet)
    encoded = json.dumps(packet).encode()
    if len(encoded) > MAX_PACKET_BYTES or b"\n" in encoded or b"\r" in encoded:
        raise ValueError("Browser observation packet exceeds its bound")
    expected_assets = asset_identities(source_admin_assets())
    expected = {
        "status": "passed",
        "attempts_rendered": len(observations),
        "policy": policy,
        "javascript_errors": 0,
        "admin_assets": expected_assets,
    }
    return encoded, expected


def _extract_failure_line(output: bytes) -> int | None:
    if len(output) <= 256:
        try:
            failure = json.loads(output)
            candidate = failure.get("line")
            if type(candidate) is int and 0 < candidate <= 10000:
                return candidate
        except (ValueError, AttributeError):
            pass
    return None


def _kill_process_group(process: subprocess.Popen) -> None:
    """Terminate the child process group, including Chromium descendants."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except AttributeError:
        try:
            process.kill()
        except OSError:
            pass
    except ProcessLookupError:
        pass
    except OSError:
        pass
    try:
        process.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _read_bounded_line(stream, *, max_bytes: int, timeout: float) -> bytes:
    """Read one newline-terminated response line within strict byte and time bounds."""
    if os.name == "posix":
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            fd = None
        if isinstance(fd, int):
            deadline = time.monotonic() + timeout
            buf = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(fd, selectors.EVENT_READ)
                while len(buf) <= max_bytes + 1:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Browser worker response timed out")
                    if not selector.select(remaining):
                        raise TimeoutError("Browser worker response timed out")
                    chunk = os.read(fd, max_bytes + 2 - len(buf))
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if b"\n" in chunk:
                        break
            return bytes(buf)
    return stream.readline(max_bytes + 2)


class BrowserSession:
    """Reuse one isolated Chromium subprocess per phase with a fresh BrowserContext per case."""

    def __init__(self, *, max_packets: int = MAX_BATCH_PACKETS) -> None:
        if type(max_packets) is not int or not 1 <= max_packets <= MAX_BATCH_PACKETS:
            raise ValueError("Browser session packet limit must be bounded")
        self._max_packets = max_packets
        self._packets = 0
        self._closed = False
        self._process: subprocess.Popen | None = None
        self._token: Token[BrowserSession | None] | None = None

    def __enter__(self) -> BrowserSession:
        self._token = _ACTIVE_BROWSER_SESSION.set(self)
        return self

    def __exit__(self, *_exc: object) -> None:
        try:
            self.close()
        finally:
            if self._token is not None:
                _ACTIVE_BROWSER_SESSION.reset(self._token)
                self._token = None

    def _ensure_process(self) -> subprocess.Popen:
        if self._process is None or self._process.poll() is not None:
            self._terminate_child()
            self._process = subprocess.Popen(
                [BROWSER_PYTHON, "-m", "qualification.application.workflow_browser", "--batch"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                bufsize=0,
            )
        return self._process

    def _terminate_child(self, *, graceful: bool = False) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        if graceful:
            # Let the batch child observe stdin EOF and close Playwright/Chromium
            # cleanly before forcibly terminating its process group.
            try:
                process.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            # Give a failing or stalled child a brief chance to run browser.close()
            # (Playwright spawns Chromium detached from the Python process group).
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
        if process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass
        _kill_process_group(process)

    def close(self) -> None:
        self._closed = True
        self._terminate_child(graceful=True)

    def observe(
        self,
        request: ApplicationHttp,
        *,
        execution_pk: int,
        policy: str,
        observations: list[dict],
        admin_cookie: str,
    ) -> dict:
        if self._closed:
            raise ValueError("Browser session is closed")
        encoded, expected = _build_packet(
            request,
            execution_pk=execution_pk,
            policy=policy,
            observations=observations,
            admin_cookie=admin_cookie,
        )
        if self._packets >= self._max_packets:
            raise ValueError("Browser session exceeded its packet bound")
        self._packets += 1
        process = self._ensure_process()
        stdin, stdout = process.stdin, process.stdout
        if stdin is None or stdout is None:
            self._terminate_child()
            raise BrowserObservationError()
        try:
            stdin.write(encoded + b"\n")
            stdin.flush()
            raw = _read_bounded_line(
                stdout,
                max_bytes=MAX_RESPONSE_BYTES,
                timeout=OBSERVE_TIMEOUT_SECONDS,
            )
        except (OSError, TimeoutError):
            self._terminate_child()
            raise BrowserObservationError() from None
        if not raw.endswith(b"\n"):
            self._terminate_child()
            raise BrowserObservationError(_extract_failure_line(raw.strip()))
        payload = raw[:-1].rstrip(b"\r")
        if len(payload) > MAX_RESPONSE_BYTES or b"\n" in payload:
            self._terminate_child()
            raise BrowserObservationError()
        if payload != json.dumps(expected, sort_keys=True).encode():
            line = _extract_failure_line(payload)
            self._terminate_child()
            raise BrowserObservationError(line)
        return expected


def observe_rendered_workflow(
    request: ApplicationHttp,
    *,
    execution_pk: int,
    policy: str,
    observations: list[dict],
    admin_cookie: str,
) -> dict:
    """Run one isolated browser observation; retain only fixed scalar evidence."""
    active_session = _ACTIVE_BROWSER_SESSION.get()
    if active_session is not None:
        return active_session.observe(
            request,
            execution_pk=execution_pk,
            policy=policy,
            observations=observations,
            admin_cookie=admin_cookie,
        )
    encoded, expected = _build_packet(
        request,
        execution_pk=execution_pk,
        policy=policy,
        observations=observations,
        admin_cookie=admin_cookie,
    )
    process = subprocess.Popen(
        [BROWSER_PYTHON, "-m", "qualification.application.workflow_browser"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(encoded, timeout=OBSERVE_TIMEOUT_SECONDS)
    finally:
        # The child owns a fresh process group, including its browser processes.
        _kill_process_group(process)
    if process.returncode != 0:
        raise BrowserObservationError(_extract_failure_line(output))
    if output != json.dumps(expected, sort_keys=True).encode():
        raise BrowserObservationError()
    return expected


def _render_in_browser(browser, packet: dict, *, assets: dict[str, bytes] | None = None) -> dict:
    """Execute real shipped JavaScript in a fresh isolated BrowserContext."""
    validate_packet(packet)
    origin = packet["origin"]
    expected_origin = urlsplit(origin)
    errors = []
    expected_assets = source_admin_assets() if assets is None else assets
    verified = set()
    asset_request = ApplicationHttp(origin, request_timeout=5)
    context = browser.new_context(viewport={"width": 1440, "height": 1000})
    try:
        name, value = packet["cookie"].split("=", 1)
        context.add_cookies(
            [{"name": name, "value": value, "url": origin, "httpOnly": True, "sameSite": "Lax"}]
        )

        def route_request(route):
            target = urlsplit(route.request.url)
            if (target.scheme, target.netloc) == (
                expected_origin.scheme,
                expected_origin.netloc,
            ) and route.request.method == "GET":
                try:
                    if not fulfill_admin_asset(route, asset_request, expected_assets, verified):
                        route.continue_()
                except Exception:
                    if not errors:
                        errors.append(True)
                    try:
                        route.abort()
                    except Exception:
                        pass
            else:
                route.abort()

        context.route("**/*", route_request)
        page = context.new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda _error: errors.append(True) if not errors else None)
        path = f"/admin/django_ray/raytaskexecution/{packet['execution_pk']}/change/"
        response = page.goto(origin + path, wait_until="domcontentloaded")
        if response is None or response.status != 200 or page.url != origin + path:
            raise ValueError("Admin page was not authenticated")
        panel = page.locator("#django-ray-workflow-diagnostics")
        panel.locator(":scope > summary").click()
        page.wait_for_function("""() => document.querySelector(
            '[data-workflow-diagnostics-status]')?.textContent ===
            'Workflow diagnostics loaded.'""")
        if packet["policy"] == "terminal_only":
            if panel.locator("[data-workflow-current-graph-panel]").count() != 0:
                raise ValueError("Terminal-only reporting advertised a graph")
            if not terminal_only_explanation_visible(panel.inner_text()):
                raise ValueError("Terminal-only explanation was not rendered")
        else:
            for number, expected in enumerate(packet["attempts"], 1):
                graph = panel.locator(f'[data-workflow-graph-attempt="{number}"]')
                graph.locator(":scope > summary").click()
                state = "ready" if expected["admin_status"] == "AVAILABLE" else "unavailable"
                page.wait_for_function(
                    """({number, state}) => document.querySelector(
                    `[data-workflow-graph-attempt="${number}"]`)
                    ?.dataset.hydrationState === state""",
                    arg={"number": number, "state": state},
                )
                nodes = graph.locator(".django-ray-workflow-graph__node")
                edges = graph.locator(".django-ray-workflow-graph__connector")
                expected_nodes = expected["nodes"] if state == "ready" else 0
                expected_edges = expected["edges"] if state == "ready" else 0
                if nodes.count() != expected_nodes or edges.count() != expected_edges:
                    raise ValueError("Rendered graph counts disagree with API")
                if state == "ready":
                    if not graph.locator(".django-ray-workflow-graph__content").is_visible():
                        raise ValueError("Rendered graph is hidden")
                    failed = graph.locator(
                        '.django-ray-workflow-graph__node[data-state="FAILED"]'
                    ).count()
                    if (failed > 0) != (expected["state"] == "FAILED"):
                        raise ValueError("Rendered failure state disagrees with API")
                    pending = graph.locator(
                        '.django-ray-workflow-graph__node[data-state="PENDING"]'
                    ).count()
                    if pending != expected.get("pending_nodes", 0):
                        raise ValueError("Rendered unstarted nodes disagree with API")
                    if graph.locator(
                        '.django-ray-workflow-graph__node[data-state="RUNNING"]'
                    ).count():
                        raise ValueError("Terminal graph contains running nodes")
                    # A path element without geometry does not prove visible edges.
                    page.wait_for_function(
                        """number => [...document.querySelectorAll(
                        `[data-workflow-graph-attempt="${number}"] .django-ray-workflow-graph__connector`
                    )].every(edge => Boolean(edge.getAttribute('d')))""",
                        arg=number,
                    )
                elif expected["admin_status"] == "LIMIT_EXCEEDED":
                    if (
                        "LIMIT EXCEEDED" not in graph.inner_text()
                        or "paginated workflow API" not in graph.inner_text()
                    ):
                        raise ValueError("Admin display-limit guidance was not rendered")
                    if graph.locator(".django-ray-workflow-graph__content").is_visible():
                        raise ValueError("Over-limit graph content was displayed")
                elif "disabled" not in graph.inner_text().lower():
                    raise ValueError("Disabled explanation was not rendered")
        if errors or verified != set(ADMIN_ASSETS):
            raise ValueError("Rendered Admin JavaScript or asset verification failed")
        return {
            "status": "passed",
            "attempts_rendered": len(packet["attempts"]),
            "policy": packet["policy"],
            "javascript_errors": 0,
            "admin_assets": asset_identities(expected_assets),
        }
    finally:
        context.close()


def render(packet: dict) -> dict:
    """Execute real shipped JavaScript and inspect its visible terminal state."""
    validate_packet(packet)
    playwright = importlib.import_module("playwright.sync_api")
    with playwright.sync_playwright() as api:
        browser = api.chromium.launch(headless=True)
        try:
            return _render_in_browser(browser, packet)
        finally:
            browser.close()


def _failure_location(error: BaseException) -> int | None:
    location = None
    trace = error.__traceback__
    while trace is not None:
        if trace.tb_frame.f_code.co_filename == __file__:
            location = trace.tb_lineno
        trace = trace.tb_next
    return location


def serve_batch(*, stdin=None, stdout=None, max_packets: int = MAX_BATCH_PACKETS) -> int:
    """Serve bounded NDJSON observations using one Chromium process and fresh contexts."""
    input_stream = sys.stdin.buffer if stdin is None else stdin
    output_stream = sys.stdout.buffer if stdout is None else stdout
    playwright = importlib.import_module("playwright.sync_api")
    assets = source_admin_assets()

    def _handle_term(_signum, _frame):
        raise SystemExit(143)

    previous_term = (
        signal.signal(signal.SIGTERM, _handle_term) if hasattr(signal, "SIGTERM") else None
    )
    try:
        with playwright.sync_playwright() as api:
            browser = api.chromium.launch(headless=True)
            try:
                handled = 0
                while True:
                    raw = input_stream.readline(MAX_PACKET_BYTES + 2)
                    if not raw:
                        return 0
                    if (
                        handled >= max_packets
                        or not raw.endswith(b"\n")
                        or len(raw) > MAX_PACKET_BYTES + 1
                    ):
                        raise ValueError("Browser batch packet exceeds its bound")
                    line = raw[:-1].rstrip(b"\r")
                    if len(line) > MAX_PACKET_BYTES:
                        raise ValueError("Browser batch packet exceeds its bound")
                    result = _render_in_browser(browser, json.loads(line), assets=assets)
                    output_stream.write(json.dumps(result, sort_keys=True).encode() + b"\n")
                    output_stream.flush()
                    handled += 1
            finally:
                browser.close()
    except Exception as error:
        # Never print browser exceptions, URLs, DOM content or session cookies.
        output_stream.write(
            json.dumps(
                {"status": "failed", "line": _failure_location(error)}, sort_keys=True
            ).encode()
            + b"\n"
        )
        output_stream.flush()
        return 1
    finally:
        if previous_term is not None:
            signal.signal(signal.SIGTERM, previous_term)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--batch"]:
        return serve_batch()
    if args:
        sys.stdout.write(json.dumps({"status": "failed", "line": None}, sort_keys=True))
        return 1
    try:
        payload = sys.stdin.buffer.read(MAX_PACKET_BYTES + 1)
        if len(payload) > MAX_PACKET_BYTES:
            raise ValueError("Browser packet exceeds its bound")
        result = render(json.loads(payload))
        sys.stdout.write(json.dumps(result, sort_keys=True))
        return 0
    except Exception as error:
        # Never print browser exceptions, URLs, DOM content or session cookies.
        sys.stdout.write(
            json.dumps({"status": "failed", "line": _failure_location(error)}, sort_keys=True)
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
