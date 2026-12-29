"""Read-only Agent diagnostics via the platform API.

Submit once, poll the returned run, then follow up or recheck in its conversation.
An explicit request_id allows recovery when a submission response was lost.
"""
from __future__ import annotations

import asyncio
import math
import re
import time
from typing import Any, Dict, List, Literal, Optional, Union
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .async_base import PyroMindAsyncAPIError, PyroMindAsyncClient
from .base import PyroMindAPIError, PyroMindClient, payload_error_detail

JsonDict = Dict[str, Any]


class AgentRunTimeout(TimeoutError):
    """A local wait ended. The platform may still finish this run."""

    def __init__(self, run: JsonDict):
        self.run = run
        self.run_id = run["run_id"]
        super().__init__(f"等待超时，稍后可凭诊断编号 {self.run_id} 继续查询")


class AgentClient(PyroMindClient):
    """同步调用。提交只等平台受理，是否等待分析完成由调用方决定。"""

    LOG_REQUEST_BODY = False

    def diagnose_studio(
        self, task_id: Union[str, int], node_code: Optional[str] = None, *, request_id: Optional[str] = None
    ) -> JsonDict:
        """传任务编号查进度，另传节点编码查失败。"""
        return self._submit(_studio(task_id, node_code), request_id)

    def diagnose_instance(
        self, instance_type: str, instance_code: str, *, request_id: Optional[str] = None
    ) -> JsonDict:
        """解释 JupyterLab、Sandbox 或 Inference 实例为何没有启动。"""
        return self._submit(_instance(instance_type, instance_code), request_id)

    def diagnose_chat(
        self, instance_code: str, attempt_id: str, report: JsonDict, *, request_id: Optional[str] = None
    ) -> JsonDict:
        """只解释一次已失败的推理请求，不会重新发送消息。"""
        return self._submit(_chat(instance_code, attempt_id, report), request_id)

    def follow_up(self, conversation_id: str, question: str, *, request_id: Optional[str] = None) -> JsonDict:
        """追问已有诊断，沿用本轮仍有权使用的资料。"""
        return self._submit(_turn(conversation_id, "follow_up", question), request_id)

    def recheck(self, conversation_id: str, question: Optional[str] = None, *, request_id: Optional[str] = None) -> JsonDict:
        """复查同一个目标，重新获取资料，不会重启实例或重跑任务。"""
        return self._submit(_turn(conversation_id, "recheck", question), request_id)

    def subscribe_recheck(self, conversation_id: str) -> JsonDict:
        """订阅 Studio 复查，后台不会发起重跑或调用模型。"""
        response = self.post(
            f"/agent/conversations/{_id(conversation_id)}/reminder",
            json_data={}, retry=False, response_log_filter=_hide_answer,
        )
        return _read_data(response, PyroMindAPIError)

    def list_reminders(self) -> List[JsonDict]:
        """读取已订阅的进度、恢复状态和评测复测结果。"""
        response = self.get("/agent/reminders", response_log_filter=_hide_answer)
        return _read_data(response, PyroMindAPIError, many=True)

    def cancel_recheck(self, reminder_id: str) -> JsonDict:
        """停止后台复查，保留任务和对话。"""
        response = self.post(
            f"/agent/reminders/{_id(reminder_id)}/cancel",
            json_data={}, retry=False, response_log_filter=_hide_answer,
        )
        return _read_data(response, PyroMindAPIError)

    def list_messages(self, conversation_id: str) -> JsonDict:
        response = self.get(
            f"/agent/conversations/{_id(conversation_id)}/messages", response_log_filter=_hide_answer
        )
        return _history(response, conversation_id, PyroMindAPIError)

    def _submit(self, body: JsonDict, request_id: Optional[str]) -> JsonDict:
        body["client_request_id"] = _request_id(request_id)
        try:
            response = self.post(
                "/agent/runs", json_data=body, retry=False, response_log_filter=_hide_answer
            )
            return _read_run(response, PyroMindAPIError)
        except PyroMindAPIError as error:
            error.client_request_id = body["client_request_id"]
            raise

    def get_run(self, run_id: str) -> JsonDict:
        """只查询一次已提交的诊断，不会触发新分析。"""
        response = self.get(f"/agent/runs/{_id(run_id)}", response_log_filter=_hide_answer)
        return _read_run(response, PyroMindAPIError, expected_id=run_id)

    def wait_run(self, run: Union[str, JsonDict], timeout: float = 90) -> JsonDict:
        """按平台给出的间隔查询。超时后可保留原编号继续查。"""
        deadline = _deadline(timeout)
        if isinstance(run, str):
            run = self.get_run(run)
        else:
            _validate_run(run, PyroMindAPIError)
        while run["status"] in ("queued", "running"):
            time.sleep(_delay(run, deadline))
            _check_time(run, deadline)
            run = self.get_run(run["run_id"])
        return run


