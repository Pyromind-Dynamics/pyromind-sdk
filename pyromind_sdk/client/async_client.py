"""
Async PyroMind API Client

This module provides the main async client for the PyroMind API.
"""

from __future__ import annotations

from typing import List

from .agent import AsyncAgentClient
from ._model_catalog import (
    MODEL_NODE_NAME,
    NODES_ENDPOINT,
    extract_model_options,
)
from .async_base import PyroMindAsyncClient as _PyroMindAsyncClientBase
from .async_echomind import AsyncEchoMindClient
from .evaluation import AsyncEvaluationClient
from .async_inference import AsyncInferenceClient
from .async_jupyterlab import AsyncJupyterLabClient
from .async_sandbox import AsyncSandboxClient
from .async_storage_api import AsyncStorageAPIClient
from .async_studio import AsyncStudioClient
from .models import GpuInfo


class PyroMindAsyncAPIClient:
    """
    Main async client for PyroMind API

    This client provides access to all PyroMind API resources through
    async methods. It aggregates sub-clients for different resource types.

    Usage:
        async with PyroMindAsyncAPIClient(api_key="your-api-key") as client:
            # List resources concurrently
            sandboxes, instances = await asyncio.gather(
                client.sandboxes.list(),
                client.instances.list()
            )

    Args:
        api_key: Bearer token for API authentication. If not provided, will try to
                read from PYROMIND_API_KEY environment variable.
        base_url: Base URL for the API. If not provided, will try to read from
                 PYROMIND_BASE_URL environment variable. Defaults to
                 https://api-portal.pyromind.ai/api/v1
        cluster: Target cluster identifier. Will be sent as X-Cluster header
                on every request. If not provided, will try to read from
                PYROMIND_CLUSTER environment variable. If neither is set,
                the header is left empty; pass the cluster explicitly.
        timeout: Request timeout in seconds (default: 60)
        max_retries: Maximum number of retries for failed requests (default: 3)
        create_timeout: Sandbox create timeout in seconds (default: 300)
        create_concurrency_limit: Maximum concurrent sandbox creates
            (default: 128; set to 0 to disable the client-side cap)

    Raises:
        ValueError: If api_key is not provided and PYROMIND_API_KEY environment
                   variable is not set.
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        cluster: str | None = None,
        timeout: int = 60,
        max_retries: int = 3,
        create_timeout: Optional[int] = None,
        create_concurrency_limit: Optional[int] = None,
    ):
        # Initialize base client with common settings
        self._base_client = _PyroMindAsyncClientBase(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries,
        )

        # Initialize sub-clients
        self.echomind = AsyncEchoMindClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries,
        )
        self.inference = AsyncInferenceClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.instances = AsyncJupyterLabClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.sandboxes = AsyncSandboxClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries,
            create_timeout=create_timeout,
            create_concurrency_limit=create_concurrency_limit,
        )
        self.agent = AsyncAgentClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries,
        )
        self.studio = AsyncStudioClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.storage = AsyncStorageAPIClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )
        self.evaluations = AsyncEvaluationClient(
            api_key=api_key,
            base_url=base_url,
            cluster=cluster,
            timeout=timeout,
            max_retries=max_retries
        )

    async def get_gpu_info(self, available_only: bool = False) -> List[GpuInfo]:
        """Return GPU products and availability for the current cluster.

        ``exhausted`` status means the GPU is sold out and ``available`` is
        false; missing or ``unknown`` status is also not available. ``disable``
        means it is not enabled in the current region.
        """
        response = await self._base_client.get("/gpu/info")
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

    async def get_models(self) -> List[str]:
        """Return model identifiers available in the current cluster (async).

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
        response = await self._base_client.get(
            NODES_ENDPOINT,
            params={"names": MODEL_NODE_NAME},
        )
        return extract_model_options(self._base_client._extract_data(response))

    async def close(self):
        """Close all client sessions"""
        await self._base_client.close()
        await self.echomind.close()
        await self.inference.close()
        await self.instances.close()
        await self.sandboxes.close()
        await self.studio.close()
        await self.agent.close()
        await self.storage.close()
        await self.evaluations.close()

    async def __aenter__(self):
        """Async context manager entry"""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit"""
        await self.close()


# Alias for backward compatibility (must be exported separately)
PyroMindAsyncClient = PyroMindAsyncAPIClient
