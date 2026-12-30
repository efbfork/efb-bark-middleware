"""The Bark-compatible HTTP endpoint (bark-server's push routes and responses) and sending a push as the user.

No line logged here holds a request path, a key or the image URL: the key is the only credential."""

from __future__ import annotations

import http.client
import io
import ipaddress
import json
import logging
import os
import socket
import stat
import tempfile
import threading
import time
import urllib.request
import uuid
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, cast, override
from urllib.parse import parse_qsl, unquote_plus, urlsplit

import uvicorn
from ehforwarderbot import Message, MsgType, coordinator
from ehforwarderbot.channel import Channel
from ehforwarderbot.chat import Chat
from ehforwarderbot.types import ChatID, MessageID, ModuleID
from PIL import Image, UnidentifiedImageError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

if TYPE_CHECKING:  # the package imports this module
    from . import Keys

log = logging.getLogger(__name__)

MAX_BODY = 1 << 20  # request body
MAX_IMAGE = 10 << 20
IMAGE_TIMEOUT = 10  # seconds, as the Bark app waits
DOWNLOAD_FAILED = "image: download failed"
# Path segments after the key, as bark-server names them.
PATH_FIELDS = {1: (), 2: ("body",), 3: ("title", "body"), 4: ("title", "subtitle", "body")}


