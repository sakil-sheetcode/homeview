"""Shared microphone for live listening and motion clips. Open only while one needs it."""
import asyncio
import logging
import threading
import time

import av
from av.device import enumerate_input_devices

log = logging.getLogger("camera")
AUDIO_INPUTS = "33D9A762-90C8-11D0-BD43-00A0C911CE86"  # Windows' microphone category
MAX_QUEUE = 25  # half a second; older sound is dropped so it stays live


def find_microphone(wanted):
    """Return the first microphone whose name contains `wanted` (empty matches any)."""
    for device in enumerate_input_devices("dshow"):
        if AUDIO_INPUTS in device.name.upper() and wanted.lower() in device.description.lower():
            return device.name
    raise RuntimeError("No microphone found. Check the camera is plugged in.")


class Microphone:
    """Shares one capture thread: 20 ms Opus packets for listeners, raw sound for clips."""

    def __init__(self, config):
        self.wanted = config["microphone"]
        self.lock = threading.Lock()
        self.listeners = {}
        self.taps = set()
        self.running = False

    def _start(self):
        if not self.running:
            self.running = True
            threading.Thread(target=self._run, daemon=True).start()

    def add(self):
        """Call from the event loop. The queue yields packets, or an error string at the end."""
        packets = asyncio.Queue()
        with self.lock:
            self.listeners[packets] = asyncio.get_running_loop()
            self._start()
        return packets

    def remove(self, packets):
        with self.lock:
            self.listeners.pop(packets, None)

    def tap(self, callback):
        """Call callback(time, 48 kHz mono samples) from the capture thread; (time, None) on a fault."""
        with self.lock:
            self.taps.add(callback)
            self._start()

    def untap(self, callback):
        with self.lock:
            self.taps.discard(callback)

    @staticmethod
    def _put(packets, item):
        while packets.qsize() >= MAX_QUEUE:
            packets.get_nowait()
        packets.put_nowait(item)

    def _send(self, item):
        with self.lock:
            listeners = list(self.listeners.items())
        for packets, loop in listeners:
            try:
                loop.call_soon_threadsafe(self._put, packets, item)
            except RuntimeError:
                pass  # the server is shutting down

    def _run(self):
        source = None
        finished = False  # a new capture may start as soon as running is False
        error = "The microphone stopped."
        try:
            source = av.open("audio=" + find_microphone(self.wanted), format="dshow",
                             options={"audio_buffer_size": "50"})
            log.info("Microphone on")
            resampler = av.AudioResampler(format="s16", layout="mono", rate=48000, frame_size=960)
            encoder = av.CodecContext.create("libopus", "w")
            encoder.sample_rate = 48000
            encoder.layout = "mono"
            encoder.format = "s16"
            encoder.bit_rate = 32000
            for frame in source.decode(audio=0):
                with self.lock:
                    taps, listening = list(self.taps), bool(self.listeners)
                    if not listening and not taps:
                        self.running = False
                        finished = True
                        return
                frame.pts = None
                now = time.monotonic()
                pieces = resampler.resample(frame)
                for number, piece in enumerate(pieces):
                    samples = piece.to_ndarray().ravel()
                    for tap in taps:
                        tap(now - 0.02 * (len(pieces) - number), samples)
                    if listening:
                        for packet in encoder.encode(piece):
                            self._send(bytes(packet))
        except Exception as exc:
            log.exception("Microphone error")
            error = str(exc) if isinstance(exc, RuntimeError) else "Could not use the microphone."
        finally:
            if source is not None:
                source.close()
                log.info("Microphone off")
            with self.lock:
                if not finished:  # ended by a fault, not because everyone left
                    self.running = False
                    failed, self.listeners = self.listeners, {}
                    broken, self.taps = self.taps, set()
                else:
                    failed, broken = {}, ()
            for tap in broken:
                tap(time.monotonic(), None)
            for packets, loop in failed.items():
                try:
                    loop.call_soon_threadsafe(self._put, packets, error)
                except RuntimeError:
                    pass
