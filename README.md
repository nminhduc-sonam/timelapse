# ESP-EYE Timelapse System

Hệ thống chụp ảnh timelapse tiết kiệm pin dùng **Espressif ESP-EYE (ESP32-WROVER + OV2640 + PSRAM)**, truyền ảnh qua **MQTT (TCP / TLS / WebSocket Secure)** tới **Eclipse Mosquitto**, và lưu trữ / ghép video **H.264 MP4** trên **FastAPI Timelapse Server**.

---

## Kiến trúc hệ thống

```mermaid
flowchart LR
    Cam["ESP-EYE (OV2640 + Deep Sleep)"] -->|"WiFi STA -> MQTT QoS 1 (1883 / wss://443)"| Broker["Eclipse Mosquitto Broker"]
    Broker -->|"Subscribe: timelapse/+/image"| Server["FastAPI Timelapse Server"]
    Server -->|"Lưu JPEG + metadata.jsonl"| Storage[("server/data/")]
    Server -->|"OpenCV + FFmpeg (H.264)"| Video["Video Timelapse (.mp4)"]
    User["Trình duyệt / Web Dashboard"] -->|"Xem ảnh, xóa ảnh/video, phát MP4"| Server
```

---

## Tính năng chính

### 1. Firmware ESP-EYE (`firmware/`)
- **WiFi AP & Captive Portal cấu hình (`http://192.168.4.1/`)**:
  - Khi chưa có cấu hình WiFi hoặc khi nhấn reset về chế độ cài đặt, ESP-EYE phát WiFi `ESP-EYE-Setup-XXXX` kèm Captive Portal DNS.
- **Dò tìm WiFi & Lưu bền vững (NVS)**:
  - Dò tìm mạng WiFi xung quanh, chọn SSID, nhập mật khẩu và kiểm tra kết nối ngay trên web (chế độ `WIFI_AP_STA` không làm rớt trang cài đặt).
  - Toàn bộ cấu hình được lưu bền vững trong bộ nhớ Flash NVS (`Preferences`); mất điện hoặc mất WiFi tạm thời không làm mất cấu hình đã lưu.
  - **Nút Reset về chế độ phát WiFi**: Nhấn nút cạnh bên của ESP-EYE (**GPIO15**) khi thiết bị đang ngủ sâu (`EXT0` wake-up) hoặc nhấn giữ ~1.5 giây khi đang chạy/khởi động để quay lại Web Config.
- **Cài đặt tham số Camera & Xem trước trực tiếp**:
  - Tùy chỉnh chu kỳ chụp (`interval_sec`: 5s – 86400s), độ phân giải (`UXGA 1600x1200` đến `QVGA 320x240`), chất lượng JPEG (`4..63`), độ sáng, tương phản, bão hòa, AE level, cân bằng trắng, hiệu ứng màu, gain ceiling, lật ảnh (`H-Mirror`, `V-Flip`), AWB/AEC/AGC, sửa méo ống kính...
  - Hỗ trợ nút **Xem trước ảnh** (`/api/preview`) và **Test Gửi Ảnh MQTT** (`/api/upload/test`) trước khi chạy chính thức.
- **Đăng nhập 1 lần trên thiết bị (Token vĩnh viễn)**:
  - Nhập `URL Timelapse Server` (tự suy luận `http://<mqtt_host>:8000` nếu để trống trong LAN), `Tên đăng nhập` + `Mật khẩu` của user sở hữu thiết bị và bấm **Đăng nhập & Lưu Token vĩnh viễn**.
  - Server cấp token vĩnh viễn gắn với `(username, device_id)`; thiết bị lưu token trong NVS (không lưu mật khẩu) và tự động gửi kèm mọi ảnh qua MQTT mà không cần đăng nhập lại.
- **Tùy chọn Deep Sleep & Chế độ tiết kiệm năng lượng khi chu kỳ < 10s**:
  - Hỗ trợ tùy chọn **Ngủ sâu (Deep Sleep) giữa 2 chu kỳ chụp** (mặc định bật).
  - Nếu tắt Deep Sleep **hoặc** chu kỳ chụp **dưới 10 giây** (`< 10s`), thiết bị bỏ qua Deep Sleep và tự động tối ưu năng lượng: tắt LED và tắt camera (`esp_camera_deinit` + dừng XCLK 20MHz) giữa các lần chụp; dùng `esp_light_sleep_start()` (tắt WiFi, ~1–2 mA) khi thời gian chờ ≥ 4s, hoặc `WIFI_PS_MAX_MODEM` + hạ xung CPU 80 MHz khi thời gian chờ < 4s.
