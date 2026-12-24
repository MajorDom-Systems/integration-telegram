"""Telegram as a MajorDom service. ``peripherals(platform)`` is what the Hub runs."""

from majordom_integration_sdk import Peripheral, Platform

from .service import MessageError, TelegramService


def peripherals(platform: Platform) -> list[Peripheral]:
    return [TelegramService()]


__all__ = ["MessageError", "TelegramService", "peripherals"]
