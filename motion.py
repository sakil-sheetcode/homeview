"""Motion detection, clips with sound, and text-only phone alerts through ntfy.sh."""
import collections
import datetime
import json
import logging
import queue
import re
import secrets
import shutil
import threading
import time
import urllib.request
from fractions import Fraction

import av
import cv2
import numpy as np

log = logging.getLogger("camera")
MEDIA_NAME = re.compile(r"\d{8}-\d{6}\.(mp4|jpg)")
# Share of the picture that must change
CLOCK_TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
SENSITIVITY = {"low": 0.03, "medium": 0.01, "high": 0.004}
SOUND_RATE = 48000
LIGHT_CHANGE = 0.6  # more than this is a light switching, not a person
MIN_FREE_BYTES = 2 * 1024**3
DEFAULTS = {
    "arm_delay": 30,  # seconds to leave the room after turning motion on
    "warmup": 5,
    "clip_before": 3,
    "clip_after": 8,
    "clip_max": 60,
    "alert_cooldown": 120,
    "keep_days": 14,
    "keep_gb": 5,
    "ntfy_server": "https://ntfy.sh",
}


def in_schedule(state, now):
    """Days are Monday=0. An overnight period belongs to the day it starts on."""
    start, end, clock = state["start"], state["end"], f"{now:%H:%M}"
    today, yesterday = now.weekday(), (now.weekday() - 1) % 7
    if start < end:
        return today in state["days"] and start <= clock < end
    return (today in state["days"] and clock >= start) or (yesterday in state["days"] and clock < end)


def next_start(state, now):
    hour, minute = map(int, state["start"].split(":"))
    for ahead in range(8):
        start = (now + datetime.timedelta(days=ahead)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if start > now and start.weekday() in state["days"]:
            return f"{start:%Y-%m-%dT%H:%M}"


class Detector:
    def __init__(self, warmup):
        self.warmup = warmup
        self.background = None
        self.quiet_until = 0.0
        self.streak = 0

    def moving(self, jpeg, threshold, now):
        gray = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_REDUCED_GRAYSCALE_4)
        gray = cv2.GaussianBlur(gray, (9, 9), 0)
        if self.background is None:
            self.background = gray.astype(np.float32)
            self.quiet_until = now + self.warmup
            return False
        changed = float(np.mean(cv2.absdiff(gray, cv2.convertScaleAbs(self.background)) > 22))
        if changed > LIGHT_CHANGE:
            self.background = gray.astype(np.float32)
            self.quiet_until = max(self.quiet_until, now + 2)
        else:
            cv2.accumulateWeighted(gray, self.background, 0.05)
        self.streak = self.streak + 1 if changed > threshold and now >= self.quiet_until else 0
        return self.streak >= 3


