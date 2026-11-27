#pragma once

#include "app_config.h"
#include "esp_camera.h"

struct UploadResult {
    bool success;
    int http_status;
    int attempts;
    String message;
};

// Callback checked during retry backoff; returning true aborts retries early (e.g. button press)
typedef bool (*AbortCheckFn)();

// Upload a single attempt without retry (used by Web UI test button)
UploadResult uploadImageOnce(const AppConfig& cfg,
                             const camera_fb_t* fb,
                             const String& timestampIso,
                             uint64_t epochSec,
                             uint32_t bootCount,
                             int32_t rssi);

// Upload with 3 automatic retries on failure using 2s - 4s - 8s backoff
UploadResult uploadImageWithRetry(const AppConfig& cfg,
                                  const camera_fb_t* fb,
                                  const String& timestampIso,
                                  uint64_t epochSec,
                                  uint32_t bootCount,
                                  int32_t rssi,
                                  AbortCheckFn abortCheck = nullptr);
