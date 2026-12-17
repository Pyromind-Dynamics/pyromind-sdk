import ast
import json
import re
from pathlib import Path

import pytest

from pyromind_sdk.client._dsl_submission import (
    DslSubmissionValidationError,
    prepare_dsl_submission,
)
from pyromind_sdk.client.workflow.dsl_converter import DslConverter

HERE = Path(__file__).parent
TEST_DATA = HERE / "test_data"


def test_to_python_produces_valid_dsl():
    with open(TEST_DATA / "sample_workflow.json") as f:
        workflow = json.load(f)
    converter = DslConverter()
    result = converter.to_python(workflow)

    lines = [l for l in result.strip().split("\n") if l.strip()]
    assert lines[0].startswith("# workflow:")
    assert len(lines) - 1 == len(workflow["nodes"])

    for line in lines[1:]:
        assert re.match(r'^n[a-f0-9]{7} = \w+\(', line), f"Bad line: {line}"


def test_from_python_produces_valid_workflow():
    with open(TEST_DATA / "sample_dsl.py") as f:
        code = f.read()
    converter = DslConverter()
    result = converter.from_python(code, name="Dataset Processing Test")

    assert "nodes" in result
    assert "edges" in result
    assert result.get("name") == "Dataset Processing Test"
    assert len(result["nodes"]) == 6
    assert len(result["edges"]) == 5

    for node in result["nodes"]:
        assert "id" in node
        assert "data" in node
        assert "nodeType" in node["data"]


def test_to_python_quotes_string_node_ids():
    workflow = {
        "nodes": [{"id": "node-01", "type": "SleepNode", "data": {
            "config": {"duration": 5},
        }}],
        "edges": [],
    }

    result = DslConverter().to_python(workflow)

    assert "id=\"node-01\"" in result


def test_to_python_normalizes_leading_zero_node_ids():
    workflow = {
        "nodes": [{"id": "01", "type": "SleepNode", "data": {
            "config": {"duration": 5},
        }}],
        "edges": [],
    }

    result = DslConverter().to_python(workflow)

    # "01" is normalized to integer 1
    assert "id=1" in result
    assert 'id="01"' not in result


@pytest.mark.parametrize("source_id,expected", [("01", "1"), ("000", "0"), ("job-01", "job-01")])
def test_dsl_roundtrip_keeps_output_slot_source_in_sync(source_id, expected):
    slot = {"id": "e1", "name": "result", "sourceNodeId": source_id, "sourceHandle": "0"}
    edge = {"source": source_id, "sourceHandle": 0, "target": "end", "targetHandle": "e1"}
    workflow = {
        "nodes": [
            {"id": source_id, "data": {"nodeType": "Producer", "nodeDefinition": {"output_name": ["source"]}}},
            {"id": "end", "data": {"nodeType": "OutputNode", "endSlots": [slot]}},
        ],
        "edges": [edge],
    }
    converter = DslConverter()
    code = converter.to_python(workflow)
    restored = converter.from_python(code)
    assert restored["nodes"][0]["id"] == expected
    assert restored["edges"] == [{**edge, "source": expected, "sourceHandle": "source"}]
    assert restored["nodes"][1]["data"]["endSlots"] == [
        {**slot, "sourceNodeId": expected, "sourceHandle": "source"}
    ]
    assert converter.from_python(converter.to_python(restored)) == restored
    assert prepare_dsl_submission(code, "workflow", None).request.workflow["nodes"] == restored["nodes"]
    assert slot["sourceNodeId"] == source_id and slot["sourceHandle"] == "0"
    assert edge["source"] == source_id and edge["sourceHandle"] == 0


def test_handwritten_dsl_preserves_raw_ids_until_submission():
    code = (
        'job = SleepNode(id="007")\n'
        'out = OutputNode(id="end", endSlots=[{"id":"e1","name":"result","sourceNodeId":"007"}], e1=job.source)'
    )
    parsed = DslConverter().from_python(code)
    submitted = prepare_dsl_submission(code, "workflow", None).request.workflow
    for graph, expected in [(parsed, "007"), (submitted, "7")]:
        assert graph["nodes"][0]["id"] == graph["edges"][0]["source"] == expected
        assert graph["nodes"][1]["data"]["endSlots"][0]["sourceNodeId"] == expected


def test_roundtrip_preserves_node_count():
    with open(TEST_DATA / "sample_workflow.json") as f:
        workflow = json.load(f)
    converter = DslConverter()

    dsl = converter.to_python(workflow)
    result = converter.from_python(dsl, name=workflow.get("name", ""))

    assert len(result["nodes"]) == len(workflow["nodes"])
    assert len(result["edges"]) == len(workflow.get("edges", []))


