import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
from majordom_integration_sdk.runtime import PeripheralState, StatusKind
from majordom_integration_sdk.testing import build_test_platform

from majordom_telegram import MessageError, TelegramService, peripherals, service
from majordom_telegram.api import TelegramApi, TelegramUnreachable
from majordom_telegram.service import _fit
from majordom_telegram.testing import TOKEN

from .conftest import COURIERS, HOME, listens, until

STRANGER = {"id": 99, "type": "private", "first_name": "Eve"}


@pytest.fixture
def opens() -> AsyncMock:
    return AsyncMock(return_value=(True, "Done"))


@pytest.fixture
def closes() -> AsyncMock:
    return AsyncMock(return_value=(True, "Done"))


def buttons(telegram, message: int = 0) -> dict[str, str]:
    """The ids by label of the buttons under a message sent."""
    sent = (telegram.sent("sendMessage") + telegram.sent("sendPhoto"))[message]
    rows = sent.get("reply_markup", {"inline_keyboard": []})["inline_keyboard"]
    return {button["text"]: button["callback_data"] for (button,) in rows}


def texts(telegram) -> list[str]:
    return [call["text"] for call in telegram.sent("sendMessage")]


# Sending


async def test_sends_to_every_allowed_chat_or_the_ones_named(bot, telegram):
    await bot.send_message("Hello")
    await bot.send_message("Hush", chats=["11"], is_silent=True)
    calls = telegram.sent("sendMessage")
    assert [(call["chat_id"], call["text"]) for call in calls] == [("11", "Hello"), ("-22", "Hello"), ("11", "Hush")]
    assert "disable_notification" not in calls[0] and "reply_markup" not in calls[0]
    assert calls[2]["disable_notification"] is True


async def test_waits_when_telegram_asks_to(bot, telegram):
    telegram.refuse("sendMessage", 429, "Too Many Requests", retry_after=0)
    await bot.send_message("Hello", chats=["11"])
    assert len(telegram.sent("sendMessage")) == 2


@pytest.mark.parametrize(
    ("code", "description", "parameters", "message"),
    [
        (403, "Forbidden: bot was blocked by the user", {}, "Home: Forbidden: bot was blocked"),
        (429, "Too Many Requests", {"retry_after": 600}, "Too Many Requests"),
        (400, "Bad Request: upgraded", {"migrate_to_chat_id": -1005}, "new chat ID, -1005"),
    ],
)
async def test_says_why_a_message_wasnt_delivered(bot, telegram, opens, code, description, parameters, message):
    telegram.refuse("sendMessage", code, description, **parameters)
    with pytest.raises(MessageError, match=message):
        await bot.send_message("Hello", chats=["11"], buttons=[("Open", opens)])
    assert bot._offers == {}


async def test_the_other_chats_have_it(bot, telegram):
    with pytest.raises(MessageError, match="9 is no longer in Telegram's settings"):
        await bot.send_message("Hello", chats=["11", "9"])
    assert len(telegram.sent("sendMessage")) == 1
    bot.settings.chats = []
    with pytest.raises(MessageError, match="has no chats"):
        await bot.send_message("Hello")


def test_long_text_is_cut_by_what_telegram_counts():
    assert _fit("short", 5) == "short"
    assert _fit("longer", 5) == "long…"
    assert _fit("😀😀😀", 6) == "😀😀😀"
    assert _fit("😀😀😀", 4) == "😀…"


# Buttons


async def test_a_press_runs_its_button_and_says_how_it_ended(bot, telegram, opens, closes):
    await bot.send_message("Delivery", buttons=[("Open gates", opens), ("Close gates", closes)])
    assert list(buttons(telegram)) == ["Open gates", "Close gates"]
    telegram.press(COURIERS, buttons(telegram)["Open gates"], message_id=7)
    await until(lambda: len(telegram.sent("sendMessage")) == 3)
    opens.assert_awaited_once_with()
    closes.assert_not_awaited()
    # every chat's copy loses its buttons and says who pressed what
    edits = telegram.sent("editMessageText")
    assert {edit["chat_id"] for edit in edits} == {"11", "-22"}
    assert {edit["text"] for edit in edits} == {"Delivery\n\nOpen gates: Ann Lee"}
    assert all(edit["reply_markup"] == {"inline_keyboard": []} for edit in edits)
    # the answer goes to the chat it was pressed in, without a sound
    answer = telegram.sent("sendMessage")[-1]
    assert (answer["chat_id"], answer["text"], answer["disable_notification"]) == ("-22", "Open gates: done", True)
    assert answer["reply_parameters"]["message_id"] == 7
    assert len(telegram.sent("answerCallbackQuery")) == 1


