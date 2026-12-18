"""Requests to the HTTP APIs that `api` servers and OData services name."""

import ipaddress
import socket
import threading
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError

from datacontract.config import Config

_MAX_CONCURRENT_BOUNDED_RESPONSES = 4
_MAX_CONNECT_TIMEOUT_SECONDS = 30
_READ_TIMEOUT_SECONDS = 30
_TOTAL_TIMEOUT_SECONDS = 60
_READ_CHUNK_BYTES = 64 * 1024

_bounded_response_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_BOUNDED_RESPONSES)
_request_deadline = threading.local()


def api_headers(config: Config) -> dict[str, str]:
    """The configured credential headers."""
    headers = {}
    if config.get_api_header_authorization() is not None:
        headers["Authorization"] = config.get_api_header_authorization()
    if config.get_api_header_x_api_key() is not None:
        headers["X-API-Key"] = config.get_api_header_x_api_key()
    return headers


class BoundedResponseError(requests.RequestException):
    """An outbound response exceeded one of its resource budgets."""


class ResponseTooLarge(BoundedResponseError):
    pass


class ResponseDeadlineExceeded(BoundedResponseError, requests.Timeout):
    pass


class ResponseConcurrencyExceeded(BoundedResponseError):
    pass


class _ResponseDeadline:
    """Shut down the active socket when one absolute response deadline expires."""

    def __init__(self, timeout: float):
        self.timeout = timeout
        self.ends_at = time.monotonic() + timeout
        self.expired = threading.Event()
        self._cancelled = False
        self._lock = threading.Lock()
        self._socket = None
        self._timer = None

    def arm(self, sock) -> None:
        with self._lock:
            if self._cancelled or self.expired.is_set():
                return
            if self._timer is not None:
                self._timer.cancel()
            self._socket = sock
            self._timer = threading.Timer(max(0.0, self.ends_at - time.monotonic()), self._expire)
            self._timer.daemon = True
            self._timer.start()

    def _expire(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self.expired.set()
            sock = self._socket
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def ensure_active(self, url: str) -> None:
        if time.monotonic() >= self.ends_at:
            self._expire()
        if self.expired.is_set():
            raise ResponseDeadlineExceeded(f"Response from {url} exceeded the {self.timeout}-second limit.")

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            if self._timer is not None:
                self._timer.cancel()
            self._socket = None


class _DeadlineConnection:
    """Arm the current request's watchdog before headers or response bytes can block."""

    def request(self, *args, **kwargs):
        self._response_deadline = getattr(_request_deadline, "current", None)
        if self._response_deadline is not None and self.sock is not None:
            self._response_deadline.arm(self.sock)
        return super().request(*args, **kwargs)

    def _new_conn(self):
        sock = super()._new_conn()
        if getattr(self, "_response_deadline", None) is not None:
            self._response_deadline.arm(sock)
        return sock

    def connect(self):
        super().connect()
        if getattr(self, "_response_deadline", None) is not None:
            self._response_deadline.arm(self.sock)


class _DeadlineHTTPConnection(_DeadlineConnection, HTTPConnection):
    pass


class _DeadlineHTTPSConnection(_DeadlineConnection, HTTPSConnection):
    pass


class _DeadlineHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _DeadlineHTTPConnection


class _DeadlineHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _DeadlineHTTPSConnection


class _DeadlineHTTPAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _DeadlineHTTPConnectionPool,
            "https": _DeadlineHTTPSConnectionPool,
        }


class ApiSession(requests.Session):
    """Keep Requests' redirect policy without introducing .netrc credentials, and bound response deadlines."""

    def __init__(self):
        super().__init__()
        self.mount("http://", _DeadlineHTTPAdapter())
        self.mount("https://", _DeadlineHTTPAdapter())

    def rebuild_auth(self, prepared_request: requests.PreparedRequest, response: requests.Response) -> None:
        if self.should_strip_auth(response.request.url, prepared_request.url):
            prepared_request.headers.pop("Authorization", None)
            prepared_request.headers.pop("X-API-Key", None)


