"""Install a user-local ``docker`` wrapper that translates --gpu-card."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import sys
from pathlib import Path

WRAPPER_DIR = Path.home() / ".pyromind" / "bin"
WRAPPER_PATH = WRAPPER_DIR / "docker"
PATH_LINE = 'export PATH="$HOME/.pyromind/bin:$PATH"'
WRAPPER_VERSION = "24"


def _wrapper_version() -> str | None:
    """Return the installed wrapper version, or None when unreadable/absent."""
    if not WRAPPER_PATH.is_file() or not os.access(WRAPPER_PATH, os.X_OK):
        return None
    try:
        text = WRAPPER_PATH.read_text(encoding="utf-8")
    except OSError:
        return None
    marker = "WRAPPER_VERSION=\""
    for line in text.splitlines():
        if line.strip().startswith(marker):
            return line.split('"', 2)[1] if line.count('"') >= 2 else ""
    return None


def find_real_docker() -> str:
    """Locate the real Docker CLI, never the wrapper itself."""
    override = os.getenv("DOCKER_RT_DOCKER_BIN") or os.getenv("PYROMIND_DOCKER_BIN")
    if override:
        override_path = Path(override)
        if override_path.is_file() and os.access(override_path, os.X_OK):
            return str(override_path)
        raise RuntimeError(f"Configured Docker CLI not executable: {override}")

    candidates: list[str] = []
    for fallback in (
        "/usr/local/bin/docker",
        "/opt/homebrew/bin/docker",
        "/opt/local/bin/docker",
    ):
        if (
            fallback != str(WRAPPER_PATH)
            and Path(fallback).is_file()
            and os.access(fallback, os.X_OK)
        ):
            candidates.append(fallback)
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(directory) / "docker"
        if (
            candidate != WRAPPER_PATH
            and candidate.is_file()
            and os.access(candidate, os.X_OK)
        ):
            candidates.append(str(candidate))
    if candidates:
        return candidates[0]
    raise RuntimeError(
        "Docker CLI not found; install Docker Desktop or the Docker CLI first"
    )


def is_wrapper_installed() -> bool:
    return _wrapper_version() == WRAPPER_VERSION


def wrapper_in_path() -> bool:
    """Return True when the current shell already resolves ``docker`` to wrapper."""
    current = shutil.which("docker")
    return bool(current) and Path(current).resolve() == WRAPPER_PATH.resolve()


def _warn_wrapper_not_in_path() -> None:
    if wrapper_in_path():
        return
    print(
        "Note: docker wrapper is installed but not active in this shell. "
        "Run 'source ~/.bashrc' or open a new terminal.",
        file=sys.stderr,
    )


def _shell_rc_path() -> Path:
    shell = os.path.basename(os.environ.get("SHELL", "/bin/zsh")).lower()
    home = Path.home()
    if "bash" in shell:
        return home / ".bashrc"
    if "zsh" in shell:
        return home / ".zshrc"
    return home / ".profile"


def install_wrapper() -> Path:
    """Write the docker wrapper and add ~/.pyromind/bin to shell PATH."""
    real_docker = find_real_docker()
    from .backend.buildkit import BUILD_TAG_REQUIRED_MESSAGE

    # 文案只有一份；wrapper 直接把 daemon 的那几行打印出来，首行加本地前缀。
    hint_lines = BUILD_TAG_REQUIRED_MESSAGE.splitlines()
    hint_lines[0] = f"docker-rt: {hint_lines[0]}"
    build_tag_hint = "\n".join(
        f"    printf '%s\\n' {shlex.quote(line)} >&2" for line in hint_lines
    )
    WRAPPER_DIR.mkdir(parents=True, exist_ok=True)
    script = f"""#!/usr/bin/env bash
