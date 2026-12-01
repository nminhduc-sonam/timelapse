#pragma once

#include <Arduino.h>

// ============================================================================
// Espressif ESP-EYE (V2.1) Hardware Pin Definitions
// ============================================================================
#define PWDN_GPIO_NUM    -1
#define RESET_GPIO_NUM   -1
#define XCLK_GPIO_NUM     4
#define SIOD_GPIO_NUM    18
#define SIOC_GPIO_NUM    23

#define Y9_GPIO_NUM      36
#define Y8_GPIO_NUM      37
#define Y7_GPIO_NUM      38
#define Y6_GPIO_NUM      39
#define Y5_GPIO_NUM      35
#define Y4_GPIO_NUM      14
#define Y3_GPIO_NUM      13
#define Y2_GPIO_NUM      34
#define VSYNC_GPIO_NUM    5
#define HREF_GPIO_NUM    27
#define PCLK_GPIO_NUM    25

// Onboard LEDs on ESP-EYE V2.1
#define LED_RED_GPIO     21
#define LED_WHITE_GPIO   22

// Side tactile button on ESP-EYE V2.1 (active LOW, RTC GPIO13 -> EXT0 capable)
#define RESET_BUTTON_GPIO      GPIO_NUM_15
#define RESET_BUTTON_HOLD_MS   1500

// AP Mode Configuration
#define AP_SSID_PREFIX         "ESP-EYE-Setup-"
#define AP_PASSWORD            ""          // Open AP for easy captive portal setup
#define AP_IP_ADDR             192, 168, 4, 1
#define AP_SUBNET_MASK         255, 255, 255, 0

// Operational Limits & Defaults
#define MIN_INTERVAL_SEC              5
#define MAX_INTERVAL_SEC              86400
#define DEFAULT_INTERVAL_SEC          60
#define NO_SLEEP_INTERVAL_THRESHOLD_S 10   // Intervals < 10s skip deep sleep
#define LIGHT_SLEEP_MIN_MS            4000 // Use esp_light_sleep_start when idle >= 4s

#define MIN_WARMUP_MS          2000        // Minimum 2s required for AE/AWB settle
#define MAX_WARMUP_MS          30000
#define DEFAULT_WARMUP_MS      2500

#define WIFI_CONNECT_TIMEOUT_MS 20000
#define NTP_SYNC_TIMEOUT_MS     3000
#define HTTP_TIMEOUT_MS         20000
#define MQTT_CONNECT_TIMEOUT_MS 10000
#define MQTT_PUBLISH_TIMEOUT_MS 20000
#define DEFAULT_MQTT_PORT       1883
#define DEFAULT_MQTT_TOPIC      "timelapse"
#define DEFAULT_SERVER_PORT     8000

#define FIRMWARE_VERSION       "1.2.0"
