import asyncio
from collections.abc import Callable

import pytest
from majordom_integration_sdk.runtime import PeripheralState, Runtime
from majordom_integration_sdk.testing import RecordingServiceOutput, build_test_platform

from majordom_telegram import TelegramMessenger, messenger
from majordom_telegram.messenger import AllowedChat
from majordom_telegram.testing import TOKEN, FakeTelegram

HOME, COURIERS = {"id": 11, "type": "private", "first_name": "Ann"}, {"id": -22, "type": "group", "title": "Couriers"}


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(messenger, "RETRY_DELAYS", (0.01,))


@pytest.fixture
async def telegram():
    telegram = FakeTelegram()
    await telegram.start()
    yield telegram
    await telegram.stop()


@pytest.fixture
def output() -> RecordingServiceOutput:
    return RecordingServiceOutput()


@pytest.fixture
async def bot(telegram: FakeTelegram, output: RecordingServiceOutput, tmp_path):
    """Set up with two chats, run as under the Hub, and listening."""
    bot = TelegramMessenger(telegram.url)
    chats = [AllowedChat(id="11", name="Home", can_control=True), AllowedChat(id="-22", name="Couriers")]
    bot.settings = TelegramMessenger.Settings(token=TOKEN, chats=chats)
    runtime = Runtime(tmp_path, [bot], platform=build_test_platform(), service_output=output, retry_delays=(0.01,))
    await runtime.start()
    await until(lambda: any(call["timeout"] for call in telegram.sent("getUpdates")))
    assert runtime.status(bot).state == PeripheralState.RUNNING
    yield bot
    await runtime.stop()


async def until(is_so: Callable[[], object], timeout: float = 3):
    async with asyncio.timeout(timeout):
        while not is_so():
            await asyncio.sleep(0.005)
