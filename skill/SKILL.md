---
name: pyromind-sdk
description: Use the PyroMind SDK to define nodes from YAML, convert and validate workflows (standard and lite formats), and integrate with the PyroMind platform. Use when working with PyroMind nodes, YAML node config, workflow conversion, workflow validation, "standard workflow", "lite workflow", "load_nodes_from_yaml", "to_workflow_lite", "to_workflow_standard", or when the user asks about PyroMind SDK usage.
---

# PyroMind SDK

Lightweight SDK for defining nodes from YAML and converting or validating PyroMind workflows.

## Setup

```bash
pip install pyromind-sdk
```

API docs: https://api-portal.pyromind.ai/api/v1/docs

Optional: clone repo for examples and CLI:

```bash
git clone https://github.com/PyroMind-Dynamics/pyromind-sdk.git
cd pyromind-sdk
pip install -e ".[dev]"
```

## Scripts

When run from repo root (e.g. after clone):

### Convert workflow (standard ↔ lite)

```bash
# Standard -> Lite
python skill/scripts/convert_workflow.py workflow.json workflow.lite.json

# Lite -> Standard
python skill/scripts/convert_workflow.py --to-standard workflow.lite.json output.json
```

### Validate workflow

```bash
# Auto-detect format
python skill/scripts/validate_workflow.py workflow.json
python skill/scripts/validate_workflow.py workflow.lite.json

# Force format
python skill/scripts/validate_workflow.py --format standard workflow.json
python skill/scripts/validate_workflow.py --format lite workflow.lite.json
```

### Round-trip health check

```bash
python skill/scripts/roundtrip_check.py workflow.json --output regenerated.json
```

### Inspect YAML nodes

```bash
python skill/scripts/inspect_yaml_node.py my_node.yaml
python skill/scripts/inspect_yaml_node.py my_node.yaml --json
```

### API examples (Jupyter / Inference / Sandbox)

```bash
python skill/scripts/api_examples.py --mode jupyter --name demo-jupyter --cpu 2 --memory 8

python skill/scripts/api_examples.py --mode inference \
  --name demo-inference \
  --model-path /workspace/models/qwen \
  --framework vllm \
  --cpu 4 --memory 16 --gpu 1 --gpu-card L40S

python skill/scripts/api_examples.py --mode sandbox --name demo-sandbox --cpu 2 --memory 4
```

Safety: this script checks same-name resources before create to avoid duplicate instances.
Use `--allow-duplicate` only when you intentionally want duplicate names.

### CRUD examples (create / update / delete)

```bash
python skill/scripts/crud_examples.py --mode jupyter \
  --name demo-jupyter --updated-name demo-jupyter-v2 \
  --cpu 2 --memory 4 --updated-cpu 4 --updated-memory 8

python skill/scripts/crud_examples.py --mode inference \
  --name demo-infer \
  --updated-name demo-infer-v2 \
  --model-path /workspace/models/qwen \
  --framework vllm \
  --cpu 4 --memory 16 --updated-cpu 8 --updated-memory 32 \
  --gpu 1 --gpu-card L40S

python skill/scripts/crud_examples.py --mode sandbox \
  --name demo-sandbox --updated-name demo-sandbox-v2 \
  --cpu 2 --memory 4 --updated-cpu 4 --updated-memory 8
```

Safety: this script verifies each create/update by calling `get_*` APIs, and checks duplicates before create.
Use `--allow-duplicate` only when you intentionally want duplicate names.

More script details: `skill/scripts/README.md`.

## Python API Quick Reference

### YAML nodes

```python
from pyromind_sdk import load_nodes_from_yaml, load_all_nodes_from_directory

# Load from file
nodes = load_nodes_from_yaml("my_node.yaml")
MyNode = nodes["MyNode"]

# Inspect
print(MyNode.DESCRIPTION)
print(MyNode.BASE_INPUT_TYPES())
```

### Workflow conversion and validation

```python
from pyromind_sdk.client.workflow import (
    to_workflow_lite,
    to_workflow_standard,
    validate_lite_format,
    validate_standard_format,
    WorkflowLiteConverter,
)

# Convert
lite = to_workflow_lite(standard_workflow)
standard = to_workflow_standard(lite_workflow)

# Validate (returns is_valid, errors)
is_valid, errors = validate_standard_format(standard_workflow)
is_valid, errors = validate_lite_format(lite_workflow)

# With node_info for stricter checks
is_valid, errors = validate_lite_format(lite_workflow, node_info=node_info)
```

