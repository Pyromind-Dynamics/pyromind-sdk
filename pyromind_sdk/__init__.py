"""
PyroMind Node SDK

A lightweight SDK stub for local development and testing of third-party nodes
without the full platform codebase (without `app.models.nodes`).

In the real platform runtime environment, nodes should prioritize importing
base classes from `app.models.nodes`.
"""
from importlib.metadata import PackageNotFoundError, version as _distribution_version

try:
    # 版本唯一来源是打包元数据（pyproject.toml）；源码树未安装时给可识别的占位值。
    __version__ = _distribution_version("pyromind-sdk")
except PackageNotFoundError:
    __version__ = "0.0.0+unknown"

# Export YAML nodes functionality
from .nodes import (
    load_nodes_from_yaml,
    load_all_nodes_from_directory,
    create_node_class_from_yaml,
    convert_node_class_to_yaml,
    yaml_to_node_class,
    python_function_to_yaml,
    PythonToYamlService,
    python_to_yaml_service,
    FunctionInfo,
    YamlConfig,
    ParameterValidation,
    validate_parameter_name,
    validate_class_name,
    validate_resource_limits,
    validate_file_path,
    validate_command_template,
    parse_input_type,
    parse_parameters,
)
# from .common.constants import (
#     MAX_YAML_FILE_SIZE,
#     MAX_PARAMETER_COUNT,
#     MAX_PARAMETER_NAME_LENGTH,
#     MAX_CLASS_NAME_LENGTH,
#     MAX_COMMAND_TEMPLATE_LENGTH,
#     ALLOWED_DTYPES,
#     MIN_MEMORY_LIMIT,
#     MAX_MEMORY_LIMIT,
#     MIN_CPU_LIMIT,
#     MAX_CPU_LIMIT,
#     MIN_GPU_COUNT,
#     MAX_GPU_COUNT,
#     PYTHON_KEYWORDS,
#     MAX_DIRECTORY_FILES,
# )

# Export API client functionality
from .client import (
    PyroMindClient,
    PyroMindAPIError,
    SandboxClient,
    JupyterLabClient,
    InferenceClient,
    StudioClient,
    AgentClient,
    AgentRunTimeout,
    AsyncAgentClient,
    StorageClient,
    PyroMindAPIClient,
    EchoMindClient,
    EvaluationClient,
    EvaluationAsset,
    EvaluationJobCreateRequest,
    EvaluationRunTimeout,
    ProfileClient,
    StorageAPIClient,
    # Async clients
    PyroMindAsyncClient,
    PyroMindAsyncAPIError,
    AsyncSandboxClient,
    AsyncJupyterLabClient,
    AsyncInferenceClient,
    AsyncStudioClient,
    AsyncEchoMindClient,
    AsyncEvaluationClient,
    AsyncStorageAPIClient,
    PyroMindAsyncAPIClient,
)

from .client._dsl_submission import (
    DslSubmissionUnknownError,
    DslSubmissionValidationError,
)

# Export models
from .client.models import (
    ApiMode,
    ExecutionMode,
    EchoMindJobRequest,
    EchoMindJobResponse,
    GpuInfo,
    InternalIPResponse,
    ResourceConfig,
    VolumeMount,
    PortMapping,
    TransferRequest,
    TransferLocation,
    TransferTask,
    TransferPage,
    TransferListQuery,
    TransferCreateResponse,
    TransferActionResponse,
    TransferClearResponse,
    SandboxExecStreamChunk,
    TrainingTaskNodeResponse,
    TrainingTaskPage,
    TrainingTaskSummary,
)

# Export workflow functionality
from .client.workflow import (
    WorkflowLiteConverter,
    LayoutGenerator,
    decode_workflow_event,
    to_workflow_lite,
    to_workflow_standard,
    validate_standard_format,
)

# Export command executor utilities
from .nodes import (
    extract_placeholders,
    replace_template,
)

__all__ = [
    "__version__",
    # YAML nodes functionality
    "load_nodes_from_yaml",
    "load_all_nodes_from_directory",
    "create_node_class_from_yaml",
    "convert_node_class_to_yaml",
    "yaml_to_node_class",
    "python_function_to_yaml",
    "PythonToYamlService",
    "python_to_yaml_service",
    "FunctionInfo",
    "YamlConfig",
    "ParameterValidation",
    "validate_parameter_name",
    "validate_class_name",
    "validate_resource_limits",
    "validate_file_path",
    "validate_command_template",
    "parse_input_type",
    "parse_parameters",
    # # Constants
    # "MAX_YAML_FILE_SIZE",
    # "MAX_PARAMETER_COUNT",
    # "MAX_PARAMETER_NAME_LENGTH",
    # "MAX_CLASS_NAME_LENGTH",
    # "MAX_COMMAND_TEMPLATE_LENGTH",
    # "ALLOWED_DTYPES",
    # "MIN_MEMORY_LIMIT",
    # "MAX_MEMORY_LIMIT",
    # "MIN_CPU_LIMIT",
    # "MAX_CPU_LIMIT",
    # "MIN_GPU_COUNT",
    # "MAX_GPU_COUNT",
    # "PYTHON_KEYWORDS",
    # "MAX_DIRECTORY_FILES",
    # API client functionality
    "PyroMindClient",
    "PyroMindAPIError",
    "SandboxClient",
    "JupyterLabClient",
    "InferenceClient",
    "StudioClient",
    "AgentClient",
    "AgentRunTimeout",
    "AsyncAgentClient",
    "StorageClient",
    "PyroMindAPIClient",
    "EchoMindClient",
    "EvaluationClient",
    "EvaluationAsset",
    "EvaluationJobCreateRequest",
    "EvaluationRunTimeout",
    "ProfileClient",
    "StorageAPIClient",
    # Async clients
    "PyroMindAsyncClient",
    "PyroMindAsyncAPIError",
    "AsyncSandboxClient",
    "AsyncJupyterLabClient",
    "AsyncInferenceClient",
    "AsyncStudioClient",
    "AsyncEchoMindClient",
    "AsyncEvaluationClient",
    "AsyncStorageAPIClient",
    "PyroMindAsyncAPIClient",
    # Models
    "ApiMode",
    "ExecutionMode",
    "EchoMindJobRequest",
    "EchoMindJobResponse",
    "GpuInfo",
    "InternalIPResponse",
    "ResourceConfig",
    "VolumeMount",
    "PortMapping",
    "SandboxExecStreamChunk",
    "TrainingTaskNodeResponse",
    "TrainingTaskPage",
    "TrainingTaskSummary",
    "DslSubmissionUnknownError",
    "DslSubmissionValidationError",
    "TransferRequest",
    "TransferLocation",
    "TransferTask",
    "TransferPage",
    "TransferListQuery",
    "TransferCreateResponse",
    "TransferActionResponse",
    "TransferClearResponse",
    # Workflow functionality
    "WorkflowLiteConverter",
    "LayoutGenerator",
    "decode_workflow_event",
    "to_workflow_lite",
    "to_workflow_standard",
    "validate_standard_format",
    # Command executor
    "extract_placeholders",
    "replace_template",
]
