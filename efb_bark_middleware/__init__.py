"""EFB middleware with a Bark-compatible push endpoint: a push to ``<public_url>/<key>`` is sent into the chat that
key belongs to, as you. ``/bark`` in a linked Telegram chat gives that chat's URL."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast, override

from ehforwarderbot import Message, MsgType, coordinator, utils
from ehforwarderbot.channel import SlaveChannel
from ehforwarderbot.middleware import Middleware
from ehforwarderbot.types import InstanceID, ModuleID
from ruamel.yaml import YAML

from .server import http_app, serve

if TYPE_CHECKING:  # ETM is the master channel at run time, not a dependency of this package
    from efb_telegram_master import TelegramChannel

__version__ = "0.1.0"

log = logging.getLogger(__name__)


class Config(TypedDict):
    """config.yaml over DEFAULTS."""

    listen: object  # listen and public_url: whatever the file holds, used through str()
    public_url: object
    echo_channels: list[str] | None
    echo_prefix: str


DEFAULTS: Config = {
    "listen": None,  # unix:<data dir>/bark.sock
    "public_url": "",
    "echo_channels": [],
    "echo_prefix": "🔔 ",
}
# ETM gives a message from Telegram the uid "<telegram chat id>.<telegram message id>".
TELEGRAM_UID = re.compile(r"(-?\d+)\.(\d+)")
COMMAND = re.compile(r"/bark(?:@\S+)?(?:\s+(\S+))?\s*")
USAGE = "/bark shows this chat's push URL, /bark new replaces its key, /bark off revokes it."


class Keys:
    """Push keys and the chat (``<channel id> <chat uid>``) each sends to, one key per chat, kept in a 600 file.
    Thread-safe: the HTTP server reads it while /bark changes it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._chats: dict[str, str] = json.loads(path.read_text()) if path.exists() else {}

    def chat(self, key: str) -> str | None:
        with self._lock:
            return self._chats.get(key)

    def key(self, chat: str, new: bool = False) -> str:
        """The chat's key; a new one if it has none or ``new`` is set, which revokes the old one."""
        with self._lock:
            old = next((key for key, value in self._chats.items() if value == chat), None)
            if old and not new:
                return old
            if old:
                self._chats.pop(old, None)
            key = secrets.token_urlsafe(18)
            self._chats[key] = chat
            self._save()
            return key

    def revoke(self, chat: str) -> bool:
        with self._lock:
            keys = [key for key, value in self._chats.items() if value == chat]
            for key in keys:
                del self._chats[key]
            if keys:
                self._save()
            return bool(keys)

    def _save(self) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.path.parent)  # created 600
        with os.fdopen(fd, "w") as file:
            json.dump(self._chats, file)
        os.replace(tmp, self.path)


def load_config() -> Config:
    path = utils.get_config_path(BarkMiddleware.middleware_id)
    return {**DEFAULTS, **((YAML(typ="safe").load(path) if path.exists() else None) or {})}


class BarkMiddleware(Middleware):
    """Catches /bark on its way from Telegram to a slave chat and serves the push endpoint; every other message
    passes through unchanged."""

    middleware_id = ModuleID("bark.push")
    middleware_name = "Bark push"
    __version__ = __version__

    def __init__(self, instance_id: InstanceID | None = None) -> None:
        super().__init__(instance_id)
        config = load_config()
        data_dir = utils.get_data_path(self.middleware_id)
        data_dir.chmod(0o700)
        self.public_url = str(config["public_url"]).rstrip("/")
        self.keys = Keys(data_dir / "keys.json")
        self.app = http_app(self.keys, config["echo_channels"], config["echo_prefix"])
        listen = str(config["listen"] or f"unix:{data_dir / 'bark.sock'}")
        if serve(self.app, listen):
            log.info("Bark push: listening on %s", listen)

    @override
    def process_message(self, message: Message) -> Message | None:
        command = COMMAND.fullmatch((message.text or "").strip()) if message.type == MsgType.Text else None
        origin = TELEGRAM_UID.fullmatch(str(message.uid or ""))
        if not command or not origin or message.edit or not isinstance(message.deliver_to, SlaveChannel):
            return message
        chat = f"{message.chat.module_id} {message.chat.uid}"
        argument = command.group(1)
        if argument == "off":
            reply = "Push key revoked." if self.keys.revoke(chat) else "This chat has no push key."
        elif argument in (None, "new"):
            reply = f"{self.public_url}/{self.keys.key(chat, new=argument == 'new')}\n\n{USAGE}"
        else:
            reply = USAGE
        telegram_chat, telegram_message = origin.groups()
        master = cast("TelegramChannel", coordinator.master)
        extra = {}
        try:  # in a forum ETM keeps the topic of each bridged chat; elsewhere there is none
            thread = master.db.get_topic_thread_id(chat, int(telegram_chat))
            if thread:
                extra["message_thread_id"] = thread
        except Exception as error:  # noqa: BLE001 - reply without the topic
            log.error("Bark push: could not look up the topic: %s", type(error).__name__)
        try:
            master.bot_manager.send_message(
                int(telegram_chat), reply, reply_to_message_id=int(telegram_message), **extra
            )
        except Exception as error:  # noqa: BLE001 - only the type: the reply holds the key
            log.error("Bark push: could not reply to /bark: %s", type(error).__name__)
        return None
