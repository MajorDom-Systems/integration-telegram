"""Calls to Telegram's Bot API (https://core.telegram.org/bots/api)."""

import json
from typing import Any
from urllib.parse import quote

import aiohttp

API = "https://api.telegram.org"
TIMEOUT = 15  # seconds a call may take, on top of its long poll


class TelegramUnreachable(Exception):
    """No answer from Telegram. Never carries the address asked: the bot's token is in it."""


class TelegramRefused(Exception):
    def __init__(self, code: int, description: str):
        self.description = description
        self.is_token_wrong = code in (401, 404)
        super().__init__(description)


class TelegramApi:
    def __init__(self, token: str, server: str = API):
        self._url = f"{server}/bot{quote(token, safe=':')}"
        self._session = aiohttp.ClientSession()

    async def close(self):
        await self._session.close()

    async def call(self, method: str, *, photo: bytes | None = None, poll: float = 0, **parameters: Any) -> Any:
        """The ``result`` of ``method``. Raises `TelegramRefused` or `TelegramUnreachable`, both without the token."""
        form = aiohttp.FormData()
        for name, value in parameters.items():
            if value is not None:
                form.add_field(name, value if isinstance(value, str) else json.dumps(value))
        if photo is not None:
            form.add_field("photo", photo, filename="picture.jpg", content_type="image/jpeg")
        timeout = aiohttp.ClientTimeout(total=TIMEOUT + poll)
        try:
            async with self._session.post(f"{self._url}/{method}", timeout=timeout, data=form) as response:
                answer = json.loads(await response.read())
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as error:
            raise TelegramUnreachable(type(error).__name__) from None  # its text and cause may name the address
        if not answer["ok"]:
            raise TelegramRefused(answer["error_code"], answer["description"])
        return answer["result"]