class Clip:
    """Encodes H.264 and AAC on its own thread, so video capture never waits."""

    def __init__(self, folder, frames, fps, on_done, sound=None):
        self.started = frames[-1][0]
        stamp = datetime.datetime.now()
        while (folder / f"{stamp:%Y%m%d-%H%M%S}.jpg").exists():
            stamp += datetime.timedelta(seconds=1)
        self.path = folder / f"{stamp:%Y%m%d-%H%M%S}.mp4"
        self.path.with_suffix(".jpg").write_bytes(frames[-1][1])
        self.queue = queue.Queue(maxsize=2000)
        self.fps = fps
        self.on_done = on_done
        self.first = frames[0][0]
        self.has_sound = sound is not None
        for frame in frames:
            self.add(*frame)
        for piece in sound or ():
            self.add(*piece)
        self.thread = threading.Thread(target=self._run)
        self.thread.start()

    def add(self, when, data):
        """data is a JPEG picture (bytes) or a piece of sound (array)."""
        try:
            self.queue.put_nowait((when, data))
        except queue.Full:
            pass  # a dropped frame is better than growing without limit

    def finish(self):
        self.queue.put(None)

    def _encode_sound(self, stream, written, when, samples):
        """Returns packets and the new length. Silence fills gaps, so sound matches the picture."""
        start = round((when - self.first) * SOUND_RATE)
        if start < 0 and not written:
            return [], written  # from before the first picture
        if start - written > SOUND_RATE // 5 or (not written and start):
            samples = np.concatenate([np.zeros(start - written, np.int16), samples])
        frame = av.AudioFrame.from_ndarray(np.ascontiguousarray(samples)[None], format="s16", layout="mono")
        frame.sample_rate = SOUND_RATE
        frame.pts = written
        frame.time_base = Fraction(1, SOUND_RATE)
        return stream.encode(frame), written + len(samples)

    def _run(self):
        part = self.path.with_suffix(".part")
        try:
            with av.open(str(part), "w", format="mp4", options={"movflags": "faststart"}) as output:
                stream = sound = None
                written = 0
                last_pts = -1
                while (item := self.queue.get()) is not None:
                    when, jpeg = item
                    if isinstance(jpeg, np.ndarray):
                        if sound is not None:
                            packets, written = self._encode_sound(sound, written, when, jpeg)
                            output.mux(packets)
                        continue
                    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                    image = np.ascontiguousarray(image[: image.shape[0] // 2 * 2, : image.shape[1] // 2 * 2])
                    if stream is None:
                        stream = output.add_stream("libx264", rate=self.fps, options={"preset": "veryfast", "crf": "27"})
                        stream.height, stream.width = image.shape[:2]
                        stream.pix_fmt = "yuv420p"
                        stream.codec_context.time_base = Fraction(1, 1000)
                        if self.has_sound:
                            sound = output.add_stream("aac", rate=SOUND_RATE, layout="mono")
                            sound.bit_rate = 96000
                    frame = av.VideoFrame.from_ndarray(image, format="bgr24")
                    frame.pts = last_pts = max(last_pts + 1, int((when - self.first) * 1000))
                    frame.time_base = Fraction(1, 1000)
                    output.mux(stream.encode(frame))
                if stream is not None:
                    output.mux(stream.encode())
                if written:
                    output.mux(sound.encode())
            part.replace(self.path)
            log.info("Clip saved")
        except Exception:
            log.exception("Could not save clip")
            part.unlink(missing_ok=True)
        self.on_done()


class Guard:
    """Watches the camera while motion detection is on."""

    def __init__(self, camera, config, folder, microphone=None):
        self.camera = camera
        self.microphone = microphone
        self.heard = collections.deque(maxlen=500)  # sound not yet handled, at most 10 s
        self.config = DEFAULTS | config
        self.media = folder / "media"
        self.media.mkdir(parents=True, exist_ok=True)
        for leftover in self.media.glob("*.part"):
            leftover.unlink()
        self.state_path = folder / "state.json"
        self.state = {
            "mode": "off", "start": "22:00", "end": "06:00", "days": list(range(7)),
            "sound": False, "alerts": False, "sensitivity": "medium", "topic": "",
        }
        if self.state_path.exists():
            try:
                saved = json.loads(self.state_path.read_text("utf-8"))
                if saved.pop("motion", False):  # written before schedules existed
                    saved.setdefault("mode", "on")
                self.state |= saved
            except ValueError:
                log.error("state.json is damaged; motion detection is off")
        self.now = datetime.datetime.now
        self.last_cleanup = 0.0
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.armed_at = 0.0
        self.last_alert = float("-inf")
        self.status = "off"
        self.alert_error = ""

    def start(self):
        self.save()
        self.cleanup()
        threading.Thread(target=self._loop, daemon=True).start()
        log.info("Motion engine ready, motion detection %s", self.state["mode"])

    def active(self):
        state = self.state
        return state["mode"] == "on" or (state["mode"] == "schedule" and in_schedule(state, self.now()))

    def save(self):
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state), "utf-8")
        temporary.replace(self.state_path)

    def update(self, changes):
        with self.lock:
            for key in ("alerts", "sound"):
                if not isinstance(changes.get(key, False), bool):
                    raise ValueError(key)
            if changes.get("mode", "off") not in ("off", "on", "schedule"):
                raise ValueError("mode")
            for key in ("start", "end"):
                if not CLOCK_TIME.fullmatch(changes.get(key, "00:00")):
                    raise ValueError(key)
            days = changes.get("days", [0])
            if not isinstance(days, list) or not days or any(type(d) is not int or not 0 <= d <= 6 for d in days):
                raise ValueError("days")
            if changes.get("sensitivity", "medium") not in SENSITIVITY:
                raise ValueError("sensitivity")
            was_active = self.active()
            allowed = ("mode", "start", "end", "days", "sound", "alerts", "sensitivity")
            self.state = self.state | {k: changes[k] for k in allowed if k in changes}
            if self.active() and not was_active:  # time to leave the room
                self.armed_at = time.monotonic() + self.config["arm_delay"]
            if self.state["alerts"] and not self.state["topic"]:
                self.state["topic"] = "cam-" + secrets.token_hex(12)
            self.save()
        log.info("Motion %s, alerts %s", self.state["mode"], "on" if self.state["alerts"] else "off")
        self.wake.set()

    def info(self):
        wait = max(0, round(self.armed_at - time.monotonic())) if self.active() else 0
        following = next_start(self.state, self.now()) if self.state["mode"] == "schedule" else None
        return self.state | {"next_start": following, "status": self.status, "starts_in": wait, "alert_error": self.alert_error}

    def recordings(self):
        items = []
        for photo in sorted(self.media.glob("*.jpg"), reverse=True):
            if MEDIA_NAME.fullmatch(photo.name):
                clip = photo.with_suffix(".mp4")
                items.append({"id": photo.stem, "size": clip.stat().st_size if clip.exists() else 0})
        return items

    def delete(self, stem):
        for suffix in (".mp4", ".jpg"):
            (self.media / (stem + suffix)).unlink(missing_ok=True)

    def cleanup(self):
        """Delete the oldest clips past the age or size limit."""
        try:
            total = 0
            oldest = time.time() - self.config["keep_days"] * 86400
            for item in self.recordings():
                total += item["size"]
                photo = self.media / (item["id"] + ".jpg")
                if photo.stat().st_mtime < oldest or total > self.config["keep_gb"] * 1024**3:
                    self.delete(item["id"])
        except OSError:
            log.exception("Cleanup failed")

    def send_alert(self, title, text):
        """Text only: no picture, address or name goes to the alert service."""
        try:
            request = urllib.request.Request(
                f"{self.config['ntfy_server']}/{self.state['topic']}", data=text.encode(),
                headers={"Title": title, "Priority": "high"})
            with urllib.request.urlopen(request, timeout=15):
                self.alert_error = ""
        except Exception as exc:
            log.warning("Alert failed: %s", exc)
            self.alert_error = "The last alert could not be sent."
        return not self.alert_error

    def _loop(self):
        while True:
            self.wake.clear()
            delay = 3600
            if self.active():
                delay = self.armed_at - time.monotonic()
                if delay <= 0:
                    try:
                        self._watch()
                        delay = 0
                    except Exception as exc:
                        log.warning("Motion detection interrupted: %s", exc)
                        self.status = "error"
                        delay = 15
                else:
                    self.status = "starting"
            else:
                self.status = "off" if self.state["mode"] == "off" else "waiting"
                if self.state["mode"] == "schedule":
                    delay = 10  # check the clock again soon
                if time.monotonic() - self.last_cleanup > 3600:
                    self.last_cleanup = time.monotonic()
                    self.cleanup()
            if delay > 0:
                self.wake.wait(delay)

    def _hear(self, when, samples):
        """Runs on the microphone's thread."""
        if samples is None:
            self.hearing = False
        else:
            self.heard.append((when, samples))

    def _tend_microphone(self, now):
        """Follow the Record sound switch, and retry a failed microphone every 15 seconds."""
        wanted = self.state["sound"] and self.microphone is not None
        if wanted and not self.hearing and now >= self.retry_sound:
            self.retry_sound = now + 15
            self.hearing = True
            self.microphone.tap(self._hear)
        elif not wanted and self.hearing:
            self.microphone.untap(self._hear)
            self.hearing = False

    def _watch(self):
        c = self.config
        detector = Detector(c["warmup"])
        recent = collections.deque()
        recent_sound = collections.deque()
        self.heard.clear()
        self.hearing = False
        self.retry_sound = 0.0
        clip = None
        last_id, last_motion = -1, 0.0
        self.camera.acquire()
        try:
            while self.active():
                last_id, jpeg, error = self.camera.next_frame(last_id)
                if error:
                    raise RuntimeError(error)
                self.status = "recording" if clip else "watching"
                now = time.monotonic()
                recent.append((now, jpeg))
                while recent[0][0] < now - c["clip_before"]:
                    recent.popleft()
                self._tend_microphone(now)
                while self.heard:
                    piece = self.heard.popleft()
                    recent_sound.append(piece)
                    if clip:
                        clip.add(*piece)
                while recent_sound and recent_sound[0][0] < recent[0][0]:
                    recent_sound.popleft()
                if detector.moving(jpeg, SENSITIVITY[self.state["sensitivity"]], now):
                    last_motion = now
                    if clip is None:
                        log.info("Motion detected")
                        if shutil.disk_usage(self.media).free > MIN_FREE_BYTES:
                            clip = Clip(self.media, list(recent), c["fps"], self.cleanup,
                                        list(recent_sound) if self.state["sound"] else None)
                        else:
                            log.warning("Low disk space: not recording")
                        if self.state["alerts"] and now - self.last_alert > c["alert_cooldown"]:
                            self.last_alert = now
                            text = f"Movement seen at {datetime.datetime.now():%H:%M}."
                            threading.Thread(target=self.send_alert, args=("Motion detected", text), daemon=True).start()
                elif clip:
                    clip.add(now, jpeg)
                if clip and last_motion == now and clip.started != now:
                    clip.add(now, jpeg)
                if clip and (now - last_motion > c["clip_after"] or now - clip.started > c["clip_max"]):
                    clip.finish()
                    clip = None
                    recent.clear()
                    recent_sound.clear()
        finally:
            if clip:
                clip.finish()
            self.camera.release()
            if self.microphone:
                self.microphone.untap(self._hear)
            self.hearing = False
