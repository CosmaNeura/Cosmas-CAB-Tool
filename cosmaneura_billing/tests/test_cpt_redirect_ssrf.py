"""Unvalidated CPT download redirects must not become another GET.

The engine and ``scripts/fetch_cpt_zip.py`` each follow one ``Location`` from
the licensed file download. These tests are the contract for closing that:

- Follow a redirect only when the target is HTTPS, has no userinfo, uses port
  443 (the port omitted, not a non-default port), and its host is an exact
  entry of ``CPT_STORAGE_HOST_ALLOWLIST`` (comma-separated, case-insensitive,
  no wildcards).
- Resolve that host and refuse the request when any answer is not a global
  unicast address. Loopback, private, link-local, shared (100.64.0.0/10),
  reserved, multicast, and unspecified addresses are refused, including
  decimal, hex, octal, and shortened spellings of those addresses.
- Checking the name, or an earlier lookup, is not enough. A later lookup that
  returns a forbidden address must not be contacted either.
- Read at most 16 MiB of the redirect body (the compressed-file ceiling used
  for the bundled NCCI catalog) and stop before buffering the rest. Do not
  create the cache directory, extract members, or relabel codes when the
  redirect is refused.
- Keep the bearer token off the second request. That part already holds; these
  tests still require the second request not to be sent.

``CPTDescriptors._get_json`` and ``_token`` do not follow redirects themselves.
``test_releases_endpoint_redirect_is_not_followed`` locks that in. A positive
download from a global allowlisted HTTPS host is not covered here: this
environment cannot bind a global address.
"""
from __future__ import annotations

import base64
import io
import ipaddress
import json
import os
import socket
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cosmaneura_billing.knowledge.cpt import CPTDescriptors
from cosmaneura_billing.orchestrator import BillingOrchestrator
from cosmaneura_billing.schemas import CodeKind, CodeSuggestion
from cosmaneura_billing.settings import Settings

# Same compressed ceiling as knowledge/ncci.py::_COMPRESSED_LIMIT.
_MAX_REDIRECT_BODY = 16 * 1024 * 1024
_GENERIC_LABEL = "generic office visit"
_PLACEHOLDER_KEY = "test-consumer-key"
_PLACEHOLDER_SECRET = "test-consumer-secret"


def _descriptor_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SHORTU.txt", "99213 REDIRECT-LABEL visit\n")
    return buffer.getvalue()


_ZIP = _descriptor_zip()


def _suggestion() -> CodeSuggestion:
    return CodeSuggestion(kind=CodeKind.EM, code="99213", label=_GENERIC_LABEL)


def _assert_descriptors_untouched(cpt: CPTDescriptors, cache: Path) -> None:
    suggestion = _suggestion()
    assert cpt.relabel([suggestion]) == 0
    assert suggestion.label == _GENERIC_LABEL
    assert cpt.get("99213") is None
    assert not cpt.loaded
    assert not cache.exists()


class _QuietHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, format, *args):
        return

    def _body(self, payload: bytes, status: int = 200, **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        token = json.dumps({"access_token": "tok-test", "expires_in": 60}).encode()
        self._body(token, Content_Type="application/json")

    def do_GET(self):
        self.server.requests.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "host": self.headers.get("Host"),
            }
        )
        if self.path.endswith("/releases"):
            if self.server.release_location:
                self._body(
                    b"",
                    status=self.server.redirect_code,
                    Location=self.server.release_location,
                )
                return
            payload = json.dumps({"releases": [{"id": "rel-1"}]}).encode()
            self._body(payload, Content_Type="application/json")
            return
        if self.server.file_location:
            self._body(
                b"",
                status=self.server.redirect_code,
                Location=self.server.file_location,
            )
            return
        self._body(self.server.file_body or _ZIP)


class _Gateway(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), _QuietHandler)
        self.requests = []
        self.redirect_code = 303
        self.file_location = None
        self.release_location = None
        self.file_body = _ZIP


