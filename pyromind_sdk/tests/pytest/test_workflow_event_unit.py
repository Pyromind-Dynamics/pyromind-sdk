from __future__ import annotations

import base64
import gzip
import json
import zlib
from copy import deepcopy

import pytest

from pyromind_sdk import decode_workflow_event


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _gzip_payload(value: object) -> dict[str, str]:
    compressed = gzip.compress(_json_bytes(value), mtime=0)
    return {
        "encoding": "gzip+base64",
        "payload": base64.b64encode(compressed).decode("ascii"),
    }


def test_decode_workflow_event_preserves_nodes_flags_and_unrelated_fields():
    input_values = [
        {"name": "epochs", "value": 12, "truncated": False, "size_bytes": 2}
    ]
    output_values = [
        {"name": "log", "value": "[Omit]", "truncated": True, "size_bytes": 4096},
        {"name": "score", "value": 0.125, "truncated": False, "size_bytes": 5},
    ]
    error = {"message": "工作流失败", "payload": "错误上下文"}
    node_error = {"reason": "ProcessFailed", "event": {"exit_code": 1}}
    event = {
        "event_type": "training_task_status_changed",
        "out_id": "agent#run",
        "metadata": {
            "run": "r1",
            "opaque": {"encoding": "gzip+base64", "payload": "untouched"},
        },
        "data": {
            "status": "Failed",
            "error": _gzip_payload(error),
            "error_msg": "",
            "nodes": [
                {
                    "node_code": "prepare",
                    "status": "Succeeded",
                    "input": "[Omit]",
                    "outputs": [],
                    "error": None,
                },
                {
                    "node_code": "train",
                    "status": "Failed",
                    "input": _gzip_payload(input_values),
                    "outputs": _gzip_payload(output_values),
                    "error": _gzip_payload(node_error),
                },
            ],
        },
    }
    original = deepcopy(event)
    expected = deepcopy(event)
    expected["data"]["error"] = error
    expected["data"]["nodes"][1].update(
        input=input_values, outputs=output_values, error=node_error
    )

    assert decode_workflow_event(event) == expected
    assert decode_workflow_event(expected) == expected
    assert event == original


@pytest.mark.parametrize(
    "outputs",
    [None, "[Omit]", [], [{"name": "result", "value": "模型", "truncated": False}]],
)
def test_decode_workflow_outputs_after_node_omission(outputs):
    data = {
        "outputs": _gzip_payload(outputs) if isinstance(outputs, list) else outputs,
        "nodes": [{"node_code": "export", "outputs": "[Omit]"}],
    }
    event = {"data": data}
    original = deepcopy(event)
    assert decode_workflow_event(event)["data"] == {**data, "outputs": outputs}
    assert event == original


def test_workflow_outputs_validate_shape_and_share_the_decoding_limit():
    with pytest.raises(ValueError, match=r"data\.outputs: .*JSON array"):
        decode_workflow_event({"data": {"outputs": _gzip_payload({"key": 1})}})

    outputs = [{"name": "result", "value": "中文", "truncated": False}]
    packed = _gzip_payload(outputs)
    event = {"data": {"outputs": packed, "nodes": [{"outputs": packed}]}}
    size = len(_json_bytes(outputs))
    with pytest.raises(ValueError, match=r"data\.nodes\[0\]\.outputs: exceeds"):
        decode_workflow_event(event, max_decoded_bytes=2 * size - 1)
    decoded = decode_workflow_event(event, max_decoded_bytes=2 * size)
    assert decoded["data"]["outputs"] == outputs


@pytest.mark.parametrize("wire_type", [str, bytes])
@pytest.mark.parametrize(
    "node_error",
    [
        {"message": "Process exited"},
        [{"message": "Process exited", "truncated": True}],
    ],
)
def test_decode_workflow_event_from_json_decodes_node_and_legacy_error(
    wire_type, node_error
):
    input_values = [{"name": "epochs", "value": 12, "truncated": False}]
    output_values = [{"name": "log", "value": "[Omit]", "truncated": True}]
    legacy_error = {"train": ["Process exited"]}
    event = {
        "event_type": "training_node_status_changed",
        "data": {
            "node_code": "train",
            "node": {
                "input": _gzip_payload(input_values),
                "outputs": _gzip_payload(output_values),
                "error": _gzip_payload(node_error),
                "feature": {"wandb_url": None},
            },
            "error_msg": base64.b64encode(
                zlib.compress(_json_bytes(legacy_error))
            ).decode("ascii"),
        },
    }
    wire_value = json.dumps(event) if wire_type is str else _json_bytes(event)

    assert decode_workflow_event(wire_value)["data"] == {
        "node_code": "train",
        "node": {
            "input": input_values,
            "outputs": output_values,
            "error": node_error,
            "feature": {"wandb_url": None},
        },
        "error_msg": legacy_error,
    }


