"""127.0.0.1 로컬 포워드 프록시.

인증이 필요한 상류 프록시가 환경변수(HTTP_PROXY/HTTPS_PROXY)에 있을 때 Chrome은
URL에 들어 있는 인증정보를 무시하고 Proxy-Authorization 없이 CONNECT를 보내
407을 받고 터널 연결에 실패한다(`net::ERR_TUNNEL_CONNECTION_FAILED`).
이 모듈은 stdlib만으로 작은 로컬 포워드 프록시를 띄워 상류 프록시 인증을
런타임에 환경변수에서 읽어 붙이고, Chrome은 인증이 필요 없는
127.0.0.1 엔드포인트만 보게 한다.

보안:
- 127.0.0.1에만 바인딩하고, 루프백이 아닌 연결은 거부한다.
- 상류 프록시 토큰은 환경변수에서만 읽고, 어디에도 기록하거나 출력하지 않는다.
  로그에는 인증정보 유무만 남긴다.
- 이 프록시는 muse-kr이 띄운 브라우저 전용이다. `muse-kr browser stop`이
  함께 종료한다. 브라우저가 비정상 종료되면 다음 `start()` 때 정리한다.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade",
})
LOOPBACK = ("127.0.0.1", "::1")


class LocalProxyError(RuntimeError):
    pass


class Upstream:
    """환경변수에서 읽은 상류 프록시. 인증정보는 메모리에만 둔다."""

    def __init__(self, scheme: str, host: str, port: int, username: str = "", password: str = ""):
        self.scheme = scheme
        self.host = host
        self.port = port
        self.username = username
        self.password = password

    @property
    def needs_auth(self) -> bool:
        return bool(self.username)

    @property
    def auth_header(self) -> str | None:
        if not self.username:
            return None
        raw = f"{self.username}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")


def upstream_from_env(env=None) -> Upstream | None:
    """HTTPS_PROXY를 먼저 보고, 없으면 HTTP_PROXY, ALL_PROXY 순으로 본다."""
    env = os.environ if env is None else env
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        raw = (env.get(key) or "").strip()
        if not raw:
            continue
        parsed = urlparse(raw if "://" in raw else "http://" + raw)
        if not parsed.hostname:
            continue
        return Upstream(
            parsed.scheme or "http",
            parsed.hostname,
            parsed.port or 3128,
            unquote(parsed.username or ""),
            unquote(parsed.password or ""),
        )
    return None


def wants_local_proxy(env=None) -> bool:
    """인증이 필요한 상류 프록시가 있으면 로컬 프록시가 필요하다.

    MUSE_KR_NO_LOCAL_PROXY=1 이면 쓰지 않고, MUSE_KR_LOCAL_PROXY=1 이면
    인증정보가 없어도 상류 프록시가 있기만 하면 쓴다(테스트용).
    """
    env = os.environ if env is None else env
    if env.get("MUSE_KR_NO_LOCAL_PROXY") == "1":
        return False
    upstream = upstream_from_env(env)
    if upstream is None:
        return False
    if env.get("MUSE_KR_LOCAL_PROXY") == "1":
        return True
    return upstream.needs_auth


def is_alive(port: int | None, timeout: float = 1.0) -> bool:
    if not port:
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MuseKrLocalProxy/1.0"

    def log_message(self, fmt, *args):  # 조용히. 필요하면 MUSE_KR_PROXY_DEBUG=1
        if os.environ.get("MUSE_KR_PROXY_DEBUG"):
            sys.stderr.write("proxy: " + fmt % args + "\n")

    @property
    def upstream(self) -> Upstream:
        return self.server.upstream

    def _deny_non_loopback(self) -> bool:
        if self.client_address[0] not in LOOPBACK:
            self.send_error(403, "loopback only")
            return True
        return False

    def do_CONNECT(self):
        if self._deny_non_loopback():
            return
        host, _, port_text = self.path.rpartition(":")
        try:
            port = int(port_text)
        except ValueError:
            self.send_error(400, "bad CONNECT target")
            return
        if not host:
            self.send_error(400, "bad CONNECT target")
            return
        conn = None
        try:
            conn = HTTPConnection(self.upstream.host, self.upstream.port, timeout=30)
            headers = {}
            if self.upstream.auth_header:
                headers["Proxy-Authorization"] = self.upstream.auth_header
            conn.set_tunnel(host, port, headers=headers)
            conn.connect()  # 200이 아니면 OSError를 낸다
        except Exception:
            self.send_error(502, "upstream connect failed")
            if conn is not None:
                conn.close()
            return
        try:
            self.send_response(200, "Connection Established")
            self.send_header("Content-Length", "0")
            self.end_headers()
            self._relay(self.connection, conn.sock)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.close_connection = True
            conn.close()

    @staticmethod
    def _relay(a: socket.socket, b: socket.socket) -> None:
        def pump(src: socket.socket, dst: socket.socket) -> None:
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

        first = threading.Thread(target=pump, args=(a, b), daemon=True)
        second = threading.Thread(target=pump, args=(b, a), daemon=True)
        first.start()
        second.start()
        first.join()
        second.join()

    def _forward(self):
        """절대경로 형태(http://...)의 평문 HTTP 요청을 상류 프록시로 넘긴다."""
        if self._deny_non_loopback():
            return
        if not (self.path.startswith("http://") or self.path.startswith("https://")):
            self.send_error(400, "absolute-form URL required")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.send_error(400, "bad Content-Length")
            return
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        if self.upstream.auth_header:
            headers["Proxy-Authorization"] = self.upstream.auth_header
        headers["Connection"] = "close"
        conn = None
        try:
            conn = HTTPConnection(self.upstream.host, self.upstream.port, timeout=30)
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except Exception:
            self.send_error(502, "upstream request failed")
            return
        finally:
            if conn is not None:
                conn.close()
        try:
            self.send_response(resp.status, resp.reason)
            for key, value in resp.getheaders():
                if key.lower() in HOP_BY_HOP or key.lower() == "content-length":
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD" and data:
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.close_connection = True

    do_GET = _forward
    do_POST = _forward
    do_PUT = _forward
    do_DELETE = _forward
    do_PATCH = _forward
    do_HEAD = _forward
    do_OPTIONS = _forward


class LocalProxy(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, upstream: Upstream, port: int = 0):
        self.upstream = upstream
        super().__init__(("127.0.0.1", port), _Handler)


def spawn(home_dir: str, env=None) -> tuple[subprocess.Popen, int]:
    """로컬 프록시 데몬을 띄우고 (프로세스, 포트)를 돌려준다."""
    upstream = upstream_from_env(env)
    if upstream is None:
        raise LocalProxyError("환경변수에 상류 프록시가 없습니다")
    ready_file = os.path.join(home_dir, "localproxy.json")
    try:
        os.unlink(ready_file)
    except OSError:
        pass
    log_path = os.path.join(home_dir, "localproxy.log")
    log = open(log_path, "ab")
    proc = subprocess.Popen(
        [sys.executable, "-m", "muse_korea.localproxy", "--ready-file", ready_file],
        stdout=subprocess.DEVNULL, stderr=log, stdin=subprocess.DEVNULL,
        env=dict(os.environ if env is None else env), start_new_session=True,
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        if proc.poll() is not None:
            raise LocalProxyError(f"로컬 프록시가 바로 종료됐습니다 (로그: {log_path})")
        try:
            with open(ready_file, encoding="utf-8") as fh:
                info = json.load(fh)
            return proc, int(info["port"])
        except (OSError, ValueError, KeyError):
            time.sleep(0.1)
    proc.kill()
    raise LocalProxyError("로컬 프록시가 15초 안에 뜨지 않았습니다")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="muse-korea-local-proxy",
                                     description="인증이 필요한 상류 프록시 앞에 두는 127.0.0.1 포워드 프록시")
    parser.add_argument("--port", type=int, default=0, help="들을 포트 (기본: 빈 포트)")
    parser.add_argument("--ready-file", required=True, help="바인딩한 뒤 포트를 JSON으로 기록할 파일")
    args = parser.parse_args(argv)
    upstream = upstream_from_env()
    if upstream is None:
        print("no upstream proxy in environment", file=sys.stderr)
        return 2
    try:
        server = LocalProxy(upstream, args.port)
    except OSError as exc:
        print(f"cannot bind local proxy: {exc}", file=sys.stderr)
        return 1
    ready = {"port": server.server_address[1], "upstream_host": upstream.host,
             "upstream_port": upstream.port, "auth": bool(upstream.username)}
    tmp = args.ready_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(ready, fh)
    os.replace(tmp, args.ready_file)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
