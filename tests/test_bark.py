"""/bark and Bark pushes against fake master and slave channels and a fake ETM bot."""

import http.server
import io
import logging
import socket
import stat
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from ehforwarderbot import Message, MsgType, coordinator
from ehforwarderbot.channel import MasterChannel, SlaveChannel
from ehforwarderbot.chat import GroupChat, PrivateChat
from PIL import Image
from starlette.testclient import TestClient

from efb_bark_middleware import BarkMiddleware, server

PUBLIC = "https://bark.example"


class FakeBot:
    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))


class FakeDb:
    """ETM's topic table: (slave chat, forum chat id) -> thread id."""

    def __init__(self):
        self.threads = {}

    def get_topic_thread_id(self, slave_uid, topic_chat_id=None):
        return self.threads.get((slave_uid, topic_chat_id))


class FakeMaster(MasterChannel):
    channel_name, channel_emoji, channel_id = "Master", "M", "blueset.telegram"

    def __init__(self):
        self.got, self.bot_manager, self.db = [], FakeBot(), FakeDb()

    def send_message(self, msg):
        self.got.append(msg)
        return msg

    poll = send_status = get_message_by_id = lambda *a, **k: None


class FakeSlave(SlaveChannel):
    def __init__(self, channel_id):
        self.supported_message_types = set(MsgType)
        self.channel_name, self.channel_emoji, self.channel_id = channel_id, "S", channel_id
        self.got, self.fail = [], False

    def send_message(self, msg):
        if self.fail:
            raise RuntimeError("slave offline")
        self.got.append((msg, msg.file.read() if msg.file else None))
        msg.uid = f"slave-{len(self.got)}"
        return msg

    def get_chat(self, chat_uid):
        cls = GroupChat if chat_uid.startswith("group") else PrivateChat
        return cls(channel=self, uid=chat_uid, name=chat_uid)

    get_chats = get_chat_picture = get_chat_member = get_message_by_id = lambda *a, **k: None
    poll = send_status = lambda *a, **k: None


@pytest.fixture
def world(monkeypatch, tmp_path):
    master, qq, wechat = FakeMaster(), FakeSlave("milkice.qq"), FakeSlave("blueset.wechat")
    monkeypatch.setattr(coordinator, "master", master, raising=False)
    monkeypatch.setattr(coordinator, "slaves", {"milkice.qq": qq, "blueset.wechat": wechat})
    monkeypatch.setattr(coordinator, "profile", "default", raising=False)
    monkeypatch.setenv("EFB_DATA_PATH", str(tmp_path))
    data = tmp_path / "profiles" / "default" / "bark.push"
    data.mkdir(parents=True)
    (data / "config.yaml").write_text(f"public_url: {PUBLIC}/\necho_channels: [blueset.wechat]\n")
    middleware = BarkMiddleware()
    monkeypatch.setattr(coordinator, "middlewares", [middleware])
    return SimpleNamespace(app=middleware.app, master=master, qq=qq, wechat=wechat, data=data)


def command(chat, text, telegram_message=7):
    """A Telegram message to ``chat`` as ETM hands it to the coordinator."""
    return Message(
        chat=chat,
        author=chat.self,
        deliver_to=coordinator.slaves[chat.module_id],
        type=MsgType.Text,
        text=text,
        uid=f"-1001.{telegram_message}",
    )


def bark(world, text="/bark", chat=None):
    """Send ``text`` from Telegram into ``chat`` (default QQ group_1); the key from the reply, or None."""
    assert coordinator.send_message(command(chat or world.qq.get_chat("group_1"), text)) is None
    reply = world.master.bot_manager.sent[-1][1]
    first = reply.split("\n")[0]
    return first[len(PUBLIC) + 1 :] if first.startswith(PUBLIC + "/") else None


def png_bytes():
    out = io.BytesIO()
    Image.new("RGB", (4, 4), (255, 0, 0)).save(out, "PNG")
    return out.getvalue()


def test_bark_replies_with_a_url_and_is_not_delivered(world):
    key = bark(world)
    assert key and world.qq.got == []
    assert world.master.bot_manager.sent[-1][0] == -1001
    assert world.master.bot_manager.sent[-1][2] == {"reply_to_message_id": 7}
    assert bark(world, text="/bark@efb_bot") == key
    assert stat.S_IMODE(world.data.stat().st_mode) == 0o700
    assert stat.S_IMODE((world.data / "keys.json").stat().st_mode) == 0o600
    assert key in (world.data / "keys.json").read_text()


