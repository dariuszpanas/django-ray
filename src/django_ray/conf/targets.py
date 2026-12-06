"""Named multi-cluster Ray target configuration and isolated HTTP policy (#700).

Kept as a pure leaf module below ``conf.validation``, ``runner.ray_job``, and
``observability`` so target settings, URI canonicalization, and runtime-only
HTTP auth/TLS policies can be shared without circular imports.

Runtime credentials in ``HEADERS`` and TLS CA bundle paths in ``TLS_VERIFY``
are never persisted to the database and are omitted from ``repr()`` output.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured

from django_ray.conf.defaults import (
    TARGET_POOL_MAX_TARGETS,
    TARGET_PRIORITY_MAX,
    TARGET_PRIORITY_MIN,
    TARGET_STATES,
    TARGET_WEIGHT_MAX,
)

_TARGET_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_HTTP_HEADER_NAME_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}$")
_ALLOWED_RAY_ADDRESS_SCHEMES = frozenset({"http", "https", "ray"})
_ALLOWED_HTTP_SCHEMES = frozenset({"http", "https"})
_MAX_TARGET_HEADERS = 64
_MAX_HEADER_VALUE_CHARS = 8192
_MAX_AUTH_TOKEN_CHARS = 8192
_MAX_AUTH_TOKEN_FILE_BYTES = 16 * 1024
_MAX_TLS_VERIFY_PATH_CHARS = 4096
_ALLOWED_TARGET_KEYS = frozenset(
    {
        "RAY_ADDRESS",
        "DASHBOARD_URL",
        "STATE_API_ADDRESS",
        "HEADERS",
        "AUTH_TOKEN",
        "AUTH_TOKEN_PATH",
        "TLS_VERIFY",
        "WEIGHT",
        "PRIORITY",
        "STATE",
    }
)


class TargetHttpPolicyAmbiguityError(ImproperlyConfigured):
    """Raised when one bare Ray address maps to conflicting target HTTP policies."""


class TargetAuthTokenError(ImproperlyConfigured):
    """Raised when a target's file-backed auth secret cannot be read or validated."""


def _target_label(target_key: str | None) -> str:
    return f" for target {target_key!r}" if target_key else ""


def read_target_auth_token_file(path: str, *, target_key: str | None = None) -> str:
    """Read and validate a file-backed Ray target bearer secret without leaking content.

    Error messages intentionally avoid words matched by default redaction
    patterns so operational logs retain actionable failure causes without
    exposing filesystem paths or secret bytes.
    """
    suffix = _target_label(target_key)
    try:
        with open(path, "rb") as fh:
            raw = fh.read(_MAX_AUTH_TOKEN_FILE_BYTES + 1)
    except OSError as error:
        raise TargetAuthTokenError(f"Ray target auth file could not be read{suffix}") from error
    if len(raw) > _MAX_AUTH_TOKEN_FILE_BYTES:
        raise TargetAuthTokenError(f"Ray target auth file exceeds maximum allowed size{suffix}")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise TargetAuthTokenError(f"Ray target auth file is not valid UTF-8{suffix}") from error
    value = decoded.strip(" \t\r\n")
    if not value:
        raise TargetAuthTokenError(f"Ray target auth file is empty{suffix}")
    if len(value) > _MAX_AUTH_TOKEN_CHARS or _has_forbidden_uri_chars(value):
        raise TargetAuthTokenError(f"Ray target auth file contains invalid characters{suffix}")
    return value


def _find_ray_authentication_error(exc: BaseException) -> BaseException | None:
    """Walk an exception chain to locate a Ray HTTP 401/403 or target auth error."""
    ray_exceptions = sys.modules.get("ray.exceptions")
    ray_auth_cls = getattr(ray_exceptions, "AuthenticationError", None)
    requests_mod = sys.modules.get("requests")
    http_error_cls = getattr(getattr(requests_mod, "exceptions", None), "HTTPError", None)

    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        marker = id(current)
        if marker in seen:
            continue
        seen.add(marker)
        if isinstance(current, TargetAuthTokenError):
            return current
        if isinstance(ray_auth_cls, type) and isinstance(current, ray_auth_cls):
            return current
        if isinstance(http_error_cls, type) and isinstance(current, http_error_cls):
            response = getattr(current, "response", None)
            if getattr(response, "status_code", None) in (401, 403):
                return current
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)
        for arg in current.args:
            if isinstance(arg, BaseException):
                stack.append(arg)
    return None


