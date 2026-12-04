"""``docker_images/index.json`` — local workspace index and sidecars."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from ..backend import context_staging as cs
from ..backend import kaniko


def _tar(tag: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in (("cfg.json", b"{}"), ("lyr.tar.gz", b"layer" * 50)):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        manifest = json.dumps(
            [{"Config": "cfg.json", "RepoTags": [tag], "Layers": ["lyr.tar.gz"]}]
        ).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(manifest)
        tf.addfile(info, io.BytesIO(manifest))
    return buf.getvalue()


def _wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    images = tmp_path / "docker_images"
    images.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_WORKSPACE", str(tmp_path))
    cs._INDEX_CACHE.clear()
    return images


def _archive(
    images: Path,
    tag: str,
    *,
    sidecar: bool = True,
    payload: bytes | None = None,
    created: int = 123,
) -> Path:
    path = images / kaniko.image_archive_name(tag)
    path.write_bytes(payload if payload is not None else _tar(tag))
    if sidecar:
        Path(str(path) + cs.IMAGE_META_SUFFIX).write_text(
            json.dumps(
                {
                    "tags": [tag],
                    "digest": "sha256:" + "d" * 64,
                    "config_digest": "sha256:" + "c" * 64,
                    "size": path.stat().st_size,
                    "created": created,
                }
            ),
            encoding="utf-8",
        )
    return path


def test_scan_fills_the_index_when_missing(monkeypatch, tmp_path) -> None:
    images = _wire(monkeypatch, tmp_path)
    _archive(images, "docker.io/ns/a:1")
    _archive(images, "docker.io/ns/b:2", created=456)

    entries = cs.list_workspace_images()

    assert [entry["tag"] for entry in entries] == [
        "docker.io/ns/a:1",
        "docker.io/ns/b:2",
    ]
    by_tag = {entry["tag"]: entry for entry in entries}
    assert by_tag["docker.io/ns/a:1"]["archive"] == (
        f"docker_images/{kaniko.image_archive_name('docker.io/ns/a:1')}"
    )
    assert by_tag["docker.io/ns/b:2"]["created"] == 456
    index = json.loads((images / "index.json").read_text(encoding="utf-8"))
    assert index["complete"] is True
    assert len(index["images"]) == 2


def test_existing_complete_index_is_not_rescanned(monkeypatch, tmp_path) -> None:
    images = _wire(monkeypatch, tmp_path)
    _archive(images, "docker.io/ns/a:1")
    assert [e["tag"] for e in cs.list_workspace_images()] == ["docker.io/ns/a:1"]

    _archive(images, "docker.io/ns/b:2")
    assert [e["tag"] for e in cs.list_workspace_images()] == ["docker.io/ns/a:1"]


def test_build_upsert_is_incomplete_until_the_first_listing(monkeypatch, tmp_path) -> None:
    images = _wire(monkeypatch, tmp_path)
    _archive(images, "docker.io/ns/new:1", sidecar=False)

    doc = cs.upsert_image_index(
        tags=["docker.io/ns/new:1"],
        archive=f"docker_images/{kaniko.image_archive_name('docker.io/ns/new:1')}",
        size=42,
        created=222,
    )
    assert doc["complete"] is False

    entries = cs.list_workspace_images()
    assert [entry["tag"] for entry in entries] == ["docker.io/ns/new:1"]


def test_upsert_keeps_a_complete_index_and_siblings(monkeypatch, tmp_path) -> None:
    images = _wire(monkeypatch, tmp_path)
    archive = f"docker_images/{kaniko.image_archive_name('docker.io/ns/app:1')}"
    cs.write_image_index([], complete=True)
    cs.upsert_image_index(tags=["docker.io/ns/app:1"], archive=archive, size=10)

    entry = cs.lookup_image_archive("docker.io/ns/app:1")
    assert entry is not None
    cs.add_image_tag(source_entry=entry, target_tag="docker.io/ns/app:2")

    doc = cs.upsert_image_index(tags=["docker.io/ns/app:1"], archive=archive, size=20, created=99)

    by_tag = {item["tag"]: item for item in doc["images"]}
    assert set(by_tag) == {"docker.io/ns/app:1", "docker.io/ns/app:2"}
    assert by_tag["docker.io/ns/app:2"]["size"] == 20
    assert doc["complete"] is True


def test_lookup_tolerates_the_docker_library_prefix(monkeypatch, tmp_path) -> None:
    _wire(monkeypatch, tmp_path)
    cs.upsert_image_index(
        tags=["docker.io/ns/app:1"], archive="docker_images/app.tar"
    )

    assert cs.lookup_image_archive("ns/app:1") is not None


def test_unreadable_archive_does_not_hide_the_others(monkeypatch, tmp_path) -> None:
    images = _wire(monkeypatch, tmp_path)
    _archive(images, "docker.io/ns/a:1")
    (images / "broken.tar").write_bytes(b"not a tar at all")

    entries = cs.list_workspace_images()
    assert [entry["tag"] for entry in entries] == ["docker.io/ns/a:1"]


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, "0B"),
        (999, "999B"),
        (12345, "12.3kB"),
        (111111, "111kB"),
        (1500000, "1.5MB"),
        (10952192, "11MB"),
        (1234567890, "1.23GB"),
    ],
)
def test_human_size_matches_docker_units(size: int, expected: str) -> None:
    assert cs.human_size(size) == expected


def test_index_entries_carry_a_readable_size(monkeypatch, tmp_path) -> None:
    images = _wire(monkeypatch, tmp_path)
    path = _archive(images, "docker.io/ns/a:1")

    entry = cs.list_workspace_images()[0]
    assert entry["size"] == path.stat().st_size
    assert entry["size_human"] == cs.human_size(entry["size"])


def test_archive_size_reads_the_local_file(monkeypatch, tmp_path) -> None:
    images = _wire(monkeypatch, tmp_path)
    path = _archive(images, "docker.io/ns/a:1")
    archive = f"docker_images/{path.name}"

    assert cs.archive_size(archive) == path.stat().st_size
    assert cs.archive_size("docker_images/missing.tar") is None


def test_set_image_index_size_repairs_a_zero_entry(monkeypatch, tmp_path) -> None:
    _wire(monkeypatch, tmp_path)
    cs.upsert_image_index(tags=["docker.io/ns/app:1"], archive="docker_images/app.tar")

    assert cs.set_image_index_size("docker.io/ns/app:1", 10952704) is True
    entry = cs.read_image_index()["images"][0]
    assert (entry["size"], entry["size_human"]) == (10952704, "11MB")
    assert cs.set_image_index_size("docker.io/ns/app:1", 10952704) is False


def test_write_image_meta_merges_existing_tags(monkeypatch, tmp_path) -> None:
    images = _wire(monkeypatch, tmp_path)
    path = _archive(images, "docker.io/ns/app:1")

    cs.write_image_meta(tag="docker.io/ns/app:1", size=7)
    cs.write_image_meta(tag="docker.io/ns/app:2", size=7)

    meta = json.loads(Path(str(path) + cs.IMAGE_META_SUFFIX).read_text(encoding="utf-8"))
    assert meta["tags"] == ["docker.io/ns/app:1"]
    # The second call targets a different archive name; the first sidecar keeps
    # its own tag.
    second = images / kaniko.image_archive_name("docker.io/ns/app:2")
    meta2 = json.loads(Path(str(second) + cs.IMAGE_META_SUFFIX).read_text(encoding="utf-8"))
    assert meta2["tags"] == ["docker.io/ns/app:2"]


def test_add_image_tag_keeps_siblings_and_moves_a_target(monkeypatch, tmp_path) -> None:
    _wire(monkeypatch, tmp_path)
    cs.write_image_index([], complete=True)
    cs.upsert_image_index(tags=["docker.io/ns/a:1"], archive="docker_images/a.tar")
    cs.upsert_image_index(
        tags=["docker.io/ns/b:1", "docker.io/ns/b:keep"], archive="docker_images/b.tar"
    )

    entry = cs.lookup_image_archive("docker.io/ns/a:1")
    assert entry is not None
    cs.add_image_tag(source_entry=entry, target_tag="docker.io/ns/b:1")

    by_tag = {item["tag"]: item for item in cs.read_image_index()["images"]}
    assert by_tag["docker.io/ns/b:1"]["archive"] == "docker_images/a.tar"
    assert by_tag["docker.io/ns/b:keep"]["archive"] == "docker_images/b.tar"
    assert by_tag["docker.io/ns/a:1"]["archive"] == "docker_images/a.tar"


def test_tags_equivalent_only_folds_docker_hub_prefixes() -> None:
    # Docker Hub 的三种官方写法互通
    assert cs.tags_equivalent("app:1", "docker.io/library/app:1")
    assert cs.tags_equivalent("app:1", "library/app:1")
    assert cs.tags_equivalent("docker.io/ns/app:1", "ns/app:1")
    # 不同命名空间只是最后一段同名，不能当成同一个 tag
    assert not cs.tags_equivalent("app:1", "ns/app:1")
    assert not cs.tags_equivalent("alice/app:1", "bob/app:1")


def test_lookup_does_not_cross_namespaces(monkeypatch, tmp_path) -> None:
    """push ``alice/app`` 不能被模糊匹配到 ``library/app`` 的归档。"""
    _wire(monkeypatch, tmp_path)
    cs.write_image_index([], complete=True)
    cs.upsert_image_index(
        tags=["docker.io/library/app:1"], archive="docker_images/app.tar"
    )

    assert cs.lookup_image_archive("alice/app:1") is None
    assert cs.lookup_image_archive("docker.io/library/app:1") is not None


def test_add_image_tag_keeps_same_name_in_another_namespace(monkeypatch, tmp_path) -> None:
    """``docker tag library/app`` → ``alice/app`` 不能覆盖或替换原条目。"""
    _wire(monkeypatch, tmp_path)
    cs.write_image_index([], complete=True)
    cs.upsert_image_index(
        tags=["docker.io/library/app:1"], archive="docker_images/app.tar"
    )

    entry = cs.lookup_image_archive("docker.io/library/app:1")
    assert entry is not None
    cs.add_image_tag(source_entry=entry, target_tag="alice/app:1")

    by_tag = {item["tag"]: item for item in cs.read_image_index()["images"]}
    assert by_tag["docker.io/library/app:1"]["archive"] == "docker_images/app.tar"
    assert by_tag["alice/app:1"]["archive"] == "docker_images/app.tar"


def test_append_image_meta_tags_merges_and_recreates(monkeypatch, tmp_path) -> None:
    images = _wire(monkeypatch, tmp_path)
    _archive(images, "docker.io/ns/app:1")

    assert cs.append_image_meta_tags(
        archive=f"docker_images/{kaniko.image_archive_name('docker.io/ns/app:1')}",
        tags=["docker.io/ns/app:2"],
        entry={"digest": "sha256:new", "size": 99, "created": 9},
    )
    meta = json.loads(
        (images / f"{kaniko.image_archive_name('docker.io/ns/app:1')}.meta.json").read_text()
    )
    assert meta["tags"] == ["docker.io/ns/app:1", "docker.io/ns/app:2"]
    assert meta["digest"] == "sha256:" + "d" * 64

    assert cs.append_image_meta_tags(
        archive="docker_images/missing.tar", tags=["x:1"], entry={"size": 3}
    )
    recreated = json.loads((images / "missing.tar.meta.json").read_text())
    assert recreated["tags"] == ["x:1"]


def test_remove_image_from_index_reports_live_archives(monkeypatch, tmp_path) -> None:
    _wire(monkeypatch, tmp_path)
    cs.upsert_image_index(tags=["docker.io/ns/a:1", "docker.io/ns/a:2"], archive="docker_images/a.tar")

    removed, live = cs.remove_image_from_index(tags=["docker.io/ns/a:1"])

    assert [item["tag"] for item in removed] == ["docker.io/ns/a:1"]
    assert live == {"docker_images/a.tar"}
    assert [item["tag"] for item in cs.read_image_index()["images"]] == [
        "docker.io/ns/a:2"
    ]


def test_refresh_rescans_the_directory(monkeypatch, tmp_path) -> None:
    images = _wire(monkeypatch, tmp_path)
    _archive(images, "docker.io/ns/a:1")
    assert [e["tag"] for e in cs.list_workspace_images()] == ["docker.io/ns/a:1"]

    _archive(images, "docker.io/ns/b:2")
    assert [e["tag"] for e in cs.list_workspace_images(refresh=True)] == [
        "docker.io/ns/a:1",
        "docker.io/ns/b:2",
    ]


def test_normalize_archive_key_handles_legacy_shapes(monkeypatch, tmp_path) -> None:
    _wire(monkeypatch, tmp_path)
    assert cs.normalize_archive_key("") == ""
    assert cs.normalize_archive_key("docker_images/a.tar") == "docker_images/a.tar"
    assert cs.normalize_archive_key("workspace/docker_images/a.tar") == (
        "docker_images/a.tar"
    )
    assert cs.normalize_archive_key("/workspace/docker_images/a.tar") == (
        "docker_images/a.tar"
    )
    assert cs.normalize_archive_key(
        str(tmp_path / "docker_images/a.tar")
    ) == "docker_images/a.tar"
    assert cs.normalize_archive_key("other/a.tar") == "other/a.tar"


def test_read_index_repairs_a_legacy_archive_prefix(monkeypatch, tmp_path) -> None:
    """旧版本 tag 写进索引的 workspace/ 前缀，读的时候要还原。"""
    images = _wire(monkeypatch, tmp_path)
    (images / "index.json").write_text(
        json.dumps(
            {
                "version": cs.IMAGE_INDEX_VERSION,
                "complete": True,
                "images": [
                    {
                        "tag": "docker.io/ns/app:1",
                        "archive": "workspace/docker_images/app.tar",
                        "size": 1,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    cs._INDEX_CACHE.clear()

    entry = cs.lookup_image_archive("docker.io/ns/app:1")

    assert entry is not None
    assert entry["archive"] == "docker_images/app.tar"


def test_append_image_meta_tags_never_creates_a_nested_workspace_dir(
    monkeypatch, tmp_path
) -> None:
    """归档 key 带 workspace/ 前缀时，sidecar 仍要落在 docker_images/ 下。"""
    images = _wire(monkeypatch, tmp_path)
    _archive(images, "docker.io/ns/app:1")
    archive_name = kaniko.image_archive_name("docker.io/ns/app:1")

    assert cs.append_image_meta_tags(
        archive=f"workspace/docker_images/{archive_name}",
        tags=["docker.io/ns/app:2"],
    )

    meta = json.loads((images / f"{archive_name}.meta.json").read_text(encoding="utf-8"))
    assert meta["tags"] == ["docker.io/ns/app:1", "docker.io/ns/app:2"]
    assert not (tmp_path / "workspace").exists()
