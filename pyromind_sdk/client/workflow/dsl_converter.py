"""
Xyflow JSON ↔ Python DSL bidirectional converter.

Converts between Studio xyflow workflow JSON and executable Python script DSL.
DSL format uses object.property syntax: var = NodeType(id=N, param=ref.output)
"""
import ast
import json
import keyword
import re
import uuid
from collections import defaultdict, deque
from typing import Any, Dict, Optional

from .node_types import INPUT_NODE_TYPE, OUTPUT_NODE_TYPE
from .validator import validate_canvas_nodes


def _require_dsl_identifier(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.isidentifier() or keyword.iskeyword(value):
        raise ValueError(f"Invalid Python DSL identifier for {field}")
    return value


def _resolve_source_handle(handle: Any, output_names: Any) -> str:
    if type(handle) is int or (
        isinstance(handle, str) and handle.isascii() and handle.isdecimal()
    ):
        index = int(handle)
        if isinstance(output_names, (list, tuple)) and 0 <= index < len(output_names):
            handle = output_names[index]
    return _require_dsl_identifier(handle, field="edge source handle")


def normalize_dsl_node_id(node_id: Any) -> Any:
    """Use an integer literal for a zero-padded ID, preserving other ID types."""
    if isinstance(node_id, str) and re.fullmatch(r"0\d+", node_id):
        return int(node_id)
    return node_id


def _normalize_output_source_ids(slots: Any) -> None:
    """Keep slot references aligned with normalized node IDs on the DSL copy."""
    if not isinstance(slots, list):
        return  # validate_canvas_nodes reports malformed declarations with their node ID.
    for slot in slots:
        if isinstance(slot, dict) and isinstance(slot.get("sourceNodeId"), str):
            slot["sourceNodeId"] = str(normalize_dsl_node_id(slot["sourceNodeId"]))


def _format_workflow_header(name: Any) -> str:
    title = " ".join(str(name).replace("\x00", "\\0").splitlines())
    # A coding declaration in the first comment can change Python's source encoding.
    title = re.sub(r"coding(?=[:=])", "coding ", title)
    return "# workflow: " + title


def _get_node_type(node: dict) -> str:
    node_type = node.get("type", "")
    if not node_type or node_type == "default":
        data = node.get("data", {})
        return data.get("nodeType", "")
    return node_type


def _config_literal(value: ast.AST) -> Any:
    """Read complete literals, preserving the standalone converter's dynamic fallback."""
    try:
        return ast.literal_eval(value)
    except (TypeError, ValueError):
        if isinstance(value, ast.List):
            return [item.value for item in value.elts if isinstance(item, ast.Constant)]
        if isinstance(value, ast.Dict):
            return {
                key.value: item.value
                for key, item in zip(value.keys, value.values)
                if isinstance(key, ast.Constant) and isinstance(item, ast.Constant)
            }
        return ast.dump(value)


def _get_defaults(node_def: dict) -> Dict[str, Any]:
    defaults = {}
    inp = node_def.get("input", {})
    for group in ("required", "optional"):
        for name, spec in inp.get(group, {}).items():
            if isinstance(spec, list) and len(spec) > 1 and isinstance(spec[1], dict):
                defaults[name] = spec[1].get("default")
    return defaults


class DslConverter:
    """Converts between xyflow JSON and Python DSL formats."""

    def __init__(self, node_info: Optional[Dict[str, Any]] = None):
        self.node_info = node_info or {}

    def _generate_var_name(self, node: dict, output_names: list, used_vars: set) -> str:
        return self._unique_name("n" + uuid.uuid4().hex[:7], used_vars)

    @staticmethod
    def _unique_name(base: str, used: set) -> str:
        if base not in used:
            used.add(base)
            return base
        i = 2
        while f"{base}_{i}" in used:
            i += 1
        used.add(f"{base}_{i}")
        return f"{base}_{i}"

    def to_python(self, workflow: dict) -> str:
        nodes = workflow.get("nodes", [])
        edges = workflow.get("edges", [])
        node_by_id = {n["id"]: n for n in nodes}

        validate_canvas_nodes(nodes, edges)
        sorted_ids = self._topo_sort(nodes, edges)

        used_vars = set()
        node_var = {}
        node_outputs = {}
        node_types = {}
        for nid in sorted_ids:
            node = node_by_id[nid]
            node_def = node.get("data", {}).get("nodeDefinition") or {}
            node_type = _require_dsl_identifier(_get_node_type(node), field="node type")
            node_types[nid] = node_type
            names = node_def.get("output_name", [])
            if not names and node_type in self.node_info:
                names = self.node_info[node_type].get("output_name", [])
            node_outputs[nid] = names
            node_var[nid] = self._generate_var_name(node, names, used_vars)

        incoming = defaultdict(dict)
        resolved_handles = defaultdict(dict)
        for e in edges:
            src, tgt = e["source"], e["target"]
            sh = _resolve_source_handle(e.get("sourceHandle", "0"), node_outputs[src])
            th = _require_dsl_identifier(e["targetHandle"], field="edge target handle")
            if node_types[tgt] == OUTPUT_NODE_TYPE:
                resolved_handles[tgt][th] = sh
            src_var = node_var[src]
            incoming[tgt][th] = f"{src_var}.{sh}"

        lines = [_format_workflow_header(workflow.get("name", ""))]
        for nid in sorted_ids:
            node = node_by_id[nid]
            data = node.get("data", {})
            node_type = node_types[nid]
            node_def = data.get("nodeDefinition") or {}
            defaults = _get_defaults(node_def) if node_def else {}
            config = data.get("config", {}) or {}
            conns = incoming.get(nid, {})

            if not node_def and node_type in self.node_info:
                defaults = _get_defaults(self.node_info[node_type])

            args = [f"id={self._to_literal(normalize_dsl_node_id(nid))}"]
            inp = node_def.get("input", {}) if node_def else {}
            if not inp and node_type in self.node_info:
                inp = self.node_info[node_type].get("input", {})
            ordered = list(inp.get("required", {})) + list(inp.get("optional", {}))
            for param in ordered:
                _require_dsl_identifier(param, field="node input")

            if node_type == OUTPUT_NODE_TYPE:
                # Result-page config contains previous values, never input bindings.
                slots = json.loads(json.dumps(data.get("endSlots", []), allow_nan=False))
                _normalize_output_source_ids(slots)
                for slot in slots:
                    if "sourceHandle" in slot:
                        slot["sourceHandle"] = resolved_handles[nid][slot["id"]]
                args.append(f"endSlots={slots!r}")
                if data.get("disabled"):
                    args.append("disabled=True")
                args.extend(f"{key}={ref}" for key, ref in conns.items())
            elif node_type == INPUT_NODE_TYPE:
                slots = json.loads(
                    json.dumps(data.get("primitiveSlots", []), allow_nan=False)
                )
                args.append(f"primitiveSlots={slots!r}")
                if data.get("disabled"):
                    args.append("disabled=True")
            elif not ordered:
                args.extend(f"{key}={ref}" for key, ref in conns.items())
                for k, v in config.items():
                    if k == "controlMode" or k in conns:
                        continue
                    _require_dsl_identifier(k, field="config parameter")
                    if v not in ("", None):
                        args.append(f"{k}={self._to_literal(v)}")
            else:
                for p in ordered:
                    if p in conns:
                        args.append(f"{p}={conns[p]}")
                    elif p in config:
                        val = config[p]
                        if val in ("", None):
                            continue
                        if defaults.get(p) is not None and defaults[p] == val:
                            continue
                        args.append(f"{p}={self._to_literal(val)}")

            lhs = node_var[nid]
            lines.append(f"{lhs} = {node_type}(" + ", ".join(args) + ")")

        return "\n".join(lines)

    @staticmethod
    def _normalise_indent(code: str) -> str:
        return "\n".join(line.lstrip() for line in code.splitlines())

    def from_python(self, code: str, name: str = "workflow") -> dict:
        return self.from_python_with_metadata(code, name=name)["workflow"]

    def from_python_with_metadata(self, code: str, name: str = "workflow") -> dict:
        try:
            tree = ast.parse(code)
        except IndentationError:
            # Accept indented snippets without stripping valid multiline strings.
            tree = ast.parse(self._normalise_indent(code))
        return self._from_ast(tree, name)

    def _from_ast(
        self, tree: ast.Module, name: str, literals: Optional[Dict[ast.keyword, Any]] = None
    ) -> dict:
        """Build the graph and line maps together, using any prechecked literal values."""
        submission = literals is not None
        literals = literals or {}
        node_line_map = {}
        nodes = []
        edges = []
        var_to_node = {}

        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            if not isinstance(node.value, ast.Call):
                continue

            call = node.value
            node_id = str(node.lineno)
            for kw in call.keywords:
                if kw.arg != "id":
                    continue
                if kw in literals:
                    node_id = literals[kw]
                    break
                if isinstance(kw.value, ast.Constant):
                    node_id = str(kw.value.value)
                    break
            node_line_map[node_id] = node.lineno
            node_type = self._get_call_func_name(call.func)
            if not node_type:
                continue

            var_name = None
            for t in node.targets:
                if isinstance(t, ast.Name):
                    var_name = t.id
                    break

            config = {}
            node_connections = {}

            for kw in call.keywords:
                param_name = kw.arg
                if param_name is None:
                    continue
                value = kw.value
                if kw in literals:
                    if param_name != "id":
                        config[param_name] = literals[kw]
                    continue
                if param_name == "id" and isinstance(value, ast.Constant):
                    node_id = str(value.value)
                    continue
                if isinstance(value, ast.Name):
                    if value.id in var_to_node:
                        src_id = var_to_node[value.id]
                        node_connections[param_name] = {
                            "node_id": src_id,
                            "output_name": value.id
                        }
                    else:
                        raise ValueError(f"Undefined variable '{value.id}' referenced by node '{node_type}' at line {node.lineno}, column {node.col_offset}")
                elif isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
                    if value.value.id in var_to_node:
                        node_connections[param_name] = {
                            "node_id": var_to_node[value.value.id],
                            "output_name": value.attr
                        }
                    else:
                        raise ValueError(f"Undefined variable '{value.value.id}' referenced by node '{node_type}' at line {node.lineno}, column {node.col_offset}")
                else:
                    config[param_name] = _config_literal(value)

            if var_name:
                var_to_node[var_name] = node_id

            for param_name, conn in node_connections.items():
                edges.append({
                    "source": conn["node_id"],
                    "target": node_id,
                    "sourceHandle": conn["output_name"],
                    "targetHandle": param_name
                })

            display_name = None
            if node_type in self.node_info:
                display_name = self.node_info[node_type].get("display_name")
            data = {
                "nodeType": node_type,
                "config": config,
            }
            if node_type == INPUT_NODE_TYPE:
                data["primitiveSlots"] = config.pop("primitiveSlots", [])
            elif node_type == OUTPUT_NODE_TYPE:
                data["endSlots"] = config.pop("endSlots", [])
                # Only submission pre-normalizes IDs. Standalone parsing keeps the source spelling.
                if submission:
                    _normalize_output_source_ids(data["endSlots"])
            if node_type in (INPUT_NODE_TYPE, OUTPUT_NODE_TYPE) and "disabled" in config:
                data["disabled"] = config.pop("disabled")
            if display_name:
                data["display_name"] = display_name
            nodes.append({
                "id": node_id,
                "data": data,
            })

        validate_canvas_nodes(nodes, edges)
        return {
            "workflow": {"name": name, "nodes": nodes, "edges": edges},
            "metadata": {
                "node_line_map": node_line_map,
                "line_node_map": {
                    str(line): node_id for node_id, line in node_line_map.items()
                },
            },
        }

    @staticmethod
    def _get_call_func_name(func) -> str:
        if isinstance(func, ast.Name):
            return func.id
        elif isinstance(func, ast.Attribute):
            return func.attr
        return ""

    def _generate_layout(self, nodes: list, edges: list) -> Dict[str, Dict[str, float]]:
        try:
            from pyromind_sdk.client.workflow.converter import LayoutGenerator
            lite_nodes = {}
            for node in nodes:
                nid = node["id"]
                lite_node = {"type": node["data"]["nodeType"], "inputs": {}}
                for edge in edges:
                    if edge["target"] == nid:
                        lite_node["inputs"][edge["targetHandle"]] = {
                            "node_id": edge["source"],
                            "output_name": edge["sourceHandle"]
                        }
                lite_nodes[nid] = lite_node
            gen = LayoutGenerator()
            raw = gen.generate_layout(lite_nodes)
            return {k: {"x": float(v[0]), "y": float(v[1])} for k, v in raw.items()}
        except ImportError:
            return {}

    def _topo_sort(self, nodes: list, edges: list) -> list:
        indeg = {n["id"]: 0 for n in nodes}
        adj = defaultdict(list)
        for e in edges:
            s, t = e["source"], e["target"]
            adj[s].append(t)
            indeg[t] += 1
        order_ref = {n["id"]: i for i, n in enumerate(nodes)}
        q = deque(sorted([nid for nid, d in indeg.items() if d == 0], key=lambda x: order_ref[x]))
        out = []
        while q:
            nid = q.popleft()
            out.append(nid)
            for nxt in sorted(adj[nid], key=lambda x: order_ref[x]):
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    q.append(nxt)
        if len(out) != len(nodes):
            raise ValueError("Cycle or dangling edge detected, cannot topo-sort")
        return out

    @staticmethod
    def _to_literal(v: Any) -> str:
        return json.dumps(v, ensure_ascii=False)
