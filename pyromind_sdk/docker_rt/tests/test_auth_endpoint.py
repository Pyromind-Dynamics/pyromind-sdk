"""``POST /auth`` lets ``docker login`` store credentials in the CLI config."""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_auth_accepts_a_login_and_returns_status(aiohttp_client) -> None:
    from ..aio_server import create_aio_app

    app = create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)

    resp = await client.post(
        "/auth",
        json={
            "username": "user",
            "password": "secret",
            "serveraddress": "registry.example.com",
        },
    )

    assert resp.status == 200
    body = await resp.json()
    assert body["Status"] == "Login Succeeded"
    assert "secret" not in await resp.text()


@pytest.mark.asyncio
async def test_auth_is_available_on_the_versioned_prefix(aiohttp_client) -> None:
    from ..aio_server import create_aio_app

    app = create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)

    resp = await client.post("/v1.44/auth", json={"username": "user", "password": "x"})

    assert resp.status == 200
    assert (await resp.json())["Status"] == "Login Succeeded"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"username": ""}, {"username": "u"}])
async def test_auth_rejects_a_missing_identity(aiohttp_client, payload) -> None:
    from ..aio_server import create_aio_app

    app = create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)

    resp = await client.post("/auth", json=payload)

    assert resp.status == 400
    assert (await resp.json())["message"] == "invalid auth config"


@pytest.mark.asyncio
async def test_auth_rejects_malformed_json(aiohttp_client) -> None:
    from ..aio_server import create_aio_app

    app = create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)

    resp = await client.post(
        "/auth", data=b"{not json", headers={"Content-Type": "application/json"}
    )

    assert resp.status == 400
