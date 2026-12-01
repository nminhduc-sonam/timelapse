#include "web_portal.h"
#include "board_config.h"
#include "camera_ctrl.h"
#include "uploader.h"
#include "web_ui.h"

#include <DNSServer.h>
#include <HTTPClient.h>
#include <WebServer.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <time.h>

static WebServer s_server(80);
static DNSServer s_dnsServer;
static AppConfig* s_cfg = nullptr;
static bool s_shouldRestart = false;
static uint32_t s_restartAtMs = 0;

static void applyArgsToConfig(AppConfig& target, bool updateSecrets) {
    if (s_server.hasArg("wifi_ssid")) {
        target.wifi_ssid = s_server.arg("wifi_ssid");
        target.wifi_ssid.trim();
    }
    if (updateSecrets) {
        bool clearWifi = s_server.arg("clear_wifi_pass") == "1";
        if (clearWifi) {
            target.wifi_pass = "";
        } else if (s_server.hasArg("wifi_pass") && s_server.arg("wifi_pass").length() > 0) {
            target.wifi_pass = s_server.arg("wifi_pass");
        }
    }

    if (s_server.hasArg("device_id")) {
        String id = s_server.arg("device_id");
        id.trim();
        if (id.length() > 0) target.device_id = id;
    }
    if (s_server.hasArg("server_url")) {
        String su = s_server.arg("server_url");
        su.trim();
        while (su.endsWith("/")) su.remove(su.length() - 1);
        target.server_url = su;
    }
    if (s_server.hasArg("mqtt_broker")) {
        target.mqtt_broker = s_server.arg("mqtt_broker");
        target.mqtt_broker.trim();
    }
    if (s_server.hasArg("mqtt_port")) {
        int port = s_server.arg("mqtt_port").toInt();
        if (port > 0 && port <= 65535) target.mqtt_port = (uint16_t)port;
    }
    if (s_server.hasArg("mqtt_topic")) {
        String tp = s_server.arg("mqtt_topic");
        tp.trim();
        if (tp.length() > 0) target.mqtt_topic = tp;
    }
    if (s_server.hasArg("auth_mode")) {
        target.auth_mode = (uint8_t)s_server.arg("auth_mode").toInt();
    }
    if (updateSecrets) {
        if (s_server.hasArg("auth_token") && s_server.arg("auth_token").length() > 0) {
            target.auth_token = s_server.arg("auth_token");
        }
        if (s_server.hasArg("auth_user")) {
            target.auth_user = s_server.arg("auth_user");
            target.auth_user.trim();
        }
        if (s_server.hasArg("auth_pass") && s_server.arg("auth_pass").length() > 0) {
            target.auth_pass = s_server.arg("auth_pass");
        }
    }
    if (s_server.hasArg("allow_insecure_tls")) {
        target.allow_insecure_tls = s_server.arg("allow_insecure_tls") == "1";
    }

    if (s_server.hasArg("interval_sec")) {
        target.interval_sec = (uint32_t)s_server.arg("interval_sec").toInt();
        if (target.interval_sec < MIN_INTERVAL_SEC) target.interval_sec = MIN_INTERVAL_SEC;
        if (target.interval_sec > MAX_INTERVAL_SEC) target.interval_sec = MAX_INTERVAL_SEC;
    }
    if (s_server.hasArg("warmup_ms")) {
        target.warmup_ms = (uint32_t)s_server.arg("warmup_ms").toInt();
        if (target.warmup_ms < MIN_WARMUP_MS) target.warmup_ms = MIN_WARMUP_MS;
        if (target.warmup_ms > MAX_WARMUP_MS) target.warmup_ms = MAX_WARMUP_MS;
    }
    if (s_server.hasArg("deep_sleep_enabled")) {
        target.deep_sleep_enabled = s_server.arg("deep_sleep_enabled") == "1";
    }

    if (s_server.hasArg("framesize")) target.framesize = (uint8_t)s_server.arg("framesize").toInt();
    if (s_server.hasArg("quality")) target.quality = (int8_t)s_server.arg("quality").toInt();
    if (s_server.hasArg("brightness")) target.brightness = (int8_t)s_server.arg("brightness").toInt();
    if (s_server.hasArg("contrast")) target.contrast = (int8_t)s_server.arg("contrast").toInt();
    if (s_server.hasArg("saturation")) target.saturation = (int8_t)s_server.arg("saturation").toInt();
    if (s_server.hasArg("special_effect")) target.special_effect = (int8_t)s_server.arg("special_effect").toInt();
    if (s_server.hasArg("wb_mode")) target.wb_mode = (uint8_t)s_server.arg("wb_mode").toInt();
    if (s_server.hasArg("ae_level")) target.ae_level = (int8_t)s_server.arg("ae_level").toInt();
    if (s_server.hasArg("gainceiling")) target.gainceiling = (uint8_t)s_server.arg("gainceiling").toInt();

    if (s_server.hasArg("awb")) target.awb = s_server.arg("awb") == "1";
    if (s_server.hasArg("aec")) target.aec = s_server.arg("aec") == "1";
    if (s_server.hasArg("aec2")) target.aec2 = s_server.arg("aec2") == "1";
    if (s_server.hasArg("agc")) target.agc = s_server.arg("agc") == "1";
    if (s_server.hasArg("hmirror")) target.hmirror = s_server.arg("hmirror") == "1";
    if (s_server.hasArg("vflip")) target.vflip = s_server.arg("vflip") == "1";
    if (s_server.hasArg("lenc")) target.lenc = s_server.arg("lenc") == "1";
    if (s_server.hasArg("bpc")) target.bpc = s_server.arg("bpc") == "1";
    if (s_server.hasArg("wpc")) target.wpc = s_server.arg("wpc") == "1";
    if (s_server.hasArg("raw_gma")) target.raw_gma = s_server.arg("raw_gma") == "1";
}

