"""Telegram as a MajorDom service. ``peripherals(platform)`` is what the Hub runs."""

from majordom_integration_sdk import Peripheral, Platform

from .messenger import TelegramMessenger


def peripherals(platform: Platform) -> list[Peripheral]:
    return [TelegramMessenger()]


__all__ = ["TelegramMessenger", "peripherals"]
