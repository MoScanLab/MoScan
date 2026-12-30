"""MoScan FastAPI backend (single-process tuned for Raspberry Pi Zero 2 W)."""
from __future__ import annotations
import asyncio
import hashlib
import io
import json
import logging
import os
import secrets
import shutil
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend.adapters.camera_libcamera import LibcameraDualStreamAdapter
from backend.adapters.power_pisugar import PiSugar2Adapter
from backend.ports import DualStreamSettings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("moscan.api")

APP_VERSION = "0.3.0-exp"
DATA_DIR = Path(os.environ.get("MOSCAN_DATA_DIR", "/var/lib/moscan"))
SCANS_DIR = DATA_DIR / "scans"
AUTH_FILE = DATA_DIR / "auth.json"
SESSIONS_FILE = DATA_DIR / "sessions.json"
WIFI_PROFILES_FILE = DATA_DIR / "wifi_profiles.json"
FRONTEND_DIR = Path(os.environ.get("MOSCAN_FRONTEND_DIR", "/opt/moscan/frontend"))

SCANS_DIR.mkdir(parents=True, exist_ok=True)
ph = PasswordHasher()
camera = LibcameraDualStreamAdapter()
power = PiSugar2Adapter(simulate=os.environ.get("MOSCAN_SIMULATE_HW", "0") == "1")

def _prewarm_camera() -> None:
    if os.environ.get("MOSCAN_SIMULATE_HW", "0") == "1":
        return
    try:
        camera.start()
        log.info("Camera pre-warmed at startup for instant preview")
    except Exception as exc:
        log.warning("Camera pre-warm skipped: %s", exc)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    if pending_reset_marker.exists():
        log.warning("Completing interrupted factory reset before accepting logins.")
        _perform_factory_reset()
    threading.Thread(target=_prewarm_camera, daemon=True).start()
    threading.Thread(target=_button_monitor_loop, daemon=True).start()
    if os.environ.get("MOSCAN_SIMULATE_HW", "0") != "1":
        threading.Thread(target=_pisugar_button_listener, daemon=True).start()
    yield
    try:
        camera.stop()
    except Exception:
        pass


app = FastAPI(title="MoScan API", version=APP_VERSION, lifespan=_lifespan)


@app.middleware("http")
async def _no_cache_html(request: Request, call_next):
    resp = await call_next(request)
    if request.url.path in ("/", "/index.html"):
        resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp
event_subscribers: List[asyncio.Queue] = []
login_attempts: Dict[str, List[float]] = {}
pending_reset_marker = DATA_DIR / ".factory_reset_pending"
_main_loop: Optional[asyncio.AbstractEventLoop] = None


def _perform_factory_reset() -> None:
    """Clear user account, sessions, scans, and saved Wi-Fi profiles (keeps Tailscale & app)."""
    if SCANS_DIR.exists():
        shutil.rmtree(SCANS_DIR, ignore_errors=True)
    SCANS_DIR.mkdir(parents=True, exist_ok=True)
    for f in (AUTH_FILE, SESSIONS_FILE, WIFI_PROFILES_FILE, DATA_DIR / "tailscale_up.log", pending_reset_marker):
        if f.exists():
            try:
                f.unlink()
            except OSError:
                pass


def _publish_event_threadsafe(severity: str, code: str, persistent: bool = False) -> None:
    if _main_loop is not None and _main_loop.is_running():
        asyncio.run_coroutine_threadsafe(publish_event(severity, code, persistent), _main_loop)


def _blink_board_led(times: int = 2, interval_s: float = 0.15) -> None:
    led_path = None
    for cand in (Path("/sys/class/leds/ACT/brightness"), Path("/sys/class/leds/led0/brightness")):
        if cand.exists():
            led_path = cand
            break
    if led_path is None:
        return

    def _run():
        try:
            orig = led_path.read_text(encoding="utf-8", errors="ignore").strip() or "0"
            for _ in range(times):
                led_path.write_text("1", encoding="utf-8")
                time.sleep(interval_s)
                led_path.write_text("0", encoding="utf-8")
                time.sleep(interval_s)
            led_path.write_text(orig, encoding="utf-8")
        except OSError:
            pass

    threading.Thread(target=_run, daemon=True).start()


def ok(data: Optional[Dict] = None):
    return {"ok": True, "data": data if data is not None else {}, "error": None}


def err(code: str, message: str, status: int = 400):
    return JSONResponse(status_code=status, content={"ok": False, "data": None, "error": {"code": code, "message": message}})


async def publish_event(severity: str, code: str, persistent: bool = False):
    payload = json.dumps({"severity": severity, "code": code, "persistent": persistent, "ts": time.time()})
    for q in list(event_subscribers):
        await q.put(payload)


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Failed to read %s (%s), using default", path, exc)
        return default


def save_json_atomic(path: Path, value) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def is_hotspot_client(ip: str) -> bool:
    return ip.startswith("10.42.0.") or ip in ("127.0.0.1", "::1")


def require_session(request: Request) -> Dict:
    token = request.cookies.get("moscan_session")
    if not token:
        raise HTTPException(status_code=401, detail="UNAUTHORIZED")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    sessions = load_json(SESSIONS_FILE, {})
    session = sessions.get(token_hash)
    if not session:
        raise HTTPException(status_code=401, detail="SESSION_EXPIRED")
    session_ts = session.get("last_active_ts", 0)
    now_ts = time.time()
    if now_ts - float(session_ts) > 60:
        session["last_active"] = datetime.now(timezone.utc).isoformat()
        session["last_active_ts"] = now_ts
        sessions[token_hash] = session
        save_json_atomic(SESSIONS_FILE, sessions)
    return session


_net_cache = {"ts": 0.0, "data": {"wifi_connected": False, "hotspot_active": False, "ssid": ""}}


def _split_nmcli_t(line: str) -> List[str]:
    """Split an nmcli -t line respecting backslash-escaped colons and backslashes."""
    parts: List[str] = []
    buf: List[str] = []
    esc = False
    for ch in line:
        if esc:
            buf.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def _save_wifi_profiles(profiles: List[Dict]) -> None:
    save_json_atomic(WIFI_PROFILES_FILE, profiles)
    try:
        os.chmod(WIFI_PROFILES_FILE, 0o600)
    except OSError:
        pass


def _load_wifi_profiles() -> List[Dict]:
    data = load_json(WIFI_PROFILES_FILE, [])
    return data if isinstance(data, list) else []


def _nmcli_bin() -> str:
    return shutil.which("nmcli") or "/usr/bin/nmcli"


