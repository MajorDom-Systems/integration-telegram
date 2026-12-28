"""The automation action "send a Telegram message", as one of the Hub's own action handlers. So it works only inside the
Hub, which gets it through `TelegramService.action_handlers`."""

import asyncio
import logging
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import UUID

from majordom_hub.schemas.automation import ActionButton, SceneId
from majordom_hub.schemas.automation.meta_actions import _Executable
from majordom_hub.schemas.base import iter_items
from majordom_hub.services.automation.action_handlers import _ActionHandler
from majordom_hub.services.automation.errors import ItemError
from pydantic import ConfigDict, Field

if TYPE_CHECKING:
    from .service import TelegramService

logger = logging.getLogger(__name__)

SNAPSHOT_TIMEOUT = 3  # seconds, then the message goes without


class TelegramMessageAction(_Executable):
    model_config = ConfigDict(  # for the app's form
        title="Telegram message", json_schema_extra={"summary": "Telegram: {text}", "integration": "telegram"}
    )

    text: str = Field(title="Text", min_length=1, max_length=1000)
    chats: list[str] | None = Field(
        None,
        title="Chat IDs",
        description="From Telegram's settings.",
        json_schema_extra={"nullTitle": "Every allowed chat"},
    )
    buttons: list[ActionButton] = Field([], title="Buttons", description="One of them works, once.", max_length=3)
    buttons_expire_seconds: int = Field(3600, title="Buttons work for, in seconds", ge=60, le=86_400)
    camera_id: UUID | None = Field(
        None, title="Picture from", json_schema_extra={"picker": "camera", "nullTitle": "No picture"}
    )
    is_silent: bool = Field(False, title="Without a sound")


class TelegramMessageActionHandler(_ActionHandler):
    def __init__(self, telegram: "TelegramService", hub: Any):
        self._telegram, self._hub = telegram, hub

    def get_action_type(self) -> type[TelegramMessageAction]:
        return TelegramMessageAction

    async def execute(self, action: TelegramMessageAction):
        try:
            await self._telegram.send_message(
                action.text,
                chats=action.chats,
                buttons=[(button.label, partial(self._run, button.action)) for button in action.buttons],
                buttons_expire_seconds=action.buttons_expire_seconds,
                picture=await self._snapshot(action.camera_id) if action.camera_id else None,
                is_silent=action.is_silent,
            )
        except ConnectionError as error:  # not delivered, its text says why
            raise ItemError(str(error)) from error

    async def _run(self, action: _Executable) -> tuple[bool, str]:
        await self._hub.automation_service.execute_one(action)  # keeps an error on the action, or on a scene's step
        error = self._error(action)
        return not error, f"Failed: {error}" if error else "Done"

    def _error(self, action: _Executable) -> str | None:
        """The first one, also of a step inside a condition or a scene of the scene."""
        if action.last_error or not isinstance(action, SceneId):
            return action.last_error
        steps = iter_items(self._hub.automation_repository.get_scene(action.scene_id))
        return next((error for step in steps if (error := self._error(step))), None)

    async def _snapshot(self, camera_id: UUID) -> bytes | None:
        try:
            async with asyncio.timeout(SNAPSHOT_TIMEOUT):
                return (await self._hub.cameras.snapshot(camera_id)).data
        except Exception as error:  # the message matters more
            logger.warning(f"A message goes without the snapshot of {camera_id}: {error or type(error).__name__}")
            return None
