from backend.adapters.power_pisugar import PiSugar2Adapter


def test_physical_button_all_durations():
    now = [0.0]
    pressed = [False]
    adapter = PiSugar2Adapter(simulate=True, button_reader=lambda: pressed[0], time_fn=lambda: now[0])

    # 1. Short press (< 1s) -> CAPTURE on release
    pressed[0] = True
    assert adapter.poll_button_event() is None
    now[0] = 0.4
    assert adapter.poll_button_event() is None
    pressed[0] = False
    assert adapter.poll_button_event() == "CAPTURE"

    # 2. 1s..5s -> None (no-op)
    pressed[0] = True
    assert adapter.poll_button_event() is None
    now[0] += 2.5
    assert adapter.poll_button_event() is None
    pressed[0] = False
    assert adapter.poll_button_event() is None

    # 3. 5s..10s -> HOLD_5S milestone while held, TOGGLE_HOTSPOT on release
    pressed[0] = True
    assert adapter.poll_button_event() is None
    now[0] += 5.2
    assert adapter.poll_button_event() == "HOLD_5S"
    now[0] += 1.0
    assert adapter.poll_button_event() is None
    pressed[0] = False
    assert adapter.poll_button_event() == "TOGGLE_HOTSPOT"

    # 4. 10s..30s -> HOLD_5S, HOLD_20S milestones, CANCELLED on release
    pressed[0] = True
    assert adapter.poll_button_event() is None
    now[0] += 5.1
    assert adapter.poll_button_event() == "HOLD_5S"
    now[0] += 15.1
    assert adapter.poll_button_event() == "HOLD_20S"
    pressed[0] = False
    assert adapter.poll_button_event() == "CANCELLED"

    # 5. >= 30s -> FACTORY_RESET_ARMED while held, then 10s window:
    # 5a. If 10s expires without second press -> FACTORY_RESET_CANCELLED
    pressed[0] = True
    assert adapter.poll_button_event() is None
    now[0] += 5.1
    assert adapter.poll_button_event() == "HOLD_5S"
    now[0] += 15.1
    assert adapter.poll_button_event() == "HOLD_20S"
    now[0] += 10.1
    assert adapter.poll_button_event() == "FACTORY_RESET_ARMED"
    pressed[0] = False
    assert adapter.poll_button_event() is None
    now[0] += 10.5
    assert adapter.poll_button_event() == "FACTORY_RESET_CANCELLED"

    # 5b. >= 30s -> FACTORY_RESET_ARMED -> release -> second press within 10s -> FACTORY_RESET
    pressed[0] = True
    assert adapter.poll_button_event() is None
    now[0] += 30.2
    assert adapter.poll_button_event() == "FACTORY_RESET_ARMED"
    pressed[0] = False
    assert adapter.poll_button_event() is None
    now[0] += 2.0
    pressed[0] = True
    assert adapter.poll_button_event() == "FACTORY_RESET"
    pressed[0] = False
    assert adapter.poll_button_event() is None


def test_button_factory_reset_handler_clears_data(authed_client):
    c, main_mod = authed_client
    (main_mod.SCANS_DIR / "SCAN_1.jpg").write_bytes(b"123")
    main_mod._save_wifi_profiles([{"id": "1", "ssid": "X", "password": "Y"}])

    main_mod._handle_button_event("FACTORY_RESET")
    assert not main_mod.AUTH_FILE.exists()
    assert not main_mod.SESSIONS_FILE.exists()
    assert not main_mod.WIFI_PROFILES_FILE.exists()
    assert list(main_mod.SCANS_DIR.glob("*.jpg")) == []


def test_pisugar_eta_computation():
    adapter = PiSugar2Adapter(simulate=True)
    full = adapter._compute_eta(100.0, charging=False, plugged=True)
    assert full["eta_mode"] == "full"
    rem = adapter._compute_eta(50.0, charging=False, plugged=False)
    assert rem["eta_mode"] == "remaining" and rem["eta_minutes"] > 0
    chg = adapter._compute_eta(40.0, charging=True, plugged=True)
    assert chg["eta_mode"] == "to_full" and chg["eta_minutes"] > 0