def read_network_status() -> Dict:
    now = time.monotonic()
    if now - _net_cache["ts"] < 8.0:
        return _net_cache["data"]
    import subprocess
    wifi_connected = False
    hotspot_active = False
    ssid = ""
    try:
        res = subprocess.run(
            [_nmcli_bin(), "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"],
            capture_output=True, text=True, timeout=1.5, check=False
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = _split_nmcli_t(line)
                if len(parts) >= 3 and parts[1] in ("802-11-wireless", "wifi"):
                    name = parts[0]
                    if "hotspot" in name.lower() or "moscan-ap" in name.lower() or "moscan-wifi-setup" in name.lower():
                        hotspot_active = True
                    else:
                        wifi_connected = True
                    ssid = name
    except Exception:
        pass
    if not wifi_connected and not hotspot_active:
        oper = Path("/sys/class/net/wlan0/operstate")
        if oper.exists() and oper.read_text(encoding="utf-8", errors="ignore").strip() == "up":
            wifi_connected = True
    data = {"wifi_connected": wifi_connected, "hotspot_active": hotspot_active, "ssid": ssid}
    _net_cache["ts"] = now
    _net_cache["data"] = data
    return data


def read_cpu_temp_c() -> float:
    p = Path("/sys/class/thermal/thermal_zone0/temp")
    if p.exists():
        return round(int(p.read_text().strip()) / 1000.0, 1)
    return 44.0


class SetupPayload(BaseModel):
    username: str
    password: str


class LoginPayload(BaseModel):
    username: str
    password: str
    remember: bool = False


class CameraSettingsPayload(BaseModel):
    preview_width: Optional[int] = None
    preview_fps: Optional[int] = None
    capture_width: Optional[int] = None
    capture_height: Optional[int] = None
    aspect_ratio: Optional[str] = None
    awb_mode: Optional[str] = None
    zoom: Optional[float] = None
    rotation_deg: Optional[int] = None
    hdr: Optional[bool] = None
    autofocus: Optional[bool] = None
    auto_capture: Optional[bool] = None


@app.get("/api/v1/auth/status")
async def auth_status(request: Request):
    configured = AUTH_FILE.exists()
    token = request.cookies.get("moscan_session")
    authenticated = False
    if token:
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        authenticated = token_hash in load_json(SESSIONS_FILE, {})
    return ok({
        "configured": configured,
        "authenticated": authenticated,
        "allow_lan_setup": os.environ.get("MOSCAN_ALLOW_LAN_SETUP", "0") == "1",
    })


@app.post("/api/v1/setup")
async def setup_first_account(payload: SetupPayload, request: Request):
    if AUTH_FILE.exists():
        return err("ALREADY_CONFIGURED", "Admin account already exists", 409)
    client_ip = request.client.host if request.client else ""
    allow_lan = os.environ.get("MOSCAN_ALLOW_LAN_SETUP", "0") == "1"
    if not allow_lan and not is_hotspot_client(client_ip):
        return err("HOTSPOT_REQUIRED", "Initial setup is allowed from Hotspot only", 403)
    save_json_atomic(AUTH_FILE, {"username": payload.username.strip(), "password_hash": ph.hash(payload.password)})
    return ok({"configured": True})


@app.post("/api/v1/auth/login")
async def login(payload: LoginPayload, request: Request, response: Response):
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    recent = [t for t in login_attempts.get(ip, []) if now - t < 60]
    if len(recent) >= 5:
        return err("RATE_LIMITED", "Too many failed attempts. Wait 60 seconds.", 429)

    auth = load_json(AUTH_FILE, None)
    if not auth or payload.username.strip() != auth["username"]:
        login_attempts[ip] = recent + [now]
        return err("INVALID_CREDENTIALS", "Invalid username or password", 401)
    try:
        ph.verify(auth["password_hash"], payload.password)
    except VerifyMismatchError:
        login_attempts[ip] = recent + [now]
        return err("INVALID_CREDENTIALS", "Invalid username or password", 401)

    login_attempts.pop(ip, None)
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    sessions = load_json(SESSIONS_FILE, {})
    sessions[token_hash] = {
        "id": token_hash[:12],
        "ip": ip,
        "user_agent": request.headers.get("user-agent", "Browser")[:80],
        "last_active": datetime.now(timezone.utc).isoformat(),
        "last_active_ts": time.time(),
    }
    save_json_atomic(SESSIONS_FILE, sessions)
    max_age = 60 * 60 * 24 * 30 if payload.remember else None
    response.set_cookie(
        key="moscan_session",
        value=raw_token,
        httponly=True,
        samesite="strict",
        max_age=max_age,
    )
    return ok({"username": auth["username"]})


@app.post("/api/v1/auth/logout")
async def logout(request: Request, response: Response):
    token = request.cookies.get("moscan_session")
    if token:
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        sessions = load_json(SESSIONS_FILE, {})
        sessions.pop(token_hash, None)
        save_json_atomic(SESSIONS_FILE, sessions)
    response.delete_cookie("moscan_session")
    return ok({"logged_out": True})


@app.get("/api/v1/camera/capabilities")
async def camera_capabilities(_session: Dict = Depends(require_session)):
    caps = camera.capabilities()
    return ok(caps.__dict__)


@app.patch("/api/v1/camera/settings")
async def camera_settings(payload: CameraSettingsPayload, _session: Dict = Depends(require_session)):
    cur = camera.settings
    updated = DualStreamSettings(
        preview_width=payload.preview_width or cur.preview_width,
        preview_height=cur.preview_height,
        preview_fps=payload.preview_fps or cur.preview_fps,
        preview_jpeg_quality=cur.preview_jpeg_quality,
        capture_width=payload.capture_width or cur.capture_width,
        capture_height=payload.capture_height or cur.capture_height,
        capture_jpeg_quality=cur.capture_jpeg_quality,
        aspect_ratio=payload.aspect_ratio if payload.aspect_ratio in ("4:3", "16:9") else cur.aspect_ratio,
        awb_mode=payload.awb_mode or cur.awb_mode,
        zoom=payload.zoom if payload.zoom is not None else cur.zoom,
        rotation_deg=payload.rotation_deg if payload.rotation_deg is not None else cur.rotation_deg,
        hdr=payload.hdr if payload.hdr is not None else cur.hdr,
        autofocus=payload.autofocus if payload.autofocus is not None else cur.autofocus,
        auto_capture=payload.auto_capture if payload.auto_capture is not None else cur.auto_capture,
    )
    await asyncio.to_thread(camera.update_settings, updated)
    return ok(updated.__dict__)


def _save_frame_atomic(frame) -> Dict:
    usage = shutil.disk_usage(DATA_DIR)
    if usage.free < 50 * 1024 * 1024:
        raise RuntimeError("STORAGE_FULL")
    scan_id = datetime.now(timezone.utc).strftime("SCAN_%Y%m%d_%H%M%S")
    dest = SCANS_DIR / f"{scan_id}.jpg"
    tmp = SCANS_DIR / f".{scan_id}.tmp"
    with open(tmp, "wb") as f:
        f.write(frame.jpeg_bytes)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
    return {"id": scan_id, "filename": dest.name, "width": frame.width, "height": frame.height}


def _auto_capture_save_callback() -> Dict:
    frame = camera.capture_high_res()
    return _save_frame_atomic(frame)


camera.set_auto_capture_callback(_auto_capture_save_callback)


@app.get("/api/v1/camera/frame")
async def camera_latest_frame(_session: Dict = Depends(require_session)):
    try:
        camera.start()
    except Exception as exc:
        return err("CAMERA_UNAVAILABLE", str(exc), 503)
    jpg = camera.get_latest_preview_jpeg()
    if not jpg:
        return err("FRAME_PENDING", "Waiting for first frame", 503)
    return Response(content=jpg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/v1/camera/stream")
async def camera_stream(_session: Dict = Depends(require_session)):
    try:
        camera.start()
    except Exception as exc:
        log.error("Failed to start camera: %s", exc)
        return err("CAMERA_UNAVAILABLE", str(exc), 503)
    return StreamingResponse(
        camera.mjpeg_frames(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/api/v1/scans")
async def capture_scan(_session: Dict = Depends(require_session)):
    usage = shutil.disk_usage(DATA_DIR)
    if usage.free < 50 * 1024 * 1024:
        await publish_event("error", "STORAGE_FULL", persistent=True)
        return err("STORAGE_FULL", "Not enough disk space", 507)

    await publish_event("info", "CAPTURING")
    try:
        # Run capture & JPEG encode off the asyncio event loop so preview/UI NEVER freeze!
        frame = await asyncio.to_thread(camera.capture_high_res)
    except RuntimeError as exc:
        if "CAPTURE_BUSY" in str(exc):
            return err("CAPTURE_BUSY", "Capture already in progress", 409)
        return err("CAMERA_ERROR", str(exc), 503)

    scan_id = datetime.now(timezone.utc).strftime("SCAN_%Y%m%d_%H%M%S")
    dest = SCANS_DIR / f"{scan_id}.jpg"
    tmp = SCANS_DIR / f".{scan_id}.tmp"

    def _write_atomic():
        with open(tmp, "wb") as f:
            f.write(frame.jpeg_bytes)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest)

    await asyncio.to_thread(_write_atomic)

    await publish_event("success", "SAVED")
    return ok({
        "id": scan_id,
        "filename": dest.name,
        "width": frame.width,
        "height": frame.height,
        "preview_width": frame.preview_width,
        "preview_height": frame.preview_height,
        "scaler_crop": list(frame.scaler_crop),
        "capture_latency_ms": frame.capture_latency_ms,
        "preview_stall_ms": frame.preview_stall_ms,
        "size_bytes": len(frame.jpeg_bytes),
    })


@app.get("/api/v1/scans")
async def list_scans(_session: Dict = Depends(require_session)):
    items = []
    for p in sorted(SCANS_DIR.glob("*.jpg"), reverse=True):
        stat = p.stat()
        items.append({"id": p.stem, "filename": p.name, "size_bytes": stat.st_size, "created_at": stat.st_mtime})
    return ok({"items": items})


@app.get("/api/v1/scans/{scan_id}")
async def download_scan(scan_id: str, _session: Dict = Depends(require_session)):
    if "/" in scan_id or ".." in scan_id:
        return err("INVALID_ID", "Invalid scan id", 400)
    target = SCANS_DIR / f"{scan_id}.jpg"
    if not target.exists():
        return err("NOT_FOUND", "Scan not found", 404)
    return FileResponse(target, media_type="image/jpeg", filename=target.name)


@app.delete("/api/v1/scans/{scan_id}")
async def delete_scan(scan_id: str, _session: Dict = Depends(require_session)):
    if "/" in scan_id or ".." in scan_id:
        return err("INVALID_ID", "Invalid scan id", 400)
    target = SCANS_DIR / f"{scan_id}.jpg"
    if target.exists():
        target.unlink()
    return ok({"deleted": scan_id})


@app.post("/api/v1/scans/{scan_id}/rotate")
async def rotate_scan(scan_id: str, payload: Dict, _session: Dict = Depends(require_session)):
    if "/" in scan_id or ".." in scan_id:
        return err("INVALID_ID", "Invalid scan id", 400)
    target = SCANS_DIR / f"{scan_id}.jpg"
    if not target.exists():
        return err("NOT_FOUND", "Scan not found", 404)
    deg = ((int(payload.get("deg", 90)) % 360) + 360) % 360
    tmp = SCANS_DIR / f".{scan_id}.rot.tmp.jpg"

    def _rot():
        import cv2
        img = cv2.imread(str(target))
        if img is None:
            raise RuntimeError("READ_FAILED")
        if deg == 90:
            img = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
        elif deg == 180:
            img = cv2.rotate(img, cv2.ROTATE_180)
        elif deg == 270:
            img = cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
        cv2.imwrite(str(tmp), img, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        os.replace(tmp, target)

    await asyncio.to_thread(_rot)
    return ok({"id": scan_id, "rotated": deg})


@app.post("/api/v1/scans/delete")
async def batch_delete_scans(payload: Dict, _session: Dict = Depends(require_session)):
    ids = payload.get("ids") or []
    deleted = 0
    for sid in ids:
        sid_s = str(sid)
        if not sid_s or "/" in sid_s or ".." in sid_s:
            continue
        target = SCANS_DIR / f"{sid_s}.jpg"
        if target.exists():
            try:
                target.unlink()
                deleted += 1
            except OSError:
                pass
    return ok({"deleted_count": deleted})


@app.post("/api/v1/scans/download")
async def download_zip(payload: Dict, _session: Dict = Depends(require_session)):
    ids = payload.get("ids") or []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for sid in ids:
            sid_s = str(sid)
            if not sid_s or "/" in sid_s or ".." in sid_s:
                continue
            f = SCANS_DIR / f"{sid_s}.jpg"
            if f.exists():
                zf.write(f, arcname=f.name)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/zip", headers={"Content-Disposition": 'attachment; filename="moscan_scans.zip"'})


def read_board_info() -> Dict:
    model = "Raspberry Pi Zero 2 W"
    os_ver = "Raspberry Pi OS"
    throttled = "0x0"
    ram_total = 416
    ram_used = 150
    try:
        mp = Path("/proc/device-tree/model")
        if mp.exists():
            model = mp.read_text(encoding="utf-8", errors="ignore").replace("\x00", "").strip()
    except Exception:
        pass
    try:
        op = Path("/etc/os-release")
        if op.exists():
            for line in op.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("PRETTY_NAME="):
                    os_ver = line.split("=", 1)[1].strip().strip('"')
                    break
    except Exception:
        pass
    try:
        mi = Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore")
        vals = {}
        for line in mi.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                vals[parts[0].rstrip(":")] = int(parts[1])
        ram_total = round(vals.get("MemTotal", 416 * 1024) / 1024)
        ram_avail = round(vals.get("MemAvailable", 200 * 1024) / 1024)
        ram_used = max(0, ram_total - ram_avail)
    except Exception:
        pass
    try:
        import subprocess
        r = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=0.8, check=False)
        if r.returncode == 0 and "=" in r.stdout:
            throttled = r.stdout.strip().split("=", 1)[1]
    except Exception:
        pass
    return {"board": model, "os_version": os_ver, "throttled": throttled, "ram_used_mb": ram_used, "ram_total_mb": ram_total}


@app.get("/api/v1/system/status")
async def system_status(_session: Dict = Depends(require_session)):
    temp = read_cpu_temp_c()
    t_state = camera.set_thermal_temp(temp)
    if t_state == "throttled":
        await publish_event("warn", "THERMAL_THROTTLE", persistent=True)
    elif t_state == "high":
        await publish_event("warn", "HIGH_TEMP", persistent=False)
    usage = shutil.disk_usage(DATA_DIR)
    batt = power.read_status()
    net = read_network_status()
    info = read_board_info()
    caps = camera.capabilities()
    now_utc = datetime.now(timezone.utc)
    return ok({
        "app_version": APP_VERSION,
        "cpu_temp_c": temp,
        "high_temp_warn": temp >= 70.0,
        "thermal_throttled": temp >= 75.0,
        "storage_free_gb": round(usage.free / (1024 ** 3), 2),
        "storage_total_gb": round(usage.total / (1024 ** 3), 2),
        "system_time_iso": now_utc.isoformat(),
        "system_year": now_utc.year,
        "network": net,
        "battery": batt,
        "board": info["board"],
        "os_version": info["os_version"],
        "throttled": info["throttled"],
        "ram_used_mb": info["ram_used_mb"],
        "ram_total_mb": info["ram_total_mb"],
        "camera": caps.__dict__,
        "camera_error": getattr(camera, "_last_error", ""),
        "camera_settings": {
            "aspect_ratio": camera.settings.aspect_ratio,
            "preview_width": camera.settings.preview_width,
            "capture_width": camera.settings.capture_width,
            "capture_height": camera.settings.capture_height,
            "zoom": camera.settings.zoom,
            "rotation_deg": camera.settings.rotation_deg,
            "hdr": camera.settings.hdr,
            "autofocus": camera.settings.autofocus,
            "auto_capture": camera.settings.auto_capture,
            "awb_mode": camera.settings.awb_mode,
        },
        "auto_capture": camera.auto_status(),
    })


@app.put("/api/v1/system/time")
async def set_system_time(payload: Dict, _session: Dict = Depends(require_session)):
    import subprocess
    iso = str(payload.get("iso", "")).strip()
    if not iso:
        return err("INVALID_TIME", "Missing ISO timestamp", 400)
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return err("INVALID_TIME", "Bad ISO timestamp format", 400)

    rtc_ok = power.sync_rtc_sd3078(dt)
    sys_ok = False
    try:
        formatted = dt.strftime("%Y-%m-%d %H:%M:%S")
        res = subprocess.run(["sudo", "-n", "/bin/date", "-u", "-s", formatted], capture_output=True, check=False)
        sys_ok = res.returncode == 0
    except Exception as exc:
        log.warning("System date sync warning: %s", exc)
    return ok({"synced_iso": dt.isoformat(), "rtc_0x32_synced": rtc_ok, "os_date_synced": sys_ok})


# --- Network / Wi-Fi / Hotspot ---
def _validate_ssid_pass(ssid: str, pwd: str) -> Optional[str]:
    if not ssid or len(ssid) > 64 or any(ord(c) < 32 for c in ssid):
        return "Invalid SSID (1-64 printable characters required)"
    if len(pwd) > 128 or "\x00" in pwd:
        return "Invalid password (max 128 characters)"
    return None


def _diag_network_env() -> Dict:
    import subprocess
    no_new_privs = False
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("NoNewPrivs:"):
                no_new_privs = line.split(":", 1)[1].strip() == "1"
                break
    except OSError:
        pass
    nm_path = _nmcli_bin()
    sudo_nm_ok = False
    sudo_err = ""
    try:
        chk = subprocess.run(["sudo", "-n", nm_path, "-v"], capture_output=True, text=True, timeout=2.0, check=False)
        sudo_nm_ok = chk.returncode == 0
        if not sudo_nm_ok:
            sudo_err = (chk.stderr or chk.stdout or "").strip()[:160]
    except Exception as exc:
        sudo_err = str(exc)
    return {
        "no_new_privs": no_new_privs,
        "sudo_nmcli_ok": sudo_nm_ok,
        "sudo_err": sudo_err,
        "nmcli_path": nm_path,
        "iw_path": shutil.which("iw") or "",
        "iwlist_path": shutil.which("iwlist") or "",
    }


def _parse_iw_scan(raw: str) -> List[Dict]:
    nets: List[Dict] = []
    seen = set()
    cur_ssid = ""
    cur_sig = 0
    cur_sec = "Open"

    def _flush():
        nonlocal cur_ssid, cur_sig, cur_sec
        if cur_ssid and cur_ssid not in seen:
            seen.add(cur_ssid)
            nets.append({"ssid": cur_ssid, "signal": cur_sig, "security": cur_sec, "active": False})
        cur_ssid = ""
        cur_sig = 0
        cur_sec = "Open"

    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("BSS "):
            _flush()
        elif s.startswith("SSID:"):
            cur_ssid = s.split(":", 1)[1].strip()
        elif s.startswith("signal:"):
            try:
                dbm = float(s.split(":", 1)[1].strip().split()[0])
                cur_sig = max(0, min(100, int(round((dbm + 100.0) * 2.0))))
            except ValueError:
                cur_sig = 0
        elif s.startswith("RSN:") or "WPA" in s:
            cur_sec = "WPA2"
    _flush()
    return nets


def _parse_iwlist_scan(raw: str) -> List[Dict]:
    import re
    nets: List[Dict] = []
    seen = set()
    cur_ssid = ""
    cur_sig = 0
    cur_sec = "Open"

    def _flush():
        nonlocal cur_ssid, cur_sig, cur_sec
        if cur_ssid and cur_ssid not in seen:
            seen.add(cur_ssid)
            nets.append({"ssid": cur_ssid, "signal": cur_sig, "security": cur_sec, "active": False})
        cur_ssid = ""
        cur_sig = 0
        cur_sec = "Open"

    for line in raw.splitlines():
        s = line.strip()
        if "Cell " in s and "Address:" in s:
            _flush()
        elif s.startswith("ESSID:"):
            cur_ssid = s.split(":", 1)[1].strip().strip('"')
        elif "Quality=" in s:
            m = re.search(r"Quality=(\d+)/(\d+)", s)
            if m:
                cur_sig = int(round((int(m.group(1)) / max(1, int(m.group(2)))) * 100))
        elif "Encryption key:on" in s:
            cur_sec = "WPA/WEP"
    _flush()
    return nets


@app.get("/api/v1/network/status")
async def network_status(_session: Dict = Depends(require_session)):
    import subprocess
    _net_cache["ts"] = 0.0
    st = read_network_status()
    diag = await asyncio.to_thread(_diag_network_env)
    ip_addr = ""
    nmcli_saved: List[str] = []
    try:
        r = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=1.0, check=False)
        if r.returncode == 0:
            ip_addr = r.stdout.strip().split(" ")[0] if r.stdout.strip() else ""
        r2 = subprocess.run([_nmcli_bin(), "-t", "-f", "NAME,TYPE", "connection", "show"], capture_output=True, text=True, timeout=1.5, check=False)
        if r2.returncode == 0:
            for line in r2.stdout.splitlines():
                parts = _split_nmcli_t(line)
                if len(parts) >= 2 and parts[1] in ("802-11-wireless", "wifi"):
                    if parts[0].lower() not in ("moscan-ap", "moscan-wifi-setup"):
                        nmcli_saved.append(parts[0])
    except Exception:
        pass

    profiles = _load_wifi_profiles()
    known_ssids = {p.get("ssid", "") for p in profiles}
    changed = False
    for name in nmcli_saved:
        # Resolve real SSID (handles Raspberry Pi Imager connections named "preconfigured")
        if name and name not in known_ssids:
            real_ssid = name
            try:
                rs = subprocess.run([_nmcli_bin(), "-g", "802-11-wireless.ssid", "connection", "show", name], capture_output=True, text=True, timeout=1.0, check=False)
                if rs.returncode == 0 and rs.stdout.strip():
                    real_ssid = rs.stdout.strip()
            except Exception:
                pass
            if real_ssid not in known_ssids:
                profiles.append({
                    "id": secrets.token_hex(6),
                    "ssid": real_ssid,
                    "con_name": name,
                    "password": "",
                    "source": "nmcli",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                })
                known_ssids.add(real_ssid)
                changed = True
    if changed:
        try:
            _save_wifi_profiles(profiles)
        except OSError as exc:
            log.warning("Could not persist imported nmcli profiles: %s", exc)

    masked_profiles = [
        {
            "id": p["id"],
            "ssid": p["ssid"],
            "con_name": p.get("con_name", p["ssid"]),
            "has_password": bool(p.get("password")),
            "active": st.get("wifi_connected", False) and (st.get("ssid") == p["ssid"] or st.get("ssid") == p.get("con_name")),
            "created_at": p.get("created_at", ""),
        }
        for p in profiles
        if p.get("ssid", "").lower() not in ("moscan-ap", "moscan-wifi-setup", "hotspot")
    ]
    return ok({**st, "ip": ip_addr, "saved": [p["ssid"] for p in masked_profiles], "profiles": masked_profiles, "diag": diag})


@app.post("/api/v1/network/scan")
async def network_scan(_session: Dict = Depends(require_session)):
    import subprocess

    def _parse_nmcli(stdout: str) -> List[Dict]:
        nets = []
        seen = set()
        for line in stdout.splitlines():
            parts = _split_nmcli_t(line)
            if len(parts) < 4:
                continue
            ssid = parts[0].strip()
            if not ssid or ssid in seen:
                continue
            seen.add(ssid)
            try:
                sig = int(parts[1] or 0)
            except ValueError:
                sig = 0
            nets.append({
                "ssid": ssid,
                "signal": sig,
                "security": parts[2].strip() or "Open",
                "active": parts[3].strip().lower() == "yes",
            })
        return nets

    def _scan():
        errors = []
        nm = _nmcli_bin()
        for cmd, t_sec in (
            (["sudo", "-n", nm, "-t", "-f", "SSID,SIGNAL,SECURITY,ACTIVE", "dev", "wifi", "list", "--rescan", "yes"], 9.0),
            (["sudo", "-n", nm, "-t", "-f", "SSID,SIGNAL,SECURITY,ACTIVE", "dev", "wifi", "list", "--rescan", "auto"], 5.0),
            ([nm, "-t", "-f", "SSID,SIGNAL,SECURITY,ACTIVE", "dev", "wifi", "list", "--rescan", "no"], 3.0),
        ):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=t_sec, check=False)
                if r.returncode == 0 and r.stdout.strip():
                    nets = [n for n in _parse_nmcli(r.stdout) if n["ssid"].lower() not in ("moscan-ap", "moscan-wifi-setup")]
                    if nets:
                        nets.sort(key=lambda x: (-int(x["active"]), -x["signal"]))
                        return nets, "", "nmcli"
                elif r.returncode != 0:
                    err_t = (r.stderr or r.stdout or "").strip()
                    if err_t:
                        errors.append(err_t)
            except Exception as exc:
                errors.append(str(exc))

        # Fallback 2: direct kernel scan via iw
        iw_bin = shutil.which("iw") or "/usr/sbin/iw"
        if Path(iw_bin).exists():
            try:
                r_iw = subprocess.run(["sudo", "-n", iw_bin, "dev", "wlan0", "scan"], capture_output=True, text=True, timeout=7.0, check=False)
                if r_iw.returncode == 0 and r_iw.stdout.strip():
                    nets = [n for n in _parse_iw_scan(r_iw.stdout) if n["ssid"].lower() != "moscan-ap"]
                    if nets:
                        nets.sort(key=lambda x: -x["signal"])
                        return nets, "", "iw"
                elif r_iw.returncode != 0 and (r_iw.stderr or "").strip():
                    errors.append(r_iw.stderr.strip())
            except Exception as exc:
                errors.append(str(exc))

        # Fallback 3: iwlist
        iwl_bin = shutil.which("iwlist") or "/sbin/iwlist"
        if Path(iwl_bin).exists():
            try:
                r_il = subprocess.run(["sudo", "-n", iwl_bin, "wlan0", "scan"], capture_output=True, text=True, timeout=7.0, check=False)
                if r_il.returncode == 0 and r_il.stdout.strip():
                    nets = [n for n in _parse_iwlist_scan(r_il.stdout) if n["ssid"].lower() != "moscan-ap"]
                    if nets:
                        nets.sort(key=lambda x: -x["signal"])
                        return nets, "", "iwlist"
            except Exception as exc:
                errors.append(str(exc))

        return [], (errors[0] if errors else ""), "none"

    st = read_network_status()
    diag = await asyncio.to_thread(_diag_network_env)
    nets, error_msg, source = await asyncio.to_thread(_scan)
    hint = ""
    if diag["no_new_privs"]:
        hint = "no_new_privs"
    elif not diag["sudo_nmcli_ok"] and not nets:
        hint = "sudo_required"
    elif st.get("hotspot_active") and not nets:
        hint = "hotspot_active"
    if error_msg and not nets and hint in ("", "no_new_privs", "sudo_required"):
        return err("WIFI_SCAN_FAILED", error_msg, 500)
    return ok({"items": nets, "hint": hint, "source": source, "diag": diag})


@app.get("/api/v1/network/wifi/{profile_id}/password")
async def network_reveal_wifi_password(profile_id: str, _session: Dict = Depends(require_session)):
    import subprocess
    profiles = _load_wifi_profiles()
    prof = next((p for p in profiles if p["id"] == profile_id), None)
    if not prof:
        return err("NOT_FOUND", "Wi-Fi profile not found", 404)
    pwd = prof.get("password", "")
    # If imported from nmcli without cached password, try reading psk via sudo nmcli
    if not pwd:
        lookup_name = prof.get("con_name") or prof["ssid"]
        r = await asyncio.to_thread(lambda: subprocess.run(
            ["sudo", "-n", _nmcli_bin(), "-s", "-g", "802-11-wireless-security.psk", "connection", "show", lookup_name],
            capture_output=True, text=True, timeout=4.0, check=False
        ))
        if r.returncode != 0 and lookup_name != prof["ssid"]:
            r = await asyncio.to_thread(lambda: subprocess.run(
                ["sudo", "-n", _nmcli_bin(), "-s", "-g", "802-11-wireless-security.psk", "connection", "show", prof["ssid"]],
                capture_output=True, text=True, timeout=4.0, check=False
            ))
        if r.returncode == 0 and r.stdout.strip():
            pwd = r.stdout.strip()
            prof["password"] = pwd
            try:
                _save_wifi_profiles(profiles)
            except OSError:
                pass
    return ok({"id": profile_id, "ssid": prof["ssid"], "password": pwd})


def _get_active_wifi_conn(nm: str) -> Optional[Dict]:
    import subprocess
    try:
        res = subprocess.run(
            [nm, "-t", "-f", "UUID,NAME,TYPE,DEVICE", "connection", "show", "--active"],
            capture_output=True, text=True, timeout=2.5, check=False
        )
        if res.returncode != 0:
            return None
        for line in res.stdout.splitlines():
            parts = _split_nmcli_t(line)
            if len(parts) >= 4 and parts[2] in ("802-11-wireless", "wifi"):
                uuid_val, name = parts[0], parts[1]
                is_ap = ("hotspot" in name.lower()) or ("moscan-ap" in name.lower()) or ("moscan-wifi-setup" in name.lower())
                real_ssid = name
                if not is_ap:
                    rs = subprocess.run([nm, "-g", "802-11-wireless.ssid", "connection", "show", uuid_val], capture_output=True, text=True, timeout=1.5, check=False)
                    if rs.returncode == 0 and rs.stdout.strip():
                        real_ssid = rs.stdout.strip()
                return {"uuid": uuid_val, "name": name, "ssid": real_ssid, "is_hotspot": is_ap}
    except Exception:
        pass
    return None


def _get_nmcli_wifi_psk(nm: str, conn_ref: str) -> str:
    import subprocess
    try:
        r = subprocess.run(
            ["sudo", "-n", nm, "-s", "-g", "802-11-wireless-security.psk", "connection", "show", conn_ref],
            capture_output=True, text=True, timeout=3.0, check=False
        )
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:
        pass
    return ""


def _wait_wlan_ready(nm: str, expect_ref: str = "", timeout_sec: float = 8.0) -> bool:
    import subprocess
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        cur = _get_active_wifi_conn(nm)
        if cur:
            if not expect_ref or cur["uuid"] == expect_ref or cur["name"] == expect_ref or cur["ssid"] == expect_ref:
                r = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=1.0, check=False)
                if r.returncode == 0 and r.stdout.strip():
                    return True
        time.sleep(0.8)
    return False


