"""Private webcam viewer. The camera is open only while someone is watching
or motion detection is on."""
import asyncio
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import cv2
from aiohttp import WSMsgType, web

from audio import Microphone
from motion import MEDIA_NAME, Guard

BASE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("HOMEVIEW_CONFIG", BASE / "config.json"))
DEFAULTS = {
    "host": "127.0.0.1",  # keep local: Tailscale Serve provides phone access
    "port": 8088,
    "camera_index": 0,
    "width": 1920,
    "height": 1080,
    "fps": 15,
    "jpeg_quality": 75,
    "microphone": "",  # part of its name; empty uses the first one found
}
# What each viewer can pick: picture height, frames per second, JPEG quality.
# None means the value from the settings above.
QUALITIES = {
    "data": (360, 5, 60),
    "standard": (720, None, None),
    "full": (None, None, None),
}
COOKIE = "camera_session"
SESSION_SECONDS = 30 * 24 * 3600
ACK_TIMEOUT = 10  # drop phones that vanish, so the camera turns off
STOP_DELAY = 3  # avoids restarting the camera on a quick page refresh
MAX_FAILURES = 5
LOCK_SECONDS = 60
PAGES = {"/": "index.html", "/login": "login.html", "/events": "events.html"}
log = logging.getLogger("camera")


def hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()


def make_session(secret):
    expires = str(int(time.time()) + SESSION_SECONDS)
    return f"{expires}.{hmac.new(secret.encode(), expires.encode(), 'sha256').hexdigest()}"


def valid_session(secret, token):
    expires, _, signature = token.partition(".")
    expected = hmac.new(secret.encode(), expires.encode(), "sha256").hexdigest()
    return hmac.compare_digest(signature.encode(), expected.encode()) and int(expires) > time.time()


class Camera:
    """Shares one capture thread between all viewers."""

    def __init__(self, config):
        self.config = config
        self.cond = threading.Condition()
        self.viewers = 0
        self.last_left = 0.0
        self.running = False
        self.frame = None  # full-size image, encoded only when someone needs it
        self.frame_id = 0
        self.encoded = {}
        self.encode_lock = threading.Lock()
        self.error = None

    def acquire(self):
        with self.cond:
            self.viewers += 1
            if not self.running:
                self.running = True
                self.frame = None
                self.error = None
                threading.Thread(target=self._run, daemon=True).start()

    def release(self):
        with self.cond:
            self.viewers -= 1
            self.last_left = time.monotonic()

    def _encode(self, frame_id, image, quality):
        """Viewers on the same quality share one encoded picture."""
        height, _, jpeg_quality = QUALITIES[quality]
        with self.encode_lock:
            cached = self.encoded.get(quality)
            if cached and cached[0] == frame_id:
                return cached[1]
            if height and image.shape[0] > height:
                width = round(image.shape[1] * height / image.shape[0] / 2) * 2
                image = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
            options = [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality or self.config["jpeg_quality"]]
            jpeg = cv2.imencode(".jpg", image, options)[1].tobytes()
            self.encoded[quality] = (frame_id, jpeg)
            return jpeg

    def next_frame(self, last_id, quality="full", timeout=15):
        """Block until a frame newer than last_id. Returns (id, jpeg, error)."""
        with self.cond:
            ready = self.cond.wait_for(
                lambda: not self.running or (self.frame is not None and self.frame_id != last_id),
                timeout,
            )
            if not ready:
                return last_id, None, "The camera is not responding."
            if not self.running:
                return last_id, None, self.error or "The camera stopped."
            frame_id, image = self.frame_id, self.frame
        return frame_id, self._encode(frame_id, image, quality), None

    def _run(self):
        capture = None
        error = None
        try:
            c = self.config
            capture = cv2.VideoCapture(c["camera_index"], cv2.CAP_DSHOW)
            if not capture.isOpened():
                raise RuntimeError("Could not open the camera. Another app may be using it.")
            capture.set(cv2.CAP_PROP_FRAME_WIDTH, c["width"])
            capture.set(cv2.CAP_PROP_FRAME_HEIGHT, c["height"])
            # Must come after the size, which resets the format to slow uncompressed video.
            capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            log.info("Camera on")
            interval = 1 / c["fps"]
            next_due = 0.0
            failures = 0
            while True:
                with self.cond:
                    if not self.viewers and time.monotonic() - self.last_left > STOP_DELAY:
                        self.running = False
                        break
                ok, image = capture.read()
                if not ok:
                    failures += 1
                    if failures >= 30:
                        raise RuntimeError("The camera stopped sending video. Check it is plugged in and not in use.")
                    time.sleep(0.05)
                    continue
                failures = 0
                now = time.monotonic()
                if now < next_due:
                    continue
                next_due = max(next_due + interval, now)  # keeps the average rate right
                with self.cond:
                    self.frame = image
                    self.frame_id += 1
                    self.cond.notify_all()
        except Exception as exc:
            log.exception("Camera error")
            error = str(exc) if isinstance(exc, RuntimeError) else "Camera error. See logs/camera.log."
        finally:
            if capture is not None:
                capture.release()
            log.info("Camera off")
            with self.cond:
                self.error = error
                self.running = False
                self.frame = None
                self.cond.notify_all()
            with self.encode_lock:
                self.encoded.clear()