static void handleRoot() {
    s_server.send_P(200, "text/html", INDEX_HTML);
}

static void handleGetConfig() {
    s_server.send(200, "application/json", configToJson(*s_cfg));
}

static void handlePostConfig() {
    applyArgsToConfig(*s_cfg, true);
    configSave(*s_cfg);
    configLoad(*s_cfg);
    cameraApplyConfig(*s_cfg);
    s_server.send(200, "application/json", "{\"ok\":true}");
}

static void handleWifiScan() {
    int n = WiFi.scanNetworks(false, false);
    String out = "[";
    bool first = true;
    for (int i = 0; i < n; ++i) {
        String ssid = WiFi.SSID(i);
        if (ssid.length() == 0) continue;

        // Keep strongest signal per SSID
        bool duplicate = false;
        for (int j = 0; j < i; ++j) {
            if (WiFi.SSID(j) == ssid && WiFi.RSSI(j) >= WiFi.RSSI(i)) {
                duplicate = true;
                break;
            }
        }
        if (duplicate) continue;

        if (!first) out += ",";
        first = false;
        out += "{\"ssid\":\"" + jsonEscape(ssid) + "\",";
        out += "\"rssi\":" + String(WiFi.RSSI(i)) + ",";
        out += "\"channel\":" + String(WiFi.channel(i)) + ",";
        out += "\"enc\":" + String(WiFi.encryptionType(i) != WIFI_AUTH_OPEN ? "true" : "false") + "}";
    }
    out += "]";
    WiFi.scanDelete();
    s_server.send(200, "application/json", out);
}

static bool connectStaAlongsideAp(const String& ssid, const String& pass, uint32_t timeoutMs) {
    if (ssid.length() == 0) return false;
    WiFi.disconnect(false);
    delay(100);
    if (pass.length() > 0) {
        WiFi.begin(ssid.c_str(), pass.c_str());
    } else {
        WiFi.begin(ssid.c_str());
    }
    uint32_t start = millis();
    while (WiFi.status() != WL_CONNECTED && (millis() - start) < timeoutMs) {
        delay(200);
    }
    return WiFi.status() == WL_CONNECTED;
}

