#!/usr/bin/env python3
"""CGV 계정 로그인 오케스트레이션 (Phase 1).

로그인 자체는 CgvSession.login_cgv가 cgv.co.kr/mem/login 페이지를 몰아 처리한다
(비밀번호 암호화·바디 구성은 페이지 JS가, 숫자 캡차는 fillText 후킹이 담당).
이 모듈은 그 위에서 **저장된 세션을 최대한 재사용**하는 순서를 정한다:

    1. 저장된 세션 쿠키가 있으면 되살려(restore) 그대로 쓴다 — 캡차 없음.
    2. accessToken이 만료됐으면 refresh_token으로 갱신한다 — 캡차 없음.
    3. refresh까지 만료됐으면 저장된 아이디·비밀번호로 다시 로그인한다 — 캡차.

**세션은 소유자 하나에만 매인다.** 브라우저 컨텍스트는 하나뿐인데 수십 분을
상주하므로, 쿠키가 있다는 것만 보고 통과시키면 A의 로그인으로 B의 좌석을 보고
B의 자동 예매를 A 계정으로 걸어 버린다. 그래서 여기 있는 함수는 모두
`session.logged_in_owner`를 확인하고, 주인이 다르면 쿠키부터 비운다.

캡차가 필요한 3번은 브라우저를 실제로 몰아야 하므로, 이 함수들은 모두
browser_worker 스레드에서(세션을 소유한 스레드에서) 실행돼야 한다:

    worker.run(lambda s: cgv_login.ensure_logged_in(owner_id, s), label="cgv-login")
"""

from __future__ import annotations

import logging
from datetime import datetime

import store
from watch import CgvSession, LoginError

log = logging.getLogger("cgv-watch.cgv-login")


# 연속 실패 횟수별로 다음 캡차 로그인까지 기다리는 시간. 마지막 값이 상한이다.
# 비밀번호가 틀렸다면 몇 번을 다시 해도 같은 답이 오고, 시도마다 워커가 ~25초
# 묶이며 CGV에는 틀린 로그인이 쌓인다(계정 잠금 위험). 사용자가 계정을 다시
# 저장하면 횟수가 0으로 돌아가 바로 시도한다.
LOGIN_BACKOFF_SECONDS = (0, 5 * 60, 30 * 60, 2 * 60 * 60)


def login_backoff_left(account: dict | None) -> float:
    """다음 캡차 로그인까지 더 기다려야 하는 초. 0이면 지금 해도 된다."""
    if not account or account.get("status") != "error":
        return 0.0
    failures = int(account.get("login_failures") or 0)
    if failures <= 0:
        return 0.0
    wait = LOGIN_BACKOFF_SECONDS[min(failures, len(LOGIN_BACKOFF_SECONDS) - 1)]
    since = account.get("updated_at")
    if since is None:
        return 0.0
    elapsed = (datetime.now(since.tzinfo) - since).total_seconds()
    return max(0.0, wait - elapsed)


def _enter(session: CgvSession, owner_id: int) -> None:
    """그 소유자의 공간으로 들어간다. **호출자의 규율에 맡기지 않는다.**

    웹의 '계정 저장'처럼 use()를 건너뛰고 들어온 경로가 실제로 있었다 — 그러면
    마지막으로 쓰던 남의 공간에 이 사람으로 로그인해, 그 사람의 쿠키를 지우고
    공간의 주인 표시까지 바꿔 놓는다.
    """
    use = getattr(session, "use", None)
    if use is not None:
        use(owner_id)


def _detach(session: CgvSession, owner_id: int) -> None:
    """이 공간에 다른 계정의 쿠키가 얹혀 있으면 비운다.

    공간이 소유자마다 갈린 뒤로 여기 걸릴 일은 사실상 없다 — 호출자가
    session.use(owner_id)로 그 사람 공간을 고르고 들어오기 때문이다. 그래도
    남겨 둔다: 공간을 안 고르고 들어오는 경로가 생기면 **남의 계정으로 좌석을
    보고 남의 계정으로 선점하는** 사고가 되므로, 조용히 통과시키면 안 된다.
    """
    if session.logged_in_owner == owner_id:
        return                      # 같은 사람 — 만료됐어도 되살리면 그만이다
    if session.logged_in_owner is None and not session.logged_in():
        return                      # 아무도 안 붙은 깨끗한 공간
    log.warning("owner %s의 쿠키가 얹힌 공간에서 owner %s 로그인을 시작합니다 "
                "— use()를 건너뛴 경로가 있는지 확인하세요",
                session.logged_in_owner, owner_id)
    session.clear_session_cookies()
    session.logged_in_owner = None


