import logging
from datetime import datetime, timezone
from typing import Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from pyromind_sdk import TrainingTaskNodeResponse, TrainingTaskPage
from pyromind_sdk.client import TrainingTaskNodeResponse as ClientNodeResponse
from pyromind_sdk.client._studio_results import studio_result_log_body
from pyromind_sdk.client.async_base import PyroMindAsyncAPIError
from pyromind_sdk.client.async_studio import AsyncStudioClient
from pyromind_sdk.client.base import PyroMindAPIError
from pyromind_sdk.client.models import (
    TrainingTaskNodeResult,
    TrainingTaskResponse,
    TrainingTaskResultError,
)
from pyromind_sdk.client.studio import StudioClient

_NODE = {
    "name": "Train",
    "status": "Failed",
    "started_at": "2026-12-02T06:09:00Z",
    "finished_at": "2026-12-02T06:10:00Z",
    "input": [{"name": "epochs", "value": 5, "truncated": False}],
    "outputs": [{"name": "report", "value": "[Omit]", "truncated": True}],
    "error": [{"message": "Process failed", "truncated": False}],
    "feature": {"wandb_url": "https://wandb.ai/run/7", "annotation": {"retry": False}},
}
_LEGACY_NODE = {
    "node_id": 123,
    "task_id": 17,
    "node_name": "#007",
    "cpu_num": "4c",
    "url": "https://wandb.ai/run/7",
}
_LEGACY_TASK = {
    "task_id": "17",
    "name": "Training",
    "status": "Failed",
    "completed_at": "2026-12-02T06:10:00Z",
    "error_message": "Execution failed",
    "nodes": [_LEGACY_NODE],
}
_WORKFLOW_OUTPUTS = [
    {"name": "model_path", "value": "/workspace/模型", "truncated": False},
    {"name": "report", "value": "[Omit]", "truncated": True},
]
_TASK = {
    **_LEGACY_TASK,
    "out_id": "agent#run",
    "metadata": {"run": "workflow"},
    "user_id": "7",
    "workflow_name": "training-argo",
    "execution_mode": "workflow",
    "finished_at": _NODE["finished_at"],
    "error": [{"message": "Execution failed", "truncated": False}],
    "outputs": _WORKFLOW_OUTPUTS,
    "nodes": [
        {**_LEGACY_NODE, **_NODE, "node_code": "007"},
        {
            "node_id": 124,
            "task_id": 17,
            "node_name": "#008",
            "node_code": "008",
            "status": "Succeeded",
            "outputs": _WORKFLOW_OUTPUTS,
        },
    ],
}

_STOP_RESPONSE = {"success": True, "data": {"task_id": "17", "status": "Terminated"}}


def _task_response(legacy: bool) -> dict:
    return {
        "success": True,
        "metadata": {"request_id": "request-id"},
        "data": _LEGACY_TASK if legacy else _TASK,
    }


def _assert_node_result(node: TrainingTaskNodeResult) -> None:
    assert node.finished_at is not None
    assert node.input is not None
    inputs = [item.model_dump(exclude_unset=True) for item in node.input]
    assert inputs == _NODE["input"]
    assert node.outputs is not None
    outputs = [item.model_dump(exclude_unset=True) for item in node.outputs]
    assert outputs == _NODE["outputs"]
    assert isinstance(node.error, list)
    assert [error.model_dump() for error in node.error] == _NODE["error"]
    assert node.feature == _NODE["feature"]