def _restore_wifi_psk(nm: str, conn_ref: str, old_pwd: str) -> None:
    import subprocess
    if old_pwd:
        subprocess.run(["sudo", "-n", nm, "con", "modify", conn_ref, "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", old_pwd], capture_output=True, check=False)
    else:
        subprocess.run(["sudo", "-n", nm, "con", "modify", conn_ref, "wifi-sec.key-mgmt", "none"], capture_output=True, check=False)


def _rollback_wifi(nm: str, prev: Optional[Dict], exclude_refs: Optional[set] = None) -> str:
    import subprocess
    excl = {x for x in (exclude_refs or set()) if x}
    # 1) Try restoring the exact previous active connection UUID
    if prev and prev.get("uuid"):
        r = subprocess.run(["sudo", "-n", nm, "con", "up", "uuid", prev["uuid"]], capture_output=True, text=True, timeout=22.0, check=False)
        if r.returncode == 0 and _wait_wlan_ready(nm, prev["uuid"], 6.0):
            return f"restored:{prev.get('ssid') or prev.get('name')}"
    # 2) Try any other saved Wi-Fi connection (skip excluded failed ones and hotspot)
    r_list = subprocess.run([nm, "-t", "-f", "UUID,NAME,TYPE", "connection", "show"], capture_output=True, text=True, timeout=3.0, check=False)
    if r_list.returncode == 0:
        for line in r_list.stdout.splitlines():
            parts = _split_nmcli_t(line)
            if len(parts) < 3 or parts[2] not in ("802-11-wireless", "wifi"):
                continue
            u, n = parts[0], parts[1]
            if n.lower() == "moscan-ap" or "hotspot" in n.lower():
                continue
            if u in excl or n in excl or (prev and u == prev.get("uuid")):
                continue
            rs = subprocess.run([nm, "-g", "802-11-wireless.ssid", "connection", "show", u], capture_output=True, text=True, timeout=1.5, check=False)
            cand_ssid = rs.stdout.strip() if rs.returncode == 0 else n
            if cand_ssid in excl:
                continue
            ru = subprocess.run(["sudo", "-n", nm, "con", "up", "uuid", u], capture_output=True, text=True, timeout=22.0, check=False)
            if ru.returncode == 0 and _wait_wlan_ready(nm, u, 6.0):
                return f"fallback_wifi:{cand_ssid}"
    # 3) Last resort: bring up (or recreate) 2.4GHz MoScan-AP hotspot so device stays reachable
    hs_ok, _hs_msg = _enable_hotspot(nm)
    if hs_ok:
        return "fallback_hotspot:MoScan-AP"
    return ""