@web.middleware
async def security(request, handler):
    origin = request.headers.get("Origin")
    if request.method not in ("GET", "HEAD") and origin and urlsplit(origin).netloc != request.host:
        raise web.HTTPForbidden()
    public = request.path in ("/login", "/manifest.json")
    try:
        signed_in = valid_session(request.app["config"]["session_secret"], request.cookies.get(COOKIE, ""))
    except ValueError:
        signed_in = False
    if not public and not signed_in:
        if request.path in PAGES:
            raise web.HTTPFound("/login")
        raise web.HTTPUnauthorized()
    response = await handler(request)
    if not response.prepared:
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.update({
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        })
    return response


async def page(request):
    return web.FileResponse(BASE / "static" / PAGES[request.path])


async def manifest(request):
    return web.json_response({
        "name": "HomeView", "short_name": "Camera", "start_url": "/",
        "display": "standalone", "background_color": "#101214", "theme_color": "#101214",
    })


async def login(request):
    app = request.app
    state = app["login_state"]
    if time.monotonic() < state["locked_until"]:
        return web.json_response({"error": "Too many attempts. Wait a minute."}, status=429)
    password = str((await request.post()).get("password", ""))[:1024]
    # The lock runs attempts one at a time, so parallel guesses can't skip the limit.
    async with state["lock"]:
        if time.monotonic() < state["locked_until"]:
            return web.json_response({"error": "Too many attempts. Wait a minute."}, status=429)
        digest = await asyncio.to_thread(hash_password, password, app["config"]["salt"])
        if not hmac.compare_digest(digest, app["config"]["password_hash"]):
            state["failures"] += 1
            log.warning("Failed login")
            if state["failures"] >= MAX_FAILURES:
                state.update(failures=0, locked_until=time.monotonic() + LOCK_SECONDS)
            return web.json_response({"error": "Wrong password."}, status=401)
        state["failures"] = 0
    log.info("Successful login")
    response = web.json_response({"ok": True})
    response.set_cookie(
        COOKIE, make_session(app["config"]["session_secret"]), max_age=SESSION_SECONDS,
        httponly=True, samesite="Strict",
        secure=request.headers.get("X-Forwarded-Proto") == "https",
    )
    return response


async def logout(request):
    response = web.json_response({"ok": True})
    response.del_cookie(COOKIE)
    return response


def require_same_origin(request):
    if urlsplit(request.headers.get("Origin", "")).netloc != request.host:
        raise web.HTTPForbidden()


async def listen(request):
    """Send live sound until the phone stops or disappears."""
    require_same_origin(request)
    microphone = request.app["microphone"]
    ws = web.WebSocketResponse(max_msg_size=1024, heartbeat=ACK_TIMEOUT)
    await ws.prepare(request)
    packets = microphone.add()
    log.info("Listener connected")

    async def send():
        while True:
            packet = await packets.get()
            if isinstance(packet, str):
                await ws.send_json({"error": packet})
                await ws.close()
                return
            await asyncio.wait_for(ws.send_bytes(packet), ACK_TIMEOUT)

    sender = asyncio.create_task(send())
    receiver = asyncio.create_task(ws.receive())  # finishes when the phone leaves
    try:
        await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        microphone.remove(packets)
        for task in (sender, receiver):
            task.cancel()
        await asyncio.gather(sender, receiver, return_exceptions=True)
        log.info("Listener disconnected")
        await ws.close()
    return ws


