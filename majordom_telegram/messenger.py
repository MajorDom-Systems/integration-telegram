import asyncio
import logging
from collections.abc import Sequence
from time import monotonic
from typing import Any

from majordom_integration_sdk import IntegrationError, Messenger
from majordom_integration_sdk import SettingsExtraField as Extra
from majordom_integration_sdk.service import ButtonPress, Chat, ChatCommand, Message, MessageError, SentMessage
from pydantic import BaseModel, Field

from .api import API, TelegramApi, TelegramRefused, TelegramUnreachable

logger = logging.getLogger(__name__)

POLL = 50  # seconds Telegram holds a call open until there is news
STALE_AFTER = 30  # seconds without hearing from Telegram, then what waited there is too old to act on
RETRY_DELAYS = (1, 2, 5, 10, 30)  # seconds between attempts to reach it, the last one repeated
OUTAGE_TOLD_AFTER = 60  # seconds
MAX_WAIT = 30  # seconds to wait when Telegram asks for it, longer ones fail the message
MAX_TEXT, MAX_CAPTION = 4096, 1024  # UTF-16 units
MAX_ASKING = 10
UPDATES = ["message", "callback_query", "my_chat_member"]

UNREACHABLE = IntegrationError("telegram-unreachable", "Telegram can't be reached. The Hub keeps trying.")
CONFLICT = IntegrationError(
    "telegram-conflict", "Another program uses this bot. Give MajorDom a bot of its own, made with @BotFather."
)
WRONG_TOKEN = IntegrationError(
    "telegram-token", "Telegram doesn't accept the bot token. Copy it from @BotFather again.", is_still_running=False
)


class AskingChat(BaseModel):
    id: str = Field(title="Chat ID")
    name: str = Field("", title="Name")


class AllowedChat(AskingChat):
    can_control: bool = Field(
        False, title="Control menu", description="Everybody in this chat can control the whole home with /menu."
    )