def _enable_hotspot(nm: str) -> tuple:
    import subprocess
    if not (shutil.which("dnsmasq") or Path("/usr/sbin/dnsmasq").exists() or Path("/usr/bin/dnsmasq").exists()):
        return False, "dnsmasq-base is not installed. Run: sudo apt-get install -y dnsmasq-base"
    subprocess.run(["sudo", "-n", nm, "radio", "wifi", "on"], capture_output=True, text=True, timeout=5.0, check=False)
    # 1) Try existing MoScan-AP profile first
    rh = subprocess.run(["sudo", "-n", nm, "con", "up", "MoScan-AP"], capture_output=True, text=True, timeout=20.0, check=False)
    if rh.returncode == 0:
        return True, "MoScan-AP active"
    first_err = (rh.stderr or rh.stdout or "").strip()
    # 2) Recreate clean 2.4GHz local Wi-Fi Setup AP for Pi Zero 2 W (for mobile Wi-Fi setup only, NOT internet sharing).
    # Note: ipv4.method=shared is only used to run NetworkManager's built-in local DHCP (dnsmasq-base) at 10.42.0.1/24.
    subprocess.run(["sudo", "-n", nm, "con", "delete", "MoScan-AP"], capture_output=True, text=True, timeout=5.0, check=False)
    add_r = subprocess.run(
        ["sudo", "-n", nm, "con", "add", "type", "wifi", "ifname", "wlan0", "con-name", "MoScan-AP", "autoconnect", "no", "ssid", "MoScan-WiFi-Setup"],
        capture_output=True, text=True, timeout=8.0, check=False
    )
    if add_r.returncode == 0:
        subprocess.run(
            [
                "sudo", "-n", nm, "con", "modify", "MoScan-AP",
                "802-11-wireless.mode", "ap",
                "802-11-wireless.band", "bg",
                "802-11-wireless.channel", "6",
                "802-11-wireless.hidden", "no",
                "802-11-wireless.powersave", "2",
                "ipv4.method", "shared",
                "ipv4.addresses", "10.42.0.1/24",
                "ipv4.never-default", "yes",
                "ipv6.method", "ignore",
                "wifi-sec.key-mgmt", "wpa-psk",
                "wifi-sec.proto", "rsn",
                "wifi-sec.pairwise", "ccmp",
                "wifi-sec.group", "ccmp",
                "wifi-sec.psk", "moscan1234",
            ],
            capture_output=True, text=True, timeout=8.0, check=False
        )
        subprocess.run(["sudo", "-n", nm, "dev", "disconnect", "wlan0"], capture_output=True, text=True, timeout=6.0, check=False)
        rh2 = subprocess.run(["sudo", "-n", nm, "con", "up", "MoScan-AP"], capture_output=True, text=True, timeout=22.0, check=False)
        if rh2.returncode == 0:
            return True, "MoScan-AP active"
        # 3) Retry without forcing channel 6 (regulatory domain fallback)
        subprocess.run(["sudo", "-n", nm, "con", "modify", "MoScan-AP", "802-11-wireless.channel", ""], capture_output=True, text=True, timeout=5.0, check=False)
        rh3 = subprocess.run(["sudo", "-n", nm, "con", "up", "MoScan-AP"], capture_output=True, text=True, timeout=22.0, check=False)
        if rh3.returncode == 0:
            return True, "MoScan-AP active"
        last_err = (rh3.stderr or rh3.stdout or rh2.stderr or rh2.stdout or first_err).strip()
    else:
        last_err = (add_r.stderr or add_r.stdout or first_err).strip()
    # 4) Final fallback: nmcli hotspot shorthand with explicit 2.4GHz band
    rh4 = subprocess.run(
        ["sudo", "-n", nm, "dev", "wifi", "hotspot", "ifname", "wlan0", "con-name", "MoScan-AP", "band", "bg", "ssid", "MoScan-WiFi-Setup", "password", "moscan1234"],
        capture_output=True, text=True, timeout=22.0, check=False
    )
    if rh4.returncode == 0:
        return True, "MoScan-AP active"
    # Reconnect autoconnect Wi-Fi so a failed Hotspot start never strands the Pi offline
    subprocess.run(["sudo", "-n", nm, "dev", "connect", "wlan0"], capture_output=True, text=True, timeout=15.0, check=False)
    return False, (rh4.stderr or rh4.stdout or last_err or "HOTSPOT_FAILED").strip()


