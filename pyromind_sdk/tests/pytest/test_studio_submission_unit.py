import asyncio
import json
import socket
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import aiohttp
import pytest
from pydantic import ValidationError
from requests import Response
from urllib3.exceptions import ReadTimeoutError

import pyromind_sdk
from pyromind_sdk import DslSubmissionUnknownError, DslSubmissionValidationError
from pyromind_sdk.client.async_base import PyroMindAsyncAPIError
from pyromind_sdk.client.async_studio import AsyncStudioClient
from pyromind_sdk.client.base import PyroMindAPIError
from pyromind_sdk.client.models import (
    TrainingTaskCreateRequest,
    TrainingTaskCreateResponse,
    WorkflowRunRequest,
)
from pyromind_sdk.client.studio import StudioClient

_DSL = (
    'data = DatasetConfigBuilderNode(id="007", train_data_path="/data/train.jsonl")\n'
    '\n'
    'train = ModelTrainSFTNode(id="train", dataset_config=data.dataset_config, output_path="/output")\n'
)
_OUT_ID = "agent#run"
_SUCCESS = {"success": True, "data": {"task_id": "12345", "name": "train", "status": "Pending"}}


@pytest.fixture(params=[StudioClient, AsyncStudioClient])
def studio(request):
    client = request.param(api_key="unit-test-key", cluster="test#pre", max_retries=3)
    yield client
    if isinstance(client, StudioClient):
        client.close()


def _call(method, *args, **kwargs):
    value = method(*args, **kwargs)
    return asyncio.run(value) if asyncio.iscoroutine(value) else value


def _stub_post(studio, *, body=None, error=None):
    mock = AsyncMock if isinstance(studio, AsyncStudioClient) else Mock
    studio.post = mock(return_value=body, side_effect=error)
    return studio.post


def _api_error(studio, status, body):
    error_type = PyroMindAsyncAPIError if isinstance(studio, AsyncStudioClient) else PyroMindAPIError
    return error_type("Platform error", status_code=status, response=body, headers={"X-Trace-ID": "trace-123"})


def test_studio_graph_submission_serializes_business_fields_in_workflow_execution_argos():
    execution_argos = [{"out_id": "agent#run", "metadata": {"run": "r1"}}]
    request = TrainingTaskCreateRequest(
        name="train",
        workflow={"nodes": [], "execution_argos": execution_argos},
    )

    assert request.model_dump() == {
        "name": "train",
        "workflow": {"nodes": [], "execution_argos": execution_argos},
    }
    assert "out_id" not in TrainingTaskCreateRequest.model_fields


@pytest.mark.parametrize("out_id", ["agent#run", "", None, 123])
def test_studio_graph_submission_rejects_top_level_out_id(out_id) -> None:
    with pytest.raises(ValidationError, match=r"workflow\.execution_argos"):
        TrainingTaskCreateRequest(name="train", workflow={"nodes": []}, out_id=out_id)


def test_studio_named_submission_serializes_business_fields_in_execution_argos():
    execution_argos = [{"out_id": "agent#run", "metadata": {"run": "r1"}}]
    request = WorkflowRunRequest(workflow_name="train", execution_argos=execution_argos)

    assert request.model_dump()["execution_argos"] == execution_argos


def test_studio_named_submission_allows_missing_execution_argos():
    request = WorkflowRunRequest(workflow_name="train")

    assert request.model_dump()["execution_argos"] is None


def test_dsl_submission_only_exports_exceptions_at_package_root():
    assert {"DslSubmissionUnknownError", "DslSubmissionValidationError"} <= set(pyromind_sdk.__all__)
    for name in ("DslSubmissionMessage", "DslSubmissionValidationIssue", "DslSubmissionValidationReport"):
        assert name not in pyromind_sdk.__all__
        assert not hasattr(pyromind_sdk, name)


