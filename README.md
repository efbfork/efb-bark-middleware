# efb-bark-middleware

EFB middleware that gives each bridged chat a [Bark](https://github.com/Finb/bark-server)-compatible push URL.
Whatever is pushed to that URL is sent into the chat as you, so any tool that can notify Bark can write to a QQ or
WeChat chat.

- Send `/bark` in a Telegram chat linked to a slave chat; the bot replies with `https://<your host>/<key>`.
- The key is the only credential: anyone who has the URL can send as you in that chat. `/bark new` replaces the key,
  `/bark off` revokes it. The `/bark` message itself is never sent to the chat.
- Accepts bark-server's request forms: `GET|POST /<key>`, `/<key>/<body>`, `/<key>/<title>/<body>`,
  `/<key>/<title>/<subtitle>/<body>`, and `POST /push` with a JSON body (API V2), with parameters in the query, a
  form or JSON. Answers like bark-server: `{"code":200,"message":"success","timestamp":...}`, or a 400 with the reason.
- The message is `title`, `subtitle`, `body` (or `markdown`, which replaces it, sent as plain text) and `url`, one per
  line. With `image` (a URL) the picture is downloaded and sent with the text as its caption; if that fails, the text
  goes alone.
- Not supported: encrypted pushes (`ciphertext`), several devices in one request (`device_keys`). Parameters only the
  Bark app uses (`sound`, `icon`, `group`, `level`, ...) are ignored.

## Requirements

Python 3.10 or newer, ehforwarderbot 2.1.1 or newer, and EFB Telegram Master as the master channel: `/bark` is
answered through its bot.

## Install

Into the Python environment that runs EFB:

```bash
uv pip install --python /path/to/efb-venv/bin/python "efb-bark-middleware @ git+https://github.com/efbfork/efb-bark-middleware@<commit>"
```

## Configure

The settings live in `<EFB data dir>/profiles/<profile>/bark.push/config.yaml` (usually
`~/.ehforwarderbot/profiles/default/bark.push/config.yaml`). These are the defaults:

```yaml
public_url: ""          # the address senders use, e.g. https://bark.example.com; /bark replies <public_url>/<key>
listen: null            # null: unix:<this directory>/bark.sock (mode 600); or unix:/path, or 127.0.0.1:8080
echo_channels: []       # slave channels whose pushes are also posted to Telegram
echo_prefix: "🔔 "      # put before the text of such a copy
```

A push shows up in Telegram only if you list the chat's channel in `echo_channels`, or if the slave reports back the
messages that EFB sent. WeChat does not, so list `blueset.wechat`. The QQ plugin does so only in older versions with
`handle_own_messages` on. To find out, push to a QQ chat while `milkice.qq` is not listed. If nothing shows up in
Telegram, list it. If the push shows up, leave it out, or pushes can appear twice. Check again after you update the QQ
plugin.

Keys are kept in `keys.json` in the same directory, mode 600; the plugin makes the directory 700.

## Enable

Add `bark.push` to `middlewares` in the profile's `config.yaml` and restart EFB:

```yaml
middlewares:
  - bark.push
```

## Expose it

The plugin listens only on the unix socket (or the local port). Put a reverse proxy or tunnel that serves HTTPS in
front of it, for example a Cloudflare Tunnel ingress rule with `service: unix:/root/.ehforwarderbot/profiles/default/bark.push/bark.sock`.
The plugin logs no request paths or keys; keep the proxy's access log off for this host too, since the key is in the
path.

## Send

With `URL=https://bark.example.com/<key>`:

```bash
# Text in the path (URL-encode each part; + is a space)
curl "$URL/Hello%20from%20curl"
curl "$URL/Build%20finished/All%20tests%20passed"

# Form
curl -X POST "$URL" -d title=Backup -d body="Backup done at $(date +%H:%M)"

# API V2: JSON, the key in device_key
curl -X POST https://bark.example.com/push -H 'Content-Type: application/json' \
  -d '{"device_key": "<key>", "title": "Deploy", "body": "v1.2 is live", "url": "https://example.com/release"}'

# With a picture: image is a URL the plugin downloads (http or https, public address, up to 10 MB, 10 s)
curl "$URL/Look?image=https://example.com/chart.png"
```

## Development

```bash
uv sync
uv run pytest
uv run pyrefly check
```
