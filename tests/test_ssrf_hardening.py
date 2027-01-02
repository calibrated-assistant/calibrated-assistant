"""SSRF hardening tests for site_review.default_fetch, validate_url, and tasks.safe_fetch (H2)."""
from __future__ import annotations

import io
import socket
import ssl
import pytest

from calibrated_assistant import site_review as sr
from calibrated_assistant import tasks as tm


# ---------------------------------------------------------------- helpers (zero real network)

class _FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class _FakeResponse:
    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        self.status = status
        self._headers = _FakeHeaders(headers)
        self._buf = io.BytesIO(body)

    def getheader(self, name: str, default=None):
        return self._headers.get(name, default)

    @property
    def headers(self):
        return self._headers

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)


class _RecordingConnFactory:
    """Mock connection factory that records exact (scheme, host, pinned_ip, port) without touching the network."""

    def __init__(self, routes: dict[tuple[str, str], _FakeResponse]):
        self.routes = routes
        self.calls: list[dict] = []

    def __call__(self, scheme: str, host: str, ip: str, port: int, *, connect_timeout: float, read_timeout: float):
        factory = self

        class _Conn:
            def __init__(self):
                self._req_path = "/"
                self._req_headers = {}

            def request(self, method: str, path: str, headers: dict | None = None):
                self._req_path = path
                self._req_headers = dict(headers or {})
                factory.calls.append({
                    "scheme": scheme,
                    "host": host,
                    "ip": ip,
                    "port": port,
                    "method": method,
                    "path": path,
                    "connect_timeout": connect_timeout,
                    "read_timeout": read_timeout,
                })

            def getresponse(self):
                key = (host, self._req_path)
                if key not in factory.routes:
                    raise AssertionError(f"Unexpected request to {key} via ip={ip}")
                return factory.routes[key]

            def close(self):
                pass

        return _Conn()


def _addrinfo(ip: str, port: int = 443):
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sa = (ip, port, 0, 0) if fam == socket.AF_INET6 else (ip, port)
    return [(fam, socket.SOCK_STREAM, 6, "", sa)]


# ---------------------------------------------------------------- blocked URL shapes & IP ranges

@pytest.mark.parametrize(
    "bad_url",
    [
        # Schemes
        "file:///etc/passwd",
        "ftp://example.com/file",
        "gopher://example.com/",
        "javascript:alert(1)",
        # Userinfo / credentials
        "https://user:pass@example.com/",
        "https://user@example.com/",
        "http://public.example@127.0.0.1/",
        # Non-80/443 ports
        "http://example.com:8080/",
        "https://example.com:8443/",
        "http://example.com:22/",
        "https://example.com:6379/",
        "http://example.com:99999/",
        # Private / loopback / link-local / CGNAT / unspecified / multicast / reserved IPv4
        "http://127.0.0.1/",
        "http://127.255.255.254/",
        "http://10.0.0.1/",
        "http://172.16.0.1/",
        "http://172.31.255.254/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.170.2/v2/credentials",
        "http://0.0.0.0/",
        "http://0.1.2.3/",
        "http://100.64.0.1/",
        "http://100.100.100.200/latest/meta-data/",
        "http://224.0.0.1/",
        "http://240.0.0.1/",
        # IPv6 loopback / ULA / link-local / multicast / unspecified / AWS metadata / IPv4-mapped
        "http://[::1]/",
        "http://[::]/",
        "http://[fc00::1]/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://[fe80::1]/",
        "http://[ff02::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://[::ffff:10.0.0.1]/",
        # Cloud metadata hostnames & internal suffixes
        "http://localhost/",
        "http://localhost.localdomain/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://metadata.goog/",
        "http://metadata/",
        "http://instance-data/",
        "http://instance-data.ec2.internal/",
        "http://box.local/",
        "http://router.lan/",
        "http://nas.home/",
        "http://intranet.corp/",
        "http://app.intranet/",
        "http://1.0.0.127.in-addr.arpa/",
        "http://sub.localhost/",
        # Alternate IPv4 encodings (decimal, octal, hex, shorthand)
        "http://2130706433/",       # 127.0.0.1 decimal
        "http://0177.0.0.1/",       # 127.0.0.1 octal
        "http://0x7f000001/",       # 127.0.0.1 hex
        "http://127.1/",            # 127.0.0.1 shorthand
        "http://2852039166/",       # 169.254.169.254 decimal
    ],
)
def test_validate_url_blocks_all_ssrf_vectors(bad_url: str):
    with pytest.raises(sr.SiteReviewError):
        sr.validate_url(bad_url, resolve_dns=False)