def test_submit_dsl_creates_xyflow_in_memory(studio, monkeypatch, tmp_path):
    for var in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_STATE_HOME"):
        monkeypatch.setenv(var, str(tmp_path))
    monkeypatch.chdir(tmp_path)
    post = _stub_post(studio, body=_SUCCESS)

    task = _call(studio.submit_dsl, _DSL, name="train", out_id=_OUT_ID)

    assert isinstance(task, TrainingTaskCreateResponse)
    assert (task.task_id, task.status) == ("12345", "Pending")
    payload = post.call_args.kwargs["json_data"]
    post.assert_called_once_with("/studio/tasks", json_data=payload, retry=False, allow_redirects=False)
    assert set(payload) == {"name", "workflow"}
    workflow = payload["workflow"]
    assert workflow["name"] == payload["name"] == "train"
    assert UUID(workflow["id"]).version == 4
    assert [node["id"] for node in workflow["nodes"]] == ["7", "train"]
    assert workflow["nodes"][0]["data"]["config"]["train_data_path"] == "/data/train.jsonl"
    assert workflow["edges"] == [{
        "source": "7", "target": "train", "sourceHandle": "dataset_config", "targetHandle": "dataset_config",
    }]
    assert workflow["execution_argos"] == [{"out_id": _OUT_ID}]
    assert not list(tmp_path.iterdir())


def test_submit_dsl_preserves_distinct_ids_for_platform_validation(studio):
    dsl = 'data = Dataset(id="Prepare.Data")\ntrain = Train(id="prepare_data", data=data.output)'
    result = {"errors": [{"node_id": "prepare_data", "message": "Invalid input"}]}
    error = {
        "code": "WORKFLOW_VALIDATION_FAILED",
        "message": "Invalid graph",
        "details": {"validation_result": result},
    }
    post = _stub_post(studio, error=_api_error(studio, 400, {"detail": {"error": error}}))

    with pytest.raises(DslSubmissionValidationError) as caught:
        _call(studio.submit_dsl, dsl, name="train")

    post.assert_called_once()
    graph = post.call_args.kwargs["json_data"]["workflow"]
    assert [node["id"] for node in graph["nodes"]] == ["Prepare.Data", "prepare_data"]
    assert caught.value.report.stage == "platform_validation"
    (issue,) = caught.value.report.errors
    assert (issue.node_code, issue.dsl_variable, issue.dsl_line) == ("prepare_data", "train", 2)


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("# comment only", "EMPTY_WORKFLOW"),
        ("result = Node(", "INVALID_SYNTAX"),
        ("print('not a node')", "UNSUPPORTED_STATEMENT"),
        ("first = second = Node()", "UNSUPPORTED_ASSIGNMENT"),
        ("result = namespace().Node()", "UNSUPPORTED_NODE_TYPE"),
        ("result = Node(1)", "POSITIONAL_ARGUMENT"),
        ("result = Node(**params)", "UNSUPPORTED_UNPACKING"),
        ("result = Node(value=1, value=2)", "DUPLICATE_PARAMETER"),
        ("result = Node(value=[1, dynamic])", "UNSUPPORTED_ARGUMENT"),
        ("result = Node(value={'nested': [1, dynamic]})", "UNSUPPORTED_ARGUMENT"),
        ("result = Node(value={1: 'numeric key'})", "UNSUPPORTED_ARGUMENT"),
        ("result = Node(value={'key': 1, 'key': 2})", "UNSUPPORTED_ARGUMENT"),
        ("result = Node(value={'key': **params})", "INVALID_SYNTAX"),
        ("result = Node(value={**params})", "UNSUPPORTED_ARGUMENT"),
        ("result = Node(value=(1, 2))", "UNSUPPORTED_ARGUMENT"),
        ("result = Node(value=1e500)", "UNSUPPORTED_ARGUMENT"),
        ("result = Node(value=make_value())", "UNSUPPORTED_ARGUMENT"),
        ("result = Node(id=True)", "INVALID_NODE_ID"),
        ("result = Node(id='   ')", "INVALID_NODE_ID"),
        (f"result = Node(id={'x' * 33!r})", "INVALID_NODE_ID"),
    ],
)
def test_submit_dsl_rejects_unsupported_or_lossy_dsl_before_post(studio, source, code):
    post = _stub_post(studio)
    with pytest.raises(DslSubmissionValidationError) as raised:
        _call(studio.submit_dsl, source, name="train")

    post.assert_not_called()
    assert raised.value.report.stage == "dsl_validation"

    (issue,) = raised.value.report.errors
    assert issue.issue_code == code
    assert issue.dsl_line == (None if code == "EMPTY_WORKFLOW" else 1)