def is_ray_authentication_error(exc: BaseException) -> bool:
    """Return True if ``exc`` (or its chain) is a Ray 401/403 or target auth failure."""
    return _find_ray_authentication_error(exc) is not None


def format_ray_authentication_error(
    exc: BaseException,
    *,
    target_key: str | None = None,
) -> str:
    """Return a secret-free diagnostic that survives default redaction intact."""
    matched = _find_ray_authentication_error(exc) or exc
    if isinstance(matched, TargetAuthTokenError):
        return str(matched)

    status_code = getattr(getattr(matched, "response", None), "status_code", None)
    detail = "authentication rejected"
    if status_code == 401:
        detail = "HTTP 401, authentication required"
    elif status_code == 403:
        detail = "HTTP 403, authentication rejected"
    else:
        try:
            raw_message = str(matched)
        except Exception:
            raw_message = ""
        if raw_message.startswith(
            ("Authentication required", "Token authentication is enabled on this client")
        ):
            detail = "HTTP 401, authentication required"
        elif raw_message.startswith("Authentication failed"):
            detail = "HTTP 403, authentication rejected"

    suffix = _target_label(target_key)
    return (
        f"Ray cluster authentication failed{suffix} ({detail}): "
        "verify RAY_AUTH_MODE and cluster auth settings"
    )


def isolated_submission_init_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``headers`` that skips ambient Ray token lookup on init.

    Ray 2.61+ enables token authentication by default and raises
    ``AuthenticationError`` from ``get_auth_headers_if_auth_enabled(headers)``
    when no ambient token exists and ``headers`` has no ``Authorization`` key.
    Supplying a temporary empty ``Authorization`` header during
    ``SubmissionClient.__init__`` is thread-safe and prevents ambient lookup;
    callers must immediately replace ``client._headers`` with the exact
    isolated header mapping before issuing any HTTP request.
    """
    init_headers = dict(headers)
    if not any(key.lower() == "authorization" for key in init_headers):
        init_headers["Authorization"] = ""
    return init_headers


@dataclass(frozen=True, slots=True)
class RayTargetHttpPolicy:
    """Runtime-only HTTP auth headers and TLS verification policy for one target."""

    target_key: str | None
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    tls_verify: bool | str = True
    auth_token_path: str | None = field(default=None, repr=False)

    def headers_dict(self) -> dict[str, str]:
        """Return a fresh mutable copy of this target's declared HTTP headers."""
        resolved = dict(self.headers)
        if self.auth_token_path is not None:
            secret = read_target_auth_token_file(
                self.auth_token_path,
                target_key=self.target_key,
            )
            resolved["Authorization"] = f"Bearer {secret}"
        return resolved

    def header_fingerprint(self) -> tuple[tuple[str, str], ...]:
        """Return a canonical pool-key fingerprint for declared headers."""
        return tuple(sorted((name.lower(), value) for name, value in self.headers))

    def pool_fingerprint(
        self,
    ) -> (
        tuple[tuple[tuple[str, str], ...], tuple[str, bool | str]]
        | tuple[tuple[tuple[str, str], ...], tuple[str, bool | str], tuple[str, str]]
    ):
        """Return a cache-key tuple isolating headers, auth file path, and TLS verify."""
        verify_key: tuple[str, bool | str] = (
            ("bool", self.tls_verify)
            if isinstance(self.tls_verify, bool)
            else ("path", self.tls_verify)
        )
        if self.auth_token_path is not None:
            return (
                self.header_fingerprint(),
                verify_key,
                ("auth_token_path", self.auth_token_path),
            )
        return (self.header_fingerprint(), verify_key)