def bounded_request(
    session: ApiSession,
    method: str,
    url: str,
    *,
    max_response_bytes: int,
    connect_timeout: float,
    read_timeout: float = _READ_TIMEOUT_SECONDS,
    total_timeout: float = _TOTAL_TIMEOUT_SECONDS,
    **kwargs: Any,
) -> requests.Response:
    """Return a response whose decoded body was read within finite time, size, and concurrency budgets."""
    if not _bounded_response_slots.acquire(blocking=False):
        raise ResponseConcurrencyExceeded(
            f"At most {_MAX_CONCURRENT_BOUNDED_RESPONSES} outbound responses may be read concurrently."
        )

    deadline = _ResponseDeadline(total_timeout)
    previous_deadline = getattr(_request_deadline, "current", None)
    remaining_bytes = max_response_bytes
    consumed_responses = set()
    response = None

    def consume_response(current_response: requests.Response, *args, **hook_kwargs) -> requests.Response:
        nonlocal remaining_bytes
        response_url = current_response.url or url
        try:
            deadline.ensure_active(response_url)
            content_length = current_response.headers.get("Content-Length")
            try:
                declared_bytes = int(content_length) if content_length is not None else None
            except (TypeError, ValueError):
                declared_bytes = None
            if declared_bytes is not None and declared_bytes > remaining_bytes:
                raise ResponseTooLarge(
                    f"Response from {response_url} declares {declared_bytes} bytes, "
                    f"exceeding the {remaining_bytes}-byte limit."
                )

            content = bytearray()
            for chunk in current_response.iter_content(chunk_size=_READ_CHUNK_BYTES):
                deadline.ensure_active(response_url)
                if not chunk:
                    continue
                if len(chunk) > remaining_bytes - len(content):
                    raise ResponseTooLarge(f"Response from {response_url} exceeds the {remaining_bytes}-byte limit.")
                content.extend(chunk)
            deadline.ensure_active(response_url)
            current_response._content = bytes(content)
            current_response._content_consumed = True
            remaining_bytes -= len(content)
            consumed_responses.add(id(current_response))
            return current_response
        except Exception:
            current_response.close()
            raise

    hooks = dict(kwargs.pop("hooks", None) or {})
    existing_response_hooks = hooks.get("response", [])
    if callable(existing_response_hooks):
        existing_response_hooks = [existing_response_hooks]
    hooks["response"] = [consume_response, *existing_response_hooks]
    try:
        _request_deadline.current = deadline
        response = session.request(
            method,
            url,
            stream=True,
            timeout=(min(connect_timeout, _MAX_CONNECT_TIMEOUT_SECONDS), read_timeout),
            hooks=hooks,
            **kwargs,
        )
        # Test doubles and custom Session implementations may not dispatch response hooks.
        if id(response) not in consumed_responses:
            consume_response(response)
        return response
    except Exception as error:
        if response is not None:
            response.close()
        if deadline.expired.is_set() and not isinstance(error, ResponseDeadlineExceeded):
            raise ResponseDeadlineExceeded(
                f"Response from {url} exceeded the {total_timeout}-second limit."
            ) from error
        raise
    finally:
        if previous_deadline is None:
            try:
                del _request_deadline.current
            except AttributeError:
                pass
        else:
            _request_deadline.current = previous_deadline
        deadline.cancel()
        _bounded_response_slots.release()


class PrivateAddressRefused(NewConnectionError):
    def __init__(self, conn, host: str):
        self.message = (
            f"Refused to connect to {host}: a posted data contract may not reach a private network address. "
            f"Start the API server with --allow-private-network to allow it."
        )
        super().__init__(conn, self.message)


def _is_public(address: str) -> bool:
    address = ipaddress.ip_address(address)
    # IPv4-mapped, NAT64, IPv4-compatible and IPv4-translated addresses reach the IPv4 address in their low 32 bits.
    if address.version == 6 and any(
        address in ipaddress.ip_network(prefix)
        for prefix in ("::ffff:0:0/96", "64:ff9b::/96", "::/96", "::ffff:0:0:0/96")
    ):
        address = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return address.is_global


class _PublicPeerOnly:
    # Refuses a private address before connecting, so a refusal tells nothing about the private network's ports or
    # addresses, and checks the address actually connected to, so DNS rebinding cannot get around it.
    def _new_conn(self):
        try:
            resolved = [info[4][0] for info in socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)]
        except OSError:
            resolved = []  # urllib3 reports the resolution failure
        if not all(_is_public(address) for address in resolved):
            raise PrivateAddressRefused(self, self.host)
        sock = super()._new_conn()
        if not _is_public(sock.getpeername()[0]):
            sock.close()
            raise PrivateAddressRefused(self, self.host)
        return sock


class _PublicHTTPConnection(_PublicPeerOnly, _DeadlineConnection, HTTPConnection):
    pass


class _PublicHTTPSConnection(_PublicPeerOnly, _DeadlineConnection, HTTPSConnection):
    pass


class _PublicHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class PublicAddressAdapter(_DeadlineHTTPAdapter):
    """Connects only to addresses routable on the public internet."""

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PublicHTTPConnectionPool,
            "https": _PublicHTTPSConnectionPool,
        }


def confine_to_public_addresses(session: requests.Session) -> None:
    session.trust_env = False
    session.mount("http://", PublicAddressAdapter())
    session.mount("https://", PublicAddressAdapter())


def private_address_refusal(error: requests.RequestException) -> str | None:
    """The message of the refusal to connect to a private address, if that is what the request failed with."""
    # urllib3 wraps the refusal in its retry error
    refusal = getattr(error.args[0], "reason", None) if error.args else None
    return refusal.message if isinstance(refusal, PrivateAddressRefused) else None