class PushError(Exception):
    """A refusal with the HTTP status and message for the sender."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def result(code: int, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message, "timestamp": int(time.time())}, code)


def http_app(keys: Keys, echo_channels: Collection[str] | None, echo_prefix: str) -> ASGIApp:
    """The ASGI app: ``GET /ping``, ``/healthz``, ``/``, ``POST /push`` and ``GET|POST /<key>[/<title>[/<subtitle>]]
    [/<body>]``, a JSON body (Bark's API V2) or query and form parameters."""
    echo_channels = set(echo_channels or [])

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        try:
            response = await handle(Request(scope, capped(receive)))
        except PushError as error:
            response = result(error.code, str(error))
        except Exception as error:  # noqa: BLE001 - only the type: the request holds the key
            log.error("Bark push: request failed: %s", type(error).__name__)
            response = result(500, "internal error")
        await response(scope, receive, send)

    async def handle(request: Request):
        raw = (request.scope.get("raw_path") or request.scope["path"].encode()).strip(b"/")
        parts: list[str] = [unquote_plus(part.decode(errors="replace")) for part in raw.split(b"/")] if raw else []
        method = request.method
        if method == "GET" and parts in ([], ["healthz"]):
            return PlainTextResponse("ok")
        if method == "GET" and parts == ["ping"]:
            return result(200, "pong")
        if method not in ("GET", "POST") or len(parts) not in PATH_FIELDS:
            return result(404, "not found")
        if parts == ["push"] and method == "POST":
            parts = []
        params = await read_params(request)
        if parts:
            params["device_key"] = parts[0]
            params.update({name: value for name, value in zip(PATH_FIELDS[len(parts)], parts[1:]) if value})
        if "device_keys" in params:
            raise PushError(400, "device_keys is not supported; send to one device_key")
        device_key = params.get("device_key")
        chat = keys.chat(device_key) if isinstance(device_key, str) else None
        if chat is None:
            raise PushError(400, "invalid device key")
        if params.get("ciphertext"):
            raise PushError(400, "encrypted pushes are not supported")
        markdown = params.get("markdown")
        fields = ("title", "subtitle", "markdown" if isinstance(markdown, str) and markdown else "body", "url")
        text = "\n".join(value for value in map(params.get, fields) if isinstance(value, str) and value)
        image = params.get("image")
        image = image if isinstance(image, str) else None
        if not text and not image:
            raise PushError(400, "nothing to send: give a body, title or image")
        await run_in_threadpool(push, chat, text, image, echo_channels, echo_prefix)
        return result(200, "success")

    return app


def capped(receive: Receive) -> Receive:
    """``receive`` refusing a request body over MAX_BODY."""
    total = 0

    async def wrapped():
        nonlocal total
        message = await receive()
        total += len(message.get("body", b""))
        if total > MAX_BODY:
            raise PushError(413, "request body too large")
        return message

    return wrapped


async def read_params(request: Request) -> dict[str, object]:
    """Parameters by bark-server's precedence, names in lower case: a JSON body, then the query; otherwise the query,
    then form fields. Path segments (which override all) are the caller's."""
    query = {name.lower(): value for name, value in request.query_params.items()}
    if request.headers.get("content-type", "").lower().startswith("application/json"):
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            raise PushError(400, "request bind failed: invalid JSON") from None
        if not isinstance(body, dict):
            raise PushError(400, "request bind failed: the body is not a JSON object")
        return {**{str(name).lower(): value for name, value in body.items()}, **query}
    if request.headers.get("content-type", "").lower().startswith("application/x-www-form-urlencoded"):
        # Starlette's parser reads raw (not percent-encoded) bytes as Latin-1; bark-server reads them as UTF-8.
        body = (await request.body()).decode("utf-8", errors="replace")
        fields = {name.lower(): value for name, value in parse_qsl(body, keep_blank_values=True)}
    else:
        async with request.form() as form:
            fields = {name.lower(): value for name, value in form.items() if isinstance(value, str)}
    return {**query, **fields}


def push(chat_id: str, text: str, image: str | None, echo_channels: Collection[str], echo_prefix: str) -> None:
    """Send ``text`` and the picture at ``image`` (if it loads; else the text alone) to ``chat_id`` as the user.
    Blocking: call it off the event loop."""
    data = mime = None
    if image:
        try:
            data, mime = fetch_image(image)
        except PushError as error:
            if not text:
                raise
            log.warning("Bark push: sending the text without the image: %s", error)
    channel_id, _, chat_uid = chat_id.partition(" ")
    slave = coordinator.slaves.get(ModuleID(channel_id))
    try:
        chat = slave.get_chat(ChatID(chat_uid)) if slave else None
    except Exception as error:  # noqa: BLE001 - any lookup failure means the chat is gone
        log.warning("Bark push: chat lookup failed: %s", error)
        chat = None
    if slave is None or chat is None or chat.self is None:
        raise PushError(500, "push failed: the chat of this key is not available")
    try:
        sent = coordinator.send_message(message(chat, slave, text, data, mime))
    except Exception as error:
        log.exception("Bark push: the channel failed to send")
        raise PushError(500, f"push failed: {error}") from None
    if sent is None:
        raise PushError(500, "push failed: the channel did not accept the message")
    if channel_id in echo_channels:
        echo = message(chat, coordinator.master, echo_prefix + text if text else echo_prefix.rstrip(), data, mime)
        echo.uid = sent.uid
        try:
            coordinator.send_message(echo)
        except Exception:
            log.exception("Bark push: echo to Telegram failed")


def message(chat: Chat, deliver_to: Channel, text: str, data: bytes | None, mime: str | None) -> Message:
    assert chat.self is not None  # push() refuses a chat without one
    msg = Message(
        chat=chat,
        author=chat.self,
        deliver_to=deliver_to,
        type=MsgType.Text,
        text=text,
        uid=MessageID(uuid.uuid4().hex),
    )
    if data is not None and mime is not None:
        suffix = "." + mime.split("/")[1]
        file = tempfile.NamedTemporaryFile(suffix=suffix)  # noqa: SIM115 - the channel reads and closes it
        file.write(data)
        file.seek(0)
        msg.type = MsgType.Image
        # The wrapper NamedTemporaryFile returns is a binary file, which typeshed does not say.
        msg.file, msg.path, msg.mime, msg.filename = cast(BinaryIO, file), Path(file.name), mime, "image" + suffix
    return msg


def is_public(ip: str) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return (getattr(address, "ipv4_mapped", None) or address).is_global


# typeshed leaves out socket's private default-timeout sentinel, which http.client passes on.
def connect_public(
    address: tuple[str, int],
    timeout: float | None = socket._GLOBAL_DEFAULT_TIMEOUT,  # pyrefly: ignore[missing-attribute]
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    """``socket.create_connection`` for public hosts only. The name is resolved once and every address it gives must
    be public before anything connects; the socket then connects to those checked addresses, so a second DNS answer
    cannot point elsewhere. A refused host and one that cannot be reached get the same answer."""
    host, port = address
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise PushError(400, DOWNLOAD_FAILED) from None
    if not addresses or not all(is_public(cast(str, sockaddr[0])) for *_, sockaddr in addresses):
        raise PushError(400, DOWNLOAD_FAILED)
    for family, kind, proto, _, sockaddr in addresses:
        sock = socket.socket(family, kind, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:  # pyrefly: ignore[missing-attribute]
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError:
            sock.close()
    raise PushError(400, DOWNLOAD_FAILED)


def public_only(connection_class: type[http.client.HTTPConnection]):
    def make(*args: Any, **kwargs: Any) -> http.client.HTTPConnection:  # passed through as they come
        connection = connection_class(*args, **kwargs)
        # http.client connects through this attribute, which typeshed does not list.
        connection._create_connection = connect_public  # pyrefly: ignore[missing-attribute]
        return connection

    return make


class PublicHTTPHandler(urllib.request.HTTPHandler):
    @override
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(public_only(http.client.HTTPConnection), req)


class PublicHTTPSHandler(urllib.request.HTTPSHandler):
    @override
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        # HTTPSHandler keeps its SSL context in _context, which typeshed does not list.
        context = self._context  # pyrefly: ignore[missing-attribute]
        return self.do_open(public_only(http.client.HTTPSConnection), req, context=context)


# No proxy (it would be the peer checked), only http and https, public peers also after redirects.
opener = urllib.request.OpenerDirector()
for handler in (
    urllib.request.ProxyHandler({}),
    PublicHTTPHandler(),
    PublicHTTPSHandler(),
    urllib.request.HTTPRedirectHandler(),
    urllib.request.HTTPDefaultErrorHandler(),
    urllib.request.HTTPErrorProcessor(),
):
    opener.add_handler(handler)


def fetch_image(url: str) -> tuple[bytes, str]:
    """Bytes and MIME type of the picture at ``url``: http or https, a public address, at most MAX_IMAGE bytes within
    IMAGE_TIMEOUT seconds; anything but a real picture is refused."""
    if urlsplit(url).scheme not in ("http", "https"):
        raise PushError(400, "image: only http and https URLs")
    deadline = time.monotonic() + IMAGE_TIMEOUT
    data = b""
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "efb-bark"}), timeout=IMAGE_TIMEOUT) as r:
            while chunk := r.read(65536):
                data += chunk
                if len(data) > MAX_IMAGE:
                    raise PushError(400, "image: too large")
                if time.monotonic() > deadline:
                    raise PushError(400, "image: download too slow")
    except PushError:
        raise
    except Exception:  # noqa: BLE001 - any download failure, told apart from a refused host by nothing
        raise PushError(400, DOWNLOAD_FAILED) from None
    try:
        with Image.open(io.BytesIO(data)) as picture:
            mime = Image.MIME[picture.format or ""]
    except (UnidentifiedImageError, KeyError, OSError):
        raise PushError(400, "image: not a picture") from None
    return data, mime


