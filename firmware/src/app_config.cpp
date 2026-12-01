#include "app_config.h"
#include "board_config.h"
#include "esp_camera.h"
#include <Preferences.h>

static const char* NVS_NAMESPACE = "timelapse";

String configDefaultDeviceId() {
    uint64_t mac = ESP.getEfuseMac();
    char buf[24];
    snprintf(buf, sizeof(buf), "esp-eye-%02X%02X%02X",
             (uint8_t)((mac >> 24) & 0xFF),
             (uint8_t)((mac >> 32) & 0xFF),
             (uint8_t)((mac >> 40) & 0xFF));
    return String(buf);
}

static void enforceLimits(AppConfig& cfg) {
    if (cfg.device_id.length() == 0) {
        cfg.device_id = configDefaultDeviceId();
    }
    if (cfg.mqtt_port == 0) {
        cfg.mqtt_port = DEFAULT_MQTT_PORT;
    }
    if (cfg.mqtt_topic.length() == 0) {
        cfg.mqtt_topic = DEFAULT_MQTT_TOPIC;
    }
    while (cfg.mqtt_topic.endsWith("/")) {
        cfg.mqtt_topic.remove(cfg.mqtt_topic.length() - 1);
    }
    if (cfg.mqtt_topic.length() == 0) {
        cfg.mqtt_topic = DEFAULT_MQTT_TOPIC;
    }

    if (cfg.interval_sec < MIN_INTERVAL_SEC) cfg.interval_sec = MIN_INTERVAL_SEC;
    if (cfg.interval_sec > MAX_INTERVAL_SEC) cfg.interval_sec = MAX_INTERVAL_SEC;

    // Requirement 5: minimum 2 seconds (2000 ms) warmup before capturing
    if (cfg.warmup_ms < MIN_WARMUP_MS) cfg.warmup_ms = MIN_WARMUP_MS;
    if (cfg.warmup_ms > MAX_WARMUP_MS) cfg.warmup_ms = MAX_WARMUP_MS;

    if (cfg.auth_mode > AUTH_BASIC) cfg.auth_mode = AUTH_NONE;

    if (cfg.quality < 4) cfg.quality = 4;
    if (cfg.quality > 63) cfg.quality = 63;
    cfg.brightness = constrain(cfg.brightness, (int8_t)-2, (int8_t)2);
    cfg.contrast = constrain(cfg.contrast, (int8_t)-2, (int8_t)2);
    cfg.saturation = constrain(cfg.saturation, (int8_t)-2, (int8_t)2);
    cfg.special_effect = constrain(cfg.special_effect, (int8_t)0, (int8_t)6);
    if (cfg.wb_mode > 4) cfg.wb_mode = 0;
    cfg.ae_level = constrain(cfg.ae_level, (int8_t)-2, (int8_t)2);
    if (cfg.gainceiling > 6) cfg.gainceiling = 6;
}