class TelegramMessenger(Messenger["TelegramMessenger.Settings"]):
    """One bot, the home's own. It asks Telegram for news (long polling), so nothing has to reach the Hub."""

    name = "Telegram"

    class Settings(BaseModel):
        token: str = Field(
            "",
            title="Bot token",
            description="Make a bot with @BotFather in Telegram and paste its token here.",
            json_schema_extra={Extra.write_only: True},
        )
        chats: list[AllowedChat] = Field(
            [],
            title="Allowed chats",
            description="They get the home's messages, and everybody in them can press the buttons.",
        )
        asking: list[AskingChat] = Field(
            [],
            title="Chats that asked",
            description="Send /start to the bot from a chat to see it here, then add it above.",
            json_schema_extra={Extra.read_only: True, Extra.adds_to: "chats"},
        )

    def __init__(self, server: str = API):
        self._server = server
        self._api: TelegramApi | None = None
        self._listening: asyncio.Task[None] | None = None
        self._bot_name = ""
        self._offset: int | None = None
        self._errors: set[str] = set()  # told and not resolved yet

    @property
    def chats(self) -> Sequence[Chat]:
        return [Chat(id=chat.id.strip(), name=chat.name, can_control=chat.can_control) for chat in self.settings.chats]

    # Lifecycle

    async def start(self):
        self._offset, self._errors = None, set()
        if not (token := self.settings.token.strip()):
            await self.output.peripheral_did_stop(self)  # not set up yet: until its settings change
            return
        try:
            self._api = TelegramApi(token, self._server)
        except TelegramRefused:
            await self.output.service_did_encounter_error(self, WRONG_TOKEN)
            return
        self._listening = asyncio.create_task(self._listen(self._api), name="telegram")

    async def stop(self):
        if self._listening:
            self._listening.cancel()
            await asyncio.gather(self._listening, return_exceptions=True)
        if self._api:
            await self._api.close()
        self._listening = self._api = None

    async def settings_did_change(self, before: Settings) -> bool:
        if before.token != self.settings.token:
            return False
        allowed = {chat.id for chat in self.chats}
        self.settings.asking = [chat for chat in self.settings.asking if chat.id not in allowed]
        if self._api:
            await self._offer_commands(self._api)
        return True

    # Messenger

    async def send(self, message: Message, chat: str, *, reply_to: SentMessage | None = None) -> SentMessage:
        reply = {"message_id": int(reply_to.id), "allow_sending_without_reply": True} if reply_to else None
        common = {
            "chat_id": chat,
            "reply_markup": _keyboard(message) if message.buttons else None,
            "disable_notification": message.is_silent or None,
            "reply_parameters": reply,
        }
        if message.picture is None:
            sent = await self._deliver("sendMessage", text=_fit(message.text, MAX_TEXT), **common)
        else:
            caption = _fit(message.text, MAX_CAPTION)
            sent = await self._deliver("sendPhoto", photo=message.picture, caption=caption, **common)
        return SentMessage(chat=chat, id=str(sent["message_id"]), has_picture=message.picture is not None)

    async def update(self, sent: SentMessage, message: Message):
        target = {"chat_id": sent.chat, "message_id": int(sent.id), "reply_markup": _keyboard(message)}
        if sent.has_picture:
            await self._edit("editMessageCaption", caption=_fit(message.text, MAX_CAPTION), **target)
        else:
            await self._edit("editMessageText", text=_fit(message.text, MAX_TEXT), **target)

    async def remove_buttons(self, sent: SentMessage):
        await self._edit(
            "editMessageReplyMarkup",
            chat_id=sent.chat,
            message_id=int(sent.id),
            reply_markup={"inline_keyboard": []},
        )

    async def _edit(self, method: str, **parameters: Any):
        try:
            await self._deliver(method, **parameters)
        except MessageError as error:
            if "message is not modified" not in str(error):  # it says so already: a menu opened twice
                raise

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
                raise MessageError(
                    f"the group has a new chat ID, {error.moved_to}: change it in the settings"
                ) from None
            raise MessageError(error.description) from None

    # Listening

    async def _listen(self, api: TelegramApi):
        """Until stopped, or until Telegram refuses the token."""
        heard_at: float | None = None  # when Telegram last answered; None: never since the start
        lost_at = monotonic()
        failures = 0
        while True:
            try:
                if not self._bot_name or heard_at is None:
                    self._bot_name = (await api.call("getMe")).get("username", "")
                    await api.call("deleteWebhook")  # polling doesn't work with one
                    await self._offer_commands(api)
                if heard_at is None or monotonic() - heard_at > STALE_AFTER:
                    await self._skip_backlog(api)
                    heard_at = monotonic()
                updates = await api.call(
                    "getUpdates", poll=POLL, timeout=POLL, offset=self._offset, allowed_updates=UPDATES
                )
            except TelegramUnreachable as error:
                logger.debug(f"Telegram can't be reached: {error}")
                if monotonic() - lost_at > OUTAGE_TOLD_AFTER:
                    await self._tell(UNREACHABLE)
            except TelegramRefused as error:
                if error.is_token_wrong:
                    await self._tell(WRONG_TOKEN)
                    return
                logger.warning(f"Telegram refused to tell the news: {error}")
                if error.code == 409:
                    await self._tell(CONFLICT)
            else:
                heard_at = lost_at = monotonic()
                failures = 0
                await self._resolve_errors()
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
        logger.debug("Listening to Telegram")

    async def _handle(self, api: TelegramApi, update: dict[str, Any]):
        try:
            if query := update.get("callback_query"):
                await self._handle_press(api, query)
            elif message := update.get("message"):
                await self._handle_message(update, message)
            else:
                self._note_asking(update)
        except Exception:
            logger.exception("An update from Telegram couldn't be handled")

    async def _handle_press(self, api: TelegramApi, query: dict[str, Any]):
        message, button = query.get("message"), query.get("data")
        is_allowed = bool(message and button) and self._is_allowed(message["chat"])
        try:
            # ends the button's spinner; Telegram refuses it for a press that waited too long
            notice = None if is_allowed else "This chat isn't allowed to control the home."
            await api.call("answerCallbackQuery", callback_query_id=query["id"], text=notice)
        except TelegramRefused as error:
            logger.info(f"A press is ignored: {error}")
            return
        except TelegramUnreachable:
            pass  # the press itself was heard just now
        if not is_allowed:
            return
        sent = SentMessage(
            chat=str(message["chat"]["id"]), id=str(message["message_id"]), has_picture="photo" in message
        )
        press = ButtonPress(button=button, message=sent, by=_name(query["from"]))
        await self.output.messenger_did_press_button(self, press)

    async def _handle_message(self, update: dict[str, Any], message: dict[str, Any]):
        if (command := self._command(message.get("text", ""))) is None:
            return
        chat = str(message["chat"]["id"])
        if not self._is_allowed(message["chat"]):
            if command == "start":
                self._note_asking(update)
                text = f"This chat's ID is {chat}. Allow it in MajorDom, in Telegram's settings."
                await self.send(Message(text=text), chat)
            return
        allowed = next(known for known in self.chats if known.id == chat)
        if command == "start" and not allowed.can_control:
            await self.send(Message(text="Messages from your home arrive here."), chat)
            return
        name = "menu" if command == "start" else command
        by = _name(message.get("from", message["chat"]))
        await self.output.messenger_did_receive_command(self, ChatCommand(name=name, chat=chat, by=by))

    def _command(self, text: str) -> str | None:
        """The command ``text`` gives this bot: in a group, ``/menu@another_bot`` is another's."""
        if not text.startswith("/"):
            return None
        name, _, bot = text[1:].split(maxsplit=1)[0].partition("@") if text[1:].strip() else ("", "", "")
        return name.lower() if name and bot.lower() in ("", self._bot_name.lower()) else None

    def _is_allowed(self, chat: dict[str, Any]) -> bool:
        return any(allowed.id == str(chat["id"]) for allowed in self.chats)

    def _note_asking(self, update: dict[str, Any]):
        """Shows in the settings a chat that sent /start or that the bot was added to."""
        message, membership = update.get("message", {}), update.get("my_chat_member", {})
        is_added = membership.get("new_chat_member", {}).get("status") in ("member", "administrator")
        if self._command(message.get("text", "")) != "start" and not is_added:
            return
        chat = (message or membership)["chat"]
        if self._is_allowed(chat):
            return
        asking = AskingChat(id=str(chat["id"]), name=_name(chat))
        others = [known for known in self.settings.asking if known.id != asking.id]
        self.settings.asking = [asking, *others][:MAX_ASKING]

    async def _offer_commands(self, api: TelegramApi):
        """The chats with the control menu see /menu among the bot's commands. Best effort: it works typed too."""
        for chat in self.chats:
            scope = {"type": "chat", "chat_id": chat.id}
            commands = [{"command": "menu", "description": "Control the home"}] if chat.can_control else []
            try:
                await api.call(
                    "setMyCommands" if commands else "deleteMyCommands", commands=commands or None, scope=scope
                )
            except (TelegramRefused, TelegramUnreachable) as error:
                logger.info(f"The commands of a chat weren't set: {error}")

    # Errors

    async def _tell(self, error: IntegrationError):
        if error.id not in self._errors:
            self._errors.add(error.id)
            await self.output.service_did_encounter_error(self, error)

    async def _resolve_errors(self):
        while self._errors:
            await self.output.service_did_resolve_error(self, self._errors.pop())


def _keyboard(message: Message) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": button.label, "callback_data": button.id}] for button in message.buttons]}


def _name(who: dict[str, Any]) -> str:
    """Of a person or a chat."""
    full = " ".join(filter(None, (who.get("first_name"), who.get("last_name"))))
    return who.get("title") or full or who.get("username") or "Somebody"


def _fit(text: str, limit: int) -> str:
    """Telegram counts UTF-16 units: an emoji is two."""
    raw = text.encode("utf-16-le")
    return text if len(raw) <= limit * 2 else raw[: (limit - 1) * 2].decode("utf-16-le", errors="ignore") + "…"
