#pragma once

#include "app_config.h"
#include "esp_camera.h"

// Initialize OV2640 camera on ESP-EYE and apply sensor configuration
bool cameraInit(const AppConfig& cfg);

// Apply updated camera parameters to an already-initialized sensor
bool cameraApplyConfig(const AppConfig& cfg);

// Flush a warm-up frame so sensor AE/AWB pipeline keeps advancing
void cameraFlushFrame();

// Flush stale DMA frame buffers and capture a fresh JPEG frame
camera_fb_t* cameraCaptureFresh();

// Return captured frame buffer to driver
void cameraReturnFrame(camera_fb_t* fb);

// Deinitialize camera to stop XCLK and minimize deep-sleep power
void cameraDeinit();