void configLoad(AppConfig& cfg) {
    Preferences prefs;
    prefs.begin(NVS_NAMESPACE, true);

    cfg.wifi_ssid = prefs.getString("wifi_ssid", "");
    cfg.wifi_pass = prefs.getString("wifi_pass", "");
    cfg.wifi_configured = prefs.getBool("wifi_cfg", false);
    cfg.force_ap = prefs.getBool("force_ap", false);

    cfg.device_id = prefs.getString("device_id", configDefaultDeviceId());
    cfg.server_url = prefs.getString("server_url", "");
    cfg.device_user = prefs.getString("dev_user", "");
    cfg.device_token = prefs.getString("dev_token", "");

    cfg.mqtt_broker = prefs.getString("mqtt_broker", "");
    cfg.mqtt_port = prefs.getUShort("mqtt_port", DEFAULT_MQTT_PORT);
    cfg.mqtt_topic = prefs.getString("mqtt_topic", DEFAULT_MQTT_TOPIC);
    cfg.auth_mode = prefs.getUChar("auth_mode", AUTH_NONE);
    cfg.auth_token = prefs.getString("auth_tok", "");
    cfg.auth_user = prefs.getString("auth_usr", "");
    cfg.auth_pass = prefs.getString("auth_pwd", "");
    cfg.allow_insecure_tls = prefs.getBool("insecure_tls", true);

    cfg.interval_sec = prefs.getUInt("interval_s", DEFAULT_INTERVAL_SEC);
    cfg.warmup_ms = prefs.getUInt("warmup_ms", DEFAULT_WARMUP_MS);
    cfg.deep_sleep_enabled = prefs.getBool("deep_sleep", true);

    cfg.framesize = prefs.getUChar("framesize", FRAMESIZE_UXGA);
    cfg.quality = prefs.getChar("quality", 12);
    cfg.brightness = prefs.getChar("bright", 0);
    cfg.contrast = prefs.getChar("contrast", 0);
    cfg.saturation = prefs.getChar("sat", 0);
    cfg.special_effect = prefs.getChar("effect", 0);
    cfg.wb_mode = prefs.getUChar("wb_mode", 0);
    cfg.awb = prefs.getBool("awb", true);
    cfg.aec = prefs.getBool("aec", true);
    cfg.aec2 = prefs.getBool("aec2", true);
    cfg.ae_level = prefs.getChar("ae_lvl", 0);
    cfg.agc = prefs.getBool("agc", true);
    cfg.gainceiling = prefs.getUChar("gainceil", 2);
    cfg.hmirror = prefs.getBool("hmirror", false);
    cfg.vflip = prefs.getBool("vflip", false);
    cfg.lenc = prefs.getBool("lenc", true);
    cfg.bpc = prefs.getBool("bpc", false);
    cfg.wpc = prefs.getBool("wpc", true);
    cfg.raw_gma = prefs.getBool("raw_gma", true);

    prefs.end();
    enforceLimits(cfg);
}

void configSave(const AppConfig& inputCfg) {
    AppConfig cfg = inputCfg;
    enforceLimits(cfg);

    Preferences prefs;
    prefs.begin(NVS_NAMESPACE, false);

    prefs.putString("wifi_ssid", cfg.wifi_ssid);
    prefs.putString("wifi_pass", cfg.wifi_pass);
    prefs.putBool("wifi_cfg", cfg.wifi_configured);
    prefs.putBool("force_ap", cfg.force_ap);

    prefs.putString("device_id", cfg.device_id);
    prefs.putString("server_url", cfg.server_url);
    prefs.putString("dev_user", cfg.device_user);
    prefs.putString("dev_token", cfg.device_token);

    prefs.putString("mqtt_broker", cfg.mqtt_broker);
    prefs.putUShort("mqtt_port", cfg.mqtt_port);
    prefs.putString("mqtt_topic", cfg.mqtt_topic);
    prefs.putUChar("auth_mode", cfg.auth_mode);
    prefs.putString("auth_tok", cfg.auth_token);
    prefs.putString("auth_usr", cfg.auth_user);
    prefs.putString("auth_pwd", cfg.auth_pass);
    prefs.putBool("insecure_tls", cfg.allow_insecure_tls);

    prefs.putUInt("interval_s", cfg.interval_sec);
    prefs.putUInt("warmup_ms", cfg.warmup_ms);
    prefs.putBool("deep_sleep", cfg.deep_sleep_enabled);

    prefs.putUChar("framesize", cfg.framesize);
    prefs.putChar("quality", cfg.quality);
    prefs.putChar("bright", cfg.brightness);
    prefs.putChar("contrast", cfg.contrast);
    prefs.putChar("sat", cfg.saturation);
    prefs.putChar("effect", cfg.special_effect);
    prefs.putUChar("wb_mode", cfg.wb_mode);
    prefs.putBool("awb", cfg.awb);
    prefs.putBool("aec", cfg.aec);
    prefs.putBool("aec2", cfg.aec2);
    prefs.putChar("ae_lvl", cfg.ae_level);
    prefs.putBool("agc", cfg.agc);
    prefs.putUChar("gainceil", cfg.gainceiling);
    prefs.putBool("hmirror", cfg.hmirror);
    prefs.putBool("vflip", cfg.vflip);
    prefs.putBool("lenc", cfg.lenc);
    prefs.putBool("bpc", cfg.bpc);
    prefs.putBool("wpc", cfg.wpc);
    prefs.putBool("raw_gma", cfg.raw_gma);

    prefs.end();
}

void configSetForceAp(bool force_ap) {
    Preferences prefs;
    prefs.begin(NVS_NAMESPACE, false);
    prefs.putBool("force_ap", force_ap);
    prefs.end();
}

