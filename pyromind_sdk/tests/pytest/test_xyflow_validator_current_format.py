"""Validate the current Xyflow payload emitted by the SDK's own DSL converter."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest

from pyromind_sdk.client._dsl_submission import prepare_dsl_submission
from pyromind_sdk.client.workflow.dsl_converter import DslConverter
from pyromind_sdk.client.workflow.node_types import SINGLETON_NODE_ISSUES
from pyromind_sdk.client.workflow.validator import (
    SchemaValidationError,
    read_output_slot_parameters,
    validate_canvas_nodes,
    validate_standard_format,
    validate_standard_format_with_metadata,
    validate_workflow,
)

NODE_INFO = {
    "OutputNode": {"node_type": "system", "is_enabled": True, "input": {}, "output": []},
    "AnythingToString": {
        "input": {"required": {"anything": ["*", {}]}, "optional": {}},
        "output": ["STRING"],
        "output_name": ["string"],
    },
    "StringSink": {
        "input": {"required": {"text": ["STRING", {}]}, "optional": {}},
        "output": [],
        "output_name": [],
        "output_node": True,
    },
    "ImageSink": {
        "input": {"required": {"image": ["IMAGE", {}]}, "optional": {}},
        "output": [],
        "output_name": [],
        "output_node": True,
    },
    "Producer": {
        "input": {"required": {}, "optional": {}},
        "output": ["STRING", "INT"],
        "output_name": ["string", "number"],
    },
    "ModeSink": {
        "input": {"required": {"mode": [["train", "eval"], {}]}, "optional": {}},
        "output": [],
        "output_name": [],
        "output_node": True,
    },
    "CountSink": {
        "input": {"required": {"count": ["INT", {"min": 1, "max": 8}]}, "optional": {}},
        "output": [],
        "output_name": [],
        "output_node": True,
    },
}


@pytest.fixture(params=[validate_workflow, validate_standard_format], ids=lambda f: f.__name__)
def validator(request: pytest.FixtureRequest) -> Callable[..., tuple[bool, list[str]]]:
    return request.param


def _from_dsl(code: str) -> dict[str, Any]:
    workflow = DslConverter(NODE_INFO).from_python(code)
    workflow["id"] = "workflow"
    return workflow


def _connected_workflow() -> dict[str, Any]:
    return _from_dsl(
        'first = AnythingToString(id="one", anything="sdk-readonly-check")\n'
        'second = AnythingToString(id="two", anything=first.string)'
    )


def test_unknown_type_keeps_node_identity_and_diagnostic_order() -> None:
    workflow = _from_dsl(
        'first = StringSink(id="train")\n'
        'second = MissingNode(id="train:step 2")\n'
        'third = CountSink(id="count")'
    )

    valid, issues = validate_standard_format_with_metadata(
        workflow, node_info=NODE_INFO
    )

    assert not valid
    before, unknown, after, warning = issues
    assert "missing required parameter 'text'" in before
    assert unknown == {
        "code": "NODE_INFO_UNAVAILABLE",
        "node_id": "train:step 2",
        "node_type": "MissingNode",
        "message": "Node train:step 2 has unknown type 'MissingNode' (not found in node_info)",
    }
    assert "missing required parameter 'count'" in after
    assert warning.startswith("Warning:")
    assert validate_standard_format(workflow, node_info=NODE_INFO) == (
        False,
        [before, unknown["message"], after, warning],
    )


def _local_value_nodes() -> list[dict[str, Any]]:
    return [
        {"id": "input", "data": {"nodeType": "InputNode"}},
        {"id": "value", "data": {"nodeType": "PrimitiveNode", "config": {"value": 1}}},
    ]


def test_local_values_do_not_require_node_definitions() -> None:
    workflow = {"id": "workflow", "nodes": _local_value_nodes(), "edges": []}
    valid, issues = validate_standard_format_with_metadata(workflow, node_info=None)
    assert valid, issues


@pytest.mark.parametrize("node_type", ["StartNode", "EndNode", "PrimitiveGroupNode"])
def test_removed_types_require_node_definitions(node_type: str) -> None:
    workflow = _from_dsl(f'node = {node_type}(id="n")')
    assert workflow["nodes"][0]["data"]["nodeType"] == node_type
    valid, issues = validate_standard_format_with_metadata(workflow, node_info={})
    assert not valid
    assert any(
        isinstance(issue, dict) and issue.get("node_type") == node_type
        and issue.get("node_id") == "n"
        for issue in issues
    )


def test_empty_registry_and_failed_lookup_have_distinct_diagnostics() -> None:
    workflow = {
        "id": "workflow",
        "nodes": [
            {"id": 0, "data": {"nodeType": "MissingNode"}},
            *_local_value_nodes(),
            {"id": "other", "data": {"nodeType": "MissingNode"}},
        ],
        "edges": [],
    }
    valid, issues = validate_standard_format_with_metadata(
        workflow, node_info={}, strict=True
    )
    assert not valid
    assert [(e["node_id"], e["node_type"]) for e in issues if isinstance(e, dict)] == [
        ("0", "MissingNode"),
        ("other", "MissingNode"),
    ]
    valid, errors = validate_standard_format_with_metadata(workflow, node_info=None)
    assert not valid
    (failure,) = errors
    assert isinstance(failure, dict)
    assert failure["code"] == "NODE_INFO_UNAVAILABLE"
    assert failure["node_id"] is None
    assert failure["node_type"] is None
    assert "Node definitions are unavailable" in failure["message"]
    assert validate_standard_format_with_metadata(
        workflow, node_info=None, strict=True
    ) == (False, errors)

    # The legacy text interface keeps its warnings and strict exceptions.
    valid, messages = validate_standard_format(workflow, node_info={})
    assert not valid
    assert messages[0] == failure["message"]
    assert messages[1].startswith("Warning: Orphan nodes")
    with pytest.raises(SchemaValidationError, match="Node definitions are unavailable"):
        validate_standard_format(workflow, node_info=None, strict=True)


def test_single_dsl_node_uses_definition_outputs(validator: Callable) -> None:
    workflow = _from_dsl('first = AnythingToString(id="one", anything="sdk-readonly-check")')
    assert "outputs" not in workflow["nodes"][0]
    assert "nodeDefinition" not in workflow["nodes"][0]["data"]

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid, errors


def test_connected_dsl_nodes_need_no_repeated_port_metadata(validator: Callable) -> None:
    workflow = _connected_workflow()
    original = copy.deepcopy(workflow)
    assert all("inputs" not in node and "outputs" not in node for node in workflow["nodes"])

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid, errors
    assert workflow == original


def test_unconnected_required_parameter_is_still_rejected(validator: Callable) -> None:
    workflow = _from_dsl('first = AnythingToString(id="one")')

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("missing required parameter 'anything'" in error for error in errors)


@pytest.mark.parametrize("edges", [None, {}, "invalid", 1])
def test_malformed_edge_collection_returns_errors(validator: Callable, edges: Any) -> None:
    workflow = _from_dsl('first = AnythingToString(id="one", anything="value")')
    workflow["edges"] = edges

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("'edges' must be a list" in error for error in errors)


@pytest.mark.parametrize("metadata", [
    {"inputs": [{"name": "anything", "type": "*", "link": "nonexistent"}]},
    {"widgets_values": ["legacy-only-value"]},
])
def test_legacy_metadata_cannot_supply_current_required_input(
    validator: Callable, metadata: dict[str, Any],
) -> None:
    workflow = _from_dsl('first = AnythingToString(id="one")')
    workflow["nodes"][0].update(metadata)

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("missing required parameter 'anything'" in error for error in errors)


@pytest.mark.parametrize("field,expected", [
    ("source", "source node 'missing'"),
    ("target", "target node 'missing'"),
])
def test_unknown_edge_node_is_rejected(validator: Callable, field: str, expected: str) -> None:
    workflow = _connected_workflow()
    workflow["edges"][0][field] = "missing"

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any(expected in error for error in errors)


@pytest.mark.parametrize("field", ["sourceHandle", "targetHandle"])
def test_unknown_edge_handle_is_rejected(validator: Callable, field: str) -> None:
    workflow = _connected_workflow()
    workflow["edges"][0][field] = "forged_handle"

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("forged_handle" in error for error in errors)


@pytest.mark.parametrize("source_handle", [0, "0", None])
def test_output_index_and_default_source_handle_are_supported(
    validator: Callable, source_handle: int | str | None,
) -> None:
    workflow = _connected_workflow()
    if source_handle is None:
        workflow["edges"][0].pop("sourceHandle")
    else:
        workflow["edges"][0]["sourceHandle"] = source_handle

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid, errors


def test_primitive_value_can_supply_required_input(validator: Callable) -> None:
    workflow = {
        "id": "workflow",
        "nodes": [
            {"id": "one", "data": {"nodeType": "PrimitiveNode", "config": {"value": "hello"}}},
            {"id": "two", "data": {"nodeType": "AnythingToString", "config": {}}},
        ],
        "edges": [{"source": "one", "target": "two", "sourceHandle": "value", "targetHandle": "anything"}],
    }

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid, errors


def test_dsl_slot_bindings_survive_conversion_and_submission() -> None:
    source = (
        'start = InputNode(id="s", primitiveSlots=['
        '{"id": "s1", "primitiveType": "STRING", "value": "hello"}])\n'
        'job = AnythingToString(id="p", anything=start.s1)\n'
        'end = OutputNode(id="e", endSlots=['
        '{"id": "e1", "name": "string", "sourceNodeId": "p", "sourceHandle": "string"}], e1=job.string)'
    )
    workflow = _from_dsl(source)
    submitted = prepare_dsl_submission(source, "workflow", None).request.workflow
    assert workflow["nodes"] == submitted["nodes"]
    assert workflow["edges"] == submitted["edges"]
    start, _, end = submitted["nodes"]
    assert start["data"]["nodeType"] == "InputNode"
    assert end["data"]["nodeType"] == "OutputNode"
    assert end["data"]["endSlots"][0]["name"] == "string"
    assert start["data"]["primitiveSlots"][0]["value"] == "hello"
    assert end["data"]["endSlots"][0]["id"] == "e1"
    assert start["data"]["config"] == end["data"]["config"] == {}
    assert [(e["sourceHandle"], e["targetHandle"]) for e in submitted["edges"]] == [
        ("s1", "anything"),
        ("string", "e1"),
    ]
    valid, issues = validate_standard_format_with_metadata(
        submitted, node_info=NODE_INFO
    )
    assert valid, issues


def test_primitive_group_slot_can_supply_required_input(validator: Callable) -> None:
    workflow = {
        "id": "workflow",
        "nodes": [
            {
                "id": "one",
                "type": "default",
                "data": {
                    "nodeType": "InputNode",
                    "config": {},
                    "primitiveSlots": [
                        {"id": "s1", "name": "anything", "primitiveType": "STRING", "value": "hello"},
                    ],
                },
            },
            {"id": "two", "data": {"nodeType": "AnythingToString", "config": {}}},
        ],
        "edges": [{"source": "one", "target": "two", "sourceHandle": "s1", "targetHandle": "anything"}],
    }

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid, errors


def test_connected_primitive_group_slot_cannot_be_empty(validator: Callable) -> None:
    workflow = {
        "id": "workflow",
        "nodes": [
            {
                "id": "one",
                "type": "default",
                "data": {
                    "nodeType": "InputNode",
                    "config": {},
                    "primitiveSlots": [
                        {"id": "s1", "name": "anything", "primitiveType": "STRING", "value": ""},
                        {"id": "s2", "name": "unused", "primitiveType": "STRING", "value": ""},
                    ],
                },
            },
            {"id": "two", "data": {"nodeType": "AnythingToString", "config": {}}},
        ],
        "edges": [{"source": "one", "target": "two", "sourceHandle": "s1", "targetHandle": "anything"}],
    }

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("slot 's1'" in error for error in errors)
    # 未连线的属性不参与内联，允许为空。
    assert not any("slot 's2'" in error for error in errors)


def test_primitive_group_edge_requires_an_existing_slot(validator: Callable) -> None:
    workflow = {
        "id": "workflow",
        "nodes": [
            {
                "id": "one",
                "type": "default",
                "data": {
                    "nodeType": "InputNode",
                    "config": {},
                    "primitiveSlots": [
                        {"id": "s1", "name": "anything", "primitiveType": "STRING", "value": "hello"},
                    ],
                },
            },
            {"id": "two", "data": {"nodeType": "AnythingToString", "config": {}}},
        ],
        "edges": [{"source": "one", "target": "two", "sourceHandle": "s9", "targetHandle": "anything"}],
    }

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("unknown InputNode property 's9'" in error for error in errors)


def test_primitive_group_slot_type_must_match_target(validator: Callable) -> None:
    workflow = {
        "id": "workflow",
        "nodes": [
            {
                "id": "one",
                "type": "default",
                "data": {
                    "nodeType": "InputNode",
                    "config": {},
                    "primitiveSlots": [
                        {"id": "s1", "name": "text", "primitiveType": "INT", "value": 3},
                    ],
                },
            },
            {"id": "two", "data": {"nodeType": "StringSink", "config": {}}},
        ],
        "edges": [{"source": "one", "target": "two", "sourceHandle": "s1", "targetHandle": "text"}],
    }

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("Type mismatch between InputNode property 's1'" in error for error in errors)

    workflow["nodes"][0]["data"]["primitiveSlots"][0].update(
        {"primitiveType": "STRING", "value": "ok"}
    )
    valid, errors = validator(workflow, node_info=NODE_INFO)
    assert valid, errors


def test_incompatible_connected_types_are_rejected(validator: Callable) -> None:
    workflow = _from_dsl(
        'first = AnythingToString(id="one", anything="sdk-readonly-check")\n'
        'second = ImageSink(id="two", image=first.string)'
    )

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("Type mismatch" in error for error in errors)


def test_distinct_model_types_are_not_interchangeable(validator: Callable) -> None:
    node_info = {
        "VaeSource": {"input": {}, "output": ["VAE"], "output_name": ["vae"]},
        "ModelSink": {"input": {"required": {"model": ["MODEL"]}}, "output": []},
    }
    workflow = {
        "id": "workflow",
        "nodes": [
            {"id": "one", "data": {"nodeType": "VaeSource", "config": {}}},
            {"id": "two", "data": {"nodeType": "ModelSink", "config": {}}},
        ],
        "edges": [{
            "source": "one", "sourceHandle": "vae",
            "target": "two", "targetHandle": "model",
        }],
    }

    valid, errors = validator(workflow, node_info=node_info)

    assert not valid
    assert any("Type mismatch" in error for error in errors)


def test_client_output_metadata_cannot_authorize_a_forged_port(validator: Callable) -> None:
    workflow = _connected_workflow()
    source = workflow["nodes"][0]
    source["data"]["nodeDefinition"] = {"output_name": ["forged_handle"], "output": ["STRING"]}
    workflow["edges"][0]["sourceHandle"] = "forged_handle"

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("forged_handle" in error for error in errors)


def test_client_output_type_cannot_override_authoritative_definition(validator: Callable) -> None:
    workflow = _from_dsl(
        'first = AnythingToString(id="one", anything="sdk-readonly-check")\n'
        'second = ImageSink(id="two", image=first.string)'
    )
    workflow["nodes"][0]["data"]["nodeDefinition"] = {
        "output_name": ["string"], "output": ["IMAGE"],
    }

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("Type mismatch" in error for error in errors)


def test_consistent_optional_output_metadata_is_allowed(validator: Callable) -> None:
    workflow = _connected_workflow()
    for node in workflow["nodes"]:
        node["data"]["nodeDefinition"] = copy.deepcopy(NODE_INFO["AnythingToString"])

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid, errors


def test_terminal_node_without_outputs_passes(validator: Callable) -> None:
    workflow = _from_dsl('final = StringSink(id="done", text="sdk-readonly-check")')

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid, errors


def test_long_valid_chain_does_not_hit_recursion_limit(validator: Callable) -> None:
    count = 1100
    workflow = {
        "id": "workflow",
        "nodes": [
            {"id": str(index), "data": {"nodeType": "AnythingToString", "config": {"anything": "start"} if index == 0 else {}}}
            for index in range(count)
        ],
        "edges": [
            {"source": str(index - 1), "target": str(index), "sourceHandle": "string", "targetHandle": "anything"}
            for index in range(1, count)
        ],
    }

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid, errors


@pytest.mark.parametrize("node_ids", [["one"], ["one", "two"]], ids=["self_loop", "cycle"])
def test_cycles_cannot_supply_each_others_required_inputs(
    validator: Callable, node_ids: list[str],
) -> None:
    workflow = {
        "id": "workflow",
        "nodes": [
            {"id": node_id, "data": {"nodeType": "AnythingToString", "config": {}}}
            for node_id in node_ids
        ],
        "edges": [
            {
                "source": node_id,
                "target": node_ids[(index + 1) % len(node_ids)],
                "sourceHandle": "string",
                "targetHandle": "anything",
            }
            for index, node_id in enumerate(node_ids)
        ],
    }

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any(
        not error.startswith("Warning:")
        and any(word in error.lower() for word in ("circular", "cycle"))
        for error in errors
    )


def _primitive_input_workflow(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "workflow",
        "nodes": [
            {"id": "one", "data": {"nodeType": "PrimitiveNode", "config": config}},
            {"id": "two", "data": {"nodeType": "AnythingToString", "config": {}}},
        ],
        "edges": [{"source": "one", "target": "two", "sourceHandle": "value", "targetHandle": "anything"}],
    }


@pytest.mark.parametrize("config", [{}, {"value": None}, {"value": ""}], ids=["missing", "none", "empty"])
def test_primitive_without_value_cannot_supply_required_input(
    validator: Callable, config: dict[str, Any],
) -> None:
    valid, errors = validator(_primitive_input_workflow(config), node_info=NODE_INFO)

    assert not valid
    assert any("PrimitiveNode" in error and "value" in error for error in errors)


@pytest.mark.parametrize("value", [0, False], ids=["zero", "false"])
def test_primitive_falsey_values_are_valid(validator: Callable, value: int | bool) -> None:
    valid, errors = validator(
        _primitive_input_workflow({"value": value}), node_info=NODE_INFO,
    )

    assert valid, errors


@pytest.mark.parametrize("field,value", [
    ("inputs", [{"name": "anything", "type": "*"}]),
    ("outputs", [{"name": "string", "type": "STRING"}]),
    ("inputs", None),
])
def test_old_node_level_port_fields_are_rejected(
    validator: Callable, field: str, value: Any,
) -> None:
    workflow = _from_dsl('first = AnythingToString(id="one", anything="sdk-readonly-check")')
    workflow["nodes"][0][field] = value

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any(f"'{field}' is not supported in Xyflow" in error for error in errors)


def test_old_workflow_links_are_rejected(validator: Callable) -> None:
    workflow = _from_dsl('first = AnythingToString(id="one", anything="value")')
    workflow["links"] = []

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("'links' is not supported in Xyflow" in error for error in errors)


def test_dynamic_string_edge_overrides_stale_enum_config(validator: Callable) -> None:
    workflow = _from_dsl(
        'first = Producer(id="one")\n'
        'second = ModeSink(id="two", mode=first.string)'
    )
    workflow["nodes"][1]["data"]["config"]["mode"] = "stale-invalid"

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid, errors


def test_unbound_enum_config_still_requires_allowed_value(validator: Callable) -> None:
    workflow = _from_dsl('second = ModeSink(id="two", mode="stale-invalid")')

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("mode" in error and "stale-invalid" in error for error in errors)


@pytest.mark.parametrize("value,expected", [("invalid", False), ("train", True)])
def test_primitive_enum_binding_validates_its_actual_value(
    validator: Callable, value: str, expected: bool,
) -> None:
    workflow = _primitive_input_workflow({"value": value})
    workflow["nodes"][1]["data"] = {
        "nodeType": "ModeSink", "config": {"mode": "obsolete"},
    }
    workflow["edges"][0]["targetHandle"] = "mode"

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid is expected, errors
    if not expected:
        assert any("mode" in error and "invalid" in error for error in errors)
        assert all("obsolete" not in error for error in errors)


def test_dynamic_integer_edge_overrides_stale_range_config(validator: Callable) -> None:
    workflow = _from_dsl(
        'first = Producer(id="one")\n'
        'second = CountSink(id="two", count=first.number)'
    )
    workflow["nodes"][1]["data"]["config"]["count"] = -1

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert valid, errors


def test_unbound_integer_config_still_requires_valid_range(validator: Callable) -> None:
    workflow = _from_dsl('second = CountSink(id="two", count=-1)')

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("count" in error and "minimum" in error for error in errors)


@pytest.mark.parametrize(
    ("node_type", "field", "value", "expected_valid"),
    [
        ("VLLMInference", "max_model_len", "", True),
        ("VLLMInference", "max_model_len", "  ", False),
        ("VLLMInference", "max_model_len", "invalid", False),
        ("VLLMInference", "other_int", "", True),
        ("CountSink", "max_model_len", "", True),
        ("CountSink", "optional_float", "", True),
        ("CountSink", "optional_mode", "", True),
        ("CountSink", "optional_mode", "unknown", False),
        ("CountSink", "count", "", False),
    ],
)
def test_empty_optional_fields_are_accepted_across_nodes(
    validator: Callable, node_type: str, field: str, value: str, expected_valid: bool
) -> None:
    node_info = copy.deepcopy(NODE_INFO)
    node_info["CountSink"]["input"]["optional"]["max_model_len"] = ("INT",)
    node_info["CountSink"]["input"]["optional"]["optional_float"] = ("FLOAT",)
    node_info["CountSink"]["input"]["optional"]["optional_mode"] = (["train", "eval"],)
    node_info["VLLMInference"] = {
        "input": {
            "required": {"model_path": ("STRING",)},
            "optional": {"max_model_len": ("INT",), "other_int": ("INT",)},
        },
        "output": [],
        "output_name": [],
        "output_node": True,
    }
    workflow = _from_dsl('sink = CountSink(id="one", count=1)')
    if node_type == "VLLMInference":
        workflow["nodes"][0]["data"]["nodeType"] = node_type
        workflow["nodes"][0]["data"]["config"] = {"model_path": "/workspace/model"}
    workflow["nodes"][0]["data"]["config"][field] = value

    valid, errors = validator(workflow, node_info=node_info)

    assert valid is expected_valid, errors
    if not expected_valid:
        assert any(field in error for error in errors)


@pytest.mark.parametrize(
    ("category", "field", "default", "expected_valid"),
    [
        ("required", "count", 3, True),
        ("required", "count", 0, False),
        ("optional", "other_count", 3, True),
        ("optional", "other_count", 0, False),
    ],
)
def test_empty_form_field_validates_server_default(
    validator: Callable, category: str, field: str, default: int, expected_valid: bool
) -> None:
    node_info = copy.deepcopy(NODE_INFO)
    node_info["CountSink"]["input"][category][field] = (
        "INT", {"default": default, "min": 1, "max": 8}
    )
    workflow = _from_dsl('sink = CountSink(id="one", count=1)')
    workflow["nodes"][0]["data"]["config"][field] = ""

    valid, errors = validator(workflow, node_info=node_info)

    assert valid is expected_valid, errors
    if not expected_valid:
        assert any(field in error and "minimum" in error for error in errors)


@pytest.mark.parametrize("node_type,field", [("StringSink", "text"), ("ModeSink", "mode")])
def test_empty_required_field_without_default_is_rejected(
    validator: Callable, node_type: str, field: str
) -> None:
    workflow = _from_dsl('sink = CountSink(id="one", count=1)')
    workflow["nodes"][0]["data"]["nodeType"] = node_type
    workflow["nodes"][0]["data"]["config"] = {field: ""}

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any(field in error and "cannot be empty" in error for error in errors)


@pytest.mark.parametrize("default", [None, "", " \t"])
@pytest.mark.parametrize(
    "config", [{}, {"text": ""}, {"text": None}, {"text": " \t"}],
    ids=["missing", "empty", "null", "whitespace"],
)
def test_empty_default_cannot_satisfy_required_input(
    validator: Callable, default: Any, config: dict[str, Any]
) -> None:
    node_info = copy.deepcopy(NODE_INFO)
    node_info["StringSink"]["input"]["required"]["text"] = ["STRING", {"default": default}]
    workflow = _from_dsl('sink = StringSink(id="one", text="value")')
    workflow["nodes"][0]["data"]["config"] = config

    valid, errors = validator(workflow, node_info=node_info)

    assert not valid
    assert any("text" in error and ("required" in error or "empty" in error) for error in errors)


@pytest.mark.parametrize("default", ["", " \t"])
def test_frontend_empty_default_cannot_satisfy_required_input(
    validator: Callable, default: str
) -> None:
    workflow = _from_dsl('sink = StringSink(id="one", text="value")')
    data = workflow["nodes"][0]["data"]
    data["config"] = {}
    data["nodeDefinition"] = {
        "input": {"required": {"text": ["STRING", {"default": default}]}}
    }

    valid, errors = validator(workflow, node_info=NODE_INFO)

    assert not valid
    assert any("text" in error and "required" in error for error in errors)


@pytest.mark.parametrize("default", ["", " \t"])
def test_required_input_with_empty_default_accepts_value(
    validator: Callable, default: str
) -> None:
    node_info = copy.deepcopy(NODE_INFO)
    node_info["StringSink"]["input"]["required"]["text"] = ["STRING", {"default": default}]
    workflow = _from_dsl('sink = StringSink(id="one", text="project")')

    valid, errors = validator(workflow, node_info=node_info)

    assert valid, errors


@pytest.mark.parametrize("param_type,default", [("INT", 0), ("FLOAT", 0.0), ("BOOLEAN", False), ("STRING", "fallback")])
@pytest.mark.parametrize("config", [{}, {"text": ""}, {"text": None}])
def test_usable_default_can_satisfy_required_input(
    validator: Callable, param_type: str, default: Any, config: dict[str, Any]
) -> None:
    node_info = copy.deepcopy(NODE_INFO)
    node_info["StringSink"]["input"]["required"]["text"] = [param_type, {"default": default}]
    workflow = _from_dsl('sink = StringSink(id="one", text="value")')
    workflow["nodes"][0]["data"]["config"] = config

    valid, errors = validator(workflow, node_info=node_info)

    assert valid, errors


@pytest.mark.parametrize(
    "param_type,value,options,expected_valid",
    [
        ("INT", 0, {"min": 0}, True),
        ("INT", 0, {"min": 1}, False),
        ("FLOAT", 0.0, {"min": 0}, True),
        ("FLOAT", 0.0, {"min": 0.1}, False),
        ("BOOLEAN", False, {}, True),
    ],
)
def test_required_falsey_values_are_checked_by_type_constraints(
    validator: Callable, param_type: str, value: Any, options: dict[str, Any], expected_valid: bool
) -> None:
    node_info = copy.deepcopy(NODE_INFO)
    node_info["StringSink"]["input"]["required"]["text"] = [param_type, options]
    workflow = _from_dsl('sink = StringSink(id="one", text="value")')
    workflow["nodes"][0]["data"]["config"]["text"] = value

    valid, errors = validator(workflow, node_info=node_info)

    assert valid is expected_valid, errors
    if not expected_valid:
        assert any("minimum" in error for error in errors)


def test_required_numeric_whitespace_remains_invalid(validator: Callable) -> None:
    node_info = copy.deepcopy(NODE_INFO)
    node_info["CountSink"]["input"]["required"]["count"] = ["INT", {"default": 3}]
    workflow = _from_dsl('sink = CountSink(id="one", count=1)')
    workflow["nodes"][0]["data"]["config"]["count"] = " \t"

    valid, errors = validator(workflow, node_info=node_info)

    assert not valid
    assert any("count" in error and "invalid INT" in error for error in errors)


def test_dynamic_input_can_satisfy_required_input_with_empty_default(validator: Callable) -> None:
    node_info = copy.deepcopy(NODE_INFO)
    node_info["StringSink"]["input"]["required"]["text"] = ["STRING", {"default": ""}]
    workflow = _from_dsl(
        'source = Producer(id="one")\n'
        'sink = StringSink(id="two", text=source.string)'
    )
    workflow["nodes"][1]["data"]["config"]["text"] = ""

    valid, errors = validator(workflow, node_info=node_info)

    assert valid, errors


def _output_node_workflow(target_handle: str) -> dict[str, Any]:
    return {
        "id": "workflow",
        "nodes": [
            {"id": "p", "data": {"nodeType": "Producer", "config": {}}},
            {
                "id": "end",
                "type": "default",
                "data": {
                    "nodeType": "OutputNode",
                    "config": {},
                    "endSlots": [
                        {"id": "e1", "name": "string", "type": "STRING", "sourceNodeId": "p", "sourceHandle": "string"},
                        {"id": "e2", "name": "number", "type": "INT", "sourceNodeId": "p", "sourceHandle": "number"},
                    ],
                },
            },
        ],
        "edges": [
            {"source": "p", "target": "end", "sourceHandle": "string", "targetHandle": "e1"},
            {"source": "p", "target": "end", "sourceHandle": "number", "targetHandle": target_handle},
        ],
    }


@pytest.mark.parametrize("kind,field", [("InputNode", "primitiveSlots"), ("OutputNode", "endSlots")])
def test_slot_ids_are_unique_within_each_node(validator: Callable, kind: str, field: str) -> None:
    slots = [{"id": "s1", "name": "first"}, {"id": "s1", "name": "second"}]
    node = {"id": "n", "data": {"nodeType": kind, field: slots}}
    workflow = {"id": "workflow", "nodes": [node], "edges": []}
    valid, errors = validator(workflow, node_info=NODE_INFO)
    assert not valid
    assert any(f"{field}[1].id" in error and "unique" in error for error in errors)


@pytest.mark.parametrize("node_info", [
    {},
    {"OutputNode": {"node_type": "system", "is_enabled": False}},
    {"OutputNode": {"node_type": "user", "is_enabled": True}},
    {"OutputNode": {"node_type": "share", "is_enabled": True}},
])
def test_output_node_requires_the_users_system_record(node_info: dict) -> None:
    workflow = _from_dsl('out = OutputNode(id="end", endSlots=[])')
    workflow["nodes"][0]["data"]["nodeDefinition"] = NODE_INFO["OutputNode"]
    valid, errors = validate_standard_format_with_metadata(workflow, node_info=node_info)
    assert not valid
    (failure,) = errors
    assert failure["code"] == "NODE_INFO_UNAVAILABLE"
    assert (failure["node_id"], failure["node_type"]) == ("end", "OutputNode")
    assert "not activated" in failure["message"]


def test_output_node_alone_fetches_current_user_status() -> None:
    from unittest.mock import Mock

    workflow = _from_dsl('out = OutputNode(id="3", endSlots=[])')
    client = Mock()
    client.studio.get_node_info.return_value = {
        "OutputNode": {"node_type": "system", "is_enabled": False}
    }
    valid, errors = validate_workflow(workflow, client=client)
    assert not valid and any("not activated" in error for error in errors)
    client.studio.get_node_info.assert_called_once_with()
    client.studio.get_node_info.return_value = NODE_INFO
    valid, errors = validate_workflow(workflow, client=client)
    assert valid, errors


def test_output_node_collects_multiple_outputs(validator: Callable) -> None:
    valid, errors = validator(_output_node_workflow("e2"), node_info=NODE_INFO)

    assert valid, errors


def test_canvas_declarations_can_be_validated_before_output_connections() -> None:
    node = {
        "id": "end",
        "data": {
            "nodeType": "OutputNode",
            "endSlots": [{"id": "e2", "name": "  model-path  "}, {"id": "e1", "name": "score"}],
        },
    }
    assert validate_canvas_nodes([node]) is None
    assert read_output_slot_parameters(node) == [("e2", "model-path"), ("e1", "score")]
    with pytest.raises(ValueError, match="'end': unconnected endSlots.e2"):
        validate_canvas_nodes([node], [])


def test_singleton_policy_does_not_change_library_or_output_binding(monkeypatch):
    workflow = _output_node_workflow("e2")
    monkeypatch.setitem(SINGLETON_NODE_ISSUES, "Producer", "DUPLICATE_PRODUCER")
    monkeypatch.delitem(SINGLETON_NODE_ISSUES, "OutputNode")

    # The declaration belongs to the output node, independent of the quota map.
    validate_canvas_nodes(workflow["nodes"], workflow["edges"])
    assert read_output_slot_parameters(workflow["nodes"][1]) == [
        ("e1", "string"), ("e2", "number")
    ]
    valid, errors = validate_standard_format(workflow, node_info=NODE_INFO)
    assert valid, errors
    valid, issues = validate_standard_format_with_metadata(workflow, node_info={})
    assert not valid
    assert [
        (issue["node_id"], issue["node_type"])
        for issue in issues
        if isinstance(issue, dict) and issue["code"] == "NODE_INFO_UNAVAILABLE"
    ] == [("p", "Producer"), ("end", "OutputNode")]

    workflow["nodes"].append({"id": "p2", "data": {"nodeType": "Producer"}})
    with pytest.raises(ValueError, match="only one Producer"):
        validate_canvas_nodes(workflow["nodes"])


@pytest.mark.parametrize("name", ["模型路径", "out_结果", "foo.bar", "a b", "é", "１２", "a/b", "{{x}}"])
def test_output_names_must_be_argo_parameter_names(validator: Callable, name: str) -> None:
    workflow = _output_node_workflow("e2")
    workflow["nodes"][1]["data"]["endSlots"][0]["name"] = name
    valid, errors = validator(workflow, node_info=NODE_INFO)
    assert not valid
    assert any("endSlots[0].name" in error and "A-Z" in error for error in errors)


@pytest.mark.parametrize("name", [" 9_Model-v2 ", " " + "a" * 64 + " "])
def test_output_name_accepts_argo_characters(validator: Callable, name: str) -> None:
    workflow = _output_node_workflow("e2")
    workflow["nodes"][1]["data"]["endSlots"][0]["name"] = name
    valid, errors = validator(workflow, node_info=NODE_INFO)
    assert valid, errors


def test_output_name_rejects_65_characters(validator: Callable) -> None:
    workflow = _output_node_workflow("e2")
    workflow["nodes"][1]["data"]["endSlots"][1]["name"] = "a" * 65
    valid, errors = validator(workflow, node_info=NODE_INFO)
    assert not valid
    assert any("endSlots[1].name" in error and "64 characters" in error for error in errors)


def test_output_node_edge_requires_an_existing_slot(validator: Callable) -> None:
    valid, errors = validator(_output_node_workflow("e9"), node_info=NODE_INFO)

    assert not valid
    assert any("unknown OutputNode property 'e9'" in error for error in errors)


@pytest.mark.parametrize("kind", ["InputNode", "OutputNode"])
def test_canvas_node_limit_counts_disabled_nodes(validator: Callable, kind: str):
    node = {"id": "first", "data": {"nodeType": kind}}
    workflow = {"id": "workflow", "nodes": [node], "edges": []}
    valid, errors = validator(workflow, node_info=NODE_INFO)
    assert valid, errors
    workflow["nodes"].append(
        {"id": "disabled", "data": {"nodeType": kind, "disabled": True}}
    )
    valid, errors = validator(workflow, node_info=NODE_INFO)
    assert not valid
    assert any(f"only one {kind}" in error and "disabled" in error for error in errors)


@pytest.mark.parametrize(
    "case", ["missing", "duplicate", "name", "conflict", "outgoing", "blank", "no_name"]
)
def test_output_node_rejects_invalid_bindings(validator: Callable, case: str):
    workflow = _output_node_workflow("e2")
    data = workflow["nodes"][1]["data"]
    valid, errors = validator(workflow, node_info=NODE_INFO)
    assert valid, errors
    if case == "missing":
        workflow["edges"].pop()
    elif case == "duplicate":
        workflow["edges"].append(workflow["edges"][0].copy())
    elif case == "name":
        data["endSlots"][1]["name"] = " string "
    elif case == "conflict":
        data["endSlots"][0]["sourceNodeId"] = "wrong"
    elif case == "no_name":
        del data["endSlots"][0]["name"]
    elif case == "blank":
        data["endSlots"][0]["name"] = " "
    else:
        workflow["edges"][0].update(source="end", target="p")
    assert not validator(workflow, node_info=NODE_INFO)[0]
