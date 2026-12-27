import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from majordom_integration_sdk import Peripheral
from majordom_integration_sdk import SettingsExtraField as Extra
from pydantic import BaseModel, ConfigDict, Field

from .api import API, TelegramApi, TelegramRefused, TelegramUnreachable

logger = logging.getLogger(__name__)

POLL = 50  # seconds Telegram holds a call open until there is news
RETRY_DELAY = 5  # seconds until it is asked again after a failure
STALE_AFTER = 30  # seconds without hearing from Telegram, then a press that waited there is too old to act on
UPDATES = ["message", "callback_query", "my_chat_member"]

WRONG_TOKEN = "Telegram doesn't accept the bot token. Copy it from @BotFather again."

# Runs what a button is for, to the end: whether it worked, and how it ended ("Done", "No answer, please check")
type RunButton = Callable[[], Awaitable[tuple[bool, str]]]


class MessageError(ConnectionError):
    """A message wasn't delivered; the text says why, for the user."""


class Chat(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    id: str = Field(title="Chat ID")
    name: str = Field("", title="Name")


@dataclass(eq=False)
class _Message:
    """One with buttons, in every chat it went to."""

    text: str
    buttons: dict[str, tuple[str, RunButton]]  # label and what it runs, by the id sent with it, which nobody can guess
    expires_at: float  # monotonic
    copies: list[dict[str, Any]] = field(default_factory=list)  # as Telegram returned them


class TelegramService(Peripheral["TelegramService.Settings"]):
    """The home's own bot: sends messages, and runs a button when somebody in an allowed chat presses it. It asks
    Telegram for news (long polling), so nothing has to reach the Hub. Buttons sent before a restart no longer work."""

    name = "Telegram"

    class Settings(BaseModel):
        status: str = Field("", title="Status", json_schema_extra={Extra.read_only: True})
        token: str = Field(
            "",
            title="Bot token",
            description="Make a bot with @BotFather in Telegram and paste its token here.",
            json_schema_extra={Extra.write_only: True},
        )
        chats: list[Chat] = Field(
            [],
            title="Allowed chats",
            description="They get the home's messages, and everybody in them can press the buttons.",
        )
        asking: list[Chat] = Field(
            [],
            title="Chats that asked",
            description="Send /start to the bot from a chat to see it here, then add it above.",
            # addsTo: the app offers to add an entry to the list it names
            json_schema_extra={Extra.read_only: True, "addsTo": "chats"},
        )

    def __init__(self, server: str = API):
        self._server = server
        self._api: TelegramApi | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._messages: list[_Message] = []  # whose buttons still work
        self._bot_name = ""

    @property
    def key(self) -> str:
        return "telegram"

    def action_handlers(self, hub: Any) -> list[Any]:
        """What it adds to the automations; ``hub`` is the Hub's `Coordinator`, which asks once as it starts."""
        from .action import TelegramMessageActionHandler  # needs the Hub

        return [TelegramMessageActionHandler(self, hub)]

    # Lifecycle

    async def start(self):
        if not (token := self.settings.token.strip()):
            self.settings.status = ""
            await self.output.peripheral_did_stop(self)  # not set up yet: until its settings change
            return
        self.settings.status = "Connecting"
        self._api = TelegramApi(token, self._server)
        self._spawn(self._listen(self._api))

    async def stop(self):
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._api:
            await self._api.close()
        self._api = None
        self._messages.clear()

    async def settings_did_change(self, before: Settings) -> bool:
        self.settings.asking = [chat for chat in self.settings.asking if not self._is_allowed(chat.id)]
        return before.token == self.settings.token

    # Messages

    async def send_message(
        self,
        text: str,
        *,
        chats: Sequence[str] | None = None,
        buttons: Sequence[tuple[str, RunButton]] = (),
        buttons_expire_seconds: float = 3600,
        picture: bytes | None = None,
        is_silent: bool = False,
    ):
        """To the allowed chats, or those of them in ``chats``, by their ids. ``buttons`` are labels and what each runs:
        one of them runs, once, and the chat is told how it ended. ``picture`` is a JPEG. `MessageError` when it
        doesn't reach each of the chats; the others have it."""
        targets = [chat for chat in self.settings.chats if chats is None or chat.id in chats]
        if not targets:
            raise MessageError("None of the chats is allowed in Telegram's settings")
        now = monotonic()
        message = _Message(
            text, {secrets.token_urlsafe(16): button for button in buttons}, now + buttons_expire_seconds
        )
        self._messages = [known for known in self._messages if known.expires_at > now] + [message]
        keyboard = [[{"text": label, "callback_data": id}] for id, (label, _) in message.buttons.items()]
        failures = []
        for chat in targets:
            try:
                message.copies.append(await self._send(chat.id, text, is_silent, picture, keyboard))
            except MessageError as error:
                failures.append(f"{chat.name or chat.id}: {error}")
        if failures:
            raise MessageError("Not delivered. " + "; ".join(failures))

    async def _send(
        self,
        chat: str,
        text: str,
        is_silent: bool = False,
        picture: bytes | None = None,
        keyboard: list[Any] | None = None,
    ) -> dict[str, Any]:
        markup = {"inline_keyboard": keyboard} if keyboard else None
        common = {"chat_id": chat, "disable_notification": is_silent, "reply_markup": markup}
        if picture is None:
            return await self._call("sendMessage", text=text, **common)
        return await self._call("sendPhoto", photo=picture, caption=text, **common)

    async def _call(self, method: str, **parameters: Any) -> Any:
        if self._api is None:
            raise MessageError("Telegram isn't set up")
        try:
            return await self._api.call(method, **parameters)
        except TelegramUnreachable:
            raise MessageError("Telegram can't be reached") from None
        except TelegramRefused as error:
            raise MessageError(error.description) from None

    async def _run(self, message: _Message, button: str, chat: str, by: str):
        label, run = message.buttons[button]
        logger.info(f"{by} pressed {label!r}")
        has_worked, ending = await run()
        await self._send(chat, f"{label}: {ending}", is_silent=has_worked)
        for copy in message.copies:  # who pressed, and no more buttons
            method, name = ("editMessageCaption", "caption") if "photo" in copy else ("editMessageText", "text")
            await self._call(
                method,
                chat_id=copy["chat"]["id"],
                message_id=copy["message_id"],
                reply_markup={"inline_keyboard": []},
                **{name: f"{message.text}\n\n{label}: {by}"},
            )

    def _spawn(self, work: Awaitable[None]):
        async def logged():
            try:
                await work
            except MessageError as error:
                logger.warning(f"A chat wasn't answered: {error}")
            except Exception:
                logger.exception("Telegram failed")

        task = asyncio.create_task(logged())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # Listening

    async def _listen(self, api: TelegramApi):
        """Until stopped, or until Telegram refuses the token."""
        heard_at = None  # when Telegram last answered
        offset = None
        while True:
            try:
                if heard_at is None:
                    self._bot_name = (await api.call("getMe"))["username"]
                if heard_at is None or monotonic() - heard_at > STALE_AFTER:
                    # a gate must not open minutes after the press: what waited there is dropped
                    last = await api.call("getUpdates", offset=-1, timeout=0)
                    offset = last[-1]["update_id"] + 1 if last else offset
                    heard_at = monotonic()
                self.settings.status = f"Connected as @{self._bot_name}"
                updates = await api.call("getUpdates", poll=POLL, timeout=POLL, offset=offset, allowed_updates=UPDATES)
                heard_at = monotonic()
            except TelegramUnreachable:
                self.settings.status = "Telegram can't be reached. The Hub keeps trying."
            except TelegramRefused as error:
                logger.warning(f"Telegram refused to tell the news: {error.description}")
                if error.is_token_wrong:
                    self.settings.status = WRONG_TOKEN
                    await self.output.peripheral_did_fail(self, WRONG_TOKEN)
                    return
                self.settings.status = f"Telegram: {error.description}"
            else:
                for update in updates:
                    offset = update["update_id"] + 1  # before it is acted on: never twice
                    try:
                        await self._handle(update)
                    except MessageError as error:
                        logger.warning(f"A chat wasn't answered: {error}")
                    except Exception:
                        logger.exception("An update from Telegram couldn't be handled")
                continue
            await asyncio.sleep(RETRY_DELAY)

    async def _handle(self, update: dict[str, Any]):
        if query := update.get("callback_query"):
            await self._handle_press(query)
        elif added := update.get("my_chat_member"):
            if added["new_chat_member"]["status"] in ("member", "administrator"):
                self._note_asking(added["chat"])
        elif self._is_start(update["message"]):
            chat = update["message"]["chat"]
            self._note_asking(chat)
            asks = f"This chat's ID is {chat['id']}. Allow it in MajorDom, in Telegram's settings."
            is_allowed = self._is_allowed(chat["id"])
            await self._send(str(chat["id"]), "Messages from your home arrive here." if is_allowed else asks)

    async def _handle_press(self, query: dict[str, Any]):
        chat, button = query["message"]["chat"]["id"], query["data"]
        message = next((message for message in self._messages if button in message.buttons), None)
        notice = None
        if not self._is_allowed(chat):
            notice = "This chat isn't allowed to control the home."
        elif message is None or message.expires_at < monotonic():
            notice = "This button is no longer valid."
        # Telegram refuses the answer to a press that waited too long: then nothing runs
        await self._call("answerCallbackQuery", callback_query_id=query["id"], text=notice)
        if message and notice is None:
            self._messages.remove(message)  # one press, of one of its buttons
            self._spawn(self._run(message, button, str(chat), _name(query["from"])))

    def _is_start(self, message: dict[str, Any]) -> bool:
        """/start, to this bot: in a group, ``/start@another_bot`` is another's."""
        words = message.get("text", "").lower().split()
        return bool(words) and words[0] in ("/start", f"/start@{self._bot_name.lower()}")

    def _is_allowed(self, chat: int | str) -> bool:
        return any(allowed.id == str(chat) for allowed in self.settings.chats)

    def _note_asking(self, chat: dict[str, Any]):
        if not self._is_allowed(chat["id"]) and all(known.id != str(chat["id"]) for known in self.settings.asking):
            self.settings.asking = [Chat(id=str(chat["id"]), name=_name(chat)), *self.settings.asking][:10]


def _name(who: dict[str, Any]) -> str:
    """Of a person or a chat."""
    return who.get("title") or " ".join(filter(None, (who.get("first_name"), who.get("last_name"))))
