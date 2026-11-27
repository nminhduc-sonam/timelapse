from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np
import paho.mqtt.client as mqtt
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

logger = logging.getLogger("timelapse.server")

DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "data"
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_identifier(value: str, fallback: str = "unknown") -> str:
    cleaned = SAFE_NAME_RE.sub("_", value.strip()).strip("._-")
    return cleaned[:64] if cleaned else fallback


def sanitize_filename(name: str) -> str:
    base = Path(name).name
    cleaned = SAFE_NAME_RE.sub("_", base).strip("._")
    if not cleaned:
        raise HTTPException(status_code=400, detail="Invalid filename")
    return cleaned


def format_local_timestamp(
    ts_str: str,
    fallback: str = "",
    tz_offset_minutes: Optional[int] = None,
) -> str:
    """Convert ISO-8601 UTC/offset timestamp to local time (YYYY-MM-DD HH:MM:SS)."""
    for candidate in (ts_str, fallback):
        text = (candidate or "").strip()
        if not text:
            continue
        try:
            iso = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if tz_offset_minutes is not None:
                target_tz = timezone(timedelta(minutes=-tz_offset_minutes))
                local_dt = dt.astimezone(target_tz)
            else:
                local_dt = dt.astimezone()
            return local_dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return (ts_str or fallback or "").strip()


class ServerSettings:
    def __init__(self) -> None:
        self.data_dir = Path(os.getenv("TIMELAPSE_DATA_DIR", str(DEFAULT_DATA_DIR))).resolve()
        self.auth_token = os.getenv("TIMELAPSE_AUTH_TOKEN", "")
        self.auth_user = os.getenv("TIMELAPSE_AUTH_USER", "")
        self.auth_pass = os.getenv("TIMELAPSE_AUTH_PASS", "")
        self.auto_video_every = int(os.getenv("TIMELAPSE_AUTO_VIDEO_EVERY", "0") or "0")
        self.auto_video_fps = int(os.getenv("TIMELAPSE_AUTO_VIDEO_FPS", "24") or "24")
        self.mqtt_enabled = os.getenv("TIMELAPSE_MQTT_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
        self.mqtt_broker = os.getenv("TIMELAPSE_MQTT_BROKER", "localhost")
        self.mqtt_port = int(os.getenv("TIMELAPSE_MQTT_PORT", "1883") or "1883")
        self.mqtt_topic = os.getenv("TIMELAPSE_MQTT_TOPIC", "timelapse/+/image")
        self.mqtt_user = os.getenv("TIMELAPSE_MQTT_USER", "")
        self.mqtt_pass = os.getenv("TIMELAPSE_MQTT_PASS", "")


settings = ServerSettings()
mqtt_state: dict[str, Any] = {"connected": False, "last_error": None}
_mqtt_client: Optional[mqtt.Client] = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    start_mqtt_subscriber()
    try:
        yield
    finally:
        stop_mqtt_subscriber()


app = FastAPI(title="ESP-EYE Timelapse Server", version="1.1.0", lifespan=lifespan)


def get_device_dir(device_id: str) -> Path:
    safe_id = sanitize_identifier(device_id)
    dev_dir = settings.data_dir / "devices" / safe_id
    (dev_dir / "frames").mkdir(parents=True, exist_ok=True)
    (dev_dir / "videos").mkdir(parents=True, exist_ok=True)
    return dev_dir


def verify_upload_auth(authorization: Optional[str] = Header(default=None)) -> None:
    token_required = bool(settings.auth_token)
    basic_required = bool(settings.auth_user and settings.auth_pass)

    if not token_required and not basic_required:
        return

    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header",
            headers={"WWW-Authenticate": "Bearer, Basic"},
        )

    scheme, _, credentials = authorization.partition(" ")
    scheme_lower = scheme.lower()

    if scheme_lower == "bearer" and token_required:
        if hmac.compare_digest(credentials.strip(), settings.auth_token):
            return

    if scheme_lower == "basic" and basic_required:
        try:
            decoded = base64.b64decode(credentials.strip()).decode("utf-8")
            user, _, pwd = decoded.partition(":")
            if (
                hmac.compare_digest(user, settings.auth_user)
                and hmac.compare_digest(pwd, settings.auth_pass)
            ):
                return
        except Exception:
            pass

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid credentials",
        headers={"WWW-Authenticate": "Bearer, Basic"},
    )


