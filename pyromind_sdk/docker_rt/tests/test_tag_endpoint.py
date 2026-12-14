"""``POST /images/{name}/tag`` — docker tag records names, never copies archives."""

from __future__ import annotations

import json

import pytest


def _entry(
    tag: str,
    *,
    archive: str = "docker_images/src.tar",
    config_digest: str = "sha256:" + "c" * 64,
) -> dict[str, object]:
    return {
        "tag": tag,
        "archive": archive,
        "digest": "sha256:" + "d" * 64,
        "config_digest": config_digest,
        "size": 123,
        "created": 111,
    }


@pytest.fixture
def image_state(monkeypatch, tmp_path):
    """In-memory image index + empty local cache: no MinIO, no ~/.docker-rt."""
    from ..backend import build_sandbox, context_staging, image_meta

    state: dict[str, object] = {"images": [], "meta_calls": []}
    monkeypatch.setattr(build_sandbox, "image_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(image_meta, "forget", lambda *args, **kwargs: None)

    def read(cluster=None):
        images = state["images"]
        if not images:
            return None
        return {
            "version": 1,
            "images": [dict(item) for item in images],
            "complete": True,
        }

    def write(images, *, complete, cluster=None):
        state["images"] = [dict(item) for item in images]
        return {
            "version": 1,
            "images": [dict(item) for item in images],
            "complete": complete,
        }

    monkeypatch.setattr(context_staging, "read_image_index", read)
    monkeypatch.setattr(context_staging, "_write_image_index", write)
    monkeypatch.setattr(
        context_staging,
        "list_workspace_images",
        lambda *args, **kwargs: [dict(item) for item in state["images"]],
    )
    monkeypatch.setattr(
        context_staging,
        "append_image_meta_tags",
        lambda **kwargs: state["meta_calls"].append(kwargs) or True,
    )
    return state


@pytest.mark.asyncio
async def test_tag_records_an_alias_without_copying_the_archive(
    aiohttp_client, image_state
) -> None:
    from ..aio_server import create_aio_app

    source = "docker.io/ns/app:1"
    target = "namespace_1/sandbox_example:test-01"
    image_state["images"] = [_entry(source)]

    app = create_aio_app(run_reconcile=False)
    app["store"].register_image(source)
    client = await aiohttp_client(app)

    resp = await client.post(
        "/images/docker.io/ns/app:1/tag"
        "?repo=namespace_1/sandbox_example&tag=test-01"
    )

    assert resp.status == 201, await resp.text()
    assert await resp.text() == ""
    tags = [str(item["tag"]) for item in image_state["images"]]
    assert tags == [source, target]
    assert image_state["meta_calls"][-1]["archive"] == "docker_images/src.tar"
    assert image_state["meta_calls"][-1]["tags"] == [target]

    inspected = await client.get(f"/images/{target}/json")
    assert inspected.status == 200
    body = await inspected.json()
    assert body["RepoTags"] == [target]
    assert body["Id"] == "sha256:" + "c" * 64

    listing = await (await client.get("/images/json")).json()
    listed = {tag for img in listing for tag in (img.get("RepoTags") or [])}
    assert {source, target} <= listed

    tag_events = [e for e in app["events"].since(0) if e.action == "tag"]
    assert tag_events and tag_events[-1].actor_id == target


@pytest.mark.asyncio
async def test_tag_resolves_the_source_by_full_and_short_image_id(
    aiohttp_client, image_state
) -> None:
    from ..aio_server import create_aio_app

    source = "docker.io/ns/app:1"
    image_state["images"] = [
        _entry(source, config_digest="sha256:" + "a" * 64)
    ]
    app = create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)

    for ref in ("sha256:" + "a" * 64, "a" * 12):
        resp = await client.post(f"/images/{ref}/tag?repo=ns/app&tag=from-id")
        assert resp.status == 201, await resp.text()

    assert any(
        str(item["tag"]) == "ns/app:from-id" for item in image_state["images"]
    )


@pytest.mark.asyncio
async def test_tag_same_repo_name_in_another_namespace_is_not_a_noop(
    aiohttp_client, image_state
) -> None:
    """``docker tag library/app alice/app`` 是有效的重命名，不能静默 no-op。"""
    from ..aio_server import create_aio_app

    source = "gemini-web-to-api:test-99"
    target = "jiangwc3439/gemini-web-to-api:test-99"
    image_state["images"] = [_entry(source)]
    app = create_aio_app(run_reconcile=False)
    app["store"].register_image(source)
    client = await aiohttp_client(app)

    resp = await client.post(
        "/images/gemini-web-to-api:test-99/tag"
        "?repo=jiangwc3439/gemini-web-to-api&tag=test-99"
    )

    assert resp.status == 201, await resp.text()
    tags = [str(item["tag"]) for item in image_state["images"]]
    assert tags == [source, target]
    assert image_state["meta_calls"][-1]["tags"] == [target]