@pytest.mark.parametrize(
    ("source", "code", "locations"),
    [
        (
            'source = Node(id="007")\n\ntrain = Node(id=7)',
            "DUPLICATE_NODE_ID",
            [("7", "source", 1), ("7", "train", 3)],
        ),
        (
            'source = Node(id="first")\n\nsource = Node(id="second")',
            "DUPLICATE_VARIABLE",
            [("first", "source", 1), ("second", "source", 3)],
        ),
        (
            'first = OutputNode(id="007")\n\nsecond = OutputNode(id=8)',
            "DUPLICATE_OUTPUT_NODE",
            [("7", "first", 1), ("8", "second", 3)],
        ),
        (
            'first = OutputNode(disabled=True)\nsecond = OutputNode(endSlots=[])',
            "DUPLICATE_OUTPUT_NODE",
            [("1", "first", 1), ("2", "second", 2)],
        ),
        (
            'a = InputNode(id="007")\nb = InputNode(id="extra", disabled=True)',
            "DUPLICATE_INPUT_NODE",
            [("7", "a", 1), ("extra", "b", 2)],
        ),
    ],
)
def test_submit_dsl_reports_both_source_locations_for_conflicts(studio, source, code, locations):
    post = _stub_post(studio)
    with pytest.raises(DslSubmissionValidationError) as raised:
        _call(studio.submit_dsl, source, name="train")

    post.assert_not_called()
    assert raised.value.report.stage == "dsl_validation"

    issues = raised.value.report.errors
    assert [issue.issue_code for issue in issues] == [code, code]
    assert [
        (issue.node_code, issue.dsl_variable, issue.dsl_line) for issue in issues
    ] == locations


def test_submit_dsl_generates_a_new_out_id_for_each_call(studio):
    post = _stub_post(studio, error=_api_error(studio, 504, {}))
    values = set()

    for kwargs in ({}, {"out_id": None}, {"out_id": ""}):
        with pytest.raises(DslSubmissionUnknownError) as caught:
            _call(studio.submit_dsl, _DSL, name="train", **kwargs)

        value = post.call_args.kwargs["json_data"]["workflow"]["execution_argos"][0]["out_id"]
        assert caught.value.out_id == value
        prefix, uuid = value.split(":", 1)
        assert prefix == "sdk-dsl"
        assert UUID(uuid).version == 4 and str(UUID(uuid)) == uuid
        values.add(value)

    assert len(values) == post.call_count == 3


@pytest.mark.parametrize("out_id", ["0", "测" * 255, " Agent#Run ", "sdk-dsl:custom"])
def test_submit_dsl_preserves_custom_out_id(studio, out_id):
    post = _stub_post(studio, body=_SUCCESS)

    _call(studio.submit_dsl, _DSL, name="train", out_id=out_id)

    post.assert_called_once()
    assert post.call_args.kwargs["json_data"]["workflow"]["execution_argos"] == [{"out_id": out_id}]


@pytest.mark.parametrize("out_id", ["x" * 256, 123, 0, False, []])
def test_submit_dsl_rejects_invalid_out_id_before_post(studio, out_id):
    post = _stub_post(studio)

    with pytest.raises(ValueError, match="out_id"):
        _call(studio.submit_dsl, _DSL, name="train", out_id=out_id)

    post.assert_not_called()


@pytest.mark.parametrize(("out_id", "reported_id"), [(None, None), ("", None), (_OUT_ID, _OUT_ID)])
def test_submit_dsl_reports_undefined_reference_without_post(studio, out_id, reported_id):
    post = _stub_post(studio)
    dsl = _DSL.replace("data.dataset_config", "missing.dataset_config")

    with pytest.raises(DslSubmissionValidationError) as caught:
        _call(studio.submit_dsl, dsl, name="train", out_id=out_id)

    post.assert_not_called()
    assert caught.value.report.model_dump() == {
        "stage": "dsl_validation",
        "code": "DSL_VALIDATION_FAILED",
        "task_id": None,
        "out_id": reported_id,
        "trace_id": None,
        "errors": [{
            "scope": "node",
            "node_code": "train",
            "dsl_variable": "train",
            "dsl_line": 3,
            "issue_code": "UNDEFINED_REFERENCE",
            "field": "dataset_config",
            "error": [{"message": "Undefined variable: missing", "truncated": False}],
        }],
    }


