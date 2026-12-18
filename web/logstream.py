"""logs/watch.log를 WebSocket으로 실시간 내보낸다.

    ws://<host>:8788/ws/logs?lines=300

**왜 포트가 따로인가.** waitress는 WSGI 서버라 연결을 업그레이드할 수 없다 —
요청 스레드에 소켓이 넘어오지 않는다. 서버를 통째로 바꾸는 대신 같은 프로세스에
asyncio 스레드를 하나 두고 `websockets`로 따로 받는다. 앞단(nginx·vite)이
`/ws/`만 이쪽으로 넘긴다. 앞단 없이 8787에 바로 붙은 화면은 포트를 바꿔 붙는다
(`/api/logs`가 알려 준다). 그래도 닿지 않으면 화면이 `/api/logs` 폴링으로 내려간다.

**파일을 tail하는 이유.** 로깅 핸들러를 하나 더 다는 편이 빠르지만, 같은 파일에
`watch.py --once` 같은 다른 프로세스도 쓴다. `/api/logs`가 보여 주는 것과 똑같은
내용이어야 하므로 출처를 파일 하나로 둔다. 0.25초 간격이면 사람이 보기엔 즉시다.

메시지는 JSON 한 줄씩이다.
    {"type": "snapshot", "lines": [...]}   접속 직후 한 번 (최근 N줄)
    {"type": "lines",    "lines": [...]}   그 뒤로 새로 붙은 줄
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from collections import deque
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

log = logging.getLogger("cgv-watch.ws")

# websockets는 연결마다 INFO를 남긴다. 그게 watch.log에 쓰이면 화면을 열 때마다
# 자기 접속 기록이 스트림에 섞여 들어온다 — 경고부터만 받는다.
_proto_log = logging.getLogger("cgv-watch.ws.proto")
_proto_log.setLevel(logging.WARNING)

WS_PATH = "/ws/logs"
DEFAULT_PORT = 8788

BACKLOG = 2000                # 새 접속에 보낼 수 있는 최대 줄 수 (/api/logs와 같다)
DEFAULT_LINES = 300
SEED_BYTES = 256 * 1024       # 시작할 때 파일 끝에서 읽어 둘 만큼 (/api/logs와 같다)
READ_CHUNK = 1024 * 1024      # 한 번에 읽는 최대치 — 폭주해도 루프를 오래 잡지 않게
POLL_SECONDS = 0.25
CLIENT_QUEUE = 256            # 못 따라오는 클라이언트는 끊는다 (다시 붙으면 snapshot부터)

# 인증 콜백: Cookie 헤더를 받아 통과면 None, 아니면 (HTTP 상태, 사유).
Authorize = Callable[[str], "tuple[int, str] | None"]


class _Client:
    __slots__ = ("ws", "queue")

    def __init__(self, ws: ServerConnection):
        self.ws = ws
        self.queue: asyncio.Queue[list[str]] = asyncio.Queue(CLIENT_QUEUE)


class _Tail:
    """파일 끝을 따라간다. RotatingFileHandler의 이름 바꾸기·잘림을 견딘다.

    asyncio 스레드 하나에서만 부른다 — 잠금이 없다.
    """

    def __init__(self, path: Path):
        self.path = path
        self.fh = None
        self.partial = b""

    def seed(self) -> list[str]:
        """시작점: 파일 끝 SEED_BYTES에서 온전한 줄만 돌려주고 그 끝에 선다."""
        try:
            self.fh = self.path.open("rb")
        except FileNotFoundError:
            return []
        self.fh.seek(0, os.SEEK_END)
        size = self.fh.tell()
        start = max(0, size - SEED_BYTES)
        self.fh.seek(start)
        data = self.fh.read(size - start)
        lines = data.split(b"\n")
        if start > 0:
            lines = lines[1:]            # 중간에서 자른 첫 줄은 버린다
        self.partial = lines.pop() if lines else b""
        return [_decode(b) for b in lines]

    def read(self) -> list[str]:
        """지난번 이후 새로 붙은 온전한 줄들."""
        out: list[str] = []
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return out                   # 회전 중 잠깐 비는 순간 — 다음 틱에 본다

        if self.fh is None:
            self.fh = self.path.open("rb")   # 파일이 이제 생겼다 — 처음부터
            self.partial = b""
        elif os.fstat(self.fh.fileno()).st_ino != st.st_ino:
            # 회전됐다: 쥐고 있는 핸들은 watch.log.1이 됐다. 그 남은 꼬리부터
            # 마저 읽고 새 파일로 옮긴다 — 회전 직전 몇 줄을 잃지 않는다.
            out += self._drain()
            if self.partial:
                out.append(_decode(self.partial))
                self.partial = b""
            self.fh.close()
            self.fh = self.path.open("rb")
        elif st.st_size < self.fh.tell():
            self.fh.seek(0)              # 같은 파일이 잘렸다 (> watch.log 등)
            self.partial = b""

        out += self._drain()
        return out

    def _drain(self) -> list[str]:
        data = self.fh.read(READ_CHUNK)
        if not data:
            return []
        lines = (self.partial + data).split(b"\n")
        self.partial = lines.pop()
        return [_decode(b) for b in lines]

    def close(self) -> None:
        if self.fh is not None:
            self.fh.close()
            self.fh = None


def _decode(raw: bytes) -> str:
    # 바이트로 먼저 자르고 나서 디코드한다 — 한글이 읽기 경계에 걸려도 깨지지 않는다.
    return raw.rstrip(b"\r").decode("utf-8", errors="replace")


def _hostname(value: str | None) -> str:
    """'host:port'나 'scheme://host:port'에서 소문자 호스트만."""
    if not value:
        return ""
    if "//" not in value:
        value = "//" + value
    return (urlsplit(value).hostname or "").lower()


class LogStream:
    """별도 스레드에서 도는 로그 WebSocket 서버."""

    def __init__(self, log_path: Path, host: str, port: int, *,
                 authorize: Authorize, public_base_url: str):
        self.log_path = log_path
        self.host = host
        self.port = port
        self.authorize = authorize
        self.public_host = _hostname(public_base_url)

        self.recent: deque[str] = deque(maxlen=BACKLOG)
        self.clients: set[_Client] = set()
        self.file_exists = False

        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self.error: str | None = None

    # ── 생명주기 ──
    def start(self, timeout: float = 5.0) -> bool:
        """띄우고 포트를 잡을 때까지 기다린다. 실패해도 웹 서버는 계속 돈다."""
        if self._thread is not None:
            return self.error is None
        self._thread = threading.Thread(target=self._run, name="log-ws",
                                        daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self.error = "시작 시간 초과"
        if self.error:
            log.error("로그 스트림(WebSocket)을 띄우지 못했습니다 — %s:%d: %s. "
                      "로그 화면은 폴링으로 동작합니다.",
                      self.host, self.port, self.error)
            return False
        log.info("로그 스트림 ws://%s:%d%s", self.host, self.port, WS_PATH)
        return True

    @property
    def running(self) -> bool:
        return self._ready.is_set() and self.error is None

    def stop(self) -> None:
        loop, stop = self._loop, self._stop
        if loop is not None and stop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                pass                     # 그 사이 루프가 이미 닫혔다
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:  # noqa: BLE001 - 포트 충돌·권한 등 어느 것이든
            self.error = str(exc) or type(exc).__name__
            self._ready.set()

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        tail = _Tail(self.log_path)
        self.recent.extend(tail.seed())
        self.file_exists = tail.fh is not None
        async with serve(self._handle, self.host, self.port,
                         process_request=self._process_request,
                         max_size=4096,           # 클라이언트는 보낼 게 없다
                         logger=_proto_log) as server:
            # port=0(테스트)이면 실제로 잡힌 포트로 바꿔 둔다.
            self.port = server.sockets[0].getsockname()[1]
            self._ready.set()
            pump = asyncio.create_task(self._pump(tail))
            await self._stop.wait()
            pump.cancel()
        tail.close()

    # ── 파일 → 클라이언트 ──
    async def _pump(self, tail: _Tail) -> None:
        read_error: str | None = None
        while True:
            try:
                lines = tail.read()
                self.file_exists = tail.fh is not None
                read_error = None
            except OSError as exc:
                # 여기서 log를 쓰면 그 줄이 다시 이 파일로 들어온다 — 같은 오류는
                # 한 번만 남긴다.
                if read_error != str(exc):
                    read_error = str(exc)
                    log.warning("로그 파일을 읽지 못했습니다: %s", exc)
                tail.close()
                lines = []
            if lines:
                self.recent.extend(lines)
                self._broadcast(lines)
            await asyncio.sleep(POLL_SECONDS)

    def _broadcast(self, lines: list[str]) -> None:
        for client in list(self.clients):
            try:
                client.queue.put_nowait(lines)
            except asyncio.QueueFull:
                # 쌓아 두면 메모리만 는다. 끊으면 화면이 다시 붙어 snapshot부터 받는다.
                self.clients.discard(client)
                asyncio.ensure_future(client.ws.close(1013, "too slow"))

    # ── 핸드셰이크 ──
    async def _process_request(self, connection: ServerConnection,
                               request: Request) -> Response | None:
        if urlsplit(request.path).path != WS_PATH:
            return connection.respond(HTTPStatus.NOT_FOUND, "없는 경로입니다\n")

        # 남의 사이트가 소유자의 쿠키를 빌려 여는 것(CSWSH)을 막는다. WebSocket은
        # CORS를 따르지 않으므로 Origin을 직접 본다. 브라우저는 반드시 보낸다.
        origin = _hostname(request.headers.get("Origin"))
        allowed = {_hostname(request.headers.get("Host")), self.public_host} - {""}
        if not origin or origin not in allowed:
            return connection.respond(HTTPStatus.FORBIDDEN, "허용되지 않은 출처입니다\n")

        cookie = "; ".join(request.headers.get_all("Cookie"))
        # 세션 확인은 DB를 부른다 — 이벤트 루프를 막지 않게 스레드로 넘긴다.
        denied = await asyncio.to_thread(self.authorize, cookie)
        if denied is not None:
            status, message = denied
            return connection.respond(status, message + "\n")
        return None

    async def _handle(self, ws: ServerConnection) -> None:
        query = parse_qs(urlsplit(ws.request.path).query)
        try:
            want = max(1, min(int(query.get("lines", [DEFAULT_LINES])[0]), BACKLOG))
        except ValueError:
            want = DEFAULT_LINES

        client = _Client(ws)
        # snapshot을 뜨는 것과 구독 등록 사이에 await가 없다 — 그 틈에 들어온
        # 줄이 빠지거나 두 번 가는 일이 없다.
        snapshot = list(self.recent)[-want:]
        self.clients.add(client)
        try:
            message = {"type": "snapshot", "lines": snapshot}
            if not self.file_exists:
                message["note"] = "아직 로그 파일이 없습니다"
            await ws.send(json.dumps(message, ensure_ascii=False))

            closed = asyncio.ensure_future(ws.wait_closed())
            while True:
                getter = asyncio.ensure_future(client.queue.get())
                done, _ = await asyncio.wait({getter, closed},
                                             return_when=asyncio.FIRST_COMPLETED)
                if getter not in done:
                    getter.cancel()
                    break
                batch = getter.result()
                # 밀린 묶음은 한 번에 보낸다 — 줄이 몰릴 때 프레임 수를 줄인다.
                while not client.queue.empty():
                    batch = batch + client.queue.get_nowait()
                await ws.send(json.dumps({"type": "lines", "lines": batch},
                                         ensure_ascii=False))
        except ConnectionClosed:
            pass
        finally:
            self.clients.discard(client)