def test_from_python_undefined_variable_raises():
    bad_code = "result = UnknownNode(input=undefined_var)"
    converter = DslConverter()
    with pytest.raises(ValueError, match="Undefined variable"):
        converter.from_python(bad_code)


def test_to_python_empty_workflow():
    converter = DslConverter()
    result = converter.to_python({"nodes": [], "edges": [], "name": ""})
    assert "# workflow:" in result


def test_from_python_empty_code():
    converter = DslConverter()
    result = converter.from_python("", name="empty")
    assert result["nodes"] == []
    assert result["edges"] == []


def test_from_python_single_node_no_args():
    code = "result = SimpleNode()"
    converter = DslConverter()
    result = converter.from_python(code)
    assert len(result["nodes"]) == 1
    assert len(result["edges"]) == 0
    assert result["nodes"][0]["data"]["nodeType"] == "SimpleNode"


@pytest.mark.parametrize(
    ("node", "field"),
    [
        ({"type": "First\nSecond"}, "node type"),
        ({"type": "default", "data": {"nodeType": "class"}}, "node type"),
        ({"type": "Node", "data": {"config": {"first\nsecond": "value"}}}, "config parameter"),
        (
            {"type": "Node", "data": {"nodeDefinition": {"input": {"required": {"first\nsecond": []}}}}},
            "node input",
        ),
    ],
)
def test_to_python_rejects_invalid_identifiers(node, field):
    with pytest.raises(ValueError, match=f"Invalid Python DSL identifier for {field}"):
        DslConverter().to_python({"nodes": [{"id": 1, **node}], "edges": []})


@pytest.mark.parametrize("field", ["sourceHandle", "targetHandle"])
@pytest.mark.parametrize("handle", ["first\r\nsecond", ["invalid"]])
def test_to_python_rejects_invalid_edge_handles(field, handle):
    nodes = [{"id": 1, "type": "Source"}, {"id": 2, "type": "Target"}]
    edge = {"source": 1, "target": 2, "sourceHandle": "out", "targetHandle": "item"}
    edge[field] = handle
    with pytest.raises(ValueError, match="Invalid Python DSL identifier for edge"):
        DslConverter().to_python({"nodes": nodes, "edges": [edge]})


@pytest.mark.parametrize("handle", [0, "0"])
def test_to_python_validates_resolved_output_name(handle):
    nodes = [
        {"id": 1, "type": "Source", "data": {"nodeDefinition": {"output_name": ["out"]}}},
        {"id": 2, "type": "Target", "data": {"nodeDefinition": {"input": {"required": {"item": []}}}}},
    ]
    edge = {"source": 1, "target": 2, "sourceHandle": handle, "targetHandle": "item"}
    workflow = {"nodes": nodes, "edges": [edge]}
    converter = DslConverter()

    restored_edge = converter.from_python(converter.to_python(workflow))["edges"][0]
    assert restored_edge["sourceHandle"] == "out"
    assert restored_edge["targetHandle"] == "item"

    nodes[0]["data"]["nodeDefinition"]["output_name"] = ["first\nsecond"]
    with pytest.raises(ValueError, match="Invalid Python DSL identifier for edge source handle"):
        converter.to_python(workflow)


@pytest.mark.parametrize(
    "title",
    ["First line\r\nSecond line", "first\u2028second", "coding: ascii", "encoding=ascii"],
)
def test_to_python_keeps_title_in_one_utf8_comment(title):
    value = '中文\n"quoted"'
    workflow = {
        "name": title,
        "nodes": [{"id": 1, "type": "Node", "data": {"config": {"text": value}}}],
    }
    source = DslConverter().to_python(workflow)

    assert source.splitlines()[0].startswith("# workflow:")
    assert len(source.splitlines()) == 2
    (assignment,) = ast.parse(source.encode("utf-8")).body
    assert isinstance(assignment, ast.Assign)
    assert isinstance(assignment.value, ast.Call)
    assert ast.literal_eval(assignment.value.keywords[1].value) == value


def test_standalone_metadata_retains_permissive_conversion():
    source = (
        '\n   first = SomeNode(1, id="007", values=[True, name], **ignored)\n'
        '   train = TrainNode(data=first.output, options={"epochs": 3})\n'
    )
    result = DslConverter().from_python_with_metadata(source)
    assert result["workflow"]["nodes"][0] == {
        "id": "007",
        "data": {"nodeType": "SomeNode", "config": {"values": [True]}},
    }
    assert result["workflow"]["edges"][0]["source"] == "007"
    assert result["workflow"]["nodes"][1]["data"]["config"] == {"options": {"epochs": 3}}
    assert result["workflow"] == DslConverter().from_python(source)
    assert result["metadata"] == {
        "node_line_map": {"007": 2, "3": 3},
        "line_node_map": {"2": "007", "3": "3"},
    }


