import asyncio
from unittest.mock import AsyncMock, Mock

from pyromind_sdk import PyroMindAPIClient, PyroMindAsyncAPIClient
from pyromind_sdk.client._model_catalog import extract_model_options

MODELS = ["Qwen/Qwen3-0.6B", "Qwen/Qwen3-VL-4B-Instruct"]


def _nodes_payload(field_spec) -> dict:
    return {
        "success": True,
        "data": {
            "nodes": [
                {
                    "name": "CloneAndCacheModel",
                    "input": {"required": {"model": field_spec}},
                }
            ],
            "total": 1,
        },
    }


def test_get_models_returns_cluster_models() -> None:
    client = PyroMindAPIClient(api_key="test-key")
    client._base_client.get = Mock(
        return_value=_nodes_payload(["STRING", {"skip_enum": True, "enum": MODELS}])
    )

    models = client.get_models()

    assert models == MODELS
    client._base_client.get.assert_called_once_with(
        "/nodes", params={"names": "CloneAndCacheModel"}
    )


def test_get_models_targets_the_cluster_direct_nodes_endpoint() -> None:
    client = PyroMindAPIClient(api_key="test-key", cluster="cn-east-1")
    response = Mock()
    response.ok = True
    response.status_code = 200
    response.headers = {}
    response.content = b"{}"
    response.json.return_value = _nodes_payload(
        ["STRING", {"skip_enum": True, "enum": MODELS}]
    )
    client._base_client.session.request = Mock(return_value=response)

    assert client.get_models() == MODELS

    kwargs = client._base_client.session.request.call_args.kwargs
    assert kwargs["url"] == "https://direct.example/api/v1/nodes"
    assert kwargs["params"] == {"names": "CloneAndCacheModel"}
    assert kwargs["headers"]["Authorization"] == "Bearer test-token"


def test_get_models_accepts_typed_combo_shape() -> None:
    payload = _nodes_payload(["STRING", MODELS, {"default": MODELS[0]}])

    assert extract_model_options(payload) == MODELS


def test_get_models_accepts_legacy_combo_shape() -> None:
    payload = _nodes_payload([MODELS, {"default": MODELS[0]}])

    assert extract_model_options(payload) == MODELS


def test_get_models_accepts_normalized_widget_options() -> None:
    payload = _nodes_payload({"enum": MODELS})

    assert extract_model_options(payload) == MODELS


def test_get_models_accepts_tuple_enum() -> None:
    payload = _nodes_payload(["STRING", {"enum": tuple(MODELS)}])

    assert extract_model_options(payload) == MODELS


def test_get_models_unwraps_a_single_nested_option_list() -> None:
    payload = _nodes_payload([MODELS])

    assert extract_model_options(payload) == MODELS


def test_get_models_prefers_the_system_node() -> None:
    payload = {
        "data": {
            "nodes": [
                {
                    "name": "CloneAndCacheModel",
                    "node_type": "user",
                    "input": {"required": {"model": ["STRING", {"enum": ["user/model"]}]}},
                },
                {
                    "name": "CloneAndCacheModel",
                    "node_type": "system",
                    "input": {"required": {"model": ["STRING", {"enum": MODELS}]}},
                },
            ]
        }
    }

    assert extract_model_options(payload) == MODELS


def test_get_models_prefers_system_even_when_a_typeless_node_comes_first() -> None:
    payload = {
        "data": {
            "nodes": [
                {
                    "name": "CloneAndCacheModel",
                    "input": {"required": {"model": ["STRING", {"enum": ["fallback/model"]}]}},
                },
                {
                    "name": "CloneAndCacheModel",
                    "node_type": "system",
                    "input": {"required": {"model": ["STRING", {"enum": MODELS}]}},
                },
            ]
        }
    }

    assert extract_model_options(payload) == MODELS


def test_get_models_falls_back_to_a_node_without_node_type() -> None:
    payload = _nodes_payload(["STRING", {"enum": MODELS}])

    assert extract_model_options(payload) == MODELS


def test_get_models_ignores_other_nodes_and_empty_enum() -> None:
    payload = {
        "data": {
            "nodes": [
                {"name": "OtherNode", "input": {"required": {"model": ["STRING", {"enum": MODELS}]}}},
                {"name": "CloneAndCacheModel", "input": {"required": {"model": ["STRING", {"enum": []}]}}},
            ]
        }
    }

    assert extract_model_options(payload) == []


def test_get_models_handles_malformed_payload() -> None:
    assert extract_model_options(None) == []
    assert extract_model_options({"data": {"nodes": "not-a-list"}}) == []
    assert extract_model_options({"data": {"nodes": [{"name": "CloneAndCacheModel"}]}}) == []


def test_async_get_models_returns_cluster_models() -> None:
    client = PyroMindAsyncAPIClient(api_key="test-key")
    client._base_client.get = AsyncMock(
        return_value=_nodes_payload(["STRING", {"enum": MODELS}])
    )

    models = asyncio.run(client.get_models())

    assert models == MODELS
    client._base_client.get.assert_awaited_once_with(
        "/nodes", params={"names": "CloneAndCacheModel"}
    )
