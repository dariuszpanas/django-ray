"""Cloud publication keys keep result integrity without sharing a purge target."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from types import SimpleNamespace
from typing import Any

import pytest

from django_ray import result_storage as storage
from django_ray.input_storage import (
    EXTERNAL_INPUT_PLACEHOLDER,
    InputPayloadValidationError,
    load_task_input,
)
from django_ray.ray_job_request_storage import (
    RayJobRequestStorageError,
    ray_job_request_reference_content_identity,
)
from django_ray.runtime import entrypoint


@pytest.mark.parametrize(("scheme", "name"), [("s3", "S3"), ("gs", "GCS")])
def test_publication_keys_are_canonical_and_result_only(scheme: str, name: str) -> None:
    config = {
        f"RESULT_STORAGE_{name}_BUCKET": "bucket",
        f"RESULT_STORAGE_{name}_PREFIX": "tenant é",
        f"INPUT_STORAGE_{name}_BUCKET": "bucket",
        f"INPUT_STORAGE_{name}_PREFIX": "tenant é",
    }
    digest = hashlib.sha256(b"{}").digest()
    nonce = bytes(range(16))
    token = base64.urlsafe_b64encode(digest + nonce).decode("ascii")
    ref = f"{scheme}://bucket/tenant%20%C3%A9/v2/{token}.json?bytes=2"
    assert storage.is_valid_result_reference(ref)
    assert storage.canonicalize_result_reference(ref, config) == ref
    assert storage.result_reference_aliases(ref, config) == {ref}
    assert storage._parse_result_reference(ref).digest == digest.hex()
    assert storage._object_key_digest(f"v2/{token}.json") is None
    for invalid in (
        ref.replace(token, token[:-1]),
        ref.replace(token, token + "="),
        ref.replace(token, "+" + token[1:]),
        ref.replace("/v2/", "/v3/"),
        ref.replace("tenant%20%C3%A9", "tenant é"),
        ref.replace("bucket/", "other/"),
        ref.replace("/v2/", "/nested/v2/"),
        ref.replace(scheme, scheme.upper(), 1),
    ):
        with pytest.raises(storage.ResultStorageError):
            storage.canonicalize_result_reference(invalid, config)
    with pytest.raises(InputPayloadValidationError, match="reference is invalid"):
        load_task_input(
            args_json=EXTERNAL_INPUT_PLACEHOLDER,
            kwargs_json=EXTERNAL_INPUT_PLACEHOLDER,
            input_reference=ref,
            config=config,
        )
    for candidate in (ref, f"rq2ref:v1:{ref}"):
        with pytest.raises(RayJobRequestStorageError):
            ray_job_request_reference_content_identity(candidate)


def test_cloud_publication_fits_longest_supported_prefix() -> None:
    digest = "0" * 64
    size = storage._MAX_REFERENCE_BYTE_COUNT
    original = storage._build_object_key("", digest)
    prefix = "a" * (500 - len(f"s3://bucket/{original}?bytes={size}") - 1)
    config = {
        "RESULT_STORAGE_BACKEND": "s3",
        "RESULT_STORAGE_S3_BUCKET": "bucket",
        "RESULT_STORAGE_S3_PREFIX": prefix,
    }
    storage.validate_storage_configuration(config)
    with pytest.raises(storage.ResultStorageError):
        storage._build_object_key(prefix, digest, publication_id=b"short")
    key = storage._build_object_key(prefix, digest, publication_id=b"a" * 16)
    reference = storage._object_reference(scheme="s3", bucket="bucket", key=key, size_bytes=size)
    assert len(reference) <= 500
    assert storage.canonicalize_result_reference(reference, config) == reference


def test_lost_upload_response_retries_one_object_and_verifies_its_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"value": "x" * 1024}
    body = json.dumps(payload).encode()
    keys: list[str] = []

    class AlreadyStoredError(Exception):
        code = 412

    def put_object(**kwargs: Any) -> None:
        keys.append(kwargs["Key"])
        assert kwargs["IfNoneMatch"] == "*" and kwargs["Body"] == body
        if len(keys) == 1:
            raise TimeoutError
        raise AlreadyStoredError

    def get_object(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["Key"] == keys[0]
        return {"Body": io.BytesIO(body), "ContentLength": len(body)}

    client = SimpleNamespace(put_object=put_object, get_object=get_object)
    backend = storage.S3ResultStorage(bucket="bucket", client=client)
    monkeypatch.setattr(storage, "get_result_storage_backend", lambda _settings: backend)
    monkeypatch.setattr(entrypoint, "get_settings", lambda: {"MAX_RESULT_SIZE_BYTES": 10})
    monkeypatch.setattr(entrypoint, "_RESULT_STORAGE_STORE_BACKOFF_SECONDS", (0.0, 0.0))
    value, reference = entrypoint._prepare_completion_result(
        payload,
        task_execution_pk=None,
        attempt_number=None,
        execution_generation=None,
        allow_result_offload=True,
    )
    assert value is None and reference is not None
    assert len(keys) == 2 and keys[0] == keys[1]
    assert reference == f"s3://bucket/{keys[0]}?bytes={len(body)}"
    body = b"!" * len(body)
    with pytest.raises(storage.ResultStorageIntegrityError):
        backend.load(reference=reference)
