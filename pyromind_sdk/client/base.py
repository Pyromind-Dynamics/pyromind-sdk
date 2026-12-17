"""
Base client class for PyroMind API

This module provides the base client class that handles authentication,
HTTP requests, and error handling for all API clients.
"""

import os
import logging
from contextvars import ContextVar
import requests
from typing import Optional, Dict, Any, Callable
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .trace import (
    TRACE_ID_HEADER,
    current_trace_id,
    ensure_trace_id,
    install_console_logging,
    new_trace_id,
    reset_trace_id,
    set_trace_id,
)
from ..common.utils import (
    DEFAULT_API_BASE_URL as _DEFAULT_API_BASE_URL,
    api_base_url_for_cluster,
)
from ..log_redaction import redact, redact_text
from ..sdk_version import SDK_VERSION_HEADER, get_sdk_version
from ..token import HttpTokenCache


# Constants
#: 兼容旧导入路径：唯一来源见 ``common/utils.py``。
DEFAULT_API_BASE_URL = _DEFAULT_API_BASE_URL
DEFAULT_TIMEOUT = 30
DEFAULT_MAX_RETRIES = 3
ENV_API_KEY = "PYROMIND_API_KEY"
ENV_BASE_URL = "PYROMIND_BASE_URL"
ENV_CLUSTER = "PYROMIND_CLUSTER"
ENV_LOG_FORMAT = "PYROMIND_LOG_FORMAT"
ENV_LOG_LEVEL = "PYROMIND_LOG_LEVEL"
RETRY_STATUS_CODES = [502, 503, 504]
RETRY_ALLOWED_METHODS = ["GET", "POST", "PUT", "DELETE"]

_TRANSPORT_RETRY = ContextVar("pyromind_transport_retry", default=True)


class _RequestRetry(Retry):
    """Allow a request to opt out without changing the shared session policy."""

    def is_retry(self, method: str, status_code: int, has_retry_after: bool = False) -> bool:
        return _TRANSPORT_RETRY.get() and super().is_retry(
            method, status_code, has_retry_after
        )

    def increment(self, *args: Any, **kwargs: Any) -> Retry:
        if not _TRANSPORT_RETRY.get():
            # Zero attempts beyond the first keep requests' connection error
            # translation. False would raise the original urllib3 exception.
            return Retry(total=0).increment(*args, **kwargs)
        return super().increment(*args, **kwargs)


ERROR_MESSAGE_MAX_LENGTH = 500
_TRACE_ID_HEADER_KEYS = {
    "x-trace-id",
}


def extract_trace_id(headers: Optional[Dict[str, Any]]) -> Optional[str]:
    """Return the API trace id from the ``x-trace-id`` response header."""
    for key, value in (headers or {}).items():
        normalized = str(key).lower().replace("_", "-")
        if normalized in _TRACE_ID_HEADER_KEYS:
            trace_id = str(value).strip()
            if trace_id:
                return trace_id
    return None


def append_trace_id(message: str, headers: Optional[Dict[str, Any]]) -> str:
    """Append ``(trace_id=...)`` to an API error message when available."""
    trace_id = extract_trace_id(headers)
    if trace_id and f"trace_id={trace_id}" not in message:
        return f"{message} (trace_id={trace_id})"
    return message


