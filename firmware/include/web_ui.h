#pragma once

#include <Arduino.h>

static const char INDEX_HTML[] PROGMEM = R"rawliteral(
<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ESP-EYE Timelapse Setup</title>
<style>
:root{--bg:#0f172a;--card:#1e293b;--border:#334155;--text:#f1f5f9;--muted:#94a3b8;--pri:#3b82f6;--pri2:#2563eb;--ok:#10b981;--warn:#f59e0b;--err:#ef4444;}
*{box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;}
body{margin:0;padding:16px;background:var(--bg);color:var(--text);line-height:1.45;}
.wrap{max-width:860px;margin:0 auto;}
h1{font-size:1.35rem;margin:0 0 4px;}
.sub{color:var(--muted);font-size:0.88rem;margin-bottom:16px;}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px;margin-bottom:14px;}
.card h2{font-size:1.05rem;margin:0 0 12px;border-bottom:1px solid var(--border);padding-bottom:8px;display:flex;justify-content:space-between;align-items:center;}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;}
label{display:block;font-size:0.82rem;color:var(--muted);margin-bottom:4px;}
input[type=text],input[type=password],input[type=number],input[type=url],select{width:100%;padding:8px 10px;border-radius:8px;border:1px solid var(--border);background:#0f172a;color:var(--text);font-size:0.92rem;}
input:focus,select:focus{outline:none;border-color:var(--pri);}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;}
button{cursor:pointer;border:0;border-radius:8px;padding:9px 14px;font-size:0.9rem;font-weight:600;color:#fff;background:var(--pri);transition:opacity .15s;}
button:hover{background:var(--pri2);}
button:disabled{opacity:.55;cursor:not-allowed;}
.btn-sec{background:#475569;} .btn-sec:hover{background:#334155;}
.btn-ok{background:var(--ok);} .btn-ok:hover{background:#059669;}
.btn-warn{background:var(--warn);color:#111;}
.checks{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:8px;margin-top:10px;}
.chk{display:flex;align-items:center;gap:6px;font-size:0.86rem;color:var(--text);cursor:pointer;}
.chk input{width:16px;height:16px;accent-color:var(--pri);}
.wifi-list{max-height:210px;overflow-y:auto;border:1px solid var(--border);border-radius:8px;margin-top:10px;display:none;}
.wifi-item{padding:8px 12px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;cursor:pointer;font-size:0.9rem;}
.wifi-item:last-child{border-bottom:none;}
.wifi-item:hover{background:#273549;}
.badge{font-size:0.75rem;padding:2px 7px;border-radius:99px;background:#334155;color:var(--muted);}
.status{padding:10px 12px;border-radius:8px;margin-top:10px;font-size:0.88rem;display:none;}
.status.ok{display:block;background:rgba(16,185,129,.15);border:1px solid var(--ok);color:#a7f3d0;}
.status.err{display:block;background:rgba(239,68,68,.15);border:1px solid var(--err);color:#fecaca;}
.status.info{display:block;background:rgba(59,130,246,.15);border:1px solid var(--pri);color:#bfdbfe;}
.preview-box{margin-top:10px;text-align:center;background:#0b1120;border:1px dashed var(--border);border-radius:10px;padding:10px;}
.preview-box img{max-width:100%;max-height:360px;border-radius:6px;display:none;margin:0 auto;}
.hint{font-size:0.78rem;color:var(--muted);margin-top:4px;}
.footer-actions{position:sticky;bottom:10px;background:rgba(15,23,42,.94);backdrop-filter:blur(6px);border:1px solid var(--border);border-radius:12px;padding:12px;display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap;}
</style>
</head>
<body>
<div class="wrap">
  <h1>ESP-EYE Timelapse Configuration</h1>
  <div class="sub" id="sysInfo">Đang tải thông tin thiết bị...</div>

  <!-- 1. WiFi -->
  <div class="card">
    <h2><span>1. Kết nối WiFi</span><button type="button" class="btn-sec" id="btnScan" onclick="scanWifi()">Dò mạng WiFi</button></h2>
    <div id="wifiList" class="wifi-list"></div>
    <div class="grid" style="margin-top:10px;">
      <div>
        <label for="wifi_ssid">Tên mạng WiFi (SSID)</label>
        <input type="text" id="wifi_ssid" placeholder="Chọn từ danh sách hoặc nhập SSID">
      </div>
      <div>
        <label for="wifi_pass">Mật khẩu WiFi</label>
        <input type="password" id="wifi_pass" placeholder="Mật khẩu WiFi">
      </div>
    </div>
    <div class="row" style="margin-top:10px;">
      <button type="button" class="btn-sec" onclick="testWifi()">Kiểm tra kết nối WiFi</button>
      <label class="chk" style="margin-left:8px;"><input type="checkbox" id="clear_wifi_pass"> Xóa mật khẩu WiFi</label>
    </div>
    <div id="wifiStatus" class="status"></div>
  </div>

  <!-- 2. Timing & Deep Sleep -->
  <div class="card">
    <h2>2. Chu kỳ chụp &amp; Tiết kiệm năng lượng</h2>
    <div class="grid">
      <div>
        <label for="interval_sec">Thời gian giữa 2 lần chụp (giây)</label>
        <input type="number" id="interval_sec" min="5" max="86400" value="60">
      </div>
      <div>
        <label for="warmup_ms">Thời gian ổn định camera (ms)</label>
        <input type="number" id="warmup_ms" min="2000" max="30000" step="100" value="2500">
      </div>
    </div>
    <div class="checks" style="grid-template-columns:1fr;">
      <label class="chk"><input type="checkbox" id="deep_sleep_enabled" checked> Ngủ sâu (Deep Sleep) giữa 2 chu kỳ chụp</label>
    </div>
  </div>

  <!-- 3. Camera Settings & Preview -->
  <div class="card">
    <h2><span>3. Tham số Camera (OV2640)</span><button type="button" class="btn-sec" onclick="previewCamera()">Xem trước ảnh</button></h2>
    <div class="grid">
      <div>
        <label for="framesize">Độ phân giải</label>
        <select id="framesize">
          <option value="13">UXGA (1600x1200)</option>
          <option value="12">SXGA (1280x1024)</option>
          <option value="10">XGA (1024x768)</option>
          <option value="9">SVGA (800x600)</option>
          <option value="8">VGA (640x480)</option>
          <option value="5">QVGA (320x240)</option>
        </select>
      </div>
      <div>
        <label for="quality">Chất lượng JPEG (4 = đẹp nhất, 63 = nén cao)</label>
        <input type="number" id="quality" min="4" max="63" value="12">
      </div>
      <div>
        <label for="brightness">Độ sáng (-2 đến 2)</label>
        <input type="number" id="brightness" min="-2" max="2" value="0">
      </div>
      <div>
        <label for="contrast">Độ tương phản (-2 đến 2)</label>
        <input type="number" id="contrast" min="-2" max="2" value="0">
      </div>
      <div>
        <label for="saturation">Độ bão hòa màu (-2 đến 2)</label>
        <input type="number" id="saturation" min="-2" max="2" value="0">
      </div>
      <div>
        <label for="ae_level">Bù phơi sáng AE Level (-2 đến 2)</label>
        <input type="number" id="ae_level" min="-2" max="2" value="0">
      </div>
      <div>
        <label for="wb_mode">Cân bằng trắng (WB Mode)</label>
        <select id="wb_mode">
          <option value="0">Auto</option>
          <option value="1">Sunny (Nắng)</option>
          <option value="2">Cloudy (Nhiều mây)</option>
          <option value="3">Office (Văn phòng)</option>
          <option value="4">Home (Trong nhà)</option>
        </select>
      </div>
      <div>
        <label for="special_effect">Hiệu ứng màu</label>
        <select id="special_effect">
          <option value="0">Bình thường</option>
          <option value="1">Âm bản (Negative)</option>
          <option value="2">Đen trắng (Grayscale)</option>
          <option value="3">Ám đỏ</option>
          <option value="4">Ám xanh lá</option>
          <option value="5">Ám xanh dương</option>
          <option value="6">Sepia</option>
        </select>
      </div>
      <div>
        <label for="gainceiling">Giới hạn Gain (0..6)</label>
        <select id="gainceiling">
          <option value="0">2X</option>
          <option value="1">4X</option>
          <option value="2">8X</option>
          <option value="3">16X</option>
          <option value="4">32X</option>
          <option value="5">64X</option>
          <option value="6">128X</option>
        </select>
      </div>
    </div>
    <div class="checks">
      <label class="chk"><input type="checkbox" id="awb" checked> Auto White Balance</label>
      <label class="chk"><input type="checkbox" id="aec" checked> Auto Exposure (AEC)</label>
      <label class="chk"><input type="checkbox" id="aec2" checked> AEC DSP</label>
      <label class="chk"><input type="checkbox" id="agc" checked> Auto Gain (AGC)</label>
      <label class="chk"><input type="checkbox" id="hmirror"> Lật ngang (H-Mirror)</label>
      <label class="chk"><input type="checkbox" id="vflip"> Lật dọc (V-Flip)</label>
      <label class="chk"><input type="checkbox" id="lenc" checked> Sửa méo ống kính</label>
      <label class="chk"><input type="checkbox" id="bpc"> Black Pixel Corr</label>
      <label class="chk"><input type="checkbox" id="wpc" checked> White Pixel Corr</label>
      <label class="chk"><input type="checkbox" id="raw_gma" checked> Raw Gamma</label>
    </div>
    <div class="preview-box">
      <img id="previewImg" alt="Camera preview">
    </div>
  </div>

  <!-- 4. User Account, Server & MQTT Broker -->
  <div class="card">
    <h2><span>4. Tài khoản người dùng &amp; Kết nối Server / MQTT</span><button type="button" class="btn-sec" onclick="testUpload()">Test Gửi Ảnh MQTT</button></h2>

    <div id="deviceAuthStatus" class="status info" style="display:block;margin-top:0;margin-bottom:12px;">Đang kiểm tra trạng thái đăng nhập...</div>

    <div class="grid">
      <div>
        <label for="server_url">URL Timelapse Server</label>
        <input type="url" id="server_url" placeholder="http://192.168.1.247:8000" autocapitalize="none" spellcheck="false">
      </div>
      <div>
        <label for="device_id">Device ID</label>
        <input type="text" id="device_id" placeholder="esp-eye-xxxxxx" autocapitalize="none" spellcheck="false">
      </div>
      <div>
        <label for="login_user">Tên đăng nhập</label>
        <input type="text" id="login_user" autocomplete="username" autocorrect="off" autocapitalize="none" spellcheck="false" placeholder="Tên đăng nhập">
      </div>
      <div>
        <label for="login_pass">Mật khẩu</label>
        <div class="row" style="flex-wrap:nowrap;gap:6px;">
          <input type="password" id="login_pass" autocomplete="current-password" placeholder="Mật khẩu">
          <button type="button" class="btn-sec" id="btnToggleLoginPass" aria-pressed="false" onclick="toggleLoginPass()" style="white-space:nowrap;">Hiện</button>
        </div>
      </div>
    </div>
    <div class="row" style="margin-top:10px;margin-bottom:14px;">
      <button type="button" class="btn-ok" id="btnDeviceLogin" onclick="deviceLogin(false)">Đăng nhập thiết bị</button>
      <button type="button" class="btn-warn" id="btnDeviceLogout" onclick="deviceLogout()" style="display:none;">Đăng xuất</button>
    </div>

    <div class="grid">
      <div>
        <label for="mqtt_broker">Địa chỉ MQTT Broker</label>
        <input type="text" id="mqtt_broker" placeholder="192.168.1.247">
      </div>
      <div>
        <label for="mqtt_port">Cổng MQTT</label>
        <input type="number" id="mqtt_port" min="1" max="65535" value="1883">
      </div>
      <div>
        <label for="mqtt_topic">Topic Prefix</label>
        <input type="text" id="mqtt_topic" placeholder="timelapse">
      </div>
      <div>
        <label for="auth_mode">Xác thực bổ sung MQTT Broker</label>
        <select id="auth_mode" onchange="toggleAuthFields()">
          <option value="0">Mặc định</option>
          <option value="1">Token thủ công</option>
          <option value="2">Username + Password (MQTT Broker)</option>
        </select>
      </div>
    </div>
    <div id="authTokenWrap" style="margin-top:10px;display:none;">
      <label for="auth_token">Token</label>
      <input type="password" id="auth_token" placeholder="Token">
    </div>
    <div id="authBasicWrap" class="grid" style="margin-top:10px;display:none;">
      <div>
        <label for="auth_user">MQTT Broker Username</label>
        <input type="text" id="auth_user" placeholder="username">
      </div>
      <div>
        <label for="auth_pass">MQTT Broker Password</label>
        <input type="password" id="auth_pass" placeholder="Mật khẩu">
      </div>
    </div>
    <div class="checks">
      <label class="chk"><input type="checkbox" id="allow_insecure_tls" checked> Bỏ qua xác minh chứng chỉ HTTPS/MQTTS/TLS</label>
    </div>
    <div id="uploadStatus" class="status"></div>
  </div>

  <div id="globalStatus" class="status"></div>

  <div class="footer-actions">
    <button type="button" class="btn-sec" onclick="saveConfig(false)">Chỉ lưu cấu hình</button>
    <button type="button" class="btn-ok" onclick="saveAndStart()">Lưu &amp; Bắt đầu Timelapse</button>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);

function showStatus(elId, type, msg) {
  const el = $(elId);
  el.className = 'status ' + type;
  el.textContent = msg;
}

let deviceTokenSet = false;

function toggleAuthFields() {
  const m = $('auth_mode').value;
  $('authTokenWrap').style.display = (m === '1') ? 'block' : 'none';
  $('authBasicWrap').style.display = (m === '2') ? 'grid' : 'none';
}

function toggleLoginPass() {
  const inp = $('login_pass');
  const btn = $('btnToggleLoginPass');
  const show = inp.type === 'password';
  inp.type = show ? 'text' : 'password';
  btn.setAttribute('aria-pressed', show ? 'true' : 'false');
  btn.textContent = show ? 'Ẩn' : 'Hiện';
}

function renderDeviceAuthUi(c) {
  deviceTokenSet = !!c.device_token_set;
  if (deviceTokenSet) {
    showStatus('deviceAuthStatus', 'ok', `Đã đăng nhập: "${c.device_user || '(user)'}"`);
    $('btnDeviceLogout').style.display = 'inline-block';
    if (c.device_user && !$('login_user').value) {
      $('login_user').value = c.device_user;
    }
  } else {
    showStatus('deviceAuthStatus', 'info', 'Chưa đăng nhập thiết bị.');
    $('btnDeviceLogout').style.display = 'none';
  }
}

async function loadConfig() {
  try {
    const r = await fetch('/api/config');
    const c = await r.json();
    $('sysInfo').textContent = `Device ID: ${c.device_id} | PSRAM: ${Math.round(c.psram_bytes/1024)} KB | FW v${c.firmware_version}`;
    $('wifi_ssid').value = c.wifi_ssid || '';
    $('server_url').value = c.server_url || '';
    $('device_id').value = c.device_id || '';
    if (c.device_user) $('login_user').value = c.device_user;
    renderDeviceAuthUi(c);

    $('mqtt_broker').value = c.mqtt_broker || '';
    $('mqtt_port').value = c.mqtt_port || 1883;
    $('mqtt_topic').value = c.mqtt_topic || 'timelapse';
    $('auth_mode').value = String(c.auth_mode ?? 0);
    $('auth_user').value = c.auth_user || '';
    $('allow_insecure_tls').checked = !!c.allow_insecure_tls;

    $('interval_sec').value = c.interval_sec || 60;
    $('warmup_ms').value = Math.max(2000, c.warmup_ms || 2500);
    $('deep_sleep_enabled').checked = (c.deep_sleep_enabled !== false);

    $('framesize').value = String(c.framesize ?? 13);
    $('quality').value = c.quality ?? 12;
    $('brightness').value = c.brightness ?? 0;
    $('contrast').value = c.contrast ?? 0;
    $('saturation').value = c.saturation ?? 0;
    $('ae_level').value = c.ae_level ?? 0;
    $('wb_mode').value = String(c.wb_mode ?? 0);
    $('special_effect').value = String(c.special_effect ?? 0);
    $('gainceiling').value = String(c.gainceiling ?? 2);

    ['awb','aec','aec2','agc','hmirror','vflip','lenc','bpc','wpc','raw_gma'].forEach(k => {
      $(k).checked = !!c[k];
    });
    toggleAuthFields();
  } catch (e) {
    showStatus('globalStatus', 'err', 'Không thể tải cấu hình: ' + e.message);
  }
}

async function scanWifi() {
  $('btnScan').disabled = true;
  $('btnScan').textContent = 'Đang quét...';
  const list = $('wifiList');
  list.style.display = 'none';
  try {
    const r = await fetch('/api/wifi/scan');
    const nets = await r.json();
    list.innerHTML = '';
    if (!nets.length) {
      list.innerHTML = '<div class="wifi-item">Không tìm thấy mạng WiFi nào.</div>';
    } else {
      nets.forEach(n => {
        const div = document.createElement('div');
        div.className = 'wifi-item';
        const lock = n.enc ? '🔒' : '🔓';
        div.innerHTML = `<span>${lock} <strong>${escapeHtml(n.ssid)}</strong></span><span class="badge">${n.rssi} dBm · CH ${n.channel}</span>`;
        div.onclick = () => { $('wifi_ssid').value = n.ssid; };
        list.appendChild(div);
      });
    }
    list.style.display = 'block';
  } catch (e) {
    showStatus('wifiStatus', 'err', 'Lỗi quét WiFi: ' + e.message);
  } finally {
    $('btnScan').disabled = false;
    $('btnScan').textContent = 'Dò mạng WiFi';
  }
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

function collectParams() {
  let warmup = parseInt($('warmup_ms').value || '2500', 10);
  if (isNaN(warmup) || warmup < 2000) {
    warmup = 2000;
    $('warmup_ms').value = '2000';
  }
  const p = new URLSearchParams();
  p.set('wifi_ssid', $('wifi_ssid').value.trim());
  p.set('wifi_pass', $('wifi_pass').value);
  p.set('clear_wifi_pass', $('clear_wifi_pass').checked ? '1' : '0');
  p.set('server_url', $('server_url').value.trim());
  p.set('device_id', $('device_id').value.trim());
  p.set('mqtt_broker', $('mqtt_broker').value.trim());
  p.set('mqtt_port', $('mqtt_port').value || '1883');
  p.set('mqtt_topic', $('mqtt_topic').value.trim() || 'timelapse');
  p.set('auth_mode', $('auth_mode').value);
  p.set('auth_token', $('auth_token').value);
  p.set('auth_user', $('auth_user').value.trim());
  p.set('auth_pass', $('auth_pass').value);
  p.set('allow_insecure_tls', $('allow_insecure_tls').checked ? '1' : '0');
  p.set('interval_sec', $('interval_sec').value);
  p.set('warmup_ms', String(warmup));
  p.set('deep_sleep_enabled', $('deep_sleep_enabled').checked ? '1' : '0');
  p.set('framesize', $('framesize').value);
  p.set('quality', $('quality').value);
  p.set('brightness', $('brightness').value);
  p.set('contrast', $('contrast').value);
  p.set('saturation', $('saturation').value);
  p.set('ae_level', $('ae_level').value);
  p.set('wb_mode', $('wb_mode').value);
  p.set('special_effect', $('special_effect').value);
  p.set('gainceiling', $('gainceiling').value);
  ['awb','aec','aec2','agc','hmirror','vflip','lenc','bpc','wpc','raw_gma'].forEach(k => {
    p.set(k, $(k).checked ? '1' : '0');
  });
  return p;
}

async function testWifi() {
  const ssid = $('wifi_ssid').value.trim();
  if (!ssid) { showStatus('wifiStatus', 'err', 'Vui lòng nhập hoặc chọn SSID.'); return; }
  showStatus('wifiStatus', 'info', 'Đang thử kết nối tới ' + ssid + ' ...');
  const p = new URLSearchParams();
  p.set('wifi_ssid', ssid);
  p.set('wifi_pass', $('wifi_pass').value);
  p.set('clear_wifi_pass', $('clear_wifi_pass').checked ? '1' : '0');
  try {
    const r = await fetch('/api/wifi/test', { method: 'POST', body: p });
    const d = await r.json();
    if (d.connected) {
      showStatus('wifiStatus', 'ok', `Kết nối thành công! IP: ${d.ip} (RSSI: ${d.rssi} dBm)`);
    } else {
      showStatus('wifiStatus', 'err', 'Không kết nối được WiFi: ' + (d.error || 'Timeout'));
    }
  } catch (e) {
    showStatus('wifiStatus', 'err', 'Lỗi kiểm tra WiFi: ' + e.message);
  }
}

function previewCamera() {
  const p = collectParams();
  p.set('_t', String(Date.now()));
  const img = $('previewImg');
  img.onload = () => {
    img.style.display = 'block';
  };
  img.src = '/api/preview?' + p.toString();
}

async function saveConfig(quiet) {
  const p = collectParams();
  try {
    const r = await fetch('/api/config', { method: 'POST', body: p });
    const d = await r.json();
    if (!r.ok || !d.ok) {
      showStatus('globalStatus', 'err', 'Lỗi lưu cấu hình: ' + (d.error || r.status));
      return false;
    }
    if (!quiet) {
      showStatus('globalStatus', 'ok', 'Đã lưu cấu hình vào bộ nhớ NVS.');
      await loadConfig();
    }
    return true;
  } catch (e) {
    showStatus('globalStatus', 'err', 'Lỗi kết nối: ' + e.message);
    return false;
  }
}

async function deviceLogin(silentIfAlreadySet) {
  const user = $('login_user').value.trim();
  const pass = $('login_pass').value;
  if (silentIfAlreadySet && deviceTokenSet && !pass) {
    return true;
  }
  if (!user || !pass) {
    showStatus('deviceAuthStatus', 'err', 'Vui lòng nhập Tên đăng nhập và Mật khẩu user để đăng nhập thiết bị.');
    return false;
  }
  if (!$('wifi_ssid').value.trim()) {
    showStatus('deviceAuthStatus', 'err', 'Vui lòng chọn/nhập mạng WiFi trước khi đăng nhập thiết bị.');
    return false;
  }
  const btn = $('btnDeviceLogin');
  btn.disabled = true;
  showStatus('deviceAuthStatus', 'info', 'Đang đăng nhập thiết bị...');
  const p = collectParams();
  p.set('username', user);
  p.set('password', pass);
  try {
    const r = await fetch('/api/device/login', { method: 'POST', body: p });
    const d = await r.json();
    if (d.ok) {
      $('login_pass').value = '';
      deviceTokenSet = true;
      showStatus('deviceAuthStatus', 'ok', `Đã đăng nhập: "${d.username}" (${d.device_id})`);
      $('btnDeviceLogout').style.display = 'inline-block';
      return true;
    } else {
      showStatus('deviceAuthStatus', 'err', 'Đăng nhập thất bại: ' + (d.error || 'Lỗi không xác định'));
      return false;
    }
  } catch (e) {
    showStatus('deviceAuthStatus', 'err', 'Lỗi kết nối khi đăng nhập: ' + e.message);
    return false;
  } finally {
    btn.disabled = false;
  }
}

async function deviceLogout() {
  try {
    const r = await fetch('/api/device/logout', { method: 'POST' });
    if (r.ok) {
      deviceTokenSet = false;
      $('login_pass').value = '';
      renderDeviceAuthUi({ device_token_set: false, device_user: '' });
    }
  } catch (e) {
    showStatus('deviceAuthStatus', 'err', 'Lỗi xóa token: ' + e.message);
  }
}

async function testUpload() {
  if (!await saveConfig(true)) return;
  if (!deviceTokenSet && $('login_user').value.trim() && $('login_pass').value) {
    if (!await deviceLogin(false)) return;
  }
  showStatus('uploadStatus', 'info', 'Đang kết nối WiFi (nếu cần), chụp ảnh và gửi thử qua MQTT...');
  try {
    const r = await fetch('/api/upload/test', { method: 'POST' });
    const d = await r.json();
    if (d.ok) {
      showStatus('uploadStatus', 'ok', `Gửi MQTT thành công! ${d.message}`);
    } else {
      showStatus('uploadStatus', 'err', `Gửi MQTT thất bại: ${d.message}`);
    }
  } catch (e) {
    showStatus('uploadStatus', 'err', 'Lỗi test MQTT: ' + e.message);
  }
}

async function saveAndStart() {
  if (!$('wifi_ssid').value.trim()) {
    showStatus('globalStatus', 'err', 'Vui lòng chọn/nhập tên mạng WiFi trước khi bắt đầu!');
    return;
  }
  if (!$('mqtt_broker').value.trim()) {
    showStatus('globalStatus', 'err', 'Vui lòng nhập địa chỉ MQTT Broker!');
    return;
  }
  if (!await saveConfig(true)) return;
  if (!deviceTokenSet || ($('login_user').value.trim() && $('login_pass').value)) {
    if ($('login_user').value.trim() && $('login_pass').value) {
      if (!await deviceLogin(false)) return;
    } else if (!deviceTokenSet && $('auth_mode').value === '0') {
      showStatus('globalStatus', 'err', 'Thiết bị chưa đăng nhập tài khoản user! Vui lòng nhập User + Mật khẩu ở mục 4.');
      return;
    }
  }
  const sec = parseInt($('interval_sec').value || '60', 10);
  const useDs = $('deep_sleep_enabled').checked && sec >= 10;
  showStatus('globalStatus', 'info',
    useDs ? 'Đang khởi động lại sang chế độ Timelapse Deep Sleep...'
          : 'Đang khởi động lại sang chế độ Timelapse tiết kiệm năng lượng (không Deep Sleep)...');
  try {
    await fetch('/api/start', { method: 'POST' });
    showStatus('globalStatus', 'ok', 'Thiết bị đang chuyển sang chế độ Timelapse. Nhấn giữ nút cạnh bên (GPIO15) để quay lại chế độ cài đặt.');
  } catch (e) {
    showStatus('globalStatus', 'ok', 'Thiết bị đã khởi động lại sang chế độ Timelapse.');
  }
}

loadConfig();
</script>
</body>
</html>
)rawliteral";
