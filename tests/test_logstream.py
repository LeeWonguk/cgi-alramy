#!/usr/bin/env python3
"""로그 WebSocket(web/logstream.py) — 파일 tail과 핸드셰이크 거절.

DB·CGV를 건드리지 않는다. 인증은 가짜 콜백으로 바꾸고(실제 세션 검증은
test_integration.TestLogStreamIsOwnerOnly), 임시 디렉터리의 로그 파일을 쓴다.

    python3 -m unittest tests.test_logstream -v
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from websockets.asyncio.client import connect  # noqa: E402
from websockets.exceptions import InvalidStatus  # noqa: E402

from web import logstream  # noqa: E402

GOOD = {"Cookie": "a=1; session=good"}
ORIGIN = "http://127.0.0.1:5173"   # Host(127.0.0.1)와 같은 호스트, 다른 포트(vite)


def fake_authorize(cookie: str):
    return None if "session=good" in cookie else (401, "로그인이 필요합니다")


class LogStreamCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "watch.log"
        self.path.write_text("".join(f"old {i}\n" for i in range(5)) + "한글 줄\n",
                             encoding="utf-8")
        self.stream = logstream.LogStream(
            self.path, "127.0.0.1", 0, authorize=fake_authorize,
            public_base_url="http://cgv.example.com")
        self.assertTrue(self.stream.start(), self.stream.error)
        self.addCleanup(self.stream.stop)

    def url(self, path: str = "/ws/logs?lines=3") -> str:
        return f"ws://127.0.0.1:{self.stream.port}{path}"

    def append(self, data: str) -> None:
        with self.path.open("ab") as f:
            f.write(data.encode("utf-8"))

    def run_async(self, coro):
        return asyncio.run(asyncio.wait_for(coro, 10))

    async def recv_lines(self, ws, count: int) -> list[str]:
        lines: list[str] = []
        while len(lines) < count:
            msg = json.loads(await asyncio.wait_for(ws.recv(), 3))
            self.assertEqual(msg["type"], "lines")
            lines += msg["lines"]
        return lines


class TestTail(LogStreamCase):
    def test_snapshot_then_new_lines(self):
        async def go():
            async with connect(self.url(), additional_headers=GOOD,
                               origin=ORIGIN) as ws:
                snap = json.loads(await ws.recv())
                self.assertEqual(snap, {"type": "snapshot",
                                        "lines": ["old 3", "old 4", "한글 줄"]})
                self.append("new 1\nnew 2\n")
                self.assertEqual(await self.recv_lines(ws, 2), ["new 1", "new 2"])
        self.run_async(go())

    def test_half_written_line_waits_for_newline(self):
        async def go():
            async with connect(self.url(), additional_headers=GOOD,
                               origin=ORIGIN) as ws:
                await ws.recv()
                self.append("앞부분")
                await asyncio.sleep(logstream.POLL_SECONDS * 3)
                self.append("뒷부분\n")
                self.assertEqual(await self.recv_lines(ws, 1), ["앞부분뒷부분"])
        self.run_async(go())

    def test_rotation_keeps_the_old_tail(self):
        # RotatingFileHandler는 watch.log → watch.log.1로 이름을 바꾸고 새로 연다.
        # 바꾸기 직전에 쓰인 줄을 잃으면 안 된다.
        async def go():
            async with connect(self.url(), additional_headers=GOOD,
                               origin=ORIGIN) as ws:
                await ws.recv()
                self.append("before rotate\n")
                os.rename(self.path, self.dir / "watch.log.1")
                self.path.write_text("after rotate\n", encoding="utf-8")
                self.assertEqual(await self.recv_lines(ws, 2),
                                 ["before rotate", "after rotate"])
        self.run_async(go())

    def test_truncation_restarts_from_top(self):
        async def go():
            async with connect(self.url(), additional_headers=GOOD,
                               origin=ORIGIN) as ws:
                await ws.recv()
                self.path.write_text("", encoding="utf-8")
                await asyncio.sleep(logstream.POLL_SECONDS * 3)
                self.append("after truncate\n")
                self.assertEqual(await self.recv_lines(ws, 1), ["after truncate"])
        self.run_async(go())

    def test_disconnect_unsubscribes(self):
        async def go():
            async with connect(self.url(), additional_headers=GOOD,
                               origin=ORIGIN) as ws:
                await ws.recv()
                self.assertEqual(len(self.stream.clients), 1)
            for _ in range(20):
                if not self.stream.clients:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(len(self.stream.clients), 0)
        self.run_async(go())


class TestHandshake(LogStreamCase):
    def status_of(self, path="/ws/logs", headers=GOOD, origin=ORIGIN) -> int:
        async def go():
            try:
                async with connect(self.url(path), additional_headers=headers,
                                   origin=origin):
                    return 101
            except InvalidStatus as exc:
                return exc.response.status_code
        return self.run_async(go())

    def test_rejects_without_session(self):
        self.assertEqual(self.status_of(headers={"Cookie": "session=bad"}), 401)
        self.assertEqual(self.status_of(headers={}), 401)

    def test_rejects_foreign_origin(self):
        # 남의 사이트가 소유자 브라우저의 쿠키로 여는 경우(CSWSH)
        self.assertEqual(self.status_of(origin="http://evil.example"), 403)
        self.assertEqual(self.status_of(origin=None), 403)

    def test_accepts_public_base_url_origin(self):
        # 앞단이 Host를 바꿔 넘겨도 PUBLIC_BASE_URL의 출처는 통과한다.
        self.assertEqual(self.status_of(origin="https://cgv.example.com"), 101)

    def test_unknown_path_is_404(self):
        self.assertEqual(self.status_of(path="/ws/other"), 404)


class TestStartFailure(unittest.TestCase):
    def test_port_in_use_does_not_raise(self):
        path = Path(tempfile.mkdtemp()) / "watch.log"
        first = logstream.LogStream(path, "127.0.0.1", 0, authorize=fake_authorize,
                                    public_base_url="")
        self.assertTrue(first.start())
        self.addCleanup(first.stop)
        second = logstream.LogStream(path, "127.0.0.1", first.port,
                                     authorize=fake_authorize, public_base_url="")
        self.assertFalse(second.start())
        self.assertFalse(second.running)
        second.stop()                    # 실패한 것을 멈춰도 터지지 않는다


if __name__ == "__main__":
    unittest.main()