def trace_id_from_exception(exc: BaseException) -> Optional[str]:
    """Find a trace id on an exception or its cause chain."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        trace_id = getattr(current, "trace_id", None) or extract_trace_id(
            getattr(current, "headers", None)
        )
        if trace_id:
            return str(trace_id)
        current = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None
        )
    return None


def format_exception_message(exc: BaseException) -> str:
    """Format any exception, appending a trace id from the cause chain."""
    message = str(exc)
    trace_id = trace_id_from_exception(exc)
    if trace_id:
        return append_trace_id(message, {"x-trace-id": trace_id})
    return message


def payload_error_detail(error_data: Any) -> tuple[str, str]:
    """Return ``(code, message)`` from an API error body.

    The platform wraps service errors as
    ``{"detail": {"error": {"code": ..., "message": ...}, ...}}`` (FastAPI
    HTTPException detail). Older responses put ``error`` at the top level.
    Both shapes normalize here so every client surfaces the server's reason
    instead of the generic "Bad Request (400)".
    """
    if not isinstance(error_data, dict):
        return "", ""

    def from_error(container: Any) -> tuple[str, str]:
        if not isinstance(container, dict):
            return "", ""
        code = container.get("code") or container.get("error_code") or ""
        message = container.get("message")
        return (
            str(code).strip(),
            message.strip() if isinstance(message, str) else "",
        )

    code, message = from_error(error_data.get("error"))
    if code or message:
        return code, message

    detail = error_data.get("detail")
    if isinstance(detail, dict):
        code, message = from_error(detail.get("error"))
        if code or message:
            return code, message
    return "", ""


# Default log format and level
DEFAULT_LOG_FORMAT = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
DEFAULT_LOG_LEVEL = "ERROR"

# Configure logger (always enabled)
#
# ⚠️ 只装**一个** handler、且 propagate=False：以前 ``pyromind_sdk`` 与
# ``pyromind_sdk.async`` 各装一个，再加 root 传播，同一条日志在 docker-rt 的日志里
# 会打印 3 遍。格式里带 ``%(trace_id)s``（由 TraceIdFilter 填），这样每条日志都
# 能直接 grep 到「哪个 docker 命令 / 哪次 API 调用」。
logger = install_console_logging(
    "pyromind_sdk",
    level=getattr(
        logging, os.getenv(ENV_LOG_LEVEL, DEFAULT_LOG_LEVEL).upper(), logging.INFO
    ),
    fmt=os.getenv(ENV_LOG_FORMAT) or None,
)


class PyroMindAPIError(Exception):
    """Base exception for PyroMind API errors.

    ``error_code`` is the server's semantic code from the response body
    (``detail.error.code``), when the endpoint provides one. Business errors
    are returned as HTTP 400, so branch on ``error_code`` (for example
    ``"404"``, ``"409"``, ``"413"``) rather than on ``status_code``.

    The message is redacted here because transport errors quote the request URL
    (query included) and this text reaches CLI output, application logs and
    persisted node logs — the logging filter never sees it.
    """
    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        response: Optional[Dict] = None,
        headers: Optional[Dict] = None,
        error_code: Optional[str] = None,
    ):
        self.message = append_trace_id(redact_text(message), headers)
        self.status_code = status_code
        self.response = response
        self.headers = headers
        self.error_code = error_code
        self.trace_id = extract_trace_id(headers)
        super().__init__(self.message)


class PyroMindClient:
    #: 是否用短时 token 换票（数据面客户端都是 True）。
    USE_TICKET_AUTH = True
    #: 即使换票成功也保持 portal 地址（profile/account 这类 portal 本地 API）。
    KEEP_PORTAL_BASE = False

    """
    Base client class for PyroMind API

    Handles authentication, HTTP requests, and error handling.
    All resource-specific clients inherit from this class.

    Args:
        api_key: Bearer token for API authentication. If not provided, will try to
                read from PYROMIND_API_KEY environment variable. If neither is
                provided, will raise ValueError.
        base_url: Base URL for the API. If not provided, will try to read from
                 PYROMIND_BASE_URL environment variable. If neither is provided,
                 defaults to https://api-portal.pyromind.ai/api/v1
        cluster: Target cluster identifier. Will be sent as X-Cluster header
                on every request. If not provided, will try to read from
                PYROMIND_CLUSTER environment variable. If neither is set,
                the header is left empty; pass the cluster explicitly.
        timeout: Request timeout in seconds (default: 30)
        max_retries: Maximum number of retries for failed requests (default: 3)

    Raises:
        ValueError: If api_key is not provided and PYROMIND_API_KEY environment
                   variable is not set.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        cluster: Optional[str] = None,
        timeout: int = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES
    ):
        # Get API key from parameter or environment variable
        if api_key is None:
            api_key = os.getenv(ENV_API_KEY)

        if not api_key:
            raise ValueError(
                f"API key is required. Please provide it either as a parameter "
                f"or set the {ENV_API_KEY} environment variable."
            )

        # Strip whitespace from API key
        api_key = api_key.strip()

        # 集群选择是显式的：--cluster、环境变量或 docker-rt 启动时从门户列表选。
        # 构造阶段不联网；未设置集群时，第一次换票才报错（见 token.fetch_token）。
        self.cluster = (cluster or os.getenv(ENV_CLUSTER) or "").strip()

        # 门户地址：显式参数 / PYROMIND_BASE_URL 优先；否则按集群环境自动选择
        # prod / pre / pre2 门户，用户不需要再手填基址。
        configured_base = (base_url or os.getenv(ENV_BASE_URL) or "").strip()
        self.api_key = api_key
        self.base_url = api_base_url_for_cluster(
            self.cluster, configured_base=configured_base
        )
        #: 换票用门户地址；首次换票后 ``base_url`` 会切到集群直连地址。
        self.exchange_base_url = self.base_url

        # Data-plane clients exchange the long-lived key on the portal and then
        # target the cluster-direct ``api_base_url`` returned by the exchange
        # (see ``_sync_api_base_url``). Profile / storage clients opt out
        # (portal + long-lived key).
        self.timeout = timeout

        # Create session with retry strategy
        retry_strategy = _RequestRetry(
            total=max_retries,
            backoff_factor=1,
            status_forcelist=RETRY_STATUS_CODES,
            allowed_methods=RETRY_ALLOWED_METHODS
        )
        self.session = self._build_http_session(retry_strategy)
        # 非幂等请求（如 create_snapshot）使用独立会话，关闭会话级自动重试，
        # 避免 502/503/504 或连接失败时把触发型请求重复投递。
        self._no_retry_session = self._build_http_session(
            Retry(total=0, read=False)
        )
        
        self._tokens = (
            HttpTokenCache(self.base_url, api_key, cluster=self.cluster)
            if self.USE_TICKET_AUTH
            else None
        )

        # Set default headers
        default_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            SDK_VERSION_HEADER: get_sdk_version(),
            # Same reason as the async client: do not depend on brotli decoding.
            "Accept-Encoding": "gzip, deflate",
            "X-Cluster": self.cluster,
        }
        self.session.headers.update(default_headers)
        self._no_retry_session.headers.update(default_headers)

    @staticmethod
    def _build_http_session(retry_strategy: Retry) -> requests.Session:
        session = requests.Session()
        adapter = HTTPAdapter(max_retries=retry_strategy)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session
    
    def _extract_data(self, response: Dict[str, Any]) -> Any:
        """
        Extract data from API response
        
        API responses are wrapped in {success: True, data: {...}} format.
        This method extracts the actual data from the response.
        
        Args:
            response: API response dictionary
            
        Returns:
            Extracted data from response
        """
        if isinstance(response, dict):
            if "data" in response:
                return response["data"]
            return response
        return response
    
    # ========== URL and Request Building ==========

    def _sync_api_base_url(self) -> None:
        """换票一次（有缓存）并切换到集群直连地址。"""
        if self._tokens is None:
            return
        self._tokens.token()
        if self.KEEP_PORTAL_BASE:
            # profile/account 这类接口在 portal 本地处理，不能切到集群直连。
            return
        if self._tokens.api_base_url:
            self.base_url = self._tokens.api_base_url

    def fetch_rift_gateway(self) -> str:
        """该集群 rift-gateway 的公网地址（``host[:port]``），来自平台换票响应。

        平台未下发时显式失败：数据面没有可用入口，不能靠本地硬编码猜测。
        """
        self._sync_api_base_url()
        gateway = str(getattr(self._tokens, "api_rift_gateway", "") or "").strip()
        if not gateway:
            raise RuntimeError(
                "the platform returned no rift_gateway for this cluster; "
                "ask the platform operator to publish it in the cluster config"
            )
        return gateway

    def _build_url(self, endpoint: str) -> str:
        """按 endpoint 拼完整 URL，**不做任何 I/O**。

        调用方必须先执行 :meth:`_sync_api_base_url`；请求入口会显式调用，
        这样 URL 构建始终是纯函数。
        """
        return f"{self.base_url}/{endpoint.lstrip('/')}"
    
    def _build_request_context(self, method: str, url: str) -> str:
        """Build request context string for error messages"""
        return f"{method.upper()} {url}"
    
    # ========== Error Data Extraction ==========
    
    def _extract_error_data(self, response) -> Dict[str, Any]:
        """Extract error data from response, handling JSON parse failures"""
        try:
            data = response.json()
        except Exception:
            return {"message": response.text}
        return data if isinstance(data, dict) else {}

    def _truncate_error_message(self, error_data: Dict[str, Any], max_length: int = 500) -> Dict[str, Any]:
        """Truncate error message to avoid flooding logs"""
        if isinstance(error_data, dict) and isinstance(error_data.get("message"), str):
            msg = error_data["message"]
            if len(msg) > max_length:
                error_data["message"] = msg[:max_length] + "..."
        return error_data
    
    # ========== Error Message Formatting ==========
    
    def _format_400_error(self, response, error_data: Dict[str, Any]) -> str:
        """Format error message for 400 Bad Request"""
        # 业务错误统一以 HTTP 400 返回：错误码与说明在 detail.error 里。
        code, msg = payload_error_detail(error_data)
        if code or msg:
            return f"{code}: {msg}" if code else msg
        # Portal 的本地校验走 FastAPI HTTPException，detail 也可能是字符串。
        detail = error_data.get('detail') if isinstance(error_data, dict) else None
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        # 非 JSON 响应体（_extract_error_data 兜底成 {"message": ...}）。
        message = error_data.get('message') if isinstance(error_data, dict) else None
        if isinstance(message, str) and message.strip():
            return message.strip()
        return "Bad Request (400)"
    
    def _format_401_error(self, error_data: Dict[str, Any]) -> str:
        """Format error message for 401 Unauthorized"""
        error_message = (
            "Authentication failed (401). Please check your API key. "
            "The API key may be invalid, expired, or incorrectly formatted."
        )
        if error_data.get("message"):
            error_message += f" Server message: {error_data.get('message')}"
        return error_message
    
    def _format_404_error(self, error_data: Dict[str, Any]) -> str:
        """Format error message for 404 Not Found"""
        # Check for nested error structure (APIResponse format)
        if not isinstance(error_data, dict):
            return "Resource not found (404). The requested resource does not exist."
        
        # Check "error" field
        if "error" in error_data:
            error_obj = error_data.get("error", {})
            if isinstance(error_obj, dict):
                error_code = error_obj.get("code", "")
                error_msg = error_obj.get("message", "")
                if error_code:
                    return f"{error_code}: {error_msg}"
                if error_msg:
                    return error_msg
        
        # Check "detail" field
        if "detail" in error_data:
            detail = error_data.get("detail")
            if isinstance(detail, dict) and "error" in detail:
                error_obj = detail.get("error", {})
                if isinstance(error_obj, dict):
                    error_code = error_obj.get("code", "")
                    error_msg = error_obj.get("message", "")
                    if error_code:
                        return f"{error_code}: {error_msg}"
                    if error_msg:
                        return error_msg
            elif isinstance(detail, str):
                return detail
        
        # Default message
        error_message = "Resource not found (404). The requested resource does not exist."
        if error_data.get("message"):
            error_message += f" Details: {error_data.get('message')}"
        return error_message
    
    def _format_422_error(self, error_data: Dict[str, Any]) -> str:
        """Format error message for 422 Unprocessable Entity"""
        error_message = "Unprocessable Entity (422). The request was well-formed but contains semantic errors."
        if error_data.get("message"):
            error_message += f" Details: {error_data.get('message')}"
        if error_data.get("detail"):
            error_message += f"\nValidation details: {error_data.get('detail')}"
        return error_message
    
    def _format_generic_error(self, response, error_data: Dict[str, Any]) -> str:
        """Format error message for other status codes"""
        error_code = ""
        payload_message = ""
        
        if isinstance(error_data, dict):
            # Try common error code locations
            error_obj = error_data.get("error")
            if isinstance(error_obj, dict):
                if isinstance(error_obj.get("message"), str):
                    payload_message = error_obj.get("message", "")
                error_code = (
                    error_obj.get("code")
                    or error_obj.get("error_code")
                    or ""
                )
            
            # Check nested detail structure
            detail = error_data.get("detail")
            if not error_code and isinstance(detail, dict):
                nested_error = detail.get("error")
                if isinstance(nested_error, dict):
                    if isinstance(nested_error.get("message"), str):
                        payload_message = nested_error.get("message", "")
                    error_code = (
                        nested_error.get("code")
                        or nested_error.get("error_code")
                        or ""
                    )
        
        # Build error message
        error_message = payload_message or error_data.get("message", "")
        if not error_message:
            error_message = f"API request failed with status {response.status_code}"
        
        if error_code:
            error_message = f"{error_code}: {error_message}"
        
        if error_data.get("detail"):
            error_message += f"\nDetails: {error_data.get('detail')}"
        
        return error_message
    
    def _format_error_message(self, response, error_data: Dict[str, Any]) -> str:
        """Format error message based on status code"""
        status_code = response.status_code
        
        if status_code == 400:
            return self._format_400_error(response, error_data)
        elif status_code == 401:
            return self._format_401_error(error_data)
        elif status_code == 404:
            return self._format_404_error(error_data)
        elif status_code == 422:
            return self._format_422_error(error_data)
        else:
            return self._format_generic_error(response, error_data)
    
    # ========== Error Response Handling ==========
    
    def _handle_error_response(self, response, request_context: str) -> None:
        """Handle HTTP error response and raise appropriate exception"""
        error_data = self._extract_error_data(response)
        error_data = self._truncate_error_message(error_data)
        error_message = self._format_error_message(response, error_data)
        error_code, _ = payload_error_detail(error_data)

        # 单行错误日志：去掉原来那一大坨 headers/response dump
        # （trace_id 已在日志格式前缀里；headers 里的 x-trace-id 也就多余了）
        logger.error(
            "[ERROR] %s -> %s: %s",
            request_context,
            response.status_code,
            error_message,
        )

        raise PyroMindAPIError(
            message=f"{request_context} failed: {error_message}",
            status_code=response.status_code,
            response=error_data,
            headers=dict(response.headers),
            error_code=error_code or None,
        )
    
    # ========== Raw (non-JSON) Requests ==========

    def _trace_headers(self) -> Dict[str, str]:
        """给绕过 ``_request`` 的请求补 trace 头。"""
        return {TRACE_ID_HEADER: ensure_trace_id()}

    def _raw_request(self, method: str, url: str, **kwargs):
        """文件读写 / 分块上传这类「非 JSON」请求的薄封装。

        它们必须绕开 ``_request``（响应是裸字节、请求体是分块），但**同样**
        要带 trace、同样要把服务端返回记一行 —— 否则这类调用在日志里既没有
        trace 也没有结果，出问题只能猜。
        """
        headers = dict(kwargs.pop("headers", None) or {})
        headers.update(self._trace_headers())
        kwargs["headers"] = headers
        kwargs.setdefault("timeout", self.timeout)
        logger.debug("[REQUEST] %s %s", method.upper(), redact_text(url))
        # 文件读写/分块上传也要和 JSON 路径一样做一次 401 换票重试：
        # 传输途中 token 轮转不应让整个操作失败。
        for attempt in (0, 1):
            headers["Authorization"] = (
                f"Bearer {self._tokens.token(force_refresh=attempt > 0)}"
                if self._tokens is not None
                else f"Bearer {self.api_key}"
            )
            response = self.session.request(
                method=method, url=url, **kwargs
            )
            if (
                response.status_code != 401
                or attempt == 1
                or self._tokens is None
            ):
                break
            logger.info(
                "[AUTH] token rejected on raw request, refreshing once: %s",
                redact_text(url),
            )
        logger.debug(
            "[RESPONSE] %s %s -> %s (%s bytes)",
            method.upper(),
            redact_text(url),
            response.status_code,
            len(response.content or b""),
        )
        return response

    # ========== Main Request Method ==========
    
    def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        retry: bool = True,
        **kwargs
    ) -> Dict[str, Any]:
        """入口：保证整次调用（含「服务端返回」那几行日志）都有 trace_id。

        没有上下文时（SDK 单独用 / 后台任务）**就地开一条**，调用结束再还原 ——
        不能沿用上一次的，否则两条不相干的请求会共用一个 trace。
        """
        if current_trace_id():
            return self._request_inner(
                method, endpoint, params=params, json_data=json_data, retry=retry, **kwargs
            )
        token = set_trace_id(new_trace_id())
        try:
            return self._request_inner(
                method, endpoint, params=params, json_data=json_data, retry=retry, **kwargs
            )
        except Exception as exc:
            # 网关层的 5xx（如 istio "no healthy upstream"）**不带 x-trace-id**，
            # 那就把我们自己这条挂上去 —— 上层用 format_exception_message 时
            # 错误文本里也会出现 (trace_id=...)，日志/CLI 两边都能对上。
            if getattr(exc, "trace_id", None) is None:
                try:
                    exc.trace_id = current_trace_id()
                except Exception:  # noqa: BLE001
                    pass
            raise
        finally:
            reset_trace_id(token)

    def _request_inner(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        retry: bool = True,
        *,
        response_log_filter: Optional[Callable[[Any], Any]] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """
        Make an HTTP request to the API
        
        Args:
            method: HTTP method (GET, POST, PUT, DELETE)
            endpoint: API endpoint (relative to base_url)
            params: Query parameters
            json_data: JSON request body
            retry: Whether to allow transport-level replay.
            retry: Whether transient transport failures may be retried. This
                must be False for non-idempotent create-style operations.
            response_log_filter: Optional projection of the response for DEBUG logs.
            **kwargs: Additional arguments to pass to requests
            
        Returns:
            Response JSON data as dictionary
            
        Raises:
            PyroMindAPIError: If the request fails
        """
        self._sync_api_base_url()
        url = self._build_url(endpoint)
        request_context = self._build_request_context(method, url)
        session = self.session if retry else self._no_retry_session

        # Log request (single line) —— params 里也可能带 access_key / api_key
        safe_json = redact(json_data) if json_data else None
        safe_params = redact(params) if params else None
        log_parts = [f"[REQUEST] {request_context}"]
        if safe_params:
            log_parts.append(f"params={safe_params}")
        if safe_json:
            log_parts.append(f"body={safe_json}")
        logger.debug(" | ".join(log_parts))

        # 出站带上 trace_id：k8s_middleware 的 TraceMiddleware 有「来什么用什么」
        # 的逻辑，于是 docker-rt 分配到的那条 trace 会一路贯穿到平台日志。
        trace_id = ensure_trace_id()
        extra_headers = dict(kwargs.pop("headers", None) or {})
        extra_headers.setdefault(TRACE_ID_HEADER, trace_id)
        kwargs["headers"] = extra_headers
        
        try:
            # A 401 means the request never ran (expired/rotated token), so one
            # refresh-and-retry is always safe — even for POST.
            for attempt in (0, 1):
                extra_headers["Authorization"] = (
                    f"Bearer {self._tokens.token(force_refresh=attempt > 0)}"
                    if self._tokens is not None
                    else f"Bearer {self.api_key}"
                )
                retry_token = _TRANSPORT_RETRY.set(retry)
                try:
                    response = session.request(
                        method=method,
                        url=url,
                        params=params,
                        json=json_data,
                        timeout=self.timeout,
                        **kwargs
                    )
                finally:
                    _TRANSPORT_RETRY.reset(retry_token)
                if (
                    response.status_code != 401
                    or attempt == 1
                    or self._tokens is None
                ):
                    break
                logger.info("[AUTH] token rejected, refreshing once: %s", request_context)

            # Log response (single line)
            if logger.isEnabledFor(logging.DEBUG):
                resp_log = f"[RESPONSE] {request_context} - Status: {response.status_code}"
                try:
                    safe_resp_headers = redact(dict(response.headers))
                    resp_log += f" | headers={safe_resp_headers}"
                except Exception:
                    pass
                try:
                    if response.content:
                        resp_json = response.json()
                        if response_log_filter is not None:
                            resp_json = response_log_filter(resp_json)
                        safe_resp = redact(resp_json)
                        resp_log += f" | body={safe_resp}"
                except Exception:
                    pass
                logger.debug(resp_log)
            
            # Handle non-2xx responses
            if not response.ok:
                self._handle_error_response(response, request_context)

            # Return JSON response
            if response.content:
                return response.json()
            return {}

        except requests.exceptions.RequestException as e:
            # Log exception
            logger.error(f"[ERROR] {request_context} - {type(e).__name__}: {str(e)}")
            raise PyroMindAPIError(
                message=f"{request_context} request failed: {type(e).__name__}: {str(e)}",
                status_code=None
            )
    
    def get(self, endpoint: str, params: Optional[Dict[str, Any]] = None, **kwargs) -> Dict[str, Any]:
        """Make a GET request"""
        return self._request("GET", endpoint, params=params, **kwargs)
    
    def post(
        self,
        endpoint: str,
        json_data: Optional[Dict[str, Any]] = None,
        retry: bool = True,
        **kwargs
    ) -> Dict[str, Any]:
        """Make a POST request.

        Pass ``retry=False`` for non-idempotent create-style operations.
        """
        return self._request(
            "POST", endpoint, json_data=json_data, retry=retry, **kwargs
        )
    
    def put(self, endpoint: str, json_data: Optional[Dict[str, Any]] = None, **kwargs) -> Dict[str, Any]:
        """Make a PUT request"""
        return self._request("PUT", endpoint, json_data=json_data, **kwargs)
    
    def delete(self, endpoint: str, **kwargs) -> Dict[str, Any]:
        """Make a DELETE request"""
        return self._request("DELETE", endpoint, **kwargs)
    
    def close(self):
        """Close the session"""
        self.session.close()
        self._no_retry_session.close()

    def __enter__(self):
        """Context manager entry"""
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit"""
        self.close()
