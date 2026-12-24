"""What Telegram adds to the Hub's automations: a message, with buttons and a camera's picture."""

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from functools import partial
from time import monotonic
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

MAX_BUTTONS = 3
MAX_MESSAGES, WINDOW = 10, 600  # of the same text, in seconds: a condition that flaps must not flood a chat
PICTURE_PATIENCE = 3  # seconds a message waits for its camera's picture, then goes without
PICTURE_TIMEOUT = 30  # seconds until the picture is given up on; one in time follows


class MessageAutomations:
    """``host`` is the Hub's `AutomationHost`, ``send_message`` the service's."""

    def __init__(self, host: Any, send_message: Callable[..., Awaitable[None]]):
        self._host, self._send_message = host, send_message
        self._sent: dict[str, deque[float]] = {}  # when, by text
        self._late: set[asyncio.Task[None]] = set()

        class TelegramMessageAction(host.Action):
            """A message from the home's Telegram bot. Everybody in the chat may press its buttons."""

            text: str = Field(title="Text", min_length=1, max_length=1000)
            chats: list[str] | None = Field(  # later ones too without
                None,
                title="Chat IDs",
                description="From Telegram's settings.",
                json_schema_extra={"nullTitle": "Every allowed chat"},
            )
            buttons: list[host.ActionButton] = Field(
                [], title="Buttons", description="One of them works, once.", max_length=MAX_BUTTONS
            )
            buttons_expire_seconds: int = Field(3600, title="Buttons work for, in seconds", ge=60, le=86_400)
            camera_id: UUID | None = Field(  # its device; the picture is taken as the message is sent
                None, title="Picture from", json_schema_extra={"picker": "camera", "nullTitle": "No picture"}
            )
            is_silent: bool = Field(False, title="Without a sound")

        self.action: type[BaseModel] = TelegramMessageAction
        host.add_action(
            TelegramMessageAction,
            self.send,
            title="Telegram message",
            icon="paperplane",
            summary="Telegram: {text}",
            is_security=False,  # it only tells; what a button opens is up to who presses it
        )

    async def send(self, action: Any):
        self._count(action.text)
        taking = asyncio.create_task(self._picture(action.camera_id)) if action.camera_id else None
        if taking:
            await asyncio.wait([taking], timeout=PICTURE_PATIENCE)
        try:
            await self._send_message(
                action.text,
                chats=action.chats,
                buttons=[(button.label, partial(self._host.run, button.action)) for button in action.buttons],
                buttons_expire_seconds=action.buttons_expire_seconds,
                picture=taking.result() if taking and taking.done() else None,
                is_silent=action.is_silent,
            )
        except ConnectionError as error:  # not delivered: its text says why
            raise self._host.Error(str(error)) from error
        finally:
            if taking and not taking.done():
                late = asyncio.create_task(self._send_late(taking, action.chats))
                self._late.add(late)
                late.add_done_callback(self._late.discard)

    def _count(self, text: str):
        now = monotonic()
        self._sent = {t: times for t, times in self._sent.items() if times[-1] > now - WINDOW}
        times = self._sent.setdefault(text, deque(maxlen=MAX_MESSAGES))
        if len(times) == MAX_MESSAGES and times[0] > now - WINDOW:
            raise self._host.Error(f"Not sent: more than {MAX_MESSAGES} messages in {WINDOW // 60} minutes")
        times.append(now)

    async def _picture(self, camera_id: UUID) -> bytes | None:
        """None without one: the message matters more, and goes alone."""
        try:
            async with asyncio.timeout(PICTURE_TIMEOUT):
                return await self._host.take_picture(camera_id)
        except Exception as error:  # the camera's own, or a bug in talking to it
            logger.warning(f"A message goes without the picture of {camera_id}: {error or type(error).__name__}")
            return None

    async def _send_late(self, taking: asyncio.Task[bytes | None], chats: list[str] | None):
        if picture := await taking:
            try:
                await self._send_message("", chats=chats, picture=picture, is_silent=True)
            except ConnectionError as error:
                logger.warning(f"A late picture wasn't delivered: {error}")
