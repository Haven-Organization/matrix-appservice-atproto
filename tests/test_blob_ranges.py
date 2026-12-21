"""Blobs and published media answer ``Range`` requests."""

from __future__ import annotations

from starlette.requests import Request

from bridge.atproto.xrpc import _ranged

BODY = bytes(range(100))


def _request(range_header: str | None = None) -> Request:
    headers = [(b"range", range_header.encode())] if range_header else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "query_string": b""})


def test_whole_blob_without_a_range():
    response = _ranged(_request(), BODY, "video/mp4", {})
    assert response.status_code == 200
    assert response.body == BODY
    assert response.headers["accept-ranges"] == "bytes"


def test_part_of_a_blob():
    response = _ranged(_request("bytes=10-19"), BODY, "video/mp4", {})
    assert response.status_code == 206
    assert response.body == BODY[10:20]
    assert response.headers["content-range"] == "bytes 10-19/100"
    assert response.headers["content-type"] == "video/mp4"


def test_open_ended_and_suffix_ranges():
    assert _ranged(_request("bytes=90-"), BODY, "video/mp4", {}).body == BODY[90:]
    assert _ranged(_request("bytes=-5"), BODY, "video/mp4", {}).body == BODY[95:]


def test_a_range_past_the_end():
    response = _ranged(_request("bytes=200-300"), BODY, "video/mp4", {})
    assert response.status_code == 416
    assert response.headers["content-range"] == "bytes */100"