@dataclass(frozen=True, slots=True)
class RayTargetConfig:
    """Validated configuration for one named Ray target in ``DJANGO_RAY['TARGETS']``."""

    key: str
    ray_address: str
    canonical_ray_address: str
    dashboard_url: str | None = None
    state_api_address: str | None = None
    canonical_state_api_address: str | None = None
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    auth_token: str | None = field(default=None, repr=False)
    auth_token_path: str | None = field(default=None, repr=False)
    tls_verify: bool | str = True
    weight: int = 1
    priority: int = 0
    state: str = "active"

    @property
    def effective_state_api_address(self) -> str | None:
        """Return explicit ``STATE_API_ADDRESS`` or HTTP(S) ``RAY_ADDRESS`` default."""
        if self.state_api_address is not None:
            return self.state_api_address
        if "://" in self.ray_address:
            scheme = urlsplit(self.ray_address).scheme.lower()
            if scheme in _ALLOWED_HTTP_SCHEMES:
                return self.ray_address
        return None

    @property
    def http_policy(self) -> RayTargetHttpPolicy:
        """Return the isolated runtime HTTP policy for this target."""
        effective_headers = self.headers
        if self.auth_token is not None:
            effective_headers = (*effective_headers, ("Authorization", f"Bearer {self.auth_token}"))
        return RayTargetHttpPolicy(
            target_key=self.key,
            headers=effective_headers,
            tls_verify=self.tls_verify,
            auth_token_path=self.auth_token_path,
        )


def _has_forbidden_uri_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in value)


def _validate_target_ray_address(value: object, *, label: str) -> tuple[str, str]:
    """Validate and canonicalize a target ``RAY_ADDRESS`` URI."""
    if type(value) is not str or not value:
        raise ImproperlyConfigured(f"django-ray: {label} must be a non-empty string")
    if _has_forbidden_uri_chars(value):
        raise ImproperlyConfigured(
            f"django-ray: {label} must not contain whitespace or control characters"
        )
    if value == "auto":
        return value, "auto"

    if "://" in value:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if scheme not in _ALLOWED_RAY_ADDRESS_SCHEMES:
            raise ImproperlyConfigured(
                f"django-ray: {label} scheme must be one of http, https, or ray"
            )
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise ImproperlyConfigured(f"django-ray: {label} must not embed credentials")
        if not parsed.hostname:
            raise ImproperlyConfigured(f"django-ray: {label} must specify a valid hostname")
        try:
            port = parsed.port
        except ValueError as error:
            raise ImproperlyConfigured(f"django-ray: {label} must specify a valid port") from error
        if parsed.query or parsed.fragment or "?" in value or "#" in value:
            raise ImproperlyConfigured(f"django-ray: {label} must not contain query or fragment")
        if "\\" in parsed.path:
            raise ImproperlyConfigured(f"django-ray: {label} path is invalid")
        if scheme == "ray" and parsed.path not in {"", "/"}:
            raise ImproperlyConfigured(f"django-ray: {label} ray:// address must not have a path")
        if any(segment == ".." for segment in parsed.path.split("/")):
            raise ImproperlyConfigured(
                f"django-ray: {label} path must not contain traversal segments"
            )
        host = parsed.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        netloc = f"{host}:{port}" if port is not None else host
        canonical = f"{scheme}://{netloc}{parsed.path.rstrip('/')}"
        return value, canonical

    parsed = urlsplit(f"ray://{value}")
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or not parsed.hostname
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ImproperlyConfigured(
            f"django-ray: {label} must be 'auto', host:port, or an HTTP(S)/ray URI"
        )
    try:
        port = parsed.port
    except ValueError as error:
        raise ImproperlyConfigured(f"django-ray: {label} must specify a valid port") from error
    if port is None:
        raise ImproperlyConfigured(f"django-ray: {label} host address must include a port")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    return value, f"{host}:{port}"


