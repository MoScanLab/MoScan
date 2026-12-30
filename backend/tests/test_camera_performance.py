import time
import numpy as np

from backend.adapters.camera_libcamera import LibcameraDualStreamAdapter, compute_synced_scaler_crop
from backend.ports import DualStreamSettings


class FakeRequest:
    def __init__(self, main_bgr, lores_yuv, frame_idx):
        self._main = main_bgr
        self._lores = lores_yuv
        self._idx = frame_idx

    def get_metadata(self):
        return {"ExposureTime": 12000, "LensPosition": 1.5, "FrameIdx": self._idx}

    def make_array(self, name):
        if name == "main":
            return self._main
        if name == "lores":
            return self._lores
        raise KeyError(name)

    def release(self):
        pass


class FakePicamera2:
    def __init__(self, sensor_w=4056, sensor_h=3040):
        self.camera_properties = {"Model": "IMX477-Sim", "PixelArraySize": (sensor_w, sensor_h)}
        self.camera_controls = {"AfMode": (0, 2, 0), "HdrMode": (0, 2, 0), "AwbMode": (0, 5, 0)}
        self._cap_size = (1640, 1232)
        self._prev_size = (480, 360)
        self._idx = 0
        self.controls_history = []
        self.motion_mode = False

    def create_video_configuration(self, main, lores, buffer_count=2, queue=False, display=None):
        self._cap_size = main["size"]
        self._prev_size = lores["size"]
        return {"main": main, "lores": lores}

    def configure(self, config):
        pass

    def set_controls(self, ctrl):
        self.controls_history.append(ctrl)

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass

    def capture_request(self):
        self._idx += 1
        cw, ch = self._cap_size
        pw, ph = self._prev_size
        val = (self._idx * 25) % 255 if self.motion_mode else 128
        main_bgr = np.full((ch, cw, 3), val, dtype=np.uint8)
        lores_yuv = np.full((ph + ph // 2, pw), val, dtype=np.uint8)
        time.sleep(0.015)
        return FakeRequest(main_bgr, lores_yuv, self._idx)


def test_dual_stream_preview_and_capture_latency_no_stall():
    fake_cam = FakePicamera2()
    adapter = LibcameraDualStreamAdapter(picam2_factory=lambda: fake_cam)
    adapter.start()
    adapter._stream_clients = 1
    try:
        # Wait for initial preview frames
        deadline = time.monotonic() + 2.0
        while not adapter.get_latest_preview_jpeg() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(adapter.get_latest_preview_jpeg()) > 100

        seq_before = adapter._frame_seq
        frame = adapter.capture_high_res()
        assert frame.width == adapter.settings.capture_width
        assert frame.height == adapter.settings.capture_height
        assert frame.capture_latency_ms < 1500
        assert frame.preview_stall_ms < 250
        assert len(frame.jpeg_bytes) > 1000

        # Confirm preview keeps advancing without freezing
        time.sleep(0.25)
        assert adapter._frame_seq > seq_before
    finally:
        adapter.stop()


def test_consecutive_captures_no_lock_leak_or_timeout():
    fake_cam = FakePicamera2()
    adapter = LibcameraDualStreamAdapter(picam2_factory=lambda: fake_cam)
    adapter.start()
    try:
        latencies = []
        for _ in range(5):
            f = adapter.capture_high_res()
            latencies.append(f.capture_latency_ms)
            assert f.width == adapter.settings.capture_width
        assert max(latencies) < 1500
    finally:
        adapter.stop()


def test_thermal_throttling_reduces_fps_without_changing_capture_res():
    adapter = LibcameraDualStreamAdapter(
        settings=DualStreamSettings(preview_width=640, preview_height=480, preview_fps=12, capture_width=1640, capture_height=1232)
    )
    assert adapter._effective_fps() == 12

    assert adapter.set_thermal_temp(71.0) == "high"
    assert adapter._effective_fps() == 12

    assert adapter.set_thermal_temp(76.0) == "throttled"
    assert adapter._effective_fps() <= 4
    assert adapter.settings.capture_width == 1640

    assert adapter.set_thermal_temp(65.0) == "normal"
    assert adapter._effective_fps() == 12


def test_scaler_crop_matches_aspect_and_zoom():
    c1 = compute_synced_scaler_crop(4056, 3040, 1640, 1232, 1.0)
    c2 = compute_synced_scaler_crop(4056, 3040, 1640, 1232, 2.0)
    assert c2[2] == c1[2] // 2
    assert c2[3] == c1[3] // 2


def test_camera_stays_alive_across_stream_close_and_reopen():
    import asyncio
    fake_cam = FakePicamera2()
    adapter = LibcameraDualStreamAdapter(picam2_factory=lambda: fake_cam)
    adapter.start()
    try:
        async def _open_close_once():
            agen = adapter.mjpeg_frames()
            chunk = await asyncio.wait_for(agen.__anext__(), timeout=2.0)
            assert b"--frame" in chunk
            await agen.aclose()

        asyncio.run(_open_close_once())
        assert adapter._running is True
        assert adapter._stream_clients == 0

        # Re-open stream and capture right after close/reopen
        asyncio.run(_open_close_once())
        f = adapter.capture_high_res()
        assert f.width == adapter.settings.capture_width
    finally:
        adapter.stop()
