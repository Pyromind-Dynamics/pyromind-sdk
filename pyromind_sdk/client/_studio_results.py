"""Shared request and error handling for Studio result queries."""

from __future__ import annotations

from typing import Any, Union
from urllib.parse import quote

from ..log_redaction import MASK

StudioTaskId = Union[str, int]


def build_node_result_path(task_id: StudioTaskId) -> str:
    return f"/studio/tasks/{quote(str(task_id), safe='')}/nodes"


def build_task_lookup_params(
    out_id: str, limit: int, cursor: str | None
) -> dict[str, Any]:
    params = {"out_id": out_id, "limit": limit}
    if cursor is not None:
        params["cursor"] = cursor
    return params


def _mask_materials(result: Any) -> Any:
    if not isinstance(result, dict):
        return result
    return {
        key: MASK if key in ("input", "outputs") and value is not None else value
        for key, value in result.items()
    }


def studio_result_log_body(response: Any) -> Any:
    """Mask workflow and node materials on a copy used only for logging."""
    if not isinstance(response, dict):
        return response
    data = response.get("data", response)
    if not isinstance(data, dict):
        return response

    log_data = _mask_materials(data)
    if "node" in data:
        log_data["node"] = _mask_materials(data["node"])
    nodes = data.get("nodes")
    if isinstance(nodes, list):
        log_data["nodes"] = [_mask_materials(node) for node in nodes]
    return log_data if data is response else {**response, "data": log_data}


def studio_result_error(response: dict[str, Any]) -> str | None:
    """Read the business error carried in a successful HTTP response."""
    if not isinstance(response, dict) or response.get("success") is not False:
        return None

    error = response.get("error")
    if isinstance(error, dict):
        code, message = error.get("code"), error.get("message")
    else:
        code, message = response.get("error_code"), response.get("message")
    message = message or "Studio result query failed"
    return f"{code}: {message}" if code else str(message)
