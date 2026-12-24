<!-- MajorDom Project Banner -->
<a href="https://majordom.io" target="_blank">
  <picture>
    <source
      media="(prefers-color-scheme: dark)"
      srcset="https://markparker.me/banners/majordom-dark.webp"
    />
    <img
      alt="Part of MajorDom — the next-gen smart home"
      src="https://markparker.me/banners/majordom-light.webp"
    />
  </picture>
</a>

# integration-telegram

Telegram as a [MajorDom](https://majordom.io) service: the Hub sends messages with buttons to the chats you allow, and
the buttons control the home. It works away from home without MajorDom's servers, and no port is opened: the Hub asks
Telegram for news itself.

Built for the **MajorDom Hub** on the
[MajorDom Integration SDK](https://github.com/MajorDom-Systems/integration-sdk). The entry point is `TelegramMessenger`
(`majordom_telegram/messenger.py`), a `Messenger`.

## Set it up

1. In Telegram, open [@BotFather](https://t.me/BotFather), send `/newbot` and copy the bot's token.
2. In MajorDom, open Telegram's settings and paste the token.
3. Open your bot in Telegram and press Start, or add it to a group and send `/start` there. The chat appears in the
   settings under "Chats that asked", with its ID.
4. Add it to "Allowed chats". Turn on "Control menu" for a chat that may control the whole home with `/menu`.

Everybody in an allowed chat can press the buttons sent there. Telegram can read what bots send and receive.

## What it guarantees

- A press or a command from any other chat never reaches the Hub.
- What was pressed while the Hub couldn't listen is dropped, so an old press never opens a gate later.
- The token is never logged, and the Hub never shows it again.

## Status

Not released yet: it needs the services of MajorDom Integration SDK 0.6.8, which isn't out. Until then its dependencies
can't be installed from PyPI, and its checks can't pass.

## Development

```sh
poetry install && poetry run poe install
poetry run poe check
```

The tests run against a stand-in for Telegram's server (`majordom_telegram/testing.py`): no bot, no network.
