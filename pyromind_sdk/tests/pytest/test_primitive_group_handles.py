"""StartNode/PrimitiveGroupNode handles must match the parser's resolution rules."""

from pyromind_sdk.client.workflow.validator import (
    _get_node_output_type_by_name,
    _primitive_group_slot,
    _primitive_group_slot_handle,
)


def test_valid_slot_id_is_a_property_handle():
    assert _primitive_group_slot_handle("s_mwx8kq8s_5") == "s_mwx8kq8s_5"


def test_origin_and_numeric_handles_are_not_property_ids():
    assert _primitive_group_slot_handle("origin") is None
    assert _primitive_group_slot_handle("0") is None
    assert _primitive_group_slot_handle("12") is None
    assert _primitive_group_slot_handle("") is None
    assert _primitive_group_slot_handle(None) is None
    assert _primitive_group_slot_handle(3) is None


def test_slot_lookup_rejects_handles_the_parser_reads_as_indices():
    node = {
        "data": {
            "primitiveSlots": [
                {"id": "0", "value": "numeric-looking id"},
                {"id": "s_text", "value": "hello"},
                {"id": "origin", "value": "anchor"},
            ]
        }
    }

    assert _primitive_group_slot(node, "s_text")["value"] == "hello"
    assert _primitive_group_slot(node, "0") is None
    assert _primitive_group_slot(node, "origin") is None
    assert _primitive_group_slot(node, "missing") is None


def test_start_node_output_type_follows_the_same_rules():
    assert _get_node_output_type_by_name("StartNode", "s_text", {}) == "AUTO"
    assert _get_node_output_type_by_name("PrimitiveGroupNode", "s_text", {}) == "AUTO"
    assert _get_node_output_type_by_name("StartNode", "origin", {}) is None
    assert _get_node_output_type_by_name("StartNode", "1", {}) is None
    assert _get_node_output_type_by_name("StartNode", 1, {}) is None