def test_validate_url_allows_ports_80_and_443_only():
    assert sr.validate_url("http://example.com:80/a", resolve_dns=False) == "http://example.com:80/a"
    assert sr.validate_url("https://example.com:443/b", resolve_dns=False) == "https://example.com:443/b"
    with pytest.raises(sr.SiteReviewError):
        sr.validate_url("http://example.com:8000/", resolve_dns=False)


def test_dns_resolution_blocks_private_and_mixed_records():
    def mixed_resolver(host, port, *args, **kwargs):
        return _addrinfo("93.184.216.34", port) + _addrinfo("127.0.0.1", port)

    with pytest.raises(sr.SiteReviewError):
        sr.resolve_public_ips("dual.example.com", 443, resolver=mixed_resolver)


# ---------------------------------------------------------------- DNS rebinding & pinned IP

def test_dns_rebinding_pinned_ip_never_re_resolves():
    """First DNS lookup returns public IP; a second lookup would return 127.0.0.1.
    default_fetch must resolve ONCE per hop and connect directly to the validated public IP."""
    lookups = {"n": 0}

    def rebinding_resolver(host, port, *args, **kwargs):
        lookups["n"] += 1
        if lookups["n"] == 1:
            return _addrinfo("93.184.216.34", port)
        return _addrinfo("127.0.0.1", port)

    factory = _RecordingConnFactory({
        ("rebind.example.com", "/page"): _FakeResponse(200, {"Content-Type": "text/html"}, b"<h1>OK</h1>"),
    })
    status, ctype, body = sr.default_fetch(
        "https://rebind.example.com/page",
        resolver=rebinding_resolver,
        connection_factory=factory,
    )
    assert status == 200
    assert body == b"<h1>OK</h1>"
    assert lookups["n"] == 1
    assert len(factory.calls) == 1
    assert factory.calls[0]["ip"] == "93.184.216.34"
    assert factory.calls[0]["host"] == "rebind.example.com"


def test_pinned_https_connection_preserves_sni_and_hostname_verification(monkeypatch):
    """_PinnedHTTPSConnection connects TCP to pinned IP and wraps TLS with server_hostname=host and CERT_REQUIRED."""
    events: list[tuple] = []

    class _FakeSock:
        def settimeout(self, t):
            events.append(("settimeout", t))

    def fake_create_connection(addr, timeout=None):
        events.append(("connect", addr, timeout))
        return _FakeSock()

    ctx = ssl.create_default_context()
    orig_wrap = ctx.wrap_socket

    def fake_wrap(sock, *, server_hostname=None, **kw):
        events.append(("wrap_socket", server_hostname, ctx.check_hostname, ctx.verify_mode))
        return sock

    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(ctx, "wrap_socket", fake_wrap)

    conn = sr._PinnedHTTPSConnection(
        "example.com", "93.184.216.34", 443,
        connect_timeout=3.0, read_timeout=7.0, context=ctx,
    )
    conn.connect()
    assert ("connect", ("93.184.216.34", 443), 3.0) in events
    assert ("settimeout", 7.0) in events
    assert ("wrap_socket", "example.com", True, ssl.CERT_REQUIRED) in events


# ---------------------------------------------------------------- redirects, content-type, size, allowed public URL

