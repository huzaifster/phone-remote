"""
Phone as a webcam (PC side).

The phone sends H.264 video. This module decodes it and feeds it to a Windows "virtual
camera", which then shows up as a normal camera in Zoom, Teams, Chrome, OBS and so on.

Needs:   pip install av pyvirtualcam numpy
And on the PC: OBS Studio (free, obsproject.com). pyvirtualcam uses OBS's "OBS Virtual Camera"
device. OBS itself does not have to be open, but its own Virtual Camera must not be running.
"""
import logging
import queue
import threading
import time


class WebcamError(Exception):
    """A problem whose message can be shown to the user as it is."""


def has_keyframe(data: bytes) -> bool:
    """True if this chunk of H.264 video contains a full picture (an IDR frame, NAL type 5)."""
    i = data.find(b"\x00\x00\x01")
    while i != -1 and i + 3 < len(data):
        if (data[i + 3] & 0x1F) == 5:
            return True
        i = data.find(b"\x00\x00\x01", i + 3)
    return False


class Webcam:
    QUEUE_MAX = 60  # about 1 second of 60 fps video. Normally the queue is empty: the worker
    #                 decodes everything that is waiting and shows only the newest picture.
    KEYFRAME_RETRY_SECONDS = 1.0

    def __init__(self):
        self.owner = None  # the websocket of the phone that is using the camera
        self._lock = threading.Lock()
        self._queue: queue.Queue | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lost = threading.Event()  # set when we had to throw video away
        self._rotation = 0
        self._mirror = False
        self._request_keyframe = None

    @property
    def active(self) -> bool:
        return self.owner is not None

    # ----- called from the network side -----
    def start(self, owner, width: int, height: int, fps: int, request_keyframe, rotation: int = 0,
              mirror: bool = False) -> None:
        """Open the virtual camera for this phone. Blocks briefly, so call it from a worker thread."""
        with self._lock:
            if self.owner is not None and self.owner is not owner:
                raise WebcamError("Another phone is already using the camera.")
            self._shutdown_locked()
            try:
                import av
                import numpy as np
                import pyvirtualcam
            except ImportError as e:
                raise WebcamError("Webcam support is missing from this build of Phone Remote.") from e
            try:
                cam = pyvirtualcam.Camera(width=width, height=height, fps=fps,
                                          fmt=pyvirtualcam.PixelFormat.RGB)
            except Exception as e:
                logging.exception("Could not open the virtual camera")
                raise WebcamError(
                    f"Couldn't start the PC's virtual camera ({e}). Install OBS Studio (free, from "
                    "obsproject.com) and make sure OBS's own Virtual Camera is not running, then try again."
                ) from e
            self.owner = owner
            self._rotation = 180 if rotation == 180 else 0
            self._mirror = bool(mirror)
            self._request_keyframe = request_keyframe
            self._queue = queue.Queue(maxsize=self.QUEUE_MAX)
            self._stop = threading.Event()
            self._lost = threading.Event()
            self._thread = threading.Thread(
                target=self._run, args=(cam, av, np, self._queue, self._stop, self._lost, width, height),
                name="phone-webcam", daemon=True)
            self._thread.start()

    def feed(self, owner, data: bytes) -> None:
        """One encoded video frame from the phone. Never blocks."""
        q = self._queue
        if owner is not self.owner or q is None:
            return
        try:
            q.put_nowait(data)
        except queue.Full:
            while True:  # we are behind: drop everything and wait for the next full picture
                try:
                    q.get_nowait()
                except queue.Empty:
                    break
            self._lost.set()

    def set_rotation(self, owner, degrees: int) -> None:
        if owner is self.owner:
            self._rotation = 180 if degrees == 180 else 0

    def set_mirror(self, owner, mirror: bool) -> None:
        """Flip the picture left-to-right (like looking in a mirror)."""
        if owner is self.owner:
            self._mirror = bool(mirror)

    def stop(self, owner=None) -> None:
        """Stop for this phone. Does not wait; the worker closes the camera on its own."""
        with self._lock:
            if owner is not None and owner is not self.owner:
                return
            self.owner = None
            self._stop.set()

    # ----- internals -----
    def _shutdown_locked(self) -> None:
        self.owner = None
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)  # the old worker must release the camera first
            self._thread = None

    def _ask_for_keyframe(self, state: dict) -> None:
        now = time.monotonic()
        if now - state["last_ask"] < self.KEYFRAME_RETRY_SECONDS or not self._request_keyframe:
            return
        state["last_ask"] = now
        try:
            self._request_keyframe()
        except Exception:
            logging.exception("Could not ask the phone for a keyframe")

    def _run(self, cam, av, np, q, stop, lost, width, height) -> None:
        state = {"last_ask": 0.0}
        codec = None
        waiting_for_key = True
        warned_size = False
        try:
            while not stop.is_set():
                if lost.is_set():
                    lost.clear()
                    waiting_for_key = True
                    self._ask_for_keyframe(state)
                try:
                    batch = [q.get(timeout=0.5)]
                except queue.Empty:
                    if waiting_for_key:
                        self._ask_for_keyframe(state)
                    continue
                while True:  # take everything that is waiting: we only ever show the newest picture
                    try:
                        batch.append(q.get_nowait())
                    except queue.Empty:
                        break

                if waiting_for_key:
                    # start at the last full picture in this batch (anything older is stale anyway)
                    keys = [i for i, d in enumerate(batch) if has_keyframe(d)]
                    if not keys:
                        self._ask_for_keyframe(state)
                        continue
                    batch = batch[keys[-1]:]
                    waiting_for_key = False
                    codec = av.CodecContext.create("h264", "r")  # a fresh decoder starts clean
                    try:
                        codec.thread_type = "SLICE"  # no frame threading: it adds delay
                    except Exception:
                        pass
                    try:  # output every frame immediately instead of buffering for re-ordering
                        codec.options = {"flags": "low_delay", "flags2": "fast"}
                    except Exception:
                        pass

                newest = None
                try:
                    for data in batch:  # every packet must be decoded, but only the last is converted
                        for frame in codec.decode(av.Packet(data)):
                            newest = frame
                except Exception:
                    logging.exception("Video frame could not be decoded")
                    waiting_for_key = True
                    self._ask_for_keyframe(state)
                    continue
                if newest is None:
                    continue

                img = newest.to_ndarray(format="rgb24")
                if img.shape[0] != height or img.shape[1] != width:
                    if not warned_size:
                        warned_size = True
                        logging.warning("Phone sent %sx%s video, expected %sx%s",
                                        img.shape[1], img.shape[0], width, height)
                    continue
                # Upside-down (180 degrees) = flip up/down AND left/right. Mirror = flip left/right.
                # Both together cancel out left/right, which is why it is computed like this.
                flip_v = self._rotation == 180
                flip_h = flip_v != self._mirror
                if flip_v or flip_h:
                    img = img[::-1 if flip_v else 1, ::-1 if flip_h else 1]
                cam.send(np.ascontiguousarray(img))
        finally:
            try:
                cam.close()
            except Exception:
                logging.exception("Closing the virtual camera failed")
