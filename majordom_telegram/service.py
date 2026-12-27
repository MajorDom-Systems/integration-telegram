import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from majordom_integration_sdk import Peripheral
from majordom_integration_sdk import SettingsExtraField as Extra
from pydantic import BaseModel, Field

from .api import API, TelegramApi, TelegramRefused, TelegramUnreachable

logger = logging.getLogger(__name__)

POLL = 50  # seconds Telegram holds a call open until there is news
STALE_AFTER = 30  # seconds without hearing from Telegram, then what waited there is too old to act on
RETRY_DELAYS = (1, 2, 5, 10, 30)  # seconds between attempts to reach it, the last one repeated
MAX_WAIT = 30  # seconds to wait when Telegram asks for it, longer ones fail the message
MAX_TEXT, MAX_CAPTION = 4096, 1024  # UTF-16 units
MAX_ASKING = 10
UPDATES = ["message", "callback_query", "my_chat_member"]

# What the settings show as its status, in plain language
CONNECTING = "Connecting"
UNREACHABLE = "Telegram can't be reached. The Hub keeps trying."
CONFLICT = "Another program uses this bot. Give MajorDom a bot of its own, made with @BotFather."
WRONG_TOKEN = "Telegram doesn't accept the bot token. Copy it from @BotFather again."

NO_LONGER_VALID = "This button is no longer valid."

# Runs what a button is for, to the end: whether it worked, and how it ended ("Done", "No answer, please check")
type RunButton = Callable[[], Awaitable[tuple[bool, str]]]


class MessageError(ConnectionError):
    """A message wasn't delivered; the text says why, for the user."""


class Chat(BaseModel):
    id: str = Field(title="Chat ID")
    name: str = Field("", title="Name")


@dataclass(frozen=True)
class _Sent:
    chat: str
    id: int
    has_picture: bool


@dataclass(eq=False)
class _Offer:
    """A message with buttons, in every chat it went to: the first press anywhere takes it."""

    text: str
    buttons: dict[str, tuple[str, RunButton]]  # label and what it runs, by the id sent with it, which nobody can guess
    sent: list[_Sent] = field(default_factory=list)
    expiry: asyncio.TimerHandle | None = None


