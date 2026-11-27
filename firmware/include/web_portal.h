#pragma once

#include "app_config.h"

// Start WiFi AP + Captive Portal DNS + Config WebServer (blocking loop until /api/start triggers reboot)
void runConfigPortal(AppConfig& cfg);
