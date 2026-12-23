"""The few calls of Telegram's Bot API (https://core.telegram.org/bots/api) a messenger needs."""

import json
import re
from typing import Any

import aiohttp

API = "https://api.telegram.org"
TIMEOUT = 15  # seconds a call may take, on top of its long poll
_TOKEN = re.compile(r"\d+:[\w-]+")


class TelegramUnreachable(Exception):
    """No answer from Telegram. Never carries the address asked: the bot's token is in it."""


class TelegramRefused(Exception):
    def __init__(self, code: int, description: str, retry_after: int | None = None, moved_to: str | None = None):
        self.code, self.description = code, description
        self.retry_after = retry_after  # seconds to wait: too many messages
        self.moved_to = moved_to  # the group became a supergroup, with this id
        super().__init__(f"{description} ({code})")

    @property
    def is_token_wrong(self) -> bool:
        return self.code in (401, 404)


class TelegramApi:
    def __init__(self, token: str, server: str = API):
        if not _TOKEN.fullmatch(token):
            raise TelegramRefused(401, "Not a bot token")
        self._url = f"{server}/bot{token}"
        self._session = aiohttp.ClientSession()

    async def close(self):
        await self._session.close()

    async def call(self, method: str, *, photo: bytes | None = None, poll: float = 0, **parameters: Any) -> Any:
        """The ``result`` of ``method``. Raises `TelegramRefused` or `TelegramUnreachable`, both without the token."""
        sent = {name: value for name, value in parameters.items() if value is not None}
        body: dict[str, Any] = {"json": sent}
        if photo is not None:
            form = aiohttp.FormData()
            for name, value in sent.items():
                form.add_field(name, value if isinstance(value, str) else json.dumps(value))
            form.add_field("photo", photo, filename="picture.jpg", content_type="image/jpeg")
            body = {"data": form}
        timeout = aiohttp.ClientTimeout(total=TIMEOUT + poll)
        try:
            async with self._session.post(f"{self._url}/{method}", timeout=timeout, **body) as response:
                answer = json.loads(await response.read())
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as error:
            raise TelegramUnreachable(type(error).__name__) from None  # its text and cause may name the address
        if answer.get("ok"):
            return answer["result"]
        extra = answer.get("parameters", {})
        moved_to = extra.get("migrate_to_chat_id")
        raise TelegramRefused(
            answer.get("error_code", response.status),
            answer.get("description", "Refused"),
            extra.get("retry_after"),
            str(moved_to) if moved_to is not None else None,
        )