String jsonEscape(const String& input) {
    String out;
    out.reserve(input.length() + 8);
    for (size_t i = 0; i < input.length(); ++i) {
        char c = input.charAt(i);
        switch (c) {
            case '"':  out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if ((uint8_t)c < 0x20) {
                    char buf[8];
                    snprintf(buf, sizeof(buf), "\\u%04x", (uint8_t)c);
                    out += buf;
                } else {
                    out += c;
                }
        }
    }
    return out;
}

String configToJson(const AppConfig& cfg) {
    String j = "{";
    j += "\"wifi_ssid\":\"" + jsonEscape(cfg.wifi_ssid) + "\",";
    j += "\"wifi_pass_set\":" + String(cfg.wifi_pass.length() > 0 ? "true" : "false") + ",";
    j += "\"wifi_configured\":" + String(cfg.wifi_configured ? "true" : "false") + ",";
    j += "\"force_ap\":" + String(cfg.force_ap ? "true" : "false") + ",";
    j += "\"device_id\":\"" + jsonEscape(cfg.device_id) + "\",";
    j += "\"server_url\":\"" + jsonEscape(cfg.server_url) + "\",";
    j += "\"device_user\":\"" + jsonEscape(cfg.device_user) + "\",";
    j += "\"device_token_set\":" + String(cfg.device_token.length() > 0 ? "true" : "false") + ",";
    j += "\"mqtt_broker\":\"" + jsonEscape(cfg.mqtt_broker) + "\",";
    j += "\"mqtt_port\":" + String(cfg.mqtt_port) + ",";
    j += "\"mqtt_topic\":\"" + jsonEscape(cfg.mqtt_topic) + "\",";
    j += "\"auth_mode\":" + String(cfg.auth_mode) + ",";
    j += "\"auth_token_set\":" + String(cfg.auth_token.length() > 0 ? "true" : "false") + ",";
    j += "\"auth_user\":\"" + jsonEscape(cfg.auth_user) + "\",";
    j += "\"auth_pass_set\":" + String(cfg.auth_pass.length() > 0 ? "true" : "false") + ",";
    j += "\"allow_insecure_tls\":" + String(cfg.allow_insecure_tls ? "true" : "false") + ",";
    j += "\"interval_sec\":" + String(cfg.interval_sec) + ",";
    j += "\"warmup_ms\":" + String(cfg.warmup_ms) + ",";
    j += "\"deep_sleep_enabled\":" + String(cfg.deep_sleep_enabled ? "true" : "false") + ",";
    j += "\"framesize\":" + String(cfg.framesize) + ",";
    j += "\"quality\":" + String(cfg.quality) + ",";
    j += "\"brightness\":" + String(cfg.brightness) + ",";
    j += "\"contrast\":" + String(cfg.contrast) + ",";
    j += "\"saturation\":" + String(cfg.saturation) + ",";
    j += "\"special_effect\":" + String(cfg.special_effect) + ",";
    j += "\"wb_mode\":" + String(cfg.wb_mode) + ",";
    j += "\"awb\":" + String(cfg.awb ? "true" : "false") + ",";
    j += "\"aec\":" + String(cfg.aec ? "true" : "false") + ",";
    j += "\"aec2\":" + String(cfg.aec2 ? "true" : "false") + ",";
    j += "\"ae_level\":" + String(cfg.ae_level) + ",";
    j += "\"agc\":" + String(cfg.agc ? "true" : "false") + ",";
    j += "\"gainceiling\":" + String(cfg.gainceiling) + ",";
    j += "\"hmirror\":" + String(cfg.hmirror ? "true" : "false") + ",";
    j += "\"vflip\":" + String(cfg.vflip ? "true" : "false") + ",";
    j += "\"lenc\":" + String(cfg.lenc ? "true" : "false") + ",";
    j += "\"bpc\":" + String(cfg.bpc ? "true" : "false") + ",";
    j += "\"wpc\":" + String(cfg.wpc ? "true" : "false") + ",";
    j += "\"raw_gma\":" + String(cfg.raw_gma ? "true" : "false") + ",";
    j += "\"psram_bytes\":" + String(ESP.getPsramSize()) + ",";
    j += "\"firmware_version\":\"" FIRMWARE_VERSION "\"";
    j += "}";
    return j;
}