async def test_waits_for_a_button_that_takes_longer_than_telegram(bot, telegram):
    async def opens() -> tuple[bool, str]:
        await until(lambda: telegram.sent("editMessageText"))
        await asyncio.sleep(0.05)
        return True, "Done"

    await bot.send_message("Delivery", chats=["11"], buttons=[("Open gates", opens)])
    telegram.press(HOME, buttons(telegram)["Open gates"])
    await until(lambda: "Open gates: done" in texts(telegram))


async def test_a_failure_is_told_with_a_sound(bot, telegram, opens):
    opens.return_value = (False, "No answer, please check")
    await bot.send_message("Delivery", chats=["11"], buttons=[("Open gates", opens)])
    telegram.press(HOME, buttons(telegram)["Open gates"])
    await until(lambda: len(telegram.sent("sendMessage")) == 2)
    answer = telegram.sent("sendMessage")[-1]
    assert answer["text"] == "Open gates: no answer, please check"
    assert "disable_notification" not in answer


async def test_only_the_first_press_counts(bot, telegram, opens, closes):
    await bot.send_message("Delivery", buttons=[("Open", opens), ("Close", closes)])
    ids = buttons(telegram)
    telegram.press(HOME, ids["Open"])
    telegram.press(HOME, ids["Open"])
    telegram.press(COURIERS, ids["Close"])
    await until(lambda: texts(telegram).count(service.NO_LONGER_VALID) == 2)
    opens.assert_awaited_once()
    closes.assert_not_awaited()
    assert len(telegram.sent("editMessageReplyMarkup")) == 2


async def test_expired_buttons_go_and_run_nothing(bot, telegram, opens):
    await bot.send_message("Delivery", chats=["11"], buttons=[("Open", opens)], buttons_expire_seconds=0.02)
    await until(lambda: telegram.sent("editMessageText"))
    assert telegram.sent("editMessageText")[0]["text"] == "Delivery"
    telegram.press(HOME, buttons(telegram)["Open"])
    await until(lambda: service.NO_LONGER_VALID in texts(telegram))
    opens.assert_not_awaited()


async def test_a_picture_keeps_its_place_when_pressed(bot, telegram, opens):
    await bot.send_message("x" * 2000, chats=["11"], buttons=[("Open", opens)], picture=b"\xff\xd8jpeg")
    (sent,) = telegram.sent("sendPhoto")
    assert (sent["photo"], len(sent["caption"])) == (b"\xff\xd8jpeg", 1024)
    telegram.press(HOME, buttons(telegram)["Open"])
    await until(lambda: telegram.sent("editMessageCaption"))


async def test_a_slow_edit_doesnt_hold_the_button_up(bot, telegram, opens, monkeypatch):
    is_edited = asyncio.Event()
    monkeypatch.setattr(bot, "_close", lambda *_: is_edited.wait())
    await bot.send_message("Delivery", chats=["11"], buttons=[("Open", opens)])
    telegram.press(HOME, buttons(telegram)["Open"])
    await until(lambda: opens.await_count)
    is_edited.set()


async def test_a_stranger_reaches_nothing(bot, telegram, opens, closes):
    await bot.send_message("Delivery", chats=["11"], buttons=[("Open", opens)])
    await bot.send_message("Other", chats=["11"], buttons=[("Close", closes)])
    telegram.press(STRANGER, buttons(telegram)["Open"])
    telegram.press(HOME, buttons(telegram, 1)["Close"])
    await until(lambda: closes.await_count)
    opens.assert_not_awaited()
    assert "isn't allowed" in telegram.sent("answerCallbackQuery")[0]["text"]


async def test_a_press_telegram_calls_too_old_does_nothing(bot, telegram, opens, closes):
    await bot.send_message("Delivery", chats=["11"], buttons=[("Open", opens)])
    await bot.send_message("Other", chats=["11"], buttons=[("Close", closes)])
    telegram.refuse("answerCallbackQuery", 400, "Bad Request: query is too old and response timeout expired")
    telegram.press(HOME, buttons(telegram)["Open"])
    telegram.press(HOME, buttons(telegram, 1)["Close"])
    await until(lambda: closes.await_count)
    opens.assert_not_awaited()


async def test_after_an_outage_old_presses_do_nothing(bot, telegram, opens, closes, monkeypatch):
    await bot.send_message("Delivery", chats=["11"], buttons=[("Open", opens)])
    await bot.send_message("Other", chats=["11"], buttons=[("Close", closes)])
    ids = buttons(telegram) | buttons(telegram, 1)
    monkeypatch.setattr(service, "STALE_AFTER", 0.1)
    telegram.is_down = True
    await until(lambda: bot.settings.status == service.UNREACHABLE)
    telegram.press(HOME, ids["Open"])
    await asyncio.sleep(0.15)
    asked = len(telegram.sent("getUpdates"))
    telegram.is_down = False
    await until(lambda: any(call["timeout"] for call in telegram.sent("getUpdates")[asked:]))
    telegram.press(HOME, ids["Close"])
    await until(lambda: closes.await_count)
    opens.assert_not_awaited()
    assert bot.settings.status == "Connected as @HomeBot"


