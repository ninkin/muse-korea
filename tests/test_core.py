"""네트워크 없이 도는 단위 테스트."""
import io
import json
import os
import stat

import pytest

from muse_korea import cron, flow, qr, services
from muse_korea import browser
from muse_korea.browser import launch_args
from muse_korea.cli import build_parser
from muse_korea.core import Emitter, write_private


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_KR_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MUSE_KR_CDP_URL", raising=False)


def make_page_png(payload: str, offset=(300, 200)) -> bytes:
    """흰 화면 한쪽에 QR이 있는 가짜 화면 캡처."""
    import qrcode
    from PIL import Image

    code = qrcode.make(payload, box_size=4, border=2).convert("RGB")
    page = Image.new("RGB", (1280, 900), "white")
    page.paste(code, offset)
    out = io.BytesIO()
    page.save(out, format="PNG")
    return out.getvalue()


def test_qr_is_found_cropped_and_still_scannable():
    payload = "https://example.com/qr_login/confirm?token=abc123"
    png = make_page_png(payload)
    text, box = qr.find_qr(png)
    assert text == payload
    assert 290 <= box[0] <= 330 and 190 <= box[1] <= 230
    cropped = qr.crop_qr(png, box)
    assert qr.find_qr(cropped)[0] == payload  # 잘라낸 이미지도 스캔된다

    from PIL import Image

    assert min(Image.open(io.BytesIO(cropped)).size) >= 480


def test_small_decorative_qr_is_ignored():
    import qrcode
    from PIL import Image

    tiny = qrcode.make("https://plus.gov.kr/fido", box_size=2, border=1).convert("RGB")
    assert tiny.width < qr.MIN_SIDE
    page = Image.new("RGB", (800, 600), "white")
    page.paste(tiny, (500, 300))
    out = io.BytesIO()
    page.save(out, format="PNG")
    assert qr.find_qr(out.getvalue()) is None


def test_no_qr_on_blank_page():
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (400, 300), "white").save(out, format="PNG")
    assert qr.find_qr(out.getvalue()) is None


def test_ascii_qr_renders():
    assert len(qr.ascii_qr("https://example.com").splitlines()) > 10


def test_signature_ignores_countdown():
    a = "QR 코드를 촬영하고 로그인 하세요 87 남은 시간 02:58"
    b = "QR 코드를 촬영하고 로그인 하세요 87 남은 시간 02:41"
    c = "앱에서 숫자를 선택해 주세요 87"
    assert qr.signature(a) == qr.signature(b)
    assert qr.signature(a) != qr.signature(c)
    assert qr.signature("남은 시간04:58 4 분, 58 초") == qr.signature("남은 시간03:10 3 분, 10 초")


def test_qr_link_only_for_https():
    assert qr.link("https://nid.naver.com/nidlogin.qrcode?mode=qrcode&qrcodesession=abc") .startswith("https://nid.naver.com/")
    assert qr.link("  https://daangn.com/kr/link/x?token=1\n") == "https://daangn.com/kr/link/x?token=1"
    assert qr.link("http://example.com/x") == ""      # 암호화되지 않은 주소는 링크로 내보내지 않는다
    assert qr.link("WIFI:S:home;T:WPA;P:pw;;") == ""
    assert qr.link("https://a.example/x 그리고 다른 글자") == ""
    assert qr.link("") == ""


def test_numbers_and_remaining():
    naver = ["QR 코드를 촬영하고 로그인 하세요", "QR Code", "87", "남은 시간", "02:55"]
    assert qr.numbers(naver) == ["87"]
    assert qr.remaining(naver) == "02:55"
    gov = ["QR코드 로그인", "남은시간 00:57", "01", "스마트기기 카메라 앱으로", "02", "URL을 선택하여", "03"]
    assert qr.numbers(gov) == []  # 안내 단계 번호는 확인 숫자가 아니다
    assert qr.remaining(gov) == "00:57"
    daangn = ["휴대폰 카메라로 QR 코드를 스캔해 주세요", "휴대폰 번호", "QR 코드", "53초 남음", "스캔 방법 보기"]
    assert qr.numbers(daangn) == []
    assert qr.remaining(daangn) == "00:53"