static void handleWifiTest() {
    String ssid = s_server.arg("wifi_ssid");
    ssid.trim();
    String pass = s_server.arg("wifi_pass");
    bool clearPass = s_server.arg("clear_wifi_pass") == "1";

    if (!clearPass && pass.length() == 0 && ssid == s_cfg->wifi_ssid) {
        pass = s_cfg->wifi_pass;
    }

    bool ok = connectStaAlongsideAp(ssid, pass, 12000);
    String out = "{";
    out += "\"connected\":" + String(ok ? "true" : "false");
    if (ok) {
        out += ",\"ip\":\"" + WiFi.localIP().toString() + "\"";
        out += ",\"rssi\":" + String(WiFi.RSSI());
    } else {
        out += ",\"error\":\"Connection timeout or wrong password\"";
    }
    out += "}";
    s_server.send(200, "application/json", out);
}

static void handlePreview() {
    AppConfig previewCfg = *s_cfg;
    applyArgsToConfig(previewCfg, false);
    cameraApplyConfig(previewCfg);
    delay(250);
    camera_fb_t* fb = cameraCaptureFresh();
    if (!fb) {
        s_server.send(500, "text/plain", "Camera capture failed");
        return;
    }
    s_server.sendHeader("Cache-Control", "no-store");
    s_server.setContentLength(fb->len);
    s_server.send(200, "image/jpeg", "");
    s_server.sendContent((const char*)fb->buf, fb->len);
    cameraReturnFrame(fb);
    cameraApplyConfig(*s_cfg);
}

static void handleUploadTest() {
    if (WiFi.status() != WL_CONNECTED) {
        if (!connectStaAlongsideAp(s_cfg->wifi_ssid, s_cfg->wifi_pass, 12000)) {
            s_server.send(200, "application/json",
                          "{\"ok\":false,\"http_status\":0,\"message\":\"WiFi STA not connected\"}");
            return;
        }
    }

    if (time(nullptr) < 1700000000) {
        configTime(0, 0, "pool.ntp.org", "time.google.com", "time.nist.gov");
        uint32_t ntpStart = millis();
        while (time(nullptr) < 1700000000 && (millis() - ntpStart) < NTP_SYNC_TIMEOUT_MS) {
            delay(100);
        }
    }

    cameraApplyConfig(*s_cfg);
    uint32_t waitMs = s_cfg->warmup_ms;
    uint32_t start = millis();
    while (millis() - start < waitMs) {
        cameraFlushFrame();
        delay(200);
    }

    camera_fb_t* fb = cameraCaptureFresh();
    if (!fb) {
        s_server.send(200, "application/json",
                      "{\"ok\":false,\"http_status\":0,\"message\":\"Camera capture failed\"}");
        return;
    }

    time_t now = time(nullptr);
    String tsIso = "test-" + String((unsigned long)millis());
    if (now >= 1700000000) {
        struct tm tmUtc;
        gmtime_r(&now, &tmUtc);
        char buf[32];
        strftime(buf, sizeof(buf), "%Y-%m-%dT%H:%M:%SZ", &tmUtc);
        tsIso = String(buf);
    }

    UploadResult res = uploadImageOnce(*s_cfg, fb, tsIso, (uint64_t)(now > 0 ? now : 0), 0, WiFi.RSSI());
    cameraReturnFrame(fb);

    String out = "{";
    out += "\"ok\":" + String(res.success ? "true" : "false") + ",";
    out += "\"http_status\":" + String(res.http_status) + ",";
    out += "\"message\":\"" + jsonEscape(res.message) + "\"";
    out += "}";
    s_server.send(200, "application/json", out);
}

static String resolveEffectiveServerUrl(const AppConfig& cfg) {
    String url = cfg.server_url;
    url.trim();
    while (url.endsWith("/")) url.remove(url.length() - 1);
    if (url.length() > 0) {
        if (url.indexOf("://") < 0) {
            url = "http://" + url;
        }
        return url;
    }

    String broker = cfg.mqtt_broker;
    broker.trim();
    if (broker.length() == 0) return "";
    if (broker.startsWith("wss://") || broker.startsWith("mqtts://")) {
        return "";
    }
    if (broker.startsWith("mqtt://")) broker = broker.substring(7);
    else if (broker.startsWith("ws://")) broker = broker.substring(5);
    int slashIdx = broker.indexOf('/');
    if (slashIdx >= 0) broker = broker.substring(0, slashIdx);
    int colonIdx = broker.indexOf(':');
    if (colonIdx > 0) broker = broker.substring(0, colonIdx);
    if (broker.length() == 0) return "";
    return "http://" + broker + ":" + String(DEFAULT_SERVER_PORT);
}