class TelegramService(Peripheral["TelegramService.Settings"]):
    """One bot, the home's own: sends the Hub's messages, and runs what their buttons are for when somebody in an
    allowed chat presses one. It asks Telegram for news (long polling), so nothing has to reach the Hub.

    Offers live in memory: after a restart the buttons sent before are no longer valid."""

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
        self._listening: asyncio.Task[None] | None = None
        self._bot_name = ""
        self._offset: int | None = None
        self._offers: dict[str, _Offer] = {}  # by each of their buttons' ids
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def key(self) -> str:
        return "telegram"

    # Lifecycle

    async def start(self):
        self._offset = None
        if not (token := self.settings.token.strip()):
            self.settings.status = ""
            await self.output.peripheral_did_stop(self)  # not set up yet: until its settings change
            return
        try:
            self._api = TelegramApi(token, self._server)
        except TelegramRefused:
            await self._fail(WRONG_TOKEN)
            return
        self.settings.status = CONNECTING
        self._listening = asyncio.create_task(self._listen(self._api), name="telegram")

    async def stop(self):
        for offer in set(self._offers.values()):
            self._take(offer)
        running = [task for task in (self._listening, *self._tasks) if task]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        if self._api:
            await self._api.close()
        self._listening = self._api = None

    async def settings_did_change(self, before: Settings) -> bool:
        if before.token != self.settings.token:
            return False
        self.settings.asking = [chat for chat in self.settings.asking if not self._is_allowed(chat.id)]
        return True

    async def _fail(self, reason: str):
        self.settings.status = reason
        await self.output.peripheral_did_fail(self, reason)

    # Messages

    def action_handlers(self, hub: Any) -> list[Any]:
        """What it adds to the automations; ``hub`` is the Hub's `Coordinator`, which asks once as it starts."""
        from .action import TelegramMessageActionHandler  # needs the Hub

        return [TelegramMessageActionHandler(self, hub)]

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
        """To ``chats``, by their ids, or to every allowed one. ``buttons`` are labels and what each runs, of which one
        runs, once; the chat is told how it ended. ``picture`` is a JPEG. `MessageError` when it doesn't reach each of
        the chats; the others have it."""
        names = {chat.id.strip(): chat.name or chat.id for chat in self.settings.chats}
        targets = list(dict.fromkeys(names if chats is None else chats))
        if not targets:
            raise MessageError("Telegram has no chats in its settings")
        offer = _Offer(text, {secrets.token_urlsafe(16): button for button in buttons})
        self._offers |= dict.fromkeys(offer.buttons, offer)  # before it is sent: a press may be faster than the answer
        keyboard = [[{"text": label, "callback_data": id}] for id, (label, _) in offer.buttons.items()]

        async def send_to(chat: str) -> str | None:
            if chat not in names:
                return f"{chat} is no longer in Telegram's settings"
            try:
                offer.sent.append(await self._send(chat, text, picture=picture, is_silent=is_silent, keyboard=keyboard))
            except MessageError as error:
                return f"{names[chat]}: {error}"
            return None

        failures = [failure for failure in await asyncio.gather(*map(send_to, targets)) if failure]
        if not offer.sent:
            self._take(offer)
        elif any(id in self._offers for id in offer.buttons):  # not pressed meanwhile
            offer.expiry = asyncio.get_running_loop().call_later(buttons_expire_seconds, self._expire, offer)
        if failures:
            raise MessageError("Not delivered. " + "; ".join(failures))

    async def _send(
        self,
        chat: str,
        text: str,
        *,
        picture: bytes | None = None,
        is_silent: bool = False,
        keyboard: list[Any] | None = None,
        reply_to: int | None = None,
    ) -> _Sent:
        common = {
            "chat_id": chat,
            "reply_markup": {"inline_keyboard": keyboard} if keyboard else None,
            "disable_notification": is_silent or None,
            "reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True} if reply_to else None,
        }
        if picture is None:
            sent = await self._deliver("sendMessage", text=_fit(text, MAX_TEXT), **common)
        else:
            sent = await self._deliver("sendPhoto", photo=picture, caption=_fit(text, MAX_CAPTION), **common)
        return _Sent(chat, sent["message_id"], picture is not None)

    async def _close(self, offer: _Offer, text: str):
        """Every copy of the message without its buttons, saying ``text`` instead."""

        async def close(sent: _Sent):
            target = {"chat_id": sent.chat, "message_id": sent.id, "reply_markup": {"inline_keyboard": []}}
            if sent.has_picture:
                await self._deliver("editMessageCaption", caption=_fit(text, MAX_CAPTION), **target)
            else:
                await self._deliver("editMessageText", text=_fit(text, MAX_TEXT), **target)

        for error in await asyncio.gather(*map(close, offer.sent), return_exceptions=True):
            if isinstance(error, Exception):
                logger.warning(f"The buttons of a message couldn't be taken off: {error}")

    async def _deliver(self, method: str, **parameters: Any) -> Any:
        if self._api is None:
            raise MessageError("Telegram isn't set up")
        try:
            try:
                return await self._api.call(method, **parameters)
            except TelegramRefused as error:
                if error.retry_after is None or error.retry_after > MAX_WAIT:
                    raise
                await asyncio.sleep(error.retry_after)
                return await self._api.call(method, **parameters)
        except TelegramUnreachable:
            raise MessageError("Telegram can't be reached") from None
        except TelegramRefused as error:
            if error.moved_to:
                raise MessageError(f"it has a new chat ID, {error.moved_to}: change it in the settings") from None
            raise MessageError(error.description) from None

    # Buttons

    def _press(self, button: str, chat: str, message: int, by: str):
        if (offer := self._offers.get(button)) is None:
            self._spawn(self._refuse(chat, message))
            return
        self._take(offer)  # a second press, or another button of it, finds nothing
        self._spawn(self._run(offer, button, chat, message, by))

    async def _run(self, offer: _Offer, button: str, chat: str, message: int, by: str):
        label, run = offer.buttons[button]
        logger.info(f"{by} pressed {label!r}")
        running = asyncio.ensure_future(run())  # not held up by a slow Telegram
        try:
            await self._close(offer, f"{offer.text}\n\n{label}: {by}")
            has_worked, ending = await running
        finally:
            running.cancel()
        await self._send(chat, f"{label}: {ending[:1].lower()}{ending[1:]}", is_silent=has_worked, reply_to=message)

    async def _refuse(self, chat: str, message: int):
        """Expired, pressed before, or sent before a restart: its text isn't known any more."""
        await self._deliver(
            "editMessageReplyMarkup", chat_id=chat, message_id=message, reply_markup={"inline_keyboard": []}
        )
        await self._send(chat, NO_LONGER_VALID, is_silent=True, reply_to=message)

    def _take(self, offer: _Offer):
        for id in offer.buttons:
            self._offers.pop(id, None)
        if offer.expiry:
            offer.expiry.cancel()

    def _expire(self, offer: _Offer):
        self._take(offer)
        self._spawn(self._close(offer, offer.text))

    def _spawn(self, coroutine: Coroutine[Any, Any, None]):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._did_finish)

    def _did_finish(self, task: asyncio.Task[None]):
        self._tasks.discard(task)
        if task.cancelled() or not (error := task.exception()):
            return
        if isinstance(error, MessageError):
            logger.warning(f"A chat wasn't answered: {error}")
        else:
            logger.error("Answering a chat failed", exc_info=error)

    # Listening

    async def _listen(self, api: TelegramApi):
        """Until stopped, or until Telegram refuses the token."""
        heard_at: float | None = None  # when Telegram last answered; None: never since the start
        failures = 0
        while True:
            try:
                if heard_at is None:
                    self._bot_name = (await api.call("getMe")).get("username", "")
                    await api.call("deleteWebhook")  # polling doesn't work with one
                if heard_at is None or monotonic() - heard_at > STALE_AFTER:
                    await self._skip_backlog(api)
                    heard_at = monotonic()
                self.settings.status = f"Connected as @{self._bot_name}"
                updates = await api.call(
                    "getUpdates", poll=POLL, timeout=POLL, offset=self._offset, allowed_updates=UPDATES
                )
            except TelegramUnreachable as error:
                logger.debug(f"Telegram can't be reached: {error}")
                self.settings.status = UNREACHABLE
            except TelegramRefused as error:
                logger.warning(f"Telegram refused to tell the news: {error}")
                if error.is_token_wrong:
                    await self._fail(WRONG_TOKEN)
                    return
                self.settings.status = CONFLICT if error.code == 409 else f"Telegram: {error.description}"
            else:
                heard_at = monotonic()
                failures = 0
                for update in updates:
                    self._offset = update["update_id"] + 1  # before it is acted on: never twice
                    await self._handle(api, update)
                continue
            await asyncio.sleep(RETRY_DELAYS[min(failures, len(RETRY_DELAYS) - 1)])
            failures += 1

    async def _skip_backlog(self, api: TelegramApi):
        """What was sent while nobody listened isn't acted on: a gate must not open minutes after the press. Only who
        asked to be allowed is noted."""
        while updates := await api.call("getUpdates", timeout=0, offset=self._offset, allowed_updates=UPDATES):
            self._offset = updates[-1]["update_id"] + 1
            for update in updates:
                self._note_asking(update)

    async def _handle(self, api: TelegramApi, update: dict[str, Any]):
        try:
            if query := update.get("callback_query"):
                await self._handle_press(api, query)
            else:
                self._note_asking(update)
                if message := update.get("message"):
                    await self._handle_message(message)
        except Exception:
            logger.exception("An update from Telegram couldn't be handled")

    async def _handle_press(self, api: TelegramApi, query: dict[str, Any]):
        message, button = query.get("message"), query.get("data")
        is_allowed = bool(message and button) and self._is_allowed(message["chat"]["id"])
        try:
            # ends the button's spinner; Telegram refuses it for a press that waited too long
            notice = None if is_allowed else "This chat isn't allowed to control the home."
            await api.call("answerCallbackQuery", callback_query_id=query["id"], text=notice)
        except TelegramRefused as error:
            logger.info(f"A press is ignored: {error}")
            return
        except TelegramUnreachable:
            pass  # the press itself was heard just now
        if is_allowed:
            self._press(button, str(message["chat"]["id"]), message["message_id"], _name(query["from"]))

    async def _handle_message(self, message: dict[str, Any]):
        if not self._is_start(message):
            return
        chat = str(message["chat"]["id"])
        if self._is_allowed(chat):
            await self._send(chat, "Messages from your home arrive here.")
        else:
            await self._send(chat, f"This chat's ID is {chat}. Allow it in MajorDom, in Telegram's settings.")

    def _is_start(self, message: dict[str, Any]) -> bool:
        """/start, to this bot: in a group, ``/start@another_bot`` is another's."""
        words = message.get("text", "").lower().split()
        return bool(words) and words[0] in ("/start", f"/start@{self._bot_name.lower()}")

    def _is_allowed(self, chat: int | str) -> bool:
        return any(allowed.id.strip() == str(chat) for allowed in self.settings.chats)

    def _note_asking(self, update: dict[str, Any]):
        """Shows in the settings a chat that sent /start or that the bot was added to."""
        message, membership = update.get("message", {}), update.get("my_chat_member", {})
        is_added = membership.get("new_chat_member", {}).get("status") in ("member", "administrator")
        if not is_added and not self._is_start(message):
            return
        chat = (message or membership)["chat"]
        if self._is_allowed(chat["id"]):
            return
        asking = Chat(id=str(chat["id"]), name=_name(chat))
        others = [known for known in self.settings.asking if known.id != asking.id]
        self.settings.asking = [asking, *others][:MAX_ASKING]


def _name(who: dict[str, Any]) -> str:
    """Of a person or a chat."""
    full = " ".join(filter(None, (who.get("first_name"), who.get("last_name"))))
    return who.get("title") or full or who.get("username") or "Somebody"


def _fit(text: str, limit: int) -> str:
    """Telegram counts UTF-16 units: an emoji is two."""
    raw = text.encode("utf-16-le")
    return text if len(raw) <= limit * 2 else raw[: (limit - 1) * 2].decode("utf-16-le", errors="ignore") + "…"
