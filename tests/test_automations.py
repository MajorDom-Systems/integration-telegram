import asyncio
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from majordom_telegram import MessageError, TelegramService, automations
from majordom_telegram.automations import MessageAutomations

from .conftest import until


class Host:
    """As much of the Hub's `AutomationHost` as Telegram uses. The Hub's own tests run it with the real one."""

    class Action(BaseModel):
        pass

    class ActionButton(BaseModel):
        label: str
        action: str

    class Error(Exception):
        pass

    def __init__(self):
        self.actions: dict[type[BaseModel], Any] = {}
        self.shown: dict[str, Any] = {}
        self.run = AsyncMock(return_value=(True, "Done"))
        self.take_picture = AsyncMock(return_value=b"jpeg")

    def add_action(self, action: type[BaseModel], execute: Any, **shown: Any):
        self.actions[action], self.shown = execute, shown


@pytest.fixture
def host() -> Host:
    return Host()


@pytest.fixture
def send(host) -> AsyncMock:
    """The service's ``send_message``."""
    return AsyncMock()


@pytest.fixture
def execute(host, send):
    added = MessageAutomations(host, send)

    async def execute(**fields: Any):
        await host.actions[added.action](added.action(**{"text": "Delivery"} | fields))

    return execute


async def test_gives_each_button_its_action_to_run(host, send, execute):
    buttons = [{"label": "Open gates", "action": "gates"}]
    await execute(chats=["2"], buttons=buttons, buttons_expire_seconds=600, is_silent=True)
    (call,) = send.await_args_list
    ((label, run),) = call.kwargs.pop("buttons")
    assert (call.args, label) == (("Delivery",), "Open gates")
    assert call.kwargs == {"chats": ["2"], "buttons_expire_seconds": 600, "picture": None, "is_silent": True}
    assert await run() == (True, "Done")
    host.run.assert_awaited_once_with("gates")


async def test_what_isnt_delivered_is_the_actions_error(host, send, execute):
    send.side_effect = MessageError("Not delivered. Home: blocked")
    with pytest.raises(host.Error, match="Home: blocked"):
        await execute()


async def test_a_flapping_condition_cant_flood_a_chat(host, send, execute):
    for _ in range(10):
        await execute(text="Flapping")
    with pytest.raises(host.Error, match="more than 10 messages in 10 minutes"):
        await execute(text="Flapping")
    await execute(text="Another")
    assert send.await_count == 11


@pytest.mark.parametrize(
    "fields", [{"text": ""}, {"buttons_expire_seconds": 1}, {"buttons": [{"label": "a", "action": "b"}] * 4}]
)
async def test_refuses_what_cant_be_sent(execute, fields):
    with pytest.raises(ValidationError):
        await execute(**fields)


async def test_carries_a_fresh_picture(host, send, execute):
    camera_id = uuid4()
    await execute(camera_id=camera_id)
    host.take_picture.assert_awaited_once_with(camera_id)
    assert send.await_args.kwargs["picture"] == b"jpeg"


async def test_a_camera_that_fails_holds_no_message_up(host, send, execute):
    host.take_picture.side_effect = RuntimeError("The camera doesn't answer")
    await execute(camera_id=uuid4())
    assert send.await_args.kwargs["picture"] is None


async def test_a_slow_picture_follows(host, send, execute, monkeypatch):
    monkeypatch.setattr(automations, "PICTURE_PATIENCE", 0.02)
    is_taken = asyncio.Event()

    async def take_picture(_):
        await is_taken.wait()
        return b"late"

    host.take_picture = take_picture
    await execute(chats=["1"], camera_id=uuid4())
    assert send.await_args.kwargs["picture"] is None
    is_taken.set()
    await until(lambda: send.await_count == 2)
    assert send.await_args.kwargs == {"chats": ["1"], "picture": b"late", "is_silent": True}


def test_the_service_adds_its_action(host):
    TelegramService().add_automations(host)
    ((action, _),) = host.actions.items()
    assert (action.__name__, host.shown["title"]) == ("TelegramMessageAction", "Telegram message")
    fields = action.model_json_schema()["properties"]
    assert all("title" in field for field in fields.values())
    assert fields["camera_id"]["picker"] == "camera"
