import base64
import json
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import app as timelapse_app  # noqa: E402


def make_test_jpeg(color_bgr: tuple[int, int, int], text: str) -> bytes:
    img = np.zeros((240, 320, 3), dtype=np.uint8)
    img[:, :] = color_bgr
    cv2.putText(img, text, (20, 120), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return buf.tobytes()


def login_client(client: TestClient, username: str, password: str) -> dict:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200
    return resp.json()


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(timelapse_app.settings, "data_dir", tmp_path)
    monkeypatch.setattr(timelapse_app.settings, "admin_user", "admin")
    monkeypatch.setattr(timelapse_app.settings, "admin_pass", "admin123")
    monkeypatch.setattr(timelapse_app.settings, "allow_anonymous_upload", False)
    monkeypatch.setattr(timelapse_app.settings, "auth_token", "")
    monkeypatch.setattr(timelapse_app.settings, "auth_user", "")
    monkeypatch.setattr(timelapse_app.settings, "auth_pass", "")
    monkeypatch.setattr(timelapse_app.settings, "auto_video_every", 0)
    monkeypatch.setattr(timelapse_app.settings, "mqtt_enabled", False)
    return TestClient(timelapse_app.app)


def test_admin_user_management_and_permissions(client: TestClient) -> None:
    # Unauthenticated access is blocked
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/users").status_code == 401
    assert client.get("/api/devices").status_code == 401

    # Admin login
    login_data = login_client(client, "admin", "admin123")
    assert login_data["user"]["username"] == "admin"
    assert login_data["user"]["role"] == "admin"

    # Admin creates two users (username + password)
    r1 = client.post("/api/users", json={"username": "alice", "password": "pw1"})
    assert r1.status_code == 201
    assert r1.json()["user"]["role"] == "user"

    r2 = client.post("/api/users", json={"username": "bob", "password": "pw2"})
    assert r2.status_code == 201

    # Duplicate username fails
    assert client.post("/api/users", json={"username": "alice", "password": "pw3"}).status_code == 409

    users = client.get("/api/users").json()
    assert [u["username"] for u in users] == ["admin", "alice", "bob"]
    assert all("device_count" not in u and "token_count" not in u for u in users)

    # Cannot delete currently logged-in admin
    assert client.delete("/api/users/admin").status_code == 400

    # Regular user cannot list/create/delete users
    client.post("/api/auth/logout")
    login_client(client, "alice", "pw1")
    assert client.get("/api/users").status_code == 403
    assert client.post("/api/users", json={"username": "charlie", "password": "pw3"}).status_code == 403
    assert client.delete("/api/users/bob").status_code == 403

    # Admin deletes bob
    client.post("/api/auth/logout")
    login_client(client, "admin", "admin123")
    del_resp = client.delete("/api/users/bob")
    assert del_resp.status_code == 200
    assert del_resp.json()["deleted"] == "bob"
    users_after = client.get("/api/users").json()
    assert [u["username"] for u in users_after] == ["admin", "alice"]


def test_device_one_time_login_permanent_token_and_isolation(client: TestClient, tmp_path: Path) -> None:
    login_client(client, "admin", "admin123")
    client.post("/api/users", json={"username": "alice", "password": "pw1"})
    client.post("/api/users", json={"username": "bob", "password": "pw2"})
    client.post("/api/auth/logout")

    # Wrong device credentials fail
    bad_dev = client.post(
        "/api/device/login",
        json={"username": "alice", "password": "wrong", "device_id": "alice-cam-01"},
    )
    assert bad_dev.status_code == 401

    # Device 1 logs in once as alice -> claims globally unique device_id "alice-cam-01"
    alice_login = client.post(
        "/api/device/login",
        json={"username": "alice", "password": "pw1", "device_id": "alice-cam-01"},
    )
    assert alice_login.status_code == 200
    alice_tok = alice_login.json()["token"]
    assert alice_login.json()["permanent"] is True

    # Bob and Admin CANNOT reuse or hijack alice's device_id
    assert client.post(
        "/api/device/login",
        json={"username": "bob", "password": "pw2", "device_id": "alice-cam-01"},
    ).status_code == 409
    assert client.post(
        "/api/device/login",
        json={"username": "admin", "password": "admin123", "device_id": "alice-cam-01"},
    ).status_code == 409

    # Bob logs in with his own unique device_id
    bob_login = client.post(
        "/api/device/login",
        json={"username": "bob", "password": "pw2", "device_id": "bob-cam-01"},
    )
    assert bob_login.status_code == 200
    bob_tok = bob_login.json()["token"]
    assert bob_tok != alice_tok

    jpg = make_test_jpeg((30, 120, 220), "multi")

    # Unauthenticated MQTT & HTTP uploads are rejected
    unauth_header = json.dumps({"device_id": "alice-cam-01", "timestamp": "2026-11-28T01:00:00Z"}).encode()
    assert timelapse_app.process_mqtt_payload("timelapse/alice-cam-01/image", unauth_header + b"\n" + jpg) is None
    assert client.post(
        "/api/upload",
        data={"device_id": "alice-cam-01"},
        files={"image": ("a.jpg", jpg, "image/jpeg")},
    ).status_code == 401

    # Bob's token cannot spoof uploads to alice-cam-01
    spoof_hdr = json.dumps({"device_id": "alice-cam-01", "token": bob_tok}).encode()
    assert timelapse_app.process_mqtt_payload("timelapse/alice-cam-01/image", spoof_hdr + b"\n" + jpg) is None
    assert client.post(
        "/api/upload",
        headers={"Authorization": f"Bearer {bob_tok}"},
        data={"device_id": "alice-cam-01"},
        files={"image": ("s.jpg", jpg, "image/jpeg")},
    ).status_code == 403

    # Alice uploads repeatedly using permanent token (via MQTT and HTTP)
    alice_hdr = json.dumps({
        "device_id": "alice-cam-01",
        "timestamp": "2026-11-28T01:00:01Z",
        "token": alice_tok,
    }).encode()
    res_mqtt = timelapse_app.process_mqtt_payload("timelapse/alice-cam-01/image", alice_hdr + b"\n" + jpg)
    assert res_mqtt is not None
    assert res_mqtt["owner"] == "alice"
    assert res_mqtt["frame_count"] == 1

    res_http = client.post(
        "/api/upload",
        headers={"Authorization": f"Bearer {alice_tok}"},
        data={"device_id": "alice-cam-01", "timestamp": "2026-11-28T01:00:02Z"},
        files={"image": ("b.jpg", jpg, "image/jpeg")},
    )
    assert res_http.status_code == 200
    assert res_http.json()["owner"] == "alice"
    assert res_http.json()["frame_count"] == 2
    alice_fname = res_http.json()["filename"]

    # Bob uploads 1 frame using bob's permanent token
    bob_hdr = json.dumps({
        "device_id": "bob-cam-01",
        "timestamp": "2026-11-28T01:00:03Z",
        "token": bob_tok,
    }).encode()
    res_bob = timelapse_app.process_mqtt_payload("timelapse/bob-cam-01/image", bob_hdr + b"\n" + jpg)
    assert res_bob is not None
    assert res_bob["owner"] == "bob"
    assert res_bob["frame_count"] == 1

    # Alice accesses her own frames & builds timelapse
    login_client(client, "alice", "pw1")
    alice_devs = client.get("/api/devices").json()
    assert len(alice_devs) == 1
    assert alice_devs[0]["device_id"] == "alice-cam-01"
    assert alice_devs[0]["frame_count"] == 2
    assert client.post("/api/devices/alice-cam-01/timelapse", json={"fps": 10}).status_code == 200
    alice_vids = client.get("/api/devices/alice-cam-01/videos").json()
    assert len(alice_vids) == 1
    alice_vid_name = alice_vids[0]["filename"]

    # Alice cannot access Bob's frames/videos
    assert client.get("/api/devices/bob-cam-01/frames").status_code == 403
    assert client.get("/api/devices/bob-cam-01/videos").status_code == 403

    # Bob logs in -> sees only bob-cam-01, cannot access alice-cam-01
    client.post("/api/auth/logout")
    login_client(client, "bob", "pw2")
    bob_devs = client.get("/api/devices").json()
    assert len(bob_devs) == 1
    assert bob_devs[0]["device_id"] == "bob-cam-01"
    assert client.get("/api/devices/alice-cam-01/frames").status_code == 403
    assert client.get(f"/api/devices/alice-cam-01/frames/{alice_fname}").status_code == 403
    assert client.get(f"/api/devices/alice-cam-01/videos/{alice_vid_name}").status_code == 403

    # Admin ALSO cannot know about or access Alice's or Bob's devices, tokens, frames, or videos
    client.post("/api/auth/logout")
    login_client(client, "admin", "admin123")
    assert client.get("/api/devices").json() == []
    assert client.get("/api/devices?all=1").json() == []
    assert client.get("/api/devices?owner=alice").status_code == 403
    assert client.get("/api/device-tokens").json() == []
    assert client.get("/api/devices/alice-cam-01/frames").status_code == 403
    assert client.get("/api/devices/alice-cam-01/frames?owner=alice").status_code == 403
    assert client.get(f"/api/devices/alice-cam-01/frames/{alice_fname}").status_code == 403
    assert client.get("/api/devices/alice-cam-01/videos").status_code == 403
    assert client.get(f"/api/devices/alice-cam-01/videos/{alice_vid_name}").status_code == 403
    assert client.post("/api/devices/alice-cam-01/timelapse", json={"fps": 10}).status_code == 403
    assert client.delete("/api/devices/alice-cam-01").status_code == 403
    assert client.delete("/api/devices/alice-cam-01?owner=alice").status_code == 403

    # Revoking bob's token (only bob can see & revoke bob's token) stops future uploads
    client.post("/api/auth/logout")
    login_client(client, "bob", "pw2")
    toks = client.get("/api/device-tokens").json()
    assert len(toks) == 1
    tid = toks[0]["token_id"]
    client.post("/api/auth/logout")
    login_client(client, "admin", "admin123")
    assert client.delete(f"/api/device-tokens/{tid}").status_code == 403
    client.post("/api/auth/logout")
    login_client(client, "bob", "pw2")
    assert client.delete(f"/api/device-tokens/{tid}").status_code == 200
    assert timelapse_app.process_mqtt_payload("timelapse/bob-cam-01/image", bob_hdr + b"\n" + jpg) is None

    # Deleting alice removes her data, tokens, and releases alice-cam-01 for reuse
    client.post("/api/auth/logout")
    login_client(client, "admin", "admin123")
    assert client.delete("/api/users/alice").status_code == 200
    assert not (tmp_path / "users" / "alice").exists()
    assert timelapse_app.process_mqtt_payload("timelapse/alice-cam-01/image", alice_hdr + b"\n" + jpg) is None
    reclaim = client.post(
        "/api/device/login",
        json={"username": "bob", "password": "pw2", "device_id": "alice-cam-01"},
    )
    assert reclaim.status_code == 200


def test_upload_and_build_timelapse_with_device_token(client: TestClient, tmp_path: Path) -> None:
    login_client(client, "admin", "admin123")
    tok_resp = client.post(
        "/api/device/login",
        json={"username": "admin", "password": "admin123", "device_id": "esp-eye-test01"},
    )
    assert tok_resp.status_code == 200
    dev_token = tok_resp.json()["token"]

    for idx, color in enumerate([(30, 60, 200), (40, 180, 60), (200, 80, 30)]):
        jpg = make_test_jpeg(color, f"frame-{idx}")
        resp = client.post(
            "/api/upload",
            headers={"Authorization": f"Bearer {dev_token}"},
            data={
                "device_id": "esp-eye-test01",
                "timestamp": f"2026-11-26T10:00:0{idx}Z",
                "epoch": str(1795687200 + idx),
                "boot_count": str(idx + 1),
                "rssi": "-55",
                "warmup_ms": "2500",
            },
            files={"image": ("frame.jpg", jpg, "image/jpeg")},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["device_id"] == "esp-eye-test01"
        assert body["frame_count"] == idx + 1

    devs = client.get("/api/devices").json()
    assert len(devs) == 1
    assert devs[0]["device_id"] == "esp-eye-test01"
    assert devs[0]["frame_count"] == 3

    vid_resp = client.post(
        "/api/devices/esp-eye-test01/timelapse",
        json={"fps": 12, "overlay_timestamp": True},
    )
    assert vid_resp.status_code == 200
    vid = vid_resp.json()
    assert vid["ok"] is True
    assert vid["frames"] == 3
    assert vid["resolution"] == "320x240"

    video_path = tmp_path / "users" / "admin" / "devices" / "esp-eye-test01" / "videos" / vid["filename"]
    assert video_path.exists()
    assert video_path.stat().st_size > 0

    cap = cv2.VideoCapture(str(video_path))
    assert cap.isOpened()
    frame_cnt = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()
    assert frame_cnt == 3


def test_legacy_bearer_and_basic_auth(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timelapse_app.settings, "auth_token", "secret-token-123")
    jpg = make_test_jpeg((10, 20, 30), "auth")

    assert client.post(
        "/api/upload",
        headers={"Authorization": "Bearer wrong"},
        data={"device_id": "esp-eye-02", "timestamp": "2026-11-26T10:00:00Z"},
        files={"image": ("a.jpg", jpg, "image/jpeg")},
    ).status_code == 401

    r3 = client.post(
        "/api/upload",
        headers={"Authorization": "Bearer secret-token-123"},
        data={"device_id": "esp-eye-02", "timestamp": "2026-11-26T10:00:00Z"},
        files={"image": ("a.jpg", jpg, "image/jpeg")},
    )
    assert r3.status_code == 200
    assert r3.json()["ok"] is True

    monkeypatch.setattr(timelapse_app.settings, "auth_token", "")
    monkeypatch.setattr(timelapse_app.settings, "auth_user", "camera1")
    monkeypatch.setattr(timelapse_app.settings, "auth_pass", "pass456")

    bad = base64.b64encode(b"camera1:wrong").decode()
    assert client.post(
        "/api/upload",
        headers={"Authorization": f"Basic {bad}"},
        data={"device_id": "esp-eye-03", "timestamp": "2026-11-26T10:00:00Z"},
        files={"image": ("a.jpg", jpg, "image/jpeg")},
    ).status_code == 401

    good = base64.b64encode(b"camera1:pass456").decode()
    r2 = client.post(
        "/api/upload",
        headers={"Authorization": f"Basic {good}"},
        data={"device_id": "esp-eye-03", "timestamp": "2026-11-26T10:00:00Z"},
        files={"image": ("a.jpg", jpg, "image/jpeg")},
    )
    assert r2.status_code == 200
    assert r2.json()["ok"] is True


def test_local_timestamp_pagination_and_delete(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timelapse_app.settings, "allow_anonymous_upload", True)
    assert timelapse_app.format_local_timestamp("2026-11-26T10:03:31Z", tz_offset_minutes=-420) == "2026-11-26 17:03:31"

    login_client(client, "admin", "admin123")
    uploaded_names: list[str] = []
    for i in range(15):
        jpg = make_test_jpeg((i * 10, 80, 160), f"f-{i}")
        r = client.post(
            "/api/upload",
            data={"device_id": "esp-eye-page", "timestamp": f"2026-11-26T10:00:{i:02d}Z"},
            files={"image": (f"f{i}.jpg", jpg, "image/jpeg")},
        )
        assert r.status_code == 200
        uploaded_names.append(r.json()["filename"])

    p1 = client.get("/api/devices/esp-eye-page/frames").json()
    assert p1["total"] == 15
    assert p1["page"] == 1
    assert p1["page_size"] == 10
    assert p1["total_pages"] == 2
    assert len(p1["items"]) == 10

    p2 = client.get("/api/devices/esp-eye-page/frames?page=2").json()
    assert p2["page"] == 2
    assert len(p2["items"]) == 5

    del_one = client.delete(f"/api/devices/esp-eye-page/frames/{uploaded_names[0]}")
    assert del_one.status_code == 200
    assert del_one.json()["remaining_frames"] == 14

    del_bulk = client.post(
        "/api/devices/esp-eye-page/frames/delete",
        json={"filenames": [uploaded_names[1], uploaded_names[2]]},
    )
    assert del_bulk.status_code == 200
    assert del_bulk.json()["deleted_count"] == 2
    assert del_bulk.json()["remaining_frames"] == 12

    del_all = client.post(
        "/api/devices/esp-eye-page/frames/delete",
        json={"delete_all": True},
    )
    assert del_all.status_code == 200
    assert del_all.json()["remaining_frames"] == 0


def test_delete_video_and_legacy_migration(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timelapse_app.settings, "allow_anonymous_upload", True)
    # Simulate legacy devices directory before startup migration
    legacy_frames = tmp_path / "devices" / "legacy-cam" / "frames"
    legacy_frames.mkdir(parents=True)
    (legacy_frames / "20260101_000000_000000_aaaaaa.jpg").write_bytes(make_test_jpeg((10, 50, 90), "old"))

    login_client(client, "admin", "admin123")
    devs = client.get("/api/devices").json()
    assert any(d["device_id"] == "legacy-cam" and d["frame_count"] == 1 for d in devs)

    jpg = make_test_jpeg((90, 140, 200), "vid")
    r = client.post(
        "/api/upload",
        data={"device_id": "esp-eye-vid", "timestamp": "2026-11-27T06:00:00Z"},
        files={"image": ("v.jpg", jpg, "image/jpeg")},
    )
    assert r.status_code == 200

    vid = client.post("/api/devices/esp-eye-vid/timelapse", json={"fps": 10}).json()
    assert vid["ok"] is True
    fname = vid["filename"]

    del_res = client.delete(f"/api/devices/esp-eye-vid/videos/{fname}")
    assert del_res.status_code == 200
    assert del_res.json()["remaining_videos"] == 0
    assert client.delete(f"/api/devices/esp-eye-vid/videos/{fname}").status_code == 404
    assert client.get("/api/devices/esp-eye-vid/videos").json() == []


def test_separate_manage_page_and_delete_device(client: TestClient) -> None:
    dash_html = client.get("/").text
    assert 'const PAGE_MODE = "dashboard"' in dash_html
    assert '<a href="/" class="nav-link" aria-current="page">' in dash_html

    manage_html = client.get("/manage").text
    assert 'const PAGE_MODE = "manage"' in manage_html
    assert '<a href="/manage" class="nav-link" id="navManageLink" aria-current="page">' in manage_html
    assert client.get("/admin").status_code == 200

    login_client(client, "admin", "admin123")
    client.post("/api/users", json={"username": "alice", "password": "pw1"})
    client.post("/api/users", json={"username": "bob", "password": "pw2"})
    client.post("/api/auth/logout")

    tok = client.post(
        "/api/device/login",
        json={"username": "alice", "password": "pw1", "device_id": "cam-to-delete"},
    ).json()["token"]
    jpg = make_test_jpeg((10, 200, 100), "deldev")
    assert client.post(
        "/api/upload",
        headers={"Authorization": f"Bearer {tok}"},
        data={"device_id": "cam-to-delete"},
        files={"image": ("f.jpg", jpg, "image/jpeg")},
    ).status_code == 200

    # Bob cannot delete Alice's device; Admin ALSO cannot delete Alice's device
    login_client(client, "bob", "pw2")
    assert client.delete("/api/devices/cam-to-delete?owner=alice").status_code == 403
    assert client.delete("/api/devices/cam-to-delete").status_code == 403
    client.post("/api/auth/logout")

    login_client(client, "admin", "admin123")
    assert client.delete("/api/devices/cam-to-delete?owner=alice").status_code == 403
    assert client.delete("/api/devices/cam-to-delete").status_code == 403
    client.post("/api/auth/logout")

    # Alice deletes her own device -> frames & token are removed and device_id can be reused
    login_client(client, "alice", "pw1")
    del_dev = client.delete("/api/devices/cam-to-delete")
    assert del_dev.status_code == 200
    assert del_dev.json()["device_id"] == "cam-to-delete"
    assert client.get("/api/devices").json() == []
    assert client.get("/api/device-tokens").json() == []
    assert client.post(
        "/api/device/login",
        json={"username": "bob", "password": "pw2", "device_id": "cam-to-delete"},
    ).status_code == 200


def test_timelapse_rotate_and_reverse(client: TestClient, tmp_path: Path) -> None:
    login_client(client, "admin", "admin123")
    tok = client.post(
        "/api/device/login",
        json={"username": "admin", "password": "admin123", "device_id": "cam-rot"},
    ).json()["token"]

    # Upload 3 distinctly colored 320x240 frames: Red (BGR 0,0,255), Green (0,255,0), Blue (255,0,0)
    colors = [(0, 0, 255), (0, 255, 0), (255, 0, 0)]
    for idx, color in enumerate(colors):
        jpg = make_test_jpeg(color, f"c-{idx}")
        r = client.post(
            "/api/upload",
            headers={"Authorization": f"Bearer {tok}"},
            data={"device_id": "cam-rot", "timestamp": f"2026-11-30T07:00:0{idx}Z"},
            files={"image": (f"c{idx}.jpg", jpg, "image/jpeg")},
        )
        assert r.status_code == 200

    # Invalid rotation rejected
    bad = client.post("/api/devices/cam-rot/timelapse", json={"fps": 10, "rotate": 45})
    assert bad.status_code == 400

    # Rotate right 90 deg + reverse order
    r_cw = client.post(
        "/api/devices/cam-rot/timelapse",
        json={"fps": 10, "rotate": 90, "reverse": True},
    )
    assert r_cw.status_code == 200
    body = r_cw.json()
    assert body["rotate"] == 90
    assert body["reverse"] is True
    assert body["resolution"] == "240x320"
    assert body["frames"] == 3

    vpath = tmp_path / "users" / "admin" / "devices" / "cam-rot" / "videos" / body["filename"]
    cap = cv2.VideoCapture(str(vpath))
    assert cap.isOpened()
    ok1, f1 = cap.read()
    ok2, f2 = cap.read()
    ok3, f3 = cap.read()
    cap.release()
    assert ok1 and ok2 and ok3
    assert f1.shape[:2] == (320, 240)
    # Reversed: first frame should be predominantly Blue (B > R), last frame Red (R > B)
    assert float(f1[:, :, 0].mean()) > float(f1[:, :, 2].mean()) + 100
    assert float(f3[:, :, 2].mean()) > float(f3[:, :, 0].mean()) + 100

    # Rotate left 90 deg (-90 normalized to 270)
    r_ccw = client.post(
        "/api/devices/cam-rot/timelapse",
        json={"fps": 10, "rotate": -90, "reverse": False},
    )
    assert r_ccw.status_code == 200
    assert r_ccw.json()["rotate"] == 270
    assert r_ccw.json()["resolution"] == "240x320"


def test_timelapse_time_range_filter(client: TestClient, tmp_path: Path) -> None:
    login_client(client, "admin", "admin123")
    tok = client.post(
        "/api/device/login",
        json={"username": "admin", "password": "admin123", "device_id": "cam-range"},
    ).json()["token"]

    # 4 frames: 08:00Z (Blue), 09:00Z (Green), 10:00Z (Red), 11:00Z (White)
    samples = [
        ("2026-12-01T08:00:00Z", (255, 0, 0)),
        ("2026-12-01T09:00:00Z", (0, 255, 0)),
        ("2026-12-01T10:00:00Z", (0, 0, 255)),
        ("2026-12-01T11:00:00Z", (240, 240, 240)),
    ]
    for idx, (ts, color) in enumerate(samples):
        jpg = make_test_jpeg(color, f"t-{idx}")
        r = client.post(
            "/api/upload",
            headers={"Authorization": f"Bearer {tok}"},
            data={"device_id": "cam-range", "timestamp": ts},
            files={"image": (f"t{idx}.jpg", jpg, "image/jpeg")},
        )
        assert r.status_code == 200

    # Filter UTC ISO range [08:30Z, 10:30Z] -> should pick 09:00Z (Green) and 10:00Z (Red)
    r_range = client.post(
        "/api/devices/cam-range/timelapse",
        json={
            "fps": 10,
            "start_time": "2026-12-01T08:30:00Z",
            "end_time": "2026-12-01T10:30:00Z",
        },
    )
    assert r_range.status_code == 200
    body = r_range.json()
    assert body["frames"] == 2

    vpath = tmp_path / "users" / "admin" / "devices" / "cam-range" / "videos" / body["filename"]
    cap = cv2.VideoCapture(str(vpath))
    assert cap.isOpened()
    ok1, f1 = cap.read()
    ok2, f2 = cap.read()
    ok3, _ = cap.read()
    cap.release()
    assert ok1 and ok2 and not ok3
    assert float(f1[:, :, 1].mean()) > float(f1[:, :, 0].mean()) + 100  # Green
    assert float(f2[:, :, 2].mean()) > float(f2[:, :, 1].mean()) + 100  # Red

    # Filter using naive local time + tz_offset_minutes=-420 (UTC+7): 15:30..17:30 == 08:30Z..10:30Z
    r_local = client.post(
        "/api/devices/cam-range/timelapse",
        json={
            "fps": 10,
            "start_time": "2026-12-01T15:30:00",
            "end_time": "2026-12-01T17:30:00",
            "tz_offset_minutes": -420,
        },
    )
    assert r_local.status_code == 200
    assert r_local.json()["frames"] == 2

    # Error cases: empty window, start > end, invalid format
    assert client.post(
        "/api/devices/cam-range/timelapse",
        json={"fps": 10, "start_time": "2026-12-02T00:00:00Z", "end_time": "2026-12-02T01:00:00Z"},
    ).status_code == 400
    assert client.post(
        "/api/devices/cam-range/timelapse",
        json={"fps": 10, "start_time": "2026-12-01T12:00:00Z", "end_time": "2026-12-01T08:00:00Z"},
    ).status_code == 400
    assert client.post(
        "/api/devices/cam-range/timelapse",
        json={"fps": 10, "start_time": "not-a-date"},
    ).status_code == 400