def test_focus_skips_site_navigation():
    text = "본문 바로가기\n정부24\n민원서비스\n고객센터\nQR코드 로그인\n아래 QR코드를 촬영해 주세요\n남은시간 00:57"
    assert qr.focus(text)[:3] == ["고객센터", "QR코드 로그인", "아래 QR코드를 촬영해 주세요"]


def test_builtin_services():
    registry = services.load()
    assert set(registry) >= {"naver", "kakao", "coupang", "gov24", "korail", "catchtable", "catchtable-naver", "daangn"}
    catch = registry["catchtable"]
    assert catch.on_login_page("https://app.catchtable.co.kr/ct/login")
    assert catch.on_login_page("https://app.catchtable.co.kr/ct/oauth/naver_callback?code=x")
    assert catch.on_login_page("https://nid.naver.com/oauth2.0/authorize?client_id=x")
    assert not catch.on_login_page("https://app.catchtable.co.kr/ct/mydining/my/planned")
    assert catch.out_selector and catch.owns("app.catchtable.co.kr")
    naver = registry["naver"]
    assert naver.on_login_page("https://nid.naver.com/nidlogin.login?mode=form&url=x")
    assert not naver.on_login_page("https://www.naver.com/")
    assert naver.owns(".naver.com") and naver.owns("nid.naver.com") and not naver.owns("evilnaver.com")
    korail = registry["korail"]
    assert korail.on_login_page("https://accounts.kakao.com/login/?continue=x")  # 카카오 팝업도 로그인 중으로 본다
    assert not korail.on_login_page("https://www.korail.com/ticket/main")
    for s in registry.values():
        assert s.login_url.startswith("https://") and s.check_url.startswith("https://")


def test_custom_services_file(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "services.json").write_text(json.dumps([
        {"name": "srt", "label": "SRT", "login_url": "https://etk.srail.kr/cmc/01/selectLoginForm.do",
         "check_url": "https://etk.srail.kr/hpg/hra/02/selectReservationList.do",
         "login_re": "selectLoginForm", "domains": ["srail.kr"]},
        {"name": "naver", "note": "덮어쓴 메모"},
        {"name": "broken"},
    ]), encoding="utf-8")
    registry = services.load()
    assert registry["srt"].label == "SRT"
    assert registry["naver"].note == "덮어쓴 메모" and registry["naver"].steps
    assert "broken" not in registry


def test_adhoc_service_domain():
    s = services.adhoc("https://www.hometax.go.kr/login?x=1")
    assert s.domains == ["hometax.go.kr"]
    assert s.on_login_page("https://www.hometax.go.kr/login?y=2")
    assert services.adhoc("https://app.example.com/signin").domains == ["example.com"]


def test_only_service_cookies_are_kept():
    registry = list(services.load().values())
    cookies = [
        {"name": "NID_AUT", "value": "a", "domain": ".naver.com", "path": "/"},
        {"name": "sid", "value": "b", "domain": "mail.google.com", "path": "/"},
        {"name": "x", "value": "c", "domain": "plus.gov.kr", "path": "/"},
    ]
    assert [c["name"] for c in flow.owned(cookies, registry)] == ["NID_AUT", "x"]


def test_restorable_cookies():
    saved = [
        {"name": "session", "value": "1", "domain": ".naver.com", "path": "/", "expires": -1, "httpOnly": True},
        {"name": "old", "value": "2", "domain": ".naver.com", "path": "/", "expires": 100},
        {"name": "keep", "value": "3", "domain": ".naver.com", "path": "/", "expires": 2000, "sameSite": "Lax"},
        {"name": "have", "value": "4", "domain": ".naver.com", "path": "/", "expires": -1},
    ]
    present = [{"name": "have", "domain": ".naver.com", "path": "/"}]
    out = flow.restorable(saved, present, at=1000)
    assert [c["name"] for c in out] == ["session", "keep"]
    assert "expires" not in out[0] and out[1]["expires"] == 2000  # 세션 쿠키는 만료 없이 되살린다


class FakeContext:
    def __init__(self, cookies):
        self._cookies = cookies

    def cookies(self):
        return self._cookies