static String extractJsonStringField(const String& json, const char* key) {
    String pattern = String("\"") + key + "\"";
    int keyIdx = json.indexOf(pattern);
    if (keyIdx < 0) return "";
    int colonIdx = json.indexOf(':', keyIdx + pattern.length());
    if (colonIdx < 0) return "";
    int pos = colonIdx + 1;
    while (pos < (int)json.length() && (json.charAt(pos) == ' ' || json.charAt(pos) == '\t')) {
        pos++;
    }
    if (pos >= (int)json.length() || json.charAt(pos) != '"') return "";
    pos++;
    String out;
    while (pos < (int)json.length()) {
        char c = json.charAt(pos++);
        if (c == '\\' && pos < (int)json.length()) {
            char next = json.charAt(pos++);
            if (next == 'n') out += '\n';
            else if (next == 'r') out += '\r';
            else if (next == 't') out += '\t';
            else out += next;
        } else if (c == '"') {
            return out;
        } else {
            out += c;
        }
    }
    return "";
}

static void handleDeviceLogin() {
    applyArgsToConfig(*s_cfg, true);

    String username = s_server.arg("username");
    username.trim();
    String password = s_server.arg("password");

    if (username.length() == 0 || password.length() == 0) {
        s_server.send(400, "application/json",
                      "{\"ok\":false,\"error\":\"Vui long nhap ten dang nhap va mat khau\"}");
        return;
    }

    String baseUrl = resolveEffectiveServerUrl(*s_cfg);
    if (baseUrl.length() == 0) {
        s_server.send(400, "application/json",
                      "{\"ok\":false,\"error\":\"Vui long nhap URL Timelapse Server (VD: http://192.168.1.247:8000 hoac https://tl.yourdomain.com)\"}");
        return;
    }

    if (WiFi.status() != WL_CONNECTED) {
        if (!connectStaAlongsideAp(s_cfg->wifi_ssid, s_cfg->wifi_pass, 12000)) {
            s_server.send(200, "application/json",
                          "{\"ok\":false,\"error\":\"Khong ket noi duoc WiFi STA de dang nhap server\"}");
            return;
        }
    }

    String loginUrl = baseUrl + "/api/device/login";
    String reqBody = "{\"username\":\"" + jsonEscape(username) +
                     "\",\"password\":\"" + jsonEscape(password) +
                     "\",\"device_id\":\"" + jsonEscape(s_cfg->device_id) + "\"}";

    HTTPClient http;
    WiFiClient plainClient;
    WiFiClientSecure tlsClient;
    bool began = false;
    if (loginUrl.startsWith("https://")) {
        if (s_cfg->allow_insecure_tls) {
            tlsClient.setInsecure();
        }
        began = http.begin(tlsClient, loginUrl);
    } else {
        began = http.begin(plainClient, loginUrl);
    }

    if (!began) {
        s_server.send(200, "application/json",
                      "{\"ok\":false,\"error\":\"URL Timelapse Server khong hop le\"}");
        return;
    }

    http.setTimeout(HTTP_TIMEOUT_MS);
    http.addHeader("Content-Type", "application/json");
    int code = http.POST(reqBody);
    String respBody = http.getString();
    http.end();

    if (code == 200) {
        String tok = extractJsonStringField(respBody, "token");
        String respUser = extractJsonStringField(respBody, "username");
        String respDev = extractJsonStringField(respBody, "device_id");
        if (tok.length() == 0) {
            s_server.send(200, "application/json",
                          "{\"ok\":false,\"error\":\"Server khong tra ve token hop le\"}");
            return;
        }
        s_cfg->device_user = respUser.length() > 0 ? respUser : username;
        s_cfg->device_token = tok;
        if (respDev.length() > 0) s_cfg->device_id = respDev;
        configSave(*s_cfg);
        configLoad(*s_cfg);

        String out = "{\"ok\":true,\"username\":\"" + jsonEscape(s_cfg->device_user) +
                     "\",\"device_id\":\"" + jsonEscape(s_cfg->device_id) + "\"}";
        s_server.send(200, "application/json", out);
        return;
    }

    String detail = extractJsonStringField(respBody, "detail");
    if (detail.length() == 0) {
        detail = (code <= 0)
                     ? ("Khong ket noi duoc server (" + http.errorToString(code) + ")")
                     : ("HTTP " + String(code));
    }
    String out = "{\"ok\":false,\"http_status\":" + String(code) +
                 ",\"error\":\"" + jsonEscape(detail) + "\"}";
    s_server.send(200, "application/json", out);
}

