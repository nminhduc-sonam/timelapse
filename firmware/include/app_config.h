#pragma once

#include <Arduino.h>

enum AuthMode : uint8_t {
    AUTH_NONE = 0,
    AUTH_TOKEN = 1,
    AUTH_BASIC = 2
};

struct AppConfig {
    // WiFi STA credentials (persisted in NVS)
    String wifi_ssid;
    String wifi_pass;
    bool wifi_configured;
    bool force_ap;

    // Device identity & server account binding (permanent token from 1-time login)
    String device_id;
    String server_url;     // e.g. http://192.168.1.100:8000 or https://tl.yourdomain.com
    String device_user;    // Owner username on Timelapse Server
    String device_token;   // Permanent device token (persisted in NVS)

    // MQTT Upload configuration
    String mqtt_broker;    // Broker IP/hostname or URI (e.g. 192.168.1.100 or mqtt://192.168.1.100:1883)
    uint16_t mqtt_port;    // Broker port (default 1883)
    String mqtt_topic;     // Topic prefix (publishes to <prefix>/<device_id>/image)
    uint8_t auth_mode;     // AuthMode
    String auth_token;
    String auth_user;
    String auth_pass;
    bool allow_insecure_tls;

    // Timing & Deep Sleep
    uint32_t interval_sec; // Wake-up / capture period in seconds
    uint32_t warmup_ms;    // Camera warmup after wake-up (enforced >= 2000 ms)
    bool deep_sleep_enabled; // Deep sleep between cycles (default true; skipped if interval < 10s)

    // Camera parameters (OV2640)
    uint8_t framesize;     // framesize_t (e.g. FRAMESIZE_UXGA=13, SXGA=12, XGA=10, SVGA=9, VGA=8, QVGA=5)
    int8_t quality;        // 4..63 (lower = higher quality)
    int8_t brightness;     // -2..2
    int8_t contrast;       // -2..2
    int8_t saturation;     // -2..2
    int8_t special_effect; // 0..6
    uint8_t wb_mode;       // 0..4
    bool awb;
    bool aec;
    bool aec2;
    int8_t ae_level;       // -2..2
    bool agc;
    uint8_t gainceiling;   // 0..6
    bool hmirror;
    bool vflip;
    bool lenc;
    bool bpc;
    bool wpc;
    bool raw_gma;
};

// Load configuration from NVS (applies defaults & enforces limits)
void configLoad(AppConfig& cfg);

// Save configuration to NVS (enforces limits such as warmup_ms >= 2000)
void configSave(const AppConfig& cfg);

// Set only the force_ap flag in NVS without overwriting other settings
void configSetForceAp(bool force_ap);

// Default device ID based on chip MAC address
String configDefaultDeviceId();

// Serialize config to JSON (masks secrets, exposes *_set booleans)
String configToJson(const AppConfig& cfg);

// Escape string for JSON output
String jsonEscape(const String& input);
