"""QR 로그인, 로그인 상태 확인, 세션 유지, 쿠키 저장·복원."""
from __future__ import annotations

import time
from pathlib import Path

from . import qr
from .browser import keep_one_tab
from .core import home, now, read_json, subdir, write_json, write_private
from .services import Service

EXPIRED = ("유효시간이 지났", "유효 시간이 지났", "만료되었", "만료됐", "시간이 초과", "시간 초과")
POLL = 1.5


# ---------------------------------------------------------------- 쿠키 저장·복원

def state_path() -> Path:
    return home() / "state.json"


def meta_path() -> Path:
    return home() / "meta.json"


def owned(cookies: list[dict], services) -> list[dict]:
    """등록된 서비스 도메인의 쿠키만 남긴다. 그 밖의 쿠키는 저장하지 않는다."""
    return [c for c in cookies if any(s.owns(c.get("domain", "")) for s in services)]


def save_state(context, services) -> int:
    cookies = owned(context.cookies(), services)
    write_json(state_path(), {"saved_at": now(), "cookies": cookies})
    return len(cookies)


def restorable(saved: list[dict], present: list[dict], at: float | None = None) -> list[dict]:
    """저장본 중 아직 유효하고 브라우저에 없는 쿠키. 브라우저를 껐다 켜면 사라지는 세션 쿠키를 되살린다."""
    at = time.time() if at is None else at
    have = {(c["name"], c.get("domain"), c.get("path")) for c in present}
    out = []
    for c in saved:
        if (c.get("name"), c.get("domain"), c.get("path")) in have:
            continue
        expires = c.get("expires", -1)
        if expires not in (-1, None) and expires <= at:
            continue
        item = {k: c[k] for k in ("name", "value", "domain", "path", "httpOnly", "secure", "sameSite") if k in c}
        if expires not in (-1, None):
            item["expires"] = expires
        out.append(item)
    return out


def restore_state(context) -> int:
    saved = read_json(state_path(), {}).get("cookies", [])
    todo = restorable(saved, context.cookies())
    done = 0
    for cookie in todo:  # 하나가 거부돼도 나머지는 넣는다
        try:
            context.add_cookies([cookie])
            done += 1
        except Exception:
            pass
    return done


def mark(service: Service, **fields) -> None:
    meta = read_json(meta_path(), {})
    meta.setdefault(service.name, {}).update(fields)
    write_json(meta_path(), meta)


# ---------------------------------------------------------------- 상태 확인

def check(context, service: Service, click: bool = False):
    """로그인 상태면 True, 아니면 False, 판단할 수 없으면(차단·오류) None."""
    page = context.new_page()
    try:
        response = page.goto(service.check_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)  # 스크립트로 튕기는 사이트를 기다린다
        if response is not None and response.status >= 400:
            return None
        if service.on_login_page(page.url):
            return False
        if service.ready_text:  # 늦게 그려지는 화면은 기준 글자가 보일 때까지 기다린다
            deadline = time.time() + 8
            while service.ready_text not in page.inner_text("body"):
                if time.time() >= deadline:
                    return None
                page.wait_for_timeout(400)
        if service.out_selector and page.locator(service.out_selector).count():
            return False
        if click:
            for text in service.keepalive_click:
                _click(page, text, wait=0)
        if service.in_text:
            return service.in_text in page.inner_text("body")
        return True
    except Exception:
        return None
    finally:
        keep_one_tab(context, page)
        page.close()


def keepalive(context, services: list[Service]) -> list[dict]:
    """로그인해 둔 서비스를 한 번씩 방문해 세션을 연장하고 결과를 기록한다."""
    meta = read_json(meta_path(), {})
    out = []
    for service in services:
        if not meta.get(service.name, {}).get("logged_in_at"):
            continue
        state = check(context, service, click=True)
        status = {True: "ok", False: "expired", None: "unknown"}[state]
        fields = {"last_check": now(), "status": status}
        if state:
            fields["last_ok"] = now()
        mark(service, **fields)
        out.append({"service": service.name, "label": service.label, "status": status})
    return out


# ---------------------------------------------------------------- QR 로그인

