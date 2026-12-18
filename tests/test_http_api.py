import socket
from unittest.mock import MagicMock

import pytest

import datacontract.engines.http_api as http_api
from datacontract.engines.http_api import (
    ResponseConcurrencyExceeded,
    ResponseDeadlineExceeded,
    ResponseTooLarge,
    bounded_request,
)


def _response(chunks=(), headers=None):
    response = MagicMock()
    response.url = ""
    response.headers = headers or {}
    response.iter_content.return_value = iter(chunks)
    return response


def test_bounded_request_streams_with_finite_timeouts():
    session = MagicMock()
    response = _response([b'{"type":', b' "object"}'])
    session.request.return_value = response

    result = bounded_request(
        session,
        "GET",
        "https://example.com/schema.json",
        max_response_bytes=100,
        connect_timeout=300,
    )

    assert result._content == b'{"type": "object"}'
    assert session.request.call_args.kwargs["stream"] is True
    assert session.request.call_args.kwargs["timeout"] == (30, 30)


def test_bounded_request_rejects_declared_oversize():
    session = MagicMock()
    response = _response(headers={"Content-Length": "6"})
    session.request.return_value = response

    with pytest.raises(ResponseTooLarge, match="exceeding the 5-byte limit"):
        bounded_request(session, "GET", "https://example.com/data", max_response_bytes=5, connect_timeout=30)

    response.iter_content.assert_not_called()
    response.close.assert_called_once()


def test_bounded_request_counts_streamed_bytes():
    session = MagicMock()
    response = _response([b"abc", b"def"])
    session.request.return_value = response

    with pytest.raises(ResponseTooLarge, match="exceeds the 5-byte limit"):
        bounded_request(session, "GET", "https://example.com/data", max_response_bytes=5, connect_timeout=30)

    response.close.assert_called_once()


def test_redirect_responses_share_the_byte_limit():
    session = MagicMock()
    redirect = _response([b"abcd"])
    redirect.url = "https://example.com/redirect"
    final = _response([b"ef"])
    final.url = "https://example.com/final"

    def request(*args, **kwargs):
        for response in (redirect, final):
            for hook in kwargs["hooks"]["response"]:
                hook(response)
        return final

    session.request.side_effect = request

    with pytest.raises(ResponseTooLarge, match="exceeds the 1-byte limit"):
        bounded_request(session, "GET", "https://example.com/data", max_response_bytes=5, connect_timeout=30)

    redirect.close.assert_not_called()
    final.close.assert_called_once()


def test_bounded_request_enforces_total_deadline():
    session = MagicMock()
    response = _response([b"body"])
    session.request.return_value = response

    with pytest.raises(ResponseDeadlineExceeded, match="exceeded the 0-second limit"):
        bounded_request(
            session,
            "GET",
            "https://example.com/data",
            max_response_bytes=5,
            connect_timeout=30,
            total_timeout=0,
        )

    response.close.assert_called_once()


def test_response_deadline_shuts_down_the_socket():
    deadline = http_api._ResponseDeadline(60)
    sock = MagicMock()
    try:
        deadline.arm(sock)
        deadline._expire()

        sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    finally:
        deadline.cancel()


def test_bounded_request_refuses_excess_concurrency(monkeypatch):
    session = MagicMock()
    slots = MagicMock()
    slots.acquire.return_value = False
    monkeypatch.setattr(http_api, "_bounded_response_slots", slots)

    with pytest.raises(ResponseConcurrencyExceeded, match="At most 4 outbound responses"):
        bounded_request(session, "GET", "https://example.com/data", max_response_bytes=5, connect_timeout=30)

    session.request.assert_not_called()

