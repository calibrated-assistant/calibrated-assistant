"""Tests for IRI / non-ASCII URL handling in site_review (Arabic slugs, IDNA hosts, percent-encoding)."""
from __future__ import annotations

import socket
import pytest

from calibrated_assistant import site_review


class _FakeResp:
    def __init__(self, status=200, body=b"<html><body>ok</body></html>", ctype="text/html; charset=utf-8", location=None):
        self.status = status
        self._body = body
        self._pos = 0
        self._headers = {"content-type": ctype}
        if location is not None:
            self._headers["location"] = location

    def getheader(self, name, default=None):
        return self._headers.get(name.lower(), default)

    def read(self, n=-1):
        if n is None or n < 0:
            chunk = self._body[self._pos:]
            self._pos = len(self._body)
            return chunk
        chunk = self._body[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk


class _FakeConn:
    def __init__(self, captured: list, resp: _FakeResp):
        self.captured = captured
        self.resp = resp

    def request(self, method, path, headers=None):
        # Mirror http.client's real ASCII requirement on request target
        path.encode("ascii")
        self.captured.append((method, path, headers))

    def getresponse(self):
        return self.resp

    def close(self):
        pass


def _public_resolver(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def test_default_fetch_encodes_arabic_iri_path_without_unicode_error():
    captured = []
    url = "https://www.aljazeera.net/tech/2027/1/2/رئيس-مجلس-النواب-الأمريكي"
    status, ctype, body = site_review.default_fetch(
        url,
        resolver=_public_resolver,
        connection_factory=lambda scheme, host, ip, port, **kw: _FakeConn(captured, _FakeResp()),
    )
    assert status == 200
    assert len(captured) == 1
    sent_path = captured[0][1]
    assert sent_path.isascii()
    assert "%D8%B1%D8%A6%D9%8A%D8%B3" in sent_path


def test_validate_url_preserves_existing_percent_encoding():
    already = "https://www.aljazeera.net/tech/2027/1/2/%d8%b1%d8%a6%d9%8a%d8%b3-%d9%85%d8%ac%d9%84%d8%b3"
    norm = site_review.validate_url(already, resolve_dns=False)
    assert "%25" not in norm
    assert "%d8%b1" in norm


def test_validate_url_encodes_non_ascii_query_and_blocks_private_host():
    norm = site_review.validate_url("https://example.com/بحث?q=ذكاء اصطناعي", resolve_dns=False)
    assert norm.isascii()
    assert " " not in norm
    with pytest.raises(site_review.SiteReviewError):
        site_review.validate_url("http://127.0.0.1/رئيس", resolve_dns=False)
