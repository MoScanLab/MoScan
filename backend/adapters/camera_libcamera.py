"""Synchronized dual-stream libcamera / Picamera2 adapter for Raspberry Pi Zero 2 W.

Key design invariant:
  Preview (lores YUV420) and Still Capture (main RGB888) run inside ONE single
  ISP configuration with identical aspect ratio and ScalerCrop coordinates.
  This guarantees:
    1. Zero preview stall or black frame when taking a full-resolution photo.
    2. Exact FOV / framing match between preview and captured master JPEG.
    3. Matched AE / AWB / AF metadata without waiting for re-convergence.
    4. Low RAM and thermal load on Raspberry Pi Zero 2 W (512 MB).
"""
from __future__ import annotations
import gc
import logging
import threading
import time
from typing import AsyncIterator, Optional, Tuple
import asyncio

from backend.ports import CameraCapabilities, CameraPort, CapturedFrame, DualStreamSettings

log = logging.getLogger("moscan.camera.libcamera")

AWB_MAP = {
    "auto": 0,
    "tungsten": 1,
    "fluorescent": 2,
    "indoor": 3,
    "daylight": 4,
    "cloudy": 5,
}


def compute_synced_scaler_crop(
    sensor_w: int,
    sensor_h: int,
    target_w: int,
    target_h: int,
    zoom: float,
) -> Tuple[int, int, int, int]:
    """Compute centered libcamera ScalerCrop matching both lores and main FOV."""
    zoom = max(1.0, min(2.0, float(zoom)))
    target_aspect = target_w / max(1, target_h)
    sensor_aspect = sensor_w / max(1, sensor_h)

    if target_aspect > sensor_aspect:
        base_w = sensor_w
        base_h = int(sensor_w / target_aspect)
    else:
        base_h = sensor_h
        base_w = int(sensor_h * target_aspect)

    crop_w = max(64, int(base_w / zoom))
    crop_h = max(64, int(base_h / zoom))
    x = (sensor_w - crop_w) // 2
    y = (sensor_h - crop_h) // 2
    return (x, y, crop_w, crop_h)


def _even(n: int) -> int:
    return max(2, int(n) - (int(n) % 2))