- **Upload qua MQTT QoS 1 & Retry 2s – 4s – 8s**:
  - Cấu hình linh hoạt địa chỉ **MQTT Broker** trên web (`192.168.x.x`, `host:port`, `mqtt://...`, `mqtts://...`, `ws://...`, `wss://...`), cổng (mặc định `1883`), topic prefix (mặc định `timelapse`).
  - Hỗ trợ xác thực **Token** (trong payload JSON) hoặc **Username + Password** (MQTT Broker), đồng thời hỗ trợ TLS/WSS (bao gồm SNI cho Cloudflare Tunnel và tùy chọn bỏ qua xác minh chứng chỉ self-signed).
  - Mỗi ảnh gửi kèm `device_id`, `timestamp` (UTC ISO-8601 từ NTP/RTC), `epoch`, `boot_count`, `rssi`, `warmup_ms`.
  - Khi gửi thất bại (lỗi kết nối broker hoặc quá thời gian chờ `PUBACK`), thiết bị tự động thử lại **3 lần** với thời gian chờ **2s -> 4s -> 8s**.
- **Deep Sleep & Khởi động camera tối thiểu 2 giây**:
  - Sau mỗi lần wake-up, camera xả frame định kỳ tối thiểu **2000 ms (2s)** (cấu hình được trong Web UI, ép tối thiểu 2000 ms) đồng thời kết nối WiFi song song để ổn định phơi sáng/cân bằng trắng (AE/AWB) trước khi chụp ảnh chính thức.
  - Sau khi nhận `PUBACK`, thiết bị tắt camera (`esp_camera_deinit`), tắt WiFi và đi vào **Deep Sleep** để tiết kiệm pin.

### 2. Mosquitto & Timelapse Server (`mosquitto/`, `server/`)
- **Eclipse Mosquitto**: Hỗ trợ đồng thời MQTT TCP (`1883`) và MQTT over WebSocket (`9001`).
- **FastAPI Server**:
  - **Đa người dùng & Phân quyền Admin**:
    - Hỗ trợ đăng nhập web dashboard theo từng tài khoản (`POST /api/auth/login`). Mỗi `device_id` là duy nhất toàn hệ thống (`devices.json`); mọi user (kể cả Admin) chỉ xem và quản lý được thiết bị, ảnh, video và token của chính mình.
    - Tài khoản **Admin** (mặc định `admin` / `admin`, cấu hình qua `TIMELAPSE_ADMIN_USER` & `TIMELAPSE_ADMIN_PASS`) có trang `/manage` riêng để **tạo mới / xóa user** và quản lý thiết bị của chính Admin.
  - Subscribe topic `timelapse/+/image` để nhận ảnh tự động từ nhiều thiết bị ESP-EYE (vẫn giữ endpoint HTTP `POST /api/upload` dự phòng), định danh đúng user sở hữu thông qua **token vĩnh viễn** của thiết bị.
  - Tự động quy đổi `timestamp` sang **múi giờ hiện tại** của trình duyệt trên Dashboard và khi gắn timestamp lên video.
  - **Web Dashboard**:
    - Xem danh sách thiết bị, ảnh đã chụp có **phân trang (mặc định 10 ảnh/trang, tùy chọn 10/20/50/100)**.
    - **Xóa từng ảnh, xóa nhiều ảnh đã chọn, hoặc xóa toàn bộ ảnh** của thiết bị.
    - **Ghép video Timelapse `.mp4`** (OpenCV + FFmpeg transcode chuẩn **H.264 `yuv420p` + `faststart`** phát mượt trên mọi trình duyệt desktop & mobile), phát trực tiếp trên web, tải về, và **xóa video**.

---

## Cấu trúc thư mục