def _upsert_nmcli_wifi(nm: str, con_name: str, ssid: str, use_pwd: str) -> str:
    import subprocess
    try:
        chk = subprocess.run(["sudo", "-n", nm, "con", "show", con_name], capture_output=True, text=True, check=False)
        if chk.returncode == 0:
            res = subprocess.run(["sudo", "-n", nm, "con", "modify", con_name, "connection.autoconnect", "yes", "802-11-wireless.ssid", ssid], capture_output=True, text=True, check=False)
            if use_pwd:
                res = subprocess.run(["sudo", "-n", nm, "con", "modify", con_name, "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", use_pwd], capture_output=True, text=True, check=False)
            return "" if res.returncode == 0 else (res.stderr or res.stdout or "").strip()
        cmd_add = ["sudo", "-n", nm, "con", "add", "type", "wifi", "ifname", "wlan0", "con-name", con_name, "ssid", ssid, "connection.autoconnect", "yes"]
        if use_pwd:
            cmd_add += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", use_pwd]
        res = subprocess.run(cmd_add, capture_output=True, text=True, check=False)
        return "" if res.returncode == 0 else (res.stderr or res.stdout or "").strip()
    except Exception as exc:
        return str(exc)


@app.post("/api/v1/network/wifi")
async def network_save_or_connect_wifi(payload: Dict, _session: Dict = Depends(require_session)):
    import subprocess
    ssid = str(payload.get("ssid", "")).strip()
    pwd = str(payload.get("password", ""))
    do_connect = bool(payload.get("connect", True))
    v_err = _validate_ssid_pass(ssid, pwd)
    if v_err:
        return err("INVALID_INPUT", v_err, 400)

    profiles = _load_wifi_profiles()
    existing = next((p for p in profiles if p["ssid"] == ssid), None)
    old_saved_pwd = existing.get("password", "") if existing else ""
    con_name = (existing.get("con_name") or ssid) if existing else ssid
    effective_pwd = pwd or old_saved_pwd

    if not do_connect:
        if existing:
            if pwd or not existing.get("password"):
                existing["password"] = pwd
            existing["updated_at"] = datetime.now(timezone.utc).isoformat()
            profile_id = existing["id"]
        else:
            profile_id = secrets.token_hex(6)
            profiles.append({
                "id": profile_id,
                "ssid": ssid,
                "con_name": con_name,
                "password": pwd,
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
        try:
            _save_wifi_profiles(profiles)
        except OSError as exc:
            return err("PROFILE_WRITE_FAILED", f"Cannot write wifi_profiles.json: {exc}", 500)
        nm_warn = await asyncio.to_thread(_upsert_nmcli_wifi, _nmcli_bin(), con_name, ssid, effective_pwd)
        return ok({"saved": True, "connected": False, "id": profile_id, "ssid": ssid, "nmcli_warning": nm_warn})

    def _connect_with_rollback():
        nm = _nmcli_bin()
        prev = _get_active_wifi_conn(nm)
        same_as_prev = bool(prev and (prev["ssid"] == ssid or prev["name"] == con_name))
        prev_psk = _get_nmcli_wifi_psk(nm, prev["uuid"]) if same_as_prev and prev else ""
        # Check whether target connection already existed before this attempt
        existed_before = subprocess.run(["sudo", "-n", nm, "con", "show", con_name], capture_output=True, check=False).returncode == 0
        target_ref = prev["uuid"] if same_as_prev and prev else con_name

        # Upsert profile first (keep autoconnect yes) and try bringing it up
        if same_as_prev and prev:
            if effective_pwd:
                _upsert_nmcli_wifi(nm, prev["uuid"], ssid, effective_pwd)
            res = subprocess.run(["sudo", "-n", nm, "con", "up", "uuid", prev["uuid"]], capture_output=True, text=True, timeout=25.0, check=False)
            ok_up = (res.returncode == 0) and _wait_wlan_ready(nm, prev["uuid"], 8.0)
            err_txt = (res.stderr or res.stdout or "CONNECT_FAILED").strip()
        elif not effective_pwd and existed_before:
            # Already stored in NetworkManager (e.g. "preconfigured"): bring up directly without wiping stored PSK
            res = subprocess.run(["sudo", "-n", nm, "con", "up", con_name], capture_output=True, text=True, timeout=25.0, check=False)
            ok_up = (res.returncode == 0) and _wait_wlan_ready(nm, ssid, 8.0)
            err_txt = (res.stderr or res.stdout or "CONNECT_FAILED").strip()
        else:
            cmd = ["sudo", "-n", nm, "dev", "wifi", "connect", ssid]
            if effective_pwd:
                cmd += ["password", effective_pwd]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=25.0, check=False)
            ok_up = (res.returncode == 0) and _wait_wlan_ready(nm, ssid, 8.0)
            err_txt = (res.stderr or res.stdout or "").strip()
            if not ok_up:
                _upsert_nmcli_wifi(nm, con_name, ssid, effective_pwd)
                res2 = subprocess.run(["sudo", "-n", nm, "con", "up", con_name], capture_output=True, text=True, timeout=22.0, check=False)
                ok_up = (res2.returncode == 0) and _wait_wlan_ready(nm, ssid, 8.0)
                if not ok_up:
                    err_txt = err_txt or (res2.stderr or res2.stdout or "CONNECT_FAILED").strip()

        if ok_up:
            return True, "Connected", ""

        # Failed! Roll back cleanly so Pi never stays disconnected
        if same_as_prev and prev:
            _restore_wifi_psk(nm, prev["uuid"], prev_psk)
            rb = _rollback_wifi(nm, prev, exclude_refs=set())
        else:
            # Disable autoconnect on newly created broken profile so reboot won't trap the Pi
            if not existed_before:
                subprocess.run(["sudo", "-n", nm, "con", "modify", con_name, "connection.autoconnect", "no"], capture_output=True, check=False)
                subprocess.run(["sudo", "-n", nm, "con", "delete", con_name], capture_output=True, check=False)
            rb = _rollback_wifi(nm, prev, exclude_refs={ssid, target_ref})
        return False, err_txt or "CONNECT_FAILED", rb

    ok_flag, msg, rollback = await asyncio.to_thread(_connect_with_rollback)
    _net_cache["ts"] = 0.0

    # Save profile in JSON; if connecting to the SAME active network failed and rolled back, keep its working password
    if ok_flag or not existing:
        if existing:
            if pwd or not existing.get("password"):
                existing["password"] = pwd
            existing["updated_at"] = datetime.now(timezone.utc).isoformat()
            profile_id = existing["id"]
        else:
            profile_id = secrets.token_hex(6)
            profiles.append({
                "id": profile_id,
                "ssid": ssid,
                "con_name": con_name,
                "password": "" if (not ok_flag and not pwd) else pwd,
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
        try:
            _save_wifi_profiles(profiles)
        except OSError as exc:
            log.warning("Could not write wifi_profiles.json: %s", exc)
    else:
        profile_id = existing["id"]

    if not ok_flag:
        rb_note = ""
        if rollback.startswith("restored:"):
            rb_note = f" | Rolled back to: {rollback.split(':', 1)[1]}"
        elif rollback.startswith("fallback_wifi:"):
            rb_note = f" | Fallback Wi-Fi: {rollback.split(':', 1)[1]}"
        elif rollback.startswith("fallback_hotspot:"):
            rb_note = " | Fallback hotspot active: MoScan-AP"
        return err("WIFI_CONNECT_FAILED", f"{msg}{rb_note}", 500)
    return ok({"saved": True, "connected": True, "id": profile_id, "ssid": ssid})


@app.put("/api/v1/network/wifi/{profile_id}")
async def network_update_wifi(profile_id: str, payload: Dict, _session: Dict = Depends(require_session)):
    import subprocess
    profiles = _load_wifi_profiles()
    prof = next((p for p in profiles if p["id"] == profile_id), None)
    if not prof:
        return err("NOT_FOUND", "Wi-Fi profile not found", 404)

    old_ssid = prof["ssid"]
    old_con = prof.get("con_name") or old_ssid
    old_pwd = prof.get("password", "")
    new_ssid = str(payload.get("ssid", old_ssid)).strip()
    new_pwd = payload.get("password")
    effective_pwd = old_pwd if new_pwd is None else str(new_pwd)
    v_err = _validate_ssid_pass(new_ssid, effective_pwd)
    if v_err:
        return err("INVALID_INPUT", v_err, 400)

    def _safe_update_nm():
        nm = _nmcli_bin()
        prev = _get_active_wifi_conn(nm)
        is_active = bool(prev and (prev["name"] in (old_con, old_ssid) or prev["ssid"] == old_ssid))

        if not is_active:
            # Safe offline update: update existing connection by con_name/UUID without breaking active network
            target_con = old_con if old_ssid == new_ssid else new_ssid
            err_msg = _upsert_nmcli_wifi(nm, target_con, new_ssid, effective_pwd)
            if old_ssid != new_ssid and old_con != new_ssid:
                subprocess.run(["sudo", "-n", nm, "con", "delete", old_con], capture_output=True, check=False)
                if old_ssid != old_con:
                    subprocess.run(["sudo", "-n", nm, "con", "delete", old_ssid], capture_output=True, check=False)
            return True, "", target_con, err_msg

        # Active network edit: verify the new settings work BEFORE deleting old connection or committing profile!
        prev_uuid = prev["uuid"]
        prev_psk = _get_nmcli_wifi_psk(nm, prev_uuid) or old_pwd
        if old_ssid == new_ssid:
            # Same SSID (password change): back up PSK, apply, reconnect, roll back on failure
            _upsert_nmcli_wifi(nm, prev_uuid, new_ssid, effective_pwd)
            r = subprocess.run(["sudo", "-n", nm, "con", "up", "uuid", prev_uuid], capture_output=True, text=True, timeout=25.0, check=False)
            if r.returncode == 0 and _wait_wlan_ready(nm, prev_uuid, 8.0):
                return True, "", prev["name"], ""
            err_txt = (r.stderr or r.stdout or "RECONNECT_FAILED").strip()
            _restore_wifi_psk(nm, prev_uuid, prev_psk)
            rb = _rollback_wifi(nm, prev, exclude_refs=set())
            return False, rb, old_con, err_txt
        else:
            # SSID changed while connected: add NEW connection without deleting OLD one first!
            temp_con = new_ssid
            add_err = _upsert_nmcli_wifi(nm, temp_con, new_ssid, effective_pwd)
            if add_err:
                return False, f"restored:{old_ssid}", old_con, add_err
            r = subprocess.run(["sudo", "-n", nm, "con", "up", temp_con], capture_output=True, text=True, timeout=25.0, check=False)
            if r.returncode == 0 and _wait_wlan_ready(nm, new_ssid, 8.0):
                # Verified! Now safe to remove old connection UUID
                subprocess.run(["sudo", "-n", nm, "con", "delete", prev_uuid], capture_output=True, check=False)
                return True, "", temp_con, ""
            err_txt = (r.stderr or r.stdout or "CONNECT_FAILED").strip()
            # Failed! Delete broken new connection and restore old working UUID
            subprocess.run(["sudo", "-n", nm, "con", "delete", temp_con], capture_output=True, check=False)
            rb = _rollback_wifi(nm, prev, exclude_refs={temp_con, new_ssid})
            return False, rb, old_con, err_txt

    ok_upd, rollback, final_con, msg = await asyncio.to_thread(_safe_update_nm)
    _net_cache["ts"] = 0.0
    if not ok_upd:
        rb_note = ""
        if rollback.startswith("restored:"):
            rb_note = f" | Rolled back to: {rollback.split(':', 1)[1]}"
        elif rollback.startswith("fallback_wifi:"):
            rb_note = f" | Fallback Wi-Fi: {rollback.split(':', 1)[1]}"
        elif rollback.startswith("fallback_hotspot:"):
            rb_note = " | Fallback hotspot active: MoScan-AP"
        return err("WIFI_EDIT_ROLLBACK", f"{msg}{rb_note}", 500)

    prof["ssid"] = new_ssid
    prof["con_name"] = final_con
    prof["password"] = effective_pwd
    prof["updated_at"] = datetime.now(timezone.utc).isoformat()
    _save_wifi_profiles(profiles)
    return ok({"updated": True, "id": profile_id, "ssid": new_ssid, "warning": msg})


@app.delete("/api/v1/network/wifi/{target}")
async def network_delete_wifi(target: str, _session: Dict = Depends(require_session)):
    import subprocess
    profiles = _load_wifi_profiles()
    prof = next((p for p in profiles if p["id"] == target or p["ssid"] == target or p.get("con_name") == target), None)
    ssid = prof["ssid"] if prof else target
    con_name = prof.get("con_name", ssid) if prof else target

    def _delete_nm():
        nm = _nmcli_bin()
        deleted_any = False
        last_err = ""
        # Collect matching UUIDs by connection NAME or real 802-11-wireless.ssid (covers "preconfigured"!)
        targets = set([ssid, con_name])
        r_list = subprocess.run([nm, "-t", "-f", "UUID,NAME,TYPE", "connection", "show"], capture_output=True, text=True, timeout=3.0, check=False)
        to_del = []
        if r_list.returncode == 0:
            for line in r_list.stdout.splitlines():
                parts = _split_nmcli_t(line)
                if len(parts) >= 3 and parts[2] in ("802-11-wireless", "wifi"):
                    u, n = parts[0], parts[1]
                    if n.lower() == "moscan-ap":
                        continue
                    if n in targets:
                        to_del.append(u)
                    else:
                        rs = subprocess.run([nm, "-g", "802-11-wireless.ssid", "connection", "show", u], capture_output=True, text=True, timeout=1.5, check=False)
                        if rs.returncode == 0 and rs.stdout.strip() in targets:
                            to_del.append(u)
        if not to_del:
            to_del = list(targets)
        for item in to_del:
            res = subprocess.run(["sudo", "-n", nm, "con", "delete", item], capture_output=True, text=True, timeout=5.0, check=False)
            if res.returncode == 0:
                deleted_any = True
            else:
                msg = (res.stderr or res.stdout or "").strip()
                if msg and "not found" not in msg.lower() and "unknown connection" not in msg.lower():
                    last_err = msg
        return deleted_any, last_err

    deleted_nm, nm_err = await asyncio.to_thread(_delete_nm)
    # Always report sudo/nmcli error instead of letting network_status silently re-import the deleted network
    if nm_err:
        return err("WIFI_DELETE_FAILED", nm_err, 500)
    if prof:
        profiles = [p for p in profiles if p["id"] != prof["id"]]
        try:
            _save_wifi_profiles(profiles)
        except OSError as exc:
            return err("PROFILE_WRITE_FAILED", str(exc), 500)
    _net_cache["ts"] = 0.0
    if not prof and not deleted_nm:
        return err("WIFI_DELETE_FAILED", "Connection not found in nmcli", 404)
    return ok({"deleted": ssid, "nmcli_deleted": deleted_nm})


@app.post("/api/v1/network/hotspot")
async def network_hotspot(payload: Dict, _session: Dict = Depends(require_session)):
    import subprocess
    enabled = bool(payload.get("enabled", True))
    nm = _nmcli_bin()

    if enabled:
        # Fast pre-check so missing dnsmasq-base returns an instant, clear error before disconnecting wlan0
        if not (shutil.which("dnsmasq") or Path("/usr/sbin/dnsmasq").exists() or Path("/usr/bin/dnsmasq").exists()):
            return err("HOTSPOT_ERROR", "dnsmasq-base is not installed. Run: sudo apt-get install -y dnsmasq-base", 500)

        def _bg_start():
            time.sleep(0.45)
            ok_s, msg_s = _enable_hotspot(nm)
            _net_cache["ts"] = 0.0
            if not ok_s:
                log.warning("Setup AP start failed: %s", msg_s)

        threading.Thread(target=_bg_start, daemon=True).start()
        return ok({"hotspot_active": True, "transitioning": True, "ssid": "MoScan-AP", "ip": "10.42.0.1", "message": "Starting MoScan-AP"})

    def _bg_stop():
        time.sleep(0.45)
        subprocess.run(["sudo", "-n", nm, "con", "down", "MoScan-AP"], capture_output=True, text=True, timeout=10.0, check=False)
        subprocess.run(["sudo", "-n", nm, "dev", "connect", "wlan0"], capture_output=True, text=True, timeout=15.0, check=False)
        _net_cache["ts"] = 0.0

    threading.Thread(target=_bg_stop, daemon=True).start()
    return ok({"hotspot_active": False, "transitioning": True, "ssid": "", "ip": "", "message": "Stopping MoScan-AP"})


def _handle_button_event(ev: Optional[str]) -> None:
    import subprocess
    if not ev:
        return
    if ev == "CAPTURE":
        _publish_event_threadsafe("info", "CAPTURING")
        try:
            camera.start()
            _auto_capture_save_callback()
            _publish_event_threadsafe("success", "SAVED")
        except Exception as exc:
            log.warning("Button capture error: %s", exc)
            _publish_event_threadsafe("error", "CAMERA_ERROR")
    elif ev == "HOLD_5S":
        _blink_board_led(times=2, interval_s=0.18)
        _publish_event_threadsafe("info", "BUTTON_HOLD_5S")
    elif ev == "HOLD_20S":
        _blink_board_led(times=5, interval_s=0.07)
        _publish_event_threadsafe("warn", "BUTTON_HOLD_20S")
    elif ev == "TOGGLE_HOTSPOT":
        nm = _nmcli_bin()
        cur = _get_active_wifi_conn(nm)
        if cur and cur.get("is_hotspot"):
            subprocess.run(["sudo", "-n", nm, "con", "down", "MoScan-AP"], capture_output=True, text=True, timeout=10.0, check=False)
            subprocess.run(["sudo", "-n", nm, "dev", "connect", "wlan0"], capture_output=True, text=True, timeout=15.0, check=False)
            _publish_event_threadsafe("info", "HOTSPOT_OFF")
        else:
            _enable_hotspot(nm)
            _publish_event_threadsafe("ok", "HOTSPOT_ON")
        _net_cache["ts"] = 0.0
    elif ev == "CANCELLED":
        _publish_event_threadsafe("info", "BUTTON_CANCELLED")
    elif ev == "FACTORY_RESET_ARMED":
        log.warning("Physical button 30s held: 10s confirmation window armed")
        _blink_board_led(times=50, interval_s=0.10)
        _publish_event_threadsafe("warn", "FACTORY_RESET_ARMED")
    elif ev == "FACTORY_RESET_CANCELLED":
        _publish_event_threadsafe("info", "FACTORY_RESET_CANCELLED")
    elif ev == "FACTORY_RESET":
        log.warning("Physical button factory reset confirmed!")
        pending_reset_marker.write_text("pending", encoding="utf-8")
        _perform_factory_reset()
        _publish_event_threadsafe("error", "FACTORY_RESET")


def _button_monitor_loop() -> None:
    """Polls physical button events (0x57 I2C or MOSCAN_BUTTON_GPIO) in the background."""
    while True:
        try:
            ev = power.poll_button_event()
            _handle_button_event(ev)
        except Exception as exc:
            log.debug("Button loop error: %s", exc)
        time.sleep(0.15)


def _map_pisugar_tap_event(line: str) -> Optional[str]:
    t = line.strip().lower()
    if t == "single":
        return "CAPTURE"
    if t == "long":
        return "TOGGLE_HOTSPOT"
    if t == "double":
        return "CAPTURE"
    return None


def _pisugar_button_listener() -> None:
    """Listens for PiSugar 2 button tap events pushed on pisugar-server TCP 127.0.0.1:8423."""
    import socket
    while True:
        try:
            with socket.create_connection(("127.0.0.1", 8423), timeout=15.0) as sock:
                sock.settimeout(30.0)
                buf = ""
                while True:
                    try:
                        chunk = sock.recv(256)
                        if not chunk:
                            break
                        buf += chunk.decode("utf-8", errors="ignore")
                        while "\n" in buf:
                            line, buf = buf.split("\n", 1)
                            ev = _map_pisugar_tap_event(line)
                            if ev == "TOGGLE_HOTSPOT":
                                _handle_button_event("HOLD_5S")
                            if ev:
                                _handle_button_event(ev)
                    except socket.timeout:
                        continue
        except Exception:
            time.sleep(2.0)


# --- Tailscale ---
def _tailscale_bin() -> str:
    return shutil.which("tailscale") or "/usr/bin/tailscale"


def _extract_ts_url(text: str) -> str:
    import re
    m = re.search(r"https://login\.tailscale\.com/\S+", text or "")
    return m.group(0).rstrip(".,)") if m else ""


@app.get("/api/v1/tailscale/status")
async def tailscale_status(_session: Dict = Depends(require_session)):
    import subprocess
    if shutil.which("tailscale") is None and not Path("/usr/bin/tailscale").exists():
        return ok({"installed": False, "status": "not_installed", "ip": "", "dns_name": "", "account": "", "auth_url": ""})
    try:
        r = await asyncio.to_thread(lambda: subprocess.run([_tailscale_bin(), "status", "--json"], capture_output=True, text=True, timeout=3.0, check=False))
        if r.returncode != 0 or not r.stdout.strip():
            return ok({"installed": True, "status": "stopped", "ip": "", "dns_name": "", "account": "", "auth_url": "", "detail": (r.stderr or "").strip()[:160]})
        data = json.loads(r.stdout)
        backend = str(data.get("BackendState", "Stopped")).lower()
        self_node = data.get("Self") or {}
        ips = self_node.get("TailscaleIPs") or []
        dns = str(self_node.get("DNSName", "")).rstrip(".")
        auth_url = str(data.get("AuthURL", ""))
        account = ""
        users = data.get("User") or {}
        uid = str(self_node.get("UserID", ""))
        if uid and uid in users:
            account = str(users[uid].get("LoginName", ""))
        return ok({"installed": True, "status": backend, "ip": ips[0] if ips else "", "dns_name": dns, "account": account, "auth_url": auth_url})
    except Exception as exc:
        return ok({"installed": True, "status": "error", "ip": "", "dns_name": "", "account": "", "auth_url": "", "detail": str(exc)})


@app.post("/api/v1/tailscale/{action}")
async def tailscale_action(action: str, _session: Dict = Depends(require_session)):
    import subprocess
    if action not in ("up", "down", "logout", "link"):
        return err("INVALID_ACTION", "Unknown tailscale action", 400)
    ts_bin = _tailscale_bin()
    if not Path(ts_bin).exists():
        return err("TAILSCALE_NOT_INSTALLED", "Install Tailscale first: curl -fsSL https://tailscale.com/install.sh | sh", 404)

    if action in ("up", "link"):
        log_path = DATA_DIR / "tailscale_up.log"

        def _start_ts_up():
            try:
                f = open(log_path, "w+", encoding="utf-8")
                os.chmod(log_path, 0o600)
                proc = subprocess.Popen(
                    ["sudo", "-n", ts_bin, "up"],
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
            except Exception as exc:
                return False, "", str(exc)

            # Wait up to 5s for either immediate success, error, or interactive login AuthURL
            deadline = time.monotonic() + 5.0
            auth_url = ""
            output = ""
            while time.monotonic() < deadline:
                time.sleep(0.4)
                try:
                    output = log_path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    output = ""
                auth_url = _extract_ts_url(output)
                if auth_url:
                    return True, auth_url, "Open the login link to authorize this Raspberry Pi"
                # Also check tailscale status --json for AuthURL
                try:
                    st_r = subprocess.run([ts_bin, "status", "--json"], capture_output=True, text=True, timeout=2.0, check=False)
                    if st_r.returncode == 0 and st_r.stdout.strip():
                        sd = json.loads(st_r.stdout)
                        if sd.get("AuthURL"):
                            return True, str(sd["AuthURL"]), "Open the login link to authorize this Raspberry Pi"
                        if str(sd.get("BackendState", "")).lower() == "running":
                            return True, "", "Connected"
                except Exception:
                    pass
                if proc.poll() is not None:
                    if proc.returncode == 0:
                        return True, auth_url, (output.strip()[:240] or "Connected")
                    return False, "", (output.strip()[:240] or "SUDO_REQUIRED")
            return True, auth_url, (output.strip()[:240] or "Tailscale is starting — tap Refresh Status in a few seconds")

        ok_flag, auth_url, msg = await asyncio.to_thread(_start_ts_up)
        if not ok_flag:
            return err("TAILSCALE_ERROR", msg, 500)
        return ok({"action": action, "auth_url": auth_url, "output": msg})

    cmd_map = {
        "down": ["sudo", "-n", ts_bin, "down"],
        "logout": ["sudo", "-n", ts_bin, "logout"],
    }
    try:
        res = await asyncio.to_thread(lambda: subprocess.run(cmd_map[action], capture_output=True, text=True, timeout=10.0, check=False))
    except subprocess.TimeoutExpired:
        return err("TAILSCALE_TIMEOUT", "Tailscale command timed out", 504)
    if res.returncode != 0:
        return err("TAILSCALE_ERROR", (res.stderr or res.stdout or "SUDO_REQUIRED").strip(), 500)
    return ok({"action": action, "output": (res.stdout or "").strip()[:300]})


# --- Security & Sessions ---
@app.post("/api/v1/auth/password")
async def change_password(payload: Dict, _session: Dict = Depends(require_session)):
    cur_p = str(payload.get("current_password", ""))
    new_p = str(payload.get("new_password", ""))
    if len(new_p) < 6:
        return err("WEAK_PASSWORD", "Password must be at least 6 characters", 400)
    auth = load_json(AUTH_FILE, None)
    if not auth:
        return err("NOT_CONFIGURED", "No admin account", 400)
    try:
        ph.verify(auth["password_hash"], cur_p)
    except VerifyMismatchError:
        return err("INVALID_PASSWORD", "Current password is incorrect", 401)
    auth["password_hash"] = ph.hash(new_p)
    save_json_atomic(AUTH_FILE, auth)
    return ok({"changed": True})


@app.get("/api/v1/sessions")
async def list_sessions(request: Request, _session: Dict = Depends(require_session)):
    token = request.cookies.get("moscan_session", "")
    cur_hash = hashlib.sha256(token.encode()).hexdigest() if token else ""
    sessions = load_json(SESSIONS_FILE, {})
    items = []
    for th, s in sessions.items():
        items.append({
            "id": s.get("id", th[:12]),
            "ip": s.get("ip", ""),
            "user_agent": s.get("user_agent", "Browser"),
            "last_active": s.get("last_active", ""),
            "current": th == cur_hash,
        })
    return ok({"items": items})


@app.delete("/api/v1/sessions/{sid}")
async def revoke_session(sid: str, _session: Dict = Depends(require_session)):
    sessions = load_json(SESSIONS_FILE, {})
    to_del = [th for th, s in sessions.items() if s.get("id", th[:12]) == sid]
    for th in to_del:
        sessions.pop(th, None)
    save_json_atomic(SESSIONS_FILE, sessions)
    return ok({"revoked": sid})


@app.delete("/api/v1/sessions")
async def revoke_other_sessions(request: Request, _session: Dict = Depends(require_session)):
    token = request.cookies.get("moscan_session", "")
    cur_hash = hashlib.sha256(token.encode()).hexdigest() if token else ""
    sessions = load_json(SESSIONS_FILE, {})
    kept = {th: s for th, s in sessions.items() if th == cur_hash}
    save_json_atomic(SESSIONS_FILE, kept)
    return ok({"kept": len(kept)})


# --- Power & Factory Reset ---
@app.post("/api/v1/system/reboot")
async def system_reboot(_session: Dict = Depends(require_session)):
    import subprocess
    res = subprocess.run(["sudo", "-n", "/sbin/reboot"], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return err("SUDO_REQUIRED", "Run: sudo reboot (or grant NOPASSWD)", 500)
    return ok({"rebooting": True})


@app.post("/api/v1/system/shutdown")
async def system_shutdown(_session: Dict = Depends(require_session)):
    import subprocess
    res = subprocess.run(["sudo", "-n", "/sbin/shutdown", "-h", "now"], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return err("SUDO_REQUIRED", "Run: sudo shutdown -h now (or grant NOPASSWD)", 500)
    return ok({"shutting_down": True})


@app.post("/api/v1/system/factory-reset")
async def system_factory_reset(payload: Dict, _session: Dict = Depends(require_session)):
    pwd = str(payload.get("current_password", ""))
    auth = load_json(AUTH_FILE, None)
    if auth:
        try:
            ph.verify(auth["password_hash"], pwd)
        except VerifyMismatchError:
            return err("INVALID_PASSWORD", "Current password is incorrect", 401)
    pending_reset_marker.write_text("reset", encoding="utf-8")
    _perform_factory_reset()
    return ok({"reset": True})


@app.get("/api/v1/system/events")
async def system_events(_session: Dict = Depends(require_session)):
    q: asyncio.Queue = asyncio.Queue()
    event_subscribers.append(q)

    async def stream():
        try:
            while True:
                msg = await q.get()
                yield f"data: {msg}\n\n"
        finally:
            event_subscribers.remove(q)

    return StreamingResponse(stream(), media_type="text/event-stream")


if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
