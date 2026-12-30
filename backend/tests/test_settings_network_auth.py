import subprocess
from types import SimpleNamespace


def test_ui_has_no_manual_hotspot_controls(app_env):
    main_mod, _ = app_env
    html = (main_mod.FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
    assert "btn-hs-on" not in html
    assert "btn-hs-off" not in html
    assert "toggleHotspot(" not in html
    assert "btn-wifi-scan" in html
    assert "cp-conf" in html
    assert "streamCapsLoaded" in html
    # Redesigned compact top bar, transparent floating scanner controls, and clean Studio
    assert 'class="batt-pill mono"' in html
    assert 'id="clock"' not in html
    assert 'id="temp"' not in html
    assert "strip-float" in html
    assert "bottom-float" in html
    assert ".preview.full img{object-fit:cover}" in html
    assert "Wi-Fi Setup" in html
    assert "btn-ref-st" not in html
    assert 'id="st-empty"' in html
    assert 'id="st-prev"' in html and 'id="st-next"' in html
    assert "visibilitychange" in html
    assert 'id="remember"' in html
    assert 'id="btn-eye"' in html
    assert "navScan(" in html
    assert 'id="btn-stream-toggle"' in html
    assert "toggleStreamPause()" in html
    assert "MoScan-WiFi-Setup" in html


def test_setup_login_password_and_sessions(client):
    c, main_mod = client
    # Setup
    st = c.get("/api/v1/auth/status").json()
    assert st["data"]["configured"] is False
    assert st["data"]["authenticated"] is False

    r = c.post("/api/v1/setup", json={"username": "admin", "password": "password1"})
    assert r.status_code == 200
    assert c.post("/api/v1/setup", json={"username": "admin", "password": "password1"}).status_code == 409

    # Wrong password
    bad = c.post("/api/v1/auth/login", json={"username": "admin", "password": "wrong"})
    assert bad.status_code == 401

    # Login
    ok_l = c.post("/api/v1/auth/login", json={"username": "admin", "password": "password1"})
    assert ok_l.status_code == 200

    # Change password
    chg_bad = c.post("/api/v1/auth/password", json={"current_password": "wrong", "new_password": "password2"})
    assert chg_bad.status_code == 401
    chg_ok = c.post("/api/v1/auth/password", json={"current_password": "password1", "new_password": "password2"})
    assert chg_ok.status_code == 200

    # Sessions list & revoke others
    sess = c.get("/api/v1/sessions").json()
    assert sess["ok"] is True
    assert len(sess["data"]["items"]) == 1
    assert sess["data"]["items"][0]["current"] is True

    # Logout
    out = c.post("/api/v1/auth/logout")
    assert out.status_code == 200
    assert c.get("/api/v1/sessions").status_code == 401

    # Login with new password
    assert c.post("/api/v1/auth/login", json={"username": "admin", "password": "password2"}).status_code == 200


def test_wifi_scan_save_connect_edit_delete_and_rollback(authed_client, monkeypatch):
    c, main_mod = authed_client

    def fake_run(cmd, *args, **kwargs):
        s = " ".join(str(x) for x in cmd)
        if "dev wifi list" in s:
            return SimpleNamespace(
                returncode=0,
                stdout="HomeNet:85:WPA2:yes\nOffice\\:5G:60:WPA2:no\nMoScan-AP:99:WPA2:no\n",
                stderr="",
            )
        if "connection show --active" in s:
            return SimpleNamespace(returncode=0, stdout="uuid-1:HomeNet:802-11-wireless:wlan0\n", stderr="")
        if "802-11-wireless.ssid" in s:
            return SimpleNamespace(returncode=0, stdout="HomeNet\n", stderr="")
        if "802-11-wireless-security.psk" in s:
            return SimpleNamespace(returncode=0, stdout="savedpass123\n", stderr="")
        if "connection show" in s and "-f NAME,TYPE" in s:
            return SimpleNamespace(returncode=0, stdout="HomeNet:802-11-wireless\n", stderr="")
        if "connection show" in s and "-f UUID,NAME,TYPE" in s:
            return SimpleNamespace(returncode=0, stdout="uuid-1:HomeNet:802-11-wireless\n", stderr="")
        if "hostname -I" in s:
            return SimpleNamespace(returncode=0, stdout="192.168.1.50\n", stderr="")
        if "con delete" in s or "con modify" in s or "con add" in s or "con up" in s or "dev wifi connect" in s:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # 1. Scan Wi-Fi (MoScan-AP filtered out, escaped colon preserved)
    scan_r = c.post("/api/v1/network/scan")
    assert scan_r.status_code == 200
    items = scan_r.json()["data"]["items"]
    ssids = [x["ssid"] for x in items]
    assert "HomeNet" in ssids
    assert "Office:5G" in ssids
    assert "MoScan-AP" not in ssids

    # 2. Save only (without connecting)
    save_r = c.post("/api/v1/network/wifi", json={"ssid": "CafeWiFi", "password": "cafepass", "connect": False})
    assert save_r.status_code == 200
    assert save_r.json()["data"]["saved"] is True
    assert save_r.json()["data"]["connected"] is False
    prof_id = save_r.json()["data"]["id"]

    # 3. Reveal saved password
    pwd_r = c.get(f"/api/v1/network/wifi/{prof_id}/password")
    assert pwd_r.status_code == 200
    assert pwd_r.json()["data"]["password"] == "cafepass"

    # 4. Edit saved Wi-Fi
    edit_r = c.put(f"/api/v1/network/wifi/{prof_id}", json={"ssid": "CafeWiFi-5G", "password": "newpass99"})
    assert edit_r.status_code == 200
    assert edit_r.json()["data"]["ssid"] == "CafeWiFi-5G"

    # 5. Delete saved Wi-Fi
    del_r = c.delete(f"/api/v1/network/wifi/{prof_id}")
    assert del_r.status_code == 200

    # 6. Connect failure triggers rollback
    def fail_connect_run(cmd, *args, **kwargs):
        s = " ".join(str(x) for x in cmd)
        if "dev wifi connect BadNet" in s or "con up BadNet" in s:
            return SimpleNamespace(returncode=1, stdout="", stderr="Secrets were required, but not provided")
        return fake_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_connect_run)
    fail_r = c.post("/api/v1/network/wifi", json={"ssid": "BadNet", "password": "bad", "connect": True})
    assert fail_r.status_code == 500
    assert fail_r.json()["error"]["code"] == "WIFI_CONNECT_FAILED"
    assert "Rolled back to: HomeNet" in fail_r.json()["error"]["message"]