def _click(page, text: str, wait: float = 6.0, force: bool = True) -> bool:
    """보이는 버튼·링크·글자를 찾아 누른다. 없으면 False.
    force=False면 강제 클릭을 쓰지 않는다. 팝업을 여는 단계에는 강제 클릭을
    쓰면 안 된다: 강제 클릭은 사용자 제스처가 아니라서 Chrome이 팝업을 막고,
    사이트는 로그인 오류로 처리한다."""
    deadline = time.time() + wait
    while True:
        for locator in (
            page.get_by_role("button", name=text, exact=True),
            page.get_by_role("link", name=text, exact=True),
            page.get_by_text(text, exact=True),
        ):
            try:
                for i in range(min(locator.count(), 5)):
                    item = locator.nth(i)
                    if not item.is_visible():
                        continue
                    try:
                        item.click(timeout=5000)
                    except Exception:
                        if not force:
                            continue
                        item.click(timeout=5000, force=True)
                    return True
            except Exception:
                continue
        if time.time() >= deadline:
            return False
        page.wait_for_timeout(400)


def _newest(context, known: set, fallback):
    """방금 열린 팝업(코레일의 카카오 창 등)이 있으면 그쪽을 본다."""
    fresh = [p for p in context.pages if p not in known and not p.is_closed()]
    for page in fresh:
        known.add(page)
    return fresh[-1] if fresh else fallback


def _open(context, service: Service, main, known: set):
    # 프록시를 거치는 느린 네트워크에서는 첫 페이지 로딩이 30초를 넘기기도 한다.
    # domcontentloaded만 기다리면 카카오 SDK 같은 외부 스크립트가 아직 안 뜬
    # 상태에서 단계를 눌러 로그인 오류가 난다. load까지 기다린다.
    main.goto(service.login_url, wait_until="load", timeout=60000)
    main.wait_for_timeout(1500)
    active = main
    pending = list(service.steps)
    for _round in range(3):
        remaining = []
        for text in pending:
            # 팝업을 여는 단계에는 강제 클릭을 쓰지 않는다 (위 _click 설명 참조).
            if _click(active, text, wait=12, force=False):
                active.wait_for_timeout(1500)
                active = _newest(context, known, active)
            else:
                remaining.append(text)
        if not remaining:
            break
        pending = remaining
        # 단계를 못 눌렀는데 새 페이지(팝업)가 늦게 뜨는 경우: 느린 네트워크에서는
        # 팝업이 10초 넘게 걸려 열리기도 해서 다음 단계를 놓친다. 최대 25초 기다렸다가
        # 새 페이지가 뜨면 남은 단계를 거기서 다시 시도한다.
        deadline = time.time() + 25
        while time.time() < deadline:
            new_active = _newest(context, known, active)
            if new_active is not active:
                active = new_active
                break
            main.wait_for_timeout(400)
        else:
            break
    return active


def _shot(page, full: bool = False) -> bytes:
    return page.screenshot(full_page=full, timeout=15000)


