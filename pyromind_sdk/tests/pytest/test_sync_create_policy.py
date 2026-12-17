"""同步客户端非幂等请求关闭自动重试。"""

from __future__ import annotations

import pytest
import requests

from pyromind_sdk.client.base import PyroMindAPIError
from pyromind_sdk.client.sandbox import SandboxClient


class _FakeSession:
    def __init__(self, exc: Exception | None = None):
        self.calls = 0
        self._exc = exc

    def request(self, **kwargs):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return None


def test_post_retry_false_uses_no_retry_session():
    client = SandboxClient(api_key="test-key", base_url="http://example.test/api/v1")
    client._tokens = None
    main_session = _FakeSession()
    no_retry_session = _FakeSession(requests.exceptions.ConnectionError("boom"))
    client.session = main_session
    client._no_retry_session = no_retry_session

    with pytest.raises(PyroMindAPIError):
        client.post("/sandboxes/sb-1/snapshots", retry=False)

    assert main_session.calls == 0
    assert no_retry_session.calls == 1


def test_no_retry_session_adapter_does_not_retry():
    client = SandboxClient(api_key="test-key", base_url="http://example.test/api/v1")
    try:
        adapter = client._no_retry_session.get_adapter("https://example.test")
        assert adapter.max_retries.total == 0
        assert not adapter.max_retries.is_retry("POST", 503)
    finally:
        client.close()