def _assert_task_result(task: TrainingTaskResponse, legacy: bool) -> None:
    assert task.task_id == "17"
    assert "output_node_code" not in task.model_dump()
    assert task.completed_at is not None
    assert task.error_message == "Execution failed"
    assert task.nodes is not None
    node = task.nodes[0]
    assert node.node_id == 123
    assert node.node_name == "#007"
    assert node.resources is not None
    assert node.resources.cpu == "4"
    assert node.url == _LEGACY_NODE["url"]

    if legacy:
        assert task.outputs is None
        assert task.out_id is None
        assert task.metadata is None
        assert task.error is None
        assert node.node_code is None
        assert node.input is None
        assert node.outputs is None
        assert node.error is None
        return

    assert task.out_id == "agent#run"
    assert task.metadata == {"run": "workflow"}
    assert task.user_id == "7"
    assert task.workflow_name == "training-argo"
    assert task.execution_mode == "workflow"
    assert task.outputs is not None
    assert task.outputs == task.nodes[1].outputs
    outputs = [item.model_dump(exclude_unset=True) for item in task.outputs]
    assert outputs == _WORKFLOW_OUTPUTS
    assert task.finished_at == task.completed_at
    assert isinstance(task.error, list)
    assert [error.model_dump() for error in task.error] == _TASK["error"]
    assert node.node_code == "007"
    _assert_node_result(node)


@pytest.mark.parametrize("legacy", [False, True])
def test_sync_get_task_reads_new_results_and_legacy_responses(legacy: bool) -> None:
    client = StudioClient(api_key="test-key")
    client.get = Mock(return_value=_task_response(legacy))

    _assert_task_result(client.get_task("17"), legacy)

    client.get.assert_called_once_with(
        "/studio/tasks/17", response_log_filter=studio_result_log_body
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_async_get_task_reads_new_results_and_legacy_responses(
    legacy: bool,
) -> None:
    client = AsyncStudioClient(api_key="test-key")
    client.get = AsyncMock(return_value=_task_response(legacy))

    _assert_task_result(await client.get_task("17"), legacy)

    client.get.assert_awaited_once_with(
        "/studio/tasks/17", response_log_filter=studio_result_log_body
    )


@pytest.mark.parametrize("outputs", [None, []], ids=["unavailable", "empty-execution"])
def test_get_task_distinguishes_missing_and_empty_outputs(outputs: object) -> None:
    client = StudioClient(api_key="test-key")
    data = {**_LEGACY_TASK, "outputs": outputs}
    client.get = Mock(return_value={"success": True, "data": data})
    assert client.get_task("17").outputs == outputs


@pytest.mark.parametrize("method", ["get_job", "stop"])
def test_sync_studio_existing_task_reads_filter_materials(method: str) -> None:
    client = StudioClient(api_key="test-key")
    client.get = Mock(return_value=_task_response(legacy=False))
    client.post = Mock(return_value=_STOP_RESPONSE)

    _assert_task_result(getattr(client, method)("17"), legacy=False)

    client.get.assert_called_once_with(
        "/studio/tasks/17", response_log_filter=studio_result_log_body
    )
    if method == "stop":
        client.post.assert_called_once_with("/studio/tasks/17/stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get_job", "stop"])
async def test_async_studio_existing_task_reads_filter_materials(method: str) -> None:
    client = AsyncStudioClient(api_key="test-key")
    client.get = AsyncMock(return_value=_task_response(legacy=False))
    client.post = AsyncMock(return_value=_STOP_RESPONSE)

    _assert_task_result(await getattr(client, method)("17"), legacy=False)

    client.get.assert_awaited_once_with(
        "/studio/tasks/17", response_log_filter=studio_result_log_body
    )
    if method == "stop":
        client.post.assert_awaited_once_with("/studio/tasks/17/stop")


def test_sync_get_node_queries_public_node_code_and_parses_detail() -> None:
    client = StudioClient(api_key="test-key")
    client.get = Mock(
        return_value={"success": True, "data": {"node_code": "007", "node": _NODE}}
    )

    result = client.get_node(17, node_code="007")

    assert isinstance(result, TrainingTaskNodeResponse)
    assert isinstance(result, ClientNodeResponse)
    assert result.node_code == "007"
    assert "node_id" not in result.node.model_dump()
    _assert_node_result(result.node)
    client.get.assert_called_once_with(
        "/studio/tasks/17/nodes",
        params={"node_code": "007"},
        response_log_filter=studio_result_log_body,
    )


