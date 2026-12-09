"""Evaluation client: every public call, including the workflow routes."""

import asyncio
from contextlib import asynccontextmanager

import aiohttp
import pytest
import requests

from pyromind_sdk.client import evaluation as evaluation_module
from pyromind_sdk.client.async_base import PyroMindAsyncAPIError
from pyromind_sdk.client.base import PyroMindAPIError
from pyromind_sdk.client.evaluation import (
    AsyncEvaluationClient,
    EvaluationAsset,
    EvaluationClient,
    EvaluationRunTimeout,
)


def _ok(data):
    return {"success": True, "data": data}


def _client(async_mode, payloads):
    queue = list(payloads) if isinstance(payloads, list) else [payloads]
    calls = []
    cls = AsyncEvaluationClient if async_mode else EvaluationClient
    client = cls.__new__(cls)

    def take():
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    def bind(method):
        def invoke(endpoint, params=None, json_data=None, **kwargs):
            record = {
                "method": method,
                "endpoint": endpoint,
                "params": params,
                "json": json_data,
            }
            if "retry" in kwargs:
                record["retry"] = kwargs["retry"]
            calls.append(record)
            return take()

        if not async_mode:
            return invoke

        async def async_invoke(*args, **kwargs):
            return invoke(*args, **kwargs)

        return async_invoke

    client.get = bind("GET")
    client.post = bind("POST")
    client.put = bind("PUT")
    client.delete = bind("DELETE")
    return client, calls


def _call(value):
    if asyncio.iscoroutine(value):
        return asyncio.run(value)
    return value


def _api_error(async_mode):
    return PyroMindAsyncAPIError if async_mode else PyroMindAPIError


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 0.0}

    def monotonic():
        return state["now"]

    def sleep(seconds):
        state["now"] += seconds

    async def async_sleep(seconds):
        state["now"] += seconds

    monkeypatch.setattr(evaluation_module.time, "monotonic", monotonic)
    monkeypatch.setattr(evaluation_module.time, "sleep", sleep)
    monkeypatch.setattr(evaluation_module.asyncio, "sleep", async_sleep)
    return state


class _AssetResponse:
    def __init__(self, *, ok=True, content=b"", headers=None):
        self.ok = ok
        self.content = content
        self.headers = headers or {}

    async def read(self):
        return self.content


