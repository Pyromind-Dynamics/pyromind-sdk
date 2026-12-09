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
        {"name": "log", "value": "[Omit]", "truncated": True, "size_bytes": 4096}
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


@pytest.mark.parametrize("wire_type", [str, bytes])
def test_decode_workflow_event_from_json_decodes_node_and_legacy_error(wire_type):
    input_values = [{"name": "epochs", "value": 12}]
    node_error = {"message": "Process exited"}
    legacy_error = {"train": ["Process exited"]}
    event = {
        "event_type": "training_node_status_changed",
        "data": {
            "node_code": "train",
            "node": {
                "input": _gzip_payload(input_values),
                "outputs": _gzip_payload([]),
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
            "outputs": [],
            "error": node_error,
            "feature": {"wandb_url": None},
        },
        "error_msg": legacy_error,
    }


def test_decode_workflow_event_reports_malformed_payload_path():
    event = {
        "data": {"node": {"outputs": {"encoding": "gzip+base64", "payload": "!!!"}}}
    }

    with pytest.raises(ValueError, match=r"data\.node\.outputs"):
        decode_workflow_event(event)


def test_decode_workflow_event_limits_aggregate_decoded_size():
    value = [{"name": "log", "value": "x" * 100}]
    event = {
        "data": {
            "nodes": [
                {"outputs": _gzip_payload(value)},
                {"outputs": _gzip_payload(value)},
            ],
        },
    }
    payload_bytes = len(_json_bytes(value))

    with pytest.raises(ValueError, match=r"data\.nodes\[1\]\.outputs"):
        decode_workflow_event(event, max_decoded_bytes=2 * payload_bytes - 1)