def build_timelapse_video(
    device_id: str,
    fps: int = 24,
    overlay_timestamp: bool = False,
    limit: Optional[int] = None,
    tz_offset_minutes: Optional[int] = None,
) -> dict[str, Any]:
    dev_dir = get_device_dir(device_id)
    frames_dir = dev_dir / "frames"
    videos_dir = dev_dir / "videos"

    frame_files = sorted(
        [p for p in frames_dir.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"}]
    )
    if limit and limit > 0:
        frame_files = frame_files[-limit:]

    if not frame_files:
        raise HTTPException(status_code=400, detail="No frames available for this device")

    # Load metadata map if present for timestamp overlay
    meta_map: dict[str, dict[str, Any]] = {}
    meta_file = dev_dir / "metadata.jsonl"
    if meta_file.exists():
        for line in meta_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if "filename" in rec:
                    meta_map[rec["filename"]] = rec
            except json.JSONDecodeError:
                continue

    first_img = None
    for p in frame_files:
        first_img = cv2.imread(str(p))
        if first_img is not None:
            break

    if first_img is None:
        raise HTTPException(status_code=400, detail="Unable to decode any frame images")

    height, width = first_img.shape[:2]
    width -= width % 2
    height -= height % 2
    ts_slug = datetime.now().strftime("%Y%m%d_%H%M%S")
    video_name = f"timelapse_{sanitize_identifier(device_id)}_{ts_slug}.mp4"
    video_path = videos_dir / video_name

    writer = None
    chosen_codec = None
    for codec in ("avc1", "mp4v"):
        fourcc = cv2.VideoWriter_fourcc(*codec)
        candidate = cv2.VideoWriter(str(video_path), fourcc, float(fps), (width, height))
        if candidate.isOpened():
            writer = candidate
            chosen_codec = codec
            break
        candidate.release()

    if writer is None:
        raise HTTPException(status_code=500, detail="Could not initialize OpenCV VideoWriter")

    written_frames = 0
    try:
        for p in frame_files:
            img = cv2.imread(str(p))
            if img is None:
                continue
            if img.shape[1] != width or img.shape[0] != height:
                img = cv2.resize(img, (width, height), interpolation=cv2.INTER_AREA)

            if overlay_timestamp:
                rec = meta_map.get(p.name, {})
                label = format_local_timestamp(
                    rec.get("timestamp", ""),
                    rec.get("received_at", ""),
                    tz_offset_minutes=tz_offset_minutes,
                ) or p.stem
                cv2.putText(
                    img,
                    label,
                    (16, height - 20),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.7,
                    (255, 255, 255),
                    2,
                    cv2.LINE_AA,
                )
            writer.write(img)
            written_frames += 1
    finally:
        writer.release()

    if written_frames == 0 or not video_path.exists():
        raise HTTPException(status_code=500, detail="Failed to write timelapse video")

    if transcode_to_h264(video_path):
        chosen_codec = "h264"

    return {
        "ok": True,
        "device_id": sanitize_identifier(device_id),
        "filename": video_name,
        "frames": written_frames,
        "fps": fps,
        "codec": chosen_codec,
        "resolution": f"{width}x{height}",
        "size_bytes": video_path.stat().st_size,
        "url": f"/api/devices/{sanitize_identifier(device_id)}/videos/{video_name}?v={int(video_path.stat().st_mtime)}",
    }


def transcode_to_h264(video_path: Path) -> bool:
    """Re-encode MP4 to browser-compatible H.264 (yuv420p + faststart) when ffmpeg is available."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not video_path.is_file():
        return False
    tmp_path = video_path.with_name(f".{video_path.stem}.h264.mp4")
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(video_path),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-an",
                str(tmp_path),
            ],
            capture_output=True,
            timeout=300,
            check=False,
        )
        if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
            tmp_path.replace(video_path)
            return True
        logger.warning("ffmpeg H.264 transcode failed (%s): %s", proc.returncode, proc.stderr.decode(errors="ignore")[-300:])
    except Exception as exc:
        logger.warning("ffmpeg transcode exception: %s", exc)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return False


class TimelapseRequest(BaseModel):
    fps: int = Field(default=24, ge=1, le=120)
    overlay_timestamp: bool = False
    limit: Optional[int] = Field(default=None, ge=1, le=50000)
    tz_offset_minutes: Optional[int] = Field(default=None, ge=-840, le=840)


class DeleteFramesRequest(BaseModel):
    filenames: list[str] = Field(default_factory=list)
    delete_all: bool = False


def remove_metadata_entries(dev_dir: Path, deleted_names: set[str]) -> None:
    meta_file = dev_dir / "metadata.jsonl"
    if not meta_file.exists() or not deleted_names:
        return
    kept_lines: list[str] = []
    for line in meta_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            if rec.get("filename") in deleted_names:
                continue
        except json.JSONDecodeError:
            pass
        kept_lines.append(line)
    content = ("\n".join(kept_lines) + "\n") if kept_lines else ""
    meta_file.write_text(content, encoding="utf-8")


@app.get("/api/server/info")
def server_info() -> dict[str, Any]:
    return {
        "ok": True,
        "auth_token_enabled": bool(settings.auth_token),
        "auth_basic_enabled": bool(settings.auth_user and settings.auth_pass),
        "auto_video_every": settings.auto_video_every,
        "mqtt_enabled": settings.mqtt_enabled,
        "mqtt_broker": settings.mqtt_broker,
        "mqtt_port": settings.mqtt_port,
        "mqtt_topic": settings.mqtt_topic,
        "mqtt_connected": bool(mqtt_state["connected"]),
    }


def save_received_frame(
    raw: bytes,
    device_id: str,
    timestamp: str = "",
    epoch: Optional[int] = None,
    boot_count: Optional[int] = None,
    rssi: Optional[int] = None,
    warmup_ms: Optional[int] = None,
    firmware_version: Optional[str] = None,
) -> dict[str, Any]:
    if not raw:
        raise ValueError("Empty image payload")

    arr = np.frombuffer(raw, dtype=np.uint8)
    decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if decoded is None:
        raise ValueError("Invalid JPEG/image payload")

    safe_dev = sanitize_identifier(device_id)
    dev_dir = get_device_dir(safe_dev)

    received_dt = datetime.now(timezone.utc)
    received_iso = received_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    effective_ts = timestamp.strip() or received_iso

    # Prefix sortable UTC receive time so frames stay chronologically ordered even before NTP sync
    sort_prefix = received_dt.strftime("%Y%m%d_%H%M%S_%f")
    rand_suffix = secrets.token_hex(3)
    filename = f"{sort_prefix}_{rand_suffix}.jpg"
    frame_path = dev_dir / "frames" / filename
    frame_path.write_bytes(raw)

    record = {
        "filename": filename,
        "device_id": safe_dev,
        "timestamp": effective_ts,
        "received_at": received_iso,
        "epoch": epoch,
        "boot_count": boot_count,
        "rssi": rssi,
        "warmup_ms": warmup_ms,
        "firmware_version": firmware_version,
        "size_bytes": len(raw),
        "resolution": f"{decoded.shape[1]}x{decoded.shape[0]}",
    }
    meta_file = dev_dir / "metadata.jsonl"
    with meta_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    frame_count = len([p for p in (dev_dir / "frames").iterdir() if p.is_file()])

    auto_video = None
    if settings.auto_video_every > 0 and frame_count % settings.auto_video_every == 0:
        auto_video = build_timelapse_video(safe_dev, fps=settings.auto_video_fps)

    return {
        "ok": True,
        "device_id": safe_dev,
        "filename": filename,
        "timestamp": effective_ts,
        "local_timestamp": format_local_timestamp(effective_ts, received_iso),
        "received_at": received_iso,
        "frame_count": frame_count,
        "auto_video": auto_video,
    }


def process_mqtt_payload(topic: str, payload: bytes) -> Optional[dict[str, Any]]:
    """Parse '<json_header>\\n<jpeg_bytes>' or raw JPEG payload received from MQTT."""
    parts = [p for p in topic.split("/") if p]
    topic_device = parts[-2] if len(parts) >= 2 and parts[-1] == "image" else (parts[-1] if parts else "unknown")

    header: dict[str, Any] = {}
    raw_img = payload
    if payload.startswith(b"{"):
        nl = payload.find(b"\n")
        if nl <= 0:
            logger.warning("MQTT message on %s missing header newline separator", topic)
            return None
        try:
            header = json.loads(payload[:nl].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning("Invalid MQTT JSON header on %s: %s", topic, exc)
            return None
        raw_img = payload[nl + 1 :]

    if settings.auth_token:
        supplied = str(header.get("token", ""))
        if not hmac.compare_digest(supplied, settings.auth_token):
            logger.warning("Rejected unauthorized MQTT frame on %s", topic)
            return None

    device_id = str(header.get("device_id") or topic_device)
    try:
        return save_received_frame(
            raw=raw_img,
            device_id=device_id,
            timestamp=str(header.get("timestamp") or ""),
            epoch=header.get("epoch"),
            boot_count=header.get("boot_count"),
            rssi=header.get("rssi"),
            warmup_ms=header.get("warmup_ms"),
            firmware_version=header.get("firmware_version"),
        )
    except ValueError as exc:
        logger.warning("Rejected invalid MQTT image on %s: %s", topic, exc)
        return None


def start_mqtt_subscriber() -> None:
    global _mqtt_client
    if not settings.mqtt_enabled or not settings.mqtt_broker or _mqtt_client is not None:
        return

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"timelapse-server-{secrets.token_hex(3)}",
    )
    if settings.mqtt_user:
        client.username_pw_set(settings.mqtt_user, settings.mqtt_pass or None)

    def on_connect(cli: mqtt.Client, _userdata: Any, _flags: Any, reason_code: Any, _props: Any) -> None:
        if reason_code == 0:
            mqtt_state["connected"] = True
            mqtt_state["last_error"] = None
            cli.subscribe(settings.mqtt_topic, qos=1)
            logger.info("MQTT connected to %s:%s, subscribed to %s", settings.mqtt_broker, settings.mqtt_port, settings.mqtt_topic)
        else:
            mqtt_state["connected"] = False
            mqtt_state["last_error"] = str(reason_code)

    def on_disconnect(_cli: mqtt.Client, _userdata: Any, _flags: Any, reason_code: Any, _props: Any) -> None:
        mqtt_state["connected"] = False
        if reason_code != 0:
            mqtt_state["last_error"] = str(reason_code)

    def on_message(_cli: mqtt.Client, _userdata: Any, msg: mqtt.MQTTMessage) -> None:
        process_mqtt_payload(msg.topic, msg.payload)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.reconnect_delay_set(min_delay=1, max_delay=15)
    client.connect_async(settings.mqtt_broker, settings.mqtt_port, keepalive=60)
    client.loop_start()
    _mqtt_client = client


def stop_mqtt_subscriber() -> None:
    global _mqtt_client
    if _mqtt_client is not None:
        try:
            _mqtt_client.loop_stop()
            _mqtt_client.disconnect()
        except Exception:
            pass
        _mqtt_client = None
        mqtt_state["connected"] = False


@app.post("/", dependencies=[Depends(verify_upload_auth)])
@app.post("/api/upload", dependencies=[Depends(verify_upload_auth)])
async def upload_frame(
    image: UploadFile = File(...),
    device_id: str = Form(...),
    timestamp: str = Form(""),
    epoch: Optional[int] = Form(default=None),
    boot_count: Optional[int] = Form(default=None),
    rssi: Optional[int] = Form(default=None),
    warmup_ms: Optional[int] = Form(default=None),
    firmware_version: Optional[str] = Form(default=None),
) -> dict[str, Any]:
    raw = await image.read()
    try:
        return save_received_frame(
            raw=raw,
            device_id=device_id,
            timestamp=timestamp,
            epoch=epoch,
            boot_count=boot_count,
            rssi=rssi,
            warmup_ms=warmup_ms,
            firmware_version=firmware_version,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/devices")
def list_devices() -> list[dict[str, Any]]:
    devices_root = settings.data_dir / "devices"
    if not devices_root.exists():
        return []

    out = []
    for dev_dir in sorted(devices_root.iterdir()):
        if not dev_dir.is_dir():
            continue
        frames_dir = dev_dir / "frames"
        videos_dir = dev_dir / "videos"
        frames = sorted([p for p in frames_dir.iterdir() if p.is_file()]) if frames_dir.exists() else []
        videos = sorted([p for p in videos_dir.iterdir() if p.is_file()]) if videos_dir.exists() else []
        latest = frames[-1].name if frames else None
        out.append({
            "device_id": dev_dir.name,
            "frame_count": len(frames),
            "video_count": len(videos),
            "latest_frame": latest,
            "latest_frame_url": f"/api/devices/{dev_dir.name}/frames/{latest}" if latest else None,
        })
    return out


@app.get("/api/devices/{device_id}/frames")
def list_frames(
    device_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=200),
) -> dict[str, Any]:
    dev_dir = get_device_dir(device_id)
    meta_map: dict[str, dict[str, Any]] = {}
    meta_file = dev_dir / "metadata.jsonl"
    if meta_file.exists():
        for line in meta_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if "filename" in rec:
                    meta_map[rec["filename"]] = rec
            except json.JSONDecodeError:
                continue

    all_frames = sorted(
        [p for p in (dev_dir / "frames").iterdir() if p.is_file()],
        reverse=True,
    )
    total = len(all_frames)
    total_pages = max(1, (total + page_size - 1) // page_size)
    current_page = min(page, total_pages)
    start = (current_page - 1) * page_size
    page_frames = all_frames[start : start + page_size]

    safe_dev = sanitize_identifier(device_id)
    items = []
    for p in page_frames:
        rec = meta_map.get(p.name, {})
        ts_raw = rec.get("timestamp", "")
        recv_raw = rec.get("received_at", "")
        items.append({
            "filename": p.name,
            "timestamp": ts_raw,
            "local_timestamp": format_local_timestamp(ts_raw, recv_raw),
            "received_at": recv_raw,
            "size_bytes": p.stat().st_size,
            "resolution": rec.get("resolution", ""),
            "rssi": rec.get("rssi"),
            "boot_count": rec.get("boot_count"),
            "url": f"/api/devices/{safe_dev}/frames/{p.name}",
        })
    return {
        "items": items,
        "total": total,
        "page": current_page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


@app.get("/api/devices/{device_id}/frames/{filename}")
def get_frame(device_id: str, filename: str) -> FileResponse:
    dev_dir = get_device_dir(device_id)
    safe_file = sanitize_filename(filename)
    path = dev_dir / "frames" / safe_file
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Frame not found")
    return FileResponse(path, media_type="image/jpeg")


@app.delete("/api/devices/{device_id}/frames/{filename}")
def delete_frame(device_id: str, filename: str) -> dict[str, Any]:
    dev_dir = get_device_dir(device_id)
    safe_file = sanitize_filename(filename)
    path = dev_dir / "frames" / safe_file
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Frame not found")
    path.unlink()
    remove_metadata_entries(dev_dir, {safe_file})
    remaining = len([p for p in (dev_dir / "frames").iterdir() if p.is_file()])
    return {"ok": True, "deleted": safe_file, "remaining_frames": remaining}


@app.post("/api/devices/{device_id}/frames/delete")
def delete_frames_bulk(device_id: str, req: DeleteFramesRequest) -> dict[str, Any]:
    dev_dir = get_device_dir(device_id)
    frames_dir = dev_dir / "frames"
    deleted_names: set[str] = set()

    if req.delete_all:
        for p in frames_dir.iterdir():
            if p.is_file():
                p.unlink()
                deleted_names.add(p.name)
    else:
        for name in req.filenames:
            safe_file = sanitize_filename(name)
            path = frames_dir / safe_file
            if path.is_file():
                path.unlink()
                deleted_names.add(safe_file)

    remove_metadata_entries(dev_dir, deleted_names)
    remaining = len([p for p in frames_dir.iterdir() if p.is_file()])
    return {
        "ok": True,
        "deleted_count": len(deleted_names),
        "deleted": sorted(deleted_names),
        "remaining_frames": remaining,
    }


@app.post("/api/devices/{device_id}/timelapse")
def create_timelapse(device_id: str, req: TimelapseRequest) -> dict[str, Any]:
    return build_timelapse_video(
        device_id=device_id,
        fps=req.fps,
        overlay_timestamp=req.overlay_timestamp,
        limit=req.limit,
        tz_offset_minutes=req.tz_offset_minutes,
    )


@app.get("/api/devices/{device_id}/videos")
def list_videos(device_id: str) -> list[dict[str, Any]]:
    dev_dir = get_device_dir(device_id)
    safe_dev = sanitize_identifier(device_id)
    videos = sorted([p for p in (dev_dir / "videos").iterdir() if p.is_file()], reverse=True)
    return [
        {
            "filename": p.name,
            "size_bytes": p.stat().st_size,
            "url": f"/api/devices/{safe_dev}/videos/{p.name}?v={int(p.stat().st_mtime)}",
        }
        for p in videos
    ]


@app.get("/api/devices/{device_id}/videos/{filename}")
def get_video(device_id: str, filename: str) -> FileResponse:
    dev_dir = get_device_dir(device_id)
    safe_file = sanitize_filename(filename)
    path = dev_dir / "videos" / safe_file
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Video not found")
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=safe_file,
        content_disposition_type="inline",
        headers={"Cache-Control": "no-cache"},
    )


@app.delete("/api/devices/{device_id}/videos/{filename}")
def delete_video(device_id: str, filename: str) -> dict[str, Any]:
    dev_dir = get_device_dir(device_id)
    safe_file = sanitize_filename(filename)
    path = dev_dir / "videos" / safe_file
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Video not found")
    path.unlink()
    remaining = len([p for p in (dev_dir / "videos").iterdir() if p.is_file()])
    return {"ok": True, "deleted": safe_file, "remaining_videos": remaining}


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ESP-EYE Timelapse Server</title>
<style>
:root{--bg:#0f172a;--card:#1e293b;--border:#334155;--text:#f1f5f9;--muted:#94a3b8;--pri:#3b82f6;--ok:#10b981;}
*{box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;}
body{margin:0;padding:20px;background:var(--bg);color:var(--text);}
.wrap{max-width:1100px;margin:0 auto;}
h1{margin:0 0 6px;font-size:1.5rem;}
.sub{color:var(--muted);margin-bottom:18px;font-size:0.9rem;}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px;margin-bottom:16px;}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center;}
select,input,button{padding:8px 12px;border-radius:8px;border:1px solid var(--border);background:#0f172a;color:var(--text);}
button{background:var(--pri);border:0;font-weight:600;cursor:pointer;}
button.ok{background:var(--ok);}
button.danger{background:#dc2626;}
button.sec{background:#475569;}
button:disabled{opacity:.45;cursor:not-allowed;}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:10px;margin-top:12px;}
.thumb{background:#0b1120;border:1px solid var(--border);border-radius:8px;overflow:hidden;font-size:0.76rem;display:flex;flex-direction:column;}
.thumb img{width:100%;height:140px;object-fit:cover;display:block;}
.thumb-meta{padding:6px 8px;color:var(--muted);word-break:break-all;flex:1;}
.thumb-actions{display:flex;justify-content:space-between;align-items:center;padding:6px 8px;border-top:1px solid var(--border);background:#0f172a;}
.thumb-actions button{padding:4px 8px;font-size:0.75rem;}
.pager{display:flex;gap:8px;align-items:center;justify-content:center;flex-wrap:wrap;margin-top:14px;}
video{width:100%;max-height:420px;border-radius:10px;background:#000;margin-top:10px;}
</style>
</head>
<body>
<div class="wrap">
  <h1>ESP-EYE Timelapse Dashboard</h1>
  <div class="sub" id="srvInfo">Đang tải trạng thái server...</div>

  <div class="card">
    <div class="row">
      <label>Thiết bị: <select id="devSelect" onchange="onDeviceChange()"></select></label>
      <label>FPS: <input type="number" id="fps" value="24" min="1" max="120" style="width:80px"></label>
      <label><input type="checkbox" id="overlayTs"> Hiện timestamp lên video</label>
      <button class="ok" onclick="generateVideo()">Tạo Video Timelapse (.mp4)</button>
      <button onclick="loadDevices()">Làm mới</button>
    </div>
    <div id="vidMsg" style="margin-top:10px;color:#93c5fd;font-size:0.9rem;"></div>
  </div>

  <div class="card">
    <h2 style="margin-top:0;font-size:1.1rem;">Video Timelapse</h2>
    <div id="videoList"></div>
    <video id="player" controls playsinline style="display:none"></video>
  </div>

  <div class="card">
    <div class="row" style="justify-content:space-between;">
      <h2 style="margin:0;font-size:1.1rem;">Ảnh đã chụp (<span id="frameTotal">0</span>)</h2>
      <div class="row">
        <label style="font-size:0.85rem;"><input type="checkbox" id="selectAllPage" onchange="toggleSelectAllPage(this.checked)"> Chọn tất cả trang này</label>
        <label style="font-size:0.85rem;">Hiển thị:
          <select id="pageSizeSelect" onchange="onPageSizeChange()">
            <option value="10" selected>10 / trang</option>
            <option value="20">20 / trang</option>
            <option value="50">50 / trang</option>
            <option value="100">100 / trang</option>
          </select>
        </label>
        <button class="danger" id="btnDelSelected" onclick="deleteSelectedFrames()" disabled>Xóa đã chọn (0)</button>
        <button class="danger" id="btnDelAll" onclick="deleteAllFrames()" disabled>Xóa tất cả ảnh</button>
      </div>
    </div>
    <div id="frameGrid" class="grid"></div>
    <div id="pager" class="pager"></div>
  </div>
</div>
<script>
const $ = id => document.getElementById(id);
let currentPage = 1;
let totalPages = 1;
let pageSize = 10;

function getTimezoneLabel() {
  const offMin = -new Date().getTimezoneOffset();
  const sign = offMin >= 0 ? '+' : '-';
  const abs = Math.abs(offMin);
  const hh = String(Math.floor(abs / 60)).padStart(2, '0');
  const mm = String(abs % 60).padStart(2, '0');
  return `UTC${sign}${hh}:${mm}`;
}

function formatLocalTime(ts, receivedAt, fallback) {
  for (const raw of [ts, receivedAt]) {
    if (!raw) continue;
    const d = new Date(raw);
    if (!Number.isNaN(d.getTime())) {
      const p = n => String(n).padStart(2, '0');
      return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    }
  }
  return ts || fallback || '';
}

async function init() {
  const info = await (await fetch('/api/server/info')).json();
  const mqttText = info.mqtt_enabled
    ? `MQTT: ${info.mqtt_connected ? 'Đã kết nối' : 'Đang chờ'} ${info.mqtt_broker}:${info.mqtt_port} (${info.mqtt_topic})`
    : 'MQTT: Tắt';
  $('srvInfo').textContent = `${mqttText} | Token: ${info.auth_token_enabled ? 'Bật' : 'Tắt'} | Múi giờ: ${getTimezoneLabel()}`;
  await loadDevices();
}

async function loadDevices() {
  const devs = await (await fetch('/api/devices')).json();
  const sel = $('devSelect');
  const prev = sel.value;
  sel.innerHTML = '';
  if (!devs.length) {
    sel.innerHTML = '<option value="">(Chưa có thiết bị nào gửi ảnh)</option>';
    $('frameGrid').innerHTML = '';
    $('pager').innerHTML = '';
    $('frameTotal').textContent = '0';
    $('videoList').innerHTML = '';
    updateSelectionUi();
    return;
  }
  devs.forEach(d => {
    const opt = document.createElement('option');
    opt.value = d.device_id;
    opt.textContent = `${d.device_id} (${d.frame_count} ảnh, ${d.video_count} video)`;
    sel.appendChild(opt);
  });
  if (prev && devs.some(d => d.device_id === prev)) sel.value = prev;
  await loadDeviceData();
}

function onDeviceChange() {
  currentPage = 1;
  loadDeviceData();
}

function onPageSizeChange() {
  pageSize = parseInt($('pageSizeSelect').value || '10', 10);
  currentPage = 1;
  loadDeviceData();
}

function goToPage(p) {
  currentPage = Math.max(1, Math.min(totalPages, p));
  loadDeviceData();
}

function updateSelectionUi() {
  const checks = Array.from(document.querySelectorAll('.frame-chk'));
  const selected = checks.filter(c => c.checked);
  $('btnDelSelected').textContent = `Xóa đã chọn (${selected.length})`;
  $('btnDelSelected').disabled = selected.length === 0;
  $('selectAllPage').checked = checks.length > 0 && selected.length === checks.length;
}

function toggleSelectAllPage(checked) {
  document.querySelectorAll('.frame-chk').forEach(c => { c.checked = checked; });
  updateSelectionUi();
}

async function deleteOneFrame(filename) {
  const dev = $('devSelect').value;
  if (!dev || !confirm(`Xóa ảnh "${filename}"?`)) return;
  const r = await fetch(`/api/devices/${encodeURIComponent(dev)}/frames/${encodeURIComponent(filename)}`, { method: 'DELETE' });
  if (r.ok) {
    await loadDevices();
  } else {
    alert('Lỗi xóa ảnh');
  }
}

async function deleteSelectedFrames() {
  const dev = $('devSelect').value;
  const filenames = Array.from(document.querySelectorAll('.frame-chk:checked')).map(c => c.value);
  if (!dev || !filenames.length) return;
  if (!confirm(`Xóa ${filenames.length} ảnh đã chọn?`)) return;
  const r = await fetch(`/api/devices/${encodeURIComponent(dev)}/frames/delete`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ filenames })
  });
  if (r.ok) {
    await loadDevices();
  } else {
    alert('Lỗi xóa các ảnh đã chọn');
  }
}

async function deleteAllFrames() {
  const dev = $('devSelect').value;
  if (!dev || !confirm(`CẢNH BÁO: Xóa toàn bộ ảnh của thiết bị "${dev}"?`)) return;
  const r = await fetch(`/api/devices/${encodeURIComponent(dev)}/frames/delete`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ delete_all: true })
  });
  if (r.ok) {
    currentPage = 1;
    await loadDevices();
  } else {
    alert('Lỗi xóa toàn bộ ảnh');
  }
}

async function loadDeviceData() {
  const dev = $('devSelect').value;
  if (!dev) return;
  const [pageData, videos] = await Promise.all([
    fetch(`/api/devices/${encodeURIComponent(dev)}/frames?page=${currentPage}&page_size=${pageSize}`).then(r => r.json()),
    fetch(`/api/devices/${encodeURIComponent(dev)}/videos`).then(r => r.json()),
  ]);

  const frames = pageData.items || [];
  currentPage = pageData.page || 1;
  totalPages = pageData.total_pages || 1;
  const total = pageData.total || 0;
  $('frameTotal').textContent = String(total);
  $('btnDelAll').disabled = total === 0;
  $('selectAllPage').checked = false;

  $('frameGrid').innerHTML = frames.length ? frames.map(f => `
    <div class="thumb">
      <a href="${f.url}" target="_blank"><img src="${f.url}" loading="lazy"></a>
      <div class="thumb-meta"><strong title="UTC: ${f.timestamp || f.received_at || ''}">${formatLocalTime(f.timestamp, f.received_at, f.filename)}</strong><br>${f.resolution || ''} · ${Math.round(f.size_bytes/1024)} KB</div>
      <div class="thumb-actions">
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" class="frame-chk" value="${f.filename}" onchange="updateSelectionUi()"> Chọn</label>
        <button class="danger" onclick="deleteOneFrame('${f.filename}')">Xóa</button>
      </div>
    </div>
  `).join('') : '<span style="color:#94a3b8">Chưa có ảnh nào.</span>';

  updateSelectionUi();

  $('pager').innerHTML = total > 0 ? `
    <button class="sec" onclick="goToPage(1)" ${currentPage <= 1 ? 'disabled' : ''}>« Đầu</button>
    <button class="sec" onclick="goToPage(${currentPage - 1})" ${currentPage <= 1 ? 'disabled' : ''}>‹ Trước</button>
    <span style="color:#cbd5e1;font-size:0.9rem;">Trang ${currentPage} / ${totalPages} (${total} ảnh)</span>
    <button class="sec" onclick="goToPage(${currentPage + 1})" ${currentPage >= totalPages ? 'disabled' : ''}>Sau ›</button>
    <button class="sec" onclick="goToPage(${totalPages})" ${currentPage >= totalPages ? 'disabled' : ''}>Cuối »</button>
  ` : '';

  $('videoList').innerHTML = videos.length ? videos.map(v => `
    <div class="row" style="margin-bottom:6px;">
      <button onclick="playVideo('${v.url}')">Phát</button>
      <button class="danger" onclick="deleteVideo('${v.filename}', '${v.url}')">Xóa</button>
      <a href="${v.url}" download style="color:#60a5fa">${v.filename} (${Math.round(v.size_bytes/1024)} KB)</a>
    </div>
  `).join('') : '<span style="color:#94a3b8">Chưa có video nào.</span>';
}

async function deleteVideo(filename, url) {
  const dev = $('devSelect').value;
  if (!dev || !confirm(`Xóa video "${filename}"?`)) return;
  const r = await fetch(`/api/devices/${encodeURIComponent(dev)}/videos/${encodeURIComponent(filename)}`, { method: 'DELETE' });
  if (r.ok) {
    const p = $('player');
    if (p.src && p.src.includes(filename)) {
      p.pause();
      p.removeAttribute('src');
      p.style.display = 'none';
    }
    await loadDevices();
  } else {
    alert('Lỗi xóa video');
  }
}

function playVideo(url) {
  const p = $('player');
  p.src = url;
  p.style.display = 'block';
  p.play();
}

async function generateVideo() {
  const dev = $('devSelect').value;
  if (!dev) return;
  $('vidMsg').textContent = 'Đang ghép ảnh thành video MP4...';
  const r = await fetch(`/api/devices/${encodeURIComponent(dev)}/timelapse`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      fps: parseInt($('fps').value || '24', 10),
      overlay_timestamp: $('overlayTs').checked,
      tz_offset_minutes: new Date().getTimezoneOffset()
    })
  });
  const d = await r.json();
  if (r.ok && d.ok) {
    $('vidMsg').textContent = `Đã tạo ${d.filename} (${d.frames} frames @ ${d.fps} fps, ${d.resolution}).`;
    await loadDevices();
    playVideo(d.url);
  } else {
    $('vidMsg').textContent = 'Lỗi tạo video: ' + (d.detail || r.status);
  }
}

init();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return DASHBOARD_HTML