### WorkflowLiteConverter (custom node_info)

```python
from pyromind_sdk.client.workflow import WorkflowLiteConverter

converter = WorkflowLiteConverter(node_info=node_info)
lite = converter.to_lite(standard_workflow)
standard = converter.to_standard(lite_workflow, original_workflow=original)
```

### Submit a Python DSL workflow

Pass the source text to `client.studio.submit_dsl(dsl_source, name="train", out_id="agent#run")`. It converts the DSL in memory and returns a `TrainingTaskCreateResponse` with `task_id`. Use the same parameters with `await` in async clients. Use your own `out_id` (1–255 characters) to associate a task with your session. Omitting it or passing `None` or `""` generates a new `sdk-dsl:<UUIDv4>` for each submission.

- On `DslSubmissionValidationError`, use `exc.report.model_dump()` for the stage and error code. When a structured platform issue identifies a node from this submission, the report includes its node code, DSL variable, and source line. A legacy error summary is reported at workflow scope.
- On `DslSubmissionUnknownError`, page through `client.studio.list_tasks_by_out_id(exc.out_id)` using the original account and cluster. Confirm the original task and execution status before another submission.
- Associate existing Kafka events with the authorised session using `task_id` or the original `out_id`. For a node status event, use `data.node_code` and `data.node.error`. For workflow events, read workflow errors from `data.error` and node errors from `data.nodes`.

For example, after decoding an authorised node event for `train`, fetch its logs only when needed.

```python
from pyromind_sdk import decode_workflow_event

event = decode_workflow_event(kafka_value)
if event["event_type"] == "training_node_status_changed":
    task_id = event["task_id"]
    node_code = event["data"]["node_code"]
    if node_code == "train":
        logs = client.studio.scroll_node_logs(task_id=task_id, node_id=node_code)
```

For numeric codes or codes containing `/`, find the exact `node_code` in the authorised task's `nodes` and use its database `node_id` if the match is unique. For a missing event, inspect the platform record with `get_task()` or `get_node()`.

### Platform API: Jupyter / Inference / Sandbox

```python
from pyromind_sdk import PyroMindAPIClient
from pyromind_sdk.client.models import (
    ResourceConfig,
    JupyterRequest,
    InferenceJobRequest,
    SandboxRequest,
    SandboxType,
)

# Auth from env also works: PYROMIND_API_KEY / PYROMIND_BASE_URL
client = PyroMindAPIClient(api_key="YOUR_API_KEY")

# --- Jupyter instance ---
jupyter = client.jupyter.create(
    JupyterRequest(
        name="demo-jupyter",
        resources=ResourceConfig(cpu="2", memory="8Gi"),
    )
)
print(jupyter.id, jupyter.url, jupyter.status)

# --- Inference job ---
job_id = client.inference.create(
    InferenceJobRequest(
        name="demo-inference",
        model_path="/workspace/models/qwen",
        inference_framework="vllm",
        resources=ResourceConfig(cpu="4", memory="16Gi", gpu="1", gpu_card="L40S"),
    )
)
job = client.inference.get_job(job_id)
print(job.id, job.status, job.endpoint_url)

# --- Sandbox ---
sandbox = client.sandboxes.create(
    SandboxRequest(
        sandbox_type=SandboxType.LINUX,  # API value: code
        resources=ResourceConfig(cpu="2", memory="4Gi"),
        name="demo-sandbox",
    )
)
vnc = client.sandboxes.get_vnc(sandbox.id)
print(sandbox.id, sandbox.status, vnc.get("web_vnc_url"))

client.close()
```

### ResourceConfig field reference

`ResourceConfig` is used by all three resource types (Jupyter, Inference, Sandbox):

