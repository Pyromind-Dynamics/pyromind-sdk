"""
Main PyroMind API Client

This module provides the main client class that integrates all resource clients.
"""

from __future__ import annotations

import os

from .base import DEFAULT_API_BASE_URL, PyroMindClient
from .echomind import EchoMindClient
from .inference import InferenceClient
from .jupyterLab import JupyterLabClient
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
                PYROMIND_CLUSTER environment variable. Defaults to "default".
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
                    on every request. Defaults to "default".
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
    
    def __enter__(self):
        """Context manager entry"""
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit"""
        self.close()