async def test_an_update_it_cant_read_doesnt_stop_it(bot, telegram, opens):
    await bot.send_message("Delivery", chats=["11"], buttons=[("Open", opens)])
    telegram._add(callback_query={"id": "1"}, message={"text": "/start"})
    telegram._add(message={"text": "/start"})
    telegram.press(HOME, buttons(telegram)["Open"])
    await until(lambda: opens.await_count)


async def test_a_button_that_breaks_is_logged(bot, telegram, opens, caplog):
    opens.side_effect = RuntimeError("a bug")
    await bot.send_message("Delivery", chats=["11"], buttons=[("Open", opens)])
    telegram.press(HOME, buttons(telegram)["Open"])
    await until(lambda: "Answering a chat failed" in caplog.text)


# Setting it up


async def test_start_is_answered(bot, telegram):
    for text in ("/start", "/Start@homebot now", "/start@another_bot", "/", "just talking"):
        telegram.write(HOME, text)
    telegram.write(STRANGER, "/start")
    await until(lambda: len(texts(telegram)) == 3)
    assert texts(telegram)[:2] == ["Messages from your home arrive here."] * 2
    assert "99" in texts(telegram)[2]


async def test_a_chat_that_asked_is_allowed_by_adding_it_as_it_is(bot, run, telegram, opens):
    telegram.write(STRANGER, "/start")
    telegram.add_bot({"id": -33, "title": "Club"})
    telegram.add_bot({"id": -44, "title": "Left"}, status="left")
    await until(lambda: len(bot.settings.asking) == 2)
    assert [(chat.id, chat.name) for chat in bot.settings.asking] == [("-33", "Club"), ("99", "Eve")]

    target = TelegramService.Settings.model_json_schema()["properties"]["asking"]["addsTo"]
    values = bot.settings.model_dump()
    await bot.output.runtime.update_settings(bot, {target: values["chats"] + values["asking"][1:]})
    assert [chat.id for chat in bot.settings.asking] == ["-33"]
    assert len(telegram.sent("getMe")) == 1  # without a restart
    await bot.send_message("Hello", chats=["99"], buttons=[("Open", opens)])
    telegram.press(STRANGER, list(buttons(telegram, -1).values())[0])
    await until(lambda: opens.await_count)


async def test_who_asked_before_it_listened_is_offered(telegram, run):
    telegram.press(HOME, "old")
    telegram.write(STRANGER, "/start")
    bot, _ = await run()
    await listens(telegram)
    assert [chat.id for chat in bot.settings.asking] == ["99"]
    assert telegram.sent("answerCallbackQuery") == texts(telegram) == []


async def test_without_a_token_it_waits_and_asks_nobody(telegram, run):
    bot, runtime = await run(token="")
    await until(lambda: runtime.status(bot).kind == StatusKind.STOPPED_ITSELF)
    assert telegram.calls == []
    with pytest.raises(MessageError, match="isn't set up"):
        await bot.send_message("Hello")


@pytest.mark.parametrize("token", ["1:wrong", "not a token/../x"])
async def test_a_wrong_token_is_told(run, token):
    bot, runtime = await run(token=token)
    await until(lambda: runtime.status(bot).state == PeripheralState.FAILED)
    assert runtime.status(bot).detail == bot.settings.status == service.WRONG_TOKEN


async def test_another_program_on_the_same_bot_is_told(bot, telegram):
    for _ in range(20):
        telegram.refuse("getUpdates", 409, "Conflict: terminated by other getUpdates request")
    await until(lambda: bot.settings.status == service.CONFLICT)
    await until(lambda: bot.settings.status.startswith("Connected"))


async def test_the_token_never_shows(telegram, caplog):
    caplog.set_level(logging.DEBUG)
    api, dead = TelegramApi(TOKEN, telegram.url), TelegramApi(TOKEN, "http://127.0.0.1:1")
    try:
        await api.call("getMe")
        with pytest.raises(TelegramUnreachable) as raised:
            await dead.call("getMe")
    finally:
        await api.close()
        await dead.close()
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert TOKEN not in str(raised.value)
    logged = [record.getMessage() for record in caplog.records if record.name != "aiohttp.access"]  # the server's own
    assert "good-Token" not in "".join(logged)
    assert TelegramService.Settings.model_json_schema()["properties"]["token"]["writeOnly"] is True


def test_exports_the_service(tmp_path):
    (exported,) = peripherals(build_test_platform(tmp_path))
    assert isinstance(exported, TelegramService) and exported.key == "telegram"
