"""PiSugar 2 (2-LED) power and physical button duration adapter.
Supports live reading from pisugar-server (127.0.0.1:8423) AND direct I2C fallback (0x57 / 0x75).
"""
from __future__ import annotations
import logging
import socket
import subprocess
import time
from typing import Dict, Optional, Tuple
from backend.ports import PowerPort

log = logging.getLogger("moscan.power.pisugar")

PISUGAR_I2C_ADDRS = (0x57, 0x75)
REG_BATTERY_PCT = 0x2A
REG_POWER_STATUS = 0x02
REG_BUTTON_STATE = 0x08


def _query_pisugar_server(cmd: str, timeout: float = 0.6) -> Optional[str]:
    try:
        with socket.create_connection(("127.0.0.1", 8423), timeout=timeout) as sock:
            sock.sendall((cmd.strip() + "\n").encode("ascii"))
            raw = sock.recv(128).decode("utf-8", errors="ignore").strip()
            if ":" in raw:
                return raw.split(":", 1)[1].strip()
            return raw or None
    except OSError:
        return None


def _query_pisugar_batch(cmds: list[str], timeout: float = 1.2) -> Dict[str, Optional[str]]:
    """Query multiple pisugar-server commands over a single TCP socket to avoid sequential accept timeouts."""
    out: Dict[str, Optional[str]] = {c: None for c in cmds}
    try:
        with socket.create_connection(("127.0.0.1", 8423), timeout=timeout) as sock:
            for cmd in cmds:
                sock.sendall((cmd.strip() + "\n").encode("ascii"))
                raw = sock.recv(256).decode("utf-8", errors="ignore").strip()
                if ":" in raw:
                    out[cmd] = raw.split(":", 1)[1].strip()
                elif raw:
                    out[cmd] = raw
    except OSError:
        pass
    return out


def _format_eta_pair(minutes: int, mode: str) -> Tuple[str, str]:
    if mode == "full":
        return ("مكتمل الشحن", "Fully charged")
    if minutes <= 0:
        return ("أقل من دقيقة", "< 1m")
    h, m = divmod(int(round(minutes)), 60)
    if h > 0 and m > 0:
        ar_t = f"{h}س {m}د"
        en_t = f"{h}h {m}m"
    elif h > 0:
        ar_t = f"{h}س"
        en_t = f"{h}h"
    else:
        ar_t = f"{m}د"
        en_t = f"{m}m"
    if mode == "to_full":
        return (f"للشحن الكامل ~{ar_t}", f"~{en_t} to full")
    return (f"متبقي ~{ar_t}", f"~{en_t} left")


