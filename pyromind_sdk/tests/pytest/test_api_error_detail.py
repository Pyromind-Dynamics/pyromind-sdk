"""Business errors are HTTP 400 with the semantic code in ``detail.error``."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
import requests

from pyromind_sdk import PyroMindAPIError, PyroMindAsyncAPIError
from pyromind_sdk.client.async_base import PyroMindAsyncClient
from pyromind_sdk.client.base import PyroMindClient, payload_error_detail
from pyromind_sdk.client.evaluation import AsyncEvaluationClient

NESTED_ERROR = {
    "detail": {
        "success": False,
        "error": {"code": "409", "message": "Job has active runs"},
        "metadata": {},
    }
}


def _sync_response(payload):
    response = requests.Response()
    response.status_code = 400
    response._content = json.dumps(payload).encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response


class _AsyncResponse:
    status = 400
    headers = {"Content-Type": "application/json"}

    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)


def test_payload_error_detail_reads_top_level_error():
    assert payload_error_detail(
        {"error": {"code": 409, "message": " busy "}}
    ) == ("409", "busy")


def test_payload_error_detail_reads_nested_detail_error():
    assert payload_error_detail(NESTED_ERROR) == ("409", "Job has active runs")


def test_payload_error_detail_ignores_bodies_without_error_object():
    assert payload_error_detail({"detail": "plain text"}) == ("", "")
    assert payload_error_detail("boom") == ("", "")


def test_sync_400_keeps_server_message_and_error_code():
    client = PyroMindClient(api_key="test-key")
    with pytest.raises(PyroMindAPIError) as exc_info:
        client._handle_error_response(
            _sync_response(NESTED_ERROR), "POST /evaluations/jobs/1/runs"
        )

    error = exc_info.value
    assert error.status_code == 400
    assert error.error_code == "409"
    assert "409: Job has active runs" in error.message


def test_async_400_keeps_server_message_and_error_code():
    client = PyroMindAsyncClient(api_key="test-key", base_url="http://example.test")
    with pytest.raises(PyroMindAsyncAPIError) as exc_info:
        asyncio.run(
            client._handle_error_response(
                _AsyncResponse(NESTED_ERROR), "POST /evaluations/jobs/1/runs"
            )
        )

    error = exc_info.value
    assert error.status_code == 400
    assert error.error_code == "409"
    assert "409: Job has active runs" in error.message


def test_evaluation_create_calls_never_retry():
    client = AsyncEvaluationClient(api_key="test-key", base_url="http://example.test")
    client.post = AsyncMock(return_value={"data": {"id": 1}})

    asyncio.run(client.create_job({"name": "job"}))
    assert client.post.await_args.kwargs["retry"] is False

    client.post.reset_mock()
    asyncio.run(client.create_run(1))
    assert client.post.await_args.kwargs["retry"] is False