def _validate_target_http_url(
    value: object,
    *,
    label: str,
    strip_trailing_slash: bool = False,
) -> tuple[str | None, str | None]:
    """Validate an optional HTTP(S) URL (``DASHBOARD_URL`` or ``STATE_API_ADDRESS``)."""
    if value is None:
        return None, None
    if type(value) is not str or not value:
        raise ImproperlyConfigured(f"django-ray: {label} must be None or a non-empty HTTP(S) URL")
    if _has_forbidden_uri_chars(value) or "\\" in value:
        raise ImproperlyConfigured(
            f"django-ray: {label} must not contain whitespace, backslashes, or control characters"
        )
    parsed = urlsplit(value)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_HTTP_SCHEMES:
        raise ImproperlyConfigured(f"django-ray: {label} must use http or https")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ImproperlyConfigured(f"django-ray: {label} must not embed credentials")
    if not parsed.hostname:
        raise ImproperlyConfigured(f"django-ray: {label} must specify a valid hostname")
    try:
        port = parsed.port
    except ValueError as error:
        raise ImproperlyConfigured(f"django-ray: {label} must specify a valid port") from error
    if parsed.query or parsed.fragment or "?" in value or "#" in value:
        raise ImproperlyConfigured(f"django-ray: {label} must not contain query or fragment")
    if any(segment == ".." for segment in parsed.path.split("/")):
        raise ImproperlyConfigured(f"django-ray: {label} path must not contain traversal segments")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    canonical = f"{scheme}://{netloc}{parsed.path.rstrip('/')}"
    normalized = value.rstrip("/") if strip_trailing_slash else value
    return normalized, canonical


def _validate_target_headers(raw: object, *, label: str) -> tuple[tuple[str, str], ...]:
    """Validate runtime-only per-target HTTP headers without leaking values in errors."""
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        raise ImproperlyConfigured(f"django-ray: {label} must be a mapping of header strings")
    if len(raw) > _MAX_TARGET_HEADERS:
        raise ImproperlyConfigured(
            f"django-ray: {label} must define at most {_MAX_TARGET_HEADERS} headers"
        )
    seen_lower: set[str] = set()
    items: list[tuple[str, str]] = []
    for name, value in raw.items():
        if type(name) is not str or not _HTTP_HEADER_NAME_PATTERN.fullmatch(name):
            raise ImproperlyConfigured(f"django-ray: {label} contains an invalid HTTP header name")
        lowered = name.lower()
        if lowered in seen_lower:
            raise ImproperlyConfigured(
                f"django-ray: {label} contains duplicate case-insensitive header {name!r}"
            )
        if type(value) is not str or len(value) > _MAX_HEADER_VALUE_CHARS:
            raise ImproperlyConfigured(
                f"django-ray: {label}[{name!r}] must be a string of at most "
                f"{_MAX_HEADER_VALUE_CHARS} characters"
            )
        if "\r" in value or "\n" in value or "\x00" in value:
            raise ImproperlyConfigured(
                f"django-ray: {label}[{name!r}] must not contain CR, LF, or NUL characters"
            )
        seen_lower.add(lowered)
        items.append((name, value))
    return tuple(items)


def _validate_target_auth_token(raw: object, *, label: str) -> str | None:
    """Validate optional runtime-only ``AUTH_TOKEN`` without echoing its value."""
    if raw is None:
        return None
    if type(raw) is not str or not raw or len(raw) > _MAX_AUTH_TOKEN_CHARS:
        raise ImproperlyConfigured(
            f"django-ray: {label} must be None or a non-empty string of at most "
            f"{_MAX_AUTH_TOKEN_CHARS} characters"
        )
    if _has_forbidden_uri_chars(raw):
        raise ImproperlyConfigured(
            f"django-ray: {label} must not contain whitespace or control characters"
        )
    return raw


def _validate_target_auth_token_path(raw: object, *, label: str) -> str | None:
    """Validate optional file-backed ``AUTH_TOKEN_PATH`` without opening the file yet."""
    if raw is None:
        return None
    if (
        type(raw) is not str
        or not raw.strip()
        or len(raw) > _MAX_TLS_VERIFY_PATH_CHARS
        or "\x00" in raw
        or "\r" in raw
        or "\n" in raw
    ):
        raise ImproperlyConfigured(
            f"django-ray: {label} must be None or a non-empty file path string"
        )
    return raw


def _validate_target_tls_verify(raw: object, *, label: str) -> bool | str:
    """Validate per-target ``TLS_VERIFY`` boolean or CA bundle path."""
    if isinstance(raw, bool):
        return raw
    if type(raw) is str:
        if (
            not raw.strip()
            or len(raw) > _MAX_TLS_VERIFY_PATH_CHARS
            or "\x00" in raw
            or "\r" in raw
            or "\n" in raw
        ):
            raise ImproperlyConfigured(
                f"django-ray: {label} must be a bool or non-empty CA bundle path string"
            )
        return raw
    raise ImproperlyConfigured(
        f"django-ray: {label} must be a bool or non-empty CA bundle path string"
    )