def test_decode_workflow_event_preserves_workflow_and_embedded_node_error_arrays():
    workflow_error = [{"message": "工作流失败", "truncated": False}]
    node_error = [
        {"message": "Process exited", "truncated": False},
        {"message": "", "truncated": True},
    ]
    event = {
        "event_type": "training_task_status_changed",
        "data": {
            "error": _gzip_payload(workflow_error),
            "nodes": [
                {"node_code": "prepare", "error": None},
                {"node_code": "train", "error": _gzip_payload(node_error)},
                {"node_code": "export", "error": "[Omit]"},
                {"node_code": "finish", "error": _gzip_payload([])},
            ],
        },
    }
    original = deepcopy(event)
    decoded = decode_workflow_event(event)

    assert decoded["data"] == {
        "error": workflow_error,
        "nodes": [
            {"node_code": "prepare", "error": None},
            {"node_code": "train", "error": node_error},
            {"node_code": "export", "error": "[Omit]"},
            {"node_code": "finish", "error": []},
        ],
    }
    assert decode_workflow_event(decoded) == decoded
    assert event == original


def test_decode_workflow_event_reports_malformed_payload_path():
    event = {
        "data": {"node": {"outputs": {"encoding": "gzip+base64", "payload": "!!!"}}}
    }

    with pytest.raises(ValueError, match=r"data\.node\.outputs"):
        decode_workflow_event(event)


@pytest.mark.parametrize("extra_fields", [{}, {"size": 42}])
def test_decode_workflow_event_rejects_unsupported_encoding(extra_fields):
    event = {
        "data": {
            "error": {"encoding": "unsupported", "payload": "opaque", **extra_fields},
        }
    }

    with pytest.raises(
        ValueError, match=r"data\.error\.encoding: expected gzip\+base64"
    ):
        decode_workflow_event(event)


@pytest.mark.parametrize("number", ["NaN", "1e400", "-1e400"])
def test_decode_workflow_event_rejects_non_finite_numbers_in_json(number):
    event = '{"data": {}, "metadata": {"score": ' + number + "}}"

    with pytest.raises(ValueError, match="message: expected valid UTF-8 JSON"):
        decode_workflow_event(event)


def test_decode_workflow_event_rejects_float_overflow_in_compressed_json():
    compressed = gzip.compress(b'[{"name":"score","value":1e400}]', mtime=0)
    payload = base64.b64encode(compressed).decode("ascii")
    event = {
        "data": {"node": {"outputs": {"encoding": "gzip+base64", "payload": payload}}}
    }

    with pytest.raises(
        ValueError, match=r"data\.node\.outputs: expected valid UTF-8 JSON"
    ):
        decode_workflow_event(event)


def test_decode_workflow_event_rejects_compressed_error_scalar_with_field_path():
    event = {"data": {"nodes": [{"error": _gzip_payload("wrong shape")}]}}

    with pytest.raises(
        ValueError, match=r"data\.nodes\[0\]\.error: .*JSON array or object"
    ):
        decode_workflow_event(event)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("outputs", [{"name": "log", "value": "x" * 100}]),
        ("error", [{"message": "x" * 100, "truncated": False}]),
    ],
)
def test_decode_workflow_event_limits_aggregate_decoded_size(field, value):
    event = {
        "data": {
            "nodes": [
                {field: _gzip_payload(value)},
                {field: _gzip_payload(value)},
            ],
        },
    }
    payload_bytes = len(_json_bytes(value))

    with pytest.raises(ValueError, match=rf"data\.nodes\[1\]\.{field}"):
        decode_workflow_event(event, max_decoded_bytes=2 * payload_bytes - 1)
