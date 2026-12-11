"""로컬 포워드 프록시 테스트. 모두 루프백 안에서 돌고 외부 네트워크는 안 쓴다."""
import base64
import socket
import socketserver
import threading
import urllib.request

import pytest

from muse_korea import browser
from muse_korea.localproxy import LocalProxy, Upstream, is_alive, upstream_from_env, wants_local_proxy

AUTH = "Basic " + base64.b64encode(b"user:pass").decode("ascii")


def relay(a: socket.socket, b: socket.socket) -> None:
    def pump(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    t1 = threading.Thread(target=pump, args=(a, b), daemon=True)
    t2 = threading.Thread(target=pump, args=(b, a), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()


class FakeUpstreamHandler(socketserver.BaseRequestHandler):
    """Proxy-Authorization을 검사하고 기록하는 가짜 상류 프록시."""

    def handle(self):
        self.request.settimeout(5)
        buf = b""
        try:
            while b"\r\n\r\n" not in buf:
                chunk = self.request.recv(4096)
                if not chunk:
                    return
                buf += chunk
        except OSError:
            return
        head, _, rest = buf.partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        try:
            method, target, _version = lines[0].split(" ", 2)
        except ValueError:
            return
        headers = {}
        for line in lines[1:]:
            if ": " in line:
                key, value = line.split(": ", 1)
                headers[key.lower()] = value
        self.server.requests.append((method, target, headers.get("proxy-authorization")))
        if self.server.expected_auth is not None and headers.get("proxy-authorization") != self.server.expected_auth:
            self.request.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                                 b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            return
        if method == "CONNECT":
            host, _, port = target.rpartition(":")
            try:
                target_sock = socket.create_connection((host, int(port)), timeout=5)
            except OSError:
                self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            relay(self.request, target_sock)
            target_sock.close()
            return
        length = int(headers.get("content-length") or 0)
        while len(rest) < length:
            chunk = self.request.recv(4096)
            if not chunk:
                break
            rest += chunk
        body = f"upstream saw {method} {target}".encode()
        self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)


class EchoHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            while True:
                data = self.request.recv(4096)
                if not data:
                    return
                self.request.sendall(data)
        except OSError:
            return


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


@pytest.fixture
def clear_proxy_env(monkeypatch):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
                "MUSE_KR_NO_LOCAL_PROXY", "MUSE_KR_LOCAL_PROXY"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def upstream_server():
    server = Server(("127.0.0.1", 0), FakeUpstreamHandler)
    server.requests = []
    server.expected_auth = AUTH
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def echo_server():
    server = Server(("127.0.0.1", 0), EchoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def local_proxy(upstream_server):
    upstream = Upstream("http", "127.0.0.1", upstream_server.server_address[1], "user", "pass")
    server = LocalProxy(upstream, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def proxy_url(server):
    return f"http://127.0.0.1:{server.server_address[1]}"


def test_upstream_from_env_parses_credentials(clear_proxy_env, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pa%40ss@proxy.example:3128")
    upstream = upstream_from_env()
    assert upstream.host == "proxy.example" and upstream.port == 3128
    assert upstream.username == "user" and upstream.password == "pa@ss"  # URL 인코딩이 풀린다
    assert upstream.needs_auth


def test_upstream_from_env_prefers_https_and_none_without_proxy(clear_proxy_env, monkeypatch):
    assert upstream_from_env() is None
    monkeypatch.setenv("http_proxy", "http://proxy.example:8080")
    upstream = upstream_from_env()
    assert upstream.host == "proxy.example" and upstream.port == 8080 and not upstream.needs_auth
    monkeypatch.setenv("https_proxy", "http://other.example:3128")
    assert upstream_from_env().host == "other.example"  # https를 먼저 본다


def test_wants_local_proxy(clear_proxy_env, monkeypatch):
    assert not wants_local_proxy()
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    assert not wants_local_proxy()  # 인증정보가 없으면 Chrome이 직접 뚫는다
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pass@proxy.example:3128")
    assert wants_local_proxy()
    monkeypatch.setenv("MUSE_KR_NO_LOCAL_PROXY", "1")
    assert not wants_local_proxy()  # 옵트아웃
    monkeypatch.delenv("MUSE_KR_NO_LOCAL_PROXY")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("MUSE_KR_LOCAL_PROXY", "1")
    assert wants_local_proxy()  # 강제 옵트인


def test_local_proxy_binds_loopback_only(local_proxy):
    assert local_proxy.server_address[0] == "127.0.0.1"
    assert is_alive(local_proxy.server_address[1])
    assert not is_alive(1)  # 닫힌 포트는 죽은 것으로 본다


def test_absolute_form_forwarding_adds_auth(local_proxy, upstream_server, clear_proxy_env):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url(local_proxy)}))
    with opener.open("http://example.invalid/hello", timeout=10) as resp:
        assert resp.read() == b"upstream saw GET http://example.invalid/hello"
    assert upstream_server.requests == [("GET", "http://example.invalid/hello", AUTH)]


def test_connect_tunnel_forwards_bytes_and_auth(local_proxy, upstream_server, echo_server):
    echo_port = echo_server.server_address[1]
    sock = socket.create_connection(("127.0.0.1", local_proxy.server_address[1]), timeout=10)
    try:
        sock.sendall(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            assert chunk
            head += chunk
        assert head.startswith(b"HTTP/1.1 200")
        sock.sendall(b"hello-tunnel")
        got = b""
        while len(got) < len(b"hello-tunnel"):
            chunk = sock.recv(4096)
            assert chunk
            got += chunk
        assert got == b"hello-tunnel"
    finally:
        sock.close()
    assert upstream_server.requests == [("CONNECT", f"127.0.0.1:{echo_port}", AUTH)]


def test_no_auth_header_when_upstream_has_no_credentials(upstream_server, clear_proxy_env):
    upstream_server.expected_auth = None
    upstream = Upstream("http", "127.0.0.1", upstream_server.server_address[1])
    server = LocalProxy(upstream, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url(server)}))
        with opener.open("http://example.invalid/x", timeout=10) as resp:
            assert resp.read() == b"upstream saw GET http://example.invalid/x"
    finally:
        server.shutdown()
        server.server_close()
    assert upstream_server.requests == [("GET", "http://example.invalid/x", None)]


def test_launch_args_ignore_cert_errors_is_opt_in(tmp_path):
    args = browser.launch_args("/bin/chrome", tmp_path, 9344, headless=False)
    assert "--ignore-certificate-errors" not in args
    assert "--ignore-certificate-errors" in browser.launch_args(
        "/bin/chrome", tmp_path, 9344, headless=False, ignore_cert_errors=True)