def test_cookie_export_formats():
    context = FakeContext([
        {"name": "A", "value": "1", "domain": ".naver.com", "path": "/", "secure": True, "expires": 1999999999.5},
        {"name": "B", "value": "2", "domain": "nid.naver.com", "path": "/", "expires": -1},
        {"name": "C", "value": "3", "domain": ".kakao.com", "path": "/"},
    ])
    naver = services.load()["naver"]
    assert flow.export_cookies(context, naver, "header") == "A=1; B=2"
    rows = flow.export_cookies(context, naver, "netscape").splitlines()
    assert rows[1] == ".naver.com\tTRUE\t/\tTRUE\t1999999999\tA\t1"
    assert rows[2] == "nid.naver.com\tFALSE\t/\tFALSE\t0\tB\t2"
    assert [c["name"] for c in json.loads(flow.export_cookies(context, naver, "json"))["cookies"]] == ["A", "B"]


def test_private_files_are_600(tmp_path):
    path = tmp_path / "state.json"
    write_private(path, "{}")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_crontab_merge_keeps_other_lines():
    existing = "0 9 * * * /usr/bin/backup\n*/10 * * * * old keepalive # muse-korea-keepalive\n"
    entry = cron.line(20, "/bin/muse-kr")
    assert entry.startswith("*/20 * * * * /bin/muse-kr keepalive >> ") and entry.endswith(cron.TAG)
    merged = cron.merge(existing, entry)
    assert merged.splitlines() == ["0 9 * * * /usr/bin/backup", entry]
    assert cron.merge(merged, None) == "0 9 * * * /usr/bin/backup\n"
    assert cron.merge("", None) == ""
    assert cron.line(1, "x").startswith("*/5 ") and cron.line(500, "x").startswith("*/59 ")


def test_launch_args_use_plain_browser_flags(tmp_path):
    args = launch_args("/bin/chrome", tmp_path, 9344, headless=False)
    assert f"--user-data-dir={tmp_path}" in args and "--remote-debugging-port=9344" in args
    assert "--headless=new" not in args
    assert not any("user-agent" in a or "AutomationControlled" in a for a in args)  # 위장 옵션은 쓰지 않는다
    assert "--headless=new" in launch_args("/bin/chrome", tmp_path, 9344, headless=True)
    assert "--accept-lang=ko-KR,ko,en-US,en" in args  # 영어 VM에서도 한국어 화면을 받는다


def test_no_sandbox_only_when_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(browser.sys, "platform", "linux")
    monkeypatch.setattr(browser.os, "geteuid", lambda: 1000, raising=False)
    assert "--no-sandbox" not in launch_args("/bin/chrome", tmp_path, 9344, headless=False)
    assert "--no-sandbox" in launch_args("/bin/chrome", tmp_path, 9344, headless=False, sandbox=False)


def test_explain_browser_exit():
    sandbox = "[1:1:FATAL:content/browser/zygote_host/zygote_host_impl_linux.cc:128] No usable sandbox! If you are running on Ubuntu 23.10+"
    assert browser.sandbox_failed(sandbox) and "샌드박스" in browser.explain(sandbox)
    assert not browser.sandbox_failed("[ERROR:dbus/bus.cc:405] Failed to connect to the bus")
    missing = "chrome: error while loading shared libraries: libnss3.so: cannot open shared object file"
    assert "libnss3.so" in browser.explain(missing)
    assert "화면" in browser.explain("[ERROR:ui/ozone/platform/x11/ozone_platform_x11.cc:249] Missing X server or $DISPLAY")
    # 흔한 잡음(dbus, crashpad)은 건너뛰고 마지막 의미 있는 줄을 고른다
    noisy = "something went wrong here\n[ERROR:dbus/bus.cc:405] Failed to connect to the bus\n"
    assert browser.explain(noisy) == "something went wrong here"
    assert browser.explain("")


def test_local_port_bypasses_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "corp.example")
    monkeypatch.delenv("no_proxy", raising=False)
    browser.bypass_proxy_for_local()
    browser.bypass_proxy_for_local()  # 여러 번 불러도 겹쳐 쌓이지 않는다
    assert browser.os.environ["NO_PROXY"] == "corp.example,127.0.0.1,localhost"
    assert browser.os.environ["no_proxy"] == "127.0.0.1,localhost"