@pytest.mark.parametrize("placeholder", ["", "-"])
def test_studio_task_and_node_queries_accept_placeholder_timestamps(placeholder: str) -> None:
    client = StudioClient(api_key="test-key")
    node = {**_NODE, "started_at": placeholder, "finished_at": placeholder}
    task = {
        **_TASK,
        "completed_at": placeholder,
        "finished_at": placeholder,
        "nodes": [{**_LEGACY_NODE, **node, "node_code": "007", "start_at": _NODE["started_at"]}],
    }
    client.get = Mock(
        side_effect=[
            {"success": True, "data": task},
            {"success": True, "data": {"node_code": "007", "node": node}},
        ]
    )

    result = client.get_task("17")
    detail = client.get_node("17", node_code="007")

    assert result.finished_at is None
    assert result.completed_at is None
    assert result.nodes is not None
    assert result.nodes[0].start_at.isoformat() == "2026-12-02T06:09:00+00:00"
    for node_result in (result.nodes[0], detail.node):
        assert node_result.started_at is None
        assert node_result.finished_at is None
        assert node_result.outputs is not None


@pytest.mark.parametrize(
    ("occurred_at", "expected_occurred_at"),
    [
        ("", None),
        ("-", None),
        ("2026-12-02T06:10:00Z", datetime(2026, 12, 2, 6, 10, tzinfo=timezone.utc)),
    ],
    ids=["empty", "dash", "iso"],
)
def test_sync_get_task_and_node_keep_legacy_error_objects_and_sizes(
    occurred_at: str, expected_occurred_at: Optional[datetime]
) -> None:
    client = StudioClient(api_key="test-key")
    legacy_node = {
        **_NODE,
        "input": [{**_NODE["input"][0], "size_bytes": 1}],
        "outputs": [{**_NODE["outputs"][0], "size_bytes": 70_000}],
        "error": {
            "code": "NODE_FAILED",
            "message": "Process failed",
            "exit_code": 1,
            "occurred_at": occurred_at,
        },
    }
    legacy_task = {
        **_TASK,
        "error": {
            "code": "WORKFLOW_FAILED",
            "message": "Execution failed",
            "occurred_at": occurred_at,
        },
        "nodes": [{**_LEGACY_NODE, **legacy_node, "node_code": "007"}],
    }
    client.get = Mock(
        side_effect=[
            {"success": True, "data": legacy_task},
            {"success": True, "data": {"node_code": "007", "node": legacy_node}},
        ]
    )

    task = client.get_task("17")
    assert isinstance(task.error, TrainingTaskResultError)
    assert task.error.code == "WORKFLOW_FAILED"
    assert task.error.occurred_at == expected_occurred_at
    assert task.nodes is not None
    for node in (task.nodes[0], client.get_node(17, "007").node):
        assert isinstance(node.error, TrainingTaskResultError)
        assert node.error.exit_code == 1
        assert node.error.occurred_at == expected_occurred_at
        assert node.input is not None and node.input[0].size_bytes == 1
        assert node.outputs is not None and node.outputs[0].size_bytes == 70_000


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True], ids=["results", "empty"])
async def test_async_get_node_preserves_slashes_and_result_values(empty: bool) -> None:
    client = AsyncStudioClient(api_key="test-key")
    node = {**_NODE, "input": None, "outputs": [], "error": None} if empty else _NODE
    client.get = AsyncMock(
        return_value={
            "success": True,
            "data": {"node_code": "Raw/Code #2", "node": node},
        }
    )

    result = await client.get_node("17", node_code="Raw/Code #2")

    assert isinstance(result, TrainingTaskNodeResponse)
    assert result.node_code == "Raw/Code #2"
    if empty:
        assert result.node.input is None
        assert result.node.outputs == []
        assert result.node.error is None
    else:
        _assert_node_result(result.node)
    client.get.assert_awaited_once_with(
        "/studio/tasks/17/nodes",
        params={"node_code": "Raw/Code #2"},
        response_log_filter=studio_result_log_body,
    )


