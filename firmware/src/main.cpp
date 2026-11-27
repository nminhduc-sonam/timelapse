#include <Arduino.h>
#include <WiFi.h>
#include <esp_sleep.h>
#include <time.h>

#include "app_config.h"
#include "board_config.h"
#include "camera_ctrl.h"
#include "uploader.h"
#include "web_portal.h"

RTC_DATA_ATTR static uint32_t s_bootCount = 0;

static void initLedsAndButton() {
    pinMode(LED_RED_GPIO, OUTPUT);
    pinMode(LED_WHITE_GPIO, OUTPUT);
    digitalWrite(LED_RED_GPIO, LOW);
    digitalWrite(LED_WHITE_GPIO, LOW);

    pinMode(RESET_BUTTON_GPIO, INPUT_PULLUP);
}

static bool isResetButtonHeld(uint32_t holdMs) {
    if (digitalRead(RESET_BUTTON_GPIO) != LOW) {
        return false;
    }
    uint32_t start = millis();
    while (digitalRead(RESET_BUTTON_GPIO) == LOW) {
        if (millis() - start >= holdMs) {
            return true;
        }
        delay(20);
    }
    return false;
}

static bool checkResetButtonDuringWait() {
    static uint32_t pressedSince = 0;
    if (digitalRead(RESET_BUTTON_GPIO) == LOW) {
        if (pressedSince == 0) {
            pressedSince = millis();
        } else if (millis() - pressedSince >= RESET_BUTTON_HOLD_MS) {
            return true;
        }
    } else {
        pressedSince = 0;
    }
    return false;
}

static void switchToApPortal(AppConfig& cfg, const char* reason) {
    Serial.printf("[MAIN] Entering AP config mode (%s)\n", reason);
    configSetForceAp(true);
    cfg.force_ap = true;
    runConfigPortal(cfg);
}

static void enterDeepSleep(uint32_t intervalSec, uint32_t cycleStartMs) {
    cameraDeinit();
    WiFi.disconnect(true);
    WiFi.mode(WIFI_OFF);
    digitalWrite(LED_RED_GPIO, LOW);
    digitalWrite(LED_WHITE_GPIO, LOW);

    uint64_t intervalUs = (uint64_t)intervalSec * 1000000ULL;
    uint64_t elapsedUs = (uint64_t)(millis() - cycleStartMs) * 1000ULL;
    uint64_t sleepUs = (intervalUs > elapsedUs + 1000000ULL)
                           ? (intervalUs - elapsedUs)
                           : 1000000ULL;

    // Allow waking up anytime via side button (GPIO15 active LOW)
    esp_sleep_enable_ext0_wakeup(RESET_BUTTON_GPIO, 0);
    esp_sleep_enable_timer_wakeup(sleepUs);

    Serial.printf("[SLEEP] Entering deep sleep for %.2f s (interval=%u s)\n",
                  sleepUs / 1e6, (unsigned)intervalSec);
    Serial.flush();
    esp_deep_sleep_start();
}

static void syncNtpIfNeeded() {
    time_t now = time(nullptr);
    if (now >= 1700000000) {
        return; // RTC time preserved across deep sleep
    }
    configTime(0, 0, "pool.ntp.org", "time.google.com", "time.nist.gov");
    uint32_t start = millis();
    while (time(nullptr) < 1700000000 && (millis() - start) < NTP_SYNC_TIMEOUT_MS) {
        delay(100);
    }
}

static void formatTimestamp(String& isoOut, uint64_t& epochOut) {
    time_t now = time(nullptr);
    if (now >= 1700000000) {
        epochOut = (uint64_t)now;
        struct tm tmUtc;
        gmtime_r(&now, &tmUtc);
        char buf[32];
        strftime(buf, sizeof(buf), "%Y-%m-%dT%H:%M:%SZ", &tmUtc);
        isoOut = String(buf);
    } else {
        epochOut = 0;
        isoOut = "unsynced-b" + String(s_bootCount) + "-m" + String((unsigned long)millis());
    }
}