```text
.
├── docker-compose.yml          # Chạy Mosquitto + Timelapse Server bằng Docker
├── mosquitto/
│   └── config/
│       └── mosquitto.conf      # Cấu hình Mosquitto (MQTT 1883 + WebSocket 9001)
├── server/
│   ├── Dockerfile              # Image Python 3.12 + FFmpeg + OpenCV + FastAPI
│   ├── requirements.txt        # Thư viện Python cho server & kiểm thử
│   ├── app.py                  # FastAPI backend, MQTT subscriber & Web Dashboard
│   └── tests/
│       └── test_server.py      # Bộ kiểm thử pytest
└── firmware/
    ├── platformio.ini          # Cấu hình build PlatformIO cho ESP-EYE (PSRAM + huge_app)
    ├── include/
    │   ├── board_config.h      # Pinout ESP-EYE V2.1 & các hằng số mặc định
    │   ├── app_config.h        # Struct cấu hình NVS
    │   ├── camera_ctrl.h       # Điều khiển camera OV2640
    │   ├── uploader.h          # Giao diện gửi ảnh MQTT + retry
    │   ├── web_portal.h        # WebServer cấu hình & Captive Portal
    │   └── web_ui.h            # Giao diện HTML/CSS/JS cấu hình
    └── src/
        ├── main.cpp            # Luồng boot, warmup, capture, upload, deep sleep
        ├── app_config.cpp      # Lưu/đọc cấu hình NVS Preferences
        ├── camera_ctrl.cpp     # Init, apply tham số, xả buffer & chụp ảnh
        ├── uploader.cpp        # esp_mqtt_client (TCP/TLS/WSS) + retry 2s-4s-8s
        └── web_portal.cpp      # REST API cho trang cấu hình AP
```

---

## Phần cứng ESP-EYE V2.1

| Thành phần | GPIO / Ghi chú |
|---|---|
| Camera OV2640 (`CAMERA_MODEL_ESP_EYE`) | `XCLK=4`, `SIOD=18`, `SIOC=23`, `VSYNC=5`, `HREF=27`, `PCLK=25`, `Y2..Y9 = 34,13,14,35,39,38,37,36` |
| PSRAM | 8 MB (bắt buộc bật `-DBOARD_HAS_PSRAM` cho UXGA) |
| Nút Reset về chế độ AP | **GPIO15** (nút nhấn cạnh bên, mức `LOW`, hỗ trợ đánh thức Deep Sleep `EXT0`) |
| LED trạng thái | Đỏ: **GPIO21**, Trắng: **GPIO22** |

---

## Triển khai Server & Mosquitto

### Cách 1: Chạy bằng Docker Compose (khuyến nghị)

Yêu cầu: đã cài Docker & Docker Compose.

```bash
docker compose up -d --build
```

Mặc định:
- **Mosquitto MQTT Broker**: `<server-ip>:1883`
- **Web Dashboard & API**: `http://<server-ip>:8000/`

> Nếu chỉ muốn chạy riêng Mosquitto trong Docker và chạy `uvicorn` trên máy host:
> ```bash
> docker compose up -d mosquitto
> cd server
> pip install -r requirements.txt
> uvicorn app:app --host 0.0.0.0 --port 8000
> ```

### Cách 2: Cài đặt trực tiếp bằng systemd (Ubuntu/Debian/ARM64 SBC)

Phù hợp khi chạy trên các máy chủ nhỏ (Odroid, Raspberry Pi, VPS) hoặc khi không dùng Docker:

```bash
# 1. Cài Mosquitto và FFmpeg (để xuất video H.264 phát được trên trình duyệt)
sudo apt-get update
sudo apt-get install -y mosquitto mosquitto-clients ffmpeg python3-venv

# 2. Cấu hình Mosquitto (MQTT 1883 + WebSocket 9001)
sudo tee /etc/mosquitto/conf.d/timelapse.conf <<'EOF'
listener 1883 0.0.0.0
protocol mqtt

listener 9001 127.0.0.1
protocol websockets

allow_anonymous true
max_packet_size 268435455
EOF
sudo systemctl enable --now mosquitto
sudo systemctl restart mosquitto

# 3. Cài đặt Timelapse Server vào /opt/timelapse
sudo mkdir -p /opt/timelapse/data
sudo cp server/app.py server/requirements.txt /opt/timelapse/
sudo python3 -m venv /opt/timelapse/.venv
sudo /opt/timelapse/.venv/bin/pip install -r /opt/timelapse/requirements.txt
# (Trên server headless có thể thay opencv-python bằng opencv-python-headless)
```

Tạo service systemd `/etc/systemd/system/timelapse-server.service` (có thể đổi cổng `--port 8000` sang cổng khác như `8090` nếu cổng `8000` đang dùng bởi ứng dụng khác):

```ini
[Unit]
Description=ESP-EYE Timelapse Server (FastAPI + MQTT Subscriber)
After=network-online.target mosquitto.service
Wants=network-online.target mosquitto.service

[Service]
Type=simple
WorkingDirectory=/opt/timelapse
Environment=TIMELAPSE_MQTT_ENABLED=true
Environment=TIMELAPSE_MQTT_BROKER=127.0.0.1
Environment=TIMELAPSE_MQTT_PORT=1883
Environment=TIMELAPSE_MQTT_TOPIC=timelapse/+/image
Environment=TIMELAPSE_DATA_DIR=/opt/timelapse/data
ExecStart=/opt/timelapse/.venv/bin/uvicorn app:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now timelapse-server
```