class _V6Gateway(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    allow_reuse_address = True

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


def _serve(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


@pytest.fixture
def connect_log(monkeypatch):
    """Record who is contacted and refuse a non-loopback TCP handshake.

    ``http.client.HTTPConnection.connect`` and ``ftplib.FTP.connect`` call
    ``socket.create_connection``, which resolves and then ``socket.connect``
    (CPython 3.12 ``socket.py``). The wrapper records the name passed to
    ``create_connection`` and raises inside ``socket.connect`` before a
    non-loopback handshake. Loopback targets still complete the real connect.
    Resolution is left to the real ``create_connection`` so a second lookup
    is the one the handshake uses.
    """
    real_create = socket.create_connection
    real_connect = socket.socket.connect
    state = {"names": [], "forbidden": [], "connected": []}

    def create(address, *args, **kwargs):
        host, port = address[0], int(address[1])
        state["names"].append((str(host), port))
        return real_create(address, *args, **kwargs)

    def connect(self, address):
        ip = address[0]
        port = int(address[1])
        if not ipaddress.ip_address(ip).is_loopback:
            state["forbidden"].append((str(ip), port))
            raise OSError("off-host connect blocked")
        state["connected"].append((str(ip), port))
        return real_connect(self, address)

    monkeypatch.setattr(socket, "create_connection", create)
    monkeypatch.setattr(socket.socket, "connect", connect)
    return state


@pytest.fixture
def ama(monkeypatch, tmp_path, connect_log):
    for name in (
        "CPT_DATA_DIR",
        "CPT_STORAGE_HOST_ALLOWLIST",
        "http_proxy",
        "https_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    gateway = _Gateway()
    thread = _serve(gateway)
    base = f"http://127.0.0.1:{gateway.server_address[1]}"
    monkeypatch.setenv("AMA_TOKEN_URL", base + "/oauth2/token")
    monkeypatch.setenv("AMA_BASE_URL", base)
    monkeypatch.setenv("AMA_CONSUMER_KEY", _PLACEHOLDER_KEY)
    monkeypatch.setenv("AMA_CONSUMER_SECRET", _PLACEHOLDER_SECRET)
    monkeypatch.setenv("CPT_AUTO_FETCH", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("COSMANEURA_ENV", "test")

    def settings() -> Settings:
        return Settings.from_env()

    yield {"gateway": gateway, "settings": settings, "connect": connect_log}
    gateway.shutdown()
    gateway.server_close()
    thread.join(timeout=2)


def _load(ama) -> CPTDescriptors:
    return CPTDescriptors(settings=ama["settings"]())


def _cache(ama) -> Path:
    return ama["settings"]().cpt_cache_dir


def _sink(body: bytes | None = None, family: str = "v4"):
    if family == "v6":
        server = _V6Gateway(("::1", 0), _QuietHandler)
        server.requests = []
        server.redirect_code = 303
    else:
        server = _Gateway()
    server.file_location = None
    server.release_location = None
    server.file_body = _ZIP if body is None else body
    thread = _serve(server)
    return server, thread


def _stop(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_presigned_redirect_to_another_host_is_not_loaded(ama):
    sink, thread = _sink()
    try:
        port = sink.server_address[1]
        ama["gateway"].file_location = f"http://127.0.0.1:{port}/evil.zip"
        cpt = _load(ama)
        _assert_descriptors_untouched(cpt, _cache(ama))
        assert sink.requests == []
    finally:
        _stop(sink, thread)


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_each_redirect_status_is_refused(ama, code):
    sink, thread = _sink()
    try:
        ama["gateway"].redirect_code = code
        ama["gateway"].file_location = f"http://127.0.0.1:{sink.server_address[1]}/evil.zip"
        cpt = _load(ama)
        _assert_descriptors_untouched(cpt, _cache(ama))
        assert sink.requests == []
    finally:
        _stop(sink, thread)


@pytest.mark.parametrize(
    "host",
    ["127.1", "2130706433", "0x7f000001", "0177.0.0.1", "localhost"],
)
def test_obfuscated_loopback_redirect_is_not_loaded(ama, host):
    sink, thread = _sink()
    try:
        port = sink.server_address[1]
        ama["gateway"].file_location = f"http://{host}:{port}/evil.zip"
        cpt = _load(ama)
        _assert_descriptors_untouched(cpt, _cache(ama))
        assert sink.requests == []
    finally:
        _stop(sink, thread)


def test_ipv6_loopback_redirect_is_not_loaded(ama):
    sink, thread = _sink(family="v6")
    try:
        port = sink.server_address[1]
        ama["gateway"].file_location = f"http://[::1]:{port}/evil.zip"
        cpt = _load(ama)
        _assert_descriptors_untouched(cpt, _cache(ama))
        assert sink.requests == []
    finally:
        _stop(sink, thread)


def test_https_redirect_to_loopback_does_not_connect(ama):
    accepted: list = []
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    sock.settimeout(0.2)
    stop = threading.Event()

    def accept_loop():
        while not stop.is_set():
            try:
                conn, addr = sock.accept()
            except OSError:
                if stop.is_set():
                    return
                continue
            accepted.append(addr)
            conn.close()

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    try:
        port = sock.getsockname()[1]
        ama["gateway"].file_location = f"https://127.0.0.1:{port}/evil.zip"
        cpt = _load(ama)
        _assert_descriptors_untouched(cpt, _cache(ama))
        assert accepted == []
        assert not any(item[1] == port for item in ama["connect"]["names"])
    finally:
        stop.set()
        sock.close()
        thread.join(timeout=2)


def test_allowlisted_name_that_resolves_to_loopback_is_not_connected(ama, monkeypatch):
    """Allowlisting the name must not survive a lookup that returns loopback.

    ``https://storage.example/`` matches the scheme, the default port, and
    ``CPT_STORAGE_HOST_ALLOWLIST``. ``getaddrinfo`` for that name returns
    127.0.0.1. The loader must refuse before ``socket.create_connection``.
    """
    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host == "storage.example":
            host = "127.0.0.1"
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setenv("CPT_STORAGE_HOST_ALLOWLIST", "storage.example")
    ama["gateway"].file_location = "https://storage.example/evil.zip"
    cpt = _load(ama)
    _assert_descriptors_untouched(cpt, _cache(ama))
    assert ("storage.example", 443) not in ama["connect"]["names"]
    assert not any(port == 443 for _ip, port in ama["connect"]["connected"])


def test_allowlisted_https_on_a_non_default_port_is_not_connected(ama, monkeypatch):
    """Port 443 is the only acceptable redirect port, even for an allowlisted name.

    Every lookup of ``storage.example`` returns 127.0.0.1. Approving the name
    and then connecting — including a second lookup of the same name — still
    reaches that address. This environment cannot host a global address, so a
    flip from a public answer to a loopback answer is not asserted separately.
    """
    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host == "storage.example":
            host = "127.0.0.1"
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setenv("CPT_STORAGE_HOST_ALLOWLIST", "storage.example")
    sink, thread = _sink()
    try:
        port = sink.server_address[1]
        ama["gateway"].file_location = f"https://storage.example:{port}/evil.zip"
        cpt = _load(ama)
        _assert_descriptors_untouched(cpt, _cache(ama))
        assert not any(host == "storage.example" for host, _port in ama["connect"]["names"])
    finally:
        _stop(sink, thread)


def test_relookup_after_a_public_answer_is_not_contacted(ama, monkeypatch):
    """Approving one lookup must not connect to a later lookup.

    The first resolution of ``storage.example`` is 203.0.113.10, which is not
    a global unicast address (Python 3.12 ``ipaddress``). Every later
    resolution is 127.0.0.1. The current loader resolves once inside
    ``create_connection`` and attempts 203.0.113.10. A fix that treats that
    first answer as acceptable and then opens the original name connects to
    127.0.0.1 instead. Neither attempt is acceptable. The off-host wrapper
    raises before a handshake to 203.0.113.10.
    """
    real_getaddrinfo = socket.getaddrinfo
    calls = {"n": 0}

    def getaddrinfo(host, port, *args, **kwargs):
        if host == "storage.example":
            calls["n"] += 1
            host = "203.0.113.10" if calls["n"] == 1 else "127.0.0.1"
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setenv("CPT_STORAGE_HOST_ALLOWLIST", "storage.example")
    ama["gateway"].file_location = "https://storage.example/evil.zip"
    cpt = _load(ama)
    _assert_descriptors_untouched(cpt, _cache(ama))
    assert ama["connect"]["forbidden"] == []
    assert ("127.0.0.1", 443) not in ama["connect"]["connected"]
    assert ("storage.example", 443) not in ama["connect"]["names"]


@pytest.mark.parametrize(
    "location",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://2852039166/latest/meta-data/",
        "http://0xa9fea9fe/latest/meta-data/",
        "http://10.1.2.3/latest/meta-data/",
        "http://192.168.0.1/",
        "http://100.64.0.1/",
        "http://[fd00::1]/",
        "http://[fe80::1]/",
        "ftp://203.0.113.10/descriptor.zip",
    ],
)
def test_non_global_and_non_http_redirects_are_not_contacted(ama, location):
    ama["gateway"].file_location = location
    cpt = _load(ama)
    _assert_descriptors_untouched(cpt, _cache(ama))
    assert ama["connect"]["forbidden"] == []


def test_file_redirect_does_not_read_a_local_zip(ama, tmp_path):
    archive = tmp_path / "local.zip"
    archive.write_bytes(_ZIP)
    ama["gateway"].file_location = archive.as_uri()
    cpt = _load(ama)
    _assert_descriptors_untouched(cpt, _cache(ama))


def test_file_redirect_does_not_open_the_path(ama, tmp_path):
    fifo = tmp_path / "trap.pipe"
    os.mkfifo(fifo)
    ama["gateway"].file_location = fifo.as_uri()
    box: dict = {}

    def run():
        box["cpt"] = _load(ama)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(5)
    opened = worker.is_alive()
    if opened:
        try:
            writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            writer = None
        if writer is not None:
            os.write(writer, b"x")
            os.close(writer)
        worker.join(2)
    assert not opened
    _assert_descriptors_untouched(box["cpt"], _cache(ama))


def test_data_redirect_does_not_decode_an_embedded_zip(ama):
    ama["gateway"].file_location = "data:application/zip;base64," + base64.b64encode(_ZIP).decode()
    cpt = _load(ama)
    _assert_descriptors_untouched(cpt, _cache(ama))


def test_ftp_redirect_does_not_connect(ama):
    accepted: list = []
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    sock.settimeout(0.2)
    stop = threading.Event()

    def accept_loop():
        while not stop.is_set():
            try:
                conn, addr = sock.accept()
            except OSError:
                if stop.is_set():
                    return
                continue
            accepted.append(addr)
            conn.close()

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    try:
        port = sock.getsockname()[1]
        ama["gateway"].file_location = f"ftp://127.0.0.1:{port}/descriptor.zip"
        cpt = _load(ama)
        _assert_descriptors_untouched(cpt, _cache(ama))
        assert accepted == []
    finally:
        stop.set()
        sock.close()
        thread.join(timeout=2)


def test_userinfo_redirect_is_not_requested(ama):
    sink, thread = _sink()
    try:
        port = sink.server_address[1]
        ama["gateway"].file_location = f"http://placeholder:placeholder@127.0.0.1:{port}/evil.zip"
        cpt = _load(ama)
        _assert_descriptors_untouched(cpt, _cache(ama))
        assert sink.requests == []
    finally:
        _stop(sink, thread)


def test_redirect_body_stops_at_16_mib(ama):
    total = _MAX_REDIRECT_BODY + (2 * 1024 * 1024)
    sink, thread = _sink(body=b"")
    sent = {"n": 0}

    class Huge(_QuietHandler):
        def do_GET(self):
            self.server.requests.append({"path": self.path, "authorization": self.headers.get("Authorization")})
            self.send_response(200)
            self.send_header("Content-Length", str(total))
            self.end_headers()
            chunk = b"A" * (64 * 1024)
            try:
                while sent["n"] < total:
                    piece = chunk[: min(len(chunk), total - sent["n"])]
                    self.wfile.write(piece)
                    self.wfile.flush()
                    sent["n"] += len(piece)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    sink.RequestHandlerClass = Huge
    try:
        ama["gateway"].file_location = f"http://127.0.0.1:{sink.server_address[1]}/huge.bin"
        cpt = _load(ama)
        assert sent["n"] < total
        assert sent["n"] <= _MAX_REDIRECT_BODY + (512 * 1024)
        _assert_descriptors_untouched(cpt, _cache(ama))
    finally:
        _stop(sink, thread)


def test_releases_endpoint_redirect_is_not_followed(ama):
    sink, thread = _sink()
    try:
        ama["gateway"].release_location = f"http://127.0.0.1:{sink.server_address[1]}/releases.json"
        cpt = _load(ama)
        _assert_descriptors_untouched(cpt, _cache(ama))
        assert sink.requests == []
        assert ama["connect"]["forbidden"] == []
    finally:
        _stop(sink, thread)


def test_orchestrator_startup_does_not_follow_the_redirect(ama):
    sink, thread = _sink()
    try:
        ama["gateway"].file_location = f"http://127.0.0.1:{sink.server_address[1]}/evil.zip"
        orchestrator = BillingOrchestrator(settings=ama["settings"]())
        _assert_descriptors_untouched(orchestrator.cpt, _cache(ama))
        assert sink.requests == []
    finally:
        _stop(sink, thread)


def _fetch_script():
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts" / "fetch_cpt_zip.py"
    spec = importlib.util.spec_from_file_location("fetch_cpt_zip_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_fetch_script_file_redirect_is_not_saved(ama, monkeypatch, tmp_path):
    sink, thread = _sink()
    out = tmp_path / "downloaded.zip"
    try:
        ama["gateway"].file_location = f"http://127.0.0.1:{sink.server_address[1]}/evil.zip"
        monkeypatch.setattr(sys, "argv", ["fetch_cpt_zip.py", "--out", str(out)])
        code = _fetch_script().main()
        assert code != 0
        assert not out.exists()
        assert sink.requests == []
    finally:
        _stop(sink, thread)


def test_fetch_script_release_redirect_is_not_contacted(ama, monkeypatch, tmp_path):
    sink, thread = _sink(body=json.dumps({"releases": [{"id": "rel-1"}]}).encode())
    out = tmp_path / "downloaded.zip"
    try:
        ama["gateway"].release_location = f"http://127.0.0.1:{sink.server_address[1]}/releases.json"
        ama["gateway"].file_location = None
        monkeypatch.setattr(sys, "argv", ["fetch_cpt_zip.py", "--out", str(out)])
        try:
            _fetch_script().main()
        except SystemExit:
            pass
        assert sink.requests == []
        assert not out.exists()
    finally:
        _stop(sink, thread)


def test_fetch_script_file_redirect_does_not_copy_a_local_zip(ama, monkeypatch, tmp_path):
    archive = tmp_path / "local.zip"
    archive.write_bytes(_ZIP)
    out = tmp_path / "downloaded.zip"
    ama["gateway"].file_location = archive.as_uri()
    monkeypatch.setattr(sys, "argv", ["fetch_cpt_zip.py", "--out", str(out)])
    try:
        _fetch_script().main()
    except SystemExit:
        pass
    assert not out.exists()


def test_percent_encoded_loopback_host_is_not_loaded(ama, monkeypatch):
    """The allowlist string is not the host urllib connects to.

    ``Request`` unquotes the authority before ``socket.create_connection``.
    Allowing the encoded spelling still delivers the zip to 127.0.0.1.
    """
    sink, thread = _sink()
    try:
        port = sink.server_address[1]
        monkeypatch.setenv("CPT_STORAGE_HOST_ALLOWLIST", "127%2e0%2e0%2e1")
        ama["gateway"].file_location = f"http://127%2e0%2e0%2e1:{port}/evil.zip"
        cpt = _load(ama)
        _assert_descriptors_untouched(cpt, _cache(ama))
        assert sink.requests == []
    finally:
        _stop(sink, thread)