def _token_fresh(session) -> bool:
    """accessToken이 아직 넉넉히 살아 있는지. 모르는 세션이면 살아 있다고 본다."""
    check = getattr(session, "token_fresh", None)
    return True if check is None else bool(check())


def ensure_logged_in(owner_id: int, session: CgvSession) -> bool:
    """세션이 이 소유자의 CGV 계정으로 로그인된 상태가 되도록 보장한다.

    저장된 세션→refresh→재로그인 순으로 시도하고, 성공하면 갱신된 세션 쿠키를
    저장한 뒤 True를 돌려준다. 저장된 계정이 없거나 끝내 실패하면 False.
    **이 소유자로** 이미 로그인돼 있으면 아무것도 하지 않고, 다른 소유자로
    로그인돼 있으면 그 쿠키를 비운 뒤 처음부터 진행한다.
    """
    _enter(session, owner_id)
    if session.logged_in_as(owner_id):
        if _token_fresh(session):
            return True
        # 이 사람 쿠키인데 accessToken이 곧(또는 이미) 만료된다. 좌석 조회는
        # 만료된 토큰으로도 200이라 401을 기다리면 영영 안 온다 — 선점이 422
        # "비회원"으로 거절되고 나서야 드러난다. 그 전에 여기서 갈아 둔다.
        log.info("owner %s: CGV accessToken이 만료(임박)돼 갱신합니다", owner_id)
        return recover_session(owner_id, session)
    _detach(session, owner_id)

    account = store.cgv_account(owner_id)
    if account is None:
        log.info("owner %s: 저장된 CGV 계정이 없습니다", owner_id)
        return False

    # 1) 저장된 세션 쿠키 되살리기
    tokens = store.cgv_tokens(owner_id)
    if tokens:
        session.restore_tokens(tokens)
        if session.logged_in() and _token_fresh(session):
            # 서버가 진짜로 받아 주는지는 요청을 써야 알지만, **만료 시각은 토큰
            # 안에 있다.** 예전에는 그것도 안 보고 통과시켜, 30분마다 브라우저를
            # 다시 띄울 때마다 DB의 죽은 토큰을 되살려 '로그인됨'으로 썼다.
            session.mark_logged_in(owner_id)
            return True
        # 만료된 토큰이면 아래 refresh로 넘어간다 — refresh_token은 아직 살아
        # 있을 수 있고, 그 호출이 이 (만료된) accessToken을 함께 보낸다.

    # 2) refresh로 accessToken 갱신 (refresh_token 쿠키가 살아 있으면 성공)
    if tokens and session.refresh_session():
        session.mark_logged_in(owner_id)
        store.set_cgv_tokens(owner_id, session.session_tokens())
        return True

    # 3) 저장된 아이디·비밀번호로 재로그인 (캡차)
    left = login_backoff_left(account)
    if left > 0:
        log.debug("owner %s: 최근 로그인이 실패해 %d초 뒤에 다시 시도합니다",
                  owner_id, left)
        return False
    password = store.cgv_password(owner_id)
    if password is None:
        store.set_cgv_account_status(owner_id, "error",
                                     error="저장된 비밀번호가 없습니다")
        return False
    # 1)에서 되살린 만료 쿠키가 얹혀 있을 수 있다. 남겨 두면 로그인 페이지가
    # '이미 로그인됨'으로 되돌아가 입력칸을 못 찾는다(login_now와 같은 이유).
    session.clear_session_cookies()
    try:
        fresh = session.login_cgv(account["cgv_user_id"], password)
    except LoginError as exc:
        log.warning("owner %s: CGV 재로그인 실패 — %s", owner_id, exc)
        store.clear_cgv_tokens(owner_id)
        store.set_cgv_account_status(owner_id, "error", error=str(exc))
        return False

    session.mark_logged_in(owner_id)
    store.set_cgv_tokens(owner_id, fresh)
    return True