REAL_DOCKER={shlex.quote(real_docker)}
WRAPPER_VERSION="{WRAPPER_VERSION}"
is_docker_rt() {{
  local ctx="" host="" i
  for ((i=1; i<=$#; i++)); do
    case "${{!i}}" in
      --context|-c) i=$((i+1)); ctx="${{!i}}" ;;
      --context=*|-c=*) ctx="${{!i#*=}}" ;;
      -H|--host) i=$((i+1)); host="${{!i}}" ;;
      -H=*|--host=*) host="${{!i#*=}}" ;;
    esac
  done
  if [[ -n "$host" ]]; then
    [[ "$host" == "unix:///tmp/docker-rt.sock" || "$host" == "unix:///tmp/docker-rt"* ]]
    return
  fi
  if [[ -n "$ctx" ]]; then
    [[ "$ctx" == "docker-rt" ]]
    return
  fi
  if [[ -n "${{DOCKER_HOST:-}}" ]]; then
    [[ "$DOCKER_HOST" == "unix:///tmp/docker-rt.sock" || "$DOCKER_HOST" == "unix:///tmp/docker-rt"* ]]
    return
  fi
  [[ "$("$REAL_DOCKER" context show 2>/dev/null)" == "docker-rt" ]]
}}
if ! is_docker_rt; then
  exec "$REAL_DOCKER" "$@"
fi
# Kill the CLI's "What's next:" upsell hooks. With a TTY attached, docker 27
# runs every installed plugin's hook after the command finished
# (``cmd/docker/docker.go`` → ``manager.RunCLICommandHooks``); the docker-debug
# plugin then prints
#   What's next:
#       Try Docker Debug for seamless, persistent debugging tools in any
#       container or image → docker debug <cid>
# on stderr — so leaving ``docker exec -it <cid> bash`` with exit/Ctrl-D looks
# like the command failed. Those hints advertise Docker Desktop features that
# cannot exist behind docker-rt, so they are pure noise here.
# ``DockerCli.HooksEnabled()`` reads DOCKER_CLI_HINTS first (legacy name), then
# DOCKER_CLI_HOOKS; both are honoured, whichever the installed CLI knows.
# Only for docker-rt: on a real Docker context the wrapper handed over above.
export DOCKER_CLI_HINTS=false
export DOCKER_CLI_HOOKS=false
# A unit-less --memory / -m / --memory-reservation means **Gi** on docker-rt,
# not bytes.
#
# The real CLI parses the flag with go-units' RAMInBytes, and for a value with no
# suffix that function ends with `return int64(size), nil` - so "--memory=0.23"
# is int64(0.23) = 0 bytes, which Docker reads as "no memory limit". The sandbox
# then quietly falls back to docker-rt's default (2Gi): the user asked for 0.23
# and silently got 2Gi, with no error anywhere. Docker cannot be made to tell the
# two cases apart afterwards (a missing -m and "-m 0.23" both arrive as
# HostConfig.Memory = 0), so the only place the original text still exists is
# here, in the wrapper's argv.
#
# The create API reads a plain number as Gi, so hand the CLI the suffix the user
# meant: in Docker's binary suffix map "g" is GiB, which is what the create API
# calls Gi. Only run/create are touched - elsewhere (docker commit -m "123") the
# flag does not mean memory and must pass through verbatim.
docker_rt_mem() {{
  local v="$1"
  if [[ "$v" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    printf '%sg' "$v"
  else
    printf '%s' "$v"
  fi
}}
args=()
drt_mem_ok=0
case "${{1:-}}" in
  run|create) drt_mem_ok=1 ;;
esac
while [[ $# -gt 0 ]]; do
  case "$1" in
    --gpu-card|--gpu_card)
      args+=(--label "docker-rt.gpu-card=$2")
      shift 2
      ;;
    --gpu-card=*|--gpu_card=*)
      args+=(--label "docker-rt.gpu-card=${{1#*=}}")
      shift
      ;;
    --memory|--memory-reservation|-m)
      if [[ $drt_mem_ok -eq 1 && $# -ge 2 ]]; then
        args+=("$1" "$(docker_rt_mem "$2")")
        shift 2
      else
        args+=("$1")
        shift
      fi
      ;;
    --memory=*|--memory-reservation=*)
      if [[ $drt_mem_ok -eq 1 ]]; then
        args+=("${{1%%=*}}=$(docker_rt_mem "${{1#*=}}")")
      else
        args+=("$1")
      fi
      shift
      ;;
    -m=*)
      if [[ $drt_mem_ok -eq 1 ]]; then
        args+=("-m=$(docker_rt_mem "${{1#*=}}")")
      else
        args+=("$1")
      fi
      shift
      ;;
    *)
      args+=("$1")
      shift
      ;;
  esac
done
if [[ "${{args[0]:-}}" == "checkpoint" ]]; then
  ckpt_sub=""
  for arg in "${{args[@]:1}}"; do
    case "$arg" in
      -h|--help)
        exec "$REAL_DOCKER" "${{args[@]}}"
        ;;
      -*)
        continue
        ;;
      *)
        ckpt_sub="$arg"
        break
        ;;
    esac
  done
  case "$ckpt_sub" in
    create|ls|rm)
      ;;
    "")
      printf 'docker-rt: docker checkpoint requires one of: create, ls, rm\n' >&2
      exit 1
      ;;
    *)
      printf 'docker-rt: docker checkpoint %s is not supported; supported subcommands: create, ls, rm\n' "$ckpt_sub" >&2
      exit 1
      ;;
  esac
