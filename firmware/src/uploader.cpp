#include "uploader.h"
#include "board_config.h"

#include "esp_crt_bundle.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "mbedtls/ssl.h"
#include "mbedtls/x509_crt.h"
#include "mqtt_client.h"

static mbedtls_x509_crt s_insecureDummyCrt;

static int insecureVerifyCb(void* buf, mbedtls_x509_crt* crt, int depth, uint32_t* flags) {
    (void)buf;
    (void)crt;
    (void)depth;
    if (flags) {
        *flags = 0;
    }
    return 0;
}

static esp_err_t insecureCrtAttach(void* conf) {
    if (conf) {
        mbedtls_ssl_config* sslConf = static_cast<mbedtls_ssl_config*>(conf);
        mbedtls_x509_crt_init(&s_insecureDummyCrt);
        mbedtls_ssl_conf_ca_chain(sslConf, &s_insecureDummyCrt, NULL);
        mbedtls_ssl_conf_authmode(sslConf, MBEDTLS_SSL_VERIFY_OPTIONAL);
        mbedtls_ssl_conf_verify(sslConf, insecureVerifyCb, NULL);
    }
    return ESP_OK;
}

static constexpr EventBits_t MQTT_BIT_CONNECTED    = BIT0;
static constexpr EventBits_t MQTT_BIT_PUBLISHED    = BIT1;
static constexpr EventBits_t MQTT_BIT_ERROR        = BIT2;
static constexpr EventBits_t MQTT_BIT_DISCONNECTED = BIT3;

struct MqttSyncCtx {
    EventGroupHandle_t eg;
    int expected_msg_id;
    String error_msg;
};

static void mqttEventHandler(void* handlerArgs, esp_event_base_t base, int32_t eventId, void* eventData) {
    (void)base;
    MqttSyncCtx* ctx = static_cast<MqttSyncCtx*>(handlerArgs);
    esp_mqtt_event_handle_t event = static_cast<esp_mqtt_event_handle_t>(eventData);

    switch ((esp_mqtt_event_id_t)eventId) {
        case MQTT_EVENT_CONNECTED:
            xEventGroupSetBits(ctx->eg, MQTT_BIT_CONNECTED);
            break;

        case MQTT_EVENT_PUBLISHED:
            if (ctx->expected_msg_id < 0 || event->msg_id == ctx->expected_msg_id) {
                xEventGroupSetBits(ctx->eg, MQTT_BIT_PUBLISHED);
            }
            break;

        case MQTT_EVENT_ERROR:
            if (event->error_handle) {
                if (event->error_handle->error_type == MQTT_ERROR_TYPE_CONNECTION_REFUSED) {
                    ctx->error_msg = "MQTT refused code=" + String((int)event->error_handle->connect_return_code);
                } else {
                    ctx->error_msg = "MQTT transport err=" + String((int)event->error_handle->esp_tls_last_esp_err) +
                                     " sock=" + String(event->error_handle->esp_transport_sock_errno);
                }
            } else {
                ctx->error_msg = "MQTT error";
            }
            xEventGroupSetBits(ctx->eg, MQTT_BIT_ERROR);
            break;

        case MQTT_EVENT_DISCONNECTED:
            xEventGroupSetBits(ctx->eg, MQTT_BIT_DISCONNECTED);
            break;

        default:
            break;
    }
}

static String buildMqttHeaderJson(const AppConfig& cfg,
                                  const String& timestampIso,
                                  uint64_t epochSec,
                                  uint32_t bootCount,
                                  int32_t rssi) {
    String h = "{";
    h += "\"device_id\":\"" + jsonEscape(cfg.device_id) + "\",";
    h += "\"timestamp\":\"" + jsonEscape(timestampIso) + "\",";
    h += "\"epoch\":" + String((unsigned long long)epochSec) + ",";
    h += "\"boot_count\":" + String(bootCount) + ",";
    h += "\"rssi\":" + String(rssi) + ",";
    h += "\"warmup_ms\":" + String(cfg.warmup_ms) + ",";
    h += "\"firmware_version\":\"" FIRMWARE_VERSION "\"";
    if (cfg.device_token.length() > 0) {
        h += ",\"token\":\"" + jsonEscape(cfg.device_token) + "\"";
    } else if (cfg.auth_mode == AUTH_TOKEN && cfg.auth_token.length() > 0) {
        h += ",\"token\":\"" + jsonEscape(cfg.auth_token) + "\"";
    }
    h += "}\n";
    return h;
}

