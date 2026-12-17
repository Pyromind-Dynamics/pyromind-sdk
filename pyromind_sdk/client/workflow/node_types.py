"""Node types shared by converters, graph validation and the workflow engine."""

PRIMITIVE_NODE_TYPE = "PrimitiveNode"
INPUT_NODE_TYPE = "InputNode"
OUTPUT_NODE_TYPE = "OutputNode"

# Local values are inlined. OutputNode executes, but also has no library entry.
LOCAL_VALUE_NODE_TYPES = frozenset({PRIMITIVE_NODE_TYPE, INPUT_NODE_TYPE})
SPECIAL_NODE_TYPES = LOCAL_VALUE_NODE_TYPES | {OUTPUT_NODE_TYPE}

# Cardinality is independent of library lookup and valid edge sources.
SINGLETON_NODE_ISSUES = {
    INPUT_NODE_TYPE: "DUPLICATE_INPUT_NODE",
    OUTPUT_NODE_TYPE: "DUPLICATE_OUTPUT_NODE",
}