### Cách 3: Đưa ra Internet qua Cloudflare Tunnel (`wss://` + `https://`)

Cloudflare Tunnel không chuyển tiếp trực tiếp raw TCP cổng `1883` cho ESP32, nhưng hỗ trợ rất tốt **MQTT over WebSocket Secure (`wss://`)**:

1. Đảm bảo Mosquitto mở listener WebSocket cổng `9001` (`protocol websockets`).
2. Trong **Cloudflare Zero Trust Dashboard -> Networks -> Tunnels -> Published application routes**, thêm 2 route đều dùng **Type = `HTTP`**:
   - **Dashboard**: `tl.yourdomain.com` -> `http://localhost:8000` (hoặc cổng server đang chạy)
   - **MQTT WSS**: `mqtt.yourdomain.com` -> `http://localhost:9001`
3. Trên Web Config của ESP-EYE, nhập **Địa chỉ MQTT Broker** là `wss://mqtt.yourdomain.com` (để mặc định bật `Bỏ qua xác minh chứng chỉ MQTTS/TLS` để gửi kèm SNI mà không cần nạp root CA riêng).

---

## Biến môi trường của Server

| Biến môi trường | Mặc định | Mô tả |
|---|---|---|
| `TIMELAPSE_DATA_DIR` | `./server/data` | Thư mục lưu người dùng, token, ảnh, `metadata.jsonl` và video `.mp4` |
| `TIMELAPSE_ADMIN_USER` | `admin` | Tên đăng nhập tài khoản Admin khởi tạo mặc định |
| `TIMELAPSE_ADMIN_PASS` | `admin` | Mật khẩu tài khoản Admin khởi tạo mặc định |
| `TIMELAPSE_ALLOW_ANONYMOUS_UPLOAD` | `false` | Cho phép nhận ảnh không cần token thiết bị (chỉ dùng khi test) |
| `TIMELAPSE_MQTT_ENABLED` | `true` | Bật/tắt MQTT subscriber |
| `TIMELAPSE_MQTT_BROKER` | `localhost` | Địa chỉ MQTT broker mà server kết nối tới |
| `TIMELAPSE_MQTT_PORT` | `1883` | Cổng MQTT broker |
| `TIMELAPSE_MQTT_TOPIC` | `+/+/image` | Topic subscribe ảnh (khớp mọi `<prefix>/<device_id>/image`) |
| `TIMELAPSE_MQTT_USER` | `""` | Username kết nối MQTT broker (nếu có) |
| `TIMELAPSE_MQTT_PASS` | `""` | Password kết nối MQTT broker (nếu có) |
| `TIMELAPSE_AUTH_TOKEN` | `""` | Nếu đặt, yêu cầu token khớp trong payload MQTT (`token`) hoặc header HTTP `Authorization: Bearer <token>` |
| `TIMELAPSE_AUTH_USER` | `""` | Username cho HTTP Basic Auth (endpoint `/api/upload`) |
| `TIMELAPSE_AUTH_PASS` | `""` | Password cho HTTP Basic Auth (endpoint `/api/upload`) |
| `TIMELAPSE_AUTO_VIDEO_EVERY` | `0` | Tự động ghép video sau mỗi `N` ảnh (`0` = chỉ ghép thủ công) |
| `TIMELAPSE_AUTO_VIDEO_FPS` | `24` | FPS mặc định cho chế độ tự động ghép video |

---

## Build & Nạp Firmware ESP-EYE

