#!/usr/bin/env python3
"""Desk companion bridge: iPad page <-> Muse side chat, via the Muse Gadget SDK.

Holds its own LinkSession with register_device=False -- the same coexistence
pattern as `musegadget voice-call`. The stock musegadget service keeps the
device registration and the command channel; this process only converses:
it posts the user's desk messages into a dedicated side chat, streams the
replies out to the page over SSE, and serves stream_tts audio for replies.
It also accepts push-to-talk voice notes from the page (POST /voice) and
forwards them with send_voice, and serves the page over HTTPS (a cert from
your own local CA) alongside HTTP so the tablet browser grants mic access.

Stdlib HTTP in the main thread; the gadget session lives on an asyncio loop
in a background thread.
"""

import asyncio
import json
import logging
import os
import queue
import re
import ssl
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import musegadget
from musegadget import config, identity, muse_api, server_hosts, tls
from musegadget.link_client import DeviceDescription, LinkSession, acknowledgement
from musegadget.muse_turn import AgentStatus, MuseTurn, ReplayScope, Reply, TaskFinished
from musegadget.service import select_vm

BASE = Path(__file__).resolve().parent
CHAT_ID = os.environ.get("COMPANION_CHAT_ID") or (BASE / "chat_id.txt").read_text(encoding="utf-8").strip()
PORT = int(os.environ.get("COMPANION_PORT", "8791"))
HTTPS_PORT = int(os.environ.get("COMPANION_HTTPS_PORT", "8792"))
TLS_CERT = BASE / "tls" / "server.crt"
TLS_KEY = BASE / "tls" / "server.key"
CA_CERT = BASE / "ca.crt"
# Voice-modality replies are what stream_tts can speak; the device hint asks
# Muse for short plain sentences without changing this session's identity.
MODALITY = "voice"
DEVICE_HINT = "mcu-wearable"
MAX_TTS_BYTES = 8 * 1024 * 1024
TURN_TIMEOUT_S = 180
# Push-to-talk uploads: the page may send up to 5 MB of recorder output; the
# SDK's send_voice accepts at most 2 MiB of WAV, so clips are transcoded to
# 16 kHz mono WAV (32 KB/s, ~65 s under the cap) before they are forwarded.
MAX_VOICE_UPLOAD = 5 * 1024 * 1024
MAX_VOICE_WAV = 2 * 1024 * 1024
FFMPEG = "/usr/bin/ffmpeg"
BUILD_STAMP = "1.0"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s companion: %(message)s")
log = logging.getLogger("companion")


class State:
    def __init__(self):
        self.loop = None
        self.connected = False
        self.busy = False
        self.state_lock = threading.Lock()
        self.clients = set()
        self.clients_lock = threading.Lock()
        self.tts_cache = {}
        self.tts_lock = threading.Lock()


STATE = State()


def broadcast(obj):
    line = json.dumps(obj)
    with STATE.clients_lock:
        clients = list(STATE.clients)
    for q in clients:
        try:
            q.put_nowait(line)
        except queue.Full:
            pass


def set_busy(value):
    with STATE.state_lock:
        STATE.busy = value


def is_busy():
    with STATE.state_lock:
        return STATE.busy