def test_bark_reply_goes_to_the_topic_of_a_forum(world):
    world.master.db.threads[("milkice.qq group_1", -1001)] = 55
    bark(world)
    assert world.master.bot_manager.sent[-1][2] == {"reply_to_message_id": 7, "message_thread_id": 55}
    world.master.db.get_topic_thread_id = lambda *a: 1 / 0  # a failed lookup still replies
    bark(world)
    assert world.master.bot_manager.sent[-1][2] == {"reply_to_message_id": 7}


def test_new_key_replaces_and_off_revokes(world):
    client = TestClient(world.app)
    old = bark(world)
    new = bark(world, text="/bark new")
    assert new != old
    gone = client.get(f"/{old}/hi")
    assert gone.status_code == 400 and gone.json()["code"] == 400
    assert client.get(f"/{new}/hi").status_code == 200
    assert bark(world, text="/bark off") is None
    assert client.get(f"/{new}/hi").status_code == 400
    assert len(world.qq.got) == 1


def test_other_messages_pass(world):
    chat = world.qq.get_chat("group_1")
    plain, edited, own = command(chat, "hello /bark"), command(chat, "/bark"), command(chat, "/bark")
    edited.edit = True
    own.uid = "0123abcd"  # a push of this plugin, not a Telegram message
    for message in (plain, edited, own):
        assert coordinator.send_message(message) is message
    assert len(world.qq.got) == 3 and world.master.bot_manager.sent == []


def test_v2_json_arrives_as_the_user_and_is_echoed(world):
    key = bark(world, chat=world.wechat.get_chat("wxid_bob"))
    response = TestClient(world.app).post("/push", json={"device_key": key, "title": "T", "body": "B"})
    assert response.json()["code"] == 200
    [(sent, _)] = world.wechat.got
    assert sent.text == "T\nB" and sent.chat.uid == "wxid_bob" and sent.author is sent.chat.self
    [echo] = world.master.got
    assert echo.uid == sent.uid and echo.text == "🔔 T\nB"


def test_form_text_is_utf8(world):
    key = bark(world)
    client = TestClient(world.app)
    urlencoded = {"content-type": "application/x-www-form-urlencoded"}
    raw = f"device_key={key}&title=标题&body=正文".encode()
    assert client.post("/push", content=raw, headers=urlencoded).json()["code"] == 200
    encoded = f"device_key={key}&title=%E6%A0%87%E9%A2%98&body=%E6%AD%A3%E6%96%87".encode()
    assert client.post("/push", content=encoded, headers=urlencoded).json()["code"] == 200
    parts = {"device_key": (None, key), "title": (None, "标题"), "body": (None, "正文")}
    assert client.post("/push", files=parts).status_code == 200
    assert [sent.text for sent, _ in world.qq.got] == ["标题\n正文"] * 3


def test_get_path_and_form_post(world):
    key = bark(world)
    client = TestClient(world.app)
    assert client.get(f"/{key}/Title/a%2Fb+c?url=https://x.example").json()["code"] == 200
    assert client.post(f"/{key}", data={"title": "T", "body": "from a form"}).json()["code"] == 200
    assert client.post("/push", data={"device_key": key, "markdown": "**m**", "body": "ignored"}).status_code == 200
    assert client.post("/push", json={"device_key": key, "markdown": "", "body": "plain"}).status_code == 200
    texts = [sent.text for sent, _ in world.qq.got]
    assert texts == ["Title\na/b c\nhttps://x.example", "T\nfrom a form", "**m**", "plain"]
    assert world.master.got == []  # QQ is not an echo channel


