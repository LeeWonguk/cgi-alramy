#!/usr/bin/env python3
"""만료된 accessToken을 '로그인됨'으로 쓰지 않는다.

회귀(2026-11-13, 2026-12-17 실측): 화면에는 CGV 계정이 '연동됨'인데 자동 선점이
422 "정상적인 비회원 로그인 정보가 아닙니다.(필수값누락)"로 거절됐다. 원인은 셋이
겹친 것이었다:

  · accessToken 수명은 30분인데, 만료는 401로만 알아채게 돼 있었다
  · 좌석맵 조회는 로그인 없이도 200이라 401이 영영 나지 않았다
  · 선점은 401이 아니라 422 '비회원'으로 거절됐다 — 역시 복구 경로를 안 탔다

그래서 DB에 저장된 토큰이 이틀 전에 죽었는데도, 30분마다 브라우저를 다시 띄울
때마다 그 죽은 토큰을 되살려 '로그인됨'으로 썼다.

    python3 -m unittest tests.test_token_expiry -v
"""

from __future__ import annotations

import sys
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import booking  # noqa: E402
import cgv_login  # noqa: E402
import watch  # noqa: E402
from tests.test_hold_api import CTX, FakeSession as HoldSession  # noqa: E402
from tests.test_hold_api import TestBookingIdentity  # noqa: E402

token = TestBookingIdentity.token


def live_token(seconds: float = 1800) -> str:
    return token({"crerNo": "118012814", "exp": int(time.time() + seconds)})


class Jar:
    """Playwright BrowserContext의 쿠키 부분만."""

    def __init__(self) -> None:
        self.jar: dict[str, str] = {}

    def cookies(self):
        return [{"name": k, "value": v} for k, v in self.jar.items()]

    def clear_cookies(self, name=None):
        if name is None:
            self.jar.clear()
        else:
            self.jar.pop(name, None)

    def add_cookies(self, cookies):
        for c in cookies:
            self.jar[c["name"]] = c["value"]


class LoginSession:
    """브라우저 없는 CgvSession — 쿠키·소유자 판정은 진짜 것을 빌린다."""

    logged_in = watch.CgvSession.logged_in
    logged_in_as = watch.CgvSession.logged_in_as
    mark_logged_in = watch.CgvSession.mark_logged_in
    clear_session_cookies = watch.CgvSession.clear_session_cookies
    session_tokens = watch.CgvSession.session_tokens
    restore_tokens = watch.CgvSession.restore_tokens
    token_fresh = watch.CgvSession.token_fresh
    _page = watch.CgvSession._page
    logged_in_owner = watch.CgvSession.logged_in_owner

    def __init__(self, *, refresh_ok: bool = True) -> None:
        page = type("P", (), {})()
        page.context = Jar()
        self._space = watch._OwnerSpace(page.context, page)
        self.refresh_ok = refresh_ok
        self.refreshes = 0
        self.logins: list[str] = []

    def use(self, owner_id):
        pass

    def refresh_session(self) -> bool:
        self.refreshes += 1
        if not self.refresh_ok:
            return False
        self._page.context.jar["accessToken"] = live_token()
        return True

    def login_cgv(self, user_id, password, *, timeout_ms=20_000):
        # 만료 쿠키가 남아 있으면 진짜 로그인 페이지는 되돌아가 버린다.
        assert "accessToken" not in self._page.context.jar, \
            "만료된 쿠키를 얹은 채 로그인 페이지로 갔다"
        self.logins.append(user_id)
        self._page.context.jar.update({"accessToken": live_token(),
                                       "refresh_token": "ref"})
        return self.session_tokens()


class TestTokenSecondsLeft(unittest.TestCase):
    def test_reads_exp_from_inside_the_cookie(self):
        left = watch.token_seconds_left(live_token(600))
        self.assertAlmostEqual(left, 600, delta=5)

    def test_an_expired_token_is_negative(self):
        self.assertLess(watch.token_seconds_left(live_token(-3600)), 0)

    def test_unknown_is_none_not_expired(self):
        # 모르는 것과 만료된 것은 다르다 — 모를 때 refresh를 두드리지 않는다.
        self.assertIsNone(watch.token_seconds_left("junk"))
        self.assertIsNone(watch.token_seconds_left(token({"crerNo": "1"})))