def test_standalone_and_submission_preserve_nested_literals_and_original_lines():
    source = (
        "# workflow\n\n"
        'dataset = nodes.Dataset(id="007", config={"labels": [True, None, -2], "offset": -1})\n'
        'train = Train(input=dataset.output, instructions="""start\n    indented\nend""")\n'
    )
    converted = DslConverter().from_python_with_metadata(source)
    submission = prepare_dsl_submission(source, "workflow", None)
    workflow = submission.request.workflow
    assert converted["metadata"]["node_line_map"] == {"007": 3, "4": 4}
    assert [n["data"] for n in converted["workflow"]["nodes"]] == [
        n["data"] for n in workflow["nodes"]
    ]
    assert submission.node_sources == {"7": ("dataset", 3), "4": ("train", 4)}
    assert workflow["nodes"] == [
        {
            "id": "7",
            "data": {
                "nodeType": "Dataset",
                "config": {"config": {"labels": [True, None, -2], "offset": -1}},
            },
        },
        {
            "id": "4",
            "data": {
                "nodeType": "Train",
                "config": {"instructions": "start\n    indented\nend"},
            },
        },
    ]
    assert workflow["edges"] == [
        {
            "source": "7",
            "target": "4",
            "sourceHandle": "output",
            "targetHandle": "input",
        },
    ]


def test_regular_nodes_keep_slot_named_parameters_in_config():
    source = 'job = Train(primitiveSlots=[{"id": "s"}], endSlots=[])'
    workflow = DslConverter().from_python(source)
    assert workflow["nodes"][0]["data"] == {
        "nodeType": "Train",
        "config": {"primitiveSlots": [{"id": "s"}], "endSlots": []},
    }


def test_deeppcb_workflow_preserves_explicit_config_ports_and_source_map():
    source = '''kind = DatasetConfigBuilderVisionNode(
    id="kind", image_field="images",
    user_prompt_field="prompt", assistant_response_field="gt",
)
extra = DatasetExtraConfigBuilderNode(id="extra", max_seq_length=4096)

data = DatasetConfigBuilderNode(
    id="data",
    train_data_path="/workspace/dataset/train_messages.jsonl",
    dataset_kind_config=kind.dataset_kind_config,
    dataset_extra_config=extra.dataset_extra_config,
)

model = ModelConfigBuilderNode(
    id="model",
    model_path="/workspace/models/Qwen/Qwen3-VL-2B-Instruct",
    model_type="qwen3vl",
)

lora = LoraConfigBuilderNode(
    id="lora", lora_rank=16, lora_dropout=0.05,
    target_modules="q_proj,k_proj,v_proj,o_proj",
)

config = TrainingConfigBuilderNode(
    id="config", num_epochs=3, batch_size=2, grad_accum=4,
    learning_rate=0.0001, lr_scheduler_type="linear",
    logging_steps=1, save_steps=25, eval_steps=25,
    save_total_limit=4, seed=42, max_grad_norm=1.0,
)
accelerate = AccelerateConfigBuilderNode(id="accelerate", zero_stage=0)
wandb = PyroMindWandbConfigBuilderNode(
    id="wandb", wandb_api_key="Auto-fill",
    wandb_project="deeppcb-flywheel", wandb_name="round1-attempt2",
)

train = ModelTrainSFTNode(
    id="train",
    output_path="/workspace/train/round1-attempt2",
    dataset_config=data.dataset_config,
    training_config=config.training_config,
    model_config=model.model_config,
    accelerate_config=accelerate.accelerate_config,
    wandb_config=wandb.wandb_config,
    lora_config=lora.lora_config,
    gpu_count=1,
    gpu_product="NVIDIA-H20",
)
'''
    converter = DslConverter()
    legacy = converter.from_python_with_metadata(source, name="deeppcb")
    submission = prepare_dsl_submission(source, "deeppcb", None)
    workflow = submission.request.workflow

    assert {key: workflow[key] for key in legacy["workflow"]} == legacy["workflow"]
    assert len(workflow["nodes"]) == 9
    assert len(workflow["edges"]) == 8
    assert {
        "source": "config",
        "target": "train",
        "sourceHandle": "training_config",
        "targetHandle": "training_config",
    } in workflow["edges"]
    config = {node["id"]: node["data"]["config"] for node in workflow["nodes"]}
    assert config["config"]["save_total_limit"] == 4
    assert config["wandb"]["wandb_api_key"] == "Auto-fill"
    assert submission.node_sources["train"] == ("train", 37)
    assert legacy["metadata"]["node_line_map"]["train"] == 37
    assert legacy["metadata"]["line_node_map"]["37"] == "train"