def bind_unix(path: str) -> socket.socket:
    """A listening unix socket at ``path`` that only its owner can connect to. A socket file left by an earlier run is
    removed first; any other file there is an error."""
    try:
        if stat.S_ISSOCK(os.lstat(path).st_mode):
            os.unlink(path)
    except FileNotFoundError:
        pass
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.umask(0o177)  # the file is never visible with wider permissions
    try:
        sock.bind(path)
        os.chmod(path, 0o600)
        sock.listen()
    except OSError:
        sock.close()
        raise
    finally:
        os.umask(previous)
    return sock


def serve(app: ASGIApp, listen: str) -> uvicorn.Server | None:
    """Run ``app`` in a daemon thread on ``host:port`` or ``unix:<path>``; no access log (paths hold keys) and EFB's
    logging left as it is. A socket that cannot be created is logged and nothing starts; EFB keeps running."""
    if listen.startswith("unix:"):
        config = uvicorn.Config(app, log_config=None, access_log=False)
        try:
            sockets = [bind_unix(listen[len("unix:") :])]
        except OSError as error:
            log.error("Bark push: cannot listen on %s: %s", listen, error)
            return None
    else:
        host, _, port = listen.rpartition(":")
        config = uvicorn.Config(app, host=host.strip("[]"), port=int(port), log_config=None, access_log=False)
        sockets = None
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, args=(sockets,), name="bark push", daemon=True).start()
    return server