def test_redirect_public_to_private_is_blocked():
    def resolver(host, port, *args, **kwargs):
        if host == "public.example.com":
            return _addrinfo("93.184.216.34", port)
        return _addrinfo("127.0.0.1", port)

    factory = _RecordingConnFactory({
        ("public.example.com", "/start"): _FakeResponse(302, {"Location": "http://127.0.0.1/admin"}, b""),
    })
    with pytest.raises(sr.SiteReviewError):
        sr.default_fetch("https://public.example.com/start", resolver=resolver, connection_factory=factory)
    assert len(factory.calls) == 1


def test_redirect_public_to_metadata_is_blocked():
    def resolver(host, port, *args, **kwargs):
        if host == "public.example.com":
            return _addrinfo("93.184.216.34", port)
        return _addrinfo("169.254.169.254", port)

    factory = _RecordingConnFactory({
        ("public.example.com", "/start"): _FakeResponse(
            302, {"Location": "http://169.254.169.254/latest/meta-data/"}, b""
        ),
    })
    with pytest.raises(sr.SiteReviewError):
        sr.default_fetch("https://public.example.com/start", resolver=resolver, connection_factory=factory)
    assert len(factory.calls) == 1


def test_redirect_cap_enforced():
    def resolver(host, port, *args, **kwargs):
        return _addrinfo("93.184.216.34", port)

    routes = {
        ("loop.example.com", f"/hop{i}"): _FakeResponse(302, {"Location": f"https://loop.example.com/hop{i+1}"}, b"")
        for i in range(10)
    }
    factory = _RecordingConnFactory(routes)
    with pytest.raises(sr.SiteReviewError):
        sr.default_fetch("https://loop.example.com/hop0", max_redirects=3, resolver=resolver, connection_factory=factory)
    assert len(factory.calls) == 4  # initial + 3 redirects max


def test_disallowed_content_type_rejected():
    def resolver(host, port, *args, **kwargs):
        return _addrinfo("93.184.216.34", port)

    factory = _RecordingConnFactory({
        ("public.example.com", "/bin"): _FakeResponse(200, {"Content-Type": "application/octet-stream"}, b"\x00\x01"),
    })
    with pytest.raises(sr.SiteReviewError):
        sr.default_fetch("https://public.example.com/bin", resolver=resolver, connection_factory=factory)


def test_response_size_capped():
    def resolver(host, port, *args, **kwargs):
        return _addrinfo("93.184.216.34", port)

    factory = _RecordingConnFactory({
        ("public.example.com", "/big"): _FakeResponse(200, {"Content-Type": "text/plain"}, b"A" * 5000),
    })
    status, ctype, body = sr.default_fetch(
        "https://public.example.com/big", max_bytes=1024, resolver=resolver, connection_factory=factory
    )
    assert status == 200
    assert len(body) <= 1025  # capped at max_bytes + 1 sentinel


def test_allowed_public_url_mocked_succeeds():
    def resolver(host, port, *args, **kwargs):
        assert host == "docs.example.org"
        return _addrinfo("93.184.216.34", port)

    factory = _RecordingConnFactory({
        ("docs.example.org", "/guide"): _FakeResponse(
            200, {"Content-Type": "text/html; charset=utf-8"}, b"<html><body>Hello</body></html>"
        ),
    })
    status, ctype, body = sr.default_fetch(
        "https://docs.example.org/guide", resolver=resolver, connection_factory=factory
    )
    assert status == 200
    assert "text/html" in ctype
    assert b"Hello" in body
    assert factory.calls[0]["ip"] == "93.184.216.34"


def test_tasks_public_host_blocks_metadata_and_alternate_ips():
    for bad in ("metadata.google.internal", "2130706433", "0177.0.0.1", "0x7f000001", "box.home", "x.arpa"):
        with pytest.raises(tm.FetchRefused):
            tm._public_host(bad)