def _install_asset(client, async_mode, response):
    seen = {}

    def record(method, url, kwargs):
        seen["method"] = method
        seen["url"] = url
        seen["params"] = kwargs.get("params")
        seen["headers"] = kwargs.get("headers")

    if async_mode:
        @asynccontextmanager
        async def raw(session, method, url, **kwargs):
            record(method, url, kwargs)
            if isinstance(response, Exception):
                raise response
            yield response

        async def session():
            return object()

        client._get_session = session
        client._raw_request = raw
    else:
        def raw(method, url, **kwargs):
            record(method, url, kwargs)
            if isinstance(response, Exception):
                raise response
            return response

        client._raw_request = raw
    client.base_url = "https://portal.example/api/v1"
    return seen


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_clients_keep_the_portal_base(async_mode):
    cls = AsyncEvaluationClient if async_mode else EvaluationClient
    assert cls.KEEP_PORTAL_BASE is True


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_list_scripts_reads_the_catalog(async_mode):
    client, calls = _client(async_mode, _ok({"items": [{"id": "local_chat"}], "display_types": ["multi_turn"]}))

    data = _call(client.list_scripts())

    assert calls == [{
        "method": "GET",
        "endpoint": "/evaluations/scripts",
        "params": None,
        "json": None,
    }]
    assert data["items"][0]["id"] == "local_chat"


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_list_workflows_uses_the_workflow_route(async_mode):
    client, calls = _client(async_mode, _ok({"items": [{"name": "score.json"}]}))

    data = _call(client.list_workflows())

    assert calls == [{
        "method": "GET",
        "endpoint": "/workflow/workflows",
        "params": None,
        "json": None,
    }]
    assert data["items"][0]["name"] == "score.json"
    assert all("/evaluations/workflows" not in call["endpoint"] for call in calls)


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_list_workflow_nodes_sends_the_trimmed_name(async_mode):
    client, calls = _client(async_mode, _ok({"items": [{"value": "n1", "label": "Chat"}]}))

    data = _call(client.list_workflow_nodes("  score.json  "))

    assert calls == [{
        "method": "GET",
        "endpoint": "/workflow/workflow_nodes",
        "params": {"workflow_name": "score.json"},
        "json": None,
    }]
    assert data["items"] == [{"value": "n1", "label": "Chat"}]


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("name", ["", "   ", None])
def test_list_workflow_nodes_rejects_a_blank_name(async_mode, name):
    client, calls = _client(async_mode, _ok({}))

    with pytest.raises(ValueError, match="workflow_name"):
        _call(client.list_workflow_nodes(name))

    assert calls == []


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_list_jobs_filters_by_out_id_and_omits_empty_filters(async_mode):
    client, calls = _client(async_mode, _ok({"items": [], "total": 0, "page_number": 1, "page_size": 20}))

    _call(client.list_jobs())
    _call(client.list_jobs(out_id="out-1", search_key="chat", page_number=2, page_size=100))

    assert calls[0]["endpoint"] == "/evaluations/jobs"
    assert calls[0]["params"] == {"page_number": 1, "page_size": 20}
    assert calls[1]["params"] == {
        "out_id": "out-1",
        "search_key": "chat",
        "page_number": 2,
        "page_size": 100,
    }
    assert "project_id" not in calls[0]["params"]
    assert "project_id" not in calls[1]["params"]


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("page_size", [0, 101, True])
def test_list_jobs_rejects_an_invalid_page_size(async_mode, page_size):
    client, calls = _client(async_mode, _ok({}))

    with pytest.raises((TypeError, ValueError)):
        _call(client.list_jobs(page_size=page_size))

    assert calls == []


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_create_job_forwards_the_caller_payload(async_mode):
    payload = {
        "name": "chat",
        "display_type": "custom_html",
        "script_source": "custom",
        "script_content": "print(1)\n",
        "script_name": "",
        "html_template": "<div></div>",
        "html_template_name": None,
        "output_path_mode": "specified",
        "atif_output_path": "datasets",
        "extra_params": {"output_path_mode": "auto", "model": "demo"},
    }
    client, calls = _client(async_mode, _ok({"id": 12, "name": "chat"}))

    job = _call(client.create_job(payload))

    assert job["id"] == 12
    assert calls[0]["method"] == "POST"
    assert calls[0]["endpoint"] == "/evaluations/jobs"
    assert calls[0]["json"] == payload
    assert "output_path" not in calls[0]["json"]
    assert "write_mode" not in calls[0]["json"]
    if async_mode:
        assert calls[0]["retry"] is False
    else:
        assert "retry" not in calls[0]


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_create_job_uses_model_dump_and_rejects_a_non_dict(async_mode):
    class Body:
        def model_dump(self, exclude_unset=False):
            assert exclude_unset is True
            return {"name": "only-set", "script_name": None}

    client, calls = _client(async_mode, _ok({"id": 1}))
    _call(client.create_job(Body()))
    assert calls[0]["json"] == {"name": "only-set", "script_name": None}

    class BadBody:
        def model_dump(self, exclude_unset=False):
            return ["not", "a", "dict"]

    with pytest.raises(TypeError, match="dict"):
        _call(client.create_job(BadBody()))
    with pytest.raises(TypeError, match="dict"):
        _call(client.create_job("name"))
    assert len(calls) == 1


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_job_routes_accept_a_numeric_string_id(async_mode):
    client, calls = _client(async_mode, [
        _ok({"id": 8, "script_content": "print(1)"}),
        _ok({"id": 8, "name": "renamed"}),
        _ok({"deleted": True}),
        _ok({"deleted": True}),
    ])

    assert _call(client.get_job(" 8 "))["script_content"] == "print(1)"
    assert _call(client.update_job("8", {"name": "renamed"}))["name"] == "renamed"
    assert _call(client.delete_job(8)) == {"deleted": True}
    assert _call(client.delete_job(8, force=True)) == {"deleted": True}

    assert [call["endpoint"] for call in calls] == ["/evaluations/jobs/8"] * 4
    assert [call["method"] for call in calls] == ["GET", "PUT", "DELETE", "DELETE"]
    assert calls[1]["json"] == {"name": "renamed"}
    assert calls[2]["params"] is None
    assert calls[3]["params"] == {"force": "true"}


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("job_id", [0, -3, "abc", True, "8.2"])
def test_job_routes_reject_an_invalid_id_before_calling(async_mode, job_id):
    client, calls = _client(async_mode, _ok({}))

    with pytest.raises((TypeError, ValueError)):
        _call(client.get_job(job_id))

    assert calls == []


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_run_routes_use_the_job_and_run_ids(async_mode):
    client, calls = _client(async_mode, [
        _ok({"id": 7, "live": True}),
        _ok({"items": [{"id": 7}], "total": 1}),
        _ok({"id": 7, "live": False, "task_status": "Succeeded"}),
        _ok({"id": 7, "task_status": "Terminated"}),
        _ok({"deleted": True}),
    ])

    assert _call(client.create_run("7"))["id"] == 7
    assert _call(client.list_runs(7, page_number=1, page_size=200))["total"] == 1
    assert _call(client.get_run(7))["task_status"] == "Succeeded"
    assert _call(client.stop_run(7))["task_status"] == "Terminated"
    assert _call(client.delete_run(7, force=True)) == {"deleted": True}

    assert calls[0] == {
        "method": "POST",
        "endpoint": "/evaluations/jobs/7/runs",
        "params": None,
        "json": None,
        **({"retry": False} if async_mode else {}),
    }
    assert calls[1]["endpoint"] == "/evaluations/jobs/7/runs"
    assert calls[1]["params"] == {"page_number": 1, "page_size": 200}
    assert calls[2]["endpoint"] == "/evaluations/runs/7"
    assert calls[3]["endpoint"] == "/evaluations/runs/7/stop"
    assert calls[4]["endpoint"] == "/evaluations/runs/7"
    assert calls[4]["params"] == {"force": "true"}


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_list_runs_rejects_a_page_size_above_200(async_mode):
    client, calls = _client(async_mode, _ok({}))

    with pytest.raises(ValueError, match="page_size"):
        _call(client.list_runs(7, page_size=201))

    assert calls == []


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("data", [None, ["not-a-run"]])
def test_get_run_rejects_a_response_without_a_record(async_mode, data):
    client, _ = _client(async_mode, _ok(data))

    with pytest.raises(_api_error(async_mode), match="no run record"):
        _call(client.get_run(7))


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_wait_run_returns_when_live_becomes_false(async_mode, clock):
    client, calls = _client(async_mode, [
        _ok({"id": 3, "live": True, "task_status": "Running"}),
        _ok({"id": 3, "live": False, "task_status": "Succeeded"}),
    ])

    done = _call(client.wait_run(3, timeout=30, interval=5))

    assert done["task_status"] == "Succeeded"
    assert [call["endpoint"] for call in calls] == ["/evaluations/runs/3", "/evaluations/runs/3"]
    assert clock["now"] == 5


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_wait_run_treats_a_terminal_status_as_finished(async_mode, clock):
    client, calls = _client(async_mode, _ok({"id": 3, "task_status": "Failed", "error_message": "boom"}))

    done = _call(client.wait_run(3, timeout=30, interval=5))

    assert done["error_message"] == "boom"
    assert len(calls) == 1
    assert clock["now"] == 0


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_wait_run_times_out_while_the_run_is_still_active(async_mode, clock):
    client, calls = _client(async_mode, _ok({"id": 3, "live": True, "task_status": "Running"}))

    with pytest.raises(EvaluationRunTimeout, match="still Running after 10 seconds") as exc_info:
        _call(client.wait_run(3, timeout=10, interval=5))

    assert exc_info.value.run_id == 3
    assert exc_info.value.run["live"] is True
    assert len(calls) == 3
    assert clock["now"] == 10


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(("timeout", "interval"), [(0, 5), (10, 0), (-1, 1)])
def test_wait_run_rejects_a_non_positive_budget(async_mode, timeout, interval):
    client, calls = _client(async_mode, _ok({}))

    with pytest.raises(ValueError, match="greater than 0"):
        _call(client.wait_run(3, timeout=timeout, interval=interval))

    assert calls == []


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_read_atif_unwraps_the_first_document(async_mode):
    payload = {"run": {"id": 7}, "atif": {"steps": [1]}, "atif_count": 2}
    client, calls = _client(async_mode, _ok(payload))

    data = _call(client.read_atif("7"))

    assert calls[0]["endpoint"] == "/evaluations/runs/7/atif"
    assert data["atif"] == {"steps": [1]}
    assert data["atif_count"] == 2


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_read_atif_rejects_a_response_without_a_document(async_mode):
    client, _ = _client(async_mode, _ok(None))

    with pytest.raises(_api_error(async_mode), match="no ATIF payload"):
        _call(client.read_atif(7))


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_read_asset_requests_bytes_and_decodes_the_filename(async_mode):
    client, _ = _client(async_mode, _ok({}))
    response = _AssetResponse(
        content=b"png-bytes",
        headers={
            "Content-Type": "image/png; charset=binary",
            "Content-Disposition": "inline; filename*=UTF-8''asset%2001.png",
        },
    )
    seen = _install_asset(client, async_mode, response)

    asset = _call(client.read_asset(4, "file:///workspace/evaluations/a.png"))

    assert seen["method"] == "GET"
    assert seen["url"] == "https://portal.example/api/v1/evaluations/runs/4/asset"
    assert seen["params"] == {"path": "/workspace/evaluations/a.png"}
    assert seen["headers"]["Accept"] == "*/*"
    assert asset == EvaluationAsset(
        content=b"png-bytes",
        media_type="image/png",
        filename="asset 01.png",
    )


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_read_asset_keeps_a_relative_path_and_falls_back_to_its_basename(async_mode):
    client, _ = _client(async_mode, _ok({}))
    response = _AssetResponse(content=b"plot", headers={})
    seen = _install_asset(client, async_mode, response)

    asset = _call(client.read_asset(4, "assets/plot.png"))

    assert seen["params"] == {"path": "assets/plot.png"}
    assert asset.media_type == "application/octet-stream"
    assert asset.filename == "plot.png"


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_read_asset_rejects_an_unsafe_path_before_requesting(async_mode):
    client, _ = _client(async_mode, _ok({}))
    seen = _install_asset(client, async_mode, _AssetResponse())

    with pytest.raises(ValueError):
        _call(client.read_asset(4, "/etc/passwd"))

    assert seen == {}


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_read_asset_reports_an_http_error(async_mode):
    client, _ = _client(async_mode, _ok({}))
    _install_asset(client, async_mode, _AssetResponse(ok=False))
    seen = {}
    error = _api_error(async_mode)

    if async_mode:
        async def handle(response, context):
            seen["context"] = context
            raise error(message="asset failed", status_code=400)
    else:
        def handle(response, context):
            seen["context"] = context
            raise error(message="asset failed", status_code=400)

    client._handle_error_response = handle

    with pytest.raises(error, match="asset failed"):
        _call(client.read_asset(4, "assets/a.png"))

    assert seen["context"] == "GET https://portal.example/api/v1/evaluations/runs/4/asset"


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_read_asset_wraps_a_transport_error(async_mode):
    client, _ = _client(async_mode, _ok({}))
    transport = aiohttp.ClientError("offline") if async_mode else requests.exceptions.ConnectionError("offline")
    _install_asset(client, async_mode, transport)

    with pytest.raises(_api_error(async_mode), match="request failed"):
        _call(client.read_asset(4, "assets/a.png"))