@pytest.mark.parametrize("business_failure", [False, True], ids=["http-400", "business-failure"])
def test_submit_dsl_reports_existing_platform_validation_summary(studio, business_failure):
    code = "WORKFLOW_VALIDATION_FAILED"
    message = (
        "Workflow validation failed: [WORKFLOW_SCHEMA_INVALID] "
        "Node train (type 'ModelTrainSFTNode') is missing required parameter 'output_path' "
        "(not found in config, incoming edges, or a default) (node_id=train)"
    )
    dsl = _DSL.replace(', output_path="/output"', "")
    if business_failure:
        post = _stub_post(studio, body={"success": False, "error_code": code, "message": message})
    else:
        body = {"success": False, "error": {"code": code, "message": message, "details": None}}
        post = _stub_post(studio, error=_api_error(studio, 400, {"detail": body}))

    with pytest.raises(DslSubmissionValidationError) as caught:
        _call(studio.submit_dsl, dsl, name="train", out_id=_OUT_ID)

    post.assert_called_once()
    report = caught.value.report
    assert (report.stage, report.code, report.task_id, report.out_id) == ("platform_validation", code, None, _OUT_ID)
    assert report.trace_id == (None if business_failure else "trace-123")
    issue, = report.errors
    assert (issue.scope, issue.node_code, issue.dsl_variable, issue.dsl_line, issue.field) == (
        "workflow", None, None, None, None,
    )
    assert issue.issue_code is None
    assert issue.error[0].message == message


@pytest.mark.parametrize("business_failure", [False, True], ids=["http-400", "business-failure"])
def test_submit_dsl_maps_structured_platform_validation_errors(studio, business_failure):
    code = "WORKFLOW_VALIDATION_FAILED"
    result = {
        "valid": False,
        "errors": [
            {"code": "WORKFLOW_SCHEMA_INVALID", "node_id": "7", "field": "train_data_path",
             "message": "Invalid training data path"},
            {"code": "WORKFLOW_SCHEMA_INVALID", "node_id": "train", "message": "Invalid node input"},
            {"code": "NODE_INFO_UNAVAILABLE", "message": "Node definitions are unavailable"},
        ],
        "warnings": [{"code": "UNUSED_PARAMETER", "message": "Unused parameter"}],
    }
    details = {
        "task_id": 1679 if business_failure else "1679",
        "validation_result": result,
    }
    if business_failure:
        post = _stub_post(
            studio,
            body={
                "success": False,
                "error_code": code,
                "message": "Validation failed",
                "data": details,
            },
        )
    else:
        error = {"code": code, "message": "Validation failed", "details": details}
        post = _stub_post(studio, error=_api_error(studio, 400, {"detail": {"error": error}}))

    with pytest.raises(DslSubmissionValidationError) as caught:
        _call(studio.submit_dsl, _DSL, name="train", out_id=_OUT_ID)

    post.assert_called_once()
    report = caught.value.report
    assert (report.stage, report.code) == ("platform_validation", code)
    assert (report.task_id, report.out_id) == ("1679", _OUT_ID)
    assert report.trace_id == (None if business_failure else "trace-123")
    assert [
        (issue.scope, issue.node_code, issue.dsl_variable, issue.dsl_line, issue.issue_code, issue.field,
         issue.error[0].message)
        for issue in report.errors
    ] == [
        ("node", "7", "data", 1, "WORKFLOW_SCHEMA_INVALID", "train_data_path", "Invalid training data path"),
        ("node", "train", "train", 3, "WORKFLOW_SCHEMA_INVALID", None, "Invalid node input"),
        ("workflow", None, None, None, "NODE_INFO_UNAVAILABLE", None, "Node definitions are unavailable"),
    ]


@pytest.mark.parametrize("task_id", [None, "", "  ", False, 1.5, {"id": 1679}])
def test_submit_dsl_ignores_invalid_validation_task_id(studio, task_id):
    details = {
        "task_id": task_id,
        "validation_result": {"errors": [{"message": "Invalid input"}]},
    }
    error = {"code": "WORKFLOW_VALIDATION_FAILED", "details": details}
    _stub_post(studio, error=_api_error(studio, 400, {"detail": {"error": error}}))

    with pytest.raises(DslSubmissionValidationError) as caught:
        _call(studio.submit_dsl, _DSL, name="train")

    assert caught.value.report.task_id is None
    assert caught.value.report.errors[0].error[0].message == "Invalid input"