void setup() {
    uint32_t cycleStartMs = millis();
    Serial.begin(115200);
    delay(50);
    s_bootCount++;

    initLedsAndButton();

    AppConfig cfg;
    configLoad(cfg);

    esp_sleep_wakeup_cause_t wakeCause = esp_sleep_get_wakeup_cause();
    Serial.printf("\n[BOOT] #%u | wake_cause=%d | wifi_cfg=%d | force_ap=%d\n",
                  (unsigned)s_bootCount, (int)wakeCause,
                  cfg.wifi_configured ? 1 : 0, cfg.force_ap ? 1 : 0);

    // Requirement 1 & 2: Enter AP setup mode when unconfigured, forced, woken by reset button,
    // or reset button held on power-on.
    if (wakeCause == ESP_SLEEP_WAKEUP_EXT0) {
        switchToApPortal(cfg, "EXT0 reset button wake");
    }
    if (!cfg.wifi_configured || cfg.force_ap || cfg.wifi_ssid.length() == 0) {
        switchToApPortal(cfg, "no saved WiFi or AP forced");
    }
    if (isResetButtonHeld(RESET_BUTTON_HOLD_MS)) {
        switchToApPortal(cfg, "reset button held on boot");
    }

    // ------------------------------------------------------------------------
    // Timelapse Wake-Capture-Upload-Sleep Cycle
    // ------------------------------------------------------------------------
    digitalWrite(LED_RED_GPIO, HIGH);

    if (!cameraInit(cfg)) {
        Serial.println("[MAIN] Camera init failed; sleeping until next interval.");
        enterDeepSleep(cfg.interval_sec, cycleStartMs);
    }
    uint32_t camStartMs = millis();

    // Start WiFi STA while camera warms up
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);
    if (cfg.wifi_pass.length() > 0) {
        WiFi.begin(cfg.wifi_ssid.c_str(), cfg.wifi_pass.c_str());
    } else {
        WiFi.begin(cfg.wifi_ssid.c_str());
    }

    // Requirement 5: wait at least cfg.warmup_ms (>= 2000ms) for camera AE/AWB stabilization
    // while connecting WiFi in parallel.
    uint32_t wifiStartMs = millis();
    uint32_t lastFlushMs = 0;
    while (true) {
        if (checkResetButtonDuringWait()) {
            switchToApPortal(cfg, "reset button held during warmup");
        }

        uint32_t camElapsed = millis() - camStartMs;
        bool warmupDone = (camElapsed >= cfg.warmup_ms);
        bool wifiConnected = (WiFi.status() == WL_CONNECTED);
        bool wifiTimedOut = (millis() - wifiStartMs >= WIFI_CONNECT_TIMEOUT_MS);

        if (millis() - lastFlushMs >= 300) {
            cameraFlushFrame();
            lastFlushMs = millis();
        }

        if (warmupDone && (wifiConnected || wifiTimedOut)) {
            break;
        }
        delay(50);
    }

    if (WiFi.status() != WL_CONNECTED) {
        // Keep saved WiFi credentials persistently; sleep and retry next cycle
        Serial.println("[WIFI] Failed to connect (saved credentials preserved). Sleeping.");
        enterDeepSleep(cfg.interval_sec, cycleStartMs);
    }

    Serial.printf("[WIFI] Connected IP=%s RSSI=%d dBm\n",
                  WiFi.localIP().toString().c_str(), WiFi.RSSI());

    syncNtpIfNeeded();

    // Capture fresh JPEG after >= warmup_ms stabilization
    camera_fb_t* fb = cameraCaptureFresh();
    if (!fb) {
        Serial.println("[CAM] Capture failed; sleeping.");
        enterDeepSleep(cfg.interval_sec, cycleStartMs);
    }

    String tsIso;
    uint64_t epochSec = 0;
    formatTimestamp(tsIso, epochSec);

    Serial.printf("[CAM] Captured %u bytes | device=%s | ts=%s\n",
                  (unsigned)fb->len, cfg.device_id.c_str(), tsIso.c_str());

    // Requirement 4: upload with device_id, timestamp, auth, and 3 retries (2s-4s-8s)
    UploadResult res = uploadImageWithRetry(
        cfg, fb, tsIso, epochSec, s_bootCount, WiFi.RSSI(), checkResetButtonDuringWait);

    cameraReturnFrame(fb);

    if (checkResetButtonDuringWait()) {
        switchToApPortal(cfg, "reset button held during upload");
    }

    if (!res.success) {
        Serial.printf("[UPLOAD] Final failure after %d attempts: %s\n",
                      res.attempts, res.message.c_str());
    } else {
        Serial.printf("[UPLOAD] Success on attempt %d (HTTP %d)\n",
                      res.attempts, res.http_status);
    }

    enterDeepSleep(cfg.interval_sec, cycleStartMs);
}

void loop() {
    // Deep sleep runs in setup(); loop is unused
    delay(1000);
}
