"""Extract the current cluster's model catalog from Studio node definitions.

The cluster middleware does not expose a standalone ``/api/v1/models`` route.
The authoritative per-cluster list is the ``model`` enum on the built-in
``CloneAndCacheModel`` node: the middleware derives it from the cluster's
JuiceFS template directory (``/mnt/juicefs/template/models_*``), so it follows
the same cluster routing as every other ``/api/v1`` request.
"""

from __future__ import annotations

from typing import Any, List

#: Built-in node whose ``model`` combo mirrors the cluster template catalog.
MODEL_NODE_NAME = "CloneAndCacheModel"
MODEL_FIELD_NAME = "model"
NODES_ENDPOINT = "/nodes"


def _string_list(value: Any) -> List[str]:
    """Return non-empty, de-duplicated strings while preserving order."""
    if isinstance(value, (list, tuple)) and len(value) == 1 and isinstance(value[0], (list, tuple)):
        value = value[0]
    if not isinstance(value, (list, tuple, set)):
        return []
    result: List[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text and text not in result:
            result.append(text)
    return result


def _enum_from_field_spec(spec: Any) -> List[str]:
    """Read combo options from the field-spec shapes the backend has used.

    * ``["STRING", {"enum": [...]}]`` — current enum form
    * ``["STRING", ["a", "b"], {...}]`` — typed combo form
    * ``[["a", "b"], {"default": ...}]`` — legacy COMBO form
    * ``{"enum": [...]}`` — already-normalized widget options
    """
    if isinstance(spec, dict):
        return _string_list(spec.get("enum"))

    if not isinstance(spec, (list, tuple)) or not spec:
        return []

    if len(spec) >= 2 and isinstance(spec[1], dict):
        options = _string_list(spec[1].get("enum"))
        if options:
            return options

    if len(spec) >= 2 and isinstance(spec[1], list):
        options = _string_list(spec[1])
        if options:
            return options

    if isinstance(spec[0], list):
        return _string_list(spec[0])

    return []


def extract_model_options(payload: Any) -> List[str]:
    """Return model identifiers from a ``/nodes`` response payload.

    ``payload`` may be the full API envelope, its ``data`` value, a list of
    node dicts, or a ``{name: node}`` mapping. Unknown or malformed shapes
    yield an empty list rather than raising, so callers can treat "no models"
    and "unexpected response" the same way.
    """
    nodes: Any = payload
    if isinstance(nodes, dict):
        if "nodes" in nodes:
            nodes = nodes.get("nodes")
        elif "data" in nodes:
            nodes = nodes.get("data")
            if isinstance(nodes, dict) and "nodes" in nodes:
                nodes = nodes.get("nodes")

    if isinstance(nodes, dict):
        nodes = list(nodes.values())

    if not isinstance(nodes, list):
        return []

    fallback: List[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if str(node.get("name") or "").strip() != MODEL_NODE_NAME:
            continue

        # A user/share node can share the built-in name; only the system node
        # carries the cluster template catalog. Prefer an explicit system node
        # and keep a missing node_type as fallback for older middleware.
        node_type = str(node.get("node_type") or "").strip().lower()
        if node_type in {"user", "share"}:
            continue

        input_def = node.get("input")
        if not isinstance(input_def, dict):
            continue

        for section in ("required", "optional"):
            fields = input_def.get(section)
            if not isinstance(fields, dict):
                continue
            options = _enum_from_field_spec(fields.get(MODEL_FIELD_NAME))
            if not options:
                continue
            if node_type == "system":
                return options
            if not fallback:
                fallback = options
            break

    return fallback