class AsyncAgentClient(PyroMindAsyncClient):
    """异步调用。使用 await，等待期间不阻塞其他工作。"""

    LOG_REQUEST_BODY = False

    async def diagnose_studio(
        self, task_id: Union[str, int], node_code: Optional[str] = None, *, request_id: Optional[str] = None
    ) -> JsonDict:
        return await self._submit(_studio(task_id, node_code), request_id)

    async def diagnose_instance(
        self, instance_type: str, instance_code: str, *, request_id: Optional[str] = None
    ) -> JsonDict:
        return await self._submit(_instance(instance_type, instance_code), request_id)

    async def diagnose_chat(
        self, instance_code: str, attempt_id: str, report: JsonDict, *, request_id: Optional[str] = None
    ) -> JsonDict:
        return await self._submit(_chat(instance_code, attempt_id, report), request_id)

    async def follow_up(self, conversation_id: str, question: str, *, request_id: Optional[str] = None) -> JsonDict:
        """追问已有诊断，沿用本轮仍有权使用的资料。"""
        return await self._submit(_turn(conversation_id, "follow_up", question), request_id)

    async def recheck(self, conversation_id: str, question: Optional[str] = None, *, request_id: Optional[str] = None) -> JsonDict:
        """复查同一个目标，重新获取资料，不会重启实例或重跑任务。"""
        return await self._submit(_turn(conversation_id, "recheck", question), request_id)

    async def subscribe_recheck(self, conversation_id: str) -> JsonDict:
        """订阅 Studio 复查，后台不会发起重跑或调用模型。"""
        response = await self.post(
            f"/agent/conversations/{_id(conversation_id)}/reminder",
            json_data={}, retry=False, response_log_filter=_hide_answer,
        )
        return _read_data(response, PyroMindAsyncAPIError)

    async def list_reminders(self) -> List[JsonDict]:
        """读取已订阅的进度、恢复状态和评测复测结果。"""
        response = await self.get("/agent/reminders", response_log_filter=_hide_answer)
        return _read_data(response, PyroMindAsyncAPIError, many=True)

    async def cancel_recheck(self, reminder_id: str) -> JsonDict:
        """停止后台复查，保留任务和对话。"""
        response = await self.post(
            f"/agent/reminders/{_id(reminder_id)}/cancel",
            json_data={}, retry=False, response_log_filter=_hide_answer,
        )
        return _read_data(response, PyroMindAsyncAPIError)

    async def list_messages(self, conversation_id: str) -> JsonDict:
        response = await self.get(
            f"/agent/conversations/{_id(conversation_id)}/messages", response_log_filter=_hide_answer
        )
        return _history(response, conversation_id, PyroMindAsyncAPIError)

    async def _submit(self, body: JsonDict, request_id: Optional[str]) -> JsonDict:
        body["client_request_id"] = _request_id(request_id)
        try:
            response = await self.post(
                "/agent/runs", json_data=body, retry=False, response_log_filter=_hide_answer
            )
            return _read_run(response, PyroMindAsyncAPIError)
        except PyroMindAsyncAPIError as error:
            error.client_request_id = body["client_request_id"]
            raise

    async def get_run(self, run_id: str) -> JsonDict:
        response = await self.get(f"/agent/runs/{_id(run_id)}", response_log_filter=_hide_answer)
        return _read_run(response, PyroMindAsyncAPIError, expected_id=run_id)

    async def wait_run(self, run: Union[str, JsonDict], timeout: float = 90) -> JsonDict:
        deadline = _deadline(timeout)
        if isinstance(run, str):
            run = await self.get_run(run)
        else:
            _validate_run(run, PyroMindAsyncAPIError)
        while run["status"] in ("queued", "running"):
            await asyncio.sleep(_delay(run, deadline))
            _check_time(run, deadline)
            run = await self.get_run(run["run_id"])
        return run


# 两种客户端共用以下规则，避免把演示数据、日志或模型配置写进 SDK。
def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
        raise ValueError("编号格式不正确")
    return value


def _request_id(value):
    # 需要在网络中断后重试时，调用方可预先生成并复用同一编号。
    return str(uuid4()) if value is None else _id(value)


def _turn(conversation_id, operation, question):
    body = {"conversation_id": _id(conversation_id), "operation": operation}
    if question is not None or operation == "follow_up":
        if not isinstance(question, str) or not question.strip() or len(question) > 500:
            raise ValueError("提问应包含 1 到 500 个字符")
        body["question"] = question.strip()
    return body


