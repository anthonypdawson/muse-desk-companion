# Muse Desk Companion

A desk companion built on the Muse Gadget SDK. A small server runs on a
gadget host on your LAN and bridges a dedicated Muse side chat to a web
page on a tablet propped on your desk. The page shows a looping video of
a character as the face, speaks Muse's replies aloud in Muse's own
voice, takes typed messages, and takes hold-to-talk voice notes. The
result is a presence on the desk you can talk to, not another chat
window.

This is a reference implementation. It is the arrangement that matters:
a gadget host, a dedicated chat, a character sheet, and a face page.
Bring your own character.

![The companion face page, with the example character standing in](screenshot.png)

*The face page as it runs on the tablet, with Pip, the placeholder
character from `briefing.example.txt`, standing in. Yours will look
like whoever you bring.*

See it move: [demo.mp4](demo.mp4) is a 23 second recording of the
page answering a typed hello out loud, and
[desk-companion.divinedevops.com](https://desk-companion.divinedevops.com)
shows the same clip on a small web page.

## How it works

Three pieces:

1. **The gadget host.** Any machine running the Muse Gadget SDK
   service, paired with your Muse account. The companion server holds
   its own SDK session with `register_device=False`, the same
   coexistence pattern as the SDK's voice-call example. The stock
   gadget service keeps the device registration and the command
   channel; the companion only converses.

2. **The companion server** (`server.py`). Plain Python, standard
   library HTTP, plus the SDK. It posts what you type or say into one
   dedicated side chat, streams the replies back to the page over
   server-sent events, fetches the spoken version of each reply through
   the SDK's TTS streaming, and transcodes your voice notes with ffmpeg
   into the WAV format the SDK accepts. It serves the page over HTTP
   and, when you give it a certificate, HTTPS on a second port.

3. **The face page** (`index.html`). One self-contained page. Full
   screen video face, a subtitle line that fades after a few seconds,
   a text box, a mute button, a fullscreen button, and a hold-to-talk
   button. It is built to live on a tablet home screen. The tablet is
   not special, though: the face is only a web page, so a phone, a
   spare laptop, or anything else with a modern browser can stand in,
   and the thinking all happens on the server.

Two design points are worth stealing even if you change everything
else:

- **One chat, on purpose.** The companion talks to exactly one
  dedicated side chat, never the main chat. Desk conversation stays in
  its own thread, and the main chat stays work.
- **Freshness is enforced, not hoped for.** Every page load gets a
  session id, the server stamps each reply with the session that
  started its turn, and the server marks replies that the chat stream
  replays from an earlier turn. The page speaks only replies that are
  finished, unreplayed, and its own. Everything else is shown as a
  silent subtitle. Without this, a tablet that sleeps and wakes will
  eventually read you yesterday's answer in the wrong voice.

## The character sheet

The companion's personality is not in the code. It is a short document
you send as the first message of the dedicated chat, describing who
the assistant is playing in that chat: appearance, register,
mannerisms, and the boundaries. The boundaries matter most. The sheet
used here says, in effect: the character is tone and presentation only,
the assistant underneath is unchanged, it never lies about that, and
it never trades accuracy for the bit.

`briefing.example.txt` is a template with a placeholder character and
notes on each section. Fill it in, send it as the first message of your
dedicated chat, and keep a copy as `briefing.txt` next to `server.py`.

Replies in that chat are spoken aloud, so the sheet also caps them:
one to three plain sentences, no markdown, written the way they should
be heard. Long answers get a short spoken version and an offer to
continue in the main chat.

## Requirements

- A Muse account and a gadget host paired through the Muse Gadget
  SDK (github.com/meta/muse-gadget-sdk). Pairing uses Bluetooth, so
  the machine you pair on needs a Bluetooth radio. After pairing, the
  companion session itself needs no Bluetooth, which is why the server
  can later move to a machine without one.
- Python 3.11 or so, and ffmpeg on the host for voice note transcoding.
- A tablet or any browser as the face. An old tablet propped on the
  desk is the intended hardware.
- For the microphone to work, the page must be served over HTTPS with
  a certificate the tablet trusts. Browsers will not grant mic access
  on a plain HTTP LAN page. The practical route is a tiny local CA:
  sign the server cert with it, install the CA on the tablet once, and
  enable full trust. The server will serve your CA cert at `/ca.crt`
  to make that install easy.

## Setup outline

1. Install the Muse Gadget SDK on the gadget host and pair it,
   following the SDK's own instructions. Add your SDK token on the
   host; it never goes in this repo or in any config file here.
2. Create a dedicated side chat in Muse for the companion. Send your
   filled-in character sheet as its first message. Copy its chat id
   into `chat_id.txt` (one line, nothing else). See
   `chat_id.txt.example`.
3. Supply your face: an `assets/idle.mp4` loop and an
   `assets/poster.webp` still. See `assets/README.md` for the spec,
   and for a recipe for generating both with Muse if you do not
   have a character yet.
4. Create a local CA, sign a server certificate for the host's LAN
   addresses, and place `server.crt` and `server.key` in `tls/`. Place
   the CA cert at `ca.crt` if you want the server to offer it for
   download. Install the CA on the tablet and enable full trust.
5. Run it. On the gadget host itself, `companion.service` is an
   example systemd unit. On a NAS, `docker-compose.truenas.yml` is an
   example TrueNAS custom app that builds a venv on first start and
   mounts a data directory holding the app and the SDK state.
6. Open the HTTPS address on the tablet, add it to the home screen,
   and say hello.

Configuration is by environment variable or by file next to
`server.py`: `COMPANION_CHAT_ID` overrides `chat_id.txt`,
`COMPANION_PORT` (default 8791) and `COMPANION_HTTPS_PORT` (default
8792) set the listen ports. If no TLS certificate is present, the
server runs HTTP only and hold-to-talk is unavailable.

`probe.py` is a small diagnostic that prints what a `send_chat`
acknowledgement contains for text versus voice modality sends. It
prints key names and id fields only, never tokens.

## Security

- **LAN only.** The server has no authentication of its own and is not
  meant to be reachable from the internet. Bind it to your LAN, do not
  port-forward it, and treat anyone on your LAN as able to talk to the
  companion.
- **Pairing state is a credential.** The SDK's pairing and identity
  files, and its token, live only on the gadget host (or in the state
  directory of the container deployment). They are never committed;
  the `.gitignore` here covers them, and you should keep it that way.
  Anyone holding that state can act as your gadget.
- **Bring your own certs.** No certificate or key from the original
  deployment is in this repo. Generate your own CA and server cert.
  The `.gitignore` excludes `*.key`, `*.crt`, and `*.pem` so a stray
  copy does not get committed by accident.
- **Your chat id and your character are yours.** The real `chat_id.txt`
  and `briefing.txt` are gitignored. Only the examples are published.

## License

MIT. See `LICENSE`.
