"""MoScan Contracts-First hardware and service ports."""
from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import AsyncIterator, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class CameraCapabilities:
    driver: str
    sensor_model: str
    max_width: int
    max_height: int
    supports_zoom: bool
    supports_hdr: bool
    supports_autofocus: bool
    supports_dual_stream: bool
    supports_awb: bool = True


@dataclass
class DualStreamSettings:
    preview_width: int = 800
    preview_height: int = 600
    preview_fps: int = 12
    preview_jpeg_quality: int = 78
    capture_width: int = 2028
    capture_height: int = 1520
    capture_jpeg_quality: int = 88
    aspect_ratio: str = "4:3"
    awb_mode: str = "auto"
    zoom: float = 1.0
    rotation_deg: int = 0
    hdr: bool = False
    autofocus: bool = True
    auto_capture: bool = False
    sync_mode: str = "dual_stream_single_config"


@dataclass(frozen=True)
class CapturedFrame:
    jpeg_bytes: bytes
    width: int
    height: int
    preview_width: int
    preview_height: int
    scaler_crop: Tuple[int, int, int, int]
    exposure_us: int
    lens_position: float
    capture_latency_ms: int
    preview_stall_ms: int


class CameraPort(ABC):
    @abstractmethod
    def capabilities(self) -> CameraCapabilities: ...

    @abstractmethod
    def start(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def update_settings(self, settings: DualStreamSettings) -> None: ...

    @abstractmethod
    def mjpeg_frames(self) -> AsyncIterator[bytes]: ...

    @abstractmethod
    def capture_high_res(self) -> CapturedFrame: ...


class PowerPort(ABC):
    @abstractmethod
    def read_status(self) -> Dict: ...

    @abstractmethod
    def poll_button_event(self) -> Optional[str]: ...


class NetworkPort(ABC):
    @abstractmethod
    def scan_wifi(self) -> List[Dict]: ...

    @abstractmethod
    def save_wifi(self, ssid: str, password: str, connect: bool) -> Dict: ...

    @abstractmethod
    def delete_wifi(self, network_id: str) -> None: ...

    @abstractmethod
    def set_hotspot(self, enabled: bool) -> Dict: ...


class TunnelPort(ABC):
    @abstractmethod
    def status(self) -> Dict: ...

    @abstractmethod
    def action(self, name: str) -> Dict: ...


class StoragePort(ABC):
    @abstractmethod
    def list_scans(self) -> List[Dict]: ...

    @abstractmethod
    def save_scan_atomic(self, jpeg_bytes: bytes, meta: Dict) -> Dict: ...

    @abstractmethod
    def rotate_scan(self, scan_id: str, direction: str) -> Dict: ...

    @abstractmethod
    def delete_scans(self, ids: Optional[List[str]]) -> int: ...

    @abstractmethod
    def read_scan_path(self, scan_id: str) -> str: ...