@pytest.mark.asyncio
async def test_tag_normalizes_a_legacy_cache_sidecar_archive(
    aiohttp_client, image_state, tmp_path
) -> None:
    """缓存 sidecar 里的 workspace/ 前缀不能传播进索引（DRT-027/DRT-029 根因）。"""
    from ..aio_server import create_aio_app

    source = "docker.io/drtretag/ubuntu:1"
    target = "docker.io/zhaona8304/ubuntu:1"
    archive_name = "docker.io_drtretag_ubuntu_1.tar"
    (tmp_path / archive_name).write_bytes(b"x")
    (tmp_path / f"{archive_name}.meta.json").write_text(
        json.dumps(
            {
                "tags": [source],
                "archive": f"workspace/docker_images/{archive_name}",
                "size": 1,
                "created": 1,
            }
        ),
        encoding="utf-8",
    )
    image_state["images"] = [_entry(source, archive=f"docker_images/{archive_name}")]
    app = create_aio_app(run_reconcile=False)
    app["store"].register_image(source)
    client = await aiohttp_client(app)

    resp = await client.post(
        "/images/docker.io/drtretag/ubuntu:1/tag"
        "?repo=docker.io/zhaona8304/ubuntu&tag=1"
    )

    assert resp.status == 201, await resp.text()
    by_tag = {item["tag"]: item for item in image_state["images"]}
    assert by_tag[target]["archive"] == f"docker_images/{archive_name}"
    assert image_state["meta_calls"][-1]["archive"] == f"docker_images/{archive_name}"


@pytest.mark.asyncio
async def test_tag_uses_a_workspace_scan_when_the_index_is_not_ready(
    aiohttp_client, image_state, monkeypatch
) -> None:
    """daemon 刚启动、索引还没生成时，docker tag 仍要落到归档条目。"""
    from ..aio_server import create_aio_app
    from ..backend import context_staging

    source = "gemini-web-to-api:test-99"
    target = "jiangwc3439/gemini-web-to-api:test-99"
    scanned = [_entry(source, archive="docker_images/app.tar")]
    monkeypatch.setattr(
        context_staging,
        "list_workspace_images",
        lambda *args, **kwargs: list(scanned),
    )

    app = create_aio_app(run_reconcile=False)
    app["store"].register_image(source)
    client = await aiohttp_client(app)

    resp = await client.post(
        "/images/gemini-web-to-api:test-99/tag"
        "?repo=jiangwc3439/gemini-web-to-api&tag=test-99"
    )

    assert resp.status == 201, await resp.text()
    tags = [str(item["tag"]) for item in image_state["images"]]
    assert target in tags
    assert image_state["meta_calls"][-1]["tags"] == [target]


@pytest.mark.asyncio
async def test_tag_of_an_unknown_image_is_a_404(aiohttp_client, image_state) -> None:
    from ..aio_server import create_aio_app

    app = create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)

    resp = await client.post("/images/nope/tag?repo=ns/app&tag=1")

    assert resp.status == 404
    body = await resp.json()
    assert body["message"] == "No such image: nope"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("tag=1", "repository name must have at least one component"),
        ("repo=&tag=1", "repository name must have at least one component"),
        ("repo=MyApp&tag=1", "repository name must be lowercase"),
        ("repo=ns/App&tag=1", "repository name must be lowercase"),
        ("repo=ns/app&tag=-bad", "invalid reference format"),
        ("repo=ns/app&tag=" + "x" * 129, "invalid reference format"),
        (
            "repo=ns/app@sha256:" + "a" * 64 + "&tag=1",
            "invalid reference format",
        ),
        ("repo=localhost:notaport/app&tag=1", "invalid reference format"),
    ],
)
@pytest.mark.asyncio
async def test_tag_rejects_invalid_targets(
    aiohttp_client, image_state, query: str, expected: str
) -> None:
    from ..aio_server import create_aio_app

    app = create_aio_app(run_reconcile=False)
    app["store"].register_image("src:1")
    client = await aiohttp_client(app)

    resp = await client.post(f"/images/src:1/tag?{query}")

    assert resp.status == 400
    body = await resp.json()
    assert expected in body["message"]