def test_submit_dsl_maps_unknown_node_to_source(studio):
    dsl = '\nrun = SdkUnknownNode(id="missing", cpu=1, memory=1)'
    result = {
        "valid": False,
        "errors": [{
            "code": "NODE_INFO_UNAVAILABLE",
            "node_id": "missing",
            "node_type": "SdkUnknownNode",
            "message": "Unknown or unavailable node type 'SdkUnknownNode'",
        }],
    }
    error = {"code": "WORKFLOW_VALIDATION_FAILED", "details": {"validation_result": result}}
    _stub_post(studio, error=_api_error(studio, 400, {"detail": {"error": error}}))

    with pytest.raises(DslSubmissionValidationError) as caught:
        _call(studio.submit_dsl, dsl, name="unknown")

    report = caught.value.report
    assert report.stage == "platform_validation"
    assert report.task_id is None
    (issue,) = report.errors
    assert (issue.scope, issue.issue_code) == ("node", "NODE_INFO_UNAVAILABLE")
    assert (issue.node_code, issue.dsl_variable, issue.dsl_line) == ("missing", "run", 2)


@pytest.mark.parametrize("node_id, secret", [("train", "a"), (7, "7")])
def test_redacting_node_code_keeps_source_location(studio, node_id, secret):
    dsl = f"\nrun = UnknownNode(id={node_id!r}, api_key={secret!r})"
    issue = {"node_id": node_id, "message": "Unknown type"}
    error = {
        "code": "WORKFLOW_VALIDATION_FAILED",
        "details": {"validation_result": {"errors": [issue]}},
    }
    _stub_post(studio, error=_api_error(studio, 400, {"detail": {"error": error}}))

    with pytest.raises(DslSubmissionValidationError) as caught:
        _call(studio.submit_dsl, dsl, name="unknown")

    (reported,) = caught.value.report.errors
    assert reported.node_code is None
    assert reported.scope == "node"
    assert (reported.dsl_variable, reported.dsl_line) == ("run", 2)


def test_submit_dsl_redacts_submitted_credentials_from_platform_summary(studio):
    dsl = _DSL.replace('output_path="/output"', 'output_path="/output", api_key="private-marker"')
    _stub_post(studio, error=_api_error(studio, 400, {"detail": {"error": {
        "code": "WORKFLOW_VALIDATION_FAILED", "message": "Invalid credential private-marker", "details": None,
    }}}))

    with pytest.raises(DslSubmissionValidationError) as caught:
        _call(studio.submit_dsl, dsl, name="train")

    assert "private-marker" not in caught.value.report.model_dump_json()
    assert caught.value.report.errors[0].error[0].message.startswith("Invalid credential ")


def test_submit_dsl_redacts_structured_platform_issues(studio):
    dsl = _DSL.replace('output_path="/output"', 'output_path="/output", api_key="private-marker"')
    error = {
        "code": "WORKFLOW_VALIDATION_FAILED",
        "message": "Validation failed",
        "details": {"validation_result": {"errors": [{
            "code": "WORKFLOW_SCHEMA_INVALID",
            "node_id": "train",
            "message": "Invalid credential private-marker",
            "detail": {"raw_message": "private-marker"},
        }]}},
    }
    _stub_post(studio, error=_api_error(studio, 400, {"detail": {"error": error}}))

    with pytest.raises(DslSubmissionValidationError) as caught:
        _call(studio.submit_dsl, dsl, name="train")

    assert "private-marker" not in caught.value.report.model_dump_json()
    assert caught.value.report.errors[0].dsl_line == 3


@pytest.mark.parametrize("status", [401, 403, 429])
def test_submit_dsl_preserves_other_explicit_rejections(studio, status):
    error = _api_error(studio, status, {"detail": {"error": {"code": "FORBIDDEN", "message": "Denied"}}})
    _stub_post(studio, error=error)

    with pytest.raises(type(error)) as caught:
        _call(studio.submit_dsl, _DSL, name="train")

    assert caught.value is error


@pytest.mark.parametrize("status", [None, 502, 503, 504])
def test_submit_dsl_keeps_out_id_after_ambiguous_transport_failure(studio, status):
    post = _stub_post(studio, error=_api_error(studio, status, {}))

    with pytest.raises(DslSubmissionUnknownError) as caught:
        _call(studio.submit_dsl, _DSL, name="train", out_id=_OUT_ID)

    post.assert_called_once()
    assert post.call_args.kwargs["retry"] is False
    assert post.call_args.kwargs["allow_redirects"] is False
    assert caught.value.out_id == _OUT_ID
    assert caught.value.trace_id == "trace-123"


@pytest.mark.parametrize("task_id", [None, "", "  "])
def test_submit_dsl_treats_success_without_valid_task_id_as_unknown(studio, task_id):
    _stub_post(studio, body={"success": True, "data": {**_SUCCESS["data"], "task_id": task_id}})

    with pytest.raises(DslSubmissionUnknownError) as caught:
        _call(studio.submit_dsl, _DSL, name="train", out_id=_OUT_ID)

    assert caught.value.out_id == _OUT_ID


