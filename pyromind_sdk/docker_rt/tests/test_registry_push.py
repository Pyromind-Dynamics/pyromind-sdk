"""Unit tests for per-cluster registry resolution and prefix validation.

Push credentials come from the Docker CLI config; docker-rt no longer reads
registry credentials from the environment and never creates ACR repositories.
"""

from __future__ import annotations

import pytest


def _clear(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "DOCKER_RT_BUILD_REGISTRY",
        "DOCKER_RT_REGISTRY_CLUSTER",
        "DOCKER_RT_CLUSTER",
        "PYROMIND_CLUSTER",
        "DOCKER_RT_KUBE_CONTEXT",
        "DOCKER_RT_REGISTRY_NAMESPACE",
        "DOCKER_RT_REGISTRY_USERNAME",
        "DOCKER_RT_REGISTRY_PASSWORD",
        "DOCKER_RT_REGISTRY_DOCKERCONFIG",
        "DOCKER_RT_ACR_ACCESS_KEY_ID",
        "DOCKER_RT_ACR_ACCESS_KEY_SECRET",
        "DOCKER_RT_ACR_INSTANCE_ID",
        "DOCKER_RT_ACR_REGION_ID",
        "DOCKER_RT_ACR_AUTO_CREATE_REPO",
        "DOCKER_RT_ACR_REPO_PUBLIC",
        "ALIBABA_CLOUD_ACCESS_KEY_ID",
        "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "DOCKER_RT_BUILD_REGISTRY_INSECURE",
    ):
        monkeypatch.delenv(name, raising=False)


# --------------------------------------------------------------------------
# prefix resolution
# --------------------------------------------------------------------------


def test_explicit_registry_wins_over_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "cn-east-1")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt/")
    assert registry_push.build_registry() == "reg.example.com/rt"


def test_acr_profile_resolves_namespace_from_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "cn-east-1")
    # 期望值从 profile 配置推导，测试文件里不写死具体 namespace
    profile = registry_push.registry_profile("cn-east-1")
    assert registry_push.build_registry() == (
        f"{profile.host}/{registry_push.registry_namespace(profile, 'cn-east-1')}"
    )


def test_dockerhub_profile_requires_an_explicit_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "us-west-1")
    with pytest.raises(registry_push.RegistryConfigError) as excinfo:
        registry_push.build_registry()
    assert "DOCKER_RT_REGISTRY_NAMESPACE" in str(excinfo.value)

    monkeypatch.setenv("DOCKER_RT_REGISTRY_NAMESPACE", "my-user")
    assert registry_push.build_registry() == "docker.io/my-user"


def test_unknown_cluster_falls_back_to_generic(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "eu-central-9")
    assert registry_push.build_registry() == ""
    assert registry_push.registry_profile().kind == "generic"


def test_cluster_inferred_from_kube_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_KUBE_CONTEXT", "arn:aws:eks:us-west-2:123:cluster/prod")
    assert registry_push.current_cluster() == "us-west-2"


def test_pyromind_cluster_is_used_for_the_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """PYROMIND_CLUSTER 是 daemon 已有的变量，dex 通常顺手导出。

    早期只认 DOCKER_RT_* 三个名，真实部署（daemon 由 bootstrap 拉起，环境里
    只有 PYROMIND_CLUSTER）永远匹配不到 profile，于是静默退化成 GENERIC_PROFILE，
    push 前缀还得手工设 —— 集群明明是已知的。
    """
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "us-west-1")
    assert registry_push.current_cluster() == "us-west-1"
    assert registry_push.registry_profile().kind == "dockerhub"


def test_pyromind_cluster_stage_suffix_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    """``us-west-1`` 里的 ``#pre`` 是环境/stage 后缀，profile 表按裸集群 id 索引。"""
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "us-west-1")
    assert registry_push.normalise_cluster("us-west-1") == "us-west-1"
    assert registry_push.current_cluster() == "us-west-1"
    assert registry_push.registry_profile().kind == "dockerhub"

    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#prod")
    assert registry_push.current_cluster() == "cn-east-1"
    assert registry_push.registry_profile().kind == "acr"
    # 期望值从 profile 配置推导，测试文件里不写死具体 namespace
    acr_profile = registry_push.registry_profile("cn-east-1")
    assert registry_push.build_registry() == (
        f"{acr_profile.host}/{registry_push.registry_namespace(acr_profile, 'cn-east-1')}"
    )


def test_normalise_cluster_tolerates_kube_context_and_unknowns() -> None:
    from ..backend import registry_push

    assert registry_push.normalise_cluster("  us-west-2  ") == "us-west-2"
    assert registry_push.normalise_cluster("arn:aws:eks:us-west-2:123:cluster/prod") == "us-west-2"
    assert registry_push.normalise_cluster("eu-central-9#pre") == "eu-central-9"
    assert registry_push.normalise_cluster("") == ""
    # 未知集群原样返回，由 registry_profile() 落到 GENERIC_PROFILE。
    assert registry_push.registry_profile("eu-central-9").kind == "generic"


def test_explicit_docker_rt_cluster_beats_pyromind_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "us-west-1")
    monkeypatch.setenv("DOCKER_RT_CLUSTER", "cn-east-1")
    assert registry_push.current_cluster() == "cn-east-1"