def canonical_target_address(address: str) -> str | None:
    """Return canonical Ray address string if valid, else ``None``."""
    try:
        _, canonical = _validate_target_ray_address(address, label="RAY_ADDRESS")
    except ImproperlyConfigured:
        return None
    return canonical


def parse_targets_config(config: Mapping[str, Any] | None) -> dict[str, RayTargetConfig]:
    """Validate and parse ``DJANGO_RAY['TARGETS']`` into immutable target configs."""
    if config is None:
        return {}
    raw_targets = config.get("TARGETS")
    if raw_targets is None:
        return {}
    if not isinstance(raw_targets, Mapping):
        raise ImproperlyConfigured("django-ray: TARGETS must be a mapping of target definitions")

    parsed: dict[str, RayTargetConfig] = {}
    for target_key, spec in raw_targets.items():
        if type(target_key) is not str or not _TARGET_KEY_PATTERN.fullmatch(target_key):
            raise ImproperlyConfigured(
                f"django-ray: TARGETS key {target_key!r} must match '^[a-z0-9][a-z0-9_.-]{{0,63}}$'"
            )
        prefix = f"TARGETS[{target_key!r}]"
        if not isinstance(spec, Mapping):
            raise ImproperlyConfigured(f"django-ray: {prefix} must be a mapping")
        unknown_keys = set(spec) - _ALLOWED_TARGET_KEYS
        if unknown_keys:
            names = ", ".join(sorted(str(k) for k in unknown_keys))
            raise ImproperlyConfigured(f"django-ray: {prefix} has unsupported keys: {names}")
        if "RAY_ADDRESS" not in spec:
            raise ImproperlyConfigured(f"django-ray: {prefix}['RAY_ADDRESS'] is required")

        ray_address, canonical_ray_address = _validate_target_ray_address(
            spec["RAY_ADDRESS"],
            label=f"{prefix}['RAY_ADDRESS']",
        )
        dashboard_url, _ = _validate_target_http_url(
            spec.get("DASHBOARD_URL"),
            label=f"{prefix}['DASHBOARD_URL']",
            strip_trailing_slash=True,
        )
        state_api_address, canonical_state_api_address = _validate_target_http_url(
            spec.get("STATE_API_ADDRESS"),
            label=f"{prefix}['STATE_API_ADDRESS']",
            strip_trailing_slash=False,
        )
        headers = _validate_target_headers(
            spec.get("HEADERS"),
            label=f"{prefix}['HEADERS']",
        )
        auth_token = _validate_target_auth_token(
            spec.get("AUTH_TOKEN"),
            label=f"{prefix}['AUTH_TOKEN']",
        )
        auth_token_path = _validate_target_auth_token_path(
            spec.get("AUTH_TOKEN_PATH"),
            label=f"{prefix}['AUTH_TOKEN_PATH']",
        )
        if auth_token is not None and auth_token_path is not None:
            raise ImproperlyConfigured(
                f"django-ray: {prefix} cannot set both AUTH_TOKEN and AUTH_TOKEN_PATH"
            )
        if (auth_token is not None or auth_token_path is not None) and any(
            name.lower() == "authorization" for name, _value in headers
        ):
            raise ImproperlyConfigured(
                f"django-ray: {prefix} cannot combine AUTH_TOKEN or AUTH_TOKEN_PATH "
                "with an Authorization header in HEADERS"
            )
        tls_verify = _validate_target_tls_verify(
            spec.get("TLS_VERIFY", True),
            label=f"{prefix}['TLS_VERIFY']",
        )

        weight = spec.get("WEIGHT", 1)
        if type(weight) is not int or not 1 <= weight <= TARGET_WEIGHT_MAX:
            raise ImproperlyConfigured(
                f"django-ray: {prefix}['WEIGHT'] must be an integer between 1 and "
                f"{TARGET_WEIGHT_MAX}"
            )

        priority = spec.get("PRIORITY", 0)
        if type(priority) is not int or not TARGET_PRIORITY_MIN <= priority <= TARGET_PRIORITY_MAX:
            raise ImproperlyConfigured(
                f"django-ray: {prefix}['PRIORITY'] must be an integer between "
                f"{TARGET_PRIORITY_MIN} and {TARGET_PRIORITY_MAX}"
            )

        state = spec.get("STATE", "active")
        if type(state) is not str or state not in TARGET_STATES:
            valid_states = tuple(sorted(TARGET_STATES))
            raise ImproperlyConfigured(
                f"django-ray: {prefix}['STATE'] must be one of {valid_states}, got {state!r}"
            )

        parsed[target_key] = RayTargetConfig(
            key=target_key,
            ray_address=ray_address,
            canonical_ray_address=canonical_ray_address,
            dashboard_url=dashboard_url,
            state_api_address=state_api_address,
            canonical_state_api_address=canonical_state_api_address,
            headers=headers,
            auth_token=auth_token,
            auth_token_path=auth_token_path,
            tls_verify=tls_verify,
            weight=weight,
            priority=priority,
            state=state,
        )

    return parsed


