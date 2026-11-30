"""Priority/weighted Ray target pool selection and pre-submit circuit breaker (#700).

Provides thread-safe, bounded claim/submission-time target selection for
``TASKS[alias]["OPTIONS"]["RAY_TARGETS"]`` pools:

- Excludes ``draining`` targets from new selections while leaving already-pinned
  attempts untouched for polling, cancellation, reconciliation, and State/Log reads.
- Orders eligible active targets by ``PRIORITY`` ascending (lowest tier number
  first, e.g., ``0`` primary before ``10`` failover), using deterministic Smooth
  Weighted Round-Robin (SWRR) proportional to ``WEIGHT`` within each priority tier.
- Tracks per-target circuit-breaker cooldowns keyed by ``(target_key, canonical_ray_address)``
  so unreachable heads skip repeated TCP connect timeouts without poisoning a
  reconfigured address.
- Enforces single-flight half-open probing once a target's cooldown expires so
  concurrent claims do not stampede a recovering head.
- Classifies the finite set of pre-submit target transport failures eligible for
  same-attempt failover strictly before ``submit_job`` crosses the wire
  (``request_started == False``).
"""

from __future__ import annotations

import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from django_ray.conf.defaults import DEFAULTS
from django_ray.conf.targets import RayTargetConfig, is_ray_authentication_error
from django_ray.runner.errors import TargetPoolUnavailableError

_TRANSIENT_GATEWAY_STATUS_CODES = frozenset({502, 503, 504})
_TRANSIENT_RAY_HTTP_STATUS_RE = re.compile(
    r"^Request failed with status code (502|503|504)(?::|\b)"
)
_MAX_CIRCUIT_ENTRIES = 1024
_MAX_TIER_STATES = 512
_MIN_PROBE_TTL_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class TargetCandidate:
    """One ordered target candidate produced by :class:`TargetPoolSelector`."""

    target: RayTargetConfig
    is_probe: bool = False


@dataclass(slots=True)
class _CircuitEntry:
    open_until: float = 0.0
    consecutive_failures: int = 0
    probe_in_flight: bool = False
    probe_deadline: float = 0.0


def target_failover_settings(config: Mapping[str, Any]) -> tuple[float, int, float]:
    """Return ``(cooldown_seconds, max_candidates, budget_seconds)`` from settings."""
    cooldown = float(
        config.get("TARGET_FAILOVER_COOLDOWN_SECONDS", DEFAULTS["TARGET_FAILOVER_COOLDOWN_SECONDS"])
    )
    max_candidates = int(
        config.get("TARGET_FAILOVER_MAX_CANDIDATES", DEFAULTS["TARGET_FAILOVER_MAX_CANDIDATES"])
    )
    budget = float(
        config.get("TARGET_FAILOVER_BUDGET_SECONDS", DEFAULTS["TARGET_FAILOVER_BUDGET_SECONDS"])
    )
    return max(0.0, cooldown), max(1, max_candidates), max(0.0, budget)


def _has_tls_error_in_chain(exc: BaseException, *, requests_mod: Any) -> bool:
    """Return True if ``exc`` or any linked cause, context, or wrapped arg is a TLS error."""
    ssl_types: list[type[BaseException]] = [ssl.SSLError]
    if requests_mod is not None:
        ssl_types.append(requests_mod.exceptions.SSLError)
    try:
        from urllib3.exceptions import SSLError as Urllib3SSLError
    except ImportError:
        pass
    else:
        ssl_types.append(Urllib3SSLError)
    tls_tuple = tuple(ssl_types)

    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, tls_tuple):
            return True
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)
        for arg in current.args:
            if isinstance(arg, BaseException):
                stack.append(arg)
    return False