def test_emitter_json_and_human():
    sink = io.StringIO()
    emit = Emitter(True, sink=sink)
    emit("qr", service="naver", label="네이버", n=1, numbers=["87"], remaining="", ascii=None)
    record = json.loads(sink.getvalue())
    assert record == {"event": "qr", "service": "naver", "label": "네이버", "n": 1, "numbers": ["87"]}

    sink = io.StringIO()
    Emitter(False, sink=sink)("qr", service="naver", label="네이버", n=1, numbers=["87"], qr_png="/tmp/q.png")
    assert "87" in sink.getvalue() and "/tmp/q.png" in sink.getvalue()


def test_cli_parses_main_commands():
    parser = build_parser()
    args = parser.parse_args(["login", "naver", "--detach", "--timeout", "60"])
    assert args.service == "naver" and args.detach and args.timeout == 60
    assert parser.parse_args(["login", "--url", "https://x.kr/login"]).service == "custom"
    assert parser.parse_args(["keepalive", "--install", "--interval", "15"]).interval == 15
    assert parser.parse_args(["cookies", "kakao", "--format", "netscape"]).format == "netscape"


class FakeOpenPage:
    def __init__(self):
        self.goto_calls = []

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_calls.append(url)

    def wait_for_timeout(self, ms):
        pass


def test_open_retries_failed_step_when_popup_opens_late(monkeypatch):
    service = services.load()["korail"]
    main, popup = FakeOpenPage(), FakeOpenPage()
    calls = {"newest": 0}
    clicks = []

    def fake_click(page, text, wait=6.0, force=True):
        clicks.append(text)
        if text == "카카오 로그인":
            return True
        return clicks.count("QR코드 로그인") > 1  # 처음에는 안 눌리고, 다시 시도하면 눌린다

    def fake_newest(context, known, fallback):
        calls["newest"] += 1
        return main if calls["newest"] < 3 else popup

    monkeypatch.setattr(flow, "_click", fake_click)
    monkeypatch.setattr(flow, "_newest", fake_newest)
    assert flow._open(object(), service, main, set()) is popup
    assert clicks.count("QR코드 로그인") == 2
    assert main.goto_calls == ["https://www.korail.com/ticket/login"]


def test_open_fast_path_clicks_each_step_once(monkeypatch):
    service = services.load()["korail"]
    main = FakeOpenPage()
    clicks = []
    monkeypatch.setattr(flow, "_click", lambda page, text, wait=6.0, force=True: clicks.append(text) or True)
    monkeypatch.setattr(flow, "_newest", lambda context, known, fallback: fallback)
    assert flow._open(object(), service, main, set()) is main
    assert clicks == ["카카오 로그인", "QR코드 로그인"]


class FakeCheckResponse:
    def __init__(self, status=200):
        self.status = status


class FakeLocator:
    def __init__(self, count):
        self._count = count

    def count(self):
        return self._count


class FakeCheckPage:
    def __init__(self, url, login_link_count):
        self.url = url
        self._login_link_count = login_link_count

    def goto(self, url, wait_until=None, timeout=None):
        self.url = url
        return FakeCheckResponse(200)

    def wait_for_timeout(self, ms):
        pass

    def inner_text(self, selector, timeout=None):
        return "본문 바로가기 / 로그인"

    def locator(self, selector):
        return FakeLocator(self._login_link_count if selector == "a.btnGoLogin" else 0)

    def is_closed(self):
        return False

    def close(self):
        pass


class FakeCheckContext:
    def __init__(self, page):
        self._page = page
        self.pages = [page]

    def new_page(self):
        return self._page


def test_korail_check_tells_logged_out_by_login_link():
    service = services.load()["korail"]
    assert service.out_selector == "a.btnGoLogin"
    logged_out = flow.check(
        FakeCheckContext(FakeCheckPage("https://www.korail.com/ticket/myticket/list", 1)), service)
    assert logged_out is False
    logged_in = flow.check(
        FakeCheckContext(FakeCheckPage("https://www.korail.com/ticket/myticket/list", 0)), service)
    assert logged_in is True