def validate_targets_config(config: Mapping[str, Any] | None) -> None:
    """Validate ``DJANGO_RAY['TARGETS']`` configuration."""
    parse_targets_config(config)


def get_target_config(
    config: Mapping[str, Any] | None,
    target_key: str,
) -> RayTargetConfig | None:
    """Return one validated named target config by key, or ``None`` if absent."""
    if type(target_key) is not str or not target_key:
        return None
    return parse_targets_config(config).get(target_key)


def iter_target_trusted_addresses(config: Mapping[str, Any] | None) -> Iterator[str]:
    """Yield every trusted ``RAY_ADDRESS`` and ``STATE_API_ADDRESS`` from ``TARGETS``."""
    for target in parse_targets_config(config).values():
        yield target.ray_address
        if target.state_api_address is not None:
            yield target.state_api_address


def resolve_target_http_policy(
    config: Mapping[str, Any] | None,
    *,
    target_key: str | None = None,
    address: str | None = None,
) -> RayTargetHttpPolicy | None:
    """Resolve isolated runtime HTTP policy by target key or unambiguous address.

    Returns ``None`` when no named target matches (preserving legacy single-cluster
    fallback behavior). Fails closed with ``TargetHttpPolicyAmbiguityError`` if
    multiple named targets share ``address`` with differing ``HEADERS`` or
    ``TLS_VERIFY`` settings so credentials can never bleed across targets.
    """
    targets = parse_targets_config(config)

    if target_key is not None:
        matched = targets.get(target_key)
        if matched is None:
            raise ImproperlyConfigured(
                f"django-ray: unknown Ray target {target_key!r} in DJANGO_RAY['TARGETS']"
            )
        if address is not None:
            canonical = canonical_target_address(address)
            allowed_addresses = {
                addr
                for addr in (matched.canonical_ray_address, matched.canonical_state_api_address)
                if addr is not None
            }
            if canonical is None or canonical not in allowed_addresses:
                raise ImproperlyConfigured(
                    f"django-ray: Ray address does not belong to target {target_key!r}"
                )
        return matched.http_policy

    if not targets or not address:
        return None
    canonical = canonical_target_address(address)
    if canonical is None:
        return None

    matches = [
        target
        for target in targets.values()
        if target.canonical_ray_address == canonical
        or target.canonical_state_api_address == canonical
    ]
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0].http_policy

    distinct_policies = {target.http_policy.pool_fingerprint() for target in matches}
    if len(distinct_policies) > 1:
        matched_keys = ", ".join(sorted(target.key for target in matches))
        raise TargetHttpPolicyAmbiguityError(
            "django-ray: Ray address matches multiple TARGETS entries with conflicting "
            f"HEADERS or TLS_VERIFY policies ({matched_keys}); pass target_key explicitly"
        )
    return matches[0].http_policy


