# PyroMind SDK

Python SDK for the [PyroMind AI](https://pyromind.ai/) platform. It includes synchronous and asynchronous API clients, custom workflow-node tools, and **docker-rt**, a Docker-compatible interface for running containers on Kubernetes.

[简体中文](README.zh.md)

## Features

- Manage sandboxes, Studio workflows, JupyterLab instances, inference jobs, and EchoMind services through one API client.
- Use synchronous or asynchronous clients with typed Pydantic request and response models.
- Define, validate, and convert custom workflow nodes using Python or YAML.
- Run common Docker CLI workflows against Kubernetes through `docker-rt`.

## Project structure

```text
pyromind_sdk/
├── __init__.py                       # Public package exports
├── client/                           # Sync and async PyroMind API clients
│   ├── base.py / async_base.py       # HTTP clients, authentication, and errors
│   ├── client.py / async_client.py   # Unified client entry points
│   ├── sandbox.py / async_sandbox.py # Sandbox lifecycle, files, and execution
│   ├── studio.py / async_studio.py   # Studio workflows and custom nodes
│   ├── jupyterLab.py / async_jupyterlab.py # JupyterLab instances
│   ├── inference.py / async_inference.py   # Inference jobs
│   ├── echomind.py / async_echomind.py     # EchoMind jobs
│   ├── storage.py                    # Object storage client
│   ├── profile.py                    # User profile and SSH keys
│   ├── models.py                     # Pydantic request and response models
│   └── workflow/                     # Workflow validation and conversion
├── nodes/                            # Python and YAML custom-node tools
│   ├── yaml_loader.py / node_validator.py # YAML loading and validation
│   ├── python_to_yaml.py             # Static Python function to YAML conversion
│   ├── function_call_wrapper.py       # Python function node wrapper
│   ├── python_function_executor.py    # Python node execution helper
│   └── command_executor.py            # Command template rendering and execution
├── common/                           # Shared constants and helpers
├── docker_rt/                        # Docker Engine API facade for Kubernetes
│   ├── aio_server.py                 # Supported Docker Engine API daemon
│   ├── api/                          # FastAPI compatibility endpoints
│   ├── backend/                      # Sandbox, build, storage, and networking adapters
│   ├── builder-image/                # Kaniko builder image assets
│   ├── server.py / daemon.py         # CLI entry point and daemon management
│   ├── register_context.py            # Docker context switching and restoration
│   ├── install_wrapper.py             # User-local Docker wrapper installation
│   ├── watcher.py                    # Context restoration and stale staging cleanup
│   ├── tests/                        # docker-rt unit and API tests
│   └── README.md                     # Setup, configuration, and limitations
├── examples/
│   ├── nodes/                        # YAML nodes and helper scripts
│   └── openapi/                      # Sync, async, storage, and workflow examples
├── tests/
│   ├── pytest/                       # SDK unit and integration tests
│   └── test_yaml_nodes.py            # YAML-node validation helper
├── cli.py                            # Unified `pyromind` CLI
├── python_function_to_yaml_cli.py    # Python-to-YAML CLI
├── test_run_workflow_cli.py          # Workflow submission CLI
└── exec_stream.py                    # Streaming sandbox exec helpers
```

## Requirements

- Python 3.8 or later
- A PyroMind API key for platform API access
- Docker CLI and access to a PyroMind cluster when using `docker-rt`

## Installation

```bash
pip install pyromind-sdk
```

To install the current source checkout for development:

```bash
git clone https://github.com/pyromind/pyromind-sdk.git
cd pyromind-sdk
pip install -e .
```

## Quick start

Set your API key in the environment:

```bash
export PYROMIND_API_KEY="your-api-key"
```

Create a client and submit a Studio workflow:

```python
from pyromind_sdk import PyroMindAPIClient
from pyromind_sdk.client.models import TrainingTaskCreateRequest

with PyroMindAPIClient() as client:
    task = client.studio.create(
        TrainingTaskCreateRequest(
            name="my-workflow",
            workflow={
                "nodes": [...],
                "execution_argos": [{"out_id": "external-task-001"}],
            },
        )
    )
    print(task.task_id)
```

`PYROMIND_BASE_URL` optionally overrides the API endpoint. The default is `https://api-portal.pyromind.ai/api/v1`. The API key can also be passed as `PyroMindAPIClient(api_key="...")`.

## API clients

The synchronous client exposes these service clients:

| Attribute | Service |
| --- | --- |
| `client.sandboxes` | Sandbox lifecycle, commands, and file operations |
| `client.studio` | Training workflows and custom nodes |
| `client.jupyter` | JupyterLab instances |
| `client.inference` | Inference jobs |
| `client.echomind` | EchoMind instances |
| `client.evaluations` | Evaluation jobs, runs, ATIF results, and assets |
| `client.profile` | User profile and SSH keys |
| `client.storage` | Cross-cluster file-share tasks |

For asynchronous applications, use `PyroMindAsyncAPIClient`:

```python
import asyncio
from pyromind_sdk import PyroMindAsyncAPIClient

async def main():
    async with PyroMindAsyncAPIClient() as client:
        tasks = await client.studio.list()
        print(f"Found {len(tasks)} tasks")

asyncio.run(main())
```

On the async client, Jupyter is exposed as `client.instances`. Storage is provided by the separately constructed `StorageClient` in both sync and async applications. See the [API client guide](pyromind_sdk/client/README.md) for service methods, models, errors, and async API details.

### Client configuration

The client reads its API key from `PYROMIND_API_KEY`. You can set a non-default API endpoint with `PYROMIND_BASE_URL` and select a cluster with `PYROMIND_CLUSTER`. These values can also be passed to the client constructor. The synchronous client supports context manager usage so its resources are closed when the block exits.

```python
from pyromind_sdk import PyroMindAPIClient

with PyroMindAPIClient(
    api_key="your-api-key",
    base_url="https://api-portal.pyromind.ai/api/v1",
    cluster="us-west-1",
) as client:
    sandboxes = client.sandboxes.list()
```

### Cluster GPUs

`get_gpu_info()` lists the GPU products for the current cluster and whether each is available. The response includes `name`, `display_name`, `memory`, `disable`, `status`, and `available`. `status="exhausted"` means the GPU is sold out; `disable=true` means the product is not enabled in this region.
`available` is true only for `sufficient` / `moderate` / `critical` statuses on enabled products. A missing or `unknown` status is treated as unavailable so callers do not select a GPU whose capacity could not be verified.

When passing a GPU to an evaluation workflow, use `display_name` for `extra_params.gpu_product` (for example `NVIDIA-H100-NVL`); `name` is the short resource value (for example `H100`).

```python
gpus = client.get_gpu_info()
available = client.get_gpu_info(available_only=True)
for gpu in available:
    print(gpu.name, gpu.display_name, gpu.memory, gpu.status)
```

The async client exposes the same method:

```python
gpus = await client.get_gpu_info(available_only=True)
```

### Cluster models

`get_models()` lists the model identifiers available in the current cluster. The values match the options offered by the Studio **Clone Model** node (for example `Qwen/Qwen3-0.6B`), and the cluster middleware derives them from that cluster's template storage. The result is scoped by the client's `cluster` / `X-Cluster` like every other API call.

See [Query cluster models](docs/sdk-models.md) for the full contract, data source, and troubleshooting.

```python
models = client.get_models()
for model in models:
    print(model)
```

The async client exposes the same method:

```python
models = await client.get_models()
```

### Storage client

`StorageClient` is constructed separately from `PyroMindAPIClient` and provides file and object-storage operations such as listing, uploading, downloading, and checking files. See the [API client guide](pyromind_sdk/client/README.md#storage-operations) for configuration and examples.

### Service API index

The following tables are a complete index of the public service methods. Request and response types are defined in `pyromind_sdk.client.models`; use the [API client guide](pyromind_sdk/client/README.md) for parameter-level examples.

### Sandbox (`client.sandboxes`)

| Method | Purpose |
| --- | --- |
| `list()` / `list_page()` | List sandboxes, optionally with pagination and filters. |
| `create()` / `create_and_wait()` | Create a sandbox, optionally waiting for a target state. |
| `get_sandbox()` | Get a sandbox by ID. |
| `get_internal_ip()` / `get_internal_ips()` | Get one or more cluster-internal IP addresses. |
| `wait_for_sandbox_status()` | Wait until a sandbox reaches a target status. |
| `update()` / `pause()` / `resume()` / `delete()` | Change configuration or manage lifecycle. |
| `create_snapshot()` / `list_snapshots()` / `get_snapshot()` | Agent only: trigger a snapshot (returns `Suspended`), list tags, or get one tag. |
| `exec_command()` / `exec_command_stream()` | Run a command once or consume streamed stdout, stderr, and exit chunks. Defaults to the rift data plane; on an unreachable rift it falls back to the middleware exec-stream silently and logs one WARNING. The response/exit chunk carries `channel` and `fallback_reason`. |
| `read_file()` / `write_file()` / `delete_file()` | Read, upload, or remove files in a sandbox. |
| `execute_action()` / `execute_batch_actions()` / `get_vnc()` | Async client only: desktop actions and VNC connection information. |

### Read-only diagnostics (`client.agent`)

Requires a platform with Agent support. Use a platform credential and select a cluster. The model key stays on the Agent server. Submitting returns a run immediately. Both clients support the same operations, with `await` on the async client.

| Method | Purpose |
| --- | --- |
| `diagnose_studio()` | Check task progress, or supply the node code to investigate a failure. |
| `diagnose_instance()` | Explain startup problems for JupyterLab, Sandbox or Inference. |
| `diagnose_chat()` | Describe a single failed chat attempt using a sanitized error summary. Omit chat content and credentials. |
| `get_run()` / `wait_run()` | Fetch one snapshot or poll until completion or failure. |
| `subscribe_recheck()` / `list_reminders()` / `cancel_recheck()` | Subscribe to Studio checks, review the latest progress or evaluation retest, and stop future checks. Background checks do not submit jobs or invoke the model. |
| `follow_up()` / `recheck()` | Ask about prior evidence or request fresh observations in the same conversation. |
| `list_messages()` | Read conversation history without calling the model again. |

Keep the error summary consistent for a given chat attempt. For a confirmed parameter error, include the parameter name and violation type. Omit the parameter value and raw error message. After a network or streaming interruption, check the result and usage before retrying. Use a new attempt ID for each new chat request.

To retry a submission after a lost response, reuse its original `request_id` with identical input. On `AgentRunTimeout`, resume with `get_run(error.run_id)`. The configured HTTP timeout applies to each request. Follow-ups and rechecks start new runs and can incur model usage.

```python
from pyromind_sdk import PyroMindAPIClient

with PyroMindAPIClient() as client:
    job = client.agent.diagnose_studio("42", node_code="10")
    result = client.agent.wait_run(job)
    if result["status"] == "completed":
        print(result["message"]["text"])
    else:
        print(result["failure_code"])
```

### Studio (`client.studio`)

| Method | Purpose |
| --- | --- |
| `list()` / `create()` / `get_job()` / `get_task()` | List, create, and inspect training tasks. |
| `submit_dsl(dsl, *, name, out_id=None)` | Convert Python DSL source in memory and submit it as a Studio task. |
| `list_tasks_by_out_id(out_id, limit=20, cursor=None)` | List the current user's matching tasks in descending task ID order. |
| `stop()` / `delete()` | Stop or remove a task. |
| `get_node(task_id, node_code)` | Read one node's saved inputs, outputs, status, and error by its public code. |
| `get_node_output()` / `get_node_logs()` / `scroll_node_logs()` / `get_node_info()` / `reload_nodes()` | Inspect task logs, outputs, and available node definitions. |
| `create_node()` / `delete_node_by_name()` / `move_node()` | Manage custom node definitions. |
| `run_with_params()` | Run a stored workflow with supplied primitive-node values. |
| `export_node_outputs()` | Export outputs for selected workflow nodes. |
| `wait_for_task_completion()` / `create_and_wait()` | Wait for completion, optionally from task creation onward. |

`get_task()` and `get_job()` return workflow outputs, node results, `out_id`, and workflow metadata. The async client supports the same methods with `await`.

Once the workflow's `OutputNode` succeeds, `task.outputs` contains its saved parameter list, even if another branch is running or failed. An explicit empty list stays `[]`. The value is `None` if there is no output node, the node has yet to succeed, no parameters were saved, or the cluster omits the field.

Task and node result details use the same fields as decoded Kafka events. Each `input` or `outputs` entry has `name`, `value`, and `truncated`. Each `error` entry has `message` and `truncated`. The HTTP API returns these as JSON. The SDK also reads error objects and `size_bytes` from earlier responses. Use `model_dump(exclude_unset=True)` to serialize only the fields returned by the API.

```python
task = client.studio.get_task(task_id)
for output in task.outputs or []:
    print(output.name, output.value, output.truncated)

result = client.studio.get_node(task_id, node_code="Raw/Code")
for output in result.node.outputs or []:
    print(output.name, output.value)
if isinstance(result.node.error, list):
    for error in result.node.error:
        print(error.message)
```

For an external ID, `list_tasks_by_out_id()` returns `items` and `next_cursor`. Pass the cursor to fetch the next page. A null cursor marks the last page. The page size is 1–100. The same external ID may match several tasks.

Pass `out_id` and `metadata` inside `workflow.execution_argos` with `create()`, or in the request's `execution_argos` with `run_with_params()`. Both sync and async clients use the same request models.

```python
from pyromind_sdk.client.models import TrainingTaskCreateRequest, WorkflowRunRequest

submission = {"out_id": "agent#run", "metadata": {"run": "r42"}}
create_request = TrainingTaskCreateRequest(
    name="train",
    workflow={
        **workflow,
        "execution_argos": [submission, *(workflow.get("execution_argos") or [])],
    },
)
run_request = WorkflowRunRequest(workflow_name="train", execution_argos=[submission])
```

Each workflow may contain up to one `InputNode` and one `OutputNode`. Disabled nodes count toward their respective limits. Each output name (`endSlots[].name`) must be unique after trimming and contain 1–64 characters from `A-Z`, `a-z`, `0-9`, `_`, and `-`.

`OutputNode` must be active in the submitting user's Studio node library, even when it has no connections. The server checks activation on submission. `InputNode` and `PrimitiveNode` supply local values and require no activation.

The DSL uses each slot ID (`primitiveSlots[].id` or `endSlots[].id`) directly. IDs must be unique within a node and match the ASCII pattern `^[A-Za-z_][A-Za-z0-9_]*$`. Python keywords and `id`, `disabled`, `primitiveSlots`, `endSlots`, `origin` and `__debug__` are reserved. If you rename `e-1` to `e_1`, update the corresponding `targetHandle` or DSL argument. For an input slot, update `sourceHandle` or the DSL attribute. The output name may still be `model-path`.

Each output slot requires exactly one connection from an executable upstream node. `OutputNode` cannot have outgoing edges. If a slot specifies `sourceNodeId` or `sourceHandle`, it must match the connection. A node with no slots can run without connections. DSL export and submission normalize leading zeros in both node IDs and slot references.

Both sync and async clients check node counts, slot IDs, output names and output connections before submission. On validation failure, `create()` raises `ValueError` and `submit_dsl()` raises `DslSubmissionValidationError`. The DSL report uses `DUPLICATE_INPUT_NODE` or `DUPLICATE_OUTPUT_NODE` with the source lines of the first two conflicting declarations, or `INVALID_INPUT_SLOT` or `INVALID_OUTPUT_SLOT` for an invalid slot.

Pass Python DSL source directly to `submit_dsl()`. It returns the same `TrainingTaskCreateResponse` as `create()`. The async client uses the same parameters with `await`. Source locations stay in memory for this submission's validation report.

The SDK passes a custom `out_id` of 1–255 characters unchanged. If you omit it or pass `None` or `""`, the SDK generates a fresh `sdk-dsl:<UUIDv4>` for each submission.

```python
from pyromind_sdk import DslSubmissionUnknownError, DslSubmissionValidationError

try:
    task = client.studio.submit_dsl(dsl_source, name="train", out_id="agent#run")
except DslSubmissionValidationError as exc:
    validation = exc.report.model_dump()
except DslSubmissionUnknownError as exc:
    candidates = client.studio.list_tasks_by_out_id(exc.out_id)
```

The validation report's `stage` distinguishes local DSL errors from platform validation errors. If Studio returns the ID of a task it created before validation failed, use `client.studio.get_task(exc.report.task_id)` to inspect the failed task. The ID is `None` for local validation errors or when the platform omits it.

When a structured platform error identifies a node in the submitted DSL, the report includes its `node_code`, `dsl_variable`, and `dsl_line`. It also preserves the platform issue code, message, and parameter name when supplied. A legacy summary is reported at workflow scope. If submission acceptance is unknown, follow pagination and confirm the original task with the same client and cluster before considering another submission.

Decode a workflow or node Kafka event locally by passing the record value as JSON bytes, a JSON string, or a dictionary.

```python
from pyromind_sdk import decode_workflow_event

event = decode_workflow_event(record.value)
```

The decoder restores `gzip+base64` result fields. Workflow and node `error` fields decode into arrays of entries with `message` and `truncated`. Historical messages can still decode into error objects or carry a separate zlib+Base64 `data.error_msg`. Kafka `input` and `outputs` entries provide `name`, `value`, and `truncated`. The decoder preserves `size_bytes` when present in older Kafka records.

If a terminal workflow event exceeds 512 KiB, the platform omits `input` and `outputs` fields in `data.nodes[]` in descending order of compressed size. It omits `data.outputs` only if the event still exceeds the limit. The decoder preserves `null` and `"[Omit]"`. If `data.outputs` is `"[Omit]"`, use `client.studio.get_task(task_id).outputs` to read saved workflow outputs. Use `get_node()` for individual node parameters. Values truncated in storage still appear as `"[Omit]"`.

Malformed compressed payloads raise `ValueError` with the field path. Use `max_decoded_bytes` to set the total decompression limit, which defaults to 16 MiB.

### JupyterLab (`client.jupyter`)

| Method | Purpose |
| --- | --- |
| `list()` / `list_page()` | List JupyterLab instances. |
| `create()` / `get_instance()` / `update()` / `delete()` | Create and manage an instance. |
| `get_internal_ip()` | Get the instance's cluster-internal IP address. |
| `pause()` / `resume()` | Suspend or resume an instance. |

The async client exposes this service as `client.instances`.

### Inference (`client.inference`)

| Method | Purpose |
| --- | --- |
| `list()` / `list_page()` | List inference jobs. |
| `create()` / `get_job()` / `update()` / `delete()` | Create and manage jobs. |
| `get_internal_ip()` | Get a job's cluster-internal IP address. |
| `pause()` / `resume()` | Suspend or resume a job; `resume()` is currently sync-client only. |
| `get_framework()` / `get_inf_image()` | Discover supported frameworks and their available images. |

### EchoMind (`client.echomind`)

| Method | Purpose |
| --- | --- |
| `list()` / `list_page()` | List EchoMind jobs. |
| `create()` / `get_job()` / `update()` / `delete()` | Create and manage jobs. |
| `get_internal_ip()` | Get a job's cluster-internal IP address. |
| `pause()` / `resume()` | Suspend or resume a job. |

### Evaluation (`client.evaluations`)

| Method | Purpose |
| --- | --- |
| `list_scripts()` / `list_workflows()` / `list_workflow_nodes()` | Discover built-in scripts, saved workflows, and the executable nodes of one workflow. |
| `list_jobs()` / `create_job()` / `get_job()` / `update_job()` / `delete_job()` | Create and manage evaluation jobs. |
| `create_run()` / `list_runs()` / `get_run()` / `wait_run()` / `stop_run()` / `delete_run()` | Submit, poll, wait for, stop, and delete runs. |
| `read_atif()` / `read_atifs()` | Read one ATIF document (the first when a run produced several) or every ATIF of a run. |
| `read_asset()` | Read a file stored next to the run's ATIF or at an absolute `/workspace/...` path, such as images referenced by the trajectory. |

Both clients expose this service as `client.evaluations`. `wait_run()` raises `EvaluationRunTimeout` (importable from `pyromind_sdk`) when the run is still active at the deadline. Business errors come back as HTTP 400; branch on `PyroMindAPIError.error_code` (`"404"`, `"409"`, `"413"`, ...) rather than `status_code`.

### File share API (`client.storage`)

| Method | Purpose |
| --- | --- |
| `list()` / `list_page()` | List file-share tasks, optionally paged. |
| `submit()` | Submit a cross-cluster file-share task. |
| `cancel()` | Cancel a pending share task. |
| `clear_finished()` | Clear finished tasks from the task list. |
| `delete()` | Hide terminal tasks from the current user's list. |

Both clients expose this service as `client.storage`.

### Profile (`client.profile`)

| Method | Purpose |
| --- | --- |
| `get_user_info()` | Get account information, optionally including credit information. |
| `get_user_clusters()` | List the cluster codes enabled for the account. |
| `get_access_key()` / `get_storage_info()` | Get an access key or storage credentials. |
| `add_key()` / `list_keys()` | Add and list SSH public keys. |
| `get_user_clusters()` | List the cluster codes enabled for the signed-in account. |

### Storage API (`client.storage_api`)

| Method | Purpose |
| --- | --- |
| `file_shares` / `shares` | Access same-cluster file share tasks. |
| `transfers` / `transfer` | Access cross-cluster file transfer tasks. |
| `submit()` / `list_page()` / `list()` | Submit and list cross-cluster transfers. |
| `cancel()` / `delete()` / `clear_finished()` | Cancel, delete, or clear finished transfers. |

`ProfileClient` is available only on the synchronous top-level client.

### Storage API (`client.storage_api`)

| Method | Purpose |
| --- | --- |
| `file_shares` / `shares` | Access same-cluster file share tasks. |
| `transfers` / `transfer` | Access cross-cluster file transfer tasks. |
| `submit()` / `list_page()` / `list()` | Submit and list cross-cluster transfers. |
| `cancel()` / `delete()` / `clear_finished()` | Cancel, delete, or clear finished transfers. |

### Storage (`StorageClient`)

| Method | Purpose |
| --- | --- |
| `list_files()` / `file_exists()` | List objects and check whether one exists. |
| `upload_file()` / `upload_folder()` | Upload one file or a directory tree. |
| `download_file()` / `download_folder()` | Download one file or a directory tree. |
| `delete_file()` / `delete_folder()` | Remove one object or a directory prefix. |
| `close()` | Release the underlying storage client. |

## Docker CLI on Kubernetes (`docker-rt`)

The SDK also packages `docker-rt`, a Docker Engine API-compatible service that translates supported Docker CLI requests into Kubernetes-backed PyroMind sandbox operations. This is useful when existing tools expect to call `docker` but the workloads should run on a Kubernetes cluster.

After installing `pyromind-sdk`, configure the platform credentials and target cluster, then start the daemon:

```bash
export PYROMIND_API_KEY="your-api-key"
export PYROMIND_CLUSTER="us-west-1"

docker-rt
```

In another terminal, register the local Docker context and use the Docker CLI as usual:

```bash
docker-rt-context
docker version
docker run -d --name demo busybox:1.36 sleep 300
docker ps
docker exec demo echo hello
docker rm -f demo
```

`docker-rt-context` switches the Docker CLI to the `docker-rt` endpoint. The daemon requires the Docker CLI and access to the configured cluster. Common lifecycle and exec commands are supported; image builds and port forwarding have additional behavior and constraints. `docker logs`, `docker events`, `docker compose`, `docker buildx`, and `docker network` are all intercepted by the CLI wrapper with a clear message, and BuildKit is unavailable. For the full matrix and the reason behind each gap, see the dedicated [`docker-rt` documentation](pyromind_sdk/docker_rt/README.md).

### Command channel (rift)

`docker exec`, interactive `docker exec -it` and `docker attach` **default to**
the rift data plane; `docker cp` only has the rift channel. Pod Running is only a
prerequisite: the **platform injects `rift-client` when it creates the sandbox
Pod** (initContainer binary + per-sandbox token Secret), where it runs as PID 1
(`--supervise`) and execs the user process. `docker-rt` uploads nothing; it waits
until rift-client answers Ping and only then reports the container as
Running/Up. exec calls go through the **rift gateway** (WebSocket tunnel on 8082)
to the sandbox Service on port `7500` — this is not a runtime switch:

```text
docker exec              -> docker-rt -> rift gateway (auth) -> Service:7500 -> rift-client
docker exec  (unreachable) -> docker-rt -> middleware exec-stream / terminal (silent, WARNING log)
docker cp                -> docker-rt -> rift gateway (auth) -> Service:7500 -> rift-client
```

Requirements and behaviour:

- Set `DOCKER_RT_RIFT_GATEWAY` to a reachable gateway (or `PYROMIND_CLUSTER`,
  which resolves it from the SDK cluster map). Use
  `DOCKER_RT_RIFT_GATEWAY_TLS=true` for a public-CA TLS endpoint, or
  `DOCKER_RT_RIFT_GATEWAY_CA=/path/ca.pem` for a private CA. The gateway itself
  is configured with `RIFT_AUTH_URL` pointing at the platform authorizer.
  Without a gateway, exec falls back to the middleware channel; cp fails with
  `[RIFT_UNAVAILABLE]`.
- The rift-client Go sources and the injection image live in the standalone
  `rift-client` repo; the SDK ships only the Python gRPC stubs and the proto.
- `docker start` does not return until rift-client answers Ping
  (`DOCKER_RT_RIFT_PING_ATTEMPTS` × `DOCKER_RT_RIFT_PING_INTERVAL`); if the
  channel never comes up, start fails and the container is not reported as
  Running. A live channel is re-checked every
  `DOCKER_RT_RIFT_HEALTH_INTERVAL` seconds.
- Fallback is silent for the caller and never re-runs a command: if the exec
  request was already sent and the stream then breaks, the error is surfaced
  instead of switching transports. Every fallback logs one redacted WARNING
  (`reason=rift_not_ready` / `legacy_sandbox` / `rift_unavailable: ...`).
- Sandboxes created **before** platform-side injection have no rift-client and
  use the middleware channel (legacy fallback); `docker stop` + `docker start`
  resumes the Pod and the platform refreshes the token Secret on resume.
- The gateway compares the sandbox's per-sandbox rift password (from the
  platform `get_sandbox` detail, never the account access key) against the
  sandbox `Pipe` and forwards the same password as `x-rift-token`; the pod
  reads it from the mounted Secret file (`0444`, so non-root image users can
  read it too) and compares it in constant time. No public key, KV or signing
  is involved.
- Feishu alerts for an unreachable `rift-client` are emitted by the gateway
  (it counts consecutive failures per sandbox), not by the local daemon.

See [`pyromind_sdk/rift/README.md`](pyromind_sdk/rift/README.md)
for the full environment-variable table.

## Custom workflow nodes

The SDK can load node definitions from YAML and convert Python functions to node configuration. For example:

```python
from pyromind_sdk.nodes.python_to_yaml import python_function_to_yaml_config

def uppercase(text: str) -> str:
    return text.upper()

node_config = python_function_to_yaml_config(uppercase)
```

See [node SDK documentation](pyromind_sdk/README_CN.md) and the [examples](pyromind_sdk/examples/README.md) for YAML schemas, validation, and additional patterns.

## Workflow tools and CLI

The client workflow package validates and converts workflow payloads between standard and lightweight representations. Its public helpers include `validate_workflow`, `validate_standard_format`, `to_workflow_lite`, `to_workflow_standard`, `WorkflowLiteConverter`, and `LayoutGenerator`.

The `pyromind` command provides two user-facing tools:

| Command | Purpose |
| --- | --- |
| `pyromind python-to-yaml <file> <function> --node-name <name>` | Statically analyze a Python function and print or write a YAML node definition. |
| `pyromind docker-rt` | Start the Docker-compatible runtime described below. |

For example, write a node definition to a file:

```bash
pyromind python-to-yaml examples.py uppercase \
  --node-name UppercaseNode \
  --output uppercase_node.yaml
```

## Examples

- [API client examples](pyromind_sdk/examples/openapi/API_CLIENT_EXAMPLES.md)
- [Example directory guide](pyromind_sdk/examples/README.md)
- [Docker runtime guide](pyromind_sdk/docker_rt/README.md)

## Development

For local unit tests, follow the [CI unit-test workflow](.github/workflows/unit-tests.yml) for the Python version and dependency setup. Use its separate commands for the SDK and `docker-rt`, including the SDK test exclusions.

For integration tests, select specific cases and verify the Portal URL, target cluster, and credentials before running them. Some cases default to production and can create or delete cluster resources.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE).