fi
if [[ "${{args[0]:-}}" == "rm" ]]; then
  rm_opts=()
  rm_targets=()
  force=0
  for arg in "${{args[@]:1}}"; do
    case "$arg" in
      -f|--force|-f=*|--force=*)
        force=1
        rm_opts+=("$arg")
        ;;
      -*)
        rm_opts+=("$arg")
        ;;
      *)
        # `docker rm` removes containers. A path here can only be a mistake:
        # say so, instead of letting the CLI turn it into a bare
        # `404: Not Found` (the slashes do not even match the API route).
        if [[ "$arg" == */* ]]; then
          printf 'docker-rt: %s looks like a path; docker rm removes containers.\\n' "$arg" >&2
          printf 'Delete files with: docker exec <container> rm %s\\n' "$arg" >&2
          exit 1
        fi
        rm_targets+=("$arg")
        ;;
    esac
  done
  if [[ ${{#rm_targets[@]}} -eq 0 ]]; then
    "$REAL_DOCKER" "${{args[@]}}"
    exit $?
  fi
  if [[ $force -eq 0 ]]; then
    # docker-rt defines docker rm and docker rm -f with identical semantics.
    rm_opts+=(--force)
  fi
  rm_rc=0
  if [[ ${{#rm_targets[@]}} -gt 5 ]]; then
    concurrency="${{DOCKER_RT_RM_CONCURRENCY:-20}}"
    if ! [[ "$concurrency" =~ ^[0-9]+$ ]] || [[ "$concurrency" -lt 1 ]]; then
      concurrency=20
    fi
  else
    concurrency=1
  fi
  _start=0
  while [[ $_start -lt ${{#rm_targets[@]}} ]]; do
    _end=$((_start + concurrency))
    if [[ $_end -gt ${{#rm_targets[@]}} ]]; then
      _end=${{#rm_targets[@]}}
    fi
    _batch=("${{rm_targets[@]:_start:_end-_start}}")
    _pids=()
    for target in "${{_batch[@]}}"; do
      (
        _rm_out="$(mktemp)"
        _rm_err="$(mktemp)"
        "$REAL_DOCKER" rm "${{rm_opts[@]}}" "$target" >"$_rm_out" 2>"$_rm_err"
        rc=$?
        # The CLI can exit 0 while printing "Error response from daemon"
        # (a 404 for an unknown container does exactly that), so the exit
        # code alone is not evidence: an error line must win, or we claim
        # a deletion that never happened.
        # `rm` prints nothing to stderr on a real success, so ANY stderr means
        # the container was not removed (a 404, "Cannot connect to the Docker
        # daemon", …). Reporting a false success is the one outcome we cannot
        # have; a false failure at least shows the message.
        if [[ $rc -eq 0 && ! -s "$_rm_err" ]]; then
          printf '%s deleted\\n' "$target"
          cat "$_rm_err" >&2
        else
          [[ $rc -eq 0 ]] && rc=1
          cat "$_rm_out" >&2
          cat "$_rm_err" >&2
        fi
        rm -f "$_rm_out" "$_rm_err"
        exit $rc
      ) &
      _pids+=($!)
    done
    for _pid in "${{_pids[@]}}"; do
      wait "$_pid"
      rc=$?
      if [[ $rc -ne 0 && $rm_rc -eq 0 ]]; then
        rm_rc=$rc
      fi
    done
    _start=$_end
  done
  exit $rm_rc
fi
if [[ "${{args[0]:-}}" == "run" ]]; then
  detach=0
  foreground=1
  for arg in "${{args[@]:1}}"; do
    case "$arg" in
      -d|--detach|--detach=true|--detach=1|-d=*|--detach=*|-di|-dt|-dit)
        detach=1
        ;;
      -i|--interactive|-t|--tty|-it|-ti|--help|-h)
        foreground=0
        ;;
    esac
    done
  if [[ $detach -eq 1 ]]; then
    _run_out="$(mktemp)"
    _run_err="$(mktemp)"
    "$REAL_DOCKER" "${{args[@]}}" >"$_run_out" 2>"$_run_err"
    _run_rc=$?
    python3 -c '
import json
import os
import re
import sys
from pathlib import Path

mapping = {{}}
try:
    map_path = os.environ.get(
        "PYROMIND_DOCKER_RT_CONTAINER_MAP"
    ) or str(Path.home() / ".pyromind" / "docker-rt-container-map.json")
    raw = json.loads(Path(map_path).read_text())
    if isinstance(raw, dict):
        mapping = {{str(k): str(v) for k, v in raw.items()}}
except Exception:
    pass

for line in sys.stdin:
    parts = []
    for token in line.split():
        if re.fullmatch(r"[a-f0-9]{{64}}", token) and token in mapping:
            token = mapping[token]
        parts.append(token)
    sys.stdout.write(" ".join(parts) + "\\n")
' < "$_run_out"
    cat "$_run_err" >&2
    rm -f "$_run_out" "$_run_err"
    exit $_run_rc
  fi
fi
if [[ "${{args[0]:-}}" == "logs" ]]; then
  target=""
  for arg in "${{args[@]:1}}"; do
    if [[ "$arg" == -* ]]; then
      continue
    fi
    target="$arg"
    break
  done
  echo "docker logs is not supported by k8s-middleware." >&2
  echo "Use 'docker exec -it ${{target:-<container>}} bash' to view logs inside the container." >&2
  exit 1
fi
if [[ "${{args[0]:-}}" == "events" ]]; then
  echo "docker events is not supported by k8s-middleware." >&2
  echo "Use 'docker ps' and 'docker inspect' to check container state." >&2
  exit 1
fi
if [[ "${{args[0]:-}}" == "build" ]]; then
  # Filter out flags the classic builder doesn't understand but kaniko handles.
  # --platform defaults to linux/amd64 in the backend if not passed through.
  filtered_args=()
  for arg in "${{args[@]}}"; do
    case "$arg" in
      --builder|--builder=*|--output|--output=*|-o|-o=*|--secret|--secret=*|--ssh|--ssh=*|--mount|--mount=*|--cache-to|--cache-to=*|--cache-from|--cache-from=*|--load|--push|--provenance|--provenance=*|--sbom|--sbom=*|--attest|--attest=*|--allow|--allow=*)
        echo "docker-rt: $arg is not supported by the cluster build sandbox (kaniko)." >&2
        echo "Remove it, or build outside docker-rt with 'docker --context default build'." >&2
        exit 1
        ;;
      *)
        filtered_args+=("$arg")
        ;;
    esac
  done
  # docker-rt requires -t. Fail here so a missing tag never uploads a context;
  # the daemon repeats this check for non-CLI clients.
  has_tag=0
  i=1
  while [[ $i -lt ${{#filtered_args[@]}} ]]; do
    arg="${{filtered_args[$i]}}"
    if [[ "$arg" == "--" ]]; then
      break
    fi
    case "$arg" in
      -h|--help)
        has_tag=1
        break
        ;;
      --tag)
        if [[ $((i + 1)) -lt ${{#filtered_args[@]}} && -n "${{filtered_args[$((i + 1))]}}" ]]; then
          has_tag=1
        fi
        i=$((i + 2))
        continue
        ;;
      --tag=*)
        [[ -n "${{arg#--tag=}}" ]] && has_tag=1
        ;;
      -t)
        if [[ $((i + 1)) -lt ${{#filtered_args[@]}} && -n "${{filtered_args[$((i + 1))]}}" ]]; then
          has_tag=1
        fi
        i=$((i + 2))
        continue
        ;;
      -t=*)
        [[ -n "${{arg#-t=}}" ]] && has_tag=1
        ;;
      -f|--file)
        # -f/--file takes a value; its argument must never be scanned as flags.
        i=$((i + 2))
        continue
        ;;
      --file=*)
        ;;
      -f?*)
        # Attached value form (-fDockerfile / -f./tmpl/Dockerfile): the value
        # may contain any letter, including "t", so consume it as a whole.
        ;;
      -[!-]*)
        # Short-flag cluster: -qt, -tapp:dev, -qtapp:dev.
        cluster="${{arg#-}}"
        j=0
        while [[ $j -lt ${{#cluster}} ]]; do
          if [[ "${{cluster:$j:1}}" == "t" ]]; then
            rest="${{cluster:$((j + 1))}}"
            if [[ -n "$rest" && "$rest" != "=" ]]; then
              has_tag=1
            elif [[ $((i + 1)) -lt ${{#filtered_args[@]}} && -n "${{filtered_args[$((i + 1))]}}" ]]; then
              has_tag=1
            fi
            break
          fi
          j=$((j + 1))
        done
        ;;
    esac
    i=$((i + 1))
  done
  if [[ $has_tag -eq 0 ]]; then
{build_tag_hint}
    exit 1
  fi
  # The sandbox builds through POST /build (context tar). BuildKit's client
  # would instead try to reach buildkitd over the socket, so force the classic
  # builder path here.
  export DOCKER_BUILDKIT=0
  # DOCKER_BUILDKIT=0 makes the real docker CLI print its own legacy-builder
  # banner on stderr:
  #   DEPRECATED: The legacy builder is deprecated and will be removed in a future release.
  #               BuildKit is currently disabled; enable it by removing the DOCKER_BUILDKIT=0
  #               environment-variable.
  # That is docker's notice about docker's own builder, it is not a docker-rt
  # problem, and docker ships no switch to silence it. So feed the CLI's stderr
  # through a filter that drops exactly that banner - it always starts with the
  # DEPRECATED line and continues on indented lines, followed by a blank
  # separator - and passes every other line through unbuffered. The CLI's stdout
  # is handed straight to ours, so its progress rendering stays intact.
  _strip_legacy_builder_banner() {{
    local line skip=0
    while IFS= read -r line || [[ -n "$line" ]]; do
      if [[ $skip -eq 1 ]]; then
        # Indented continuation of the banner, or the blank line that follows it.
        if [[ -z "$line" || "$line" == [[:space:]]* ]]; then
          continue
        fi
        skip=0
      fi
      if [[ "$line" == "DEPRECATED: The legacy builder is deprecated"* ]]; then
        skip=1
        continue
      fi
      printf '%s\\n' "$line"
    done
  }}
  # 2>&1 first, so the CLI's stderr becomes the pipe while its stdout keeps the
  # terminal; 1>&3 then points the CLI's stdout back at our stdout.
  exec 3>&1
  "$REAL_DOCKER" "${{filtered_args[@]}}" 2>&1 1>&3 | _strip_legacy_builder_banner >&2
  _build_rc=${{PIPESTATUS[0]}}
  exec 3>&-
  exit $_build_rc
fi
if [[ "${{args[0]:-}}" == "buildx" ]]; then
  # ``buildx`` is BuildKit's CLI. docker-rt builds through the classic builder
  # path (POST /build + tar, executed by kaniko) and has no /session endpoint,
  # so no ``buildx`` subcommand can do what the user expects. Intercepting only
  # ``buildx build`` left ``buildx ls`` printing the *local* Docker CLI's
  # builders, which reads like "BuildKit is available here".
  echo "docker-rt does not support docker buildx." >&2
  echo "Builds run as plain 'docker build -t <tag> .' (classic builder, executed by kaniko)." >&2
  echo "The BuildKit session a buildx command needs is not available." >&2
  exit 1
fi
if [[ "${{args[0]:-}}" == "compose" ]]; then
  # Cut the whole command, not just ``build``/``--build``. The endpoints Compose
  # calls mostly exist, which is worse than a hard failure: ``up`` "succeeds"
  # while there is no shared Docker network, no service-name DNS, and no health
  # signal, so depends_on and service discovery silently misbehave.
  # 2026-10-19: the user asked for these to be blocked outright rather than
  # degrade quietly.
  echo "docker-rt does not support docker compose." >&2
  echo "Containers do not share a Docker network, service names do not resolve, and" >&2
  echo "'compose build' / 'up --build' need BuildKit, which the cluster does not run." >&2
  echo "Manage containers individually with 'docker run' / 'exec' / 'cp'." >&2
  exit 1
fi
if [[ "${{args[0]:-}}" == "network" ]]; then
  # Network endpoints exist and return Docker-shaped JSON, but they are an
  # in-process registry: no isolation (every sandbox sits in one k8s namespace)
  # and no DNS. Letting the command pass turns "create succeeded" into a false
  # promise of isolation.
  echo "docker-rt does not support docker network." >&2
  echo "Networks here are metadata only: no real isolation and no name resolution." >&2
  echo "Connect containers with published ports (-p) or Pod IPs instead." >&2
  exit 1
fi
if [[ "${{args[0]:-}}" == "cp" ]]; then
  # Flags may come first (`docker cp -q src dst`); the display must use the two
  # positional arguments, not args[1]/args[2].
  src=""
  dst=""
  _cp_quiet=0
  for _a in "${{args[@]:1}}"; do
    case "$_a" in
      -q|--quiet) _cp_quiet=1; continue ;;
      -?*|--*) continue ;;
    esac
    if [[ -z "$src" ]]; then
      src="$_a"
    elif [[ -z "$dst" ]]; then
      dst="$_a"
    fi
  done
  _cp_out="$(mktemp)"
  _cp_err="$(mktemp)"
  if [[ -t 2 ]]; then
    printf 'docker-rt: copying %s -> %s ...\\n' "$src" "$dst" >&2
  fi
  # Never route the CLI through `script`: util-linux only takes the command via
  # -c, so `script -q -e /dev/null docker cp …` runs an *interactive shell* and
  # the copy never happens (2026-10-30: "Successfully copied" with no file).
  "$REAL_DOCKER" "${{args[@]}}" >"$_cp_out" 2>"$_cp_err"
  _rc=$?
  _clean_out="$(tr -d '\\000-\\010' < "$_cp_out")"
  _clean_err="$(tr -d '\\000-\\010' < "$_cp_err")"
  # The docker CLI prints "Successfully copied" *before* it returns the error
  # (cli/command/container/cp.go): an error line wins over that summary.
  if printf '%s\\n%s\\n' "$_clean_out" "$_clean_err" | grep -aqE 'Error response from daemon|RIFT_UNAVAILABLE|File too large|No such container|cannot be copied|no such directory'; then
    _rc=1
  fi
  if [[ $_rc -eq 0 ]]; then
    if [[ $_cp_quiet -eq 0 ]]; then
      _success_line="$(printf '%s\\n' "$_clean_out" | grep -a 'Successfully copied' | tail -n 1 | sed -E 's/^.*Successfully copied/Successfully copied/')"
      if [[ -n "$_success_line" ]]; then
        printf '%s\\n' "$_success_line" >&1
      else
        printf 'Successfully copied %s -> %s\\n' "${{src}}" "${{dst}}" >&1
      fi
    fi
    printf '%s\\n' "$_clean_out" | grep -av 'Successfully copied' >&1
    [[ -s "$_cp_err" ]] && cat "$_cp_err" >&2
  else
    printf '%s\\n' "$_clean_out" | grep -av 'Successfully copied' >&1
    [[ -n "$_clean_err" ]] && printf '%s\\n' "$_clean_err" >&2
    if ! printf '%s\\n%s\\n' "$_clean_out" "$_clean_err" | grep -aq '[^[:space:]]'; then
      echo "docker cp failed (exit $_rc, no output from docker; see the docker-rt log)" >&2
    fi
  fi
  rm -f "$_cp_out" "$_cp_err"
  exit $_rc
fi
exec "$REAL_DOCKER" "${{args[@]}}"
"""
    WRAPPER_PATH.write_text(script, encoding="utf-8")
    WRAPPER_PATH.chmod(WRAPPER_PATH.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    rc_path = _shell_rc_path()
    if rc_path.exists():
        lines = rc_path.read_text(encoding="utf-8").splitlines()
    else:
        lines = []
    if PATH_LINE not in lines:
        lines.append("")
        lines.append(PATH_LINE)
        rc_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return WRAPPER_PATH


def ensure_wrapper_installed(*, interactive: bool = True) -> bool:
    """Ensure the docker wrapper is installed and up to date."""
    from .site_hooks import ensure_docker_sdk_timeout_hook

    ensure_docker_sdk_timeout_hook()

    try:
        find_real_docker()
    except RuntimeError as exc:
        print(f"docker-rt startup cancelled: {exc}", file=sys.stderr)
        return False

    installed_version = _wrapper_version()
    if installed_version == WRAPPER_VERSION:
        _warn_wrapper_not_in_path()
        return True

    is_update = installed_version is not None or WRAPPER_PATH.exists()
    if interactive and installed_version is not None:
        print(
            "\nA newer version of the docker wrapper is required "
            f"(current version: {installed_version}, required version: {WRAPPER_VERSION})."
        )
        try:
            answer = input("Update now? [y/N]: ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes"}:
            print("Wrapper update declined; docker-rt startup cancelled.")
            return False
    elif interactive and not is_update:
        print(
            "\npyromind docker-rt needs a local docker wrapper to support "
            "--gpu-card and the docker-rt CLI experience. docker-rt will not "
            "start without it.\n"
            "It will install ~/.pyromind/bin/docker and add it to your PATH."
        )
        try:
            answer = input("Install now? [y/N]: ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes"}:
            print("Wrapper install declined; docker-rt startup cancelled.")
            return False

    path = install_wrapper()
    _warn_wrapper_not_in_path()
    action = "Updated" if is_update else "Installed"
    print(f"{action} docker wrapper: {path}")
    print("New terminals will use it automatically.")
    return True


def uninstall_wrapper() -> bool:
    """Remove the wrapper script and the PATH line from shell rc files."""
    removed = False
    if WRAPPER_PATH.exists():
        WRAPPER_PATH.unlink()
        removed = True
    try:
        WRAPPER_DIR.rmdir()
    except OSError:
        pass

    for rc_path in (
        Path.home() / ".zshrc",
        Path.home() / ".bashrc",
        Path.home() / ".profile",
    ):
        if not rc_path.exists():
            continue
        lines = rc_path.read_text(encoding="utf-8").splitlines()
        filtered = [
            line
            for line in lines
            if not (
                line.strip().startswith("export PATH=")
                and ".pyromind/bin" in line
            )
        ]
        if len(filtered) != len(lines):
            rc_path.write_text("\n".join(filtered) + "\n", encoding="utf-8")
            removed = True
    return removed


def uninstall_main() -> int:
    from .site_hooks import uninstall_docker_sdk_timeout_hook

    wrapper_removed = uninstall_wrapper()
    hook_removed = uninstall_docker_sdk_timeout_hook()
    if wrapper_removed or hook_removed:
        print("Removed docker wrapper, PATH entry, and Docker SDK timeout hook.")
    else:
        print("No docker wrapper or SDK timeout hook found; nothing to remove.")
    return 0


__all__ = [
    "WRAPPER_PATH",
    "ensure_wrapper_installed",
    "find_real_docker",
    "install_wrapper",
    "is_wrapper_installed",
    "uninstall_main",
    "uninstall_wrapper",
]
