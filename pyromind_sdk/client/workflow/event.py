"""Decode results embedded in Studio workflow Kafka events."""

from __future__ import annotations

import base64
import json
import math
import sys
import zlib
from typing import Any, Dict, Mapping, Optional, Tuple, Type, Union

_DEFAULT_MAX_DECODED_BYTES = 16 * 1024 * 1024
_GZIP_BASE64 = "gzip+base64"
_ERROR_TYPES = (list, dict)
_WORKFLOW_RESULT_FIELDS = {"error": _ERROR_TYPES, "outputs": (list,)}
_NODE_RESULT_FIELDS = {"input": (list,), "outputs": (list,), "error": _ERROR_TYPES}
_JSON_TYPE_NAMES: Dict[Type[Any], str] = {list: "array", dict: "object"}


def _reject_non_finite_number(_number: str) -> None:
    raise ValueError("Non-finite numbers are not valid JSON")


def _parse_finite_float(number: str) -> float:
    value = float(number)
    if not math.isfinite(value):
        _reject_non_finite_number(number)
    return value


def _read_json(raw: Union[str, bytes], path: str) -> Any:
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        return json.loads(
            text,
            parse_constant=_reject_non_finite_number,
            parse_float=_parse_finite_float,
        )
    except (ValueError, RecursionError):
        raise ValueError(f"{path}: expected valid UTF-8 JSON") from None


def _copy_object(value: Any, path: str) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value.copy()
    raise ValueError(f"{path}: expected a JSON object")


def _gzip_payload(value: Any, path: str) -> Optional[str]:
    if not isinstance(value, dict):
        return None
    encoding = value.get("encoding")
    if encoding != _GZIP_BASE64:
        if "encoding" in value and "payload" in value:
            raise ValueError(f"{path}.encoding: expected gzip+base64")
        return None
    payload = value.get("payload")
    if not isinstance(payload, str) or not payload:
        raise ValueError(f"{path}.payload: expected a nonempty Base64 string")
    return payload


def _decode_payload(
    payload: str,
    path: str,
    expected_types: Tuple[Type[Any], ...],
    remaining: int,
    *,
    wbits: int,
) -> Tuple[Any, int]:
    try:
        compressed = base64.b64decode(payload, validate=True)
    except ValueError:
        raise ValueError(f"{path}: invalid Base64 payload") from None

    decompressor = zlib.decompressobj(wbits)
    try:
        raw = decompressor.decompress(compressed, min(remaining + 1, sys.maxsize))
    except zlib.error:
        raise ValueError(f"{path}: invalid compressed payload") from None

    if len(raw) > remaining:
        raise ValueError(f"{path}: exceeds max_decoded_bytes")
    if not decompressor.eof or decompressor.unused_data:
        raise ValueError(f"{path}: expected one complete compressed stream")

    value = _read_json(raw, path)
    if isinstance(value, expected_types):
        return value, len(raw)
    type_names = " or ".join(_JSON_TYPE_NAMES[expected] for expected in expected_types)
    raise ValueError(f"{path}: decoded payload must be a JSON {type_names}")


def decode_workflow_event(
    message: Union[Dict[str, Any], str, bytes],
    *,
    max_decoded_bytes: int = _DEFAULT_MAX_DECODED_BYTES,
) -> Dict[str, Any]:
    """Decode compressed results from an event dictionary or UTF-8 JSON.

    Decodes gzip+base64 workflow outputs, node results, error arrays and
    legacy error objects, plus zlib+base64 error messages. The limit applies to the
    sum of decompressed JSON bytes across the event.
    Raises ValueError for invalid events or payloads without modifying the input.
    """
    if (
        isinstance(max_decoded_bytes, bool)
        or not isinstance(max_decoded_bytes, int)
        or max_decoded_bytes < 0
    ):
        raise ValueError("max_decoded_bytes: expected a nonnegative integer")

    if isinstance(message, (str, bytes)):
        message = _read_json(message, "message")
    decoded = _copy_object(message, "message")
    data = _copy_object(decoded.get("data"), "data")
    decoded["data"] = data
    remaining = max_decoded_bytes

    def decode_fields(
        fields: Dict[str, Any],
        field_types: Mapping[str, Tuple[Type[Any], ...]],
        path: str,
    ) -> None:
        nonlocal remaining
        for field, expected_types in field_types.items():
            field_path = f"{path}.{field}"
            payload = _gzip_payload(fields.get(field), field_path)
            if payload is not None:
                fields[field], size = _decode_payload(
                    payload,
                    field_path,
                    expected_types,
                    remaining,
                    wbits=zlib.MAX_WBITS + 16,
                )
                remaining -= size

    decode_fields(data, _WORKFLOW_RESULT_FIELDS, "data")
    legacy_error = data.get("error_msg")
    if isinstance(legacy_error, str) and legacy_error:
        data["error_msg"], size = _decode_payload(
            legacy_error, "data.error_msg", (dict,), remaining, wbits=zlib.MAX_WBITS
        )
        remaining -= size
    elif legacy_error is not None and not isinstance(legacy_error, (dict, str)):
        raise ValueError("data.error_msg: expected a JSON object or a Base64 string")

    if "node" in data:
        data["node"] = _copy_object(data["node"], "data.node")
        decode_fields(data["node"], _NODE_RESULT_FIELDS, "data.node")
    if "nodes" in data:
        if not isinstance(data["nodes"], list):
            raise ValueError("data.nodes: expected a JSON array")
        nodes = []
        for index, value in enumerate(data["nodes"]):
            path = f"data.nodes[{index}]"
            node = _copy_object(value, path)
            decode_fields(node, _NODE_RESULT_FIELDS, path)
            nodes.append(node)
        data["nodes"] = nodes

    return decoded
