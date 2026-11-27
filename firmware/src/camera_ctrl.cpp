#include "camera_ctrl.h"
#include "board_config.h"

static bool s_cameraInitialized = false;

bool cameraApplyConfig(const AppConfig& cfg) {
    sensor_t* s = esp_camera_sensor_get();
    if (!s) {
        return false;
    }

    s->set_framesize(s, (framesize_t)cfg.framesize);
    s->set_quality(s, cfg.quality);
    s->set_brightness(s, cfg.brightness);
    s->set_contrast(s, cfg.contrast);
    s->set_saturation(s, cfg.saturation);
    s->set_special_effect(s, cfg.special_effect);

    s->set_whitebal(s, cfg.awb ? 1 : 0);
    s->set_awb_gain(s, cfg.awb ? 1 : 0);
    s->set_wb_mode(s, cfg.wb_mode);

    s->set_exposure_ctrl(s, cfg.aec ? 1 : 0);
    s->set_aec2(s, cfg.aec2 ? 1 : 0);
    s->set_ae_level(s, cfg.ae_level);

    s->set_gain_ctrl(s, cfg.agc ? 1 : 0);
    s->set_gainceiling(s, (gainceiling_t)cfg.gainceiling);

    s->set_hmirror(s, cfg.hmirror ? 1 : 0);
    s->set_vflip(s, cfg.vflip ? 1 : 0);

    s->set_lenc(s, cfg.lenc ? 1 : 0);
    s->set_bpc(s, cfg.bpc ? 1 : 0);
    s->set_wpc(s, cfg.wpc ? 1 : 0);
    s->set_raw_gma(s, cfg.raw_gma ? 1 : 0);

    return true;
}

bool cameraInit(const AppConfig& cfg) {
    if (s_cameraInitialized) {
        return cameraApplyConfig(cfg);
    }

    // Required on ESP-EYE before initializing camera interface
    pinMode(13, INPUT_PULLUP);
    pinMode(14, INPUT_PULLUP);

    camera_config_t config = {};
    config.ledc_channel = LEDC_CHANNEL_0;
    config.ledc_timer = LEDC_TIMER_0;
    config.pin_d0 = Y2_GPIO_NUM;
    config.pin_d1 = Y3_GPIO_NUM;
    config.pin_d2 = Y4_GPIO_NUM;
    config.pin_d3 = Y5_GPIO_NUM;
    config.pin_d4 = Y6_GPIO_NUM;
    config.pin_d5 = Y7_GPIO_NUM;
    config.pin_d6 = Y8_GPIO_NUM;
    config.pin_d7 = Y9_GPIO_NUM;
    config.pin_xclk = XCLK_GPIO_NUM;
    config.pin_pclk = PCLK_GPIO_NUM;
    config.pin_vsync = VSYNC_GPIO_NUM;
    config.pin_href = HREF_GPIO_NUM;
    config.pin_sccb_sda = SIOD_GPIO_NUM;
    config.pin_sccb_scl = SIOC_GPIO_NUM;
    config.pin_pwdn = PWDN_GPIO_NUM;
    config.pin_reset = RESET_GPIO_NUM;
    config.xclk_freq_hz = 20000000;
    config.pixel_format = PIXFORMAT_JPEG;

    if (psramFound()) {
        // Allocate at UXGA capability so framesize can be switched dynamically up to UXGA
        config.frame_size = FRAMESIZE_UXGA;
        config.jpeg_quality = cfg.quality;
        config.fb_count = 2;
        config.fb_location = CAMERA_FB_IN_PSRAM;
        config.grab_mode = CAMERA_GRAB_LATEST;
    } else {
        config.frame_size = FRAMESIZE_SVGA;
        config.jpeg_quality = cfg.quality;
        config.fb_count = 1;
        config.fb_location = CAMERA_FB_IN_DRAM;
        config.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
    }

    esp_err_t err = esp_camera_init(&config);
    if (err != ESP_OK) {
        Serial.printf("[CAM] Init failed: 0x%x\n", err);
        return false;
    }

    s_cameraInitialized = true;
    cameraApplyConfig(cfg);
    return true;
}

void cameraFlushFrame() {
    if (!s_cameraInitialized) return;
    camera_fb_t* fb = esp_camera_fb_get();
    if (fb) {
        esp_camera_fb_return(fb);
    }
}

camera_fb_t* cameraCaptureFresh() {
    if (!s_cameraInitialized) return nullptr;

    // Discard buffered frames so the returned frame reflects stabilized AE/AWB
    for (int i = 0; i < 2; ++i) {
        camera_fb_t* stale = esp_camera_fb_get();
        if (stale) {
            esp_camera_fb_return(stale);
        }
        delay(30);
    }

    return esp_camera_fb_get();
}

void cameraReturnFrame(camera_fb_t* fb) {
    if (fb) {
        esp_camera_fb_return(fb);
    }
}

void cameraDeinit() {
    if (s_cameraInitialized) {
        esp_camera_deinit();
        s_cameraInitialized = false;
    }
}