UploadResult uploadImageOnce(const AppConfig& cfg,
                             const camera_fb_t* fb,
                             const String& timestampIso,
                             uint64_t epochSec,
                             uint32_t bootCount,
                             int32_t rssi) {
    UploadResult res{false, 0, 1, ""};

    if (!fb || !fb->buf || fb->len == 0) {
        res.message = "Empty frame buffer";
        return res;
    }
    if (cfg.mqtt_broker.length() == 0) {
        res.message = "MQTT broker address is empty";
        return res;
    }

    String headerJson = buildMqttHeaderJson(cfg, timestampIso, epochSec, bootCount, rssi);
    size_t totalLen = headerJson.length() + fb->len;

    uint8_t* payload = psramFound()
                           ? (uint8_t*)ps_malloc(totalLen)
                           : (uint8_t*)malloc(totalLen);
    if (!payload) {
        res.message = "Out of memory allocating MQTT payload";
        return res;
    }
    memcpy(payload, headerJson.c_str(), headerJson.length());
    memcpy(payload + headerJson.length(), fb->buf, fb->len);

    String broker = cfg.mqtt_broker;
    broker.trim();
    String hostBuf;
    uint16_t port = cfg.mqtt_port ? cfg.mqtt_port : DEFAULT_MQTT_PORT;
    bool hasScheme = broker.indexOf("://") > 0;
    bool isTls = broker.startsWith("mqtts://") || broker.startsWith("wss://");

    esp_mqtt_client_config_t mqttCfg = {};
    if (hasScheme) {
        // Let esp-mqtt derive the default port from the URI scheme (1883/8883/80/443)
        // unless the user explicitly specified :port inside the URI.
        mqttCfg.uri = broker.c_str();
    } else {
        int colonIdx = broker.indexOf(':');
        if (colonIdx > 0) {
            hostBuf = broker.substring(0, colonIdx);
            int parsedPort = broker.substring(colonIdx + 1).toInt();
            if (parsedPort > 0 && parsedPort <= 65535) {
                port = (uint16_t)parsedPort;
            }
        } else {
            hostBuf = broker;
        }
        mqttCfg.host = hostBuf.c_str();
        mqttCfg.port = port;
        mqttCfg.transport = MQTT_TRANSPORT_OVER_TCP;
    }

    String clientId = cfg.device_id + "-" + String((uint32_t)esp_random(), HEX);
    mqttCfg.client_id = clientId.c_str();
    mqttCfg.disable_auto_reconnect = true;
    mqttCfg.network_timeout_ms = MQTT_CONNECT_TIMEOUT_MS;
    mqttCfg.buffer_size = 4096;
    mqttCfg.out_buffer_size = 16384;

    if (cfg.auth_mode == AUTH_BASIC && cfg.auth_user.length() > 0) {
        mqttCfg.username = cfg.auth_user.c_str();
        mqttCfg.password = cfg.auth_pass.c_str();
    }

    if (isTls) {
        if (!cfg.allow_insecure_tls) {
            mqttCfg.crt_bundle_attach = arduino_esp_crt_bundle_attach;
        } else {
            // Do NOT set skip_cert_common_name_check=true: in esp-tls it skips
            // mbedtls_ssl_set_hostname(), which omits TLS SNI and breaks Cloudflare/SNI hosts.
            // insecureVerifyCb already clears all verification flags (*flags = 0).
            mqttCfg.crt_bundle_attach = insecureCrtAttach;
        }
    }

    MqttSyncCtx ctx{};
    ctx.eg = xEventGroupCreate();
    ctx.expected_msg_id = -1;
    if (!ctx.eg) {
        free(payload);
        res.message = "xEventGroupCreate failed";
        return res;
    }

    esp_mqtt_client_handle_t client = esp_mqtt_client_init(&mqttCfg);
    if (!client) {
        vEventGroupDelete(ctx.eg);
        free(payload);
        res.message = "esp_mqtt_client_init failed";
        return res;
    }

    esp_mqtt_client_register_event(client, (esp_mqtt_event_id_t)ESP_EVENT_ANY_ID, mqttEventHandler, &ctx);
    esp_err_t startErr = esp_mqtt_client_start(client);
    if (startErr != ESP_OK) {
        esp_mqtt_client_destroy(client);
        vEventGroupDelete(ctx.eg);
        free(payload);
        res.message = String("MQTT start failed: ") + esp_err_to_name(startErr);
        return res;
    }

    EventBits_t connBits = xEventGroupWaitBits(
        ctx.eg,
        MQTT_BIT_CONNECTED | MQTT_BIT_ERROR,
        pdFALSE,
        pdFALSE,
        pdMS_TO_TICKS(MQTT_CONNECT_TIMEOUT_MS));

    if ((connBits & MQTT_BIT_CONNECTED) == 0) {
        res.message = ctx.error_msg.length() > 0 ? ctx.error_msg : "MQTT broker connect timeout";
        esp_mqtt_client_stop(client);
        esp_mqtt_client_destroy(client);
        vEventGroupDelete(ctx.eg);
        free(payload);
        return res;
    }

    String topic = cfg.mqtt_topic + "/" + cfg.device_id + "/image";
    xEventGroupClearBits(ctx.eg, MQTT_BIT_PUBLISHED | MQTT_BIT_ERROR | MQTT_BIT_DISCONNECTED);

    int msgId = esp_mqtt_client_publish(
        client,
        topic.c_str(),
        (const char*)payload,
        (int)totalLen,
        1 /* QoS 1 */,
        0 /* retain */);

    if (msgId < 0) {
        res.message = "esp_mqtt_client_publish failed";
    } else {
        ctx.expected_msg_id = msgId;
        EventBits_t pubBits = xEventGroupWaitBits(
            ctx.eg,
            MQTT_BIT_PUBLISHED | MQTT_BIT_ERROR | MQTT_BIT_DISCONNECTED,
            pdFALSE,
            pdFALSE,
            pdMS_TO_TICKS(MQTT_PUBLISH_TIMEOUT_MS));

        if (pubBits & MQTT_BIT_PUBLISHED) {
            res.success = true;
            res.http_status = 200;
            res.message = "MQTT PUBACK OK (" + topic + ", " + String((unsigned)totalLen) + " bytes)";
        } else if (ctx.error_msg.length() > 0) {
            res.message = ctx.error_msg;
        } else {
            res.message = "MQTT publish PUBACK timeout";
        }
    }

    esp_mqtt_client_stop(client);
    esp_mqtt_client_destroy(client);
    vEventGroupDelete(ctx.eg);
    free(payload);
    return res;
}

