"""SDK contract tests. No external services or credentials are needed."""
import asyncio
import logging
from unittest.mock import AsyncMock, Mock

import pytest

from pyromind_sdk import (
    AgentClient,
    AgentRunTimeout,
    AsyncAgentClient,
    PyroMindAPIClient,
    PyroMindAPIError,
    PyroMindAsyncAPIClient,
    PyroMindAsyncAPIError,
)

OPTS = {"api_key": "mock-sdk-key", "cluster": "mock", "base_url": "http://127.0.0.1:1/api/v1"}
BASE = dict(run_id="r1", conversation_id="c1", skill="diagnose-studio-run", skill_version="1.0.0")
QUEUED = dict(BASE, status="queued", poll_after_ms=250, seq=0)
RUNNING = dict(BASE, status="running", poll_after_ms=350, seq=1, stage="collecting")
DONE = dict(BASE, status="completed", seq=4,
            message=dict(message_id="m1", role="assistant", text="ok", evidence_ids=["e1"]))
FAILED = dict(BASE, status="failed", seq=2, failure_code="model_unavailable")
REPORT = {"transport": "http", "http_status": 400, "error_code": "unknown"}


def reply(run):
    return {"success": True, "metadata": {"request_id": "http1"}, "data": run}


@pytest.fixture
def agent():
    with PyroMindAPIClient(**OPTS) as client:
        assert isinstance(client.agent, AgentClient)
        client.agent.post = Mock(return_value=reply(QUEUED))
        client.agent.get = Mock(return_value=reply(DONE))
        yield client.agent


@pytest.mark.parametrize("method,args,body", [
    ("diagnose_studio", (42, "10"), dict(skill="diagnose-studio-run",
        target=dict(kind="studio_run", task_id="42", node_code="10"))),
    ("diagnose_studio", (42, "  10\t"), {"skill": "diagnose-studio-run",
        "target": {"kind": "studio_run", "task_id": "42", "node_code": "10"}}),
    ("diagnose_studio", ("43",), dict(skill="diagnose-studio-run", target=dict(kind="studio_run", task_id="43"))),
    ("diagnose_instance", ("Sandbox", "sb-demo1"), dict(skill="diagnose-instance",
        target=dict(kind="instance", instance_type="Sandbox", instance_code="sb-demo1"))),
    ("diagnose_chat", ("inf-demo1", "a1", REPORT), dict(skill="diagnose-inference-request",
        target=dict(kind="inference_attempt", instance_code="inf-demo1", attempt_id="a1"), report=REPORT)),
    ("follow_up", ("c1", "why?"), dict(conversation_id="c1", operation="follow_up", question="why?")),
    ("recheck", ("c1",), dict(conversation_id="c1", operation="recheck")),
])
def test_submit_returns_immediately(agent, method, args, body):
    assert getattr(agent, method)(*args, request_id="req1") == QUEUED
    agent.get.assert_not_called()
    sent = agent.post.call_args
    assert sent.args == ("/agent/runs",)
    assert sent.kwargs["json_data"] == dict(body, client_request_id="req1")
    assert sent.kwargs["retry"] is False
    assert "ok" not in str(sent.kwargs["response_log_filter"](reply(DONE)))


@pytest.mark.parametrize("method,args", [
    ("diagnose_studio", (0,)), ("diagnose_studio", ("42", "   ")),
    ("diagnose_studio", ("42", " " + "x" * 257)),
    ("diagnose_instance", ("Other", "abc")), ("diagnose_instance", ("Sandbox", "../abc")),
    ("follow_up", ("c1", "")), ("follow_up", ("c1", "a" * 501)),
    ("get_run", ("../other",)), ("list_messages", ("a/b",)),
    ("subscribe_recheck", ("../other",)), ("cancel_recheck", ("a/b",)),
    ("diagnose_chat", ("i", "a", dict(REPORT, http_status=900))),
    ("diagnose_chat", ("i", "a", dict(REPORT, input_tokens=True))),
    ("diagnose_chat", ("i", "a", dict(REPORT, messages=["private-body"]))),
    ("diagnose_chat", ("i", "a", dict(REPORT, api_key="private-body"))),
])
def test_invalid_or_sensitive_inputs_do_not_leave_client(agent, method, args):
    with pytest.raises(ValueError) as exc:
        getattr(agent, method)(*args)
    assert "private-body" not in str(exc.value)
    agent.post.assert_not_called()
    agent.get.assert_not_called()


