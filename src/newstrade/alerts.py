"""Telegram messages. Without a bot token everything is only printed."""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

log = logging.getLogger("newstrade")
REPEAT_SECONDS = 1800
API = "https://api.telegram.org/bot"


class Alerts:
    def __init__(self) -> None:
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat = os.environ.get("TELEGRAM_CHAT_ID", "")
        self._sent: dict[str, float] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(1)  # sends in order, without holding up the monitor

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat)

    def close(self) -> None:
        self._pool.shutdown(wait=True)

    def send(self, text: str) -> None:
        print(f"\n{text}\n", flush=True)
        if self.enabled:
            self._pool.submit(self._post, text)

    def _post(self, text: str) -> bool:
        for attempt in range(3):
            try:
                resp = requests.post(
                    f"{API}{self.token}/sendMessage",
                    json={"chat_id": self.chat, "text": text[:4000], "disable_web_page_preview": True},
                    timeout=(5, 10),
                )
                if resp.status_code == 200:
                    return True
                # Never log the exception or URL: both contain the token.
                log.error("Telegram refused the message: HTTP %d", resp.status_code)
                if resp.status_code < 500 and resp.status_code != 429:
                    return False
            except requests.RequestException as exc:
                log.error("Telegram failed: %s", type(exc).__name__)
            time.sleep(1 + attempt)
        return False

    def problem(self, key: str, text: str) -> None:
        """Report a fault, at most once every 30 minutes for the same key."""
        with self._lock:
            now = time.monotonic()
            if now - self._sent.get(key, -REPEAT_SECONDS) < REPEAT_SECONDS:
                return
            self._sent[key] = now
        log.warning("%s", text)
        self.send(f"PROBLEM: {text}")


def setup() -> str:
    """Find the chat ID from messages sent to the bot, or send a test message if it is set."""
    alerts = Alerts()
    if not alerts.token:
        return "TELEGRAM_BOT_TOKEN is empty in .env."
    try:
        if alerts.chat:
            ok = alerts._post("Test message: alerts are connected.")
            return "Test message sent." if ok else "Telegram refused the message; check the token and chat ID."
        resp = requests.post(f"{API}{alerts.token}/getUpdates", timeout=(5, 10))
    except requests.RequestException as exc:
        return f"Telegram could not be reached: {type(exc).__name__}"
    if resp.status_code != 200:
        return f"Telegram refused the bot token: HTTP {resp.status_code}"
    chats = {}
    for update in resp.json()["result"]:
        chat = (update.get("message") or {}).get("chat")
        if chat:
            chats[chat["id"]] = chat.get("title") or chat.get("first_name") or chat["type"]
    if not chats:
        return "No messages yet. Open your bot in Telegram, press Start, send it any message, then run this again."
    found = "\n".join(f"TELEGRAM_CHAT_ID={i}   ({name})" for i, name in chats.items())
    return f"Add the chat you want to .env, without the name:\n{found}"
