"""Telegram's Bot API as far as a messenger uses it, in process: updates wait until asked for, as on the real one."""

import asyncio
import contextlib
import json
from typing import Any

from aiohttp import web

TOKEN = "123456:good-Token_1"


class FakeTelegram:
    def __init__(self):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.refusals: dict[str, list[dict[str, Any]]] = {}  # method -> answers to give first, instead of its own
        self.is_down = False
        self.pending: list[dict[str, Any]] = []
        self._ids = 100
        self._news = asyncio.Event()
        self._runner: web.AppRunner | None = None
        self.url = ""

    async def start(self):
        app = web.Application()
        app.router.add_post("/bot{token}/{method}", self._answer)
        self._runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{self._runner.addresses[0][1]}"

    async def stop(self):
        assert self._runner
        await self._runner.cleanup()

    def sent(self, method: str) -> list[dict[str, Any]]:
        return [parameters for name, parameters in self.calls if name == method]

    def refuse(self, method: str, code: int, description: str, **parameters: Any):
        answer = {"ok": False, "error_code": code, "description": description, "parameters": parameters}
        self.refusals.setdefault(method, []).append(answer)

    # What people do

    def write(self, chat: dict[str, Any], text: str, **who: Any):
        self._add(message={"message_id": self._id(), "chat": chat, "from": who or {"first_name": "Ann"}, "text": text})

    def press(self, chat: dict[str, Any], button: str, message_id: int = 7, **message: Any):
        message = {"message_id": message_id, "chat": chat} | message
        who = {"first_name": "Ann", "last_name": "Lee"}
        self._add(callback_query={"id": str(self._id()), "from": who, "message": message, "data": button})

    def add_bot(self, chat: dict[str, Any], status: str = "member"):
        self._add(my_chat_member={"chat": chat, "from": {"first_name": "Ann"}, "new_chat_member": {"status": status}})

    # Internals

    def _id(self) -> int:
        self._ids += 1
        return self._ids

    def _add(self, **update: Any):
        self.pending.append({"update_id": self._id()} | update)
        self._news.set()

    async def _answer(self, request: web.Request) -> web.Response:
        if self.is_down:
            assert request.transport
            request.transport.close()
            return web.Response()
        method = request.match_info["method"]
        parameters = {name: self._field(value) for name, value in (await request.post()).items()}
        self.calls.append((method, parameters))
        if request.match_info["token"] != TOKEN:
            return self._json({"ok": False, "error_code": 401, "description": "Unauthorized"})
        if refusals := self.refusals.get(method):
            return self._json(refusals.pop(0))
        return self._json({"ok": True, "result": await self._result(method, parameters)})

    def _field(self, value: Any) -> Any:
        if isinstance(value, web.FileField):
            return value.file.read()
        try:
            return json.loads(value)
        except ValueError:
            return value

    @staticmethod
    def _json(answer: dict[str, Any]) -> web.Response:
        return web.json_response(answer, status=answer.get("error_code", 200))

    async def _result(self, method: str, parameters: dict[str, Any]) -> Any:
        match method:
            case "getMe":
                return {"id": 1, "is_bot": True, "username": "HomeBot"}
            case "getUpdates":
                return await self._updates(parameters.get("offset"), parameters["timeout"])
            case "sendMessage" | "sendPhoto":
                photo = {"photo": [{}]} if method == "sendPhoto" else {}
                return {"message_id": self._id(), "chat": {"id": parameters["chat_id"]}} | photo
        return True

    async def _updates(self, offset: int | None, timeout: float) -> list[dict[str, Any]]:
        if offset == -1:  # only the last one, the others are forgotten
            self.pending = self.pending[-1:]
        elif offset is not None:  # everything before it is confirmed: gone
            self.pending = [update for update in self.pending if update["update_id"] >= offset]
        if not self.pending and timeout:
            self._news.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._news.wait(), min(timeout, 0.2))
        return list(self.pending)
