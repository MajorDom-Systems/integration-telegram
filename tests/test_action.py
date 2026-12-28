"""The action handler, with stand-ins for the few things it takes from the Hub, whose tests run it for real."""

import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from majordom_telegram import MessageError, TelegramService


class ActionButton(BaseModel):
    label: str
    action: Any


class Action(BaseModel):
    last_error: str | None = None


class SceneId(Action):
    scene_id: str


class ItemError(Exception):
    pass


HUB = {
    "schemas.automation": {"ActionButton": ActionButton, "SceneId": SceneId},
    "schemas.automation.meta_actions": {"_Executable": BaseModel},
    "schemas.base": {"iter_items": lambda scene: scene.executables},
    "services.automation.action_handlers": {"_ActionHandler": object},
    "services.automation.errors": {"ItemError": ItemError},
}


@pytest.fixture
def hub(monkeypatch) -> SimpleNamespace:
    """The Hub's coordinator, as far as the handler uses it."""
    monkeypatch.delitem(sys.modules, "majordom_telegram.action", raising=False)
    for name in ("", ".schemas", ".services", ".services.automation"):
        monkeypatch.setitem(sys.modules, f"majordom_hub{name}", ModuleType(f"majordom_hub{name}"))
    for name, content in HUB.items():
        module = ModuleType(f"majordom_hub.{name}")
        vars(module).update(content)
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return SimpleNamespace(
        automation_service=SimpleNamespace(execute_one=AsyncMock()),
        automation_repository=SimpleNamespace(get_scene=lambda id: SimpleNamespace(executables=[Action(), Action()])),
        cameras=SimpleNamespace(snapshot=AsyncMock(return_value=SimpleNamespace(data=b"jpeg"))),
    )


@pytest.fixture
def send() -> AsyncMock:
    """The service's ``send_message``."""
    return AsyncMock()


@pytest.fixture
def execute(hub, send, monkeypatch):
    service = TelegramService()
    monkeypatch.setattr(service, "send_message", send)
    (handler,) = service.action_handlers(hub)

    async def execute(**fields: Any):
        await handler.execute(handler.get_action_type()(**{"text": "Delivery"} | fields))

    return execute


async def test_sends_the_message_and_runs_the_button_pressed(hub, send, execute):
    gates = Action()
    buttons = [{"label": "Open gates", "action": gates}]
    await execute(chats=["2"], buttons=buttons, buttons_expire_seconds=600, is_silent=True)
    (call,) = send.await_args_list
    ((label, run),) = call.kwargs.pop("buttons")
    assert (call.args, label) == (("Delivery",), "Open gates")
    assert call.kwargs == {"chats": ["2"], "buttons_expire_seconds": 600, "picture": None, "is_silent": True}
    assert await run() == (True, "Done")
    hub.automation_service.execute_one.assert_awaited_once_with(gates)
    gates.last_error = "The device doesn't answer"
    assert await run() == (False, "Failed: The device doesn't answer")


async def test_a_scene_says_which_step_failed(hub, send, execute):
    await execute(buttons=[{"label": "Good night", "action": SceneId(scene_id="night")}])
    ((_, run),) = send.await_args.kwargs["buttons"]
    assert await run() == (True, "Done")
    broken = SimpleNamespace(executables=[Action(), Action(last_error="Device not found")])
    outer = SimpleNamespace(executables=[Action(), SceneId(scene_id="inner")])
    hub.automation_repository.get_scene = {"night": outer, "inner": broken}.get
    assert await run() == (False, "Failed: Device not found")


async def test_what_isnt_delivered_is_the_actions_error(send, execute):
    send.side_effect = MessageError("Not delivered. Home: blocked")
    with pytest.raises(ItemError, match="Home: blocked"):
        await execute()


async def test_attaches_a_fresh_snapshot(hub, send, execute):
    camera_id = uuid4()
    await execute(camera_id=camera_id)
    hub.cameras.snapshot.assert_awaited_once_with(camera_id)
    assert send.await_args.kwargs["picture"] == b"jpeg"


async def test_a_camera_that_fails_holds_no_message_up(hub, send, execute):
    hub.cameras.snapshot.side_effect = RuntimeError("The camera doesn't answer")
    await execute(camera_id=uuid4())
    assert send.await_args.kwargs["picture"] is None


async def test_refuses_an_empty_message(execute):
    with pytest.raises(ValidationError):
        await execute(text="")