def _output_request(name: str) -> TrainingTaskCreateRequest:
    slots = [{"id": "e1", "name": name}]
    return TrainingTaskCreateRequest(
        name="train",
        workflow={
            "nodes": [
                {"id": "1", "data": {"nodeType": "SleepNode"}},
                {"id": "2", "data": {"nodeType": "OutputNode", "endSlots": slots}},
            ],
            "edges": [
                {"source": "1", "sourceHandle": "source", "target": "2", "targetHandle": "e1"}
            ],
        },
    )


@pytest.mark.parametrize("method", ["create", "create_and_wait"])
@pytest.mark.parametrize("case", ["missing", "no_edges", "duplicate", "conflict", "outgoing", "local", "top_level"])
def test_create_rejects_invalid_output_connections_before_post(studio, method, case):
    post = _stub_post(studio, error=AssertionError("unexpected submission"))
    request = _output_request("result")
    nodes, edges = request.workflow["nodes"], request.workflow["edges"]
    if case == "missing":
        edges.clear()
    elif case == "no_edges":
        del request.workflow["edges"]
    elif case == "duplicate":
        edges.append(edges[0].copy())
    elif case == "conflict":
        nodes[1]["data"]["endSlots"][0]["sourceHandle"] = "other"
    elif case == "outgoing":
        edges.append({"source": "2", "sourceHandle": "result", "target": "1", "targetHandle": "origin"})
    elif case == "top_level":
        nodes[0] = {"id": "1", "type": "InputNode", "data": {}}
    else:
        nodes[0]["data"]["nodeType"] = "InputNode"
    with pytest.raises(ValueError, match="endSlots|OutputNode"):
        _call(getattr(studio, method), request)
    post.assert_not_called()


@pytest.mark.parametrize("binding", ["", ", e2=job.source", ", e1=job.wrong"])
def test_submit_dsl_reports_output_binding_location_before_post(studio, binding):
    post = _stub_post(studio, error=AssertionError("unexpected submission"))
    slots = [{"id": "e1", "name": "result", "sourceHandle": "source"}]
    code = f'job = SleepNode(id=1)\n\nout = OutputNode(id="end", endSlots={slots!r}{binding})'
    with pytest.raises(DslSubmissionValidationError) as raised:
        _call(studio.submit_dsl, code, name="train", out_id=_OUT_ID)
    (issue,) = raised.value.report.errors
    assert (issue.node_code, issue.dsl_line, issue.dsl_variable) == ("end", 3, "out")
    assert (issue.issue_code, issue.field) == ("INVALID_OUTPUT_SLOT", "endSlots")
    post.assert_not_called()


def test_empty_output_is_still_submitted_without_edges(studio):
    post = _stub_post(studio, body=_SUCCESS)
    request = TrainingTaskCreateRequest(name="train", workflow={"nodes": [
        {"id": "1", "data": {"nodeType": "OutputNode", "endSlots": []}},
    ]})
    assert _call(studio.create, request).task_id == "12345"
    post.assert_called_once_with("/studio/tasks", json_data=request.model_dump())


def test_create_accepts_64_character_output_name_after_trimming(studio):
    post = _stub_post(studio, body=_SUCCESS)
    request = _output_request(" " + "a" * 64 + " ")
    assert _call(studio.create, request).task_id == "12345"
    post.assert_called_once_with("/studio/tasks", json_data=request.model_dump())


@pytest.mark.parametrize("method", ["create", "create_and_wait"])
@pytest.mark.parametrize("name", ["a" * 65, "训练结果"])
def test_create_rejects_invalid_output_names_before_post(studio, method, name):
    post = _stub_post(studio, error=AssertionError("unexpected submission"))
    with pytest.raises(ValueError, match=r"endSlots\[0\]\.name"):
        _call(getattr(studio, method), _output_request(name))
    post.assert_not_called()


@pytest.mark.parametrize("method", ["create", "create_and_wait"])
@pytest.mark.parametrize("kind", ["InputNode", "OutputNode"])
def test_create_counts_disabled_canvas_nodes_before_post(studio, method, kind):
    post = _stub_post(studio)
    request = TrainingTaskCreateRequest(name="train", workflow={"nodes": [
        {"id": "1", "data": {"nodeType": kind}},
        {"id": "2", "data": {"nodeType": kind, "disabled": True}},
    ]})
    with pytest.raises(ValueError, match=f"only one {kind}"):
        _call(getattr(studio, method), request)
    post.assert_not_called()