def test_image_url(world, monkeypatch):
    key = bark(world)
    picture = png_bytes()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(picture)

        def log_message(self, *args):
            pass

    http_server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http_server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{http_server.server_port}/p.png"
    client = TestClient(world.app)
    try:
        # Loopback is not a public address: the text goes alone, an image alone is refused.
        assert client.get(f"/{key}/caption", params={"image": url}).status_code == 200
        assert client.post("/push", json={"device_key": key, "image": url}).status_code == 400
        # Treat loopback as public; the name resolves once and the socket connects to that checked address.
        lookups = []
        real_getaddrinfo = socket.getaddrinfo

        def getaddrinfo(host, *args, **kwargs):
            lookups.append(host)
            return real_getaddrinfo("127.0.0.1" if host == "img.example" else host, *args, **kwargs)

        monkeypatch.setattr(server, "is_public", lambda ip: True)
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
        named = f"http://img.example:{http_server.server_port}/p.png"
        assert client.post("/push", json={"device_key": key, "body": "look", "image": named}).status_code == 200
    finally:
        http_server.shutdown()
    assert lookups == ["img.example"]
    (first, none), (second, data_sent) = world.qq.got
    assert first.type == MsgType.Text and first.text == "caption" and none is None
    assert second.type == MsgType.Image and second.text == "look" and second.mime == "image/png"
    assert data_sent == picture


def test_internal_image_is_refused_before_connecting(world):
    key = bark(world)
    listening = socket.socket()
    listening.bind(("127.0.0.1", 0))
    listening.listen()
    listening.setblocking(False)
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    closed_port = closed.getsockname()[1]
    closed.close()
    client = TestClient(world.app)
    targets = [
        f"http://127.0.0.1:{listening.getsockname()[1]}/",
        f"http://127.0.0.1:{closed_port}/",
        f"http://localhost:{listening.getsockname()[1]}/",
        "http://[::ffff:127.0.0.1]/",
        "http://no-such-host.invalid/",
    ]
    try:
        answers = [client.post("/push", json={"device_key": key, "image": url}).json() for url in targets]
        with pytest.raises(BlockingIOError):
            listening.accept()
    finally:
        listening.close()
    assert {(answer["code"], answer["message"]) for answer in answers} == {(400, "image: download failed")}
    assert world.qq.got == []


@pytest.mark.parametrize(
    "request_args",
    [
        ("GET", "/wrong-key/hi", {}),
        ("POST", "/push", {"json": {"device_key": "wrong-key", "body": "hi"}}),
        ("POST", "/push", {"json": {"body": "hi"}}),
    ],
)
def test_wrong_key_is_refused(world, request_args):
    bark(world)
    method, path, kwargs = request_args
    response = TestClient(world.app).request(method, path, **kwargs)
    assert response.status_code == 400 and response.json()["message"] == "invalid device key"
    assert world.qq.got == []


def test_refusals_before_sending(world):
    key = bark(world)
    client = TestClient(world.app)
    for body in (
        {"device_key": key, "ciphertext": "x"},
        {"device_key": key, "device_keys": [key]},
        {"device_key": key},
    ):
        assert client.post("/push", json=body).status_code == 400
    for kind in ("application/json", "application/x-www-form-urlencoded", "multipart/form-data; boundary=b"):
        big = client.post(f"/{key}", content=b"x" * (server.MAX_BODY + 1), headers={"content-type": kind})
        assert big.status_code == 413
    assert world.qq.got == []


def test_no_key_or_path_in_logs(world, caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.WARNING, logger="httpx")  # the test client's own request lines
    key = bark(world)
    client = TestClient(world.app)
    world.qq.fail = True
    assert client.get(f"/{key}/secret-body", params={"image": "http://127.0.0.1:9/x.png"}).status_code == 500

    def fail(chat_id, text, **kwargs):
        raise RuntimeError(f"cannot send {text}")

    world.master.bot_manager.send_message = fail
    assert coordinator.send_message(command(world.qq.get_chat("group_1"), "/bark")) is None
    assert len(caplog.records) >= 2 and key not in caplog.text and "secret-body" not in caplog.text
    failed = [r for r in caplog.records if "could not reply to /bark" in r.getMessage()]
    assert [r.levelno for r in failed] == [logging.ERROR] and failed[0].getMessage().endswith(": RuntimeError")


def test_push_over_the_socket(world):
    """Through uvicorn itself, which gives the raw path with %2F still encoded."""
    key, path = bark(world), world.data / "bark.sock"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(path))) as client:
        for _ in range(50):
            try:
                assert client.get("http://bark/ping").json()["message"] == "pong"
                break
            except httpx.TransportError:
                time.sleep(0.05)
        else:
            pytest.fail("the server did not start")
        assert client.get(f"http://bark/{key}/a%2Fb").json()["code"] == 200
    assert [sent.text for sent, _ in world.qq.got] == ["a/b"]
