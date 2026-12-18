"""InputNode handles must match the parser's resolution rules."""

from pyromind_sdk.client.workflow.validator import (
    _get_node_output_type_by_name,
    _primitive_group_slot,
    _valid_slot_id,
)


def test_valid_slot_id_is_a_property_handle():
    assert _valid_slot_id("s_mwx8kq8s_5") == "s_mwx8kq8s_5"
    assert _valid_slot_id("_Slot2") == "_Slot2"
    for handle in ("a-b", "id", "class", "槽位_2", "s_é", "ｘ"):
        assert _valid_slot_id(handle) is None


def test_origin_and_numeric_handles_are_not_property_ids():
    assert _valid_slot_id("origin") is None
    assert _valid_slot_id("0") is None
    assert _valid_slot_id("12") is None
    assert _valid_slot_id("") is None
    assert _valid_slot_id(None) is None
    assert _valid_slot_id(3) is None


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


def test_input_node_output_type_follows_the_same_rules():
    assert _get_node_output_type_by_name("InputNode", "s_text", {}) == "AUTO"
    assert _get_node_output_type_by_name("InputNode", "origin", {}) is None
    assert _get_node_output_type_by_name("InputNode", "1", {}) is None
    assert _get_node_output_type_by_name("InputNode", 1, {}) is None