@pytest.mark.parametrize(
    "kind,field,code",
    [
        ("InputNode", "primitiveSlots", "INVALID_INPUT_SLOT"),
        ("OutputNode", "endSlots", "INVALID_OUTPUT_SLOT"),
    ],
)
@pytest.mark.parametrize("slot_id", ["e-1", "槽位_2"])
def test_invalid_slot_id_blocks_xyflow_and_dsl_before_post(studio, kind, field, code, slot_id):
    post = _stub_post(studio, error=AssertionError("unexpected submission"))
    slots = [{"id": slot_id, "name": "model-path"}]
    node = {"id": "2", "data": {"nodeType": kind, field: slots}}
    request = TrainingTaskCreateRequest(name="train", workflow={"nodes": [node]})
    for method in (studio.create, studio.create_and_wait):
        with pytest.raises(ValueError, match=rf"{field}\[0\]\.id"):
            _call(method, request)

    source = f'job = SleepNode(id="1")\nn = {kind}(id="2", {field}={slots!r})'
    with pytest.raises(DslSubmissionValidationError) as raised:
        _call(studio.submit_dsl, source, name="train")
    (issue,) = raised.value.report.errors
    assert (issue.issue_code, issue.field, issue.dsl_line, issue.node_code) == (code, field, 2, "2")
    assert f"{field}[0].id" in issue.error[0].message
    post.assert_not_called()


def test_submit_dsl_reports_overlong_output_before_post(studio):
    post = _stub_post(studio)
    slots = [{"id": "e1", "name": "a" * 65}]
    source = f'job = SleepNode(id="1")\nout = OutputNode(id="2", endSlots={slots!r}, e1=job.source)'
    with pytest.raises(DslSubmissionValidationError) as raised:
        _call(studio.submit_dsl, source, name="train")
    post.assert_not_called()
    (issue,) = raised.value.report.errors
    assert (issue.issue_code, issue.dsl_line) == ("INVALID_OUTPUT_SLOT", 2)
    assert "64 characters" in issue.error[0].message


def test_ordinary_create_retains_its_request_options(studio):
    post = _stub_post(studio, body=_SUCCESS)
    request = TrainingTaskCreateRequest(name="train", workflow={"nodes": []})

    assert _call(studio.create, request).task_id == "12345"
    post.assert_called_once_with("/studio/tasks", json_data=request.model_dump())


def test_sync_transport_disables_post_replays_only_during_submit_dsl(monkeypatch):
    with StudioClient(api_key="unit-test-key", cluster="test#pre", max_retries=3) as studio:
        calls = []

        def request(method, url, **kwargs):
            policy = studio.session.get_adapter(url).max_retries
            request_error = ReadTimeoutError(None, url, "response lost")
            calls.append(kwargs)
            assert not policy.is_retry(method, 503)
            with pytest.raises(ReadTimeoutError):
                policy.increment(method=method, url=url, error=request_error)
            response = Response()
            response.status_code = 503
            response._content = b'{"detail": "Temporarily unavailable"}'
            return response

        monkeypatch.setattr(studio.session, "request", request)
        with pytest.raises(DslSubmissionUnknownError):
            studio.submit_dsl(_DSL, name="train", out_id=_OUT_ID)

        assert studio.session.get_adapter(studio.base_url).max_retries.is_retry("POST", 503)
    assert len(calls) == 1 and calls[0]["allow_redirects"] is False


@pytest.mark.parametrize(
    "error", [socket.timeout, ConnectionRefusedError, socket.gaierror]
)
def test_sync_submit_dsl_connection_failure_through_http_adapter(monkeypatch, error):
    # Keep requests and urllib3 in the call path, replacing only the socket connection.
    connect = Mock(side_effect=error)
    monkeypatch.setattr("urllib3.util.connection.create_connection", connect)
    with StudioClient(
        api_key="unit-test-key", cluster="test#pre", max_retries=3
    ) as studio:
        studio.session.trust_env = False
        with pytest.raises(DslSubmissionUnknownError) as caught:
            studio.submit_dsl(_DSL, name="train", out_id=_OUT_ID)

    connect.assert_called_once()
    assert caught.value.out_id == _OUT_ID
    assert caught.value.trace_id


