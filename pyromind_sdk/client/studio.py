"""
Studio API Client

This module provides a client for managing studio tasks via the PyroMind API.
"""

import logging
import time
from typing import List, Dict, Any, Optional
from .base import PyroMindClient, PyroMindAPIError
from ._dsl_submission import (
    handle_dsl_submission_error,
    parse_dsl_submission_response,
    prepare_dsl_submission,
)
from ._node_logs import build_node_logs_request, extract_node_logs
from ._studio_results import (
    StudioTaskId,
    build_node_result_path,
    build_task_lookup_params,
    studio_result_error,
    studio_result_log_body,
)
from .models import (

    TrainingTaskCreateRequest,
    TrainingTaskCreateResponse,
    TrainingTaskNodeResponse,
    TrainingTaskPage,
    TrainingTaskResponse,
    WorkflowRunRequest,
)
from .trace import ensure_trace_id, trace_scope
from .workflow.validator import validate_canvas_nodes

logger = logging.getLogger(__name__)


class StudioClient(PyroMindClient):
    """
    Client for managing studio tasks
    
    Provides methods for creating, listing, getting, deleting,
    and stopping studio tasks.
    """
    
    def list(self) -> List[TrainingTaskResponse]:
        """
        List all studio tasks
        
        Returns:
            List of TrainingTaskResponse objects
        """
        response = self.get("/studio/tasks")
        # API returns {success: True, data: {...}} format
        data = self._extract_data(response)
        
        # Handle different response formats
        if isinstance(data, dict) and "tasks" in data:
            tasks_data = data["tasks"]
        elif isinstance(data, dict) and "pagination" in data:
            # Response format: {tasks: [...], pagination: {...}}
            tasks_data = data.get("tasks", [])
        elif isinstance(data, list):
            tasks_data = data
        else:
            tasks_data = []
        
        # Convert each task data to TrainingTaskResponse
        return [TrainingTaskResponse(**task) if isinstance(task, dict) else task for task in tasks_data]
    
    def list_tasks_by_out_id(
        self, out_id: str, limit: int = 20, cursor: Optional[str] = None
    ) -> TrainingTaskPage:
        """Return one page of owned tasks matching an external ID."""
        response = self.get(
            "/studio/tasks", params=build_task_lookup_params(out_id, limit, cursor)
        )
        return TrainingTaskPage.model_validate(self._extract_result_data(response))

    def create(self, request: TrainingTaskCreateRequest) -> TrainingTaskCreateResponse:
        """
        Create a new studio task
        
        Args:
            request: TrainingTaskCreateRequest with task configuration
            
        Returns:
            TrainingTaskCreateResponse object
        """
        validate_canvas_nodes(request.workflow.get("nodes"), request.workflow.get("edges") or [])
        response = self.post("/studio/tasks", json_data=request.model_dump())
        # API returns {success: True, data: {...}} format
        data = self._extract_data(response)
        
        # Backend returns the task data directly in the data field
        return TrainingTaskCreateResponse(**data)

    def submit_dsl(
        self, dsl: str, *, name: str, out_id: Optional[str] = None
    ) -> TrainingTaskCreateResponse:
        """Validate and submit DSL source using the existing Studio create endpoint.

        Pass an out_id of up to 255 characters. The SDK generates one if
        out_id is omitted, None, or empty. Validation failures raise
        DslSubmissionValidationError. If the outcome is unknown,
        DslSubmissionUnknownError exposes the out_id for lookup.
        """
        submission = prepare_dsl_submission(dsl, name, out_id)
        with trace_scope(ensure_trace_id()):
            try:
                response = self.post(
                    "/studio/tasks", json_data=submission.request.model_dump(),
                    retry=False, allow_redirects=False,
                )
            except PyroMindAPIError as exc:
                handle_dsl_submission_error(exc, submission)
                raise
            return parse_dsl_submission_response(
                response, submission, PyroMindAPIError
            )
    
    def _format_400_error(self, response: Any, error_data: Dict[str, Any]) -> str:
        message = studio_result_error(error_data.get("detail"))
        return message or super()._format_400_error(response, error_data)

    def _extract_result_data(self, response: dict) -> Any:
        message = studio_result_error(response)
        if message is not None:
            raise PyroMindAPIError(message, response=response)
        return self._extract_data(response)

    def _get_task(self, task_id: str) -> TrainingTaskResponse:
        response = self.get(
            f"/studio/tasks/{task_id}", response_log_filter=studio_result_log_body
        )
        return TrainingTaskResponse(**self._extract_result_data(response))

    def get_job(self, task_id: str) -> TrainingTaskResponse:
        """
        Get a specific studio task by ID
        
        Args:
            task_id: ID of the studio task to retrieve (can be int or str)
            
        Returns:
            TrainingTaskResponse object
        """
        return self._get_task(task_id)
    
    def get_task(self, task_id: str) -> TrainingTaskResponse:
        """
        Get a specific studio task by ID
        
        Args:
            task_id: ID of the studio task to retrieve (can be int or str)
            
        Returns:
            TrainingTaskResponse object
        """
        return self._get_task(task_id)
    
    def delete(self, task_id: str, force: bool = False) -> None:
        """
        Delete a studio task
        
        Args:
            task_id: ID of the studio task to delete (can be int or str)
            force: If True, force delete even if task is running
        """
        params = {"force": force} if force else {}
        self._request("DELETE", f"/studio/tasks/{task_id}", params=params)
    
    def stop(self, task_id: str) -> TrainingTaskResponse:
        """
        Stop a running or paused studio task
        
        Args:
            task_id: ID of the studio task to stop (can be int or str)
            
        Returns:
            TrainingTaskResponse object
        """
        response = self.post(f"/studio/tasks/{task_id}/stop")
        # API returns {success: True, data: {...}} format
        data = self._extract_data(response)
        
        # Backend returns task_id and status in the data field
        # Fetch the full task to return complete information
        if isinstance(data, dict) and "task_id" in data:
            return self.get_job(data["task_id"])
        # Fallback: try to construct from available data
        return TrainingTaskResponse(**data)
    
    def get_node(
        self, task_id: StudioTaskId, node_code: str
    ) -> TrainingTaskNodeResponse:
        """Fetch persisted input, output, and error details by public node code."""
        response = self.get(
            build_node_result_path(task_id),
            params={"node_code": node_code},
            response_log_filter=studio_result_log_body,
        )
        return TrainingTaskNodeResponse.model_validate(self._extract_result_data(response))

    def get_node_output(self, task_id: str, node_id: str) -> Optional[Dict[str, Any]]:
        """
        Get output results for a specific node in a studio task
        
        Args:
            task_id: ID of the studio task (can be int or str)
            node_id: ID of the node (can be int or str)
            
        Returns:
            Dictionary containing node outputs, or None if not found.
            The output format is:
            {
                "exit_code": "0",
                "parameters": [
                    {
                        "name": "task_id1",
                        "value": "123"
                    },
                    ...
                ]
            }
            
        Example:
            ```python
            outputs = client.studio.get_node_output(task_id="123", node_id="5")
            if outputs:
                logger.info(f"Exit code: {outputs.get('exit_code')}")
                for param in outputs.get('parameters', []):
                    logger.info(f"{param['name']}: {param['value']}")
            ```
        """
        response = self.get(f"/studio/tasks/{task_id}/nodes/{node_id}/output")
        # API returns {success: True, data: {...}} format
        data = self._extract_data(response)
        
        # Backend returns outputs directly in the data field
        # If data is None or empty dict, return None
        if not data:
            return None
        
        return data if isinstance(data, dict) else None

    def get_node_logs(self, task_id: str, node_id: str) -> List[str]:
        """Get the log lines for a node in a studio task.

        Args:
            task_id: ID of the studio task.
            node_id: Database ID or node code of the node.

        Returns:
            Log lines for the node, or an empty list when no logs are available.
        """
        endpoint, _ = build_node_logs_request(task_id, node_id)
        response = self.get(endpoint)
        return extract_node_logs(self._extract_data(response))

    def scroll_node_logs(
        self,
        task_id: str,
        node_id: str,
        timestamp: Optional[str] = None,
        expect_count: int = 500,
    ) -> List[str]:
        """Read the next bounded chunk of node logs.

        The backend supports forward scrolling only. ``expect_count`` must be
        between 1 and 5,000 (default 500).
        """
        endpoint, params = build_node_logs_request(
            task_id,
            node_id,
            timestamp=timestamp,
            expect_count=expect_count,
        )
        response = self.get(endpoint, params=params)
        return extract_node_logs(self._extract_data(response))
    
    def get_node_info(self, names: Optional[str] = None) -> Dict[str, Any]:
        """
        Get node information dictionary for the current user.
        
        This method returns all available node information, including their
        input/output definitions, display names, descriptions, and other metadata.
        The result is cached per user to improve performance.
        
        Args:
            names: Optional comma-separated node names to filter by
            
        Returns:
            Dictionary mapping node names to their information dictionaries.
            Each node info dictionary contains:
            - input: Input definitions
            - output: Output definitions
            - display_name: Human-readable node name
            - description: Node description
            - category: Node category
            - other metadata fields
            
        Example:
            ```python
            node_info = client.studio.get_node_info()
            for node_name, info in node_info.items():
                logger.info(f"Node: {info['display_name']}")
                logger.info(f"  Category: {info.get('category', 'N/A')}")
                logger.info(f"  Inputs: {info.get('input', {})}")
                logger.info(f"  Outputs: {info.get('output', [])}")
            ```
        """
        params = {"names": names} if names else {}
        response = self.get("/nodes", params=params)
        # API returns {success: True, data: {nodes: [...], total: N}} format
        data = self._extract_data(response)
        
        # Normalize: convert {nodes: [...], total: N} -> {node_name: node_info}
        if isinstance(data, dict) and "nodes" in data:
            nodes = data["nodes"]
            if isinstance(nodes, list):
                return {node["name"]: node for node in nodes if isinstance(node, dict) and "name" in node}
        
        # Backend returns node info dictionary directly in the data field
        return data if isinstance(data, dict) else {}

    def reload_nodes(self, node_name: Optional[str] = None) -> Dict[str, Any]:
        """
        Reload/refresh node definitions from the server.

        This forces the server to re-scan and reload node YAML definitions,
        including newly added custom nodes. Call this after uploading or modifying
        custom node YAML files.

        Args:
            node_name: Optional specific node name to reload. If omitted, scans all YAML files.

        Returns:
            API response dictionary indicating success or failure.

        Example:
            ```python
            # Reload a specific node
            result = client.studio.reload_nodes(node_name="my_node")
            # Reload all nodes
            result = client.studio.reload_nodes()
            if result.get("success"):
                logger.info("Nodes reloaded successfully")
            ```
        """
        params = {"node_name": node_name} if node_name else {}
        return self.post("/nodes/reload", params=params)

    def create_node(
        self,
        yaml_path: Optional[str] = None,
        yaml_content: Optional[str] = None,
        source_file_path: Optional[str] = None,
        function_name: Optional[str] = None,
        category: str = "",
        cover: bool = False,
    ) -> Dict[str, Any]:
        """
        Create a custom studio node.

        Args:
            yaml_path: Path to YAML file (mutually exclusive with yaml_content)
            yaml_content: YAML config content string (mutually exclusive with yaml_path)
            source_file_path: Source Python file path (required for direct mode via yaml_content)
            function_name: Function name in source file (required for direct mode via yaml_content)
            category: Node category
            cover: Overwrite existing node if name conflicts

        Returns:
            API response dictionary with node_id, message, yaml_config.
        """
        json_data = {
            "category": category,
            "cover": cover,
        }
        if yaml_path:
            json_data["yaml_path"] = yaml_path
        if yaml_content:
            json_data["yaml_content"] = yaml_content
        if source_file_path:
            json_data["source_file_path"] = source_file_path
        if function_name:
            json_data["function_name"] = function_name
        return self.post("/nodes", json_data=json_data)

    def delete_node_by_name(self, node_name: str) -> Dict[str, Any]:
        """
        Delete a custom node by name.

        Args:
            node_name: Name of the node to delete

        Returns:
            API response dictionary.
        """
        return self._request("DELETE", f"/nodes/{node_name}")

    def move_node(self, node_name: str, source_file_path: str) -> Dict[str, Any]:
        """
        Move a node to a new source file path.

        Args:
            node_name: Name of the node to move
            source_file_path: New source file path

        Returns:
            API response dictionary.
        """
        return self.put(
            "/nodes/move",
            json_data={"node_name": node_name, "source_file_path": source_file_path},
        )

    def run_with_params(
        self, request: WorkflowRunRequest
    ) -> TrainingTaskCreateResponse:
        """
        Run a stored workflow with injected primitive node values.

        Args:
            request: WorkflowRunRequest with workflow_name and primitive_node_map

        Returns:
            TrainingTaskCreateResponse object
        """
        response = self.post(
            "/studio/tasks/custom/param", json_data=request.model_dump()
        )
        data = self._extract_data(response)
        return TrainingTaskCreateResponse(**data)

    def _todict(self, obj):
        """Convert a Pydantic model or dict to a plain dict."""
        return obj if isinstance(obj, dict) else obj.model_dump()

    def export_node_outputs(
        self,
        task_id: str,
        nodes_info: List[Any],
        workflow_nodes: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Export outputs for all nodes in a completed task, enriched with workflow input config.

        Args:
            task_id: ID of the studio task
            nodes_info: List of node info objects from the task response (TrainingTaskNodeInfo)
            workflow_nodes: Raw workflow node definitions used to look up input config

        Returns:
            List of dicts, each containing node_name, node_id, start_at, end_at,
            duration, input config, output parameters, and optionally raw output data.
        """
        wf_by_name = {}
        if workflow_nodes:
            for wn in workflow_nodes:
                nd = wn.get("data", {})
                key = f"#{nd.get('id') or wn.get('id', '?')}"
                wf_by_name[key] = {
                    "config": nd.get("config", {}),
                    "node_type": nd.get("nodeType", ""),
                    "label": nd.get("label", ""),
                }

        results = []
        for node in nodes_info:
            nd = self._todict(node)
            node_id = nd.get("node_id") or nd.get("id")
            node_name = nd.get("node_name") or str(node_id)
            wf_meta = wf_by_name.get(node_name, {})
            entry = {
                "node_key": node_name,
                "node_id": node_id,
                "node_type": wf_meta.get("node_type", ""),
                "label": wf_meta.get("label", ""),
                "start_at": nd.get("start_at"),
                "end_at": nd.get("end_at"),
                "duration": str(nd.get("duration", "")),
                "input": wf_meta.get("config", {}),
            }
            try:
                output = self.get_node_output(str(task_id), str(node_id))
                if output:
                    output.pop("exit_code", None)
                    params = output.pop("parameters", [])
                    entry["output"] = {p["name"]: p.get("value", "") for p in params}
                    entry["raw"] = output
                else:
                    entry["output"] = None
            except Exception as e:
                entry["output_error"] = str(e)
            results.append(entry)
        return results

    def wait_for_task_completion(
        self,
        task_id: str,
        timeout: int = 600,
        check_interval: int = 5,
    ) -> str:
        """
        Poll a studio task until it reaches a terminal status or times out.

        Args:
            task_id: ID of the task to monitor
            timeout: Maximum time to wait in seconds (default: 600)
            check_interval: Seconds between status checks (default: 5)

        Returns:
            Final status string: "success", "failed", "error", "cancelled", "stopped",
            or "timeout" if none reached within the deadline.
        """
        deadline = time.time() + timeout

        while time.time() < deadline:
            time.sleep(check_interval)
            job = self.get_job(task_id)
            status = (getattr(job, "status", "") or "").lower()

            if status in ("completed", "succeeded"):
                return "success"
            if status in ("failed", "error", "cancelled", "stopped"):
                return status

        return "timeout"

    def create_and_wait(
        self,
        request: TrainingTaskCreateRequest,
        timeout: int = 600,
        check_interval: int = 5,
        export_node_outputs: bool = False,
    ) -> Dict[str, Any]:
        """
        Create a studio task, poll until completion, and optionally export node outputs.

        Args:
            request: TrainingTaskCreateRequest with workflow configuration
            timeout: Maximum time to wait in seconds (default: 600)
            check_interval: Seconds between status checks (default: 5)
            export_node_outputs: If True, fetch and include node outputs in result

        Returns:
            Dict with keys: task_id, task_name, status, error_message,
            and optionally nodes (list of enriched node output dicts).
        """
        response = self.create(request)
        task_id = response.task_id

        status = self.wait_for_task_completion(task_id, timeout, check_interval)

        job = None
        error_message = None
        try:
            job = self.get_job(task_id)
            error_message = getattr(job, "error_message", None) if status != "success" else None
        except Exception:
            pass

        result = {
            "task_id": task_id,
            "task_name": response.name,
            "status": status,
            "error_message": error_message,
        }

        if export_node_outputs and job is not None:
            nodes_info = getattr(job, "nodes", []) or []
            if isinstance(nodes_info, list):
                workflow_nodes = request.workflow.get("nodes", [])
                result["nodes"] = self.export_node_outputs(
                    task_id, nodes_info, workflow_nodes,
                )

        return result
