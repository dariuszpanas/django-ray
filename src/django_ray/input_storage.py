"""Durable storage helpers for oversized task inputs.

The database keeps the historical ``args_json``/``kwargs_json`` pair for
ordinary inputs.  When the combined, versioned envelope exceeds the configured
threshold, this module stores the envelope through a retrievable payload
backend and leaves JSON ``null`` placeholders for legacy workers.  Such a
worker fails while unpacking the input rather than calling application code
with fabricated empty arguments.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.utils import timezone

from django_ray.conf.settings import get_settings
from django_ray.result_storage import (
    FilesystemResultStorage,
    GCSResultStorage,
    PayloadStorageBackend,
    ResultStorageError,
    ResultStorageIntegrityError,
    S3ResultStorage,
    _parse_payload_reference,
    _validate_object_reference,
)

if TYPE_CHECKING:
    from django_ray.models import TaskInputPayload


INPUT_ENVELOPE_SCHEMA = "django-ray.task-input"
INPUT_ENVELOPE_VERSION = 1
EXTERNAL_INPUT_PLACEHOLDER = "null"


class InputPayloadError(RuntimeError):
    """Base error for durable task-input preparation and retrieval."""


class InputPayloadValidationError(InputPayloadError):
    """Raised when task input or a stored reference violates the protocol."""


class InputPayloadStorageError(InputPayloadError):
    """Raised when a configured durable storage operation fails."""


@dataclass(frozen=True)
class PreparedTaskInput:
    """Database fields and immutable payload metadata prepared at enqueue."""

    args_json: str
    kwargs_json: str
    input_reference: str | None = None
    serialized_payload: str | None = None
    digest: str | None = None
    size_bytes: int | None = None
    envelope_version: int | None = None
    backend: str | None = None

    @property
    def is_external(self) -> bool:
        """Return whether this input uses a durable storage reference."""
        return self.input_reference is not None


@dataclass(frozen=True)
class InputReferenceMetadata:
    """Validated metadata encoded by a durable input reference."""

    backend: str
    digest: str
    size_bytes: int


def _serialize_json(value: Any, *, description: str) -> str:
    try:
        return json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise InputPayloadValidationError(
            f"Task {description} must be JSON-serializable"
        ) from error


def _serialize_canonical_json(value: Any, *, description: str) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as error:
        raise InputPayloadValidationError(
            f"Task {description} must be JSON-serializable"
        ) from error


def _serialize_envelope(args: list[Any], kwargs: dict[str, Any]) -> str:
    envelope = {
        "args": args,
        "kwargs": kwargs,
        "schema": INPUT_ENVELOPE_SCHEMA,
        "version": INPUT_ENVELOPE_VERSION,
    }
    try:
        return json.dumps(
            envelope,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as error:
        raise InputPayloadValidationError("Task inputs must be JSON-serializable") from error


def _deserialize_inline(args_json: str, kwargs_json: str) -> tuple[list[Any], dict[str, Any]]:
    try:
        args = json.loads(args_json)
        kwargs = json.loads(kwargs_json)
    except (TypeError, json.JSONDecodeError) as error:
        raise InputPayloadValidationError("Inline task input contains invalid JSON") from error
    if not isinstance(args, list):
        raise InputPayloadValidationError("Inline task args must decode to a list")
    if not isinstance(kwargs, dict):
        raise InputPayloadValidationError("Inline task kwargs must decode to an object")
    return args, kwargs


def _deserialize_envelope(serialized_payload: str) -> tuple[list[Any], dict[str, Any]]:
    try:
        envelope = json.loads(serialized_payload)
    except (TypeError, json.JSONDecodeError) as error:
        raise InputPayloadValidationError("Stored task input contains invalid JSON") from error

    if not isinstance(envelope, dict):
        raise InputPayloadValidationError("Stored task input envelope must be an object")
    expected_keys = {"args", "kwargs", "schema", "version"}
    if set(envelope) != expected_keys:
        raise InputPayloadValidationError("Stored task input envelope has invalid fields")
    if envelope["schema"] != INPUT_ENVELOPE_SCHEMA:
        raise InputPayloadValidationError("Stored task input envelope has an unknown schema")
    if envelope["version"] != INPUT_ENVELOPE_VERSION:
        raise InputPayloadValidationError("Stored task input envelope version is unsupported")

    args = envelope["args"]
    kwargs = envelope["kwargs"]
    if not isinstance(args, list):
        raise InputPayloadValidationError("Stored task input args must be a list")
    if not isinstance(kwargs, dict):
        raise InputPayloadValidationError("Stored task input kwargs must be an object")
    if _serialize_envelope(args, kwargs) != serialized_payload:
        raise InputPayloadValidationError("Stored task input envelope is not canonical")
    return args, kwargs


def _optional_threshold(config: dict[str, Any]) -> int | None:
    threshold = config.get("MAX_INLINE_INPUT_SIZE_BYTES")
    if threshold is None:
        return None
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 0:
        raise InputPayloadValidationError(
            "MAX_INLINE_INPUT_SIZE_BYTES must be a non-negative integer or None"
        )
    return threshold


def _configured_backend_name(config: dict[str, Any]) -> str:
    value = config.get("INPUT_STORAGE_BACKEND")
    if not isinstance(value, str) or value not in {"filesystem", "s3", "gcs"}:
        raise InputPayloadValidationError(
            "INPUT_STORAGE_BACKEND must select filesystem, s3, or gcs"
        )
    return value


def _required_string(config: dict[str, Any], name: str) -> str:
    value = config.get(name)
    if not isinstance(value, str) or not value:
        raise InputPayloadValidationError(f"{name} must be configured for durable task inputs")
    return value


def _configured_prefix(config: dict[str, Any], name: str) -> str:
    value = config.get(name)
    if value is None:
        return "django-ray/inputs"
    if not isinstance(value, str):
        raise InputPayloadValidationError(f"{name} must be a string")
    return value


def _storage_backend(config: dict[str, Any]) -> tuple[str, PayloadStorageBackend]:
    backend_name = _configured_backend_name(config)
    try:
        if backend_name == "filesystem":
            return backend_name, FilesystemResultStorage(
                _required_string(config, "INPUT_STORAGE_FILESYSTEM_PATH")
            )
        if backend_name == "s3":
            endpoint = config.get("INPUT_STORAGE_S3_ENDPOINT_URL")
            region = config.get("INPUT_STORAGE_S3_REGION")
            return backend_name, S3ResultStorage(
                bucket=_required_string(config, "INPUT_STORAGE_S3_BUCKET"),
                prefix=_configured_prefix(config, "INPUT_STORAGE_S3_PREFIX"),
                endpoint_url=str(endpoint) if endpoint else None,
                region_name=str(region) if region else None,
            )
        return backend_name, GCSResultStorage(
            bucket=_required_string(config, "INPUT_STORAGE_GCS_BUCKET"),
            prefix=_configured_prefix(config, "INPUT_STORAGE_GCS_PREFIX"),
        )
    except ResultStorageError as error:
        raise InputPayloadStorageError("Failed to initialize durable task input storage") from error


def _validated_reference(reference: str, config: dict[str, Any]) -> InputReferenceMetadata:
    parsed = None
    try:
        parsed = _parse_payload_reference(reference, allow_encoding_legacy=True)
    except ResultStorageError:
        pass
    if parsed is None:
        raise InputPayloadValidationError("Task input reference is invalid") from None

    if parsed.scheme == "resultfs":
        _required_string(config, "INPUT_STORAGE_FILESYSTEM_PATH")
        backend = "filesystem"
    elif parsed.scheme == "s3":
        bucket = _required_string(config, "INPUT_STORAGE_S3_BUCKET")
        prefix = _configured_prefix(config, "INPUT_STORAGE_S3_PREFIX")
        authorized = False
        try:
            _validate_object_reference(
                parsed,
                scheme="s3",
                bucket=bucket,
                prefix=prefix,
            )
            authorized = True
        except ResultStorageError:
            pass
        if not authorized:
            raise InputPayloadValidationError(
                "Task input reference does not match configured input storage"
            ) from None
        backend = "s3"
    elif parsed.scheme == "gs":
        bucket = _required_string(config, "INPUT_STORAGE_GCS_BUCKET")
        prefix = _configured_prefix(config, "INPUT_STORAGE_GCS_PREFIX")
        authorized = False
        try:
            _validate_object_reference(
                parsed,
                scheme="gs",
                bucket=bucket,
                prefix=prefix,
            )
            authorized = True
        except ResultStorageError:
            pass
        if not authorized:
            raise InputPayloadValidationError(
                "Task input reference does not match configured input storage"
            ) from None
        backend = "gcs"
    else:
        raise InputPayloadValidationError(
            "Task input reference does not select retrievable input storage"
        ) from None
    return InputReferenceMetadata(backend, parsed.digest, parsed.size_bytes)


def _storage_backend_for_reference(
    metadata: InputReferenceMetadata,
    config: dict[str, Any],
) -> PayloadStorageBackend:
    """Resolve an already authorized active or retained input namespace."""
    try:
        if metadata.backend == "filesystem":
            return FilesystemResultStorage(
                _required_string(config, "INPUT_STORAGE_FILESYSTEM_PATH")
            )
        if metadata.backend == "s3":
            endpoint = config.get("INPUT_STORAGE_S3_ENDPOINT_URL")
            region = config.get("INPUT_STORAGE_S3_REGION")
            return S3ResultStorage(
                bucket=_required_string(config, "INPUT_STORAGE_S3_BUCKET"),
                prefix=_configured_prefix(config, "INPUT_STORAGE_S3_PREFIX"),
                endpoint_url=str(endpoint) if endpoint else None,
                region_name=str(region) if region else None,
            )
        if metadata.backend == "gcs":
            return GCSResultStorage(
                bucket=_required_string(config, "INPUT_STORAGE_GCS_BUCKET"),
                prefix=_configured_prefix(config, "INPUT_STORAGE_GCS_PREFIX"),
            )
    except ResultStorageError:
        raise InputPayloadStorageError("Failed to initialize durable task input storage") from None
    raise InputPayloadValidationError("Task input reference backend is invalid") from None


def prepare_task_input(
    args: tuple[Any, ...] | list[Any],
    kwargs: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> PreparedTaskInput:
    """Serialize task input and externalize an oversized combined envelope."""
    if not isinstance(args, tuple | list):
        raise InputPayloadValidationError("Task args must be a tuple or list")
    if not isinstance(kwargs, dict):
        raise InputPayloadValidationError("Task kwargs must be an object")

    args_list = list(args)
    resolved_config = config if config is not None else get_settings()
    threshold = _optional_threshold(resolved_config)
    if threshold is None:
        args_json = _serialize_json(args_list, description="args")
        kwargs_json = _serialize_json(kwargs, description="kwargs")
        return PreparedTaskInput(args_json=args_json, kwargs_json=kwargs_json)

    args_json = _serialize_canonical_json(args_list, description="args")
    kwargs_json = _serialize_canonical_json(kwargs, description="kwargs")
    serialized_payload = (
        f'{{"args":{args_json},"kwargs":{kwargs_json},'
        f'"schema":"{INPUT_ENVELOPE_SCHEMA}","version":{INPUT_ENVELOPE_VERSION}}}'
    )
    payload_bytes = serialized_payload.encode("utf-8")
    if len(payload_bytes) <= threshold:
        return PreparedTaskInput(args_json=args_json, kwargs_json=kwargs_json)

    backend_name, storage = _storage_backend(resolved_config)
    try:
        reference = storage.store_payload(serialized_payload=serialized_payload)
    except (ResultStorageError, OSError, UnicodeError) as error:
        raise InputPayloadStorageError("Failed to persist durable task input") from error

    metadata = _validated_reference(reference, resolved_config)
    digest = hashlib.sha256(payload_bytes).hexdigest()
    if metadata.digest != digest or metadata.size_bytes != len(payload_bytes):
        raise InputPayloadValidationError(
            "Storage backend returned inconsistent task input metadata"
        )
    return PreparedTaskInput(
        args_json=EXTERNAL_INPUT_PLACEHOLDER,
        kwargs_json=EXTERNAL_INPUT_PLACEHOLDER,
        input_reference=reference,
        serialized_payload=serialized_payload,
        digest=digest,
        size_bytes=len(payload_bytes),
        envelope_version=INPUT_ENVELOPE_VERSION,
        backend=backend_name,
    )


def _verify_or_restore_input_payload(
    prepared: PreparedTaskInput,
    metadata: InputReferenceMetadata,
    resolved_config: dict[str, Any],
) -> None:
    """Verify existing immutable input bytes or re-store them without holding DB locks."""
    assert prepared.input_reference is not None
    assert prepared.serialized_payload is not None
    storage = _storage_backend_for_reference(metadata, resolved_config)
    try:
        stored_payload = storage.load(reference=prepared.input_reference)
    except ResultStorageIntegrityError as error:
        raise InputPayloadStorageError("Failed to reactivate durable task input") from error
    except (ResultStorageError, OSError, UnicodeError):
        stored_payload = None
    if stored_payload is not None:
        if stored_payload != prepared.serialized_payload:
            raise InputPayloadValidationError("Storage backend changed immutable task input bytes")
        restored_reference = prepared.input_reference
    else:
        try:
            restored_reference = storage.store_payload(
                serialized_payload=prepared.serialized_payload
            )
        except (ResultStorageError, OSError, UnicodeError) as error:
            raise InputPayloadStorageError("Failed to reactivate durable task input") from error
    if restored_reference != prepared.input_reference:
        try:
            restored_metadata = _validated_reference(restored_reference, resolved_config)
        except InputPayloadValidationError:
            restored_metadata = None
        if restored_metadata != metadata:
            raise InputPayloadValidationError(
                "Storage backend changed an immutable task input reference"
            )


def verify_or_restore_prepared_input(
    prepared: PreparedTaskInput,
    config: dict[str, Any] | None = None,
) -> None:
    """Verify or restore prepared external input bytes strictly outside DB locks."""
    if not prepared.is_external or prepared.input_reference is None:
        return
    if prepared.serialized_payload is None:
        raise InputPayloadValidationError("Prepared external task input is incomplete")
    resolved_config = config if config is not None else get_settings()
    metadata = _validated_reference(prepared.input_reference, resolved_config)
    _verify_or_restore_input_payload(prepared, metadata, resolved_config)


def register_task_input(
    prepared: PreparedTaskInput,
    config: dict[str, Any] | None = None,
    *,
    using: str | None = None,
    verify_storage: bool = True,
) -> TaskInputPayload | None:
    """Register input in the caller's transaction, optionally binding its database.

    When called outside an outer ``transaction.atomic()`` block, remote storage
    revalidation/reactivation runs strictly outside database row locks between
    two short transactions so S3/GCS I/O never holds ``SELECT ... FOR UPDATE``.
    """
    if not prepared.is_external:
        return None
    if (
        prepared.input_reference is None
        or prepared.serialized_payload is None
        or prepared.digest is None
        or prepared.size_bytes is None
        or prepared.envelope_version is None
        or prepared.backend is None
    ):
        raise InputPayloadValidationError("Prepared external task input is incomplete")

    from django.db import models, transaction

    from django_ray._storage_types import (
        _has_other_payload_registry_reference,
        _payload_registry_references,
    )
    from django_ray.models import InputPayloadKind, InputPayloadState, TaskInputPayload

    resolved_config = config if config is not None else get_settings()
    metadata = _validated_reference(prepared.input_reference, resolved_config)
    expected_metadata = (
        prepared.backend,
        prepared.digest,
        prepared.size_bytes,
    )
    actual_metadata = (metadata.backend, metadata.digest, metadata.size_bytes)
    if actual_metadata != expected_metadata:
        raise InputPayloadValidationError("Prepared task input metadata is inconsistent")

    # Native inputs and wrapped requests have disjoint canonical envelopes.
    # Validate prepared bytes, not only caller-supplied metadata, so concurrent
    # first writers cannot introduce both identities for one request object.
    try:
        _deserialize_envelope(prepared.serialized_payload)
        encoded_payload = prepared.serialized_payload.encode("utf-8")
    except (InputPayloadValidationError, UnicodeError, ValueError, RecursionError):
        raise InputPayloadValidationError("Prepared task input envelope is invalid") from None
    if (
        hashlib.sha256(encoded_payload).hexdigest() != prepared.digest
        or len(encoded_payload) != prepared.size_bytes
        or prepared.envelope_version != INPUT_ENVELOPE_VERSION
    ):
        raise InputPayloadValidationError("Prepared task input metadata is inconsistent")

    references = _payload_registry_references(prepared.input_reference, resolved_config)
    supplied_metadata = (
        InputPayloadKind.TASK_INPUT,
        prepared.backend,
        prepared.digest,
        prepared.size_bytes,
        prepared.envelope_version,
    )

    def _acquire_or_create_registry_row() -> tuple[TaskInputPayload, bool]:
        if _has_other_payload_registry_reference(
            prepared.input_reference or "", references, using=using, lock=True
        ):
            raise InputPayloadValidationError("Task input has another physical registry reference")
        # Current preparation emits canonical references. Keep existing legacy
        # identities usable, but never introduce a new alias after another writer
        # has checked for it. Old producers must remain stopped across upgrades.
        if prepared.input_reference != references.canonical and not (
            TaskInputPayload.objects.using(using)
            .select_for_update()
            .filter(reference=prepared.input_reference)
            .exists()
        ):
            raise InputPayloadValidationError(
                "New task inputs require a canonical registry reference"
            )

        now = timezone.now()
        row, was_created = (
            TaskInputPayload.objects.using(using)
            .select_for_update()
            .get_or_create(
                reference=prepared.input_reference,
                defaults={
                    "payload_kind": InputPayloadKind.TASK_INPUT,
                    "backend": prepared.backend,
                    "digest": prepared.digest,
                    "size_bytes": prepared.size_bytes,
                    "envelope_version": prepared.envelope_version,
                    "state": InputPayloadState.ACTIVE,
                    "last_used_at": now,
                },
            )
        )
        if not was_created:
            persisted_metadata = (
                row.payload_kind,
                row.backend,
                row.digest,
                row.size_bytes,
                row.envelope_version,
            )
            if persisted_metadata != supplied_metadata:
                raise InputPayloadValidationError(
                    "Existing task input registry metadata is inconsistent"
                )
        return row, was_created

    def _reactivate_locked_row(row: TaskInputPayload) -> TaskInputPayload:
        row_obj: Any = row
        update_fields = ["last_used_at"]
        row_obj.last_used_at = timezone.now()
        if row_obj.state == InputPayloadState.PURGED:
            row_obj.state = InputPayloadState.ACTIVE
            row_obj.purged_at = None
            row_obj.cleanup_error = ""
            update_fields.extend(["state", "purged_at", "cleanup_error"])
        row.save(using=using, update_fields=update_fields)
        return row

    atomic_ctx: Any = (
        transaction.atomic(using=using)
        if isinstance(TaskInputPayload.objects, models.Manager)
        else contextlib.nullcontext()
    )
    with atomic_ctx:
        payload, created = _acquire_or_create_registry_row()
        if not created:
            # Preparation happens before this registry lock. A concurrent purge may
            # have deleted its object and then rolled back the tombstone, or lost
            # the provider's acknowledgement. ACTIVE therefore does not prove that
            # the prepared bytes still exist, and a PURGED tombstone MUST always
            # restore external bytes before flipping state back to ACTIVE.
            if verify_storage or payload.state == InputPayloadState.PURGED:
                _verify_or_restore_input_payload(prepared, metadata, resolved_config)
            return _reactivate_locked_row(payload)
        return payload


def load_task_input(
    *,
    args_json: str,
    kwargs_json: str,
    input_reference: str | None,
    config: dict[str, Any] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Load and validate either legacy inline input or a durable envelope."""
    if input_reference is None:
        return _deserialize_inline(args_json, kwargs_json)
    if args_json != EXTERNAL_INPUT_PLACEHOLDER or kwargs_json != EXTERNAL_INPUT_PLACEHOLDER:
        raise InputPayloadValidationError(
            "External task input must use the legacy-worker safety placeholders"
        )

    resolved_config = config if config is not None else get_settings()
    metadata = _validated_reference(input_reference, resolved_config)
    storage = _storage_backend_for_reference(metadata, resolved_config)
    try:
        serialized_payload = storage.load(reference=input_reference)
    except (ResultStorageError, OSError, UnicodeError) as error:
        raise InputPayloadStorageError("Failed to load durable task input") from error
    if serialized_payload is None:
        raise InputPayloadStorageError("Durable task input payload is unavailable")

    payload_bytes = serialized_payload.encode("utf-8")
    if len(payload_bytes) != metadata.size_bytes:
        raise InputPayloadValidationError("Durable task input byte count does not match")
    digest = hashlib.sha256(payload_bytes).hexdigest()
    if digest != metadata.digest:
        raise InputPayloadValidationError("Durable task input digest does not match")
    return _deserialize_envelope(serialized_payload)


def delete_input_reference(
    reference: str,
    config: dict[str, Any] | None = None,
) -> None:
    """Validate and delete a durable input object for a purge transaction."""
    resolved_config = config if config is not None else get_settings()
    metadata = _validated_reference(reference, resolved_config)
    storage = _storage_backend_for_reference(metadata, resolved_config)
    try:
        storage.delete(reference=reference)
    except (ResultStorageError, OSError) as error:
        raise InputPayloadStorageError("Failed to delete durable task input") from error


__all__ = [
    "EXTERNAL_INPUT_PLACEHOLDER",
    "INPUT_ENVELOPE_SCHEMA",
    "INPUT_ENVELOPE_VERSION",
    "InputPayloadError",
    "InputPayloadStorageError",
    "InputPayloadValidationError",
    "InputReferenceMetadata",
    "PreparedTaskInput",
    "delete_input_reference",
    "load_task_input",
    "prepare_task_input",
    "register_task_input",
    "verify_or_restore_prepared_input",
]
