from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np
import paho.mqtt.client as mqtt
from fastapi import Cookie, Depends, FastAPI, File, Form, Header, HTTPException, Query, Response, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

logger = logging.getLogger("timelapse.server")

DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "data"
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SESSION_COOKIE_NAME = "timelapse_session"
SESSION_TTL_DAYS = 30
_store_lock = threading.RLock()


def sanitize_identifier(value: str, fallback: str = "unknown") -> str:
    cleaned = SAFE_NAME_RE.sub("_", value.strip()).strip("._-")
    return cleaned[:64] if cleaned else fallback


def sanitize_filename(name: str) -> str:
    base = Path(name).name
    cleaned = SAFE_NAME_RE.sub("_", base).strip("._")
    if not cleaned:
        raise HTTPException(status_code=400, detail="Invalid filename")
    return cleaned


def validate_username(username: str) -> str:
    cleaned = (username or "").strip()
    if not USERNAME_RE.match(cleaned) or cleaned in {".", ".."}:
        raise HTTPException(
            status_code=400,
            detail="Invalid username (1-64 chars: letters, digits, '.', '_', '-')",
        )
    return cleaned


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
    return f"pbkdf2_sha256${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = stored_hash.split("$", 2)
        if scheme != "pbkdf2_sha256":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_iso_to_utc(
    ts_str: str,
    tz_offset_minutes: Optional[int] = None,
) -> Optional[datetime]:
    text = (ts_str or "").strip()
    if not text:
        return None
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        if tz_offset_minutes is not None:
            dt = dt.replace(tzinfo=timezone(timedelta(minutes=-tz_offset_minutes)))
        else:
            dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_frame_utc_datetime(path: Path, meta_map: dict[str, dict[str, Any]]) -> datetime:
    rec = meta_map.get(path.name, {})
    for candidate in (rec.get("timestamp", ""), rec.get("received_at", "")):
        dt = parse_iso_to_utc(str(candidate))
        if dt is not None:
            return dt
    # Fallback to sortable filename prefix YYYYMMDD_HHMMSS_...
    stem = path.stem
    if len(stem) >= 15 and stem[8] == "_":
        try:
            return datetime.strptime(stem[:15], "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)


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
        self.admin_user = os.getenv("TIMELAPSE_ADMIN_USER", "admin").strip() or "admin"
        self.admin_pass = os.getenv("TIMELAPSE_ADMIN_PASS", "admin") or "admin"
        self.allow_anonymous_upload = os.getenv("TIMELAPSE_ALLOW_ANONYMOUS_UPLOAD", "false").lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self.auth_token = os.getenv("TIMELAPSE_AUTH_TOKEN", "")
        self.auth_user = os.getenv("TIMELAPSE_AUTH_USER", "")
        self.auth_pass = os.getenv("TIMELAPSE_AUTH_PASS", "")
        self.auto_video_every = int(os.getenv("TIMELAPSE_AUTO_VIDEO_EVERY", "0") or "0")
        self.auto_video_fps = int(os.getenv("TIMELAPSE_AUTO_VIDEO_FPS", "24") or "24")
        self.mqtt_enabled = os.getenv("TIMELAPSE_MQTT_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
        self.mqtt_broker = os.getenv("TIMELAPSE_MQTT_BROKER", "localhost")
        self.mqtt_port = int(os.getenv("TIMELAPSE_MQTT_PORT", "1883") or "1883")
        self.mqtt_topic = os.getenv("TIMELAPSE_MQTT_TOPIC", "+/+/image")
        self.mqtt_user = os.getenv("TIMELAPSE_MQTT_USER", "")
        self.mqtt_pass = os.getenv("TIMELAPSE_MQTT_PASS", "")


settings = ServerSettings()
mqtt_state: dict[str, Any] = {"connected": False, "last_error": None}
_mqtt_client: Optional[mqtt.Client] = None


def _read_json_store(filename: str, default: dict[str, Any]) -> dict[str, Any]:
    path = settings.data_dir / filename
    if not path.exists():
        return json.loads(json.dumps(default))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed reading store %s: %s", filename, exc)
    return json.loads(json.dumps(default))


def _write_json_store(filename: str, data: dict[str, Any]) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    path = settings.data_dir / filename
    tmp = settings.data_dir / f".{filename}.{secrets.token_hex(4)}.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _migrate_legacy_devices_if_needed(admin_username: str) -> None:
    legacy_root = settings.data_dir / "devices"
    if not legacy_root.is_dir():
        return
    target_root = settings.data_dir / "users" / admin_username / "devices"
    target_root.mkdir(parents=True, exist_ok=True)
    for item in list(legacy_root.iterdir()):
        if not item.is_dir():
            continue
        dest = target_root / item.name
        if not dest.exists():
            shutil.move(str(item), str(dest))
    try:
        if not any(legacy_root.iterdir()):
            legacy_root.rmdir()
    except OSError:
        pass


def _sync_device_registry_locked(users: dict[str, Any]) -> dict[str, Any]:
    dev_store = _read_json_store("devices.json", {"devices": {}})
    devices = dev_store.setdefault("devices", {})
    changed = False

    # Drop orphaned registrations whose owner no longer exists
    for dev_id in [k for k, v in devices.items() if not isinstance(v, dict) or v.get("owner") not in users]:
        devices.pop(dev_id, None)
        changed = True

    # Ensure every existing device directory on disk is registered with a unique owner
    for uname in sorted(users.keys()):
        dev_root = settings.data_dir / "users" / uname / "devices"
        if not dev_root.is_dir():
            continue
        for dev_dir in sorted(dev_root.iterdir()):
            if not dev_dir.is_dir():
                continue
            safe_dev = sanitize_identifier(dev_dir.name)
            if safe_dev not in devices:
                devices[safe_dev] = {
                    "device_id": safe_dev,
                    "owner": uname,
                    "created_at": utc_now_iso(),
                }
                changed = True

    if changed:
        _write_json_store("devices.json", dev_store)
    return dev_store


def ensure_users_initialized() -> dict[str, Any]:
    with _store_lock:
        store = _read_json_store("users.json", {"users": {}})
        users = store.setdefault("users", {})
        has_admin = any(u.get("role") == "admin" for u in users.values() if isinstance(u, dict))
        if not has_admin:
            admin_name = validate_username(settings.admin_user)
            users[admin_name] = {
                "username": admin_name,
                "password_hash": hash_password(settings.admin_pass),
                "role": "admin",
                "created_at": utc_now_iso(),
            }
            _write_json_store("users.json", store)
        admin_username = next(
            (u["username"] for u in users.values() if isinstance(u, dict) and u.get("role") == "admin"),
            settings.admin_user,
        )
        _migrate_legacy_devices_if_needed(admin_username)
        _sync_device_registry_locked(users)
        return store


def get_device_owner(device_id: str) -> Optional[str]:
    safe_dev = sanitize_identifier(device_id)
    with _store_lock:
        ensure_users_initialized()
        dev_store = _read_json_store("devices.json", {"devices": {}})
        rec = dev_store.get("devices", {}).get(safe_dev)
        if isinstance(rec, dict) and rec.get("owner"):
            return str(rec["owner"])
        return None


def claim_device_owner(device_id: str, owner: str) -> str:
    safe_dev = sanitize_identifier(device_id)
    safe_owner = validate_username(owner)
    with _store_lock:
        ensure_users_initialized()
        dev_store = _read_json_store("devices.json", {"devices": {}})
        devices = dev_store.setdefault("devices", {})
        existing = devices.get(safe_dev)
        if isinstance(existing, dict) and existing.get("owner") and existing.get("owner") != safe_owner:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Device ID '{safe_dev}' already belongs to another user",
            )
        if not isinstance(existing, dict):
            devices[safe_dev] = {
                "device_id": safe_dev,
                "owner": safe_owner,
                "created_at": utc_now_iso(),
            }
            _write_json_store("devices.json", dev_store)
        return safe_owner


def release_device(device_id: str) -> None:
    safe_dev = sanitize_identifier(device_id)
    with _store_lock:
        dev_store = _read_json_store("devices.json", {"devices": {}})
        if safe_dev in dev_store.get("devices", {}):
            dev_store["devices"].pop(safe_dev, None)
            _write_json_store("devices.json", dev_store)


def release_user_devices(username: str) -> None:
    with _store_lock:
        dev_store = _read_json_store("devices.json", {"devices": {}})
        devices = dev_store.get("devices", {})
        filtered = {
            k: v
            for k, v in devices.items()
            if isinstance(v, dict) and v.get("owner") != username
        }
        if len(filtered) != len(devices):
            dev_store["devices"] = filtered
            _write_json_store("devices.json", dev_store)


def get_primary_admin_username() -> str:
    store = ensure_users_initialized()
    for rec in store.get("users", {}).values():
        if isinstance(rec, dict) and rec.get("role") == "admin":
            return rec["username"]
    return settings.admin_user


def get_user_record(username: str) -> Optional[dict[str, Any]]:
    store = ensure_users_initialized()
    rec = store.get("users", {}).get(username)
    return rec if isinstance(rec, dict) else None


def authenticate_user_credentials(username: str, password: str) -> Optional[dict[str, Any]]:
    cleaned = (username or "").strip()
    if not cleaned or not password:
        return None
    rec = get_user_record(cleaned)
    if not rec:
        return None
    if not verify_password(password, rec.get("password_hash", "")):
        return None
    return rec


def issue_permanent_device_token(username: str, device_id: str) -> str:
    safe_dev = sanitize_identifier(device_id)
    with _store_lock:
        store = _read_json_store("device_tokens.json", {"tokens": {}})
        tokens = store.setdefault("tokens", {})
        # Replace any previous token for the same (username, device_id)
        to_remove = [
            th
            for th, rec in tokens.items()
            if isinstance(rec, dict) and rec.get("username") == username and rec.get("device_id") == safe_dev
        ]
        for th in to_remove:
            tokens.pop(th, None)

        raw_token = f"dtok_{secrets.token_urlsafe(32)}"
        token_digest = hash_token(raw_token)
        tokens[token_digest] = {
            "token_id": secrets.token_hex(6),
            "username": username,
            "device_id": safe_dev,
            "created_at": utc_now_iso(),
            "last_used_at": None,
        }
        _write_json_store("device_tokens.json", store)
        return raw_token


def resolve_device_token(raw_token: str) -> Optional[dict[str, Any]]:
    if not raw_token:
        return None
    token_digest = hash_token(raw_token.strip())
    with _store_lock:
        store = _read_json_store("device_tokens.json", {"tokens": {}})
        tokens = store.get("tokens", {})
        rec = tokens.get(token_digest)
        if not isinstance(rec, dict):
            return None
        # Ensure user still exists
        if not get_user_record(rec.get("username", "")):
            return None
        rec["last_used_at"] = utc_now_iso()
        _write_json_store("device_tokens.json", store)
        return dict(rec)


def create_web_session(username: str) -> str:
    raw_token = f"stok_{secrets.token_urlsafe(32)}"
    token_digest = hash_token(raw_token)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=SESSION_TTL_DAYS)
    with _store_lock:
        store = _read_json_store("sessions.json", {"sessions": {}})
        sessions = store.setdefault("sessions", {})
        # Prune expired sessions opportunistically
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        expired = [k for k, v in sessions.items() if isinstance(v, dict) and v.get("expires_at", "") < now_iso]
        for k in expired:
            sessions.pop(k, None)
        sessions[token_digest] = {
            "username": username,
            "created_at": now_iso,
            "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        _write_json_store("sessions.json", store)
    return raw_token


def delete_web_session(raw_token: Optional[str]) -> None:
    if not raw_token:
        return
    token_digest = hash_token(raw_token.strip())
    with _store_lock:
        store = _read_json_store("sessions.json", {"sessions": {}})
        if token_digest in store.get("sessions", {}):
            store["sessions"].pop(token_digest, None)
            _write_json_store("sessions.json", store)


def resolve_web_session(raw_token: Optional[str]) -> Optional[dict[str, Any]]:
    if not raw_token:
        return None
    token_digest = hash_token(raw_token.strip())
    with _store_lock:
        store = _read_json_store("sessions.json", {"sessions": {}})
        sess = store.get("sessions", {}).get(token_digest)
        if not isinstance(sess, dict):
            return None
        if sess.get("expires_at", "") < utc_now_iso():
            store["sessions"].pop(token_digest, None)
            _write_json_store("sessions.json", store)
            return None
        user_rec = get_user_record(sess.get("username", ""))
        if not user_rec:
            return None
        return {"username": user_rec["username"], "role": user_rec.get("role", "user")}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_users_initialized()
    start_mqtt_subscriber()
    try:
        yield
    finally:
        stop_mqtt_subscriber()


app = FastAPI(title="ESP-EYE Timelapse Server", version="1.2.0", lifespan=lifespan)


def get_user_devices_root(owner: str) -> Path:
    safe_owner = validate_username(owner)
    return settings.data_dir / "users" / safe_owner / "devices"


def get_device_dir(device_id: str, owner: str) -> Path:
    safe_id = sanitize_identifier(device_id)
    dev_dir = get_user_devices_root(owner) / safe_id
    (dev_dir / "frames").mkdir(parents=True, exist_ok=True)
    (dev_dir / "videos").mkdir(parents=True, exist_ok=True)
    return dev_dir


def extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    scheme, _, credentials = authorization.partition(" ")
    if scheme.lower() == "bearer" and credentials.strip():
        return credentials.strip()
    return None


def get_current_user(
    authorization: Optional[str] = Header(default=None),
    timelapse_session: Optional[str] = Cookie(default=None),
) -> dict[str, Any]:
    ensure_users_initialized()
    bearer = extract_bearer_token(authorization)
    for candidate in (bearer, timelapse_session):
        user = resolve_web_session(candidate)
        if user:
            return user
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_admin(current_user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin privileges required")
    return current_user


def resolve_device_owner(current_user: dict[str, Any], owner: Optional[str]) -> str:
    if owner is None or not owner.strip():
        return current_user["username"]
    target_owner = validate_username(owner)
    if target_owner != current_user["username"] and current_user.get("role") != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied for this owner")
    if not get_user_record(target_owner):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner user not found")
    return target_owner


def require_device_media_owner(
    device_id: str,
    current_user: dict[str, Any],
    owner: Optional[str] = None,
) -> str:
    """Strictly allow only the owning user (not even admin) to access a device's images/videos."""
    if owner is not None and owner.strip():
        requested_owner = validate_username(owner)
        if requested_owner != current_user["username"]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the device owner can access images and videos",
            )
    registered_owner = get_device_owner(device_id)
    if registered_owner and registered_owner != current_user["username"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the device owner can access images and videos",
        )
    return current_user["username"]


def verify_upload_auth(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    ensure_users_initialized()
    default_owner = get_primary_admin_username()

    if authorization:
        scheme, _, credentials = authorization.partition(" ")
        scheme_lower = scheme.lower()

        if scheme_lower == "bearer":
            tok = credentials.strip()
            dev_tok = resolve_device_token(tok)
            if dev_tok:
                return {"owner": dev_tok["username"], "device_id": dev_tok["device_id"], "via": "device_token"}
            if settings.auth_token and hmac.compare_digest(tok, settings.auth_token):
                return {"owner": default_owner, "device_id": None, "via": "legacy_token"}

        if scheme_lower == "basic" and settings.auth_user and settings.auth_pass:
            try:
                decoded = base64.b64decode(credentials.strip()).decode("utf-8")
                user, _, pwd = decoded.partition(":")
                if (
                    hmac.compare_digest(user, settings.auth_user)
                    and hmac.compare_digest(pwd, settings.auth_pass)
                ):
                    return {"owner": default_owner, "device_id": None, "via": "legacy_basic"}
            except Exception:
                pass

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Bearer, Basic"},
        )

    if settings.allow_anonymous_upload and not settings.auth_token and not (settings.auth_user and settings.auth_pass):
        return {"owner": default_owner, "device_id": None, "via": "anonymous"}

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Device authentication required",
        headers={"WWW-Authenticate": "Bearer, Basic"},
    )