_DEBUG_INPUT = "studio-input-value-for-test"
_DEBUG_OUTPUT = "studio-output-value-for-test"
_DEBUG_WORKFLOW_OUTPUT = "studio-workflow-output-for-test"


@pytest.fixture
def studio_debug_logs(
    caplog: pytest.LogCaptureFixture,
) -> Iterator[pytest.LogCaptureFixture]:
    logger = logging.getLogger("pyromind_sdk")
    # The SDK logger has propagate=False, so the root caplog handler is not enough.
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.DEBUG, logger=logger.name):
            yield caplog
    finally:
        logger.removeHandler(caplog.handler)


def _debug_response(node_detail: bool) -> dict:
    node = {
        **_NODE,
        "input": [
            {"name": "password", "value": _DEBUG_INPUT, "truncated": False}
        ],
        "outputs": [
            {"name": "report", "value": _DEBUG_OUTPUT, "truncated": False}
        ],
    }
    if node_detail:
        data = {"node_code": "007", "node": node}
    else:
        data = {
            **_TASK,
            "outputs": [
                {"name": "result", "value": _DEBUG_WORKFLOW_OUTPUT, "truncated": False}
            ],
            "nodes": [{**_LEGACY_NODE, **node, "node_code": "007"}],
        }
    return {"success": True, "data": data}


def _assert_safe_result_logs(
    node: TrainingTaskNodeResult,
    logs: pytest.LogCaptureFixture,
    path: str,
    *,
    debug_enabled: bool,
) -> None:
    assert node.input is not None and node.input[0].value == _DEBUG_INPUT
    assert node.outputs is not None and node.outputs[0].value == _DEBUG_OUTPUT
    debug_log = "\n".join(record.getMessage() for record in logs.records)
    assert _DEBUG_INPUT not in debug_log
    assert _DEBUG_OUTPUT not in debug_log
    assert _DEBUG_WORKFLOW_OUTPUT not in debug_log
    if not debug_enabled:
        assert "[RESPONSE]" not in debug_log
        return

    assert path in debug_log
    assert "200" in debug_log
    assert "'node_code': '007'" in debug_log
    assert "'status': 'Failed'" in debug_log
    assert "'input': '***'" in debug_log
    assert "'outputs': '***'" in debug_log


@pytest.mark.parametrize("method", ["get_task", "get_job", "get_node"])
@pytest.mark.parametrize("debug_enabled", [True, False], ids=["debug", "info"])
def test_sync_studio_debug_logs_hide_material_values(
    monkeypatch: pytest.MonkeyPatch,
    studio_debug_logs: pytest.LogCaptureFixture,
    method: str,
    debug_enabled: bool,
) -> None:
    client = StudioClient(api_key="test-key", base_url="https://studio.example/api/v1")
    monkeypatch.setattr(client, "_tokens", None)
    node_detail = method == "get_node"
    response = Mock(ok=True, status_code=200, headers={}, content=b"{}")
    response.json.return_value = _debug_response(node_detail)
    request = Mock(return_value=response)
    monkeypatch.setattr(client.session, "request", request)

    level = logging.DEBUG if debug_enabled else logging.INFO
    with studio_debug_logs.at_level(level, logger="pyromind_sdk"):
        if node_detail:
            node = client.get_node(17, "007").node
        else:
            task = getattr(client, method)("17")
            assert task.outputs and task.outputs[0].value == _DEBUG_WORKFLOW_OUTPUT
            assert task.nodes is not None
            node = task.nodes[0]

    assert response.json.call_count == (2 if debug_enabled else 1)

    path = "/studio/tasks/17/nodes" if node_detail else "/studio/tasks/17"
    request.assert_called_once()
    assert request.call_args.kwargs["url"] == f"https://studio.example/api/v1{path}"
    assert "response_log_filter" not in request.call_args.kwargs
    _assert_safe_result_logs(node, studio_debug_logs, path, debug_enabled=debug_enabled)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get_task", "get_job", "get_node"])
