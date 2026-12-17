"""同步客户端非幂等请求关闭自动重试。"""

from __future__ import annotations

import pytest
import requests
from urllib3.exceptions import ReadTimeoutError

from pyromind_sdk.client.base import PyroMindAPIError
from pyromind_sdk.client.sandbox import SandboxClient


def test_post_retry_false_disables_retry_only_during_request(monkeypatch):
    client = SandboxClient(api_key="test-key", base_url="http://example.test/api/v1")
    try:
        calls = []

        def request(method, url, **kwargs):
            policy = client.session.get_adapter(url).max_retries
            assert not policy.is_retry(method, 503)
            error = ReadTimeoutError(None, url, "response lost")
            with pytest.raises(ReadTimeoutError):
                policy.increment(method=method, url=url, error=error)
            calls.append((method, url))
            raise requests.exceptions.ConnectionError("boom")

        monkeypatch.setattr(client.session, "request", request)

        with pytest.raises(PyroMindAPIError):
            client.post("/sandboxes/sb-1/snapshots", retry=False)

        assert len(calls) == 1
        assert calls[0][0] == "POST"
        assert client.session.get_adapter("http://example.test").max_retries.is_retry(
            "POST", 503
        )
    finally:
        client.close()