def normalize_rotation(rotate: int) -> int:
    if rotate not in {0, 90, 180, 270, -90}:
        raise HTTPException(status_code=400, detail="rotate must be 0, 90, -90, 180, or 270")
    return rotate % 360


def apply_rotation(img: np.ndarray, norm_rotate: int) -> np.ndarray:
    if norm_rotate == 90:
        return cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    if norm_rotate == 180:
        return cv2.rotate(img, cv2.ROTATE_180)
    if norm_rotate == 270:
        return cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return img


def build_timelapse_video(
    device_id: str,
    owner: str,
    fps: int = 24,
    overlay_timestamp: bool = False,
    limit: Optional[int] = None,
    tz_offset_minutes: Optional[int] = None,
    rotate: int = 0,
    reverse: bool = False,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> dict[str, Any]:
    norm_rotate = normalize_rotation(rotate)
    start_dt: Optional[datetime] = None
    end_dt: Optional[datetime] = None
    if start_time and start_time.strip():
        start_dt = parse_iso_to_utc(start_time, tz_offset_minutes=tz_offset_minutes)
        if start_dt is None:
            raise HTTPException(status_code=400, detail="Invalid start_time format")
    if end_time and end_time.strip():
        end_dt = parse_iso_to_utc(end_time, tz_offset_minutes=tz_offset_minutes)
        if end_dt is None:
            raise HTTPException(status_code=400, detail="Invalid end_time format")
    if start_dt is not None and end_dt is not None and start_dt > end_dt:
        raise HTTPException(status_code=400, detail="start_time must be earlier than or equal to end_time")

    dev_dir = get_device_dir(device_id, owner)
    frames_dir = dev_dir / "frames"
    videos_dir = dev_dir / "videos"

    frame_files = sorted(
        [p for p in frames_dir.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"}]
    )
    if not frame_files:
        raise HTTPException(status_code=400, detail="No frames available for this device")

    # Load metadata map before filtering so time-range filter and timestamp overlay share it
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

    if start_dt is not None or end_dt is not None:
        filtered: list[Path] = []
        for p in frame_files:
            frame_dt = get_frame_utc_datetime(p, meta_map)
            if start_dt is not None and frame_dt < start_dt:
                continue
            if end_dt is not None and frame_dt > end_dt:
                continue
            filtered.append(p)
        frame_files = filtered

    if limit and limit > 0:
        frame_files = frame_files[-limit:]

    if not frame_files:
        raise HTTPException(status_code=400, detail="No frames available in the selected time range")

    if reverse:
        frame_files = list(reversed(frame_files))

    first_img = None
    for p in frame_files:
        first_img = cv2.imread(str(p))
        if first_img is not None:
            break

    if first_img is None:
        raise HTTPException(status_code=400, detail="Unable to decode any frame images")

    first_img = apply_rotation(first_img, norm_rotate)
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
            img = apply_rotation(img, norm_rotate)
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
        "owner": owner,
        "device_id": sanitize_identifier(device_id),
        "filename": video_name,
        "frames": written_frames,
        "fps": fps,
        "rotate": norm_rotate,
        "reverse": reverse,
        "start_time": start_time,
        "end_time": end_time,
        "codec": chosen_codec,
        "resolution": f"{width}x{height}",
        "size_bytes": video_path.stat().st_size,
        "url": f"/api/devices/{sanitize_identifier(device_id)}/videos/{video_name}?owner={owner}&v={int(video_path.stat().st_mtime)}",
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
    rotate: int = Field(default=0)
    reverse: bool = False
    start_time: Optional[str] = None
    end_time: Optional[str] = None


class DeleteFramesRequest(BaseModel):
    filenames: list[str] = Field(default_factory=list)
    delete_all: bool = False
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    tz_offset_minutes: Optional[int] = Field(default=None, ge=-840, le=840)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class DeviceLoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)
    device_id: str = Field(..., min_length=1, max_length=64)


class CreateUserRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)
    role: str = Field(default="user")


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=1, max_length=256)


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
        "allow_anonymous_upload": settings.allow_anonymous_upload,
        "multi_user": True,
        "auto_video_every": settings.auto_video_every,
        "mqtt_enabled": settings.mqtt_enabled,
        "mqtt_broker": settings.mqtt_broker,
        "mqtt_port": settings.mqtt_port,
        "mqtt_topic": settings.mqtt_topic,
        "mqtt_connected": bool(mqtt_state["connected"]),
    }


