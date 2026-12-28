"""Node types shared by converters, graph validation and the workflow engine."""

PRIMITIVE_NODE_TYPE = "PrimitiveNode"
INPUT_NODE_TYPE = "InputNode"
OUTPUT_NODE_TYPE = "OutputNode"

# 只有本地值节点会在执行前内联，无需查询用户节点库。
LOCAL_VALUE_NODE_TYPES = frozenset({PRIMITIVE_NODE_TYPE, INPUT_NODE_TYPE})

# Cardinality is independent of library lookup and valid edge sources.
SINGLETON_NODE_ISSUES = {
    INPUT_NODE_TYPE: "DUPLICATE_INPUT_NODE",
    OUTPUT_NODE_TYPE: "DUPLICATE_OUTPUT_NODE",
}