static void handleDeviceLogout() {
    s_cfg->device_user = "";
    s_cfg->device_token = "";
    configSave(*s_cfg);
    s_server.send(200, "application/json", "{\"ok\":true}");
}

static void handleStart() {
    s_cfg->wifi_configured = true;
    s_cfg->force_ap = false;
    configSave(*s_cfg);
    s_server.send(200, "application/json", "{\"ok\":true}");
    s_shouldRestart = true;
    s_restartAtMs = millis() + 800;
}

static void handleNotFound() {
    // Captive portal redirect to setup page
    s_server.sendHeader("Location", String("http://") + WiFi.softAPIP().toString() + "/", true);
    s_server.send(302, "text/plain", "");
}

void runConfigPortal(AppConfig& cfg) {
    s_cfg = &cfg;
    s_shouldRestart = false;

    if (!cameraInit(cfg)) {
        Serial.println("[PORTAL] Warning: camera init failed in portal mode");
    }

    WiFi.mode(WIFI_AP_STA);
    IPAddress apIp(AP_IP_ADDR);
    IPAddress subnet(AP_SUBNET_MASK);
    WiFi.softAPConfig(apIp, apIp, subnet);

    uint64_t mac = ESP.getEfuseMac();
    char apSsid[32];
    snprintf(apSsid, sizeof(apSsid), "%s%02X%02X",
             AP_SSID_PREFIX,
             (uint8_t)((mac >> 32) & 0xFF),
             (uint8_t)((mac >> 40) & 0xFF));

    if (strlen(AP_PASSWORD) > 0) {
        WiFi.softAP(apSsid, AP_PASSWORD);
    } else {
        WiFi.softAP(apSsid);
    }

    s_dnsServer.start(53, "*", apIp);

    s_server.on("/", HTTP_GET, handleRoot);
    s_server.on("/api/config", HTTP_GET, handleGetConfig);
    s_server.on("/api/config", HTTP_POST, handlePostConfig);
    s_server.on("/api/wifi/scan", HTTP_GET, handleWifiScan);
    s_server.on("/api/wifi/test", HTTP_POST, handleWifiTest);
    s_server.on("/api/preview", HTTP_GET, handlePreview);
    s_server.on("/api/upload/test", HTTP_POST, handleUploadTest);
    s_server.on("/api/device/login", HTTP_POST, handleDeviceLogin);
    s_server.on("/api/device/logout", HTTP_POST, handleDeviceLogout);
    s_server.on("/api/start", HTTP_POST, handleStart);
    s_server.onNotFound(handleNotFound);
    s_server.begin();

    Serial.printf("[PORTAL] AP started: SSID=%s, URL=http://%s/\n",
                  apSsid, WiFi.softAPIP().toString().c_str());

    uint32_t lastBlink = 0;
    bool ledState = false;
    while (true) {
        s_dnsServer.processNextRequest();
        s_server.handleClient();

        if (millis() - lastBlink >= 400) {
            lastBlink = millis();
            ledState = !ledState;
            digitalWrite(LED_RED_GPIO, ledState ? HIGH : LOW);
        }

        if (s_shouldRestart && millis() >= s_restartAtMs) {
            Serial.println("[PORTAL] Rebooting into Timelapse mode...");
            cameraDeinit();
            WiFi.softAPdisconnect(true);
            WiFi.disconnect(true);
            delay(200);
            ESP.restart();
        }
        delay(5);
    }
}