| Field | Type | Required | Description | Example |
|-------|------|----------|-------------|---------|
| `cpu` | int \| float \| str | Yes | Number of CPU cores; custom sandboxes accept one decimal place | `2`, `0.1`, `"4"` |
| `memory` | int \| float \| str | Yes | Memory in Gi; numeric values auto-append `"Gi"`, and sandboxes accept one decimal place | `8` → `"8Gi"`, `0.2` → `"0.2Gi"`, `"16Gi"` |
| `gpu` | int \| str | Inference only | Number of GPUs | `1`, `"2"` |
| `gpu_card` | str | Inference only | GPU card model | `"L40S"`, `"H100"` |

```python
# Jupyter / Sandbox — CPU + memory only
ResourceConfig(cpu="2", memory="8Gi")

# Inference — CPU + memory + GPU required
ResourceConfig(cpu="4", memory="16Gi", gpu="1", gpu_card="L40S")
```

> The validators also accept plain numeric values as a shorthand: `cpu=2` → `"2"`, `memory=0.2` → `"0.2Gi"`, `gpu=1` → `"1"`.

### ⚠️ Instance Management Best Practices

#### 1. Pause before delete

Deleting a Running instance returns `400 Bad Request`. Always pause first:

```python
import time

# Step 1: pause the instance
client.jupyter.pause("jp-xxx")

# Step 2: wait for the pause to complete
time.sleep(10)

# Step 3: delete
client.jupyter.delete("jp-xxx")
```

#### 2. Bulk cleanup (keep a specific instance)

`client.jupyter.list()` returns `List[JupyterResponse]` — access fields via attributes (`.id`, `.name`, `.status`), not dict keys.

```python
import time

instances = client.jupyter.list()  # List[JupyterResponse]

keep_id = "jp-0b8e936dc9d7"
to_delete = [inst.id for inst in instances if inst.id != keep_id]

for inst_id in to_delete:
    client.jupyter.pause(inst_id)

time.sleep(10)

for inst_id in to_delete:
    client.jupyter.delete(inst_id)
```

#### 3. JupyterLabClient methods

```python
instances = client.jupyter.list()           # List[JupyterResponse]
detail    = client.jupyter.get_instance("jp-xxx")  # JupyterResponse
client.jupyter.pause("jp-xxx")             # Running → Paused
client.jupyter.resume("jp-xxx")            # Paused  → Running
client.jupyter.delete("jp-xxx")            # must be Paused first
```

#### 4. Status check

```python
instances = client.jupyter.list()  # List[JupyterResponse]
for inst in instances:
    print(f"{inst.id}: {inst.status}")  # Running, Paused, Stopped, etc.
```

## YAML node format

- **parameters**: List of inputs/outputs. Use `type: "input"` or `type: "output"`, `required_type: "required"` or `"optional"` for inputs, `dtype` (e.g. STRING, INT, MODEL).
- **base_class**: e.g. `PodExecutionNode`, `GpuPodExecutionNode`, `JupyterLabPodExecutionNode`, `EndpointNode`.
- **Python function nodes**: Set `python_code: "path/to/file.py"` and `function_name: "my_func"`.

Example minimal node:

```yaml
name: MyNode
description: "My custom node"
category: "Custom"
base_class: PodExecutionNode
command_template: ["sh", "-c", "echo hello"]
parameters:
  - name: output
    dtype: "STRING"
    type: "output"
```

## Workflow formats

| Format   | Use case              | Structure |
|----------|------------------------|-----------|
| Xyflow   | Platform/UI, API submit | `nodes` (list, each with `data.nodeType` and `data.config`), `edges` (named `sourceHandle` and `targetHandle`) |
| Lite     | Editing, AI, readability | `nodes` as `{name: {type, inputs, outputs, index}}`; connections in `inputs` as `{node_id, output_name}` |

Rules: In Xyflow, direct input values belong in `data.config`; connected inputs use named `edges`. Node IDs are preserved by `workflow_lite` in each node's `index` field.

## Integration notes

- To submit a workflow via API, convert lite → Xyflow with `to_workflow_standard(lite)` then send the result.
- For strict validation (required params, types, options), pass `node_info` from your platform API to `validate_lite_format` / `validate_standard_format` and use `WorkflowLiteConverter(node_info=node_info)` for round-trip.
- Examples and more workflow samples: `pyromind_sdk/examples/openapi/workflows/`.

## More detail

- Imports and format summary: [reference.md](reference.md)