class PiSugar2Adapter(PowerPort):
    def __init__(self, bus_id: int = 1, simulate: bool = False, button_reader=None, time_fn=None) -> None:
        self.bus_id = bus_id
        self.simulate = simulate
        self._bus = None
        self._i2c_addr = PISUGAR_I2C_ADDRS[0]
        self._press_started_at: Optional[float] = None
        self._factory_triggered = False
        self._factory_armed_until: Optional[float] = None
        self._factory_wait_release = False
        self._hold_5s_notified = False
        self._hold_20s_notified = False
        self._button_reader = button_reader
        self._time_fn = time_fn or time.monotonic
        self._critical_count = 0
        self._eta_samples: list = []  # [(mono_ts, percent, charging)]

        if not simulate:
            try:
                import smbus2
                self._bus = smbus2.SMBus(bus_id)
                for addr in PISUGAR_I2C_ADDRS:
                    try:
                        self._bus.read_byte_data(addr, REG_BATTERY_PCT)
                        self._i2c_addr = addr
                        log.info("Detected PiSugar I2C at 0x%02x", addr)
                        break
                    except Exception:
                        continue
            except Exception as exc:
                log.warning("PiSugar I2C unavailable: %s", exc)

    def _compute_eta(self, pct: float, charging: bool, plugged: bool) -> Dict:
        now = time.monotonic()
        if plugged and not charging:
            self._eta_samples.clear()
            ar, en = _format_eta_pair(0, "full")
            return {"eta_mode": "full", "eta_minutes": 0, "eta_text_ar": ar, "eta_text_en": en}

        # Reset trend window if charge direction changed
        if self._eta_samples and self._eta_samples[-1][2] != charging:
            self._eta_samples.clear()
        # Append sample at most once every 20s to reduce noise
        if not self._eta_samples or (now - self._eta_samples[-1][0]) >= 20.0:
            self._eta_samples.append((now, pct, charging))
        # Keep last 15 minutes of samples
        cutoff = now - 900.0
        self._eta_samples = [s for s in self._eta_samples if s[0] >= cutoff]

        # Baseline estimates for PiSugar 2 (1200mAh) powering Pi Zero 2 W + IMX477
        if charging:
            # CC phase (~1.3 min/%) up to 80%, slower CV taper (~2.3 min/%) above 80%
            if pct < 80.0:
                baseline_min = (80.0 - pct) * 1.3 + 20.0 * 2.3
            else:
                baseline_min = max(1.0, (100.0 - pct) * 2.3)
            eta_min = baseline_min
            if len(self._eta_samples) >= 3:
                dt_min = (self._eta_samples[-1][0] - self._eta_samples[0][0]) / 60.0
                dp = self._eta_samples[-1][1] - self._eta_samples[0][1]
                if dt_min >= 3.0 and 0.08 <= (dp / dt_min) <= 3.0:
                    measured_min = max(1.0, (100.0 - pct) / (dp / dt_min))
                    eta_min = 0.65 * measured_min + 0.35 * baseline_min
            mode = "to_full"
        else:
            # Discharging baseline ~189 min full runtime (~1.89 min per 1%)
            baseline_min = max(1.0, pct * 1.89)
            eta_min = baseline_min
            if len(self._eta_samples) >= 3:
                dt_min = (self._eta_samples[-1][0] - self._eta_samples[0][0]) / 60.0
                dp = self._eta_samples[-1][1] - self._eta_samples[0][1]
                if dt_min >= 3.0 and -3.0 <= (dp / dt_min) <= -0.08:
                    rate = abs(dp / dt_min)
                    measured_min = max(1.0, pct / rate)
                    eta_min = 0.65 * measured_min + 0.35 * baseline_min
            mode = "remaining"

        eta_int = int(round(max(1.0, min(999.0, eta_min))))
        ar, en = _format_eta_pair(eta_int, mode)
        return {"eta_mode": mode, "eta_minutes": eta_int, "eta_text_ar": ar, "eta_text_en": en}

    def read_status(self) -> Dict:
        if self.simulate:
            return {
                "present": False,
                "source": "simulated",
                "percent": 0.0,
                "charging": False,
                "plugged": False,
                "eta_mode": "unavailable",
                "eta_minutes": None,
                "eta_text_ar": "",
                "eta_text_en": "",
                "low_battery_warn": False,
                "critical_shutdown": False,
            }

        # 1. Preferred live source: pisugar-server local TCP (127.0.0.1:8423) via single socket
        res = _query_pisugar_batch([
            "get battery",
            "get battery_power_plugged",
            "get battery_charging",
            "get battery_v",
            "get battery_i",
        ])
        pct_raw = res.get("get battery")
        if pct_raw is None:
            pct_raw = _query_pisugar_server("get battery")
        if pct_raw is not None:
            try:
                pct = float(pct_raw)
                plugged_raw = res.get("get battery_power_plugged")
                if plugged_raw is None:
                    plugged_raw = _query_pisugar_server("get battery_power_plugged")
                plugged = (plugged_raw or "").lower() == "true"
                chg_raw = res.get("get battery_charging")
                if chg_raw is None:
                    chg_raw = _query_pisugar_server("get battery_charging")
                if chg_raw is not None and chg_raw.lower() in ("true", "false"):
                    charging = chg_raw.lower() == "true"
                else:
                    charging = plugged and pct < 95.0
                full_plugged = plugged and not charging
                low_warn = pct <= 15.0 and not plugged
                critical = pct <= 5.0 and not plugged
                if critical:
                    self._critical_count += 1
                    if self._critical_count >= 2:
                        log.critical("Battery at %.1f%% — triggering safe shutdown", pct)
                        subprocess.run(["sudo", "-n", "/sbin/shutdown", "-h", "now"], check=False)
                else:
                    self._critical_count = 0
                v_raw = res.get("get battery_v")
                i_raw = res.get("get battery_i")
                extra = {}
                if v_raw is not None:
                    try:
                        extra["voltage_mv"] = round(float(v_raw) * 1000.0, 0)
                    except ValueError:
                        pass
                if i_raw is not None:
                    try:
                        extra["current_ma"] = round(float(i_raw) * 1000.0, 0)
                    except ValueError:
                        pass
                eta = self._compute_eta(pct, charging, plugged or full_plugged)
                return {
                    "present": True,
                    "source": "pisugar-server",
                    "percent": round(pct, 1),
                    "charging": charging,
                    "plugged": plugged,
                    "low_battery_warn": low_warn,
                    "critical_shutdown": critical,
                    **extra,
                    **eta,
                }
            except ValueError:
                pass

        # 2. Fallback: direct I2C read (0x75 IP5209 PiSugar 2 2-LED, or 0x57 PiSugar 3)
        if self._bus is not None:
            # Try IP5209 @ 0x75 first (verified present on PiSugar 2 2-LED)
            try:
                reg70 = self._bus.read_byte_data(0x75, 0x70)
                reg71 = self._bus.read_byte_data(0x75, 0x71)
                # Per INJOINIC IP5209 datasheet: reg 0x71 bits [7:5] = CHG_STATE:
                # 0=idle/discharging, 1=trickle, 2=CC, 3=CV, 4=full-wait, 5=full-done, 6=timeout
                chg_state = (reg71 >> 5) & 0x07
                charging = chg_state in (1, 2, 3)
                full_plugged = chg_state in (4, 5)
                # Read battery ADC voltage (mV) from IP5209 registers 0xA2 (low) & 0xA3 (high)
                raw_l = self._bus.read_byte_data(0x75, 0xA2)
                raw_h = self._bus.read_byte_data(0x75, 0xA3)
                adc = (raw_h << 8) | raw_l
                if raw_h & 0x20:
                    mv = 2600.0 + ((raw_l + ((raw_h - 0x40) << 8)) * 0.26855)
                else:
                    mv = 2600.0 + (adc * 0.26855)
                pct = max(0.0, min(100.0, ((mv - 3300.0) / (4150.0 - 3300.0)) * 100.0))
                self._i2c_addr = 0x75
                plugged = charging or full_plugged
                low_warn = pct <= 15.0 and not plugged
                critical = pct <= 5.0 and not plugged
                if critical:
                    log.critical("Battery at %.1f%% (%.0fmV) — safe shutdown", pct, mv)
                    subprocess.run(["sudo", "-n", "/sbin/shutdown", "-h", "now"], check=False)
                eta = self._compute_eta(pct, charging, plugged)
                return {
                    "present": True,
                    "source": "i2c-0x75-ip5209",
                    "percent": round(pct, 1),
                    "voltage_mv": round(mv, 0),
                    "charging": charging,
                    "plugged": plugged,
                    "chg_state": chg_state,
                    "reg_debug": f"70=0x{reg70:02x} 71=0x{reg71:02x}",
                    "low_battery_warn": low_warn,
                    "critical_shutdown": critical,
                    **eta,
                }
            except Exception as exc:
                log.debug("IP5209 0x75 read skipped: %s", exc)

            # Try PiSugar 3 / MCU @ 0x57
            try:
                pct = float(self._bus.read_byte_data(0x57, REG_BATTERY_PCT))
                status = self._bus.read_byte_data(0x57, REG_POWER_STATUS)
                self._i2c_addr = 0x57
                charging = bool(status & 0x80) and pct < 99.0
                plugged = bool(status & 0x80)
                eta = self._compute_eta(pct, charging, plugged)
                return {
                    "present": True,
                    "source": "i2c-0x57",
                    "percent": round(pct, 1),
                    "charging": charging,
                    "plugged": plugged,
                    "low_battery_warn": pct <= 15.0 and not plugged,
                    "critical_shutdown": pct <= 5.0 and not plugged,
                    **eta,
                }
            except Exception as exc:
                log.debug("PiSugar 0x57 read skipped: %s", exc)

        return {
            "present": False,
            "source": "unavailable",
            "percent": 0.0,
            "charging": False,
            "plugged": False,
            "eta_mode": "unavailable",
            "eta_minutes": None,
            "eta_text_ar": "",
            "eta_text_en": "",
            "low_battery_warn": False,
            "critical_shutdown": False,
        }

    def poll_button_event(self) -> Optional[str]:
        """Measures continuous hold duration via injected reader, PiSugar 0x57 I2C, or GPIO pin (MOSCAN_BUTTON_GPIO).
        Never reads bogus register 0x08 on IP5209 (0x75) to avoid false factory resets."""
        if self.simulate and self._button_reader is None:
            return None
        pressed = None
        if self._button_reader is not None:
            try:
                pressed = bool(self._button_reader())
            except Exception:
                pressed = None
        else:
            # Optional external/wired BCM GPIO button (active-low with pull-up)
            gpio_pin = getattr(self, "_gpio_pin", None)
            if gpio_pin is None:
                import os
                raw_pin = os.environ.get("MOSCAN_BUTTON_GPIO", "").strip()
                self._gpio_pin = int(raw_pin) if raw_pin.isdigit() else 0
                gpio_pin = self._gpio_pin
                if gpio_pin > 0:
                    try:
                        import RPi.GPIO as GPIO
                        GPIO.setwarnings(False)
                        GPIO.setmode(GPIO.BCM)
                        GPIO.setup(gpio_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
                        self._gpio_mod = GPIO
                    except Exception:
                        self._gpio_mod = None
                        self._gpio_pin = 0
                        gpio_pin = 0
            if gpio_pin > 0 and getattr(self, "_gpio_mod", None) is not None:
                try:
                    pressed = self._gpio_mod.input(gpio_pin) == 0
                except Exception:
                    pressed = None
            elif self._bus is not None and self._i2c_addr == 0x57:
                try:
                    pressed = bool(self._bus.read_byte_data(0x57, REG_BUTTON_STATE) & 0x01)
                except Exception as exc:
                    log.debug("Button poll error: %s", exc)
                    return None
        if pressed is None:
            return None

        now = self._time_fn()

        # If in 10-second factory-reset confirmation window after 30s hold
        if self._factory_armed_until is not None:
            if self._factory_wait_release:
                if not pressed:
                    self._factory_wait_release = False
                elif now >= self._factory_armed_until:
                    self._factory_armed_until = None
                    self._factory_wait_release = False
                    self._press_started_at = None
                    return "FACTORY_RESET_CANCELLED"
                return None
            if now >= self._factory_armed_until:
                self._factory_armed_until = None
                self._press_started_at = None
                return "FACTORY_RESET_CANCELLED"
            if pressed:
                self._factory_armed_until = None
                self._press_started_at = None
                return "FACTORY_RESET"
            return None

        if pressed and self._press_started_at is None:
            self._press_started_at = now
            self._factory_triggered = False
            self._hold_5s_notified = False
            self._hold_20s_notified = False
            return None

        if pressed and self._press_started_at is not None:
            held = now - self._press_started_at
            if held >= 30.0 and not self._factory_triggered:
                self._factory_triggered = True
                self._factory_armed_until = now + 10.0
                self._factory_wait_release = True
                return "FACTORY_RESET_ARMED"
            if held >= 20.0 and not self._hold_20s_notified:
                self._hold_20s_notified = True
                return "HOLD_20S"
            if held >= 5.0 and not self._hold_5s_notified:
                self._hold_5s_notified = True
                return "HOLD_5S"
            return None

        if not pressed and self._press_started_at is not None:
            held = now - self._press_started_at
            self._press_started_at = None
            self._hold_5s_notified = False
            self._hold_20s_notified = False
            if self._factory_triggered:
                self._factory_triggered = False
                return None
            if held < 1.0:
                return "CAPTURE"
            if 5.0 <= held < 10.0:
                return "TOGGLE_HOTSPOT"
            if 10.0 <= held < 30.0:
                return "CANCELLED"
        return None

    def sync_rtc_sd3078(self, dt_utc) -> bool:
        """Writes UTC datetime to PiSugar 2 SD3078 RTC at I2C 0x32 (fixes year 2003 reset)."""
        if self.simulate or self._bus is None:
            return False

        def bcd(val: int) -> int:
            return ((val // 10) << 4) | (val % 10)

        try:
            # Unlock write-enable bits on SD3078 (0x10 bit 7, then 0x0F bits 7 & 2)
            self._bus.write_byte_data(0x32, 0x10, 0x80)
            self._bus.write_byte_data(0x32, 0x0F, 0x84)
            # Registers 0x00..0x06: sec, min, hour (24h bit 7=1), week, day, month, year (00-99)
            hour_reg = bcd(dt_utc.hour) | 0x80
            week = (dt_utc.weekday() + 1) % 7
            data = [
                bcd(dt_utc.second),
                bcd(dt_utc.minute),
                hour_reg,
                bcd(week),
                bcd(dt_utc.day),
                bcd(dt_utc.month),
                bcd(dt_utc.year % 100),
            ]
            self._bus.write_i2c_block_data(0x32, 0x00, data)
            # Re-lock write protection
            self._bus.write_byte_data(0x32, 0x0F, 0x00)
            self._bus.write_byte_data(0x32, 0x10, 0x00)
            log.info("Synced SD3078 RTC @ 0x32 to %s", dt_utc.isoformat())
            return True
        except Exception as exc:
            log.warning("SD3078 RTC write error: %s", exc)
            return False