def test_wait_uses_server_interval_and_reuses_run(agent, monkeypatch):
    delay = Mock()
    monkeypatch.setattr("pyromind_sdk.client.agent.time.sleep", delay)
    agent.get.side_effect = [reply(RUNNING), reply(DONE)]
    assert agent.wait_run(QUEUED) == DONE
    assert [call.args for call in delay.call_args_list] == [(0.25,), (0.35,)]
    assert [call.args[0] for call in agent.get.call_args_list] == ["/agent/runs/r1"] * 2
    assert agent.wait_run(DONE) == DONE
    assert agent.wait_run(FAILED) == FAILED
    agent.post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("run", [
    {}, {"status": "running"}, {"status": "running", "poll_after_ms": 250},
    dict(QUEUED, poll_after_ms=0), dict(QUEUED, status="unknown"),
    dict(DONE, message=None), dict(DONE, conversation_id="bad/id"),
    dict(FAILED, failure_code=None),
])
async def test_wait_validates_restored_snapshot_before_polling(agent, run):
    with pytest.raises(PyroMindAPIError):
        agent.wait_run(run, timeout=0.001)
    agent.get.assert_not_called()
    async with AsyncAgentClient(**OPTS) as api:
        api.get = AsyncMock()
        with pytest.raises(PyroMindAsyncAPIError):
            await api.wait_run(run, timeout=0.001)
        api.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_business_failure_preserves_reason_without_logging_payload(agent, caplog):
    error = {"code": "STUDIO_ACCESS_DENIED", "message": "拒绝访问 Bearer mock-private-key"}
    body = {"success": False, "error": error, "data": {"text": "private-answer"}}
    agent.post.return_value = body
    with pytest.raises(PyroMindAPIError) as sync_error:
        agent.diagnose_studio("42", request_id="request1")
    assert sync_error.value.client_request_id == "request1"
    assert sync_error.value.response == body
    async with AsyncAgentClient(**OPTS) as api:
        nested = {"success": False, "detail": {"error": error}}
        api.post = AsyncMock(return_value=nested)
        with pytest.raises(PyroMindAsyncAPIError) as async_error:
            await api.subscribe_recheck("c1")
        assert async_error.value.response == nested
    for exc in (sync_error.value, async_error.value):
        assert exc.error_code == "STUDIO_ACCESS_DENIED"
        assert "拒绝访问" in str(exc)
        assert "mock-private-key" not in str(exc) + caplog.text
        assert "private-answer" not in str(exc) + caplog.text


def test_resumable_timeout_and_history(agent):
    with pytest.raises(AgentRunTimeout) as exc:
        agent.wait_run(QUEUED, timeout=0.001)
    assert exc.value.run == QUEUED
    assert agent.wait_run(exc.value.run_id) == DONE
    agent.get.return_value = {"conversation_id": "c1", "messages": [DONE["message"]]}
    assert agent.list_messages("c1")["messages"][0]["text"] == "ok"
    with pytest.raises(PyroMindAPIError):
        agent.list_messages("c2")
    agent.post.assert_not_called()


def test_ambiguous_submission_preserves_id_for_retry(agent):
    agent.post.side_effect = [PyroMindAPIError("timeout"), reply(DONE)]
    with pytest.raises(PyroMindAPIError) as exc:
        agent.diagnose_studio(42, "10")
    key = exc.value.client_request_id
    assert key and key == agent.post.call_args.kwargs["json_data"]["client_request_id"]
    assert agent.diagnose_studio(42, "10", request_id=key) == DONE
    assert agent.post.call_args_list[0] == agent.post.call_args_list[1]


@pytest.mark.parametrize("data", [
    {"success": False}, reply(dict(DONE, run_id="r2")), reply(dict(DONE, message=None)),
    reply(dict(QUEUED, poll_after_ms=0)), reply(dict(FAILED, failure_code=None)),
])
def test_bad_snapshot(agent, data):
    agent.get.return_value = data
    with pytest.raises(PyroMindAPIError):
        agent.get_run("r1")