def normalize_target_pool(
    raw_targets: object,
    *,
    config: Mapping[str, Any] | None,
    setting_name: str = "TASKS backend OPTIONS['RAY_TARGETS']",
) -> tuple[str, ...]:
    """Validate an ordered non-empty pool of named target keys against ``TARGETS``."""
    if isinstance(raw_targets, (str, bytes)) or not isinstance(raw_targets, Sequence):
        raise ImproperlyConfigured(
            f"django-ray: {setting_name} must be a non-empty sequence of target key strings"
        )
    if not raw_targets:
        raise ImproperlyConfigured(
            f"django-ray: {setting_name} must contain at least one named Ray target"
        )
    if len(raw_targets) > TARGET_POOL_MAX_TARGETS:
        raise ImproperlyConfigured(
            f"django-ray: {setting_name} must contain at most {TARGET_POOL_MAX_TARGETS} targets"
        )

    configured_targets = parse_targets_config(config)
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_targets:
        if type(item) is not str or not _TARGET_KEY_PATTERN.fullmatch(item):
            raise ImproperlyConfigured(
                f"django-ray: {setting_name} target key {item!r} must match "
                "'^[a-z0-9][a-z0-9_.-]{0,63}$'"
            )
        if item in seen:
            raise ImproperlyConfigured(
                f"django-ray: {setting_name} contains duplicate target key {item!r}"
            )
        if item not in configured_targets:
            raise ImproperlyConfigured(
                f"django-ray: {setting_name} references unknown Ray target {item!r} "
                "not defined in DJANGO_RAY['TARGETS']"
            )
        seen.add(item)
        normalized.append(item)
    return tuple(normalized)


def encode_target_pool(target_keys: Sequence[str]) -> str:
    """Serialize validated target-pool keys into canonical compact JSON."""
    if isinstance(target_keys, (str, bytes)) or not isinstance(target_keys, Sequence):
        raise ValueError("target_keys must be a sequence of target key strings")
    if not target_keys or len(target_keys) > TARGET_POOL_MAX_TARGETS:
        raise ValueError(
            f"target_keys must contain between 1 and {TARGET_POOL_MAX_TARGETS} target keys"
        )
    seen: set[str] = set()
    normalized: list[str] = []
    for key in target_keys:
        if type(key) is not str or not _TARGET_KEY_PATTERN.fullmatch(key):
            raise ValueError(f"invalid Ray target key {key!r}")
        if key in seen:
            raise ValueError(f"duplicate Ray target key {key!r}")
        seen.add(key)
        normalized.append(key)
    return json.dumps(normalized, separators=(",", ":"))


def decode_target_pool(raw_pool: str | None) -> tuple[str, ...]:
    """Decode and strictly validate a persisted ``ray_target_pool`` JSON string."""
    if raw_pool is None or raw_pool == "":
        return ()
    if type(raw_pool) is not str:
        raise ValueError("ray_target_pool must be a JSON string or None")
    try:
        decoded = json.loads(raw_pool)
    except ValueError as error:
        raise ValueError("ray_target_pool is not valid JSON") from error
    if not isinstance(decoded, list) or not decoded or len(decoded) > TARGET_POOL_MAX_TARGETS:
        raise ValueError(
            f"ray_target_pool must decode to a list of 1..{TARGET_POOL_MAX_TARGETS} target keys"
        )
    seen: set[str] = set()
    normalized: list[str] = []
    for key in decoded:
        if type(key) is not str or not _TARGET_KEY_PATTERN.fullmatch(key):
            raise ValueError(f"ray_target_pool contains invalid target key {key!r}")
        if key in seen:
            raise ValueError(f"ray_target_pool contains duplicate target key {key!r}")
        seen.add(key)
        normalized.append(key)
    return tuple(normalized)


__all__ = [
    "RayTargetConfig",
    "RayTargetHttpPolicy",
    "TargetAuthTokenError",
    "TargetHttpPolicyAmbiguityError",
    "canonical_target_address",
    "decode_target_pool",
    "encode_target_pool",
    "format_ray_authentication_error",
    "get_target_config",
    "is_ray_authentication_error",
    "isolated_submission_init_headers",
    "iter_target_trusted_addresses",
    "normalize_target_pool",
    "parse_targets_config",
    "read_target_auth_token_file",
    "resolve_target_http_policy",
    "validate_targets_config",
]
