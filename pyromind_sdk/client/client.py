"""
Main PyroMind API Client

This module provides the main client class that integrates all resource clients.
"""

from __future__ import annotations

import os
from typing import List

from ._model_catalog import (
    MODEL_NODE_NAME,
    NODES_ENDPOINT,
    extract_model_options,
)
from .base import DEFAULT_API_BASE_URL, PyroMindClient
from .echomind import EchoMindClient
from .evaluation import EvaluationClient
from .inference import InferenceClient
from .jupyterLab import JupyterLabClient
from .models import GpuInfo
from .profile import ProfileClient
from .sandbox import SandboxClient
from .storage_api import StorageAPIClient
from .sub_account import SubAccountClient
from .sub_account_assignment import SubAccountAssignmentClient
from .studio import StudioClient


class PyroMindAPIClient:
    """
    Main PyroMind API Client
    
    This class provides a unified interface to all PyroMind API resources.
    It integrates all resource-specific clients (Sandboxes, Instance, Inference, Studio).
    
    Args:
        api_key: Bearer token for API authentication. If not provided, will try to
                read from PYROMIND_API_KEY environment variable. If neither is
                provided, will raise ValueError.
        base_url: Base URL for the API. If not provided, will try to read from
                 PYROMIND_BASE_URL environment variable. If neither is provided,
                 defaults to https://api-portal.pyromind.ai/api/v1
        cluster: Target cluster identifier. Will be sent as X-Cluster header
                on every request. If not provided, will try to read from
                PYROMIND_CLUSTER environment variable. If neither is set,
                the header is left empty; pass the cluster explicitly.
        timeout: Request timeout in seconds (default: 30)
        max_retries: Maximum number of retries for failed requests (default: 3)
    
    Raises:
        ValueError: If api_key is not provided and PYROMIND_API_KEY environment
                   variable is not set.
    
    Example:
        ```python
        from pyromind_sdk import PyroMindAPIClient
        
        client = PyroMindAPIClient(api_key="your-api-key")
        
        # List all sandboxes
        sandboxes = client.sandboxes.list()
        
        # Create a Jupyter instance
        from pyromind_sdk.client.models import JupyterRequest, ResourceConfig
        jupyter = client.jupyter.create(
            JupyterRequest(
                name="my-jupyter",
                image="jupyter/scipy-notebook:latest",
                resources=ResourceConfig(cpu="2", memory="4Gi")
            )
        )
        ```
    """
    
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        cluster: str | None = None,
        timeout: int = 30,
        max_retries: int = 3
    ):
        """
        Initialize the PyroMind API Client
        
        Args:
            api_key: Bearer token for API authentication. If not provided, will try to
                    read from PYROMIND_API_KEY environment variable.
            base_url: Base URL for the API. If not provided, will try to read from
                     PYROMIND_BASE_URL environment variable. If neither is provided,
                     defaults to https://api-portal.pyromind.ai/api/v1
            cluster: Target cluster identifier. Will be sent as X-Cluster header
                    on every request. If not provided, will try to read from
                    PYROMIND_CLUSTER environment variable. If neither is set,
                    the header is left empty; pass the cluster explicitly.
            timeout: Request timeout in seconds
            max_retries: Maximum number of retries for failed requests
        """
        # Get API key from parameter or environment variable
        if api_key is None:
            api_key = os.getenv("PYROMIND_API_KEY")
        
        if not api_key:
            raise ValueError(
                "API key is required. Please provide it either as a parameter "
                "or set the PYROMIND_API_KEY environment variable."
            )
        
        # 门户地址只认参数或环境变量；都不给时交给 PyroMindClient 处理
        # （非 prod 集群 + 默认门户会在那里显式失败，不能在这里先填默认值）。
        if not base_url:
            base_url = os.getenv("PYROMIND_BASE_URL") or None
        
        self._base_client = PyroMindClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        
        # Initialize resource clients
        self.sandboxes = SandboxClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.jupyter = JupyterLabClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.inference = InferenceClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.studio = StudioClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.echomind = EchoMindClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.profile = ProfileClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.storage = StorageAPIClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        # 子账号：**两个类，地址归属不同**。`sub_account` 留在 Portal，
        # `sub_account_assignments` 换到集群直连（见各自类上的 KEEP_PORTAL_BASE）。
        self.sub_account = SubAccountClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.sub_account_assignments = SubAccountAssignmentClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.evaluations = EvaluationClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )

    def get_gpu_info(self, available_only: bool = False) -> List[GpuInfo]:
        """Return GPU products and availability for the current cluster.

        ``status`` is one of ``sufficient`` / ``moderate`` / ``critical`` /
        ``exhausted`` / ``unknown`` when the metric service reports it.
        Only positive capacity statuses make ``available`` true; missing or
        ``unknown`` status is not treated as available. ``disable`` means the
        product is not enabled in the current region.
        """
        response = self._base_client.get("/gpu/info")
        data = self._base_client._extract_data(response)
        items = data.get("items", []) if isinstance(data, dict) else data
        if not isinstance(items, list):
            items = []

        gpus: List[GpuInfo] = []
        for item in items:
            if isinstance(item, GpuInfo):
                gpus.append(item)
            elif isinstance(item, dict):
                gpus.append(GpuInfo(**item))

        if available_only:
            gpus = [gpu for gpu in gpus if gpu.available]
        return gpus

    def get_models(self) -> List[str]:
        """Return model identifiers available in the current cluster.

        The list is the same one the Studio **Clone Model** node offers. The
        cluster middleware derives it from that cluster's JuiceFS template
        directory, so it is scoped by the client's ``cluster`` / ``X-Cluster``
        like every other API call. Values are the identifiers accepted by the
        node, for example ``"Qwen/Qwen3-0.6B"``.

        Returns:
            Model identifiers in the order the backend reports them. An empty
            list means the cluster has no template models or the node catalog
            has no model enum.
        """
        response = self._base_client.get(
            NODES_ENDPOINT,
            params={"names": MODEL_NODE_NAME},
        )
        return extract_model_options(self._base_client._extract_data(response))

    def close(self):
        """Close all client sessions"""
        self._base_client.close()
        self.sandboxes.close()
        self.jupyter.close()
        self.inference.close()
        self.studio.close()
        self.echomind.close()
        self.profile.close()
        self.storage.close()
        self.sub_account.close()
        self.sub_account_assignments.close()
        self.evaluations.close()

    def __enter__(self):
        """Context manager entry"""
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit"""
        self.close()