@pytest.mark.parametrize("debug_enabled", [True, False], ids=["debug", "info"])
async def test_async_studio_debug_logs_hide_material_values(
    monkeypatch: pytest.MonkeyPatch,
    studio_debug_logs: pytest.LogCaptureFixture,
    method: str,
    debug_enabled: bool,
) -> None:
    client = AsyncStudioClient(
        api_key="test-key", base_url="https://studio.example/api/v1"
    )
    monkeypatch.setattr(client, "_tokens", None)
    node_detail = method == "get_node"
    response = Mock(ok=True, status=200, headers={}, content=b"{}")
    response.json = AsyncMock(return_value=_debug_response(node_detail))
    context = MagicMock()
    context.__aenter__.return_value = response
    request = Mock(return_value=context)
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=Mock(request=request)))

    level = logging.DEBUG if debug_enabled else logging.INFO
    with studio_debug_logs.at_level(level, logger="pyromind_sdk"):
        if node_detail:
            node = (await client.get_node(17, "007")).node
        else:
            task = await getattr(client, method)("17")
            assert task.outputs and task.outputs[0].value == _DEBUG_WORKFLOW_OUTPUT
            assert task.nodes is not None
            node = task.nodes[0]

    assert response.json.await_count == (2 if debug_enabled else 1)

    path = "/studio/tasks/17/nodes" if node_detail else "/studio/tasks/17"
    request.assert_called_once()
    assert request.call_args.kwargs["url"] == f"https://studio.example/api/v1{path}"
    assert "response_log_filter" not in request.call_args.kwargs
    _assert_safe_result_logs(node, studio_debug_logs, path, debug_enabled=debug_enabled)


def test_sync_list_tasks_by_out_id_reads_typed_page() -> None:
    client = StudioClient(api_key="test-key")
    client.get = Mock(
        return_value={
            "success": True,
            "data": {
                "items": [
                    {
                        "task_id": "19",
                        "out_id": "agent#run",
                        "name": "First",
                        "status": "Running",
                    },
                    {
                        "task_id": "17",
                        "out_id": "agent#run",
                        "name": "Second",
                        "status": "Failed",
                    },
                ],
                "next_cursor": "17",
            },
        }
    )

    page = client.list_tasks_by_out_id("agent#run", limit=2)

    assert isinstance(page, TrainingTaskPage)
    assert [task.task_id for task in page.items] == ["19", "17"]
    assert [task.out_id for task in page.items] == ["agent#run", "agent#run"]
    assert page.items[0].name == "First"
    assert page.items[0].status == "Running"
    assert page.next_cursor == "17"
    client.get.assert_called_once_with(
        "/studio/tasks", params={"out_id": "agent#run", "limit": 2}
    )


@pytest.mark.asyncio
async def test_async_list_tasks_by_out_id_passes_next_cursor() -> None:
    client = AsyncStudioClient(api_key="test-key")
    client.get = AsyncMock(
        return_value={"success": True, "data": {"items": [], "next_cursor": None}}
    )

    page = await client.list_tasks_by_out_id("agent#run", limit=5, cursor="17")

    assert isinstance(page, TrainingTaskPage)
    assert page.items == []
    assert page.next_cursor is None
    client.get.assert_awaited_once_with(
        "/studio/tasks", params={"out_id": "agent#run", "limit": 5, "cursor": "17"}
    )


def test_sync_get_node_preserves_api_exception() -> None:
    client = StudioClient(api_key="test-key")
    client.get = Mock(side_effect=PyroMindAPIError("Node not found", status_code=404))

    with pytest.raises(PyroMindAPIError) as raised:
        client.get_node("17", "missing")

    assert raised.value.status_code == 404


