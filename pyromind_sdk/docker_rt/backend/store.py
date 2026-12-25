"""In-memory container and exec session store."""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .buildkit import normalize_for_registry as _normalize_image


def _with_latest(name: str) -> str:
    """``app`` → ``app:latest``；已经有 tag/digest 就原样返回。"""
    if not name or "@" in name:
        return name
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


class ContainerState(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    EXITED = "exited"
    DEAD = "dead"
    REMOVED = "removed"


@dataclass(frozen=True)
class ContainerStateSnapshot:
    container_id: str
    exists: bool
    state: ContainerState | None
    exit_code: int
    revision: int


def container_wait_condition_met(
    snapshot: ContainerStateSnapshot,
    condition: str,
) -> bool:
    terminal = {
        ContainerState.EXITED,
        ContainerState.DEAD,
        ContainerState.REMOVED,
    }
    if not snapshot.exists:
        return condition in {"removed", "not-running", "next-exit", ""}
    if condition in {"not-running", "next-exit", ""}:
        return snapshot.state in terminal
    if condition == "removed":
        return snapshot.state == ContainerState.REMOVED
    return snapshot.state in terminal


@dataclass
class ContainerRecord:
    id: str
    name: str
    image: str
    state: ContainerState = ContainerState.CREATED
    created: float = field(default_factory=time.time)
    env: dict[str, str] = field(default_factory=dict)
    cmd: list[str] = field(default_factory=list)
    # docker --entrypoint：None=未指定（用镜像 Entrypoint），[]=显式清空
    entrypoint: list[str] | None = None
    working_dir: str = "/"
    # `docker run --rm`（HostConfig.AutoRemove）—— 前台 run 跑完命令后据此删容器。
    auto_remove: bool = False
    # 前台 `docker run`（无 -d/-i/-t）：我们用 exec 跑这条 Cmd，退出码记在这里，
    # `POST /containers/{id}/wait` 直接回它（容器本身还活着，不能等它退出）。
    foreground_exit_code: int | None = None
    # 前台 run 的 attach 已先于 start 打开（Docker CLI 的顺序）。此时沙箱 PID1
    # 必须用长驻占位，Cmd 只由 attach 里的 exec 执行一次 —— 否则主进程也跑一份，
    # 短命命令先退出会让 Pod 反复重启、平台判 failed（2026-12-01 现场）。
    foreground_attach: bool = False
    namespace: str = ""
    kubeconfig: str | None = None
    kube_context: str | None = None
    image_pull_secrets: list[str] = field(default_factory=list)
    ready_timeout: int = 600
    pod_timeout: str = "2h"
    # Create-time stdio / TTY (used by attach and inspect)
    tty: bool = False
    attach_stdin: bool = False
    attach_stdout: bool = True
    attach_stderr: bool = True
    open_stdin: bool = False
    stdin_once: bool = False
    # Docker -v / HostConfig.Binds → Pod hostPath mounts
    binds: list[str] = field(default_factory=list)
    # HostConfig.Mounts / Tmpfs (Compose)
    mounts: list[dict[str, Any]] = field(default_factory=list)
    tmpfs: dict[str, str] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    networking_config: dict[str, Any] = field(default_factory=dict)
    # Docker -p / HostConfig.PortBindings
    port_bindings: dict[str, Any] = field(default_factory=dict)
    exposed_ports: dict[str, Any] = field(default_factory=dict)
    publish_all_ports: bool = False
    # Runtime published maps (HostPort may be allocated)
    # Docker --add-host / HostConfig.ExtraHosts
    extra_hosts: list[dict[str, str]] = field(default_factory=list)
    published_ports: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    port_forwarder: Any = None
    # ClusterIP Service for compose DNS
    k8s_service_name: str | None = None
    # Pod resources (K8s quantities, e.g. 8Gi / 2)
    memory_limit: str | None = None
    memory_request: str | None = None
    cpu_limit: str | None = None
    cpu_request: str | None = None
    gpu: str | None = None
    gpu_card: str | None = None
    # 容器 label `sandbox-type` 解析结果（custom / agent）
    sandbox_type: str | None = None
    # 最近一次 checkpoint 的 tag；普通 docker start 优先从它恢复，避免回落模板 golden。
    snapshot_tag: str | None = None
    # Runtime (set after start)
    kube_env: Any = None
    sandbox_id: str | None = None
    sandbox_status: str | None = None
    pod_name: str | None = None
    error: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    exit_code: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def short_id(self) -> str:
        return self.id[:12]


@dataclass
class ExecRecord:
    id: str
    container_id: str
    cmd: list[str]
    attach_stdin: bool = False
    attach_stdout: bool = True
    attach_stderr: bool = True
    tty: bool = False
    detach_keys: str = ""
    privileged: bool = False
    user: str = ""
    working_dir: str = ""
    env: list[str] = field(default_factory=list)
    running: bool = False
    exit_code: int | None = None
    created: float = field(default_factory=time.time)
    # TTY size from ``POST /exec/{id}/resize``. The Docker CLI sends it right
    # after ``exec create`` and *before* ``exec start``, so it is the only way
    # an interactive session can open with the right geometry.
    tty_cols: int = 0
    tty_rows: int = 0
    # Installed by the terminal bridge while an interactive session is live, so
    # a late ``POST /exec/{id}/resize`` (the user dragging the terminal) reaches
    # the platform PTY instead of being silently dropped.
    resize_hook: Any = None


def _docker_id() -> str:
    return hashlib.sha256(uuid.uuid4().bytes).hexdigest()


class ContainerStore:
    """Process-local store for containers and exec sessions."""

    def __init__(self) -> None:
        self._containers: dict[str, ContainerRecord] = {}
        self._names: dict[str, str] = {}  # name -> id
        self._execs: dict[str, ExecRecord] = {}
        self._state_waiters: dict[
            str, set[asyncio.Future[ContainerStateSnapshot]]
        ] = {}
        self._state_versions: dict[str, int] = {}
        self._extra_images: set[str] = set()
        # short/local image name → pullable registry ref (from buildctl)
        self._image_aliases: dict[str, str] = {}
        self._lock = asyncio.Lock()

    def state_snapshot(self, container_id: str) -> ContainerStateSnapshot:
        """Return an atomic lifecycle view used by Docker wait handlers."""
        record = self._containers.get(container_id)
        revision = self._state_versions.get(container_id, 0)
        if record is None:
            return ContainerStateSnapshot(
                container_id=container_id,
                exists=False,
                state=None,
                exit_code=0,
                revision=revision,
            )
        return ContainerStateSnapshot(
            container_id=container_id,
            exists=True,
            state=record.state,
            exit_code=int(getattr(record, "exit_code", 0) or 0),
            revision=revision,
        )

    def _notify_state_change(self, record: ContainerRecord) -> None:
        container_id = record.id
        self._state_versions[container_id] = (
            self._state_versions.get(container_id, 0) + 1
        )
        snapshot = self.state_snapshot(container_id)
        waiters = self._state_waiters.pop(container_id, set())
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(snapshot)

    async def set_state(
        self,
        record: ContainerRecord,
        state: ContainerState,
    ) -> None:
        """Update state and wake all waiters when the value changes."""
        async with self._lock:
            if record.state == state:
                return
            record.state = state
            if self._containers.get(record.id) is record:
                self._notify_state_change(record)

    async def wait_for_state_change(
        self,
        container_id: str,
        revision: int,
        *,
        timeout: float | None = None,
    ) -> ContainerStateSnapshot | None:
        """Wait for a state revision change.

        Returns the state snapshot captured at notification time. ``None``
        means the watchdog timeout elapsed without a notification.
        """
        loop = asyncio.get_running_loop()
        waiter = loop.create_future()
        async with self._lock:
            current = self.state_snapshot(container_id)
            if not current.exists or current.revision != revision:
                return current
            self._state_waiters.setdefault(container_id, set()).add(waiter)
        try:
            if timeout is None:
                return await waiter
            return await asyncio.wait_for(waiter, timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            waiters = self._state_waiters.get(container_id)
            if waiters is not None:
                waiters.discard(waiter)
                if not waiters:
                    self._state_waiters.pop(container_id, None)
            if not waiter.done():
                waiter.cancel()

    async def create_container(
        self,
        *,
        name: str | None,
        image: str,
        env: dict[str, str],
        cmd: list[str],
        entrypoint: list[str] | None = None,
        working_dir: str,
        auto_remove: bool = False,
        namespace: str,
        kubeconfig: str | None = None,
        kube_context: str | None = None,
        image_pull_secrets: list[str] | None = None,
        ready_timeout: int = 600,
        pod_timeout: str = "2h",
        tty: bool = False,
        attach_stdin: bool = False,
        attach_stdout: bool = True,
        attach_stderr: bool = True,
        open_stdin: bool = False,
        stdin_once: bool = False,
        binds: list[str] | None = None,
        mounts: list[dict[str, Any]] | None = None,
        tmpfs: dict[str, str] | None = None,
        labels: dict[str, str] | None = None,
        networking_config: dict[str, Any] | None = None,
        port_bindings: dict[str, Any] | None = None,
        exposed_ports: dict[str, Any] | None = None,
        publish_all_ports: bool = False,
        extra_hosts: list[dict[str, str]] | None = None,
        memory_limit: str | None = None,
        memory_request: str | None = None,
        cpu_limit: str | None = None,
        cpu_request: str | None = None,
        gpu: str | None = None,
        gpu_card: str | None = None,
        sandbox_type: str | None = None,
    ) -> ContainerRecord:
        cid = _docker_id()
        cname = name or f"docker-rt-{cid[:12]}"
        if cname.startswith("/"):
            cname = cname[1:]

        async with self._lock:
            if cname in self._names:
                raise KeyError(f"Conflict: name {cname!r} already in use")
            record = ContainerRecord(
                id=cid,
                name=cname,
                image=image,
                env=env,
                cmd=cmd,
                entrypoint=entrypoint,
                working_dir=working_dir or "/",
            auto_remove=auto_remove,
                namespace=namespace,
                kubeconfig=kubeconfig,
                kube_context=kube_context,
                image_pull_secrets=image_pull_secrets or [],
                ready_timeout=ready_timeout,
                pod_timeout=pod_timeout,
                tty=tty,
                attach_stdin=attach_stdin,
                attach_stdout=attach_stdout,
                attach_stderr=attach_stderr,
                open_stdin=open_stdin,
                stdin_once=stdin_once,
                binds=list(binds or []),
                mounts=list(mounts or []),
                tmpfs=dict(tmpfs or {}),
                labels=dict(labels or {}),
                networking_config=dict(networking_config or {}),
                port_bindings=dict(port_bindings or {}),
                exposed_ports=dict(exposed_ports or {}),
                publish_all_ports=bool(publish_all_ports),
                extra_hosts=list(extra_hosts or []),
                memory_limit=memory_limit,
                memory_request=memory_request,
                cpu_limit=cpu_limit,
                cpu_request=cpu_request,
                gpu=gpu,
                gpu_card=gpu_card,
                sandbox_type=sandbox_type,
            )
            self._containers[cid] = record
            self._names[cname] = cid
            return record

    def get(self, id_or_name: str) -> ContainerRecord | None:
        if id_or_name in self._containers:
            return self._containers[id_or_name]
        # Prefix match on id
        matches = [c for c in self._containers.values() if c.id.startswith(id_or_name)]
        if len(matches) == 1:
            return matches[0]
        for c in self._containers.values():
            kube_env = getattr(c, "kube_env", None)
            sandbox_id = getattr(kube_env, "sandbox_id", None)
            if sandbox_id and (
                sandbox_id == id_or_name or sandbox_id.startswith(id_or_name)
            ):
                return c
        # Name (with or without leading /)
        key = id_or_name[1:] if id_or_name.startswith("/") else id_or_name
        cid = self._names.get(key)
        if cid:
            return self._containers.get(cid)
        return None

    def list(
        self, *, all_containers: bool = False
    ) -> list[ContainerRecord]:
        out: list[ContainerRecord] = []
        for c in self._containers.values():
            if c.state == ContainerState.REMOVED:
                continue
            if all_containers or c.state == ContainerState.RUNNING:
                out.append(c)
        return out

    def known_images(self) -> set[str]:
        return (
            {c.image for c in self._containers.values() if c.image}
            | set(self._extra_images)
            | set(self._image_aliases.keys())
            | set(self._image_aliases.values())
        )

    def registered_images(self) -> set[str]:
        """Images the user explicitly pulled/pushed/built.

        Deliberately excludes images referenced only by a container
        (``c.image``): those live in the cluster and were never local.
        """
        return set(self._extra_images)

    def register_image(self, name: str) -> None:
        if name:
            self._extra_images.add(name)

    def register_image_alias(self, short: str, pullable: str) -> None:
        """Map a Compose/local tag to a registry pullable ref."""
        if short and pullable:
            self._image_aliases[short] = pullable
            self._extra_images.add(short)
            self._extra_images.add(pullable)

    def resolve_image(self, name: str) -> str:
        """Resolve build aliases to the pullable registry ref.

        名字会按目标 registry 的规则**规范化一遍再查**：ACR 上我们推的是规范化过的
        名字，用户（compose / benchmark）拿原来的名字来 `create`/`run`，
        不比这一遍就会"推上去一个名字、拉的时候找另一个名字"⇒ 拉不到。
        :func:`~docker_rt.backend.buildkit.normalize_for_registry` 是幂等的，
        所以两条路上过几遍都一样。
        """
        if not name:
            return name
        for candidate in self._image_lookup_candidates(name):
            if candidate in self._image_aliases:
                return self._image_aliases[candidate]
        # 别名表里可能存的是**规范化过**的键/值，再把两边都规范化了比一次。
        target = _normalize_image(name)
        if target != name:
            for short, pullable in self._image_aliases.items():
                if _normalize_image(pullable) == target:
                    return pullable
        return name

    @staticmethod
    def _image_lookup_candidates(name: str) -> list[str]:
        """``name`` 本身、补上 ``:latest`` 的版本，以及两者规范化后的形式。"""
        out: list[str] = []
        for base in (name, _with_latest(name)):
            for variant in (base, _normalize_image(base)):
                if variant and variant not in out:
                    out.append(variant)
        return out

    def unregister_image(self, name: str) -> bool:
        """Drop a stub-registered image. Returns True if it was known."""
        known = False
        if name in self._extra_images:
            self._extra_images.discard(name)
            known = True
        # Drop aliases pointing to or from this name
        drop = [k for k, v in self._image_aliases.items() if k == name or v == name]
        for k in drop:
            self._image_aliases.pop(k, None)
            known = True
        return known or name in {c.image for c in self._containers.values() if c.image}

    async def adopt_container(
        self,
        *,
        container_id: str,
        name: str,
        image: str,
        namespace: str,
        pod_name: str,
        kube_env: Any,
        port_bindings: dict[str, Any] | None = None,
        exposed_ports: dict[str, Any] | None = None,
        publish_all_ports: bool = False,
        state: ContainerState | None = None,
        sandbox_id: str | None = None,
        sandbox_status: str | None = None,
        sandbox_type: str | None = None,
    ) -> ContainerRecord:
        """Re-register a running Pod after daemon restart."""
        async with self._lock:
            # Drop conflicting name mapping if needed
            old = self._names.get(name)
            if old and old != container_id:
                raise KeyError(f"Conflict: name {name!r} already in use")
            record = ContainerRecord(
                id=container_id,
                name=name,
                image=image,
                state=state or ContainerState.RUNNING,
                namespace=namespace,
                pod_name=pod_name,
                sandbox_id=sandbox_id or pod_name,
                sandbox_status=sandbox_status,
                sandbox_type=sandbox_type,
                kube_env=kube_env,
                started_at=time.time(),
                port_bindings=dict(port_bindings or {}),
                exposed_ports=dict(exposed_ports or {}),
                publish_all_ports=bool(publish_all_ports),
            )
            self._containers[container_id] = record
            self._names[name] = container_id
            return record

    async def rename(self, record: ContainerRecord, new_name: str) -> None:
        if new_name.startswith("/"):
            new_name = new_name[1:]
        async with self._lock:
            if new_name in self._names and self._names[new_name] != record.id:
                raise KeyError(f"Conflict: name {new_name!r} already in use")
            self._names.pop(record.name, None)
            record.name = new_name
            self._names[new_name] = record.id

    async def remove(self, record: ContainerRecord) -> None:
        async with self._lock:
            self._names.pop(record.name, None)
            record.state = ContainerState.REMOVED
            self._notify_state_change(record)
            # Keep record briefly for inspect-after-rm edge cases; drop hard ref
            self._containers.pop(record.id, None)
            self._state_versions.pop(record.id, None)
            # Drop exec sessions for this container.
            dead = [
                eid
                for eid, ex in self._execs.items()
                if ex.container_id == record.id
            ]
            for eid in dead:
                self._execs.pop(eid, None)

    def create_exec(
        self,
        *,
        container_id: str,
        cmd: list[str],
        attach_stdin: bool,
        attach_stdout: bool,
        attach_stderr: bool,
        tty: bool,
        detach_keys: str = "",
        privileged: bool = False,
        user: str = "",
        working_dir: str = "",
        env: list[str] | None = None,
        tty_cols: int = 0,
        tty_rows: int = 0,
    ) -> ExecRecord:
        eid = _docker_id()
        rec = ExecRecord(
            id=eid,
            container_id=container_id,
            cmd=cmd,
            attach_stdin=attach_stdin,
            attach_stdout=attach_stdout,
            attach_stderr=attach_stderr,
            tty=tty,
            detach_keys=detach_keys,
            privileged=privileged,
            user=user,
            working_dir=working_dir,
            env=env or [],
            # Docker API 的 ``ConsoleSize``（``[rows, cols]``）—— CLI 走
            # ``POST /exec/{id}/resize``，但其他客户端只给这个字段，所以两边都收。
            tty_cols=tty_cols,
            tty_rows=tty_rows,
        )
        self._execs[eid] = rec
        return rec

    def get_exec(self, exec_id: str) -> ExecRecord | None:
        if exec_id in self._execs:
            return self._execs[exec_id]
        matches = [e for e in self._execs.values() if e.id.startswith(exec_id)]
        if len(matches) == 1:
            return matches[0]
        return None

    def prune_execs(
        self,
        *,
        max_finished: int = 128,
        max_age_s: float | None = None,
    ) -> int:
        """Drop finished exec records. Returns number removed.

        ⚠️ **默认不再按时间老化**（2026-10-16 改）。原来 ``max_age_s=600`` 会在会话
        结束的那一瞬间把"创建于 10 分钟前"的记录删掉，而 docker CLI 在流结束后
        **必定**要发一次 ``ExecInspect``（``GET /exec/{id}/json``）拿退出码 ——
        于是**凡是活过 10 分钟**的 ``docker exec`` 都会：

        * CLI 报 ``Error response from daemon: {"message": "No such exec: …"}``；
        * **退出码变成 1**，而 daemon 侧记录的其实是 0。

        实测（2026-10-16 12:03）：一个 1830s 的交互会话，结束瞬间记录被删，
        1 秒后的 inspect 404 —— 中间件的 ``terminal teardown: first=idle-timeout``
        与这条 404 是同一秒。

        真 Docker 的 exec 记录在**容器生命周期内一直可 inspect**，本来就没有
        "10 分钟"这一说，所以这里只保留**数量上限**（LRU，保留 ``created`` 最新的
        ``max_finished`` 条）。刚结束的会话一定是最新的，因此它的 inspect 一定还在。

        ``max_age_s`` 仍可显式传入（给自己留的后路 / 测试用）；``None`` = 不老化。
        """
        now = time.time()
        removed = 0
        if max_age_s is not None:
            for eid, ex in list(self._execs.items()):
                if ex.running:
                    continue
                aged = (now - float(ex.created)) > max_age_s
                finished = ex.exit_code is not None
                if aged and (finished or not ex.running):
                    self._execs.pop(eid, None)
                    removed += 1
        finished = [
            (eid, ex)
            for eid, ex in self._execs.items()
            if ex.exit_code is not None and not ex.running
        ]
        if len(finished) > max_finished:
            finished.sort(key=lambda t: t[1].created)
            for eid, _ in finished[: len(finished) - max_finished]:
                if self._execs.pop(eid, None) is not None:
                    removed += 1
        return removed
