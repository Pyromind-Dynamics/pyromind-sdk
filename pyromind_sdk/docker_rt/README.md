# docker-rt (PyroMind edition)

[简体中文](README.zh.md)

`docker-rt` ships with `pyromind-sdk`. It maps requests from the local Docker CLI onto PyroMind sandboxes in the cluster you select, so Docker-based tools run on PyroMind without code changes.

> This document covers only what is **specific to PyroMind**. For the exact parameters and usage of the official Docker commands, refer to the official documentation [Docker CLI](https://docs.docker.com/reference/cli/docker/).

## Quick start

Prerequisites: the Docker CLI must be installed and available on `PATH`. Local Kubernetes credentials are not required.

```bash
pip install pyromind-sdk

export PYROMIND_API_KEY="your-api-key"
export PYROMIND_CLUSTER="<your enabled cluster>"
```

Selectable clusters are the ones already enabled for your account — refer to the platform for the exact list. The API key and cluster can also be entered interactively on first start.

```bash
docker-rt              # foreground
docker-rt --daemon     # background
```

On startup the service switches the Docker CLI to the `docker-rt` context and restores the previous context on exit. Run `docker-rt --help` for all service management commands.

## Command support

docker-rt exists so that tools written for Docker keep working unchanged. The only test of whether a command works is whether the Engine API request it sends can be mapped onto creating, executing in, or reading files from a sandbox.

### Supported

| Area | Commands | Notes |
| --- | --- | --- |
| System | `version`, `info`, `ps`, `inspect` | `inspect` returns the Docker shape by default; `DOCKER_RT_INSPECT_MODE=sandbox` returns the raw sandbox object. |
| Lifecycle | `run`, `create`, `start`, `stop`, `kill`, `restart`, `rm`, `rename`, `wait` | `run -d` returns once the sandbox is running; foreground mode attaches a terminal (see the attach note below). `restart` returns after recreating the workload, not after readiness — wait for `docker ps` to show `Up` before `docker exec`. |
| Exec and attach | `exec`, `exec -i`, `exec -it`, `attach`, terminal resize | `exec` uses the command stream and reports an exit code; `-it` uses the terminal channel. |

> **Foreground run / attach semantics**: a foreground `docker run` finishes like Docker when the attach session ends — the exit code is returned to the CLI and the **sandbox is stopped** (resumable with `docker start`); `--rm` removes the container. `docker attach` / `docker start -a` target an already-running container and disconnecting does not stop it. `docker run IMG` without a command keeps the container alive with a `sleep infinity` placeholder (like `-d`; run commands via `docker exec`). A foreground run with a command keeps the same placeholder as PID 1 and runs the command once through the attach session's exec, so a short-lived command cannot crash-loop the Pod. True PID1 stdio attach needs a new capability in the rift protocol and is not provided yet.
| Files | `cp` in both directions | A single transfer is limited by `DOCKER_RT_CP_MAX_BYTES` (1 GiB by default). |
| Images | `images`, `inspect`, `pull`, `rmi`, `build` | `pull` and `rmi` only touch registry bookkeeping; see below. |
| Auth | `login` | `POST /auth` lets the CLI store the credential in `~/.docker/config.json`; `docker push` reads that file. |
| Volumes | `volume create`, `ls`, `inspect`, `rm` | Named volume data is persisted in the workspace and survives sandbox removal. |
| Ports | TCP `-p` / `--publish`, `port` | TCP only; agent sandboxes reject `-p` / `--publish` / `--publish-all`. |
| Snapshots (agent) | `checkpoint create`, `checkpoint ls`, `checkpoint rm`, `start --checkpoint` | Docker checkpoint semantics backed by platform snapshots; agent sandboxes only (see "Agent sandboxes and checkpoints"). |

### Partially supported: works, but not with Docker semantics

These commands **do not fail**, which makes them the easiest to misread. Check what they actually do before relying on them.

| Command / flag | Actual behaviour |
| --- | --- |
| `docker pull` | Registers an image reference; no layers are downloaded. The cluster pulls the image when the sandbox starts. |
| `docker rmi` | Removes docker-rt's bookkeeping entry only. The image is not deleted from cluster nodes or the registry. |
| `--memory` / `-m` without a unit | Read as **Gi**, not bytes: `-m 0.5` means 0.5 GiB. The CLI wrapper appends `g`, without which Docker parses `0.23` as 0 bytes and silently applies no limit at all. |
| `--cpus`, `--memory` / `-m` | Mapped onto the sandbox CPU and memory limits. The CPU request defaults to half the limit (rounded up to two decimals); the memory request defaults to **equal to** the limit. |
| `docker volume` | Data is really persisted, but the `Mountpoint` field in `inspect` is display-only, not a path on your machine. |
| `-p` | Default `auto` mode binds a local port and dials the Pod IP when the Pod CIDR is reachable; when it is not, the mapping is recorded only and nothing listens locally. UDP is not forwarded. |

### Port publishing (`-p`) modes

The local listener behaviour of `-p` is controlled by `DOCKER_RT_PORT_FORWARD_MODE` (default `auto`; restart the service after changing it):

| Mode | Behaviour |
| --- | --- |
| `auto` (default) | Probes Pod CIDR reachability first: binds a local port and dials the Pod IP when reachable; when unreachable, records the mapping only and binds nothing locally. |
| `direct` | Skips the probe and dials the Pod IP directly; fails loudly and rolls the container back when no Pod IP is available. |

The PyroMind backend (the default) has no Kubernetes API port-forward endpoint, so there is no tunnel mode: when the `auto` probe fails it **only records the mapping in `inspect` / `ps` and binds nothing locally**. `docker ps` still shows `0.0.0.0:8635->8635/tcp`, but nothing answers on your machine; the daemon log carries the corresponding fallback warning.

### Not supported: fails loudly

These are unimplemented. docker-rt never succeeds silently — the CLI wrapper exits with an explanation, or the API returns 501 / 404. **It never just does nothing.**

| Feature | Behaviour |
| --- | --- |
| `docker logs` | The CLI wrapper intercepts it and points at `docker exec`; the API returns 501 on the default backend. |
| `docker events` | Intercepted by the CLI wrapper; the API returns 501. |
| `docker compose` | The CLI wrapper **blocks every subcommand** (including `up`, `ps`, `build`); use plain `docker` commands to manage containers one by one. |
| Unsupported `docker checkpoint` subcommands | The CLI wrapper only allows `create` / `ls` / `rm` and blocks the rest; a non-empty `--checkpoint-dir` returns 400 (snapshots live in platform OSS). |
| `docker network` | The CLI wrapper **blocks every subcommand**, pointing at `-p` or Pod IPs. The underlying API remains for direct callers such as docker-py. |
| `docker buildx` | The CLI wrapper **blocks every subcommand** (including `ls` / `create`); it points at `docker build`. |
| BuildKit | `docker build` forces `DOCKER_BUILDKIT=0` and uses the classic builder path. |
| Other Docker commands | `docker commit`, `docker save`, `docker load`, `docker pause`, `docker top`, `docker stats`, `docker diff`, `docker system df`, `docker swarm` and similar commands have no Engine API route and return 404. |

Also unavailable: UDP publishing, privileged execution, Docker detach-key handling, and process IDs in `inspect`.

## Differences from the official Docker CLI

1. **Builds run inside a sandbox in the cluster.** Every step of `docker build` uses the cluster's outbound network. docker-rt runs in JupyterLab, so the daemon and the sandbox share `/workspace`: the context is copied straight there and the final result is archived to `/workspace/docker_images/<image-tag>.tar`. The archive is written whether or not the image is pushed; rebuilding the same destination replaces its archive.
2. **An archive is not a runnable image.** An archive-only build does not make the image available to `docker run` — the cluster still pulls images from a registry.
3. **`docker compose`, `docker network` and `docker buildx` are not available.** The CLI wrapper blocks every subcommand of these three; use `docker run` / `exec` / `cp`, and connect workloads with `-p` or Pod IPs.


### Agent sandboxes and checkpoints

- The sandbox type is selected by container label `sandbox-type` (`agent`, `custom`, or `osworld`); default is `custom`.
- Filter containers by type with `docker ps --filter label=sandbox-type=agent` (`custom` / `osworld` also work).
- Non-agent containers calling `docker checkpoint *` or `docker start --checkpoint` return 400; agent containers created with `-p` / `--publish` / `--publish-all` return 400.
- `docker checkpoint create [--leave-running] CONTAINER NAME` creates a snapshot: by default (`Exit=true`) the container is stopped locally (`EXITED`) afterwards; with `--leave-running` (`Exit=false`) it resumes and re-verifies the rift channel.
- `docker checkpoint ls CONTAINER` does **not** filter by container: it lists all snapshots of the current user (recoverable across containers; pipe through `grep` to filter). Per-container listing is not supported; the CONTAINER argument is required by the Docker CLI syntax but only all-user listing semantics are provided.
- `docker start --checkpoint NAME CONTAINER` boots from a snapshot: a CREATED container is created with `snapshot_tag`, an EXITED container resumes from it, and a RUNNING container returns 409. A CREATED container with create-time `-e` / `-v` / `--entrypoint` / Cmd / port publishing returns 400, because snapshot boot uses the template stored in the tag.
- `docker checkpoint rm CONTAINER NAME` deletes the snapshot (OSS + volume snapshot).
- Snapshot operations require the daemon to advertise `Docker-Experimental: true` (`/_ping` and `/version` do).

## China region cluster (cn-east-1) differences

On the `cn-east-1` (Shanghai) cluster, builds and pushes have the following extra constraints (other clusters are unaffected):

1. **The cluster cannot reach overseas sources** (Docker Hub, GitHub Releases, `pypi.org`, etc.). Every networked step in the Dockerfile — the `FROM` image, apt/pip/npm sources, `curl` downloads — must point at an address reachable from mainland China, otherwise the build stalls or times out.
2. **The push target must be a registry reachable from the cluster** (for example Alibaba Cloud ACR; with the cluster in the same VPC, the internal address works). Pushing to Docker Hub fails at authentication or on the network.
3. **The registry prefix must include a namespace** (`registry-host/namespace`). With only the registry host, every build succeeds and the final push returns 401.

## Image build and push

### Build

docker-rt builds in **JupyterLab**: the context is copied directly to the shared workspace (`/workspace`) and the final archive stays there:

```text
/workspace/docker_images/<image-tag>.tar
```

The build context reaches the sandbox automatically. docker-rt builds from a **JupyterLab** terminal: the daemon and the sandbox share the same `/workspace` filesystem, so the context is unpacked straight onto it and kaniko builds from that directory — nothing is uploaded and nothing is copied inside the sandbox (the log says `Unpacking the build context into … (shared workspace filesystem — no upload)`). There is no object-storage upload path.

`-t` is required. A build without it fails immediately — the CLI wrapper rejects it before the context is uploaded, and the daemon rejects any other client:

```text
docker.io/namespace_1/sandbox_example:test-01
  docker.io=registry (the final repository to push to)
  namespace_1=namespace (repository namespace)
  sandbox_example=image name
  test-01=tag
```

### Tag an image

`docker tag <source> <target>` adds a name to an existing image; it does not copy the archive and does not push. The source must already be known (built, pulled, or listed), and the target defaults to `:latest` when no tag is given. The tag is recorded in the workspace image index and its metadata sidecar, so it survives a daemon restart or an index rebuild. Push the new name to make it pullable:

```bash
docker tag myapp:dev docker.io/namespace_1/sandbox_example:test-01
docker push docker.io/namespace_1/sandbox_example:test-01
```

Repository names must be lowercase and tags must follow Docker's character rules; an invalid target returns 400, and an unknown source returns 404 `No such image`.

### Push to a registry

Builds never push. Log in once, then publish explicitly:

```bash
docker login registry.example.com
docker build -t registry.example.com/team/myapp:dev .
docker push registry.example.com/team/myapp:dev
```

Credentials come **only** from the Docker CLI config file — `~/.docker/config.json`, or `$DOCKER_CONFIG/config.json` when that variable is set. `docker login` writes it (the daemon answers `POST /auth`); `docker push` reads the `auths` entry for the target registry. `X-Registry-Auth` is ignored, and there are no credential environment variables.

Only plain `auths` entries are read. Credentials stored by a helper (`credsStore` / `credHelpers`, common on Docker Desktop) are not in the file and are not visible to docker-rt.

Image tags must be written as full references (registry/namespace/repo:tag); docker-rt no longer prefixes short tags, and publishing is done by an explicit `docker push`. For ACR, create the repository first — docker-rt no longer pre-creates it.

### Archive-only builds

```bash
docker build -t registry.example.com/team/myapp:dev .
```

The result is `/workspace/docker_images/registry.example.com_team_myapp_dev.tar`, stored in the shared workspace and not downloaded automatically to your machine. Retrieve it through a workspace mount, then load it with a local Docker Engine (`docker load` is not implemented by docker-rt).

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Sandbox cannot pull an image | Verify the target cluster can reach the registry and that the image is accessible to the platform. |
| Build cannot start | Check that the builder image is pullable and has a shell and `sleep`. The sandbox is 32Gi/4cpu by default (`DOCKER_RT_BUILD_SANDBOX_MEMORY` / `_CPU`; the platform requires CPU:memory = 1:8); if it dies before reporting an exit code it is retried once with doubled resources (`build sandbox died before reporting an exit code … Retried with 64Gi`). A **failed** build keeps its sandbox for inspection (`DOCKER_RT_BUILD_SANDBOX_KEEP=true` by default; successful builds are always cleaned up). |
| Build hangs while fetching dependencies / DNS failures | The build runs on the cluster's network; every networked address in the Dockerfile must be reachable from the cluster — see "China region cluster differences". |
| Build completes but push fails | Run `docker login <registry-host>` first; credentials are read from `~/.docker/config.json`. For ACR, make sure the repository exists and the prefix includes a namespace (see "China region cluster differences"). The image archive may still exist in `/workspace/docker_images/`. |
| `docker exec` fails with `[EXEC_STREAM_LOST]` / `[EXEC_STREAM_RELAY_FAILED]` | The platform reported the reason: the exec stream died before the command announced an exit status. The message carries the diagnosis and how many bytes had been delivered: `0 stdout / 0 stderr` almost certainly means the command never started; delivered bytes mean it ran and only the tail was lost — do **not** re-run blindly, retry only idempotent commands. |
| `docker exec` intermittently fails with `exec stream connection lost before any exit event` | No reason was available: the exec WebSocket was cut by something outside the platform (proxy / LB / idle timeout). If frequent, check `HTTP_PROXY` / `HTTPS_PROXY` in the service environment and add the cluster domain to `NO_PROXY` if needed. |
| `docker ps` shows `0.0.0.0:8635` but nothing answers locally | When the Pod CIDR is unreachable the PyroMind backend records the mapping only (see "Port publishing modes"); look for the fallback warning in the daemon log. Confirm the Pod IP is routable from your machine, or force direct dialing with `DOCKER_RT_PORT_FORWARD_MODE=direct`. |

## Appendix — PyroMind-related environment variables

Only the PyroMind-specific variables you **must** know to use builds and pushes are listed here (set in the environment where `docker-rt` starts; restart the service after changing them).

### Connection

| Variable | Default | Purpose |
| --- | --- | --- |
| `PYROMIND_API_KEY` | Prompted if missing | PyroMind API credential. |
| `PYROMIND_CLUSTER` | Prompted if missing | Target cluster (one enabled for your account). |
| `PYROMIND_BASE_URL` | Resolved from cluster | Explicit API endpoint override. |

### Listener

The daemon protects its API **only** with the transport. There is no token and no TLS: anyone who can reach the socket or port acts with your `PYROMIND_API_KEY`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `DOCKER_RT_SOCK` | `/tmp/docker-rt.sock` | Unix socket path. Created owner-only (mode `0700`) regardless of the caller's umask. |
| `DOCKER_RT_HOST` | unset | TCP listen address. When set, the plaintext Docker API is served on `DOCKER_RT_PORT` with **no authentication**. For remote use prefer an SSH tunnel to the Unix socket. |
| `DOCKER_RT_PORT` | `2375` | TCP port used when `DOCKER_RT_HOST` is set. |
| `DOCKER_RT_ALLOW_UNAUTHENTICATED_TCP` | `false` | Required acknowledgement for binding TCP on a non-loopback address; without it the daemon refuses to start. Every TCP bind logs a warning that clients are unauthenticated. |

### Build and push

> Builds require a **Jupyter Pod** — the daemon's hostname (kernel `socket.gethostname()`, falling back to the `HOSTNAME` environment variable) must match the Jupyter pod naming rule (`jupyter` / `jupyterlab`, optionally followed by `-<pod suffix>`) — and a writable `/workspace`; the context is copied directly there. There are **no storage credentials**: the workspace index and metadata sidecars are plain files under `/workspace/docker_images`, and neither `PYROMIND_STORAGE_ACCESS_KEY` nor `PYROMIND_STORAGE_SECRET_KEY` is read.

| Variable | Default | Purpose |
| --- | --- | --- |
| `DOCKER_RT_BUILD_IMAGE` | Cluster-specific | Builder sandbox image; must include shell and `sleep` (the `-debug` variant). |

### Ports

| Variable | Default | Purpose |
| --- | --- | --- |
| `DOCKER_RT_PORT_FORWARD_MODE` | `auto` | Local listener mode for `-p`: `auto` or `direct` — see "Port publishing modes". |