def test_agent_no_plaintext_in_debug_logs(monkeypatch, caplog):
    import requests
    import json
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(reply(dict(DONE, message=dict(DONE["message"], text="private-answer")))).encode()
    with AgentClient(**OPTS) as client:
        caplog.set_level(logging.DEBUG, logger="pyromind_sdk")
        monkeypatch.setattr(client.session, "request", Mock(return_value=response))
        assert client.follow_up("c1", "private-question")["message"]["text"] == "private-answer"
        assert "private-question" not in caplog.text
        assert "private-answer" not in caplog.text


@pytest.mark.asyncio
async def test_async_uses_the_same_wire_format_and_closes(monkeypatch):
    async with PyroMindAsyncAPIClient(**OPTS) as client:
        api = client.agent
        assert isinstance(api, AsyncAgentClient)
        api.post = AsyncMock(return_value=reply(QUEUED))
        api.get = AsyncMock(return_value=reply(DONE))
        delay = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", delay)
        await api.diagnose_studio("42", " 10 ")
        await api.diagnose_instance("Inference", "inf-start1")
        await api.diagnose_chat("inf-demo1", "a1", REPORT)
        await api.follow_up("c1", "why?")
        run = await api.recheck("c1")
        bodies = [call.kwargs["json_data"] for call in api.post.await_args_list]
        assert bodies[0]["target"]["node_code"] == "10"
        assert len({body["client_request_id"] for body in bodies}) == 5
        assert bodies[2]["report"] == REPORT and bodies[3]["operation"] == "follow_up"
        assert await api.wait_run(run) == DONE
        delay.assert_awaited_once_with(0.25)
        api.get.return_value = {"conversation_id": "c1", "messages": []}
        assert await api.list_messages("c1") == api.get.return_value
        api.get.return_value = reply(dict(DONE, run_id="r2"))
        with pytest.raises(PyroMindAsyncAPIError):
            await api.get_run("r1")
    assert api.closed


def test_studio_reminder(agent):
    item = {"id": "reminder", "active": True}
    agent.post.return_value = reply(item)
    assert agent.subscribe_recheck("c1") == item
    assert agent.post.call_args.args[0] == "/agent/conversations/c1/reminder"
    assert agent.post.call_args.kwargs["retry"] is False
    agent.get.return_value = reply([item])
    assert agent.list_reminders() == [item]
    assert agent.get.call_args.args[0] == "/agent/reminders"
    agent.post.return_value = reply({"active": False})
    assert not agent.cancel_recheck("reminder")["active"]
    assert agent.post.call_args.args[0] == "/agent/reminders/reminder/cancel"
    assert agent.post.call_args.kwargs["retry"] is False


@pytest.mark.parametrize("response", [None, {}, {"success": False, "data": {}}, reply(None)])
def test_invalid_reminder_response_raises_sdk_error(agent, response):
    agent.post.return_value = response
    with pytest.raises(PyroMindAPIError):
        agent.subscribe_recheck("c1")
    with pytest.raises(PyroMindAPIError):
        agent.cancel_recheck("r1")


@pytest.mark.asyncio
async def test_async_studio_reminder():
    async with PyroMindAsyncAPIClient(**OPTS) as sdk:
        api = sdk.agent
        api.post = AsyncMock(return_value=reply({"id": "r"}))
        api.get = AsyncMock(return_value=reply([]))
        assert (await api.subscribe_recheck("c"))["id"] == "r"
        assert api.post.await_args.args[0] == "/agent/conversations/c/reminder"
        assert await api.list_reminders() == []
        await api.cancel_recheck("r")
        assert api.post.await_args.args[0] == "/agent/reminders/r/cancel"
        api.get.return_value = reply([None])
        with pytest.raises(PyroMindAsyncAPIError):
            await api.list_reminders()


def test_chat_parameter_details_are_restricted(agent):
    report = dict(transport="json", error_code="invalid_request",
                  parameter="temperature", violation="out_of_range")
    agent.diagnose_chat("inf", "a", report)
    assert agent.post.call_args.kwargs["json_data"]["report"] == report
    for change in [dict(parameter="private-body"), dict(violation=None),
                   dict(transport="network"), dict(error_code="unknown")]:
        with pytest.raises(ValueError) as exc:
            agent.diagnose_chat("inf", "b", dict(report, **change))
        assert "private-body" not in str(exc.value)
    assert agent.post.call_count == 1