def _yuv420_to_bgr(yuv, pw: int, ph: int, cv2, packed_buf=None):
    """Converts Picamera2 lores YUV420 safely even when libcamera pads row stride."""
    if yuv.ndim != 2:
        return cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420), packed_buf
    stride = yuv.shape[1]
    if stride == pw and yuv.shape[0] == (ph * 3) // 2:
        return cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420), packed_buf
    import numpy as np
    target_shape = (ph + ph // 2, pw)
    if packed_buf is None or packed_buf.shape != target_shape or packed_buf.dtype != yuv.dtype:
        packed_buf = np.empty(target_shape, dtype=yuv.dtype)
    packed_buf[:ph, :] = yuv[:ph, :pw]
    uv_rows = yuv[ph:ph + ph // 2, :]
    half_w = pw // 2
    half_stride = stride // 2
    uv_flat = uv_rows.reshape(-1)
    u_plane = uv_flat[: (ph // 2) * half_stride].reshape(ph // 2, half_stride)[:, :half_w]
    v_plane = uv_flat[(ph // 2) * half_stride : ph * half_stride].reshape(ph // 2, half_stride)[:, :half_w]
    packed_uv = packed_buf[ph:, :].reshape(-1)
    n_uv = (ph // 2) * half_w
    packed_uv[:n_uv] = u_plane.reshape(-1)
    packed_uv[n_uv : 2 * n_uv] = v_plane.reshape(-1)
    return cv2.cvtColor(packed_buf, cv2.COLOR_YUV2BGR_I420), packed_buf


def _rotate_bgr(bgr, deg: int, cv2):
    d = ((int(deg) % 360) + 360) % 360
    if d == 90:
        return cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE)
    if d == 180:
        return cv2.rotate(bgr, cv2.ROTATE_180)
    if d == 270:
        return cv2.rotate(bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return bgr


class LibcameraDualStreamAdapter(CameraPort):
    def __init__(self, settings: Optional[DualStreamSettings] = None, picam2_factory=None) -> None:
        self.settings = settings or DualStreamSettings()
        self._picam2_factory = picam2_factory
        self._lock = threading.RLock()
        self._req_lock = threading.Lock()
        self._capture_busy = threading.Lock()
        self._capture_want = threading.Event()
        self._capture_done = threading.Event()
        self._captured_bgr = None
        self._captured_meta: dict = {}
        self._captured_err: Optional[str] = None
        self._capture_timeout_s = 6.0
        self._running = False
        self._reconfiguring = False
        self._first_boot = True
        self._picam2 = None
        self._sensor_w = 4056
        self._sensor_h = 3040
        self._sensor_model = "CSI-Sensor"
        self._supports_af = False
        self._supports_hdr = False
        self._supports_awb = True
        self._last_jpeg_preview: bytes = b""
        self._last_metadata: dict = {}
        self._last_error: str = ""
        self._preview_thread: Optional[threading.Thread] = None
        self._frame_seq = 0
        self._stream_clients = 0
        self._thermal_temp_c: float = 45.0
        self._thermal_state: str = "normal"
        self._last_preview_stall_ms: int = 0
        # Auto Capture state machine (runs inside single-owner _preview_loop)
        self._auto_cb = None
        self._auto_prev_gray = None
        self._auto_state = "idle"
        self._auto_motion_seen = False
        self._auto_stable_since = 0.0
        self._auto_last_shot_at = 0.0
        self._auto_last_scan_id = ""
        self._auto_last_dims = ""
        self._auto_last_err = ""
        self._auto_count = 0
        self._auto_inflight = threading.Event()

    def set_auto_capture_callback(self, cb) -> None:
        self._auto_cb = cb

    def reset_auto_capture(self) -> None:
        self._auto_prev_gray = None
        self._auto_motion_seen = True  # allow first steady frame to shoot immediately
        self._auto_stable_since = 0.0
        self._auto_state = "armed" if self.settings.auto_capture else "idle"
        self._auto_last_err = ""

    def auto_status(self) -> dict:
        return {
            "enabled": bool(self.settings.auto_capture),
            "state": self._auto_state if self.settings.auto_capture else "idle",
            "count": self._auto_count,
            "last_scan_id": self._auto_last_scan_id,
            "last_dims": self._auto_last_dims,
            "last_shot_at": self._auto_last_shot_at,
            "last_err": self._auto_last_err,
        }

    def get_latest_preview_jpeg(self) -> bytes:
        return self._last_jpeg_preview

    def _fit_dims(self, w: int, h: int, aspect_ratio: str) -> Tuple[int, int]:
        ratio = 16.0 / 9.0 if aspect_ratio == "16:9" else 4.0 / 3.0
        cw = _even(min(w, self._sensor_w))
        ch = _even(round(cw / ratio))
        if ch > self._sensor_h:
            ch = _even(self._sensor_h)
            cw = _even(round(ch * ratio))
        return (cw, ch)

    def _init_hardware(self) -> None:
        if self._picam2_factory is not None:
            picam2 = self._picam2_factory()
        else:
            from picamera2 import Picamera2  # imported lazily for non-Pi tests
            picam2 = Picamera2()
        props = picam2.camera_properties
        self._sensor_model = str(props.get("Model", "CSI-Sensor"))
        pixel_array = props.get("PixelArraySize", (self.settings.capture_width, self.settings.capture_height))
        self._sensor_w, self._sensor_h = int(pixel_array[0]), int(pixel_array[1])

        controls = picam2.camera_controls
        self._supports_af = "AfMode" in controls
        self._supports_hdr = "HdrMode" in controls
        self._supports_awb = "AwbMode" in controls

        # Auto-match native sensor aspect ratio on first boot (e.g., IMX708 v3 = 16:9, IMX477 HQ = 4:3)
        if self._first_boot:
            self._first_boot = False
            sensor_ratio = self._sensor_w / max(1, self._sensor_h)
            if sensor_ratio >= 1.55:
                self.settings.aspect_ratio = "16:9"
                self.settings.capture_width = min(1920, self._sensor_w)
                self.settings.capture_height = _even(round(self.settings.capture_width / (16.0 / 9.0)))
                self.settings.preview_width = 960
                self.settings.preview_height = 540
            else:
                self.settings.aspect_ratio = "4:3"
                self.settings.capture_width = min(1640, self._sensor_w)
                self.settings.capture_height = _even(round(self.settings.capture_width / (4.0 / 3.0)))
                self.settings.preview_width = 800
                self.settings.preview_height = 600
            log.info("Detected %s (%dx%d, AF=%s, HDR=%s) -> default %s (%dx%d / %dx%d)",
                     self._sensor_model, self._sensor_w, self._sensor_h,
                     self._supports_af, self._supports_hdr, self.settings.aspect_ratio,
                     self.settings.capture_width, self.settings.capture_height,
                     self.settings.preview_width, self.settings.preview_height)

        # Safe fallback ladder so high MP selections never fail CMA allocation on Pi Zero 2 W
        ratio = self.settings.aspect_ratio
        if ratio == "16:9":
            candidates = [
                (self.settings.capture_width, self.settings.preview_width),
                (min(2304, self._sensor_w), min(640, self.settings.preview_width)),
                (min(1920, self._sensor_w), 640),
                (min(1280, self._sensor_w), 480),
            ]
        else:
            candidates = [
                (self.settings.capture_width, self.settings.preview_width),
                (min(2028, self._sensor_w), min(640, self.settings.preview_width)),
                (min(1640, self._sensor_w), 640),
                (min(1280, self._sensor_w), 480),
            ]

        last_exc: Optional[Exception] = None
        configured = False
        tried = set()
        for req_cw, req_pw in candidates:
            cap_w, cap_h = self._fit_dims(req_cw, self._sensor_h, ratio)
            prev_w = _even(min(req_pw, cap_w))
            prev_h = _even(round(prev_w * (cap_h / cap_w)))
            key = (cap_w, cap_h, prev_w, prev_h)
            if key in tried:
                continue
            tried.add(key)
            try:
                # Picamera2 RGB888 produces BGR byte order (matches OpenCV cv2.imencode natively!)
                config = picam2.create_video_configuration(
                    main={"size": (cap_w, cap_h), "format": "RGB888"},
                    lores={"size": (prev_w, prev_h), "format": "YUV420"},
                    buffer_count=2,
                    queue=False,
                    display=None,
                )
                picam2.configure(config)
                self.settings.capture_width = cap_w
                self.settings.capture_height = cap_h
                self.settings.preview_width = prev_w
                self.settings.preview_height = prev_h
                configured = True
                break
            except Exception as exc:
                last_exc = exc
                log.warning("Dual-stream %dx%d / %dx%d failed (%s), trying next fallback", cap_w, cap_h, prev_w, prev_h, exc)

        if not configured:
            try:
                picam2.close()
            except Exception:
                pass
            raise RuntimeError(f"CAMERA_CONFIGURE_FAILED: {last_exc}")

        self._apply_controls(picam2)
        self._picam2 = picam2

    def set_thermal_temp(self, temp_c: float) -> Optional[str]:
        """Update CPU temperature and return transition state ('high', 'throttled', 'normal') if changed."""
        self._thermal_temp_c = float(temp_c)
        prev = self._thermal_state
        if temp_c >= 75.0:
            nxt = "throttled"
        elif temp_c >= 70.0:
            nxt = "high"
        elif temp_c < 68.0:
            nxt = "normal"
        else:
            nxt = prev
        if nxt != prev:
            self._thermal_state = nxt
            return nxt
        return None

    def _effective_fps(self) -> int:
        # Balanced smooth & cool thermal profile for Raspberry Pi Zero 2 W (512 MB RAM)
        base = max(4, min(15, int(self.settings.preview_fps)))
        if self._thermal_temp_c >= 75.0:
            if self.settings.preview_width >= 1280:
                return min(base, 3)
            return min(base, 4)
        if self.settings.preview_width >= 1280:
            return min(base, 5)
        if self.settings.preview_width >= 960:
            return min(base, 8)
        return min(base, 12)

    def _apply_controls(self, picam2) -> None:
        crop = compute_synced_scaler_crop(
            self._sensor_w,
            self._sensor_h,
            self.settings.capture_width,
            self.settings.capture_height,
            self.settings.zoom,
        )
        fps = self._effective_fps()
        frame_duration_us = int(1_000_000 / fps)
        items = [
            ("ScalerCrop", crop),
            ("FrameDurationLimits", (frame_duration_us, frame_duration_us)),
        ]
        if self._supports_af:
            items.append(("AfMode", 2 if self.settings.autofocus else 0))
        if self._supports_hdr:
            # IMX708 HdrMode enum: 0=Off, 2=SingleExposure (safe fallback to 1 handled below)
            items.append(("HdrMode", 2 if self.settings.hdr else 0))
        if self._supports_awb:
            items.append(("AwbMode", AWB_MAP.get(self.settings.awb_mode, 0)))

        applied = {}
        for k, v in items:
            try:
                picam2.set_controls({k: v})
                applied[k] = v
            except Exception as exc:
                log.warning("Control %s=%s skipped on %s: %s", k, v, self._sensor_model, exc)
                if k == "HdrMode" and v == 2:
                    try:
                        picam2.set_controls({"HdrMode": 1})
                        applied["HdrMode"] = 1
                    except Exception:
                        pass
        log.info("Synced controls applied (%s): %s", self._sensor_model, applied)

    def capabilities(self) -> CameraCapabilities:
        return CameraCapabilities(
            driver="libcamera",
            sensor_model=self._sensor_model,
            max_width=self._sensor_w,
            max_height=self._sensor_h,
            supports_zoom=True,
            supports_hdr=self._supports_hdr,
            supports_autofocus=self._supports_af,
            supports_dual_stream=True,
            supports_awb=self._supports_awb,
        )

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._capture_want.clear()
            self._capture_done.clear()
            self._captured_bgr = None
            self._captured_err = None
            try:
                self._init_hardware()
                self._picam2.start()
            except Exception as exc:
                self._last_error = str(exc)
                if self._picam2 is not None:
                    try:
                        self._picam2.close()
                    except Exception:
                        pass
                    self._picam2 = None
                raise
            self._last_error = ""
            self._running = True
            self._preview_thread = threading.Thread(target=self._preview_loop, daemon=True)
            self._preview_thread.start()
            if self.settings.auto_capture:
                self.reset_auto_capture()
            log.info("Dual-stream camera started (%s preview=%dx%d, capture=%dx%d, ratio=%s)",
                     self._sensor_model,
                     self.settings.preview_width, self.settings.preview_height,
                     self.settings.capture_width, self.settings.capture_height,
                     self.settings.aspect_ratio)

    def stop(self) -> None:
        with self._lock:
            self._running = False
            if self._capture_want.is_set():
                self._captured_err = "CAMERA_STOPPED"
                self._capture_want.clear()
                self._capture_done.set()
            thr = self._preview_thread
            self._preview_thread = None
            if thr is not None and thr.is_alive() and thr is not threading.current_thread():
                thr.join(timeout=2.5)
            if self._picam2 is not None:
                try:
                    with self._req_lock:
                        self._picam2.stop()
                        self._picam2.close()
                except Exception as exc:
                    log.warning("Camera stop warning: %s", exc)
                self._picam2 = None

    def update_settings(self, settings: DualStreamSettings) -> None:
        with self._lock:
            prev_auto = self.settings.auto_capture
            reconfigure = (
                settings.preview_width != self.settings.preview_width
                or settings.capture_width != self.settings.capture_width
                or settings.capture_height != self.settings.capture_height
                or settings.aspect_ratio != self.settings.aspect_ratio
            )
            self.settings = settings
            if settings.auto_capture != prev_auto:
                self.reset_auto_capture()
            if self._picam2 is not None and self._running:
                if reconfigure:
                    self._reconfiguring = True
                    try:
                        self.stop()
                        self.start()
                    finally:
                        self._reconfiguring = False
                else:
                    self._apply_controls(self._picam2)

    def _step_auto_capture(self, bgr, cv2) -> None:
        """Lightweight motion-then-stability page detector (~0.4ms on Pi Zero 2 W)."""
        if not self.settings.auto_capture or self._auto_cb is None:
            self._auto_state = "idle"
            return
        if self._auto_inflight.is_set() or self._capture_busy.locked():
            self._auto_state = "capturing"
            return

        now = time.monotonic()
        tiny = cv2.resize(bgr, (128, 96), interpolation=cv2.INTER_NEAREST)
        gray = cv2.cvtColor(tiny, cv2.COLOR_BGR2GRAY)
        if self._auto_prev_gray is None:
            self._auto_prev_gray = gray
            self._auto_stable_since = now
            self._auto_state = "armed"
            return

        motion = float(cv2.absdiff(self._auto_prev_gray, gray).mean())
        self._auto_prev_gray = gray

        # Cooldown after last shot so identical page isn't captured repeatedly
        since_last = now - self._auto_last_shot_at
        if not self._auto_motion_seen:
            if motion >= 7.0 and since_last >= 1.5:
                self._auto_motion_seen = True
                self._auto_stable_since = 0.0
                self._auto_state = "stabilizing"
            else:
                self._auto_state = "waiting_next_page"
            return

        if motion < 4.2:
            if self._auto_stable_since == 0.0:
                self._auto_stable_since = now
            if (now - self._auto_stable_since) >= 1.1 and since_last >= 2.0:
                self._auto_motion_seen = False
                self._auto_stable_since = 0.0
                self._auto_state = "capturing"
                self._auto_inflight.set()

                def _run_auto():
                    try:
                        res = self._auto_cb()
                        self._auto_last_shot_at = time.monotonic()
                        if isinstance(res, dict):
                            self._auto_last_scan_id = str(res.get("id", ""))
                            self._auto_last_dims = f"{res.get('width', '')}x{res.get('height', '')}"
                            self._auto_last_err = ""
                            self._auto_count += 1
                    except Exception as exc:
                        self._auto_last_err = str(exc)
                        log.warning("Auto capture failed: %s", exc)
                    finally:
                        self._auto_inflight.clear()

                threading.Thread(target=_run_auto, daemon=True).start()
            else:
                self._auto_state = "stabilizing"
        else:
            self._auto_stable_since = 0.0
            self._auto_state = "moving"

    def _preview_loop(self) -> None:
        """Single-owner camera thread: ONLY this loop calls picam2.capture_request()."""
        import cv2

        packed_buf = None
        while self._running:
            target_dt = 1.0 / self._effective_fps()
            t0 = time.monotonic()
            want_cap = self._capture_want.is_set()
            try:
                picam2 = self._picam2
                if picam2 is None:
                    break

                if not want_cap and self._stream_clients <= 0 and not self.settings.auto_capture and self._last_jpeg_preview:
                    time.sleep(0.18)
                    continue

                yuv = None
                main_bgr = None
                meta = {}
                cap_copy_t0 = time.monotonic()
                with self._req_lock:
                    if self._picam2 is None or not self._running:
                        break
                    req = picam2.capture_request()
                    try:
                        meta = req.get_metadata()
                        if want_cap:
                            main_bgr = req.make_array("main").copy()
                            if self._stream_clients > 0 or self.settings.auto_capture:
                                try:
                                    yuv = req.make_array("lores").copy()
                                except Exception:
                                    pass
                        else:
                            try:
                                yuv = req.make_array("lores").copy()
                            except Exception:
                                main_bgr = req.make_array("main").copy()
                    finally:
                        req.release()

                self._last_metadata = meta

                if want_cap:
                    self._last_preview_stall_ms = int((time.monotonic() - cap_copy_t0) * 1000)
                    self._captured_bgr = main_bgr
                    self._captured_meta = meta
                    self._captured_err = None
                    self._capture_want.clear()
                    self._capture_done.set()
                    if yuv is None:
                        continue

                if yuv is not None:
                    bgr, packed_buf = _yuv420_to_bgr(yuv, self.settings.preview_width, self.settings.preview_height, cv2, packed_buf)
                    if bgr.shape[0] != self.settings.preview_height or bgr.shape[1] != self.settings.preview_width:
                        bgr = cv2.resize(bgr, (self.settings.preview_width, self.settings.preview_height), interpolation=cv2.INTER_NEAREST)
                elif main_bgr is not None:
                    bgr = cv2.resize(main_bgr, (self.settings.preview_width, self.settings.preview_height), interpolation=cv2.INTER_LINEAR)
                else:
                    continue

                if self.settings.rotation_deg % 360 != 0:
                    bgr = _rotate_bgr(bgr, self.settings.rotation_deg, cv2)
                if self.settings.auto_capture:
                    self._step_auto_capture(bgr, cv2)
                prev_q = max(45, min(85, int(self.settings.preview_jpeg_quality)))
                if self._thermal_temp_c >= 75.0:
                    prev_q = min(prev_q, 48)
                ok, buf = cv2.imencode(
                    ".jpg",
                    bgr,
                    [int(cv2.IMWRITE_JPEG_QUALITY), prev_q, int(cv2.IMWRITE_JPEG_OPTIMIZE), 0],
                )
                if ok:
                    self._last_jpeg_preview = buf.tobytes()
                    self._frame_seq += 1
            except Exception as exc:
                log.warning("Preview frame error: %s", exc)
                if self._capture_want.is_set():
                    self._captured_err = str(exc)
                    self._capture_want.clear()
                    self._capture_done.set()
                time.sleep(0.1)

            elapsed = time.monotonic() - t0
            sleep_for = target_dt - elapsed
            if sleep_for > 0:
                time.sleep(sleep_for)

    async def mjpeg_frames(self) -> AsyncIterator[bytes]:
        # Stay alive during brief resolution/aspect reconfigures; track viewers so idle Pi stays cool
        last_seen = -1
        self._stream_clients += 1
        try:
            while self._running or self._reconfiguring:
                if self._last_jpeg_preview and (self._frame_seq != last_seen or last_seen == -1):
                    last_seen = self._frame_seq
                    frame = self._last_jpeg_preview
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(frame)}\r\n\r\n".encode()
                        + frame
                        + b"\r\n"
                    )
                await asyncio.sleep(0.03)
        finally:
            self._stream_clients = max(0, self._stream_clients - 1)

    def capture_high_res(self) -> CapturedFrame:
        """Requests one full-res BGR frame from the single-owner preview loop & encodes via OpenCV."""
        import cv2

        if not self._capture_busy.acquire(blocking=False):
            raise RuntimeError("CAPTURE_BUSY")
        t0 = time.monotonic()
        try:
            if self._picam2 is None or not self._running:
                raise RuntimeError("CAMERA_UNAVAILABLE")

            self._captured_bgr = None
            self._captured_meta = {}
            self._captured_err = None
            self._capture_done.clear()
            self._capture_want.set()

            got = self._capture_done.wait(timeout=self._capture_timeout_s)
            if not got:
                raise RuntimeError("CAPTURE_TIMEOUT")
            if self._captured_err:
                raise RuntimeError(f"CAPTURE_FAILED: {self._captured_err}")

            bgr = self._captured_bgr
            self._captured_bgr = None
            meta = self._captured_meta
            if bgr is None:
                raise RuntimeError("CAPTURE_EMPTY")

            # Encode strictly with OpenCV (Picamera2 RGB888 == BGR byte order)
            if self.settings.rotation_deg % 360 != 0:
                bgr = _rotate_bgr(bgr, self.settings.rotation_deg, cv2)
            height, width = bgr.shape[:2]
            ok, buf = cv2.imencode(
                ".jpg",
                bgr,
                [
                    int(cv2.IMWRITE_JPEG_QUALITY), int(self.settings.capture_jpeg_quality),
                    int(cv2.IMWRITE_JPEG_OPTIMIZE), 0,
                ],
            )
            del bgr
            if not ok:
                raise RuntimeError("ENCODE_FAILED")
            jpeg_bytes = buf.tobytes()

            crop = compute_synced_scaler_crop(
                self._sensor_w,
                self._sensor_h,
                self.settings.capture_width,
                self.settings.capture_height,
                self.settings.zoom,
            )
            latency_ms = int((time.monotonic() - t0) * 1000)
            return CapturedFrame(
                jpeg_bytes=jpeg_bytes,
                width=width,
                height=height,
                preview_width=self.settings.preview_width,
                preview_height=self.settings.preview_height,
                scaler_crop=crop,
                exposure_us=int(meta.get("ExposureTime", 0)),
                lens_position=float(meta.get("LensPosition", 0.0)),
                capture_latency_ms=latency_ms,
                preview_stall_ms=self._last_preview_stall_ms,
            )
        finally:
            self._capture_want.clear()
            self._captured_bgr = None
            self._capture_busy.release()
