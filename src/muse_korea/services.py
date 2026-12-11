"""한국 서비스 목록. 사용자 정의는 ~/.config/muse-korea/services.json 에 같은 형식으로 추가한다.

각 값은 2026-12 기준 실제 로그인 페이지에서 확인했다. 사이트가 바뀌면 여기만 고치면 된다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, fields

from .core import home, read_json


@dataclass
class Service:
    name: str
    label: str
    login_url: str
    check_url: str  # 로그인이 필요한 페이지. 로그아웃 상태면 login_re 로 튕긴다.
    login_re: str  # 로그인 화면 URL 패턴
    domains: list[str]  # 이 서비스의 쿠키 도메인 (저장·내보내기 범위)
    steps: list[str] = field(default_factory=list)  # QR 화면까지 차례로 누를 글자
    refresh: list[str] = field(default_factory=list)  # QR 만료 시 차례로 누를 글자
    in_text: str = ""  # check_url 에 이 글자가 보여야 로그인 상태로 본다
    out_selector: str = ""  # check_url 에 이 요소가 있으면 로그아웃 상태로 본다
    ready_text: str = ""  # 이 글자가 보인 뒤에 판정한다 (늦게 그려지는 사이트)
    keepalive_click: list[str] = field(default_factory=list)  # 세션 연장 버튼
    app: str = ""  # 어떤 앱으로 스캔하는지
    note: str = ""
    qr: bool = True

    def on_login_page(self, url: str) -> bool:
        return bool(re.search(self.login_re, url or ""))

    def owns(self, cookie_domain: str) -> bool:
        host = (cookie_domain or "").lstrip(".").lower()
        return any(host == d or host.endswith("." + d) for d in self.domains)


CATCHTABLE_LOGIN = r"catchtable\.co\.kr/ct/(login|oauth)|accounts\.kakao\.com|kauth\.kakao\.com|nid\.naver\.com"

BUILTIN = [
    Service(
        name="naver",
        label="네이버",
        # nidlogin.login?mode=qrcode 로 바로 열면 차단 화면이 나와서, 기본 화면에서 눌러 들어간다.
        login_url="https://nid.naver.com/nidlogin.login",
        steps=["QR 코드 로그인", "QR 코드 만들기"],
        refresh=["QR 코드 만들기"],
        check_url="https://nid.naver.com/user2/help/myInfoV2?lang=ko_KR",
        login_re=r"nid\.naver\.com/nidlogin",
        domains=["naver.com"],
        app="네이버 앱 > 검색창 옆 렌즈 > QR 코드 스캔 후, 화면의 숫자를 앱에서 선택",
        note="QR 유효 시간 3분",
    ),
    Service(
        name="kakao",
        label="카카오",
        login_url="https://accounts.kakao.com/login/?continue=https%3A%2F%2Faccounts.kakao.com%2Fweblogin%2Faccount%2Finfo",
        steps=["QR코드 로그인"],
        refresh=["QR코드 새로고침"],
        check_url="https://accounts.kakao.com/weblogin/account/info",
        login_re=r"accounts\.kakao\.com/(login|qr_login)",
        domains=["kakao.com"],
        app="카카오톡 > 더보기 > 우측 상단 QR코드 스캔",
        note="QR 유효 시간 5분",
    ),
    Service(
        name="coupang",
        label="쿠팡",
        login_url="https://login.coupang.com/login/login.pang",
        steps=["QR코드 로그인"],
        refresh=["재시도"],
        check_url="https://mc.coupang.com/ssr/desktop/order/list",
        login_re=r"login\.coupang\.com/login",
        domains=["coupang.com"],
        app="휴대폰 카메라(또는 쿠팡 앱)로 스캔 후, 화면의 숫자를 앱에서 선택",
        note="헤드리스 브라우저는 차단된다 (403). 화면이 있는 Chrome 필요",
    ),
    Service(
        name="gov24",
        label="정부24",
        login_url="https://plus.gov.kr/login/",
        steps=["QR코드 로그인"],
        refresh=["QR코드 생성"],
        check_url="https://plus.gov.kr/mypage/",
        login_re=r"plus\.gov\.kr/login|www\.gov\.kr/nlogin",
        in_text="로그아웃",
        domains=["gov.kr"],
        keepalive_click=["로그인 연장하기"],
        app="정부24+ 앱에 생체인증을 등록해 둔 뒤, 휴대폰 카메라로 스캔",
        note="QR 유효 시간 1분. 세션이 짧아 자주 다시 로그인해야 한다",
    ),
    Service(
        name="korail",
        label="코레일",
        login_url="https://www.korail.com/ticket/login",
        steps=["카카오 로그인", "QR코드 로그인"],
        refresh=["QR코드 새로고침"],
        check_url="https://www.korail.com/ticket/myticket/list",
        login_re=r"korail\.com/ticket/login|accounts\.kakao\.com|kauth\.kakao\.com",
        # 로그아웃 상태의 예매내역 페이지는 로그인 화면으로 튕기지 않고 200으로 빈 화면을 준다.
        # 상단 로그인 링크(a.btnGoLogin)가 보이면 로그아웃 상태다.
        out_selector="a.btnGoLogin",
        domains=["korail.com"],
        app="카카오톡 > 더보기 > 우측 상단 QR코드 스캔 (코레일은 카카오 로그인을 거친다)",
        note="코레일 계정에 카카오 간편로그인이 연결되어 있어야 한다",
    ),
    Service(
        name="catchtable",
        label="캐치테이블",
        login_url="https://app.catchtable.co.kr/ct/login",
        steps=["카카오로 시작", "QR코드 로그인"],
        refresh=["QR코드 새로고침"],
        # 로그아웃 상태에서도 마이다이닝이 열리므로, MY 메뉴가 로그인 화면을 가리키는지로 판정한다.
        check_url="https://app.catchtable.co.kr/ct/mydining/my/planned",
        login_re=CATCHTABLE_LOGIN,
        out_selector='a[href="/ct/login"]',
        ready_text="마이다이닝",
        domains=["catchtable.co.kr"],
        app="카카오톡 > 더보기 > 우측 상단 QR코드 스캔 (캐치테이블의 '카카오로 시작'을 거친다)",
        note="카카오로 가입한 계정용. 처음 연결할 때는 카카오 동의 화면이 한 번 나온다",
    ),
    Service(
        name="catchtable-naver",
        label="캐치테이블(네이버)",
        login_url="https://app.catchtable.co.kr/ct/login",
        steps=["네이버로 시작", "QR 코드 로그인", "QR 코드 만들기"],
        refresh=["QR 코드 만들기"],
        check_url="https://app.catchtable.co.kr/ct/mydining/my/planned",
        login_re=CATCHTABLE_LOGIN,
        out_selector='a[href="/ct/login"]',
        ready_text="마이다이닝",
        domains=["catchtable.co.kr"],
        app="네이버 앱 > 검색창 옆 렌즈 > QR 코드 스캔 후, 화면의 숫자를 앱에서 선택 (캐치테이블의 '네이버로 시작'을 거친다)",
        note="네이버로 가입한 계정용",
    ),
    Service(
        name="daangn",
        label="당근",
        login_url="https://accounts.daangn.com/sign-in",
        steps=["QR 코드"],
        refresh=["확인", "재시도"],  # 만료 안내 창을 닫은 뒤 다시 만든다
        # 로그아웃 상태면 계정 첫 화면이 /sign-in 으로 튕긴다.
        check_url="https://accounts.daangn.com/",
        login_re=r"accounts\.daangn\.com/sign-in",
        domains=["daangn.com"],
        app="당근 앱에 로그인해 둔 휴대폰의 카메라로 스캔",
        note="QR 유효 시간 1분",
    ),
]


def load() -> dict[str, Service]:
    """내장 목록에 사용자 정의(services.json)를 덮어쓴다."""
    out = {s.name: s for s in BUILTIN}
    known = {f.name for f in fields(Service)}
    for item in read_json(home() / "services.json", []):
        if not isinstance(item, dict) or not item.get("name"):
            continue
        base = out.get(item["name"])
        merged = {**(base.__dict__ if base else {}), **{k: v for k, v in item.items() if k in known}}
        try:
            out[item["name"]] = Service(**merged)
        except TypeError:
            continue  # 필수 값이 빠진 항목은 건너뛴다
    return out


def adhoc(url: str) -> Service:
    """--url 로 임의 사이트를 지정했을 때 쓰는 임시 서비스."""
    host = re.sub(r"^https?://([^/]+).*$", r"\1", url)
    domain = ".".join(host.split(".")[-2:]) if not host.endswith((".co.kr", ".go.kr", ".or.kr")) else ".".join(host.split(".")[-3:])
    return Service(
        name="custom",
        label=host,
        login_url=url,
        check_url=url,
        login_re=re.escape(url.split("?")[0].split("#")[0]),
        domains=[domain],
    )
