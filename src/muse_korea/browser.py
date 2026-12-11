"""전용 프로필의 Chrome을 백그라운드로 띄워 두고 CDP로 붙는다.

브라우저를 계속 켜 두기 때문에 세션 쿠키가 유지되고, 다른 도구도 같은 포트로 붙을 수 있다.
MUSE_KR_CDP_URL 을 주면 새로 띄우지 않고 이미 실행 중인 브라우저(예: VM의 브라우저)에 붙는다.
지문 위조·탐지 우회는 하지 않는다. 일반 Chrome을 그대로 쓴다.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from . import localproxy
from .core import home, read_json, subdir, write_json

DEFAULT_PORT = 9344
MAC = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
]
LINUX = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"]
WINDOWS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]


class BrowserError(RuntimeError):
    pass


def info_path() -> Path:
    return home() / "browser.json"


def external_endpoint() -> str:
    return os.environ.get("MUSE_KR_CDP_URL", "").strip()


def find_browser() -> str | None:
    """시스템 Chrome 계열을 먼저 찾고, 없으면 Playwright가 내려받은 Chromium을 쓴다."""
    forced = os.environ.get("MUSE_KR_BROWSER")
    if forced:
        return forced if os.path.exists(forced) else shutil.which(forced)
    if sys.platform == "darwin":
        found = next((p for p in MAC if os.path.exists(p)), None)
    elif sys.platform.startswith("win"):
        found = next((p for p in WINDOWS if os.path.exists(p)), None)
    else:
        found = next((shutil.which(n) for n in LINUX if shutil.which(n)), None)
    return found or bundled_chromium()


def bundled_chromium() -> str | None:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            path = pw.chromium.executable_path
        return path if path and os.path.exists(path) else None
    except Exception:
        return None


# VM에는 HTTP_PROXY 가 걸려 있는 일이 많다. 내 컴퓨터의 디버깅 포트까지 프록시로 보내면 연결이 안 된다.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def bypass_proxy_for_local() -> None:
    """Playwright 드라이버와 브라우저도 127.0.0.1 은 프록시를 거치지 않게 한다."""
    for key in ("NO_PROXY", "no_proxy"):
        hosts = [h.strip() for h in os.environ.get(key, "").split(",") if h.strip()]
        os.environ[key] = ",".join(hosts + [h for h in ("127.0.0.1", "localhost") if h not in hosts])


def alive(port: int) -> bool:
    try:
        with _DIRECT.open(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


SANDBOX_MARKS = ("No usable sandbox", "sandbox_host_linux", "Failed to move to new namespace",
                 "setuid sandbox", "zygote_host_impl_linux")
NOISE = ("dbus/", "crashpad", "cpufreq", "DevTools listening", "gpu/", "angle", "vaapi", "fontconfig")


def sandbox_failed(log: str) -> bool:
    return any(mark in log for mark in SANDBOX_MARKS)


def explain(log: str) -> str:
    """브라우저 로그에서 꺼진 이유를 한 줄로 고른다."""
    import re

    lib = re.search(r"error while loading shared libraries: (\S+?):", log)
    if lib:
        return f"필요한 라이브러리가 없습니다 ({lib.group(1)}). `python -m playwright install-deps chromium` 을 실행하세요."
    if sandbox_failed(log):
        return "이 환경에서는 Chromium 샌드박스를 쓸 수 없습니다 (권한이 제한된 컨테이너)."
    if re.search(r"Missing X server|Unable to open X display|cannot open display", log, re.I):
        return "화면(DISPLAY)에 연결하지 못했습니다. `apt-get install -y xvfb` 후 다시 시도하세요."
    if re.search(r"SingletonLock|profile appears to be in use|Failed to create .*(profile|user data)", log, re.I):
        return "프로필 폴더를 쓸 수 없습니다 (다른 브라우저가 쓰는 중이거나 쓰기 권한 없음)."
    lines = [ln.strip() for ln in log.splitlines() if ln.strip() and not any(n in ln for n in NOISE)]
    return lines[-1][:240] if lines else "브라우저가 아무 것도 남기지 않고 종료됐습니다."


def _free_port(preferred: int) -> int:
    for port in (preferred, 0):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return sock.getsockname()[1]
            except OSError:
                continue
    raise BrowserError("빈 포트를 찾지 못했습니다")


def _has_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _start_xvfb(env: dict) -> int | None:
    """화면이 없는 리눅스(VM)에서 가상 화면을 띄운다. 헤드리스 브라우저는 네이버·쿠팡이 막는다."""
    if not shutil.which("Xvfb"):
        return None
    for number in range(99, 110):
        if os.path.exists(f"/tmp/.X11-unix/X{number}"):
            continue
        proc = subprocess.Popen(
            ["Xvfb", f":{number}", "-screen", "0", "1280x900x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        time.sleep(0.6)
        if proc.poll() is None:
            env["DISPLAY"] = f":{number}"
            return proc.pid
    return None


def launch_args(binary: str, profile: Path, port: int, headless: bool, sandbox: bool = True,
                ignore_cert_errors: bool = False) -> list[str]:
    args = [
        binary,
        f"--user-data-dir={profile}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--lang=ko-KR",
        "--accept-lang=ko-KR,ko,en-US,en",  # 영어로 맞춰진 VM에서도 한국어 화면을 받는다
        "--window-size=1280,900",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
    ]
    if sys.platform == "darwin":
        args.append("--use-mock-keychain")  # 키체인 허용 창이 뜨지 않게 한다
    elif sys.platform.startswith("linux"):
        args.append("--password-store=basic")  # 키링이 없는 VM에서도 쿠키를 저장한다
        if not sandbox or (hasattr(os, "geteuid") and os.geteuid() == 0):
            args.append("--no-sandbox")  # root이거나 샌드박스를 쓸 수 없는 컨테이너에서만 붙인다
    if headless:
        args.append("--headless=new")
    if ignore_cert_errors:
        # MUSE_KR_IGNORE_CERT_ERRORS=1 일 때만. TLS 가로채기 CA를 Chrome이 신뢰하지 못할 때
        # 마지막 수단으로 쓴다. 모든 인증서 오류를 무시하므로 로그인에는 쓰지 않는 편이 좋다.
        args.append("--ignore-certificate-errors")
    args.append("about:blank")
    return args


def start(headless: bool | None = None) -> dict:
    """브라우저가 없으면 띄우고, 접속 정보를 돌려준다."""
    bypass_proxy_for_local()
    if external_endpoint():
        return {"endpoint": external_endpoint(), "external": True, "started": False}
    info = read_json(info_path(), {})
    if info.get("port") and alive(info["port"]):
        # 로컬 프록시가 죽었는데 브라우저만 살아 있으면 Chrome이 가리키는 포트가
        # 사라진 상태라 다시 접속이 안 된다. 둘 다 내리고 처음부터 띄운다.
        proxy_port = info.get("proxy", {}).get("port")
        if localproxy.wants_local_proxy() and not localproxy.is_alive(proxy_port):
            stop()
        else:
            return {**info, "started": False}
    elif info.get("proxy", {}).get("pid"):
        # 브라우저는 꺼졌는데 로컬 프록시만 남은 경우 정리한다.
        _kill(info["proxy"]["pid"])
        info = {}

    binary = find_browser()
    if not binary:
        raise BrowserError("Chrome/Chromium을 찾지 못했습니다. `muse-kr setup` 을 먼저 실행하세요.")
    if headless is None:
        headless = os.environ.get("MUSE_KR_HEADLESS") == "1"
    env = dict(os.environ)
    if sys.platform.startswith("linux"):
        # 리눅스 Chrome은 --lang 보다 환경변수를 따른다. VM은 대개 영어라 사이트가 영어 화면을 주고,
        # 그러면 "QR코드 로그인" 같은 한글 버튼을 찾지 못한다.
        env["LANGUAGE"] = "ko_KR:ko:en_US:en"
    # 인증이 필요한 상류 프록시가 있으면 Chrome이 407을 받아 터널을 못 뚫는다.
    # 로컬 포워드 프록시를 띄워 인증을 붙이고, Chrome은 127.0.0.1만 보게 한다.
    proxy_proc = None
    proxy_port = None
    if localproxy.wants_local_proxy():
        try:
            proxy_proc, proxy_port = localproxy.spawn(home())
        except localproxy.LocalProxyError as exc:
            raise BrowserError(f"로컬 프록시를 띄우지 못했습니다: {exc}")
        # ALL_PROXY까지 함께 바꾼다. Chrome은 ALL_PROXY를 개별 변수보다
        # 먼저 볼 수 있어, 그대로 두면 인증정보 없는 CONNECT를 상류로 보내 407을 받는다.
        # 토큰이 브라우저 프로세스 환경에 남지 않게 하는 효과도 있다.
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[key] = f"http://127.0.0.1:{proxy_port}"
    ignore_cert_errors = os.environ.get("MUSE_KR_IGNORE_CERT_ERRORS") == "1"
    xvfb_pid = None
    warning = ""
    if sys.platform.startswith("linux") and not headless and not _has_display():
        xvfb_pid = _start_xvfb(env)
        if xvfb_pid is None:
            headless = True
            warning = "화면(DISPLAY)도 Xvfb도 없어 헤드리스로 실행합니다. 네이버·쿠팡은 헤드리스를 차단합니다. `apt-get install -y xvfb` 후 `muse-kr browser stop` 하고 다시 시도하세요."

    port = _free_port(int(os.environ.get("MUSE_KR_PORT") or DEFAULT_PORT))
    profile = subdir("profile")
    log_path = home() / "browser.log"
    # MUSE_KR_NO_SANDBOX: 1 이면 처음부터 끄고, 0 이면 끄지 않는다. 없으면 샌드박스 오류로 꺼졌을 때만 끈다.
    choice = os.environ.get("MUSE_KR_NO_SANDBOX", "")
    sandbox = choice != "1"
    while True:
        offset = log_path.stat().st_size if log_path.exists() else 0
        with open(log_path, "ab") as log:
            proc = subprocess.Popen(
                launch_args(binary, profile, port, headless, sandbox, ignore_cert_errors),
                stdout=log, stderr=log, stdin=subprocess.DEVNULL, env=env, start_new_session=True,
            )
        deadline = time.time() + 30
        while time.time() < deadline and not alive(port) and proc.poll() is None:
            time.sleep(0.25)
        if alive(port):
            break
        exited = proc.poll() is not None
        with open(log_path, "rb") as fh:
            fh.seek(offset)
            output = fh.read().decode("utf-8", "replace")
        if exited and sandbox and choice != "0" and sandbox_failed(output):
            sandbox = False
            warning = (warning + " " if warning else "") + (
                "이 환경에서는 Chromium 샌드박스를 쓸 수 없어 `--no-sandbox`로 띄웠습니다. "
                "원하지 않으면 MUSE_KR_NO_SANDBOX=0 으로 끄세요.")
            continue
        _kill(proc.pid, xvfb_pid, proxy_proc.pid if proxy_proc else None)
        if exited:
            raise BrowserError(f"브라우저가 바로 종료됐습니다. {explain(output)} (전체 로그: {log_path})")
        raise BrowserError(
            f"브라우저는 떴지만 디버깅 포트({port})가 30초 안에 열리지 않았습니다. "
            f"관리 정책이 원격 디버깅을 막고 있을 수 있습니다. MUSE_KR_BROWSER 로 다른 Chrome을 지정해 보세요. (전체 로그: {log_path})")
    info = {
        "endpoint": f"http://127.0.0.1:{port}", "port": port, "pid": proc.pid, "xvfb_pid": xvfb_pid,
        "binary": binary, "headless": bool(headless), "sandbox": sandbox, "profile": str(profile),
    }
    if proxy_proc is not None:
        info["proxy"] = {"pid": proxy_proc.pid, "port": proxy_port}
    write_json(info_path(), info)
    return {**info, "started": True, "warning": warning}


def _kill(*pids) -> bool:
    killed = False
    for pid in pids:
        if not pid:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            killed = True
        except (OSError, ProcessLookupError):
            pass
    return killed


def check() -> tuple[str | None, str]:
    """실제로 띄워 본다. (실패 이유 또는 None, 알릴 말) 을 돌려준다. 원래 꺼져 있었으면 다시 끈다."""
    if external_endpoint():
        try:
            with _DIRECT.open(external_endpoint().rstrip("/") + "/json/version", timeout=3):
                return None, ""
        except Exception as exc:
            return f"MUSE_KR_CDP_URL 에 연결하지 못했습니다: {str(exc)[:160]}", ""
    try:
        info = start()
    except BrowserError as exc:
        return str(exc), ""
    if info.get("started"):
        stop()
    return None, info.get("warning", "")


def driver_error() -> str | None:
    """Playwright 드라이버(node)가 도는지 본다. 리눅스 arm64 에서는 libatomic1 이 없으면 실행되지 않는다."""
    try:
        from playwright.sync_api import sync_playwright

        sync_playwright().start().stop()
        return None
    except Exception as exc:
        reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200]
        try:  # 드라이버가 죽은 진짜 이유는 node 의 오류 출력에 있다
            from playwright._impl._driver import compute_driver_executable

            node = str(compute_driver_executable()[0])
            done = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10)
            if done.returncode != 0 and done.stderr.strip():
                reason = done.stderr.strip().splitlines()[-1][:240]
        except Exception:
            pass
        return reason


def stop() -> bool:
    """우리가 띄운 브라우저만 끈다. 외부 브라우저(MUSE_KR_CDP_URL)는 건드리지 않는다.
    로컬 프록시를 함께 띄웠으면 그것도 같이 내린다."""
    info = read_json(info_path(), {})
    stopped = _kill(info.get("pid"), info.get("xvfb_pid"), info.get("proxy", {}).get("pid"))
    try:
        info_path().unlink()
    except OSError:
        pass
    return stopped


def status() -> dict:
    if external_endpoint():
        return {"external": True, "endpoint": external_endpoint()}
    info = read_json(info_path(), {})
    return {**info, "running": bool(info.get("port") and alive(info["port"]))}


def ensure_tab(endpoint: str) -> None:
    """탭이 하나도 없으면(macOS에서 창을 모두 닫은 경우) CDP 연결이 실패하므로 빈 탭을 연다."""
    base = endpoint.rstrip("/")
    try:
        with _DIRECT.open(f"{base}/json/list", timeout=3) as resp:
            targets = json.loads(resp.read().decode("utf-8"))
        if any(t.get("type") == "page" for t in targets):
            return
        request = urllib.request.Request(f"{base}/json/new?about:blank", method="PUT")
        _DIRECT.open(request, timeout=3).close()
        time.sleep(0.3)
    except Exception:
        pass  # 연결 단계에서 구체적인 오류를 낸다


@contextmanager
def session(headless: bool | None = None):
    """(context, 시작 정보) 를 넘긴다. 끝나도 브라우저는 계속 켜 둔다."""
    from playwright.sync_api import sync_playwright

    info = start(headless)
    ensure_tab(info["endpoint"])
    pw = sync_playwright().start()
    try:
        try:
            browser = pw.chromium.connect_over_cdp(info["endpoint"])
        except Exception as exc:
            reason = str(exc).splitlines()[0][:200]
            raise BrowserError(f"브라우저에 연결하지 못했습니다 ({info['endpoint']}): {reason}") from exc
        if not browser.contexts:
            raise BrowserError("브라우저에 기본 컨텍스트가 없습니다.")
        yield browser.contexts[0], info
    finally:
        pw.stop()  # 연결만 끊는다


def keep_one_tab(context, closing) -> None:
    """리눅스 Chrome은 마지막 창이 닫히면 종료되므로 탭 하나는 남긴다."""
    others = [p for p in context.pages if p is not closing and not p.is_closed()]
    if not others:
        context.new_page().goto("about:blank")


def dump_info() -> str:
    return json.dumps(status(), ensure_ascii=False)
