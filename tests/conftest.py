import asyncio
from collections.abc import Callable

import pytest
from majordom_integration_sdk.runtime import PeripheralState, Runtime
from majordom_integration_sdk.testing import build_test_platform

from majordom_telegram import TelegramService, service
from majordom_telegram.service import Chat
from majordom_telegram.testing import TOKEN, FakeTelegram

HOME, COURIERS = {"id": 11, "type": "private", "first_name": "Ann"}, {"id": -22, "type": "group", "title": "Couriers"}


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(service, "RETRY_DELAYS", (0.01,))


@pytest.fixture
async def telegram():
    telegram = FakeTelegram()
    await telegram.start()
    yield telegram
    await telegram.stop()


@pytest.fixture
async def run(telegram: FakeTelegram, tmp_path):
    """Runs a bot as the Hub does."""
    runtimes = []

    async def start(token: str = TOKEN) -> tuple[TelegramService, Runtime]:
        bot = TelegramService(telegram.url)
        chats = [Chat(id="11", name="Home"), Chat(id="-22", name="Couriers")]
        bot.settings = TelegramService.Settings(token=token, chats=chats)
        runtime = Runtime(tmp_path, [bot], platform=build_test_platform(), retry_delays=(0.01,))
        runtimes.append(runtime)
        await runtime.start()
        return bot, runtime

    yield start
    for runtime in runtimes:
        await runtime.stop()


@pytest.fixture
async def bot(telegram: FakeTelegram, run) -> TelegramService:
    """Set up with two chats, and listening."""
    bot, runtime = await run()
    await listens(telegram)
    assert runtime.status(bot).state == PeripheralState.RUNNING
    return bot


async def listens(telegram: FakeTelegram):
    """Past the backlog, to where presses count."""
    await until(lambda: any(call["timeout"] for call in telegram.sent("getUpdates")))


async def until(is_so: Callable[[], object], timeout: float = 5):
    async with asyncio.timeout(timeout):
        while not is_so():
            await asyncio.sleep(0.005)