def test_sync_result_preserves_nested_invalid_parameter_error() -> None:
    client = StudioClient(api_key="test-key")
    message = "limit must be between 1 and 100"
    body = {
        "detail": {
            "success": False,
            "error": {"code": "INVALID_PARAMETER", "message": message},
        }
    }
    response = Mock(status_code=400, headers={"x-trace-id": "sync-trace"})
    response.json.return_value = body

    with pytest.raises(PyroMindAPIError, match=f"INVALID_PARAMETER: {message}") as raised:
        client._handle_error_response(response, "GET /studio/tasks")

    assert raised.value.status_code == 400
    assert raised.value.response == body
    assert raised.value.trace_id == "sync-trace"


@pytest.mark.asyncio
async def test_async_result_preserves_nested_invalid_parameter_error() -> None:
    client = AsyncStudioClient(api_key="test-key")
    message = "cursor must be a positive decimal task ID"
    body = {
        "detail": {
            "success": False,
            "error": {"code": "INVALID_PARAMETER", "message": message},
        }
    }
    response = Mock(status=400, headers={"x-trace-id": "async-trace"})
    response.json = AsyncMock(return_value=body)

    with pytest.raises(PyroMindAsyncAPIError, match=f"INVALID_PARAMETER: {message}") as raised:
        await client._handle_error_response(response, "GET /studio/tasks")

    assert raised.value.status_code == 400
    assert raised.value.response == body
    assert raised.value.trace_id == "async-trace"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_data", "message"),
    [
        ({"detail": " Unknown cluster: demo "}, "Unknown cluster: demo"),
        (
            {
                "detail": "Fallback detail",
                "error": {"code": "INVALID_PARAMETER", "message": "Invalid cursor"},
            },
            "INVALID_PARAMETER: Invalid cursor",
        ),
    ],
    ids=["string-detail", "structured-error"],
)
async def test_async_result_formats_bad_request_detail(
    error_data: dict, message: str
) -> None:
    client = AsyncStudioClient(api_key="test-key")
    response = Mock(status=400, headers={"x-trace-id": "async-trace"})
    response.json = AsyncMock(return_value=error_data)

    with pytest.raises(PyroMindAsyncAPIError, match=message) as raised:
        await client._handle_error_response(response, "GET /studio/tasks")

    assert raised.value.status_code == 400
    assert raised.value.response == error_data
    assert raised.value.trace_id == "async-trace"


@pytest.mark.asyncio
async def test_async_get_node_preserves_api_exception() -> None:
    client = AsyncStudioClient(api_key="test-key")
    client.get = AsyncMock(
        side_effect=PyroMindAsyncAPIError("Node not found", status_code=404)
    )

    with pytest.raises(PyroMindAsyncAPIError) as raised:
        await client.get_node("17", "missing")

    assert raised.value.status_code == 404


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("get_task", ("17",)),
        ("get_node", ("17", "train")),
        ("list_tasks_by_out_id", ("agent#run",)),
    ],
)
def test_sync_result_maps_business_failure_to_sdk_error(
    method: str, args: tuple
) -> None:
    client = StudioClient(api_key="test-key")
    response = {
        "success": False,
        "error_code": "FORBIDDEN",
        "message": "Studio is not activated",
    }
    client.get = Mock(return_value=response)

    with pytest.raises(
        PyroMindAPIError, match="FORBIDDEN: Studio is not activated"
    ) as raised:
        getattr(client, method)(*args)

    assert raised.value.response == response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("get_task", ("17",)),
        ("get_node", ("17", "train")),
        ("list_tasks_by_out_id", ("agent#run",)),
    ],
)
async def test_async_result_maps_business_failure_to_sdk_error(
    method: str, args: tuple
) -> None:
    client = AsyncStudioClient(api_key="test-key")
    response = {
        "success": False,
        "error_code": "FORBIDDEN",
        "message": "Studio is not activated",
    }
    client.get = AsyncMock(return_value=response)

    with pytest.raises(
        PyroMindAsyncAPIError, match="FORBIDDEN: Studio is not activated"
    ) as raised:
        await getattr(client, method)(*args)

    assert raised.value.response == response
