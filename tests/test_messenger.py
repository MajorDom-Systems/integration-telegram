import asyncio
import logging

import pytest
from majordom_integration_sdk import Platform
from majordom_integration_sdk.runtime import PeripheralState, Runtime, StatusKind
from majordom_integration_sdk.service import ChatCommand, Message, MessageButton, MessageError, SentMessage
from majordom_integration_sdk.testing import build_test_platform

from majordom_telegram import TelegramMessenger, messenger, peripherals
from majordom_telegram.api import TelegramApi, TelegramUnreachable
from majordom_telegram.messenger import _fit
from majordom_telegram.testing import TOKEN

from .conftest import COURIERS, HOME, until

STRANGER = {"id": 99, "type": "private", "first_name": "Eve"}
OPEN = Message(text="Delivery", buttons=[MessageButton(id="abc", label="Open gates")])

# Out


async def test_sends_text_with_buttons(bot, telegram):
    sent = await bot.send(OPEN, "11")
    (call,) = telegram.sent("sendMessage")
    assert (call["chat_id"], call["text"]) == ("11", "Delivery")
    assert call["reply_markup"] == {"inline_keyboard": [[{"text": "Open gates", "callback_data": "abc"}]]}
    assert "disable_notification" not in call
    assert (sent.chat, sent.has_picture) == ("11", False)