def test_dockerhub_host_spellings(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "us-west-2")
    hosts = registry_push.registry_hosts_for("docker.io/my-user")
    for spelling in registry_push.DOCKER_HUB_AUTH_KEYS:
        assert spelling in hosts


def test_acr_host_spellings_include_vpc_and_public(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "cn-east-1")
    hosts = registry_push.registry_hosts_for(
        "pyromind-registry-vpc.cn-shanghai.cr.aliyuncs.com/my-team"
    )
    assert "pyromind-registry-vpc.cn-shanghai.cr.aliyuncs.com" in hosts
    assert "pyromind-registry.cn-shanghai.cr.aliyuncs.com" in hosts

def test_registry_prefix_error_catches_a_host_only_acr_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ACR 必须 ``<host>/<namespace>/<repo>``；只给 host 会把 repo 名当成 namespace。

    2026-10-09 实测：用户设 ``DOCKER_RT_BUILD_REGISTRY=pyromind-registry.cn-shanghai.cr.aliyuncs.com``，
    推 ``…/my-console:dev-5``（少了 ``/my-team``）→ kaniko 构建 91 秒全成功，
    最后一行才 ``401 Unauthorized``；而同一个 host 的 ``docker login`` 是成功的。
    这条要在**构建之前**拒绝，并告诉用户该写什么。
    """
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#pre")

    # 用户当时那个值（公网 host，profile 里是 public_host）
    error = registry_push.registry_prefix_error(
        "pyromind-registry.cn-shanghai.cr.aliyuncs.com"
    )
    assert error
    assert "401" in error
    # 措辞不能读成"代码要替你填 pyromind" —— 命名空间由参数给，且哪个都行
    assert "entirely yours to choose" in error
    assert "Nothing is appended for you" in error

    # VPC host 也一样
    assert registry_push.registry_prefix_error(
        "pyromind-registry-vpc.cn-shanghai.cr.aliyuncs.com"
    )

    # 带命名空间就没事；推**别的** registry 也不按 ACR 的规矩评判
    assert (
        registry_push.registry_prefix_error(
            "pyromind-registry.cn-shanghai.cr.aliyuncs.com/my-team"
        )
        is None
    )
    assert registry_push.registry_prefix_error("myharbor.example.com") is None
    assert registry_push.registry_prefix_error("") is None


def test_registry_prefix_error_accepts_any_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """命名空间是**参数**里给的东西，用户可以随便换 —— 换命名空间不该改代码。

    用户原话（2026-10-09）："你不要默认加吧，还像以前一样，在参数中，
    不然这样以后换命名空间或者推送不同的命名空间还要改代码，很麻烦"。
    所以这个检查只做一件事：**前缀里得有命名空间**；是哪个、有几个，都由参数决定。
    """
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#pre")

    for prefix in (
        "pyromind-registry.cn-shanghai.cr.aliyuncs.com/other-ns",
        "pyromind-registry.cn-shanghai.cr.aliyuncs.com/team/sub",
        "pyromind-registry-vpc.cn-shanghai.cr.aliyuncs.com/a",
    ):
        assert registry_push.registry_prefix_error(prefix) is None, prefix


def test_registry_prefix_error_is_acr_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker Hub / 未知 registry 集群不做这个判断（各有各的规矩）。"""
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "us-west-2")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_NAMESPACE", "my-user")
    assert registry_push.registry_prefix_error("docker.io") is None


def test_unknown_env_warnings_name_the_typo() -> None:
    """拼错的变量会被静默忽略 —— 必须连 did-you-mean 一起点出来。"""
    from ..backend import registry_push

    warnings = registry_push.unknown_env_warnings(
        {
            "DOCKER_RT_REGISTRY_NAMESPCAE": "oops",
            "DOCKER_RT_ACR_ACCESS_KEY_ID": "legacy",
            "PATH": "/usr/bin",
            "SOMETHING_ELSE": "not ours",
        }
    )
    text = "\n".join(warnings)
    assert "DOCKER_RT_REGISTRY_NAMESPCAE" in text
    assert "did you mean DOCKER_RT_REGISTRY_NAMESPACE?" in text
    # ACR 自动建仓已移除，这类变量不再被读取，必须如实报告
    assert "DOCKER_RT_ACR_ACCESS_KEY_ID" in text
    assert "never reads it" in text
    assert "PATH" not in text
    assert "SOMETHING_ELSE" not in text


def test_the_known_env_list_covers_every_name_the_code_reads() -> None:
    """``KNOWN_*`` 必须覆盖代码真正读的那些名字，否则会有误报。

    这条是自查：扫 ``registry_push.py`` 里的 ``_env("DOCKER_RT_...")`` 字面量，
    任何一个不在白名单里都会让上面那个体检把**正确**的变量报成拼错的。
    """
    import re
    from pathlib import Path

    from ..backend import registry_push

    source = Path(registry_push.__file__).read_text(encoding="utf-8")
    read_names = set(re.findall(r'_env\(\s*"(DOCKER_RT_[A-Z0-9_]+)"', source))
    assert read_names, "没扫到任何 _env(\"DOCKER_RT_...\") —— 正则或代码结构变了"
    known = set(registry_push.KNOWN_ENV)
    assert read_names <= known, f"这些变量代码会读但不在白名单里：{sorted(read_names - known)}"