@app.post("/api/auth/login")
def auth_login(req: LoginRequest, response: Response) -> dict[str, Any]:
    ensure_users_initialized()
    user_rec = authenticate_user_credentials(req.username, req.password)
    if not user_rec:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password")
    token = create_web_session(user_rec["username"])
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_DAYS * 86400,
        path="/",
    )
    return {
        "ok": True,
        "token": token,
        "user": {"username": user_rec["username"], "role": user_rec.get("role", "user")},
    }


@app.post("/api/auth/logout")
def auth_logout(
    response: Response,
    authorization: Optional[str] = Header(default=None),
    timelapse_session: Optional[str] = Cookie(default=None),
) -> dict[str, Any]:
    delete_web_session(extract_bearer_token(authorization))
    delete_web_session(timelapse_session)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(current_user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return {"ok": True, "user": current_user}


@app.post("/api/auth/password")
def auth_change_password(
    req: ChangePasswordRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    with _store_lock:
        store = ensure_users_initialized()
        rec = store["users"].get(current_user["username"])
        if not rec or not verify_password(req.old_password, rec.get("password_hash", "")):
            raise HTTPException(status_code=400, detail="Current password is incorrect")
        rec["password_hash"] = hash_password(req.new_password)
        _write_json_store("users.json", store)
    return {"ok": True}


@app.get("/api/users")
def list_users(_admin: dict[str, Any] = Depends(require_admin)) -> list[dict[str, Any]]:
    with _store_lock:
        store = ensure_users_initialized()
        out: list[dict[str, Any]] = []
        for uname in sorted(store.get("users", {}).keys()):
            rec = store["users"][uname]
            out.append({
                "username": uname,
                "role": rec.get("role", "user"),
                "created_at": rec.get("created_at", ""),
            })
        return out


@app.post("/api/users", status_code=status.HTTP_201_CREATED)
def create_user(
    req: CreateUserRequest,
    _admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    uname = validate_username(req.username)
    role = (req.role or "user").strip().lower()
    if role not in {"user", "admin"}:
        raise HTTPException(status_code=400, detail="Role must be 'user' or 'admin'")
    if not req.password:
        raise HTTPException(status_code=400, detail="Password cannot be empty")

    with _store_lock:
        store = ensure_users_initialized()
        users = store.setdefault("users", {})
        if uname in users:
            raise HTTPException(status_code=409, detail="Username already exists")
        created_at = utc_now_iso()
        users[uname] = {
            "username": uname,
            "password_hash": hash_password(req.password),
            "role": role,
            "created_at": created_at,
        }
        _write_json_store("users.json", store)

    return {
        "ok": True,
        "user": {
            "username": uname,
            "role": role,
            "created_at": created_at,
        },
    }


@app.delete("/api/users/{username}")
def delete_user(
    username: str,
    admin_user: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    uname = validate_username(username)
    if uname == admin_user["username"]:
        raise HTTPException(status_code=400, detail="Cannot delete the currently logged-in admin")

    with _store_lock:
        store = ensure_users_initialized()
        users = store.get("users", {})
        target = users.get(uname)
        if not target:
            raise HTTPException(status_code=404, detail="User not found")
        if target.get("role") == "admin":
            admin_count = sum(1 for u in users.values() if isinstance(u, dict) and u.get("role") == "admin")
            if admin_count <= 1:
                raise HTTPException(status_code=400, detail="Cannot delete the last admin account")

        users.pop(uname, None)
        _write_json_store("users.json", store)
        release_user_devices(uname)

        # Revoke all device tokens and web sessions for deleted user
        tok_store = _read_json_store("device_tokens.json", {"tokens": {}})
        tok_store["tokens"] = {
            k: v
            for k, v in tok_store.get("tokens", {}).items()
            if isinstance(v, dict) and v.get("username") != uname
        }
        _write_json_store("device_tokens.json", tok_store)

        sess_store = _read_json_store("sessions.json", {"sessions": {}})
        sess_store["sessions"] = {
            k: v
            for k, v in sess_store.get("sessions", {}).items()
            if isinstance(v, dict) and v.get("username") != uname
        }
        _write_json_store("sessions.json", sess_store)

    user_dir = settings.data_dir / "users" / uname
    if user_dir.exists():
        shutil.rmtree(user_dir, ignore_errors=True)

    return {"ok": True, "deleted": uname}


@app.post("/api/device/login")
def device_login(req: DeviceLoginRequest) -> dict[str, Any]:
    ensure_users_initialized()
    user_rec = authenticate_user_credentials(req.username, req.password)
    if not user_rec:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password")
    safe_dev = sanitize_identifier(req.device_id)
    # Enforce globally unique device_id across all users
    claim_device_owner(safe_dev, user_rec["username"])
    token = issue_permanent_device_token(user_rec["username"], safe_dev)
    # Ensure device directory exists under owner immediately upon device registration
    get_device_dir(safe_dev, user_rec["username"])
    return {
        "ok": True,
        "token": token,
        "permanent": True,
        "username": user_rec["username"],
        "device_id": safe_dev,
    }


@app.get("/api/device-tokens")
def list_device_tokens(current_user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
    with _store_lock:
        tok_store = _read_json_store("device_tokens.json", {"tokens": {}})
        out: list[dict[str, Any]] = []
        for rec in tok_store.get("tokens", {}).values():
            if not isinstance(rec, dict):
                continue
            if rec.get("username") != current_user["username"]:
                continue
            out.append({
                "token_id": rec.get("token_id", ""),
                "username": rec.get("username", ""),
                "device_id": rec.get("device_id", ""),
                "created_at": rec.get("created_at", ""),
                "last_used_at": rec.get("last_used_at"),
            })
        out.sort(key=lambda x: x["device_id"])
        return out


@app.delete("/api/device-tokens/{token_id}")
def revoke_device_token(
    token_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    with _store_lock:
        tok_store = _read_json_store("device_tokens.json", {"tokens": {}})
        tokens = tok_store.get("tokens", {})
        target_key = None
        target_rec = None
        for k, v in tokens.items():
            if isinstance(v, dict) and v.get("token_id") == token_id:
                target_key = k
                target_rec = v
                break
        if not target_key or not target_rec:
            raise HTTPException(status_code=404, detail="Device token not found")
        if target_rec.get("username") != current_user["username"]:
            raise HTTPException(status_code=403, detail="Access denied")
        tokens.pop(target_key, None)
        _write_json_store("device_tokens.json", tok_store)
    return {"ok": True, "revoked": token_id}


def save_received_frame(
    raw: bytes,
    device_id: str,
    owner: str,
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

    safe_owner = validate_username(owner)
    safe_dev = sanitize_identifier(device_id)
    dev_dir = get_device_dir(safe_dev, safe_owner)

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
        "owner": safe_owner,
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
        auto_video = build_timelapse_video(safe_dev, owner=safe_owner, fps=settings.auto_video_fps)

    return {
        "ok": True,
        "owner": safe_owner,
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
    ensure_users_initialized()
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

    supplied_token = str(header.get("token") or "").strip()
    dev_tok = resolve_device_token(supplied_token) if supplied_token else None

    if dev_tok:
        owner = dev_tok["username"]
        req_dev_raw = str(header.get("device_id") or "").strip()
        if req_dev_raw and sanitize_identifier(req_dev_raw) != dev_tok["device_id"]:
            logger.warning("Rejected MQTT frame on %s: device_id mismatch for token", topic)
            return None
        device_id = dev_tok["device_id"]
        reg_owner = get_device_owner(device_id)
        if reg_owner and reg_owner != owner:
            logger.warning("Rejected MQTT frame on %s: device belongs to another user", topic)
            return None
    elif settings.auth_token:
        if not supplied_token or not hmac.compare_digest(supplied_token, settings.auth_token):
            logger.warning("Rejected unauthorized MQTT frame on %s", topic)
            return None
        owner = get_primary_admin_username()
        device_id = sanitize_identifier(str(header.get("device_id") or topic_device))
        reg_owner = get_device_owner(device_id)
        if reg_owner and reg_owner != owner:
            logger.warning("Rejected MQTT frame on %s: device belongs to another user", topic)
            return None
        claim_device_owner(device_id, owner)
    elif settings.allow_anonymous_upload:
        owner = get_primary_admin_username()
        device_id = sanitize_identifier(str(header.get("device_id") or topic_device))
        reg_owner = get_device_owner(device_id)
        if reg_owner and reg_owner != owner:
            logger.warning("Rejected MQTT frame on %s: device belongs to another user", topic)
            return None
        claim_device_owner(device_id, owner)
    else:
        logger.warning("Rejected unauthenticated MQTT frame on %s (missing valid device token)", topic)
        return None

    try:
        res = save_received_frame(
            raw=raw_img,
            device_id=device_id,
            owner=owner,
            timestamp=str(header.get("timestamp") or ""),
            epoch=header.get("epoch"),
            boot_count=header.get("boot_count"),
            rssi=header.get("rssi"),
            warmup_ms=header.get("warmup_ms"),
            firmware_version=header.get("firmware_version"),
        )
        logger.info(
            "Saved MQTT frame owner=%s device=%s file=%s (%d total)",
            res["owner"],
            res["device_id"],
            res["filename"],
            res["frame_count"],
        )
        return res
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
            topics = [(t.strip(), 1) for t in settings.mqtt_topic.split(",") if t.strip()]
            if topics:
                cli.subscribe(topics)
            logger.info("MQTT connected to %s:%s, subscribed to %s", settings.mqtt_broker, settings.mqtt_port, settings.mqtt_topic)
        else:
            mqtt_state["connected"] = False
            mqtt_state["last_error"] = str(reason_code)

    def on_disconnect(_cli: mqtt.Client, _userdata: Any, _flags: Any, reason_code: Any, _props: Any) -> None:
        mqtt_state["connected"] = False
        if reason_code != 0:
            mqtt_state["last_error"] = str(reason_code)

    def on_message(_cli: mqtt.Client, _userdata: Any, msg: mqtt.MQTTMessage) -> None:
        try:
            process_mqtt_payload(msg.topic, msg.payload)
        except Exception:
            logger.exception("Unhandled error processing MQTT message on %s", msg.topic)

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


@app.post("/")
@app.post("/api/upload")
async def upload_frame(
    image: UploadFile = File(...),
    device_id: str = Form(...),
    timestamp: str = Form(""),
    epoch: Optional[int] = Form(default=None),
    boot_count: Optional[int] = Form(default=None),
    rssi: Optional[int] = Form(default=None),
    warmup_ms: Optional[int] = Form(default=None),
    firmware_version: Optional[str] = Form(default=None),
    auth_ctx: dict[str, Any] = Depends(verify_upload_auth),
) -> dict[str, Any]:
    raw = await image.read()
    effective_dev = sanitize_identifier(device_id.strip() or (auth_ctx.get("device_id") or "unknown"))
    if auth_ctx.get("via") == "device_token" and device_id.strip() and effective_dev != auth_ctx.get("device_id"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Device token does not match device_id")
    reg_owner = get_device_owner(effective_dev)
    if reg_owner and reg_owner != auth_ctx["owner"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Device ID belongs to another user")
    claim_device_owner(effective_dev, auth_ctx["owner"])
    try:
        return save_received_frame(
            raw=raw,
            device_id=effective_dev,
            owner=auth_ctx["owner"],
            timestamp=timestamp,
            epoch=epoch,
            boot_count=boot_count,
            rssi=rssi,
            warmup_ms=warmup_ms,
            firmware_version=firmware_version,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _collect_user_devices(uname: str, include_media_urls: bool = True) -> list[dict[str, Any]]:
    devices_root = get_user_devices_root(uname)
    if not devices_root.exists():
        return []
    out: list[dict[str, Any]] = []
    for dev_dir in sorted(devices_root.iterdir()):
        if not dev_dir.is_dir():
            continue
        frames_dir = dev_dir / "frames"
        videos_dir = dev_dir / "videos"
        frames = sorted([p for p in frames_dir.iterdir() if p.is_file()]) if frames_dir.exists() else []
        videos = sorted([p for p in videos_dir.iterdir() if p.is_file()]) if videos_dir.exists() else []
        latest = frames[-1].name if frames else None
        out.append({
            "owner": uname,
            "device_id": dev_dir.name,
            "frame_count": len(frames),
            "video_count": len(videos),
            "latest_frame": latest if include_media_urls else None,
            "latest_frame_url": (
                f"/api/devices/{dev_dir.name}/frames/{latest}?owner={uname}" if (latest and include_media_urls) else None
            ),
        })
    return out


@app.get("/api/devices")
def list_devices(
    owner: Optional[str] = Query(default=None),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    if owner is not None and owner.strip() and validate_username(owner) != current_user["username"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the device owner can access this user's devices",
        )
    return _collect_user_devices(current_user["username"], include_media_urls=True)


def _get_existing_device_dir(device_id: str, owner: str) -> Optional[Path]:
    safe_owner = validate_username(owner)
    safe_id = sanitize_identifier(device_id)
    dev_dir = get_user_devices_root(safe_owner) / safe_id
    return dev_dir if dev_dir.is_dir() else None


@app.get("/api/devices/{device_id}/frames")
def list_frames(
    device_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=200),
    owner: Optional[str] = Query(default=None),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    target_owner = require_device_media_owner(device_id, current_user, owner)
    dev_dir = _get_existing_device_dir(device_id, target_owner)
    if not dev_dir:
        return {"items": [], "total": 0, "page": 1, "page_size": page_size, "total_pages": 1}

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

    frames_dir = dev_dir / "frames"
    all_frames = (
        sorted([p for p in frames_dir.iterdir() if p.is_file()], reverse=True)
        if frames_dir.exists()
        else []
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
            "owner": target_owner,
            "timestamp": ts_raw,
            "local_timestamp": format_local_timestamp(ts_raw, recv_raw),
            "received_at": recv_raw,
            "size_bytes": p.stat().st_size,
            "resolution": rec.get("resolution", ""),
            "rssi": rec.get("rssi"),
            "boot_count": rec.get("boot_count"),
            "url": f"/api/devices/{safe_dev}/frames/{p.name}?owner={target_owner}",
        })
    return {
        "items": items,
        "total": total,
        "page": current_page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


@app.get("/api/devices/{device_id}/frames/{filename}")
def get_frame(
    device_id: str,
    filename: str,
    owner: Optional[str] = Query(default=None),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> FileResponse:
    target_owner = require_device_media_owner(device_id, current_user, owner)
    dev_dir = _get_existing_device_dir(device_id, target_owner)
    safe_file = sanitize_filename(filename)
    path = (dev_dir / "frames" / safe_file) if dev_dir else None
    if not path or not path.is_file():
        raise HTTPException(status_code=404, detail="Frame not found")
    return FileResponse(path, media_type="image/jpeg")


@app.delete("/api/devices/{device_id}/frames/{filename}")
def delete_frame(
    device_id: str,
    filename: str,
    owner: Optional[str] = Query(default=None),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    target_owner = require_device_media_owner(device_id, current_user, owner)
    dev_dir = _get_existing_device_dir(device_id, target_owner)
    safe_file = sanitize_filename(filename)
    path = (dev_dir / "frames" / safe_file) if dev_dir else None
    if not path or not path.is_file():
        raise HTTPException(status_code=404, detail="Frame not found")
    path.unlink()
    remove_metadata_entries(dev_dir, {safe_file})
    remaining = len([p for p in (dev_dir / "frames").iterdir() if p.is_file()])
    return {"ok": True, "deleted": safe_file, "remaining_frames": remaining}


@app.post("/api/devices/{device_id}/frames/delete")
def delete_frames_bulk(
    device_id: str,
    req: DeleteFramesRequest,
    owner: Optional[str] = Query(default=None),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    target_owner = require_device_media_owner(device_id, current_user, owner)
    dev_dir = _get_existing_device_dir(device_id, target_owner)
    if not dev_dir:
        return {"ok": True, "deleted_count": 0, "deleted": [], "remaining_frames": 0}
    frames_dir = dev_dir / "frames"
    deleted_names: set[str] = set()

    # Validate time-range parameters when provided
    start_dt: Optional[datetime] = None
    end_dt: Optional[datetime] = None
    if req.start_time and req.start_time.strip():
        start_dt = parse_iso_to_utc(req.start_time, tz_offset_minutes=req.tz_offset_minutes)
        if start_dt is None:
            raise HTTPException(status_code=400, detail="Invalid start_time format")
    if req.end_time and req.end_time.strip():
        end_dt = parse_iso_to_utc(req.end_time, tz_offset_minutes=req.tz_offset_minutes)
        if end_dt is None:
            raise HTTPException(status_code=400, detail="Invalid end_time format")
    if start_dt is not None and end_dt is not None and start_dt > end_dt:
        raise HTTPException(status_code=400, detail="start_time must be earlier than or equal to end_time")

    use_time_range = start_dt is not None or end_dt is not None

    if use_time_range:
        # Load metadata map once for time-based lookup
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
        if frames_dir.exists():
            for p in sorted(frames_dir.iterdir()):
                if not p.is_file():
                    continue
                frame_dt = get_frame_utc_datetime(p, meta_map)
                if start_dt is not None and frame_dt < start_dt:
                    continue
                if end_dt is not None and frame_dt > end_dt:
                    continue
                p.unlink()
                deleted_names.add(p.name)
    elif req.delete_all:
        if frames_dir.exists():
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
    remaining = len([p for p in frames_dir.iterdir() if p.is_file()]) if frames_dir.exists() else 0
    return {
        "ok": True,
        "deleted_count": len(deleted_names),
        "deleted": sorted(deleted_names),
        "remaining_frames": remaining,
    }


@app.post("/api/devices/{device_id}/timelapse")
def create_timelapse(
    device_id: str,
    req: TimelapseRequest,
    owner: Optional[str] = Query(default=None),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    target_owner = require_device_media_owner(device_id, current_user, owner)
    return build_timelapse_video(
        device_id=device_id,
        owner=target_owner,
        fps=req.fps,
        overlay_timestamp=req.overlay_timestamp,
        limit=req.limit,
        tz_offset_minutes=req.tz_offset_minutes,
        rotate=req.rotate,
        reverse=req.reverse,
        start_time=req.start_time,
        end_time=req.end_time,
    )


@app.get("/api/devices/{device_id}/videos")
def list_videos(
    device_id: str,
    owner: Optional[str] = Query(default=None),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    target_owner = require_device_media_owner(device_id, current_user, owner)
    dev_dir = _get_existing_device_dir(device_id, target_owner)
    if not dev_dir or not (dev_dir / "videos").exists():
        return []
    safe_dev = sanitize_identifier(device_id)
    videos = sorted([p for p in (dev_dir / "videos").iterdir() if p.is_file()], reverse=True)
    return [
        {
            "filename": p.name,
            "owner": target_owner,
            "size_bytes": p.stat().st_size,
            "url": f"/api/devices/{safe_dev}/videos/{p.name}?owner={target_owner}&v={int(p.stat().st_mtime)}",
        }
        for p in videos
    ]


@app.get("/api/devices/{device_id}/videos/{filename}")
def get_video(
    device_id: str,
    filename: str,
    owner: Optional[str] = Query(default=None),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> FileResponse:
    target_owner = require_device_media_owner(device_id, current_user, owner)
    dev_dir = _get_existing_device_dir(device_id, target_owner)
    safe_file = sanitize_filename(filename)
    path = (dev_dir / "videos" / safe_file) if dev_dir else None
    if not path or not path.is_file():
        raise HTTPException(status_code=404, detail="Video not found")
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=safe_file,
        content_disposition_type="inline",
        headers={"Cache-Control": "no-cache"},
    )


@app.delete("/api/devices/{device_id}/videos/{filename}")
def delete_video(
    device_id: str,
    filename: str,
    owner: Optional[str] = Query(default=None),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    target_owner = require_device_media_owner(device_id, current_user, owner)
    dev_dir = _get_existing_device_dir(device_id, target_owner)
    safe_file = sanitize_filename(filename)
    path = (dev_dir / "videos" / safe_file) if dev_dir else None
    if not path or not path.is_file():
        raise HTTPException(status_code=404, detail="Video not found")
    path.unlink()
    remaining = len([p for p in (dev_dir / "videos").iterdir() if p.is_file()])
    return {"ok": True, "deleted": safe_file, "remaining_videos": remaining}


@app.delete("/api/devices/{device_id}")
def delete_device(
    device_id: str,
    owner: Optional[str] = Query(default=None),
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    target_owner = require_device_media_owner(device_id, current_user, owner)
    safe_dev = sanitize_identifier(device_id)
    dev_dir = _get_existing_device_dir(safe_dev, target_owner)
    if not dev_dir:
        raise HTTPException(status_code=404, detail="Device not found")
    shutil.rmtree(dev_dir, ignore_errors=True)
    release_device(safe_dev)

    with _store_lock:
        tok_store = _read_json_store("device_tokens.json", {"tokens": {}})
        tok_store["tokens"] = {
            k: v
            for k, v in tok_store.get("tokens", {}).items()
            if not (
                isinstance(v, dict)
                and v.get("username") == target_owner
                and v.get("device_id") == safe_dev
            )
        }
        _write_json_store("device_tokens.json", tok_store)

    return {"ok": True, "owner": target_owner, "device_id": safe_dev}


PORTAL_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__PAGE_TITLE__</title>
<style>
:root{color-scheme:dark;--bg:#0f172a;--card:#1e293b;--border:#334155;--text:#f1f5f9;--muted:#94a3b8;--pri:#3b82f6;--ok:#10b981;--err:#ef4444;}
*{box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;}
body{margin:0;padding:20px;background:var(--bg);color:var(--text);line-height:1.45;}
.wrap{max-width:1120px;margin:0 auto;}
h1{margin:0 0 6px;font-size:1.5rem;}
h2{margin:0 0 12px;font-size:1.1rem;}
.sub{color:var(--muted);margin-bottom:0;font-size:0.9rem;}
.site-header{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px 16px;margin-bottom:16px;}
.header-top{display:flex;gap:12px;flex-wrap:wrap;align-items:center;justify-content:space-between;}
.site-nav{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:12px;padding-top:12px;border-top:1px solid var(--border);}
.nav-link{display:inline-flex;align-items:center;padding:8px 14px;border-radius:8px;text-decoration:none;color:var(--text);background:#0f172a;border:1px solid var(--border);font-weight:600;font-size:0.9rem;}
.nav-link:hover{border-color:#60a5fa;}
.nav-link[aria-current="page"]{background:#1d4ed8;border-color:#93c5fd;color:#fff;text-decoration:underline;text-underline-offset:4px;}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px;margin-bottom:16px;}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center;}
.between{display:flex;gap:10px;flex-wrap:wrap;align-items:center;justify-content:space-between;}
.field{display:flex;flex-direction:column;align-items:stretch;gap:0.25rem;margin-block-end:1rem;}
.field label{font-size:0.85rem;color:var(--muted);}
.pw-wrap{display:flex;gap:6px;align-items:center;}
.pw-wrap input{flex:1;}
select,input,button{font:inherit;font-size:max(1rem,0.95em);padding:8px 12px;border-radius:8px;border:1px solid var(--border);background:#0f172a;color:var(--text);min-height:42px;}
input[type=checkbox]{min-height:auto;width:16px;height:16px;accent-color:var(--pri);}
input:focus-visible,select:focus-visible,button:focus-visible,a:focus-visible{outline:3px solid #60a5fa;outline-offset:2px;}
button,.btn-link{background:var(--pri);border:0;font-weight:600;cursor:pointer;color:#fff;text-decoration:none;display:inline-flex;align-items:center;justify-content:center;padding:8px 12px;border-radius:8px;min-height:42px;}
button.ok{background:var(--ok);}
button.danger{background:#dc2626;}
button.sec,.btn-link.sec{background:#475569;}
button:disabled{opacity:.45;cursor:not-allowed;}
.badge{font-size:0.76rem;padding:2px 8px;border-radius:999px;background:#334155;color:#e2e8f0;}
.badge.admin{background:#1d4ed8;color:#dbeafe;}
.status-msg{margin-top:10px;font-size:0.9rem;min-height:1.25em;}
.status-msg.err{color:#fca5a5;}
.status-msg.ok{color:#86efac;}
.status-msg.info{color:#93c5fd;}
.login-card{max-width:440px;margin:40px auto;}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:10px;margin-top:12px;}
.thumb{background:#0b1120;border:1px solid var(--border);border-radius:8px;overflow:hidden;font-size:0.76rem;display:flex;flex-direction:column;}
.thumb img{width:100%;height:140px;object-fit:cover;display:block;}
.thumb-meta{padding:6px 8px;color:var(--muted);word-break:break-all;flex:1;}
.thumb-actions{display:flex;justify-content:space-between;align-items:center;padding:6px 8px;border-top:1px solid var(--border);background:#0f172a;}
.thumb-actions button{padding:4px 8px;font-size:0.75rem;min-height:32px;}
.pager{display:flex;gap:8px;align-items:center;justify-content:center;flex-wrap:wrap;margin-top:14px;}
video{width:100%;max-height:420px;border-radius:10px;background:#000;margin-top:10px;}
.table-wrapper{overflow:auto;max-inline-size:100%;max-block-size:min(460px,70vh);container-type:inline-size;margin-top:10px;}
table{width:100%;border-collapse:separate;border-spacing:0;font-size:0.88rem;}
caption{text-align:left;color:var(--muted);font-size:0.82rem;margin-bottom:6px;}
thead{position:sticky;inset-block-start:0;z-index:1;background:#0f172a;}
th,td{padding:8px 10px;border-bottom:1px solid var(--border);text-align:left;white-space:nowrap;}
tbody th{position:sticky;inset-inline-start:0;background:var(--card);font-weight:600;}
@container (width < 600px){
  table,thead,tbody,tr,th,td{display:block;}
  thead{display:none;}
  tr{margin-block-end:0.85rem;border:1px solid var(--border);border-radius:8px;padding:6px 8px;background:#0b1120;}
  tbody th{position:sticky;inset-block-start:0;z-index:2;background:#172554;border-radius:6px;margin-bottom:4px;}
  td{border-bottom:none;padding:4px 6px;white-space:normal;}
  #usersTable td:nth-child(2)::before{content:"Vai trò: ";color:var(--muted);}
  #usersTable td:nth-child(3)::before{content:"Ngày tạo: ";color:var(--muted);}
  #devicesTable td:nth-child(2)::before{content:"Số ảnh: ";color:var(--muted);}
  #devicesTable td:nth-child(3)::before{content:"Số video: ";color:var(--muted);}
  #tokensTable td:nth-child(2)::before{content:"Tạo lúc: ";color:var(--muted);}
  #tokensTable td:nth-child(3)::before{content:"Dùng gần nhất: ";color:var(--muted);}
}
dialog{background:var(--card);color:var(--text);border:1px solid var(--border);border-radius:12px;padding:18px;max-width:440px;width:calc(100% - 32px);}
dialog:modal{overscroll-behavior:contain;}
dialog::backdrop{background:rgba(2,6,23,0.72);overflow:hidden;overscroll-behavior:contain;}
dialog h1{font-size:1.1rem;margin:0 0 8px;}
dialog p{color:var(--muted);margin:0 0 14px;font-size:0.92rem;}
.hidden{display:none !important;}
</style>
</head>
<body>
<div class="wrap">
  <header class="site-header">
    <div class="header-top">
      <div>
        <h1>ESP-EYE Timelapse</h1>
        <div class="sub" id="srvInfo">Đang tải trạng thái server...</div>
      </div>
      <div id="userBar" class="row hidden">
        <span id="userBadge" class="badge"></span>
        <button type="button" class="sec" id="btnOpenPwDialog">Đổi mật khẩu</button>
        <button type="button" class="sec" id="btnLogout">Đăng xuất</button>
      </div>
    </div>
    <nav id="siteNav" class="site-nav hidden" aria-label="Primary">
      <a href="/" class="nav-link" __NAV_DASH_ATTR__>Dashboard Timelapse</a>
      <a href="/manage" class="nav-link" id="navManageLink" __NAV_MANAGE_ATTR__>Quản lý User &amp; Thiết bị</a>
    </nav>
  </header>

  <!-- Login View -->
  <section id="loginSection" class="card login-card hidden" aria-labelledby="loginHeading">
    <h2 id="loginHeading">Đăng nhập hệ thống</h2>
    <form id="loginForm" method="POST" aria-labelledby="loginHeading">
      <div class="field">
        <label for="loginUser">Tên đăng nhập</label>
        <input type="text" id="loginUser" name="username" autocomplete="username" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="next" required>
      </div>
      <div class="field">
        <label for="loginPass">Mật khẩu</label>
        <div class="pw-wrap">
          <input type="password" id="loginPass" name="password" autocomplete="current-password" enterkeyhint="done" required>
          <button type="button" class="sec" id="toggleLoginPass" aria-pressed="false" aria-label="Hiện mật khẩu">Hiện</button>
        </div>
      </div>
      <button type="submit" id="loginSubmitBtn" style="width:100%;">Đăng nhập</button>
      <div id="loginStatus" class="status-msg" role="status" aria-live="polite"></div>
    </form>
  </section>

  <!-- Dashboard Page Content -->
  <main id="dashboardMain" class="hidden">
    <div class="card">
      <div class="row">
        <label>Thiết bị: <select id="devSelect"></select></label>
        <label>FPS: <input type="number" id="fps" value="24" min="1" max="120" style="width:80px"></label>
        <label>Xoay:
          <select id="rotate">
            <option value="0" selected>Không xoay</option>
            <option value="270">Quay trái 90°</option>
            <option value="90">Quay phải 90°</option>
            <option value="180">Xoay 180°</option>
          </select>
        </label>
        <label class="row" style="gap:6px;"><input type="checkbox" id="reverseOrder"> Video ngược</label>
        <label class="row" style="gap:6px;"><input type="checkbox" id="overlayTs"> Hiện timestamp lên video</label>
        <button type="button" class="ok" id="btnGenVideo">Tạo Video Timelapse (.mp4)</button>
        <button type="button" id="btnRefreshDevices">Làm mới</button>
      </div>
      <div class="row" style="margin-top:10px;">
        <label for="startTime">Từ: <input type="datetime-local" id="startTime" step="1"></label>
        <label for="endTime">Đến: <input type="datetime-local" id="endTime" step="1"></label>
        <button type="button" class="sec" id="btnClearTimeRange">Xóa lọc thời gian</button>
      </div>
      <div id="vidMsg" class="status-msg info" role="status" aria-live="polite"></div>
    </div>

    <div class="card">
      <h2>Video Timelapse</h2>
      <div id="videoList"></div>
      <video id="player" controls playsinline style="display:none"></video>
    </div>

    <div class="card">
      <div class="between">
        <h2 style="margin:0;">Ảnh đã chụp (<span id="frameTotal">0</span>)</h2>
        <div class="row">
          <label class="row" style="gap:6px;font-size:0.85rem;"><input type="checkbox" id="selectAllPage"> Chọn tất cả trang này</label>
          <label style="font-size:0.85rem;">Hiển thị:
            <select id="pageSizeSelect">
              <option value="10" selected>10 / trang</option>
              <option value="20">20 / trang</option>
              <option value="50">50 / trang</option>
              <option value="100">100 / trang</option>
            </select>
          </label>
          <button type="button" class="danger" id="btnDelSelected" disabled>Xóa đã chọn (0)</button>
          <button type="button" class="danger" id="btnDelTimeRange">Xóa theo khoảng thời gian</button>
          <button type="button" class="danger" id="btnDelAll" disabled>Xóa tất cả ảnh</button>
        </div>
      </div>
      <div id="frameGrid" class="grid"></div>
      <div id="pager" class="pager"></div>
    </div>
  </main>

  <!-- Dedicated Management Page Content (/manage & /admin) -->
  <main id="manageMain" class="hidden">
    <!-- Admin User Management -->
    <section id="adminSection" class="card hidden" aria-labelledby="adminHeading">
      <div class="between">
        <h2 id="adminHeading">Quản lý người dùng (Admin)</h2>
        <button type="button" class="sec" id="btnRefreshUsers">Làm mới danh sách</button>
      </div>
      <form id="createUserForm" method="POST" aria-labelledby="adminHeading" class="row" style="margin-top:8px;align-items:flex-end;">
        <div class="field" style="margin-block-end:0;min-width:180px;flex:1;">
          <label for="newUsername">Tên đăng nhập mới</label>
          <input type="text" id="newUsername" name="username" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" placeholder="vd: camera_user1" required>
        </div>
        <div class="field" style="margin-block-end:0;min-width:200px;flex:1;">
          <label for="newUserPass">Mật khẩu</label>
          <div class="pw-wrap">
            <input type="password" id="newUserPass" name="password" autocomplete="new-password" placeholder="Nhập mật khẩu" required>
            <button type="button" class="sec" id="toggleNewPass" aria-pressed="false" aria-label="Hiện mật khẩu">Hiện</button>
          </div>
        </div>
        <div class="field" style="margin-block-end:0;min-width:130px;">
          <label for="newUserRole">Vai trò</label>
          <select id="newUserRole" name="role">
            <option value="user" selected>User</option>
            <option value="admin">Admin</option>
          </select>
        </div>
        <button type="submit" id="createUserBtn" class="ok">Tạo user</button>
      </form>
      <div id="adminMsg" class="status-msg" role="status" aria-live="polite"></div>
      <div tabindex="0" role="region" aria-labelledby="adminHeading" class="table-wrapper">
        <table id="usersTable">
          <thead>
            <tr>
              <th>Tên đăng nhập</th>
              <th>Vai trò</th>
              <th>Ngày tạo</th>
              <th>Thao tác</th>
            </tr>
          </thead>
          <tbody id="usersTbody"></tbody>
        </table>
      </div>
    </section>

    <!-- Own Devices Management -->
    <section class="card" aria-labelledby="devicesManageHeading">
      <div class="between">
        <h2 id="devicesManageHeading" style="margin:0;">Quản lý thiết bị của tôi</h2>
        <button type="button" class="sec" id="btnRefreshDevicesManage">Làm mới</button>
      </div>
      <div id="devManageMsg" class="status-msg" role="status" aria-live="polite"></div>
      <div tabindex="0" role="region" aria-labelledby="devicesManageHeading" class="table-wrapper">
        <table id="devicesTable">
          <thead>
            <tr>
              <th>Device ID</th>
              <th>Số ảnh</th>
              <th>Số video</th>
              <th>Thao tác</th>
            </tr>
          </thead>
          <tbody id="devicesTbody"></tbody>
        </table>
      </div>
    </section>

    <!-- Registered Device Tokens -->
    <section class="card" aria-labelledby="tokensHeading">
      <div class="between">
        <h2 id="tokensHeading" style="margin:0;">Thiết bị đã đăng nhập</h2>
        <button type="button" class="sec" id="btnRefreshTokens">Làm mới</button>
      </div>
      <div tabindex="0" role="region" aria-labelledby="tokensHeading" class="table-wrapper">
        <table id="tokensTable">
          <thead>
            <tr>
              <th>Device ID</th>
              <th>Tạo lúc</th>
              <th>Dùng gần nhất</th>
              <th>Thao tác</th>
            </tr>
          </thead>
          <tbody id="tokensTbody"></tbody>
        </table>
      </div>
    </section>
  </main>
</div>

<!-- Delete by Time Range Dialog -->
<dialog id="delTimeRangeDialog" aria-labelledby="delTimeRangeTitle">
  <h1 id="delTimeRangeTitle">Xóa ảnh theo khoảng thời gian</h1>
  <p style="color:var(--muted);font-size:0.92rem;margin:0 0 14px;">Chọn khoảng thời gian muốn xóa. Để trống một đầu nghĩa là không giới hạn đầu đó.</p>
  <div class="field">
    <label for="delFromTime">Từ</label>
    <input type="datetime-local" id="delFromTime" step="1">
  </div>
  <div class="field">
    <label for="delToTime">Đến</label>
    <input type="datetime-local" id="delToTime" step="1">
  </div>
  <div id="delTimeRangeMsg" class="status-msg err" role="status" aria-live="polite"></div>
  <div class="row" style="justify-content:flex-end;margin-top:12px;">
    <button type="button" class="sec" id="btnCancelDelTimeRange">Hủy</button>
    <button type="button" class="danger" id="btnConfirmDelTimeRange">Xóa ảnh</button>
  </div>
</dialog>

<!-- Accessible Confirmation Dialog -->
<dialog id="confirmDialog" aria-labelledby="confirmTitle">
  <h1 id="confirmTitle">Xác nhận thao tác</h1>
  <p id="confirmBody"></p>
  <form method="dialog" class="row" style="justify-content:flex-end;">
    <button type="submit" class="sec" value="cancel" autofocus>Hủy</button>
    <button type="submit" class="danger" value="confirm" id="confirmOkBtn">Xác nhận</button>
  </form>
</dialog>

<!-- Change Password Dialog -->
<dialog id="pwDialog" aria-labelledby="pwDialogTitle">
  <h1 id="pwDialogTitle">Đổi mật khẩu</h1>
  <form id="changePwForm" method="POST">
    <div class="field">
      <label for="oldPassInput">Mật khẩu hiện tại</label>
      <input type="password" id="oldPassInput" autocomplete="current-password" required>
    </div>
    <div class="field">
      <label for="newPassInput">Mật khẩu mới</label>
      <input type="password" id="newPassInput" autocomplete="new-password" required>
    </div>
    <div id="pwMsg" class="status-msg" role="status" aria-live="polite"></div>
    <div class="row" style="justify-content:flex-end;margin-top:12px;">
      <button type="button" class="sec" id="btnCancelPw">Đóng</button>
      <button type="submit" class="ok">Lưu mật khẩu</button>
    </div>
  </form>
</dialog>

<script>
const PAGE_MODE = "__PAGE_MODE__";
const $ = id => document.getElementById(id);
let currentUser = null;
let currentPage = 1;
let totalPages = 1;
let pageSize = 10;
let pendingConfirmAction = null;

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

function getTimezoneLabel() {
  const offMin = -new Date().getTimezoneOffset();
  const sign = offMin >= 0 ? '+' : '-';
  const abs = Math.abs(offMin);
  return `UTC${sign}${String(Math.floor(abs/60)).padStart(2,'0')}:${String(abs%60).padStart(2,'0')}`;
}

function formatLocalTime(ts, receivedAt, fallback) {
  for (const raw of [ts, receivedAt]) {
    if (!raw) continue;
    const d = new Date(raw);
    if (!Number.isNaN(d.getTime())) {
      const p = n => String(n).padStart(2, '0');
      return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    }
  }
  return ts || fallback || '';
}

function bindPasswordToggle(btnId, inputId) {
  const btn = $(btnId), inp = $(inputId);
  if (!btn || !inp) return;
  btn.addEventListener('click', () => {
    const show = inp.type === 'password';
    inp.type = show ? 'text' : 'password';
    btn.setAttribute('aria-pressed', show ? 'true' : 'false');
    btn.textContent = show ? 'Ẩn' : 'Hiện';
  });
}

function askConfirm(title, body, onConfirm) {
  const dlg = $('confirmDialog');
  $('confirmTitle').textContent = title;
  $('confirmBody').textContent = body;
  pendingConfirmAction = onConfirm;
  dlg.returnValue = '';
  dlg.showModal();
}

$('confirmDialog').addEventListener('close', async () => {
  const dlg = $('confirmDialog');
  const val = dlg.returnValue;
  dlg.returnValue = '';
  const fn = pendingConfirmAction;
  pendingConfirmAction = null;
  if (val === 'confirm' && fn) await fn();
});

function selectedDeviceParts() {
  const raw = $('devSelect').value;
  if (!raw) return null;
  const idx = raw.indexOf('|');
  if (idx < 0) return { owner: currentUser.username, deviceId: raw };
  return { owner: raw.slice(0, idx), deviceId: raw.slice(idx + 1) };
}

function ownerQuery(owner) {
  return `owner=${encodeURIComponent(owner)}`;
}

async function init() {
  try {
    const info = await (await fetch('/api/server/info')).json();
    const mqttText = info.mqtt_enabled
      ? `MQTT: ${info.mqtt_connected ? 'Đã kết nối' : 'Đang chờ'} ${info.mqtt_broker}:${info.mqtt_port} (${info.mqtt_topic})`
      : 'MQTT: Tắt';
    $('srvInfo').textContent = `${mqttText} | Múi giờ: ${getTimezoneLabel()}`;
  } catch (e) {
    $('srvInfo').textContent = 'Không thể tải trạng thái server';
  }

  const meRes = await fetch('/api/auth/me');
  if (!meRes.ok) {
    showLoggedOut();
    return;
  }
  const meData = await meRes.json();
  await showLoggedIn(meData.user);
}

function showLoggedOut() {
  currentUser = null;
  $('loginSection').classList.remove('hidden');
  $('dashboardMain').classList.add('hidden');
  $('manageMain').classList.add('hidden');
  $('userBar').classList.add('hidden');
  $('siteNav').classList.add('hidden');
  $('adminSection').classList.add('hidden');
}

async function showLoggedIn(user) {
  currentUser = user;
  $('loginSection').classList.add('hidden');
  $('userBar').classList.remove('hidden');
  $('siteNav').classList.remove('hidden');
  $('userBadge').textContent = `${user.username} (${user.role})`;
  $('userBadge').className = user.role === 'admin' ? 'badge admin' : 'badge';
  $('navManageLink').textContent = user.role === 'admin' ? 'Quản lý User & Thiết bị' : 'Quản lý Thiết bị';

  if (PAGE_MODE === 'manage') {
    $('dashboardMain').classList.add('hidden');
    $('manageMain').classList.remove('hidden');
    if (user.role === 'admin') {
      $('adminSection').classList.remove('hidden');
      await loadUsers();
    } else {
      $('adminSection').classList.add('hidden');
    }
    await Promise.all([loadManageDevices(), loadDeviceTokens()]);
  } else {
    $('manageMain').classList.add('hidden');
    $('dashboardMain').classList.remove('hidden');
    await loadDevices();
  }
}

$('loginForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = $('loginSubmitBtn');
  const st = $('loginStatus');
  btn.disabled = true;
  st.className = 'status-msg info';
  st.textContent = 'Đang đăng nhập...';
  try {
    const r = await fetch('/api/auth/login', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ username: $('loginUser').value.trim(), password: $('loginPass').value })
    });
    const d = await r.json();
    if (!r.ok) {
      st.className = 'status-msg err';
      st.textContent = d.detail || 'Sai tên đăng nhập hoặc mật khẩu';
      return;
    }
    st.textContent = '';
    $('loginPass').value = '';
    await showLoggedIn(d.user);
  } catch (err) {
    st.className = 'status-msg err';
    st.textContent = 'Lỗi kết nối: ' + err.message;
  } finally {
    btn.disabled = false;
  }
});

$('btnLogout').addEventListener('click', async () => {
  await fetch('/api/auth/logout', { method: 'POST' });
  showLoggedOut();
});

$('btnOpenPwDialog').addEventListener('click', () => {
  $('pwMsg').textContent = '';
  $('oldPassInput').value = '';
  $('newPassInput').value = '';
  $('pwDialog').showModal();
});
$('btnCancelPw').addEventListener('click', () => $('pwDialog').close());

$('changePwForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const msg = $('pwMsg');
  const r = await fetch('/api/auth/password', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ old_password: $('oldPassInput').value, new_password: $('newPassInput').value })
  });
  const d = await r.json();
  if (r.ok) {
    msg.className = 'status-msg ok';
    msg.textContent = 'Đã đổi mật khẩu thành công.';
    setTimeout(() => $('pwDialog').close(), 700);
  } else {
    msg.className = 'status-msg err';
    msg.textContent = d.detail || 'Lỗi đổi mật khẩu';
  }
});

// ======================== MANAGEMENT PAGE FUNCTIONS ========================
async function loadUsers() {
  if (!currentUser || currentUser.role !== 'admin') return;
  const r = await fetch('/api/users');
  if (!r.ok) return;
  const users = await r.json();

  $('usersTbody').innerHTML = users.map(u => `
    <tr>
      <th>${esc(u.username)}</th>
      <td><span class="badge ${u.role === 'admin' ? 'admin' : ''}">${esc(u.role)}</span></td>
      <td>${esc(formatLocalTime(u.created_at, '', u.created_at))}</td>
      <td>${u.username === currentUser.username
        ? '<span style="color:var(--muted);font-size:0.8rem;">Đang đăng nhập</span>'
        : `<button type="button" class="danger" style="min-height:32px;padding:4px 10px;" data-del-user="${esc(u.username)}">Xóa</button>`}</td>
    </tr>
  `).join('');
  document.querySelectorAll('[data-del-user]').forEach(btn => {
    btn.addEventListener('click', () => {
      const uname = btn.getAttribute('data-del-user');
      askConfirm('Xóa người dùng', `Xóa tài khoản "${uname}" và toàn bộ dữ liệu của tài khoản này?`, async () => {
        const dr = await fetch(`/api/users/${encodeURIComponent(uname)}`, { method: 'DELETE' });
        const dd = await dr.json();
        if (dr.ok) {
          $('adminMsg').className = 'status-msg ok';
          $('adminMsg').textContent = `Đã xóa user "${uname}".`;
          await loadUsers();
        } else {
          $('adminMsg').className = 'status-msg err';
          $('adminMsg').textContent = dd.detail || 'Lỗi xóa user';
        }
      });
    });
  });
}

$('createUserForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = $('createUserBtn');
  const msg = $('adminMsg');
  btn.disabled = true;
  try {
    const r = await fetch('/api/users', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        username: $('newUsername').value.trim(),
        password: $('newUserPass').value,
        role: $('newUserRole').value
      })
    });
    const d = await r.json();
    if (r.ok) {
      msg.className = 'status-msg ok';
      msg.textContent = `Đã tạo user "${d.user.username}" (${d.user.role}).`;
      $('newUsername').value = '';
      $('newUserPass').value = '';
      await loadUsers();
    } else {
      msg.className = 'status-msg err';
      msg.textContent = d.detail || 'Lỗi tạo user';
    }
  } finally {
    btn.disabled = false;
  }
});

$('btnRefreshUsers').addEventListener('click', loadUsers);
$('btnRefreshDevicesManage').addEventListener('click', loadManageDevices);

async function loadManageDevices() {
  const r = await fetch('/api/devices');
  if (!r.ok) return;
  const devs = await r.json();
  $('devicesTbody').innerHTML = devs.length ? devs.map(d => `
    <tr>
      <th>${esc(d.device_id)}</th>
      <td>${d.frame_count}</td>
      <td>${d.video_count}</td>
      <td>
        <div class="row" style="gap:6px;">
          <a class="btn-link sec" style="min-height:32px;padding:4px 10px;font-size:0.84rem;" href="/?device=${encodeURIComponent(d.device_id)}">Xem ảnh / Video</a>
          <button type="button" class="danger" style="min-height:32px;padding:4px 10px;font-size:0.84rem;" data-del-dev="${esc(d.device_id)}">Xóa thiết bị</button>
        </div>
      </td>
    </tr>
  `).join('') : '<tr><td colspan="4" style="color:var(--muted);">Chưa có thiết bị nào.</td></tr>';

  document.querySelectorAll('[data-del-dev]').forEach(btn => {
    btn.addEventListener('click', () => {
      const devId = btn.getAttribute('data-del-dev');
      askConfirm('Xóa thiết bị', `Xóa toàn bộ ảnh, video và quyền truy cập của thiết bị "${devId}"?`, async () => {
        const dr = await fetch(`/api/devices/${encodeURIComponent(devId)}`, { method: 'DELETE' });
        const dd = await dr.json();
        if (dr.ok) {
          $('devManageMsg').className = 'status-msg ok';
          $('devManageMsg').textContent = `Đã xóa thiết bị "${devId}".`;
          await Promise.all([loadManageDevices(), loadDeviceTokens()]);
        } else {
          $('devManageMsg').className = 'status-msg err';
          $('devManageMsg').textContent = dd.detail || 'Lỗi xóa thiết bị';
        }
      });
    });
  });
}

async function loadDeviceTokens() {
  const r = await fetch('/api/device-tokens');
  if (!r.ok) return;
  const toks = await r.json();
  $('tokensTbody').innerHTML = toks.length ? toks.map(t => `
    <tr>
      <th>${esc(t.device_id)}</th>
      <td>${esc(formatLocalTime(t.created_at, '', t.created_at))}</td>
      <td>${t.last_used_at ? esc(formatLocalTime(t.last_used_at, '', t.last_used_at)) : 'Chưa gửi ảnh'}</td>
      <td><button type="button" class="danger" style="min-height:32px;padding:4px 10px;" data-revoke-tok="${esc(t.token_id)}" data-tok-dev="${esc(t.device_id)}">Thu hồi</button></td>
    </tr>
  `).join('') : '<tr><td colspan="4" style="color:var(--muted);">Chưa có thiết bị nào đăng nhập.</td></tr>';
  document.querySelectorAll('[data-revoke-tok]').forEach(btn => {
    btn.addEventListener('click', () => {
      const tid = btn.getAttribute('data-revoke-tok');
      const dev = btn.getAttribute('data-tok-dev');
      askConfirm('Thu hồi quyền truy cập', `Thu hồi quyền truy cập của "${dev}"? Thiết bị sẽ cần đăng nhập lại.`, async () => {
        const rr = await fetch(`/api/device-tokens/${encodeURIComponent(tid)}`, { method: 'DELETE' });
        if (rr.ok) await loadDeviceTokens();
      });
    });
  });
}

$('btnRefreshTokens').addEventListener('click', loadDeviceTokens);

// ======================== DASHBOARD PAGE FUNCTIONS ========================
async function loadDevices() {
  const r = await fetch('/api/devices');
  if (!r.ok) return;
  const devs = await r.json();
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
    opt.value = `${d.owner}|${d.device_id}`;
    const labelPrefix = currentUser.role === 'admin' ? `[${d.owner}] ` : '';
    opt.textContent = `${labelPrefix}${d.device_id} (${d.frame_count} ảnh, ${d.video_count} video)`;
    sel.appendChild(opt);
  });

  const qp = new URLSearchParams(window.location.search);
  const qOwner = qp.get('owner');
  const qDev = qp.get('device');
  const requestedKey = (qOwner && qDev) ? `${qOwner}|${qDev}` : '';
  if (requestedKey && devs.some(d => `${d.owner}|${d.device_id}` === requestedKey)) {
    sel.value = requestedKey;
  } else if (prev && devs.some(d => `${d.owner}|${d.device_id}` === prev)) {
    sel.value = prev;
  }
  await loadDeviceData();
}

$('devSelect').addEventListener('change', () => { currentPage = 1; loadDeviceData(); });
$('pageSizeSelect').addEventListener('change', () => { pageSize = parseInt($('pageSizeSelect').value || '10', 10); currentPage = 1; loadDeviceData(); });
$('btnRefreshDevices').addEventListener('click', loadDevices);
$('selectAllPage').addEventListener('change', (e) => {
  document.querySelectorAll('.frame-chk').forEach(c => { c.checked = e.target.checked; });
  updateSelectionUi();
});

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

$('btnDelSelected').addEventListener('click', () => {
  const sel = selectedDeviceParts();
  const filenames = Array.from(document.querySelectorAll('.frame-chk:checked')).map(c => c.value);
  if (!sel || !filenames.length) return;
  askConfirm('Xóa ảnh đã chọn', `Xóa ${filenames.length} ảnh đã chọn của thiết bị "${sel.deviceId}"?`, async () => {
    const r = await fetch(`/api/devices/${encodeURIComponent(sel.deviceId)}/frames/delete?${ownerQuery(sel.owner)}`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ filenames })
    });
    if (r.ok) await loadDevices();
  });
});

$('btnDelAll').addEventListener('click', () => {
  const sel = selectedDeviceParts();
  if (!sel) return;
  askConfirm('Xóa toàn bộ ảnh', `CẢNH BÁO: Xóa toàn bộ ảnh của thiết bị "${sel.deviceId}"?`, async () => {
    const r = await fetch(`/api/devices/${encodeURIComponent(sel.deviceId)}/frames/delete?${ownerQuery(sel.owner)}`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ delete_all: true })
    });
    if (r.ok) { currentPage = 1; await loadDevices(); }
  });
});

$('btnDelTimeRange').addEventListener('click', () => {
  const sel = selectedDeviceParts();
  if (!sel) return;
  $('delFromTime').value = '';
  $('delToTime').value = '';
  $('delTimeRangeMsg').textContent = '';
  $('delTimeRangeDialog').showModal();
});

$('btnCancelDelTimeRange').addEventListener('click', () => $('delTimeRangeDialog').close());

$('btnConfirmDelTimeRange').addEventListener('click', async () => {
  const sel = selectedDeviceParts();
  if (!sel) return;
  const startRaw = $('delFromTime').value;
  const endRaw   = $('delToTime').value;
  const msg = $('delTimeRangeMsg');
  if (!startRaw && !endRaw) {
    msg.textContent = 'Vui lòng chọn ít nhất một mốc thời gian.';
    return;
  }
  const startIso = startRaw ? new Date(startRaw).toISOString() : null;
  const endIso   = endRaw   ? new Date(endRaw).toISOString()   : null;
  if (startIso && endIso && startIso > endIso) {
    msg.textContent = 'Thời gian bắt đầu phải nhỏ hơn hoặc bằng thời gian kết thúc.';
    return;
  }
  msg.textContent = '';
  $('delTimeRangeDialog').close();
  const rangeDesc = [
    startIso ? `từ ${startRaw}` : null,
    endIso   ? `đến ${endRaw}`  : null,
  ].filter(Boolean).join(' ');
  askConfirm(
    'Xác nhận xóa ảnh',
    `Xóa tất cả ảnh của thiết bị "${sel.deviceId}" ${rangeDesc}?`,
    async () => {
      const r = await fetch(`/api/devices/${encodeURIComponent(sel.deviceId)}/frames/delete?${ownerQuery(sel.owner)}`, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          start_time: startIso,
          end_time: endIso,
          tz_offset_minutes: new Date().getTimezoneOffset(),
        })
      });
      const d = await r.json();
      if (r.ok) {
        currentPage = 1;
        await loadDevices();
      } else {
        alert('Lỗi: ' + (d.detail || r.status));
      }
    }
  );
});

async function loadDeviceData() {
  const sel = selectedDeviceParts();
  if (!sel) return;
  const oq = ownerQuery(sel.owner);
  const [pageData, videos] = await Promise.all([
    fetch(`/api/devices/${encodeURIComponent(sel.deviceId)}/frames?page=${currentPage}&page_size=${pageSize}&${oq}`).then(r => r.json()),
    fetch(`/api/devices/${encodeURIComponent(sel.deviceId)}/videos?${oq}`).then(r => r.json()),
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
      <a href="${esc(f.url)}" target="_blank"><img src="${esc(f.url)}" loading="lazy" alt="${esc(f.filename)}"></a>
      <div class="thumb-meta"><strong title="UTC: ${esc(f.timestamp || f.received_at || '')}">${esc(formatLocalTime(f.timestamp, f.received_at, f.filename))}</strong><br>${esc(f.resolution || '')} · ${Math.round(f.size_bytes/1024)} KB</div>
      <div class="thumb-actions">
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" class="frame-chk" value="${esc(f.filename)}"> Chọn</label>
        <button type="button" class="danger" data-del-frame="${esc(f.filename)}">Xóa</button>
      </div>
    </div>
  `).join('') : '<span style="color:var(--muted)">Chưa có ảnh nào.</span>';

  document.querySelectorAll('.frame-chk').forEach(c => c.addEventListener('change', updateSelectionUi));
  document.querySelectorAll('[data-del-frame]').forEach(btn => {
    btn.addEventListener('click', () => {
      const fname = btn.getAttribute('data-del-frame');
      askConfirm('Xóa ảnh', `Xóa ảnh "${fname}"?`, async () => {
        const dr = await fetch(`/api/devices/${encodeURIComponent(sel.deviceId)}/frames/${encodeURIComponent(fname)}?${oq}`, { method: 'DELETE' });
        if (dr.ok) await loadDevices();
      });
    });
  });

  updateSelectionUi();

  $('pager').innerHTML = total > 0 ? `
    <button type="button" class="sec" id="pgFirst" ${currentPage <= 1 ? 'disabled' : ''}>« Đầu</button>
    <button type="button" class="sec" id="pgPrev" ${currentPage <= 1 ? 'disabled' : ''}>‹ Trước</button>
    <span style="color:#cbd5e1;font-size:0.9rem;">Trang ${currentPage} / ${totalPages} (${total} ảnh)</span>
    <button type="button" class="sec" id="pgNext" ${currentPage >= totalPages ? 'disabled' : ''}>Sau ›</button>
    <button type="button" class="sec" id="pgLast" ${currentPage >= totalPages ? 'disabled' : ''}>Cuối »</button>
  ` : '';
  if (total > 0) {
    $('pgFirst').addEventListener('click', () => goToPage(1));
    $('pgPrev').addEventListener('click', () => goToPage(currentPage - 1));
    $('pgNext').addEventListener('click', () => goToPage(currentPage + 1));
    $('pgLast').addEventListener('click', () => goToPage(totalPages));
  }

  $('videoList').innerHTML = videos.length ? videos.map(v => `
    <div class="row" style="margin-bottom:6px;">
      <button type="button" data-play-vid="${esc(v.url)}">Phát</button>
      <button type="button" class="danger" data-del-vid="${esc(v.filename)}">Xóa</button>
      <a href="${esc(v.url)}" download style="color:#60a5fa">${esc(v.filename)} (${Math.round(v.size_bytes/1024)} KB)</a>
    </div>
  `).join('') : '<span style="color:var(--muted)">Chưa có video nào.</span>';

  document.querySelectorAll('[data-play-vid]').forEach(btn => {
    btn.addEventListener('click', () => playVideo(btn.getAttribute('data-play-vid')));
  });
  document.querySelectorAll('[data-del-vid]').forEach(btn => {
    btn.addEventListener('click', () => {
      const fname = btn.getAttribute('data-del-vid');
      askConfirm('Xóa video', `Xóa video "${fname}"?`, async () => {
        const dr = await fetch(`/api/devices/${encodeURIComponent(sel.deviceId)}/videos/${encodeURIComponent(fname)}?${oq}`, { method: 'DELETE' });
        if (dr.ok) {
          const p = $('player');
          if (p.src && p.src.includes(fname)) { p.pause(); p.removeAttribute('src'); p.style.display = 'none'; }
          await loadDevices();
        }
      });
    });
  });
}

function playVideo(url) {
  const p = $('player');
  p.src = url;
  p.style.display = 'block';
  p.play();
}

$('btnClearTimeRange').addEventListener('click', () => {
  $('startTime').value = '';
  $('endTime').value = '';
});

$('btnGenVideo').addEventListener('click', async () => {
  const sel = selectedDeviceParts();
  if (!sel) return;
  const startRaw = $('startTime').value;
  const endRaw = $('endTime').value;
  const startIso = startRaw ? new Date(startRaw).toISOString() : null;
  const endIso = endRaw ? new Date(endRaw).toISOString() : null;
  if (startIso && endIso && startIso > endIso) {
    $('vidMsg').textContent = 'Lỗi: Thời gian bắt đầu phải nhỏ hơn hoặc bằng thời gian kết thúc.';
    return;
  }
  $('vidMsg').textContent = 'Đang ghép ảnh thành video MP4...';
  const r = await fetch(`/api/devices/${encodeURIComponent(sel.deviceId)}/timelapse?${ownerQuery(sel.owner)}`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      fps: parseInt($('fps').value || '24', 10),
      rotate: parseInt($('rotate').value || '0', 10),
      reverse: $('reverseOrder').checked,
      overlay_timestamp: $('overlayTs').checked,
      tz_offset_minutes: new Date().getTimezoneOffset(),
      start_time: startIso,
      end_time: endIso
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
});

bindPasswordToggle('toggleLoginPass', 'loginPass');
bindPasswordToggle('toggleNewPass', 'newUserPass');
init();
</script>
</body>
</html>
"""


def render_portal_page(active_page: str) -> str:
    is_manage = active_page == "manage"
    title = "Quản lý User & Thiết bị — ESP-EYE Timelapse" if is_manage else "ESP-EYE Timelapse Dashboard"
    return (
        PORTAL_PAGE_TEMPLATE
        .replace("__PAGE_TITLE__", title)
        .replace("__PAGE_MODE__", "manage" if is_manage else "dashboard")
        .replace("__NAV_DASH_ATTR__", "" if is_manage else 'aria-current="page"')
        .replace("__NAV_MANAGE_ATTR__", 'aria-current="page"' if is_manage else "")
    )


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return render_portal_page("dashboard")


@app.get("/manage", response_class=HTMLResponse)
@app.get("/admin", response_class=HTMLResponse)
def manage_page() -> str:
    return render_portal_page("manage")