UploadResult uploadImageWithRetry(const AppConfig& cfg,
                                  const camera_fb_t* fb,
                                  const String& timestampIso,
                                  uint64_t epochSec,
                                  uint32_t bootCount,
                                  int32_t rssi,
                                  AbortCheckFn abortCheck) {
    // Requirement 4: initial attempt + 3 retries with 2s - 4s - 8s backoff
    static const uint32_t kRetryDelaysMs[3] = {2000, 4000, 8000};
    UploadResult lastRes{false, 0, 0, ""};

    for (int attempt = 0; attempt <= 3; ++attempt) {
        if (attempt > 0) {
            uint32_t waitMs = kRetryDelaysMs[attempt - 1];
            Serial.printf("[MQTT] Retry %d/3 after %lu ms...\n", attempt, (unsigned long)waitMs);
            uint32_t waited = 0;
            while (waited < waitMs) {
                if (abortCheck && abortCheck()) {
                    lastRes.message = "Aborted by user reset button";
                    return lastRes;
                }
                uint32_t step = (waitMs - waited > 100) ? 100 : (waitMs - waited);
                delay(step);
                waited += step;
            }
        }

        lastRes = uploadImageOnce(cfg, fb, timestampIso, epochSec, bootCount, rssi);
        lastRes.attempts = attempt + 1;
        Serial.printf("[MQTT] Attempt %d: success=%d msg=%s\n",
                      lastRes.attempts, lastRes.success ? 1 : 0, lastRes.message.c_str());
        if (lastRes.success) {
            return lastRes;
        }
    }

    return lastRes;
}