def is_failover_eligible_pre_submit_error(exc: BaseException) -> bool:
    """Return True iff ``exc`` is a pre-submit target transport/gateway failure.

    Only call this for exceptions raised during remote client initialization/ping
    or RuntimeEnv upload strictly before ``request_started = True``. Local
    configuration, TLS certificate/CA errors (including Ray version-check
    ``ConnectionError`` wrappers carrying an ``SSLError`` in ``__context__``),
    storage/binding/integrity errors, auth rejections (401/403), and client
    errors (4xx) never qualify.
    """
    try:
        import requests
    except ImportError:
        requests = None  # type: ignore[assignment]

    if _has_tls_error_in_chain(exc, requests_mod=requests):
        return False
    if is_ray_authentication_error(exc):
        return False

    if requests is not None:
        if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
            return True
        if isinstance(exc, requests.exceptions.HTTPError):
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            return status_code in _TRANSIENT_GATEWAY_STATUS_CODES

    if isinstance(exc, (ConnectionError, TimeoutError, socket.gaierror)):
        return True

    if isinstance(exc, RuntimeError) and _TRANSIENT_RAY_HTTP_STATUS_RE.match(str(exc)):
        return True

    return False


class TargetPoolSelector:
    """Thread-safe priority/weighted target selector with per-target circuit breaker."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._circuits: dict[tuple[str, str], _CircuitEntry] = {}
        self._tier_weights: dict[
            tuple[tuple[str, ...], int, tuple[tuple[str, int], ...]],
            dict[str, int],
        ] = {}

    def clear(self) -> None:
        """Reset all circuit-breaker and weighted-selection state."""
        with self._lock:
            self._circuits.clear()
            self._tier_weights.clear()

    def _order_tier_swrr_locked(
        self,
        pool_signature: tuple[str, ...],
        priority: int,
        tier_targets: list[RayTargetConfig],
    ) -> list[RayTargetConfig]:
        if len(tier_targets) <= 1:
            return list(tier_targets)

        tier_key = (
            pool_signature,
            priority,
            tuple((target.key, target.weight) for target in tier_targets),
        )
        current_weights = self._tier_weights.get(tier_key)
        if current_weights is None:
            if len(self._tier_weights) >= _MAX_TIER_STATES:
                oldest = next(iter(self._tier_weights))
                del self._tier_weights[oldest]
            current_weights = {target.key: 0 for target in tier_targets}
            self._tier_weights[tier_key] = current_weights

        total_weight = sum(target.weight for target in tier_targets)
        for target in tier_targets:
            current_weights[target.key] += target.weight

        primary = max(tier_targets, key=lambda target: (current_weights[target.key], target.weight))
        current_weights[primary.key] -= total_weight

        remaining = [target for target in tier_targets if target.key != primary.key]
        remaining.sort(
            key=lambda target: (current_weights[target.key], target.weight),
            reverse=True,
        )
        return [primary, *remaining]

    def select_candidates(
        self,
        pool_keys: Sequence[str],
        configured_targets: Mapping[str, RayTargetConfig],
        *,
        max_candidates: int = 4,
        claim_probe: bool = True,
        probe_ttl_seconds: float = _MIN_PROBE_TTL_SECONDS,
        now: float | None = None,
    ) -> list[TargetCandidate]:
        """Return ordered active target candidates for one submission attempt.

        Returns an empty list when no target in ``pool_keys`` is currently
        configured with ``state == "active"`` (caller must fail closed).
        When active targets exist but every one is inside its cooldown window,
        returns a single earliest-expiring target as a bounded last-resort probe
        so transient cluster restarts remain retryable rather than failing as
        non-retryable configuration errors.
        """
        active: list[RayTargetConfig] = []
        seen: set[str] = set()
        for key in pool_keys:
            if key in seen:
                continue
            seen.add(key)
            target = configured_targets.get(key)
            if target is not None and target.state == "active":
                active.append(target)
        if not active:
            return []

        cap = max(1, int(max_candidates))
        pool_signature = tuple(pool_keys)
        effective_probe_ttl = max(_MIN_PROBE_TTL_SECONDS, float(probe_ttl_seconds))

        with self._lock:
            ts = self._clock() if now is None else float(now)
            eligible: list[RayTargetConfig] = []
            probe_ready_keys: set[tuple[str, str]] = set()
            cooled_down: list[tuple[float, RayTargetConfig]] = []
            occupied_probes = 0

            for target in active:
                ckey = (target.key, target.canonical_ray_address)
                entry = self._circuits.get(ckey)
                if entry is None or entry.open_until <= 0.0:
                    eligible.append(target)
                elif ts < entry.open_until:
                    cooled_down.append((entry.open_until, target))
                elif entry.probe_in_flight and ts < entry.probe_deadline:
                    occupied_probes += 1
                else:
                    eligible.append(target)
                    probe_ready_keys.add(ckey)

            if not eligible:
                if not cooled_down:
                    if occupied_probes > 0:
                        raise TargetPoolUnavailableError(
                            "All active Ray targets in pool currently have half-open probes "
                            "in flight"
                        )
                    return []
                cooled_down.sort(
                    key=lambda item: (item[0], item[1].priority, -item[1].weight),
                )
                return [TargetCandidate(target=cooled_down[0][1], is_probe=False)]

            by_priority: dict[int, list[RayTargetConfig]] = {}
            for target in eligible:
                by_priority.setdefault(target.priority, []).append(target)

            ordered: list[RayTargetConfig] = []
            for priority in sorted(by_priority):
                tier_ordered = self._order_tier_swrr_locked(
                    pool_signature,
                    priority,
                    by_priority[priority],
                )
                ordered.extend(tier_ordered)
                if len(ordered) >= cap:
                    break

            selected = ordered[:cap]
            candidates: list[TargetCandidate] = []
            for target in selected:
                ckey = (target.key, target.canonical_ray_address)
                is_probe = False
                if claim_probe and ckey in probe_ready_keys:
                    entry = self._circuits.get(ckey)
                    if entry is not None:
                        entry.probe_in_flight = True
                        entry.probe_deadline = ts + effective_probe_ttl
                        is_probe = True
                candidates.append(TargetCandidate(target=target, is_probe=is_probe))
            return candidates

    def record_success(self, target_key: str, canonical_ray_address: str) -> None:
        """Close the circuit breaker for a target after a confirmed submission."""
        ckey = (target_key, canonical_ray_address)
        with self._lock:
            self._circuits.pop(ckey, None)

    def record_failure(
        self,
        target_key: str,
        canonical_ray_address: str,
        *,
        cooldown_seconds: float,
        now: float | None = None,
    ) -> None:
        """Open (or re-open) the circuit breaker after a definite pre-submit failure."""
        ckey = (target_key, canonical_ray_address)
        cooldown = max(0.0, float(cooldown_seconds))
        with self._lock:
            if cooldown <= 0.0:
                self._circuits.pop(ckey, None)
                return
            ts = self._clock() if now is None else float(now)
            entry = self._circuits.get(ckey)
            if entry is None:
                if len(self._circuits) >= _MAX_CIRCUIT_ENTRIES:
                    oldest = next(iter(self._circuits))
                    del self._circuits[oldest]
                entry = _CircuitEntry()
                self._circuits[ckey] = entry
            entry.consecutive_failures += 1
            entry.open_until = ts + cooldown
            entry.probe_in_flight = False
            entry.probe_deadline = 0.0

    def release_probe(self, target_key: str, canonical_ray_address: str) -> None:
        """Release a claimed half-open probe slot without changing cooldown state."""
        ckey = (target_key, canonical_ray_address)
        with self._lock:
            entry = self._circuits.get(ckey)
            if entry is not None:
                entry.probe_in_flight = False
                entry.probe_deadline = 0.0

    def is_in_cooldown(
        self,
        target_key: str,
        canonical_ray_address: str,
        *,
        now: float | None = None,
    ) -> bool:
        """Return whether ``(target_key, canonical_ray_address)`` is currently cooling down."""
        ckey = (target_key, canonical_ray_address)
        with self._lock:
            entry = self._circuits.get(ckey)
            if entry is None or entry.open_until <= 0.0:
                return False
            ts = self._clock() if now is None else float(now)
            return ts < entry.open_until


_DEFAULT_TARGET_POOL_SELECTOR = TargetPoolSelector()


def get_default_target_pool_selector() -> TargetPoolSelector:
    """Return the process-wide target pool selector and circuit breaker."""
    return _DEFAULT_TARGET_POOL_SELECTOR


def clear_target_pool_state() -> None:
    """Reset process-wide target pool selection and circuit-breaker state."""
    _DEFAULT_TARGET_POOL_SELECTOR.clear()


__all__ = [
    "TargetCandidate",
    "TargetPoolSelector",
    "TargetPoolUnavailableError",
    "clear_target_pool_state",
    "get_default_target_pool_selector",
    "is_failover_eligible_pre_submit_error",
    "target_failover_settings",
]
