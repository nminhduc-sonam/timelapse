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
    esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_ALL);
    esp_sleep_enable_ext0_wakeup(RESET_BUTTON_GPIO, 0);
    esp_sleep_enable_timer_wakeup(sleepUs);

    Serial.printf("[SLEEP] Entering deep sleep for %.2f s (interval=%u s)\n",
                  sleepUs / 1e6, (unsigned)intervalSec);
    Serial.flush();
    esp_deep_sleep_start();
}

static bool shouldUseDeepSleep(const AppConfig& cfg) {
    return cfg.deep_sleep_enabled && cfg.interval_sec >= NO_SLEEP_INTERVAL_THRESHOLD_S;
}

static void waitLowPowerUntilNextCycle(AppConfig& cfg, uint32_t cycleStartMs) {
    digitalWrite(LED_RED_GPIO, LOW);
    digitalWrite(LED_WHITE_GPIO, LOW);

    uint64_t intervalMs = (uint64_t)cfg.interval_sec * 1000ULL;
    uint64_t elapsedMs = (uint64_t)(millis() - cycleStartMs);
    uint64_t remainMs = (intervalMs > elapsedMs) ? (intervalMs - elapsedMs) : 0;

    if (remainMs >= 500) {
        // Shut down OV2640 + 20MHz XCLK during idle wait (~45 mA saved)
        cameraDeinit();
    }

    if (remainMs >= LIGHT_SLEEP_MIN_MS) {
        // Long idle without deep sleep: turn off WiFi radio and enter ESP32 Light Sleep (~1-2 mA)
        WiFi.disconnect(false);
        WiFi.mode(WIFI_OFF);
        esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_ALL);
        esp_sleep_enable_ext0_wakeup(RESET_BUTTON_GPIO, 0);
        esp_sleep_enable_timer_wakeup(remainMs * 1000ULL);
        Serial.printf("[LPWR] Light sleep %.2f s (WiFi/Cam OFF)\n", remainMs / 1000.0);
        Serial.flush();
        esp_light_sleep_start();
        esp_sleep_wakeup_cause_t lc = esp_sleep_get_wakeup_cause();
        esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_ALL);
        if (lc == ESP_SLEEP_WAKEUP_EXT0) {
            switchToApPortal(cfg, "EXT0 reset button wake from light sleep");
        }
        return;
    }

    if (remainMs > 50) {
        // Short idle (< 4s, e.g. < 10s capture intervals): keep WiFi associated in
        // MAX_MODEM sleep and drop CPU to 80 MHz to avoid reconnect energy spikes.
        WiFi.setSleep(WIFI_PS_MAX_MODEM);
        setCpuFrequencyMhz(80);
        Serial.printf("[LPWR] Modem-sleep + 80MHz wait %.2f s (Cam OFF)\n", remainMs / 1000.0);
        uint32_t waitStart = millis();
        while ((uint64_t)(millis() - waitStart) < remainMs) {
            if (checkResetButtonDuringWait()) {
                setCpuFrequencyMhz(240);
                switchToApPortal(cfg, "reset button held during low-power wait");
            }
            uint64_t left = remainMs - (uint64_t)(millis() - waitStart);
            delay((uint32_t)(left > 50 ? 50 : left));
        }
        setCpuFrequencyMhz(240);
    }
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

static void runCaptureAndUploadCycle(AppConfig& cfg, uint32_t cycleStartMs) {
    (void)cycleStartMs;
    setCpuFrequencyMhz(240);
    digitalWrite(LED_RED_GPIO, HIGH);

    if (!cameraInit(cfg)) {
        Serial.println("[MAIN] Camera init failed; waiting until next cycle.");
        digitalWrite(LED_RED_GPIO, LOW);
        return;
    }
    uint32_t camStartMs = millis();

    // Start WiFi STA (if not already connected from short low-power wait) while camera warms up
    if (WiFi.status() != WL_CONNECTED) {
        WiFi.mode(WIFI_STA);
        WiFi.setSleep(false);
        if (cfg.wifi_pass.length() > 0) {
            WiFi.begin(cfg.wifi_ssid.c_str(), cfg.wifi_pass.c_str());
        } else {
            WiFi.begin(cfg.wifi_ssid.c_str());
        }
    } else {
        WiFi.setSleep(false);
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
        Serial.println("[WIFI] Failed to connect (saved credentials preserved).");
        digitalWrite(LED_RED_GPIO, LOW);
        return;
    }

    Serial.printf("[WIFI] Connected IP=%s RSSI=%d dBm\n",
                  WiFi.localIP().toString().c_str(), WiFi.RSSI());

    syncNtpIfNeeded();

    // Capture fresh JPEG after >= warmup_ms stabilization
    camera_fb_t* fb = cameraCaptureFresh();
    if (!fb) {
        Serial.println("[CAM] Capture failed.");
        digitalWrite(LED_RED_GPIO, LOW);
        return;
    }

    String tsIso;
    uint64_t epochSec = 0;
    formatTimestamp(tsIso, epochSec);

    Serial.printf("[CAM] Captured %u bytes | device=%s | user=%s | ts=%s\n",
                  (unsigned)fb->len, cfg.device_id.c_str(),
                  cfg.device_user.c_str(), tsIso.c_str());

    // Upload with permanent token, device_id, timestamp, and 3 retries (2s-4s-8s)
    UploadResult res = uploadImageWithRetry(
        cfg, fb, tsIso, epochSec, s_bootCount, WiFi.RSSI(), checkResetButtonDuringWait);

    cameraReturnFrame(fb);
    digitalWrite(LED_RED_GPIO, LOW);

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
    Serial.printf("\n[BOOT] #%u | wake_cause=%d | wifi_cfg=%d | force_ap=%d | deep_sleep=%d | interval=%u s\n",
                  (unsigned)s_bootCount, (int)wakeCause,
                  cfg.wifi_configured ? 1 : 0, cfg.force_ap ? 1 : 0,
                  cfg.deep_sleep_enabled ? 1 : 0, (unsigned)cfg.interval_sec);

    // Enter AP setup mode when unconfigured, forced, woken by reset button,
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

    while (true) {
        runCaptureAndUploadCycle(cfg, cycleStartMs);

        if (shouldUseDeepSleep(cfg)) {
            enterDeepSleep(cfg.interval_sec, cycleStartMs);
        }

        waitLowPowerUntilNextCycle(cfg, cycleStartMs);
        s_bootCount++;
        cycleStartMs = millis();
    }
}

void loop() {
    // Cycle loop runs inside setup(); loop is unused
    delay(1000);
}