def test_tailscale_status_and_actions(authed_client, monkeypatch):
    from pathlib import Path
    c, _ = authed_client
    orig_exists = Path.exists
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/tailscale" if name == "tailscale" else None)
    monkeypatch.setattr(Path, "exists", lambda self: True if str(self).endswith("tailscale") else orig_exists(self))

    def fake_run(cmd, *args, **kwargs):
        s = " ".join(str(x) for x in cmd)
        if "status --json" in s:
            return SimpleNamespace(
                returncode=0,
                stdout='{"BackendState":"Running","Self":{"TailscaleIPs":["100.64.0.5"],"DNSName":"moscan.tail123.ts.net.","UserID":1},"User":{"1":{"LoginName":"user@example.com"}}}',
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="Success", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    st = c.get("/api/v1/tailscale/status").json()
    assert st["ok"] is True
    assert st["data"]["status"] == "running"
    assert st["data"]["ip"] == "100.64.0.5"
    assert st["data"]["dns_name"] == "moscan.tail123.ts.net"

    dn = c.post("/api/v1/tailscale/down").json()
    assert dn["ok"] is True


def test_factory_reset_clears_wifi_profiles_scans_auth_and_sessions(authed_client):
    c, main_mod = authed_client
    # Create a dummy scan and a saved wifi profile
    (main_mod.SCANS_DIR / "SCAN_20260101_000000.jpg").write_bytes(b"jpgdata")
    c.post("/api/v1/network/wifi", json={"ssid": "TestNet", "password": "pass1234", "connect": False})
    assert main_mod.WIFI_PROFILES_FILE.exists()

    # Wrong password rejected
    bad = c.post("/api/v1/system/factory-reset", json={"current_password": "wrong"})
    assert bad.status_code == 401

    # Valid factory reset
    ok_r = c.post("/api/v1/system/factory-reset", json={"current_password": "secret123"})
    assert ok_r.status_code == 200
    assert not main_mod.AUTH_FILE.exists()
    assert not main_mod.SESSIONS_FILE.exists()
    assert not main_mod.WIFI_PROFILES_FILE.exists()
    assert list(main_mod.SCANS_DIR.glob("*.jpg")) == []


def test_scan_rotate_zip_and_delete(authed_client):
    import cv2
    import numpy as np
    c, main_mod = authed_client
    img = np.zeros((100, 160, 3), dtype=np.uint8)
    ok_enc, buf = cv2.imencode(".jpg", img)
    assert ok_enc
    (main_mod.SCANS_DIR / "SCAN_TEST_1.jpg").write_bytes(buf.tobytes())

    rot = c.post("/api/v1/scans/SCAN_TEST_1/rotate", json={"deg": 90})
    assert rot.status_code == 200 and rot.json()["ok"] is True

    z = c.post("/api/v1/scans/download", json={"ids": ["SCAN_TEST_1"]})
    assert z.status_code == 200 and len(z.content) > 100

    d = c.post("/api/v1/scans/delete", json={"ids": ["SCAN_TEST_1"]})
    assert d.status_code == 200 and d.json()["data"]["deleted_count"] == 1