class TestTokenFresh(unittest.TestCase):
    def session(self, value=None) -> LoginSession:
        s = LoginSession()
        if value is not None:
            s._page.context.jar["accessToken"] = value
        return s

    def test_a_live_token_is_fresh(self):
        self.assertTrue(self.session(live_token(1800)).token_fresh())

    def test_one_about_to_expire_is_not(self):
        # 사이클 도중에 죽을 토큰으로 선점을 보내지 않는다.
        self.assertFalse(self.session(live_token(30)).token_fresh())

    def test_an_expired_one_is_not(self):
        self.assertFalse(self.session(live_token(-60)).token_fresh())

    def test_no_cookie_is_not(self):
        self.assertFalse(self.session().token_fresh())

    def test_an_unreadable_one_counts_as_fresh(self):
        self.assertTrue(self.session("tok-alice").token_fresh())


class TestEnsureLoggedIn(unittest.TestCase):
    """저장된 세션을 되살릴 때 만료 여부를 본다."""

    def run_ensure(self, session, stored_access: str, *, logged=False):
        stored = {"accessToken": stored_access, "refresh_token": "ref"}
        saved: list[dict] = []
        patches = [
            unittest.mock.patch.object(cgv_login.store, "cgv_account",
                                       return_value={"cgv_user_id": "me",
                                                     "status": "linked"}),
            unittest.mock.patch.object(cgv_login.store, "cgv_tokens",
                                       return_value=stored),
            unittest.mock.patch.object(cgv_login.store, "set_cgv_tokens",
                                       side_effect=lambda o, t: saved.append(t)),
            unittest.mock.patch.object(cgv_login.store, "clear_cgv_tokens"),
            unittest.mock.patch.object(cgv_login.store, "cgv_password",
                                       return_value="pw"),
            unittest.mock.patch.object(cgv_login.store, "set_cgv_account_status"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        if logged:
            session.restore_tokens(stored)
            session.mark_logged_in(1)
        ok = cgv_login.ensure_logged_in(1, session)
        return ok, saved

    def test_a_live_stored_token_is_used_as_is(self):
        s = LoginSession()
        ok, saved = self.run_ensure(s, live_token())
        self.assertTrue(ok)
        self.assertEqual((s.refreshes, s.logins, saved), (0, [], []))

    def test_a_dead_stored_token_is_refreshed_and_saved(self):
        # 회귀의 본체: 예전에는 쿠키가 '있으니' 그대로 통과시켰다.
        s = LoginSession()
        ok, saved = self.run_ensure(s, live_token(-2 * 86400))
        self.assertTrue(ok)
        self.assertEqual(s.refreshes, 1)
        self.assertTrue(s.token_fresh())
        self.assertEqual(len(saved), 1, "갱신한 토큰을 DB에 남기지 않았다")

    def test_when_refresh_is_dead_too_it_logs_in_on_a_clean_jar(self):
        s = LoginSession(refresh_ok=False)
        ok, _ = self.run_ensure(s, live_token(-60))
        self.assertTrue(ok)
        self.assertEqual(s.logins, ["me"])
        self.assertTrue(s.token_fresh())

    def test_an_already_logged_in_owner_whose_token_died_is_refreshed(self):
        # 브라우저가 30분 넘게 살아 있는 동안 토큰만 죽는 경우.
        s = LoginSession()
        ok, saved = self.run_ensure(s, live_token(-10), logged=True)
        self.assertTrue(ok)
        self.assertEqual(s.refreshes, 1)
        self.assertEqual(len(saved), 1)

    def test_an_already_logged_in_owner_with_a_live_token_is_left_alone(self):
        s = LoginSession()
        ok, _ = self.run_ensure(s, live_token(), logged=True)
        self.assertTrue(ok)
        self.assertEqual(s.refreshes, 0)


class RefreshPage:
    """refresh_session이 쓰는 page — evaluate는 정해진 응답을 준다."""

    def __init__(self, reply, access="abc%2Fdef%3D"):
        self.context = Jar()
        self.context.jar["accessToken"] = access
        self.reply = reply
        self.sent = None

    def evaluate(self, script, arg):
        self.sent = arg
        return self.reply


class RefreshSession:
    refresh_session = watch.CgvSession.refresh_session
    _page = watch.CgvSession._page

    def __init__(self, page):
        self._space = watch._OwnerSpace(page.context, page)


class TestRefreshSession(unittest.TestCase):
    """새 토큰은 응답 본문에 온다 — 서버가 쿠키를 바꿔 주지 않는다."""

    def run_refresh(self, reply):
        page = RefreshPage(reply)
        ok = RefreshSession(page).refresh_session()
        return ok, page

    def test_the_token_in_the_body_is_written_to_the_cookie(self):
        ok, page = self.run_refresh({"status": 200, "body": {
            "statusCode": 0, "data": {"accessToken": "new/tok="}}})
        self.assertTrue(ok)
        # 로그인 때 받은 쿠키처럼 퍼센트 인코딩해 둔다.
        self.assertEqual(page.context.jar["accessToken"], "new%2Ftok%3D")

    def test_it_sends_the_decoded_cookie_like_cgv_does(self):
        _, page = self.run_refresh({"status": 401, "body": None})
        self.assertEqual(page.sent[1], {"accessToken": "abc/def="})

    def test_a_dead_refresh_token_is_a_failure(self):
        ok, page = self.run_refresh({"status": 401, "body": {
            "statusCode": -1001, "statusMessage": "Refresh 토큰이 유효하지 않습니다."}})
        self.assertFalse(ok)
        self.assertEqual(page.context.jar["accessToken"], "abc%2Fdef%3D")

    def test_200_without_a_token_is_a_failure(self):
        ok, _ = self.run_refresh({"status": 200, "body": {"statusCode": 0, "data": {}}})
        self.assertFalse(ok)

    def test_a_non_zero_status_code_is_a_failure(self):
        ok, _ = self.run_refresh({"status": 200, "body": {
            "statusCode": -1, "data": {"accessToken": "x"}}})
        self.assertFalse(ok)


NON_MEMBER = {"status": 422, "text": "", "body": {
    "statusMessage": "정상적인 비회원 로그인 정보가 아닙니다.<br />(필수값누락)"}}
SOLD = {"status": 422, "text": "", "body": {"statusMessage": "이미 선택된 좌석입니다."}}
HELD = {"status": 200, "text": "", "body": {"data": {
    "resultCode": "0", "movAtktNo": "A1", "seatTempPrmpLimitDt": "20260908090500"}}}


class SeqSession(HoldSession):
    """선점 응답을 차례로 내주는 세션."""

    def __init__(self, replies):
        super().__init__()
        self._replies = list(replies)

    def post_json(self, path, body):
        self.sent.append((path, body))
        return self._replies.pop(0)


class TestHoldApiNonMemberRejection(unittest.TestCase):
    def hold(self, replies, *, recovered=True, owner=7):
        session = SeqSession(replies)
        ctx = dict(CTX, owner_id=owner)
        with unittest.mock.patch.object(cgv_login, "recover_session",
                                        return_value=recovered) as rec:
            out = booking.hold_api(session, ctx)
        return out, session, rec

    def test_it_recovers_the_session_and_tries_once_more(self):
        out, session, rec = self.hold([NON_MEMBER, HELD])
        self.assertTrue(out["ok"])
        self.assertEqual(out["mov_atkt_no"], "A1")
        rec.assert_called_once()
        self.assertEqual(rec.call_args.args[0], 7)
        self.assertEqual(len(session.sent), 2)

    def test_it_tries_only_once_more(self):
        out, session, _ = self.hold([NON_MEMBER, NON_MEMBER])
        self.assertFalse(out["ok"])
        self.assertIn("비회원", out["error"])
        self.assertEqual(len(session.sent), 2)

    def test_a_failed_recovery_does_not_resend(self):
        out, session, _ = self.hold([NON_MEMBER], recovered=False)
        self.assertFalse(out["ok"])
        self.assertEqual(len(session.sent), 1)

    def test_a_sold_seat_is_not_an_auth_problem(self):
        out, session, rec = self.hold([SOLD])
        self.assertFalse(out["ok"])
        rec.assert_not_called()
        self.assertEqual(len(session.sent), 1)

    def test_without_an_owner_it_cannot_recover(self):
        out, session, rec = self.hold([NON_MEMBER], owner=None)
        rec.assert_not_called()
        self.assertEqual(len(session.sent), 1)


if __name__ == "__main__":
    unittest.main()