def test_pisugar_charging_and_low_battery_states(monkeypatch):
    import backend.adapters.power_pisugar as pp

    # 1. Plugged at 98.4% with battery_charging=false -> NOT falsely marked as charging
    responses_full = {
        "get battery": "98.43",
        "get battery_power_plugged": "true",
        "get battery_charging": "false",
        "get battery_v": "4.125",
        "get battery_i": "-0.46",
    }
    monkeypatch.setattr(pp, "_query_pisugar_batch", lambda cmds: {c: responses_full.get(c) for c in cmds})
    monkeypatch.setattr(pp, "_query_pisugar_server", lambda cmd: responses_full.get(cmd))
    adapter = PiSugar2Adapter(simulate=False)
    st = adapter.read_status()
    assert st["present"] is True
    assert st["charging"] is False
    assert st["plugged"] is True
    assert st["eta_mode"] == "full"
    assert st["voltage_mv"] == 4125.0
    assert st["current_ma"] == -460.0

    # 2. Actively charging at 55%
    responses_chg = {
        "get battery": "55.0",
        "get battery_power_plugged": "true",
        "get battery_charging": "true",
        "get battery_v": "3.92",
        "get battery_i": "0.65",
    }
    monkeypatch.setattr(pp, "_query_pisugar_batch", lambda cmds: {c: responses_chg.get(c) for c in cmds})
    monkeypatch.setattr(pp, "_query_pisugar_server", lambda cmd: responses_chg.get(cmd))
    st2 = adapter.read_status()
    assert st2["charging"] is True
    assert st2["eta_mode"] == "to_full"

    # 3. Low battery (14% unplugged) -> warn, no shutdown
    responses_low = {"get battery": "14.0", "get battery_power_plugged": "false", "get battery_charging": "false"}
    monkeypatch.setattr(pp, "_query_pisugar_batch", lambda cmds: {c: responses_low.get(c) for c in cmds})
    monkeypatch.setattr(pp, "_query_pisugar_server", lambda cmd: responses_low.get(cmd))
    st3 = adapter.read_status()
    assert st3["low_battery_warn"] is True
    assert st3["critical_shutdown"] is False

    # 4. Critical battery (4% unplugged) -> shutdown only on 2nd consecutive reading
    shutdown_calls = []
    monkeypatch.setattr(pp.subprocess, "run", lambda cmd, **kw: shutdown_calls.append(cmd))
    responses_crit = {"get battery": "4.0", "get battery_power_plugged": "false", "get battery_charging": "false"}
    monkeypatch.setattr(pp, "_query_pisugar_batch", lambda cmds: {c: responses_crit.get(c) for c in cmds})
    monkeypatch.setattr(pp, "_query_pisugar_server", lambda cmd: responses_crit.get(cmd))
    st4a = adapter.read_status()
    assert st4a["critical_shutdown"] is True
    assert len(shutdown_calls) == 0
    st4b = adapter.read_status()
    assert st4b["critical_shutdown"] is True
    assert len(shutdown_calls) == 1


def test_system_status_thermal_warnings(authed_client, monkeypatch):
    c, main_mod = authed_client
    monkeypatch.setattr(main_mod, "read_cpu_temp_c", lambda: 76.2)
    r = c.get("/api/v1/system/status")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["high_temp_warn"] is True
    assert d["thermal_throttled"] is True
    assert main_mod.camera._effective_fps() <= 4


def test_button_toggle_hotspot_on_and_off(authed_client, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    _, main_mod = authed_client
    calls = []
    hotspot_state = {"active": False}

    def fake_run(cmd, *args, **kwargs):
        s = " ".join(str(x) for x in cmd)
        calls.append(s)
        if "connection show --active" in s:
            if hotspot_state["active"]:
                return SimpleNamespace(returncode=0, stdout="uuid-ap:MoScan-AP:802-11-wireless:wlan0\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="uuid-1:HomeNet:802-11-wireless:wlan0\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(main_mod, "_enable_hotspot", lambda nm: (hotspot_state.__setitem__("active", True) or (True, "MoScan-AP active")))

    # 1. Press 5-10s while on Wi-Fi -> enables MoScan-AP
    main_mod._handle_button_event("TOGGLE_HOTSPOT")
    assert hotspot_state["active"] is True

    # 2. Press 5-10s while on MoScan-AP -> brings down MoScan-AP and reconnects wlan0
    main_mod._handle_button_event("TOGGLE_HOTSPOT")
    assert any("con down MoScan-AP" in c for c in calls)
    assert any("dev connect wlan0" in c for c in calls)


def test_pisugar_tap_event_mapping(authed_client):
    _, main_mod = authed_client
    assert main_mod._map_pisugar_tap_event("single\n") == "CAPTURE"
    assert main_mod._map_pisugar_tap_event("long\n") == "TOGGLE_HOTSPOT"
    assert main_mod._map_pisugar_tap_event("battery: 100\n") is None