def _history(response, conversation_id, error_type):
    if not isinstance(response, dict) or response.get("conversation_id") != conversation_id:
        raise error_type("返回的对话编号与查询不符")
    if not isinstance(response.get("messages"), list):
        raise error_type("未返回对话记录")
    return response


def _studio(task_id, node_code):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", str(task_id)):
        raise ValueError("任务编号应为正整数")
    target = {"kind": "studio_run", "task_id": str(task_id)}
    if node_code is not None:
        node_code = node_code.strip() if isinstance(node_code, str) else ""
        if not node_code or len(node_code) > 256:
            raise ValueError("请提供任务内的有效节点编码")
        target["node_code"] = node_code
    return {"skill": "diagnose-studio-run", "target": target}


def _instance(instance_type, instance_code):
    if instance_type not in ("JupyterLab", "Sandbox", "Inference"):
        raise ValueError("暂不支持该实例类型")
    return {
        "skill": "diagnose-instance",
        "target": {"kind": "instance", "instance_type": instance_type,
                   "instance_code": _id(instance_code)},
    }


class _ChatReport(BaseModel):
    # 拒绝附带聊天正文、原始响应、图片、密钥等额外内容。
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    transport: Literal["http", "sse", "json", "network", "interrupted", "parse"]
    error_code: Literal["context_length_exceeded", "invalid_request", "auth",
                        "rate_limit", "upstream", "unknown"]
    http_status: Optional[int] = Field(None, ge=100, le=599)
    context_limit: Optional[int] = Field(None, ge=1, le=2147483647)
    input_tokens: Optional[int] = Field(None, ge=0, le=2147483647)
    max_tokens: Optional[int] = Field(None, ge=1, le=2147483647)
    parameter: Optional[Literal["temperature", "top_p", "max_tokens"]] = None
    violation: Optional[Literal["out_of_range", "invalid_type", "missing"]] = None

    @model_validator(mode="after")
    def validate_parameter(self):
        if self.parameter is None and self.violation is None:
            return self
        if not (
            self.parameter and self.violation
            and self.error_code == "invalid_request"
            and self.transport in ("http", "sse", "json")
        ):
            raise ValueError("参数和错误类型必须来自同一次明确的请求参数错误")
        return self


def _chat(instance_code, attempt_id, report):
    return {
        "skill": "diagnose-inference-request",
        "target": {"kind": "inference_attempt", "instance_code": _id(instance_code),
                   "attempt_id": _id(attempt_id)},
        "report": _ChatReport.model_validate(report).model_dump(exclude_none=True),
    }


def _hide_answer(_response):
    return {"agent_response": "[已隐藏]"}


def _read_data(response, error_type, *, many=False):
    if isinstance(response, dict) and response.get("success") is False:
        code, detail = payload_error_detail(response)
        raise error_type(
            detail or "平台未能处理诊断请求",
            response=response,
            error_code=code or None,
        )
    if not isinstance(response, dict) or response.get("success") is not True:
        raise error_type("平台未能处理诊断请求")
    data = response.get("data")
    if many:
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise error_type("平台未返回有效的复查提醒列表")
    elif not isinstance(data, dict):
        raise error_type("平台未返回有效的诊断数据")
    return data


def _read_run(response, error_type, expected_id=None):
    run = _read_data(response, error_type)
    _validate_run(run, error_type)
    if expected_id is not None and run["run_id"] != expected_id:
        raise error_type("返回的诊断编号与查询不符")
    return run


def _validate_run(run, error_type):
    if not isinstance(run, dict) or run.get("status") not in ("queued", "running", "completed", "failed"):
        raise error_type("缺少有效的诊断状态")
    try:
        _id(run.get("run_id"))
        _id(run.get("conversation_id"))
    except ValueError as error:
        raise error_type("平台返回的诊断或对话编号不合法") from error
    if run["status"] == "completed":
        message = run.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("text"), str):
            raise error_type("平台未返回诊断说明")
    elif run["status"] == "failed":
        if not run.get("failure_code"):
            raise error_type("平台未返回诊断失败的原因")
    elif type(run.get("poll_after_ms")) is not int or run["poll_after_ms"] < 250:
        raise error_type("平台未返回有效的查询间隔")


def _deadline(timeout):
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("等待时间必须大于零")
    return time.monotonic() + timeout


def _check_time(run, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AgentRunTimeout(run)
    return remaining


def _delay(run, deadline):
    return min(run["poll_after_ms"] / 1000, _check_time(run, deadline))