def login(context, service: Service, emit, timeout: float = 180, out: Path | None = None,
          force: bool = False, all_services=None) -> int:
    """QR을 띄우고 로그인될 때까지 기다린다. 0 성공, 2 시간 초과, 3 검증 못 함, 1 오류."""
    base = {"service": service.name, "label": service.label}
    out = out or subdir("qr")
    out.mkdir(parents=True, exist_ok=True)
    qr_png, screen_png = out / f"{service.name}-qr.png", out / f"{service.name}-screen.png"

    if not force and service.name != "custom" and check(context, service):
        mark(service, logged_in_at=read_json(meta_path(), {}).get(service.name, {}).get("logged_in_at") or now(),
             last_ok=now(), status="ok")
        emit("already_logged_in", **base)
        return 0

    initial = set(context.pages)
    known = set(initial)
    main = context.new_page()
    known.add(main)
    try:
        active = _open(context, service, main, known)
        deadline = time.time() + timeout
        last_payload, last_sig, last_screen_at = None, None, 0.0
        count, away, qr_seen_at, started = 0, 0, 0.0, time.time()

        while time.time() < deadline:
            if active.is_closed():
                active = main
            if main.is_closed():
                emit("error", message="로그인 창이 닫혔습니다.", **base)
                return 1
            active = _newest(context, known, active)

            url = active.url
            away = away + 1 if (url.startswith("http") and not service.on_login_page(url)) else 0
            if away >= 2:
                verified = True if service.name == "custom" else check(context, service)
                if verified or away >= 8:
                    mark(service, logged_in_at=now(), last_ok=now(), status="ok" if verified else "unknown")
                    save_state(context, all_services or [service])
                    emit("logged_in", verified=bool(verified), **base)
                    return 0 if verified else 3

            try:
                png = _shot(active)
                found = qr.find_qr(png)
                if not found and count == 0:  # 화면 아래쪽에 있을 수 있다
                    whole = _shot(active, full=True)
                    if qr.find_qr(whole):
                        png, found = whole, qr.find_qr(whole)
                text = active.inner_text("body", timeout=5000)
            except Exception:
                time.sleep(POLL)
                continue
            lines = qr.focus(text)
            sig = qr.signature(" ".join(lines))
            hints = {"numbers": qr.numbers(lines), "remaining": qr.remaining(lines)}

            if found and found[0] != last_payload:
                last_payload, count, qr_seen_at = found[0], count + 1, time.time()
                write_private(qr_png, qr.crop_qr(png, found[1]))
                write_private(screen_png, png)
                emit("qr", n=count, qr_png=str(qr_png), qr_link=qr.link(found[0]), screen_png=str(screen_png),
                     app=service.app, ascii=None if emit.as_json else qr.ascii_qr(found[0]), **hints, **base)
                last_sig, last_screen_at = sig, time.time()
            elif found:
                qr_seen_at = time.time()
            elif sig != last_sig and time.time() - last_screen_at > 4 and time.time() - started > 6:
                # QR이 사라지고 화면이 바뀜: 숫자 선택, 추가 확인, 오류 안내 등
                write_private(screen_png, png)
                emit("screen", screen_png=str(screen_png), text=" / ".join(lines)[:500], **hints, **base)
                last_sig, last_screen_at = sig, time.time()

            if not found and count and any(m in text for m in EXPIRED) and time.time() - qr_seen_at > 3:
                # 만료 안내가 보일 때만 새 QR을 만든다. 스캔 뒤 확인 중인 화면은 건드리지 않는다.
                # refresh 는 차례로 모두 누른다 (예: 안내 창 "확인" → "재시도").
                clicked = [_click(active, t, wait=0 if i == 0 else 1.5) for i, t in enumerate(service.refresh)]
                if not any(clicked):
                    active = _open(context, service, main, known)
                qr_seen_at = time.time()
            time.sleep(POLL)

        emit("timeout", **base)
        return 2
    except Exception as exc:
        emit("error", message=str(exc).splitlines()[0][:300], **base)
        return 1
    finally:
        for page in known - initial:  # 우리가 연 로그인 탭과 팝업만 닫는다
            try:
                if not page.is_closed():
                    keep_one_tab(context, page)
                    page.close()
            except Exception:
                pass


# ---------------------------------------------------------------- 쿠키 내보내기·가져오기·로그아웃

def export_cookies(context, service: Service, fmt: str) -> str:
    import json

    cookies = owned(context.cookies(), [service])
    if fmt == "header":
        return "; ".join(f"{c['name']}={c['value']}" for c in cookies)
    if fmt == "netscape":
        rows = ["# Netscape HTTP Cookie File"]
        for c in cookies:
            domain = c["domain"]
            expires = int(c["expires"]) if c.get("expires", -1) not in (-1, None) else 0
            rows.append("\t".join([
                domain, "TRUE" if domain.startswith(".") else "FALSE", c.get("path", "/"),
                "TRUE" if c.get("secure") else "FALSE", str(expires), c["name"], c["value"],
            ]))
        return "\n".join(rows) + "\n"
    return json.dumps({"cookies": cookies}, ensure_ascii=False, indent=2)


def import_cookies(context, data: dict, services) -> int:
    cookies = owned(data.get("cookies", []), services)
    todo = restorable(cookies, [])
    done = 0
    for cookie in todo:
        try:
            context.add_cookies([cookie])
            done += 1
        except Exception:
            pass
    return done


def logout(context, service: Service, all_services) -> None:
    """이 브라우저에서 해당 서비스 쿠키를 지운다. (서비스 쪽 다른 기기 로그인은 그대로다)"""
    for domain in {c["domain"] for c in owned(context.cookies(), [service])}:
        context.clear_cookies(domain=domain)
    meta = read_json(meta_path(), {})
    meta.pop(service.name, None)
    write_json(meta_path(), meta)
    save_state(context, all_services)