def test_sync_submit_dsl_refreshes_the_ticket_after_401(monkeypatch):
    with StudioClient(api_key="unit-test-key", cluster="test#pre") as studio:
        first, second = Response(), Response()
        first.status_code = 401
        second.status_code = 200
        second._content = json.dumps(_SUCCESS).encode()
        send = Mock(side_effect=[first, second])
        refresh = Mock(wraps=studio._tokens.token)
        monkeypatch.setattr(studio.session, "request", send)
        monkeypatch.setattr(studio._tokens, "token", refresh)

        assert studio.submit_dsl(_DSL, name="train", out_id=_OUT_ID).task_id == "12345"

    assert send.call_count == 2
    assert sum(bool(item.kwargs.get("force_refresh")) for item in refresh.call_args_list) == 1
    assert send.call_args_list[0].kwargs["json"] == send.call_args_list[1].kwargs["json"]


class _AsyncReply:
    def __init__(self, status=200, body=None, *, error=None):
        self.status = status
        self.body = body
        self.error = error
        self.headers = {}
        self.ok = status < 400
        self.content = body is not None

    async def __aenter__(self):
        if self.error is not None:
            raise self.error
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self.body


@pytest.mark.parametrize("body", [None, [], "Unavailable"])
def test_submit_dsl_non_object_503_preserves_generated_out_id(
    studio, monkeypatch, body
):
    if isinstance(studio, StudioClient):
        response = Response()
        response.status_code = 503
        response._content = json.dumps(body).encode()
        send = Mock(return_value=response)
        monkeypatch.setattr(studio.session, "request", send)
    else:
        send = Mock(return_value=_AsyncReply(503, body))
        monkeypatch.setattr(
            studio, "_get_session", AsyncMock(return_value=Mock(request=send))
        )

    with pytest.raises(DslSubmissionUnknownError) as caught:
        _call(studio.submit_dsl, _DSL, name="train")

    send.assert_called_once()
    sent = send.call_args.kwargs["json"]["workflow"]["execution_argos"]
    assert caught.value.out_id == sent[0]["out_id"]
    assert caught.value.trace_id


@pytest.mark.parametrize("reply", [
    _AsyncReply(503, {"detail": "Temporarily unavailable"}),
    _AsyncReply(error=asyncio.TimeoutError("response lost")),
    _AsyncReply(error=aiohttp.ServerDisconnectedError()),
])
def test_async_transport_never_replays_ambiguous_submission(monkeypatch, reply):
    studio = AsyncStudioClient(api_key="unit-test-key", cluster="test#pre", max_retries=3)
    session = Mock()
    session.request.return_value = reply
    monkeypatch.setattr(studio, "_get_session", AsyncMock(return_value=session))

    with pytest.raises(DslSubmissionUnknownError) as caught:
        _call(studio.submit_dsl, _DSL, name="train", out_id=_OUT_ID)

    assert caught.value.out_id == _OUT_ID
    assert caught.value.trace_id
    session.request.assert_called_once()
    assert session.request.call_args.kwargs["allow_redirects"] is False


def test_async_submit_dsl_refreshes_the_ticket_after_401(monkeypatch):
    studio = AsyncStudioClient(api_key="unit-test-key", cluster="test#pre")
    session = Mock()
    session.request.side_effect = [_AsyncReply(401), _AsyncReply(body=_SUCCESS)]
    monkeypatch.setattr(studio, "_get_session", AsyncMock(return_value=session))
    invalidate = AsyncMock(wraps=studio._tokens.invalidate)
    monkeypatch.setattr(studio._tokens, "invalidate", invalidate)

    assert _call(studio.submit_dsl, _DSL, name="train", out_id=_OUT_ID).task_id == "12345"

    invalidate.assert_awaited_once()
    assert session.request.call_count == 2
    assert session.request.call_args_list[0].kwargs["json"] == session.request.call_args_list[1].kwargs["json"]


def test_async_submission_keeps_cancellation(monkeypatch):
    studio = AsyncStudioClient(api_key="unit-test-key", cluster="test#pre", max_retries=3)
    session = Mock()
    session.request.return_value = _AsyncReply(error=asyncio.CancelledError())
    monkeypatch.setattr(studio, "_get_session", AsyncMock(return_value=session))

    with pytest.raises(asyncio.CancelledError):
        _call(studio.submit_dsl, _DSL, name="train", out_id=_OUT_ID)

    session.request.assert_called_once()