@pytest.mark.asyncio
async def test_tag_defaults_to_latest_and_accepts_embedded_and_legacy_repo(
    aiohttp_client, image_state
) -> None:
    from ..aio_server import create_aio_app

    app = create_aio_app(run_reconcile=False)
    app["store"].register_image("src:1")
    client = await aiohttp_client(app)

    cases = [
        ("/images/src:1/tag?repo=myapp", "myapp:latest"),
        ("/images/src:1/tag?repository=legacy&tag=v2", "legacy:v2"),
        (
            "/images/src:1/tag?repo=localhost:5000/a/b",
            "localhost:5000/a/b:latest",
        ),
        ("/images/src:1/tag?repo=embedded:v3", "embedded:v3"),
    ]
    for url, target in cases:
        resp = await client.post(url)
        assert resp.status == 201, (url, await resp.text())
        assert target in app["store"].registered_images()


@pytest.mark.asyncio
async def test_tag_moves_a_target_but_keeps_its_other_tags(
    aiohttp_client, image_state
) -> None:
    from ..aio_server import create_aio_app

    source = "docker.io/ns/a:1"
    target = "docker.io/ns/b:1"
    image_state["images"] = [
        _entry(source, archive="docker_images/a.tar"),
        _entry(target, archive="docker_images/b.tar"),
        _entry("docker.io/ns/b:keep", archive="docker_images/b.tar"),
    ]
    app = create_aio_app(run_reconcile=False)
    app["store"].register_image(source)
    client = await aiohttp_client(app)

    resp = await client.post(
        "/images/docker.io/ns/a:1/tag?repo=docker.io/ns/b&tag=1"
    )
    assert resp.status == 201, await resp.text()

    by_tag = {str(item["tag"]): item for item in image_state["images"]}
    assert by_tag[target]["archive"] == "docker_images/a.tar"
    assert by_tag["docker.io/ns/a:1"]["archive"] == "docker_images/a.tar"
    assert by_tag["docker.io/ns/b:keep"]["archive"] == "docker_images/b.tar"


@pytest.mark.asyncio
async def test_rmi_of_a_tag_keeps_the_shared_archive(
    aiohttp_client, image_state
) -> None:
    from ..aio_server import create_aio_app

    source = "docker.io/ns/app:1"
    target = "docker.io/ns/app:copy"
    image_state["images"] = [_entry(source)]
    app = create_aio_app(run_reconcile=False)
    app["store"].register_image(source)
    client = await aiohttp_client(app)

    assert (
        await client.post("/images/docker.io/ns/app:1/tag?repo=docker.io/ns/app&tag=copy")
    ).status == 201
    assert (
        await client.delete("/images/docker.io/ns/app:copy")
    ).status == 200

    assert [str(item["tag"]) for item in image_state["images"]] == [source]


@pytest.mark.asyncio
async def test_tag_of_a_pull_stub_only_registers_the_name(
    aiohttp_client, image_state
) -> None:
    from ..aio_server import create_aio_app

    app = create_aio_app(run_reconcile=False)
    app["store"].register_image("pulled:1")
    client = await aiohttp_client(app)

    resp = await client.post("/images/pulled:1/tag?repo=alias&tag=1")
    assert resp.status == 201
    assert "alias:1" in app["store"].registered_images()
    assert image_state["images"] == []
    assert image_state["meta_calls"] == []


@pytest.mark.asyncio
async def test_tag_is_available_on_the_versioned_api_prefix(
    aiohttp_client, image_state
) -> None:
    from ..aio_server import create_aio_app

    app = create_aio_app(run_reconcile=False)
    app["store"].register_image("src:1")
    client = await aiohttp_client(app)

    resp = await client.post("/v1.44/images/src:1/tag?repo=ns/app&tag=1")
    assert resp.status == 201, await resp.text()


def test_parse_target_reference_accepts_ipv6_host() -> None:
    """push 侧支持 [::1]:5000，docker tag 目标也必须接受同样的写法。"""
    from ..api import images as images_mod

    target, error = images_mod.parse_target_reference("[::1]:5000/app", "v1")

    assert error is None
    assert target == "[::1]:5000/app:v1"


def test_parse_target_reference_rejects_malformed_ipv6_host() -> None:
    from ..api import images as images_mod

    target, error = images_mod.parse_target_reference("[::zz]:5000/app", "v1")

    assert target is None
    assert error == "invalid reference format"
