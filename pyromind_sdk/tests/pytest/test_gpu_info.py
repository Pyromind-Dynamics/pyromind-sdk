import asyncio
from unittest.mock import AsyncMock, Mock

from pyromind_sdk import GpuInfo, PyroMindAPIClient, PyroMindAsyncAPIClient

ITEMS = [
    {
        "name": "H100",
        "display_name": "NVIDIA-H100-NVL",
        "memory": "94GB",
        "disable": False,
        "status": "exhausted",
        "available": False,
    },
    {
        "name": "L40S",
        "display_name": "NVIDIA-L40S",
        "memory": "48GB",
        "disable": False,
        "status": "sufficient",
        "available": True,
    },
    {
        "name": "H200",
        "display_name": "NVIDIA-H200",
        "memory": "141GB",
        "disable": False,
        "status": None,
        "available": False,
    },
    {
        "name": "B200",
        "display_name": "NVIDIA-B200",
        "memory": "192GB",
        "disable": False,
        "status": "unknown",
        "available": False,
    },
    {
        "name": "A10",
        "display_name": "NVIDIA-A10",
        "memory": "24GB",
        "disable": True,
        "status": "sufficient",
        "available": False,
    },
]


def test_get_gpu_info_returns_models() -> None:
    client = PyroMindAPIClient(api_key="test-key")
    client._base_client.get = Mock(
        return_value={"success": True, "data": {"items": ITEMS}}
    )

    gpus = client.get_gpu_info()

    assert [gpu.name for gpu in gpus] == ["H100", "L40S", "H200", "B200", "A10"]
    assert all(isinstance(gpu, GpuInfo) for gpu in gpus)
    assert gpus[0].status == "exhausted"
    assert gpus[0].available is False


def test_gpu_info_defaults_to_unavailable() -> None:
    assert GpuInfo(name="H100").available is False


def test_get_gpu_info_filters_available() -> None:
    client = PyroMindAPIClient(api_key="test-key")
    client._base_client.get = Mock(
        return_value={"success": True, "data": {"items": ITEMS}}
    )

    gpus = client.get_gpu_info(available_only=True)

    assert [gpu.name for gpu in gpus] == ["L40S"]


def test_async_get_gpu_info_filters_available() -> None:
    client = PyroMindAsyncAPIClient(api_key="test-key")
    client._base_client.get = AsyncMock(
        return_value={"success": True, "data": {"items": ITEMS}}
    )

    gpus = asyncio.run(client.get_gpu_info(available_only=True))

    assert [gpu.name for gpu in gpus] == ["L40S"]