async def test_sends_a_picture_and_edits_its_caption(bot, telegram):
    sent = await bot.send(OPEN.model_copy(update={"picture": b"\xff\xd8jpeg", "text": "x" * 2000}), "-22")
    (call,) = telegram.sent("sendPhoto")
    assert call["photo"] == b"\xff\xd8jpeg"
    assert len(call["caption"]) == 1024
    assert call["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "abc"
    await bot.update(sent, Message(text="Opened"))
    (edit,) = telegram.sent("editMessageCaption")
    assert (edit["caption"], edit["reply_markup"]) == ("Opened", {"inline_keyboard": []})


async def test_answers_a_message_quietly(bot, telegram):
    await bot.send(Message(text="Done", is_silent=True), "11", reply_to=SentMessage(chat="11", id="7"))
    (call,) = telegram.sent("sendMessage")
    assert call["disable_notification"] is True
    assert call["reply_parameters"] == {"message_id": 7, "allow_sending_without_reply": True}


async def test_waits_when_telegram_asks_to(bot, telegram):
    telegram.refuse("sendMessage", 429, "Too Many Requests", retry_after=0)
    await bot.send(OPEN, "11")
    assert len(telegram.sent("sendMessage")) == 2


@pytest.mark.parametrize(
    ("code", "description", "parameters", "message"),
    [
        (403, "Forbidden: bot was blocked by the user", {}, "blocked by the user"),
        (429, "Too Many Requests", {"retry_after": 600}, "Too Many Requests"),
        (400, "Bad Request: upgraded", {"migrate_to_chat_id": -1005}, "new chat ID, -1005"),
    ],
)
async def test_says_why_a_message_wasnt_delivered(bot, telegram, code, description, parameters, message):
    telegram.refuse("sendMessage", code, description, **parameters)
    with pytest.raises(MessageError, match=message):
        await bot.send(OPEN, "11")


async def test_an_unchanged_message_is_fine(bot, telegram):
    telegram.refuse("editMessageText", 400, "Bad Request: message is not modified: same content")
    await bot.update(SentMessage(chat="11", id="7"), Message(text="Same"))
    telegram.refuse("editMessageText", 400, "Bad Request: message to edit not found")
    with pytest.raises(MessageError, match="not found"):
        await bot.update(SentMessage(chat="11", id="7"), Message(text="Other"))


def test_long_text_is_cut_by_what_telegram_counts():
    assert _fit("short", 5) == "short"
    assert _fit("longer", 5) == "long…"
    assert _fit("😀😀😀", 6) == "😀😀😀"
    assert _fit("😀😀😀", 4) == "😀…"


# In


async def test_a_press_reaches_the_hub_once(bot, telegram, output):
    telegram.press(COURIERS, "abc", photo=[{}])
    await until(lambda: output.presses)
    await asyncio.sleep(0.05)
    (press,) = output.presses
    assert (press.button, press.by) == ("abc", "Ann Lee")
    assert press.message == SentMessage(chat="-22", id="7", has_picture=True)
    assert len(telegram.sent("answerCallbackQuery")) == 1


async def test_a_stranger_reaches_nothing(bot, telegram, output):
    telegram.press(STRANGER, "abc")
    telegram.write(STRANGER, "/menu")
    telegram.write(STRANGER, "hello")
    telegram.press(HOME, "last")
    await until(lambda: output.presses)
    assert [press.button for press in output.presses] == ["last"]
    assert output.commands == []
    assert telegram.sent("sendMessage") == []
    assert "isn't allowed" in telegram.sent("answerCallbackQuery")[0]["text"]


async def test_a_press_telegram_calls_too_old_does_nothing(bot, telegram, output):
    telegram.refuse("answerCallbackQuery", 400, "Bad Request: query is too old and response timeout expired")
    telegram.press(HOME, "old")
    telegram.press(HOME, "new")
    await until(lambda: output.presses)
    assert [press.button for press in output.presses] == ["new"]


async def test_what_was_pressed_before_it_listened_does_nothing(telegram, output, tmp_path):
    telegram.press(HOME, "old")
    telegram.write(HOME, "/menu")
    telegram.write(STRANGER, "/start")
    bot = TelegramMessenger(telegram.url)
    bot.settings = TelegramMessenger.Settings.model_validate(
        {"token": TOKEN, "chats": [{"id": "11", "can_control": True}]}
    )
    runtime = Runtime(tmp_path, [bot], platform=build_test_platform(), service_output=output)
    await runtime.start()
    try:
        await until(lambda: any(call["timeout"] for call in telegram.sent("getUpdates")))  # past the backlog
        telegram.press(HOME, "new")
        await until(lambda: output.presses)
    finally:
        await runtime.stop()
    assert [press.button for press in output.presses] == ["new"]
    assert output.commands == []
    assert [chat.id for chat in bot.settings.asking] == ["99"]


async def test_after_an_outage_old_presses_do_nothing(bot, telegram, output, monkeypatch):
    monkeypatch.setattr(messenger, "STALE_AFTER", 0.1)
    monkeypatch.setattr(messenger, "OUTAGE_TOLD_AFTER", 0.1)
    telegram.is_down = True
    await until(lambda: "telegram-unreachable" in output.errors)
    telegram.press(HOME, "old")
    telegram.is_down = False
    await until(lambda: not output.errors)
    telegram.press(HOME, "new")
    await until(lambda: output.presses)
    assert [press.button for press in output.presses] == ["new"]


async def test_commands(bot, telegram, output):
    telegram.write(HOME, "/menu")
    telegram.write(HOME, "/start")
    telegram.write(HOME, "/Menu@homebot now")
    telegram.write(HOME, "/menu@another_bot")
    telegram.write(HOME, "/")
    telegram.write(HOME, "just talking")
    telegram.write(COURIERS, "/start")
    telegram.write(COURIERS, "/last")
    await until(lambda: len(output.commands) == 4)
    menu = ChatCommand(name="menu", chat="11", by="Ann")
    assert output.commands == [menu, menu, menu, ChatCommand(name="last", chat="-22", by="Ann")]
    assert [call["text"] for call in telegram.sent("sendMessage")] == ["Messages from your home arrive here."]


async def test_an_update_it_cant_read_doesnt_stop_it(bot, telegram, output):
    telegram._add(callback_query={"id": "1"}, message={"text": "/menu"})
    telegram._add(message={"text": "/menu"})
    telegram.press(HOME, "abc")
    await until(lambda: output.presses)


# Setting it up


async def test_a_chat_that_asks_is_offered_in_the_settings(bot, telegram):
    telegram.write(STRANGER, "/start")
    telegram.add_bot({"id": -33, "title": "Club"})
    telegram.add_bot({"id": -44, "title": "Left"}, status="left")
    await until(lambda: len(bot.settings.asking) == 2)
    assert [(chat.id, chat.name) for chat in bot.settings.asking] == [("-33", "Club"), ("99", "Eve")]
    (reply,) = telegram.sent("sendMessage")
    assert "99" in reply["text"]


async def test_allowing_a_chat_needs_no_restart(bot, telegram, output):
    telegram.write(STRANGER, "/start")
    await until(lambda: bot.settings.asking)
    runtime = bot.output.runtime
    allowed = [chat.model_dump() for chat in bot.settings.chats] + [{"id": "99", "name": "Eve"}]
    await runtime.update_settings(bot, {"chats": allowed})
    assert bot.settings.asking == []
    assert len(telegram.sent("getMe")) == 1
    telegram.press(STRANGER, "abc")
    await until(lambda: output.presses)


async def test_the_menu_is_offered_where_it_is_allowed(bot, telegram):
    (offered,), (removed,) = telegram.sent("setMyCommands"), telegram.sent("deleteMyCommands")
    assert (offered["scope"]["chat_id"], offered["commands"][0]["command"]) == ("11", "menu")
    assert removed["scope"]["chat_id"] == "-22"


async def _run(tmp_path, output, bot, state, kind):
    runtime = Runtime(tmp_path, [bot], platform=build_test_platform(), service_output=output, retry_delays=(0.01,))
    await runtime.start()
    try:
        await until(lambda: (s := runtime.status(bot)).state == state and s.kind == kind)
        return runtime.status(bot)
    finally:
        await runtime.stop()


async def test_without_a_token_it_waits_and_asks_nobody(telegram, output, tmp_path):
    bot = TelegramMessenger(telegram.url)
    await _run(tmp_path, output, bot, PeripheralState.WAITING, StatusKind.STOPPED_ITSELF)
    assert (telegram.calls, output.errors) == ([], {})
    with pytest.raises(MessageError, match="isn't set up"):
        await bot.send(OPEN, "11")


@pytest.mark.parametrize("token", ["1:wrong", "not a token/../x"])
async def test_a_wrong_token_is_told(telegram, output, tmp_path, token):
    bot = TelegramMessenger(telegram.url)
    bot.settings = TelegramMessenger.Settings(token=token)
    status = await _run(tmp_path, output, bot, PeripheralState.FAILED, StatusKind.GAVE_UP)
    assert "bot token" in status.detail and token not in status.detail
    assert "telegram-token" in output.errors


async def test_another_program_on_the_same_bot_is_told(bot, telegram, output):
    telegram.refuse("getUpdates", 409, "Conflict: terminated by other getUpdates request")
    await until(lambda: "telegram-conflict" in output.errors)
    await until(lambda: not output.errors)


async def test_the_token_never_shows(telegram, caplog):
    caplog.set_level(logging.DEBUG)
    api = TelegramApi(TOKEN, telegram.url)
    dead = TelegramApi(TOKEN, "http://127.0.0.1:1")
    try:
        await api.call("getMe")
        with pytest.raises(TelegramUnreachable) as raised:
            await dead.call("getMe")
    finally:
        await api.close()
        await dead.close()
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert TOKEN not in str(raised.value)
    assert "good-Token" not in "".join(
        r.getMessage() for r in caplog.records if not r.name.startswith("aiohttp.access")
    )
    schema = TelegramMessenger.Settings.model_json_schema()["properties"]
    assert schema["token"]["writeOnly"] is True and schema["asking"]["readOnly"] is True


def test_exports_the_messenger(tmp_path):
    platform: Platform = build_test_platform(tmp_path)
    (exported,) = peripherals(platform)
    assert isinstance(exported, TelegramMessenger) and exported.key == "telegram"


async def test_a_chat_that_asked_is_allowed_by_adding_it_as_it_is(bot, telegram):
    asking = TelegramMessenger.Settings.model_json_schema()["properties"]["asking"]
    telegram.write(STRANGER, "/start")
    await until(lambda: bot.settings.asking)
    values = bot.settings.model_dump()
    await bot.output.runtime.update_settings(bot, {asking["addsTo"]: values["chats"] + values["asking"]})
    assert bot.settings.asking == []
    allowed = bot.settings.chats[-1]
    assert (allowed.id, allowed.name, allowed.can_control) == ("99", "Eve", False)
