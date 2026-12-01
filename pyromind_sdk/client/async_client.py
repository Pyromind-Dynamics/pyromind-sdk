"""
Async PyroMind API Client

This module provides the main async client for the PyroMind API.
"""

from __future__ import annotations

from .async_base import PyroMindAsyncClient as _PyroMindAsyncClientBase
from .async_echomind import AsyncEchoMindClient
from .evaluation import AsyncEvaluationClient
from .async_inference import AsyncInferenceClient
from .async_jupyterlab import AsyncJupyterLabClient
from .async_sandbox import AsyncSandboxClient
from .async_storage_api import AsyncStorageAPIClient
from .async_studio import AsyncStudioClient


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

    async def close(self):
        """Close all client sessions"""
        await self._base_client.close()
        await self.echomind.close()
        await self.inference.close()
        await self.instances.close()
        await self.sandboxes.close()
        await self.studio.close()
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