@pytest.mark.parametrize("input_id,output_id", [("s_1", "e_1"), ("Slot_2", "Slot_2"), ("_x", "slot_e_1")])
def test_output_slots_survive_xyflow_dsl_submission(input_id, output_id):
    start = [
        {"id": input_id, "name": "flag", "primitiveType": "BOOLEAN", "value": False},
        {"id": "memo", "name": "备注", "primitiveType": "STRING", "value": "中文内容"},
    ]
    slots = [
        {"id": output_id, "name": "result-v_2", "sourceNodeId": "2", "sourceHandle": "source"}
    ]
    workflow = {
        "nodes": [
            {"id": "1", "data": {"nodeType": "InputNode", "primitiveSlots": start}},
            {
                "id": "2",
                "data": {"nodeType": "SleepNode", "config": {"origin": "stale"}},
            },
            {
                "id": "3",
                "data": {
                    "nodeType": "OutputNode",
                    "nodeDefinition": None,
                    "endSlots": slots,
                    "config": {output_id: "stale"},
                    "disabled": True,
                },
            },
        ],
        "edges": [
            {
                "source": "1",
                "sourceHandle": input_id,
                "target": "2",
                "targetHandle": "origin",
            },
            {
                "source": "2",
                "sourceHandle": "source",
                "target": "3",
                "targetHandle": output_id,
            },
        ],
    }
    code = DslConverter().to_python(workflow)
    assert f".{input_id}" in code and f"{output_id}=" in code
    assert "stale" not in code
    assert "InputNode(" in code and "OutputNode(" in code
    restored = prepare_dsl_submission(code, "workflow", None).request.workflow
    assert restored["nodes"][0]["data"]["nodeType"] == "InputNode"
    assert restored["nodes"][2]["data"]["nodeType"] == "OutputNode"
    assert restored["nodes"][0]["data"]["primitiveSlots"] == start
    assert restored["nodes"][2]["data"]["endSlots"] == slots
    assert restored["nodes"][2]["data"]["disabled"] is True
    assert restored["edges"] == workflow["edges"]


@pytest.mark.parametrize("kind,field", [("InputNode", "primitiveSlots"), ("OutputNode", "endSlots")])
@pytest.mark.parametrize(
    "slot_id",
    [
        "e-1", "e.1", "class", "id", "disabled", "endSlots", "primitiveSlots", "origin",
        "__debug__", "槽位", "s_中文", "é", "ｘ", "a\u200db", "7", "  x", "x\n", "", 7, None,
    ],
)
def test_invalid_slot_id_rejected_in_both_dsl_directions(kind, field, slot_id):
    slots = [{"id": slot_id, "name": "result"}]
    data = {"nodeType": kind, field: slots, "disabled": True}
    node = {"id": "1", "data": data}
    converter = DslConverter()
    error = rf"{field}\[0\]\.id"
    with pytest.raises(ValueError, match=error):
        converter.to_python({"nodes": [node], "edges": []})
    with pytest.raises(ValueError, match=error):
        converter.from_python(f"n = {kind}(id=1, {field}={slots!r}, disabled=True)")


def test_top_level_canvas_type_validates_slot_ids_even_with_a_display_label():
    data = {"label": "My results", "endSlots": [{"id": "id", "name": "result"}]}
    node = {"id": "1", "type": "OutputNode", "data": data}
    with pytest.raises(ValueError, match=r"endSlots\[0\]\.id"):
        DslConverter().to_python({"nodes": [node], "edges": []})


def test_output_slot_name_error_points_to_the_dsl_assignment():
    code = (
        'job = SleepNode(id="2")\n'
        'out = OutputNode(id="3", endSlots=[{"id":"e1","name":"结果"}], e1=job.source)'
    )
    with pytest.raises(ValueError, match=r"endSlots\[0\].name"):
        DslConverter().from_python(code)
    with pytest.raises(DslSubmissionValidationError) as error:
        prepare_dsl_submission(code, "workflow", "run-1")
    issue = error.value.report.errors[0]
    assert (issue.node_code, issue.dsl_variable, issue.dsl_line) == ("3", "out", 2)
    assert (issue.field, issue.issue_code) == ("endSlots", "INVALID_OUTPUT_SLOT")


@pytest.mark.parametrize("kind", ["InputNode", "OutputNode"])
def test_dsl_rejects_duplicate_canvas_nodes_including_disabled_nodes(kind):
    with pytest.raises(ValueError, match=f"only one {kind}"):
        DslConverter().from_python(f"a = {kind}()\nb = {kind}(disabled=True)")


def test_empty_output_dsl_roundtrip():
    converter = DslConverter()
    workflow = converter.from_python("result = OutputNode(id=3, endSlots=[])")
    assert converter.from_python(converter.to_python(workflow)) == workflow