async def stream(request):
    """Send a frame, wait for the phone's ack, repeat. Slow links skip frames, not lag."""
    require_same_origin(request)
    camera = request.app["camera"]
    quality = request.query.get("quality")
    if quality not in QUALITIES:
        quality = "standard"
    ws = web.WebSocketResponse(max_msg_size=1024)
    await ws.prepare(request)
    camera.acquire()
    log.info("Viewer connected")
    try:
        last_id = -1
        due = 0.0
        while not ws.closed:
            now = time.monotonic()
            if now < due:
                await asyncio.sleep(due - now)
            fps = QUALITIES[quality][1]
            due = time.monotonic() + 1 / fps if fps else 0.0
            last_id, jpeg, error = await asyncio.to_thread(camera.next_frame, last_id, quality)
            if error:
                await ws.send_json({"error": error})
                break
            await asyncio.wait_for(ws.send_bytes(jpeg), ACK_TIMEOUT)
            ack = await ws.receive(timeout=ACK_TIMEOUT)
            if ack.type != WSMsgType.TEXT:
                break
            if ack.data in QUALITIES:  # the phone names the quality it wants next
                quality = ack.data
    except (asyncio.TimeoutError, ConnectionError):
        pass
    finally:
        camera.release()
        log.info("Viewer disconnected")
        await ws.close()
    return ws


async def get_settings(request):
    return web.json_response(request.app["guard"].info())


async def set_settings(request):
    guard = request.app["guard"]
    try:
        changes = await request.json()
        if not isinstance(changes, dict):
            raise ValueError
        await asyncio.to_thread(guard.update, changes)
    except (ValueError, TypeError):
        raise web.HTTPBadRequest()
    return web.json_response(guard.info())


async def test_alert(request):
    guard = request.app["guard"]
    if not guard.state["alerts"]:
        raise web.HTTPBadRequest()
    ok = await asyncio.to_thread(guard.send_alert, "Test alert", "Camera alerts are working.")
    return web.json_response({"ok": ok})


async def recordings(request):
    return web.json_response(await asyncio.to_thread(request.app["guard"].recordings))


async def media(request):
    name = request.match_info["name"]
    path = request.app["guard"].media / name
    if not MEDIA_NAME.fullmatch(name) or not path.is_file():
        raise web.HTTPNotFound()
    if request.method == "DELETE":
        await asyncio.to_thread(request.app["guard"].delete, path.stem)
        return web.json_response({"ok": True})
    return web.FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})


def create_app(config):
    app = web.Application(middlewares=[security], client_max_size=16 * 1024)
    app["config"] = config
    app["camera"] = Camera(config)
    app["microphone"] = Microphone(config)
    app["guard"] = Guard(app["camera"], config, CONFIG_PATH.parent / "data", app["microphone"])
    app["guard"].start()
    app["login_state"] = {"failures": 0, "locked_until": 0.0, "lock": asyncio.Lock()}
    app.add_routes([
        web.get("/", page), web.get("/login", page), web.post("/login", login),
        web.post("/logout", logout), web.get("/stream", stream), web.get("/listen", listen),
        web.get("/manifest.json", manifest),
        web.get("/events", page), web.get("/settings", get_settings), web.post("/settings", set_settings),
        web.post("/test-alert", test_alert), web.get("/recordings", recordings),
        web.get("/media/{name}", media), web.delete("/media/{name}", media),
    ])
    return app


def main():
    log_dir = CONFIG_PATH.parent / "logs"
    log_dir.mkdir(exist_ok=True)
    handlers = [logging.handlers.RotatingFileHandler(
        log_dir / "camera.log", maxBytes=500_000, backupCount=1, encoding="utf-8")]
    if sys.stderr:  # None under pythonw
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if not CONFIG_PATH.exists():
            sys.exit("No password set. Run setup.ps1 first.")
        config = DEFAULTS | json.loads(CONFIG_PATH.read_text("utf-8"))
        log.info("Listening on http://%s:%s", config["host"], config["port"])
        web.run_app(create_app(config), host=config["host"], port=config["port"], print=None, access_log=None)
    except Exception:
        log.exception("Server stopped")
        sys.exit(1)


if __name__ == "__main__":
    main()