Yêu cầu: [PlatformIO Core](https://platformio.org/) (`pio`).

```bash
# Build firmware
pio run -d firmware

# Nạp firmware qua USB
pio run -d firmware -t upload

# (Tùy chọn) Chỉ định cổng COM/tty cụ thể
pio run -d firmware -t upload --upload-port COM14

# Mở Serial Monitor 115200 baud
pio device monitor -d firmware -b 115200
```

---

## Hướng dẫn cấu hình ESP-EYE lần đầu

1. Cấp nguồn cho ESP-EYE. Ở lần chạy đầu tiên (hoặc sau khi nhấn giữ nút **GPIO15**), thiết bị phát WiFi tên **`ESP-EYE-Setup-XXXX`**.
2. Kết nối điện thoại hoặc máy tính vào WiFi trên và mở trình duyệt tới **`http://192.168.4.1/`**.
3. Trong giao diện web:
   - **1. Kết nối WiFi**: Bấm **Dò mạng WiFi**, chọn mạng của bạn, nhập mật khẩu và bấm **Kiểm tra kết nối WiFi** để xác nhận.
   - **2. Chu kỳ chụp & Deep Sleep**: Đặt thời gian giữa 2 lần wake-up (giây) và thời gian ổn định camera sau wake-up (tối thiểu **2000 ms**).
   - **3. Tham số Camera**: Chỉnh độ phân giải, chất lượng JPEG, độ sáng, lật ảnh... và bấm **Xem trước ảnh** để kiểm tra khung hình.
   - **4. Cấu hình MQTT Broker**: Nhập địa chỉ broker (`<server-ip>` với cổng `1883` trong LAN, hoặc `wss://mqtt.yourdomain.com` qua Cloudflare Tunnel), đặt `Device ID` và xác thực nếu có, rồi bấm **Test Gửi Ảnh MQTT**.
4. Bấm **Lưu & Bắt đầu Timelapse** — ESP-EYE sẽ khởi động lại và tự động chạy chu kỳ *Wake-up -> Warm-up (>= 2s) -> Chụp ảnh -> Gửi MQTT (retry 2s-4s-8s nếu lỗi) -> Deep Sleep*.
5. Để thay đổi cấu hình bất kỳ lúc nào: nhấn nút cạnh bên (**GPIO15**) khi thiết bị đang ngủ sâu (hoặc nhấn giữ ~1.5 giây khi thiết bị đang thức) để quay lại chế độ phát WiFi cấu hình.

---

## Giao thức MQTT & API Server

### Định dạng bản tin MQTT
- **Topic**: `<mqtt_topic>/<device_id>/image` (mặc định `timelapse/<device_id>/image`)
- **QoS**: `1`
- **Payload**: JSON metadata một dòng, theo sau bởi `\n` và dữ liệu nhị phân JPEG thô:
  ```text
  {"device_id":"esp-eye-D02150","timestamp":"2026-11-27T03:57:40Z","epoch":1795751860,"boot_count":1,"rssi":-52,"warmup_ms":2500,"firmware_version":"1.1.0"}\n<binary JPEG bytes>
  ```
  *(Server cũng hỗ trợ nhận payload JPEG thô trực tiếp nếu test bằng `mosquitto_pub -f image.jpg` và tự lấy `device_id` từ topic.)*

### Các endpoint HTTP chính trên Server
- `GET /` — Trang Dashboard Timelapse (xem ảnh, xóa ảnh, ghép & phát video MP4)
- `GET /manage` (alias `GET /admin`) — Trang riêng quản lý User (Admin), quản lý thiết bị theo từng user và thu hồi token thiết bị
- `GET /api/server/info` — Trạng thái MQTT và cấu hình xác thực của server
- `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/me`, `POST /api/auth/password` — Đăng nhập / đăng xuất / đổi mật khẩu web session
- `GET /api/users`, `POST /api/users`, `DELETE /api/users/{username}` — Admin xem, tạo và xóa user
- `POST /api/device/login` — Thiết bị ESP-EYE đăng nhập 1 lần để nhận token vĩnh viễn
- `GET /api/device-tokens`, `DELETE /api/device-tokens/{token_id}` — Xem và thu hồi token thiết bị
- `DELETE /api/devices/{device_id}` — Xóa thiết bị (gồm toàn bộ ảnh, video và token của thiết bị đó)
- `POST /api/upload` (và alias `POST /`) — Endpoint HTTP dự phòng nhận `multipart/form-data` (kèm `Authorization: Bearer <device_token>`)
- `GET /api/devices` — Danh sách thiết bị
- `GET /api/devices/{device_id}/frames?page=1&page_size=10` — Danh sách ảnh phân trang
- `DELETE /api/devices/{device_id}/frames/{filename}` — Xóa 1 ảnh
- `POST /api/devices/{device_id}/frames/delete` — Xóa nhiều ảnh hoặc xóa toàn bộ ảnh (`{"filenames": [...]}` hoặc `{"delete_all": true}`)
- `POST /api/devices/{device_id}/timelapse` — Ghép ảnh thành video MP4 (`{"fps": 24, "overlay_timestamp": true, "tz_offset_minutes": -420}`)
- `GET /api/devices/{device_id}/videos` — Danh sách video đã tạo
- `GET /api/devices/{device_id}/videos/{filename}` — Phát/tải video MP4
- `DELETE /api/devices/{device_id}/videos/{filename}` — Xóa video

---

## Kiểm thử tự động

```bash
python -m pytest server/tests -v
```
