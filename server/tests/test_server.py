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


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(timelapse_app.settings, "data_dir", tmp_path)
    monkeypatch.setattr(timelapse_app.settings, "auth_token", "")
    monkeypatch.setattr(timelapse_app.settings, "auth_user", "")
    monkeypatch.setattr(timelapse_app.settings, "auth_pass", "")
    monkeypatch.setattr(timelapse_app.settings, "auto_video_every", 0)
    monkeypatch.setattr(timelapse_app.settings, "mqtt_enabled", False)
    return TestClient(timelapse_app.app)


def test_upload_and_build_timelapse_no_auth(client: TestClient, tmp_path: Path) -> None:
    for idx, color in enumerate([(30, 60, 200), (40, 180, 60), (200, 80, 30)]):
        jpg = make_test_jpeg(color, f"frame-{idx}")
        resp = client.post(
            "/api/upload",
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

    video_path = tmp_path / "devices" / "esp-eye-test01" / "videos" / vid["filename"]
    assert video_path.exists()
    assert video_path.stat().st_size > 0

    cap = cv2.VideoCapture(str(video_path))
    assert cap.isOpened()
    frame_cnt = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()
    assert frame_cnt == 3


def test_bearer_token_auth(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timelapse_app.settings, "auth_token", "secret-token-123")
    jpg = make_test_jpeg((10, 20, 30), "auth")

    # Missing auth
    r1 = client.post(
        "/api/upload",
        data={"device_id": "esp-eye-02", "timestamp": "2026-11-26T10:00:00Z"},
        files={"image": ("a.jpg", jpg, "image/jpeg")},
    )
    assert r1.status_code == 401

    # Wrong token
    r2 = client.post(
        "/api/upload",
        headers={"Authorization": "Bearer wrong"},
        data={"device_id": "esp-eye-02", "timestamp": "2026-11-26T10:00:00Z"},
        files={"image": ("a.jpg", jpg, "image/jpeg")},
    )
    assert r2.status_code == 401

    # Valid token
    r3 = client.post(
        "/api/upload",
        headers={"Authorization": "Bearer secret-token-123"},
        data={"device_id": "esp-eye-02", "timestamp": "2026-11-26T10:00:00Z"},
        files={"image": ("a.jpg", jpg, "image/jpeg")},
    )
    assert r3.status_code == 200
    assert r3.json()["ok"] is True


def test_basic_auth(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timelapse_app.settings, "auth_user", "camera1")
    monkeypatch.setattr(timelapse_app.settings, "auth_pass", "pass456")
    jpg = make_test_jpeg((80, 90, 100), "basic")

    bad = base64.b64encode(b"camera1:wrong").decode()
    r1 = client.post(
        "/api/upload",
        headers={"Authorization": f"Basic {bad}"},
        data={"device_id": "esp-eye-03", "timestamp": "2026-11-26T10:00:00Z"},
        files={"image": ("a.jpg", jpg, "image/jpeg")},
    )
    assert r1.status_code == 401

    good = base64.b64encode(b"camera1:pass456").decode()
    r2 = client.post(
        "/api/upload",
        headers={"Authorization": f"Basic {good}"},
        data={"device_id": "esp-eye-03", "timestamp": "2026-11-26T10:00:00Z"},
        files={"image": ("a.jpg", jpg, "image/jpeg")},
    )
    assert r2.status_code == 200
    assert r2.json()["ok"] is True


def test_upload_root_alias_no_auth(client: TestClient) -> None:
    jpg = make_test_jpeg((50, 120, 220), "root")
    resp = client.post(
        "/",
        data={"device_id": "esp-eye-root", "timestamp": "2026-11-26T10:00:00Z"},
        files={"image": ("root.jpg", jpg, "image/jpeg")},
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["device_id"] == "esp-eye-root"


def test_local_timestamp_conversion(client: TestClient) -> None:
    assert timelapse_app.format_local_timestamp("2026-11-26T10:03:31Z", tz_offset_minutes=-420) == "2026-11-26 17:03:31"
    jpg = make_test_jpeg((20, 40, 60), "tz")
    resp = client.post(
        "/api/upload",
        data={"device_id": "esp-eye-tz", "timestamp": "2026-11-26T10:03:31Z"},
        files={"image": ("tz.jpg", jpg, "image/jpeg")},
    )
    assert resp.status_code == 200
    assert "local_timestamp" in resp.json()
    page = client.get("/api/devices/esp-eye-tz/frames").json()
    assert page["total"] == 1
    assert page["page"] == 1
    assert page["page_size"] == 10
    frames = page["items"]
    assert len(frames) == 1
    assert frames[0]["timestamp"] == "2026-11-26T10:03:31Z"
    assert frames[0]["local_timestamp"] == timelapse_app.format_local_timestamp("2026-11-26T10:03:31Z")


def test_pagination_and_delete_frames(client: TestClient) -> None:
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

    # Default page_size is 10 -> page 1 has 10 items, page 2 has 5 items
    p1 = client.get("/api/devices/esp-eye-page/frames").json()
    assert p1["total"] == 15
    assert p1["page"] == 1
    assert p1["page_size"] == 10
    assert p1["total_pages"] == 2
    assert len(p1["items"]) == 10

    p2 = client.get("/api/devices/esp-eye-page/frames?page=2").json()
    assert p2["page"] == 2
    assert len(p2["items"]) == 5

    # Delete a single frame
    del_one = client.delete(f"/api/devices/esp-eye-page/frames/{uploaded_names[0]}")
    assert del_one.status_code == 200
    assert del_one.json()["remaining_frames"] == 14

    # Bulk delete 2 frames
    del_bulk = client.post(
        "/api/devices/esp-eye-page/frames/delete",
        json={"filenames": [uploaded_names[1], uploaded_names[2]]},
    )
    assert del_bulk.status_code == 200
    assert del_bulk.json()["deleted_count"] == 2
    assert del_bulk.json()["remaining_frames"] == 12

    # Delete all remaining frames
    del_all = client.post(
        "/api/devices/esp-eye-page/frames/delete",
        json={"delete_all": True},
    )
    assert del_all.status_code == 200
    assert del_all.json()["remaining_frames"] == 0
    empty_page = client.get("/api/devices/esp-eye-page/frames").json()
    assert empty_page["total"] == 0
    assert empty_page["items"] == []


def test_mqtt_payload_ingestion_and_token(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    jpg = make_test_jpeg((10, 150, 220), "mqtt")
    header = json.dumps({
        "device_id": "esp-eye-mqtt01",
        "timestamp": "2026-11-27T02:30:00Z",
        "epoch": 1795746600,
        "boot_count": 4,
        "rssi": -48,
        "warmup_ms": 2500,
    }).encode("utf-8")

    # Without token restriction
    res = timelapse_app.process_mqtt_payload("timelapse/esp-eye-mqtt01/image", header + b"\n" + jpg)
    assert res is not None
    assert res["ok"] is True
    assert res["device_id"] == "esp-eye-mqtt01"
    assert res["frame_count"] == 1

    # With token restriction enabled
    monkeypatch.setattr(timelapse_app.settings, "auth_token", "mqtt-tok-99")
    bad = timelapse_app.process_mqtt_payload("timelapse/esp-eye-mqtt01/image", header + b"\n" + jpg)
    assert bad is None

    auth_header = json.dumps({
        "device_id": "esp-eye-mqtt01",
        "timestamp": "2026-11-27T02:31:00Z",
        "token": "mqtt-tok-99",
    }).encode("utf-8")
    good = timelapse_app.process_mqtt_payload("timelapse/esp-eye-mqtt01/image", auth_header + b"\n" + jpg)
    assert good is not None
    assert good["frame_count"] == 2

    page = client.get("/api/devices/esp-eye-mqtt01/frames").json()
    assert page["total"] == 2


def test_delete_video(client: TestClient) -> None:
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

    vids_before = client.get("/api/devices/esp-eye-vid/videos").json()
    assert len(vids_before) == 1

    del_res = client.delete(f"/api/devices/esp-eye-vid/videos/{fname}")
    assert del_res.status_code == 200
    assert del_res.json()["remaining_videos"] == 0

    assert client.delete(f"/api/devices/esp-eye-vid/videos/{fname}").status_code == 404
    assert client.get("/api/devices/esp-eye-vid/videos").json() == []