class Gadget:
    """Owns the LinkSession and the in-flight turn, on the asyncio loop."""

    def __init__(self):
        self.session = None
        self.turn = None
        self.turn_events = []
        self.turn_started = 0.0
        self.turn_page_session = None
        self.scope = ReplayScope()
        # Message ids whose replies were completed and broadcast in an
        # earlier turn, and the ids the current turn has completed. The
        # pair lets emit() flag a re-emitted old reply as replayed: the
        # chat stream does replay earlier messages in some paths, and the
        # SDK replay scope cannot catch them all (an unscoped fallback
        # turn, for instance, retires nothing).
        self.completed_reply_ids = set()
        self.turn_reply_ids = set()

    async def run_forever(self):
        while True:
            try:
                await self.run_once()
            except Exception:
                log.exception("session round failed")
            STATE.connected = False
            self.session = None
            await asyncio.sleep(5)

    async def run_once(self):
        pairing = config.load_json(config.PAIRING_FILE)
        if not pairing or not pairing.get("access_token"):
            log.info("not paired; waiting")
            await asyncio.sleep(10)
            return
        problem = config.pairing_problem(pairing)
        if problem is not None:
            log.warning("%s; waiting", problem)
            await asyncio.sleep(10)
            return
        ident = identity.load_or_create()
        node_id = ident.paired_node_id(pairing)
        if node_id is None:
            log.warning("identity does not match the saved pairing; waiting")
            await asyncio.sleep(10)
            return
        owner = config.pairing_owner(pairing)
        api = muse_api.api_root(pairing.get("api_url_v2", ""))
        vms, status = await asyncio.to_thread(
            muse_api.fetch_vms_with_status, pairing["access_token"], api)
        if status != 200 or not vms:
            log.warning("VM lookup failed (status %s); retrying", status)
            await asyncio.sleep(10)
            return
        vm = select_vm(vms, pairing.get("preferred_vm_id"))
        if vm is None:
            log.warning("no VM to connect to; retrying")
            await asyncio.sleep(10)
            return
        session = LinkSession(
            noise_host=server_hosts.noise_host(pairing.get("noise_host")),
            vm_id=muse_api.vm_session_id(vm),
            vm_auth_token=vm["vm_auth_token"],
            register_device=False,
            device=DeviceDescription(node_id, "Desk companion", musegadget.__version__, {}),
            run_command=lambda *unused: {"ok": False, "error": "unsupported command"},
            owner_guard=lambda: config.pairing_is(owner),
        )
        self.session = session
        stop = asyncio.Event()
        run_task = asyncio.ensure_future(session.run(stop))
        sub_task = None
        try:
            await session.wait_transport_ready(30)
            STATE.connected = True
            log.info("companion session ready (vm %s)", muse_api.vm_session_id(vm))
            sub_task = asyncio.ensure_future(self.subscribe_loop(session))
            done, _ = await asyncio.wait({run_task, sub_task}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if exc is not None:
                    log.warning("session component ended: %s: %s", type(exc).__name__, exc)
        finally:
            STATE.connected = False
            stop.set()
            for task in (sub_task, run_task):
                if task is None:
                    continue
                try:
                    await asyncio.wait_for(task, 3)
                except Exception:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if self.turn is not None:
                self.finish_turn(force_error="connection lost")

    async def subscribe_loop(self, session):
        async for event in session.subscribe_chat(CHAT_ID):
            self.on_event(event)

    def on_event(self, event):
        name = event.get("event")
        if name:
            log.info("chat event: %s", name)
        turn = self.turn
        if turn is None:
            return
        self.turn_events.append(event)
        try:
            out = turn.feed(event)
        except ValueError as exc:
            log.warning("turn feed failed: %s", exc)
            return
        for item in out:
            self.emit(item)

    def emit(self, item):
        if isinstance(item, Reply):
            # Two freshness signals, because one is not enough. The
            # page_session tag says which page load started the turn that
            # produced this event -- but freshness is really a property of
            # the MESSAGE, not the turn: a turn can yield a reply whose
            # message an earlier turn already completed (chat-stream
            # replay reaching an unscoped turn, which retires no IDs).
            # The replayed flag carries that per-message fact; the page
            # speaks only replies that are done, unreplayed, and its own.
            mid = item.message_id
            replayed = bool(mid) and mid in self.completed_reply_ids \
                and mid not in self.turn_reply_ids
            if item.done and mid:
                self.turn_reply_ids.add(mid)
            if replayed:
                log.info("reply %s re-emitted after completing in an "
                         "earlier turn; marking replayed", mid)
            broadcast({"type": "reply", "message_id": mid,
                       "text": item.text, "done": item.done,
                       "replayed": replayed,
                       "page_session": self.turn_page_session})
        elif isinstance(item, AgentStatus):
            broadcast({"type": "status", "activity": item.activity_code,
                       "text": item.activity_text})
        elif isinstance(item, TaskFinished):
            broadcast({"type": "task_finished"})

    def _open_turn(self, page_session):
        """Create the turn before the SDK call, so events that arrive while
        the call is in flight are collected and fed, exactly as the original
        text path behaved."""
        self.turn = MuseTurn(CHAT_ID, owns_chat=True, replay_scope=self.scope)
        self.turn_events = []
        self.turn_started = time.monotonic()
        self.turn_page_session = page_session
        self.turn_reply_ids = set()
        return self.turn

    def _retire_quietly(self):
        """Retire the open turn's IDs into the replay scope on error paths
        that drop the turn; skipping this leaves its messages eligible to
        be re-emitted as fresh by a later turn."""
        if self.turn is not None:
            try:
                self.turn.retire()
            except Exception:
                pass

    def _bind_turn(self, resp):
        """Acknowledge a send_chat/send_voice result into the open turn."""
        turn = self.turn
        try:
            held = turn.acknowledge(acknowledgement(resp))
        except ValueError as exc:
            # The dedicated-chat acknowledgement did not confirm the thread;
            # fall back to an unscoped turn over the same events.
            log.warning("owns_chat acknowledge failed (%s); retrying unscoped", exc)
            turn = MuseTurn(CHAT_ID, owns_chat=False)
            self.turn = turn
            for event in self.turn_events:
                try:
                    turn.feed(event)
                except ValueError:
                    pass
            held = turn.acknowledge(acknowledgement(resp))
        for item in held:
            self.emit(item)
        asyncio.ensure_future(self.watch_turn(turn))

    async def send(self, text, page_session=None):
        session = self.session
        if session is None or not STATE.connected:
            broadcast({"type": "error", "error": "not connected",
                       "page_session": page_session})
            set_busy(False)
            return
        self._open_turn(page_session)
        try:
            resp = await session.send_chat(text, CHAT_ID,
                                           output_modality=MODALITY, device=DEVICE_HINT)
        except Exception as exc:
            log.warning("send_chat failed: %s: %s", type(exc).__name__, exc)
            self._retire_quietly()
            self.turn = None
            broadcast({"type": "error", "error": "send failed",
                       "page_session": page_session})
            set_busy(False)
            return
        self._bind_turn(resp)

    async def send_voice_note(self, wav_bytes, page_session=None):
        session = self.session
        if session is None or not STATE.connected:
            broadcast({"type": "error", "error": "not connected",
                       "page_session": page_session})
            set_busy(False)
            return
        self._open_turn(page_session)
        try:
            resp = await session.send_voice(wav_bytes, CHAT_ID,
                                            output_modality=MODALITY,
                                            device=DEVICE_HINT)
        except Exception as exc:
            log.warning("send_voice failed: %s: %s", type(exc).__name__, exc)
            self._retire_quietly()
            self.turn = None
            broadcast({"type": "error", "error": "voice send failed",
                       "page_session": page_session})
            set_busy(False)
            return
        log.info("voice note accepted (%d bytes wav)", len(wav_bytes))
        self._bind_turn(resp)

    async def watch_turn(self, turn):
        try:
            while self.turn is turn:
                now = time.monotonic()
                if turn.settled(now) or turn.complete(now):
                    break
                if now - self.turn_started > TURN_TIMEOUT_S:
                    log.warning("turn timed out")
                    break
                await asyncio.sleep(0.4)
        finally:
            if self.turn is turn:
                self.finish_turn()

    def finish_turn(self, force_error=None):
        turn = self.turn
        if turn is None:
            set_busy(False)
            return
        replies = [{"message_id": r.message_id, "text": r.text}
                   for r in turn.replies.values()]
        self.completed_reply_ids.update(self.turn_reply_ids)
        self.completed_reply_ids.update(
            r["message_id"] for r in replies if r["message_id"])
        if len(self.completed_reply_ids) > 1024:
            self.completed_reply_ids = set(self.turn_reply_ids)
        payload = {"type": "turn_done", "replies": replies,
                   "page_session": self.turn_page_session}
        if force_error:
            payload["error"] = force_error
        broadcast(payload)
        try:
            turn.retire()
        except Exception:
            pass
        self.turn = None
        self.turn_page_session = None
        set_busy(False)

    async def fetch_tts(self, message_id):
        with STATE.tts_lock:
            hit = STATE.tts_cache.get(message_id)
        if hit is not None:
            return hit
        session = self.session
        if session is None or not STATE.connected:
            raise ConnectionError("not connected")
        buf = bytearray()
        async for chunk in session.stream_tts(message_id):
            buf += chunk
            if len(buf) > MAX_TTS_BYTES:
                raise ValueError("tts audio too large")
        if not buf:
            raise ValueError("empty tts audio")
        data = bytes(buf)
        with STATE.tts_lock:
            if len(STATE.tts_cache) > 24:
                STATE.tts_cache.clear()
            STATE.tts_cache[message_id] = data
        return data


GADGET = Gadget()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Companion/0.1"

    def log_message(self, fmt, *args):
        log.info("http: " + fmt, *args)

    def _json(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _serve_file(self, path, ctype, extra_headers=None):
        try:
            size = path.stat().st_size
        except OSError:
            self._json(404, {"ok": False, "error": "not found"})
            return
        start, end, status = 0, size - 1, 200
        range_header = self.headers.get("Range")
        if range_header:
            match = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if match:
                if match.group(1):
                    start = int(match.group(1))
                if match.group(2):
                    end = int(match.group(2))
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(path, "rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        route = urlparse(self.path).path
        if route == "/" or route == "/index.html":
            # no-store on the page itself, always: a home-screen shortcut
            # on iOS 15 pins cached HTML hard, and a stale page is not a
            # cosmetic problem here -- the round-1 page has no freshness
            # gate and speaks old replies in the iOS voice. The user must
            # always get the current build; the stamp in the status line
            # shows which build is actually running.
            self._serve_file(BASE / "index.html", "text/html; charset=utf-8",
                             {"Cache-Control": "no-store",
                              "Pragma": "no-cache", "Expires": "0"})
        elif route == "/assets/idle.mp4":
            self._serve_file(BASE / "assets" / "idle.mp4", "video/mp4")
        elif route == "/assets/poster.webp":
            self._serve_file(BASE / "assets" / "poster.webp", "image/webp")
        elif route == "/ca.crt":
            self._serve_file(CA_CERT, "application/x-x509-ca-cert")
        elif route == "/events":
            self._events()
        elif route == "/health":
            self._json(200, {"ok": True, "connected": STATE.connected,
                             "busy": is_busy(), "chat_id": CHAT_ID,
                             "build": BUILD_STAMP})
        elif route.startswith("/tts/"):
            self._tts(route[len("/tts/"):])
        else:
            self._json(404, {"ok": False, "error": "not found"})

    def do_HEAD(self):
        self.do_GET()

    def _events(self):
        query = parse_qs(urlparse(self.path).query)
        page_session = (query.get("ps") or [None])[0]
        log.info("events client connected (ps=%s)", page_session)
        q = queue.Queue(maxsize=200)
        with STATE.clients_lock:
            STATE.clients.add(q)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b": companion events\n\n")
            # Echo the page session back so the page can confirm the
            # server sees the same session id it stamps events with, and
            # log mismatches when they happen.
            hello = json.dumps({"type": "hello",
                                "page_session": page_session,
                                "build": BUILD_STAMP})
            self.wfile.write(("data: " + hello + "\n\n").encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    line = q.get(timeout=15)
                    self.wfile.write(("data: " + line + "\n\n").encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with STATE.clients_lock:
                STATE.clients.discard(q)

    def _tts(self, message_id):
        if not message_id or "/" in message_id:
            self._json(400, {"ok": False, "error": "bad message id"})
            return
        future = asyncio.run_coroutine_threadsafe(GADGET.fetch_tts(message_id), STATE.loop)
        try:
            data = future.result(timeout=60)
        except Exception as exc:
            log.warning("tts fetch failed for %s: %s: %s", message_id, type(exc).__name__, exc)
            self._json(502, {"ok": False, "error": "tts unavailable"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _client_log(self):
        """The page beacons its speak/skip decisions here so a voice
        complaint can be traced in the server journal after the fact."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 4096:
            self._json(400, {"ok": False, "error": "bad log body"})
            return
        raw = self.rfile.read(length)
        try:
            entry = json.loads(raw.decode("utf-8"))
        except ValueError:
            self._json(400, {"ok": False, "error": "bad json"})
            return
        log.info("page-log: %s", json.dumps(entry)[:600])
        self._json(200, {"ok": True})

    def do_POST(self):
        route = urlparse(self.path).path
        if route == "/log":
            self._client_log()
            return
        if route == "/voice":
            self._voice()
            return
        if route != "/send":
            self._json(404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            self._json(400, {"ok": False, "error": "bad json"})
            return
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            self._json(400, {"ok": False, "error": "empty message"})
            return
        text = text.strip()
        if len(text) > 2000:
            self._json(400, {"ok": False, "error": "message too long"})
            return
        page_session = body.get("page_session")
        if not isinstance(page_session, str) or not page_session:
            page_session = None
        if not STATE.connected:
            self._json(503, {"ok": False, "error": "not connected"})
            return
        if is_busy():
            self._json(409, {"ok": False, "error": "busy"})
            return
        set_busy(True)
        asyncio.run_coroutine_threadsafe(GADGET.send(text, page_session), STATE.loop)
        self._json(200, {"ok": True})

    def _voice(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._json(400, {"ok": False, "error": "empty upload"})
            return
        if length > MAX_VOICE_UPLOAD:
            self._json(413, {"ok": False, "error": "recording too large"})
            return
        raw = self.rfile.read(length)
        if len(raw) != length:
            self._json(400, {"ok": False, "error": "short upload"})
            return
        if not STATE.connected:
            self._json(503, {"ok": False, "error": "not connected"})
            return
        if is_busy():
            self._json(409, {"ok": False, "error": "busy"})
            return
        mime = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext = {"audio/mp4": ".mp4", "audio/x-m4a": ".m4a", "audio/webm": ".webm",
               "audio/ogg": ".ogg", "audio/wav": ".wav", "audio/x-wav": ".wav",
               "audio/mpeg": ".mp3"}.get(mime, ".bin")
        page_session = self.headers.get("X-Page-Session") or None
        try:
            wav = convert_to_wav(raw, ext)
        except Exception as exc:
            log.warning("voice convert failed (%s, %d bytes): %s",
                        mime or "?", length, exc)
            self._json(422, {"ok": False, "error": "could not decode recording"})
            return
        if len(wav) > MAX_VOICE_WAV:
            self._json(413, {"ok": False, "error": "recording too long"})
            return
        log.info("voice upload: %s %d bytes -> wav %d bytes", mime or "?", length, len(wav))
        set_busy(True)
        asyncio.run_coroutine_threadsafe(
            GADGET.send_voice_note(wav, page_session), STATE.loop)
        self._json(200, {"ok": True})


def convert_to_wav(raw, ext):
    """Transcode a recorder clip to the 16 kHz mono WAV send_voice wants."""
    with tempfile.TemporaryDirectory(prefix="companion-voice-") as tmp:
        src = os.path.join(tmp, "in" + ext)
        dst = os.path.join(tmp, "out.wav")
        with open(src, "wb") as handle:
            handle.write(raw)
        proc = subprocess.run(
            [FFMPEG, "-y", "-v", "error", "-i", src,
             "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", dst],
            capture_output=True, timeout=30)
        if proc.returncode != 0:
            raise ValueError("ffmpeg: " + proc.stderr.decode("utf-8", "replace")[:200])
        with open(dst, "rb") as handle:
            return handle.read()


def main():
    tls.client_context()  # fail early on a broken trust store, like the CLI does
    loop = asyncio.new_event_loop()
    STATE.loop = loop

    def loop_thread():
        asyncio.set_event_loop(loop)
        loop.create_task(GADGET.run_forever())
        loop.run_forever()

    threading.Thread(target=loop_thread, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("companion server listening on http://0.0.0.0:%d, chat %s", PORT, CHAT_ID)
    if TLS_CERT.exists() and TLS_KEY.exists():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(TLS_CERT), str(TLS_KEY))
        secure = ThreadingHTTPServer(("0.0.0.0", HTTPS_PORT), Handler)
        secure.socket = context.wrap_socket(secure.socket, server_side=True)
        threading.Thread(target=secure.serve_forever, daemon=True).start()
        log.info("companion server listening on https://0.0.0.0:%d", HTTPS_PORT)
    else:
        log.warning("no TLS cert in %s; HTTPS disabled, HTTP only", TLS_CERT.parent)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