def recover_session(owner_id: int, session: CgvSession) -> bool:
    """401을 만난 뒤 세션을 되살린다. 성공하면 True.

    `ensure_logged_in`은 accessToken **쿠키의 존재**만 보고 통과시킨다 — 실제로
    유효한지는 요청을 보내 봐야 알 수 있기 때문이다. 그래서 만료된 토큰을 되살린
    세션은 좌석 조회마다 401을 맞는데, 저장된 쿠키는 성공했을 때만 갱신되므로
    가만히 두면 그 사용자의 좌석 감시가 영구히 멎는다. 이 함수가 그 고리를 끊는다.

        1. refresh_token이 살아 있으면 accessToken만 갱신한다 — 캡차 없음.
        2. 아니면 브라우저·DB의 죽은 쿠키를 버리고 처음부터 로그인한다 — 캡차.

    브라우저 쿠키를 반드시 먼저 비운다. 만료된 accessToken이 남아 있으면
    `logged_in()`이 계속 True를 내서 다음 사이클도 같은 자리에서 막힌다.

    **얹혀 있는 쿠키의 주인부터 확인한다.** 다른 사람의 세션을 refresh해서
    그 토큰을 이 소유자의 행에 저장해 버리면, 두 계정이 DB에서 뒤엉켜 되돌리기
    어려워진다 — 그럴 땐 refresh를 건너뛰고 처음부터 로그인한다.
    """
    _enter(session, owner_id)
    if session.logged_in_owner not in (None, owner_id):
        log.info("owner %s: 다른 계정(owner %s)의 세션이라 refresh 없이 "
                 "다시 로그인합니다", owner_id, session.logged_in_owner)
        return login_now(owner_id, session)

    if session.refresh_session():
        session.mark_logged_in(owner_id)
        store.set_cgv_tokens(owner_id, session.session_tokens())
        log.info("owner %s: refresh로 CGV 세션을 되살렸습니다", owner_id)
        return True

    log.info("owner %s: refresh가 만료돼 다시 로그인합니다", owner_id)
    store.clear_cgv_tokens(owner_id)
    return login_now(owner_id, session)


def login_now(owner_id: int, session: CgvSession) -> bool:
    """저장된 세션을 무시하고 캡차부터 새로 로그인한다.

    사용자가 '지금 로그인'을 눌렀을 때처럼, 자격증명이 여전히 유효한지 즉시
    확인하고 싶을 때 쓴다. 성공하면 세션을 저장하고 True.

    먼저 얹혀 있는 로그인 쿠키를 비운다. 남의(또는 만료된) 세션이 살아 있으면
    로그인 페이지가 바로 되돌아가 입력칸을 찾지 못한다 — 두 번째 사용자가
    계정을 연동조차 못 하던 원인이다.
    """
    account = store.cgv_account(owner_id)
    password = store.cgv_password(owner_id)
    if account is None or password is None:
        return False
    left = login_backoff_left(account)
    if left > 0:
        log.debug("owner %s: 최근 로그인이 실패해 %d초 뒤에 다시 시도합니다",
                  owner_id, left)
        return False
    _enter(session, owner_id)
    session.clear_session_cookies()
    try:
        fresh = session.login_cgv(account["cgv_user_id"], password)
    except LoginError as exc:
        log.warning("owner %s: CGV 로그인 실패 — %s", owner_id, exc)
        store.set_cgv_account_status(owner_id, "error", error=str(exc))
        return False
    session.mark_logged_in(owner_id)
    store.set_cgv_tokens(owner_id, fresh)
    return True


def relogin_after_account_change(owner_id: int, session: CgvSession) -> bool:
    """CGV 계정을 새로 저장했을 때 — 그 소유자의 공간을 버리고 새로 로그인한다.

    공간을 그대로 두면 옛 계정의 쿠키와 '이 소유자로 로그인됨' 표시가 남아,
    ensure_logged_in이 그대로 통과시킨다. 아이디를 바꿨다면 30분 재활용 전까지
    **좌석 조회와 자동 선점이 옛 계정으로 나간다.**

    결제창이 떠 있는 공간은 버리지 않고 로그인도 미룬다 — 쿠키를 갈면 그 결제의
    승인이 CGV까지 가지 않을 수 있다. 결제 시한이 지나 재활용되면 새 계정으로 붙는다.
    """
    drop = getattr(session, "drop_space", None)
    has = getattr(session, "has_space", None)
    if drop is not None and not drop(owner_id) and has is not None \
            and has(owner_id):
        log.warning("owner %s: 결제창이 떠 있어 새 CGV 계정 로그인을 미룹니다",
                    owner_id)
        return False
    return login_now(owner_id, session)
