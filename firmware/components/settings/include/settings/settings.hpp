#pragma once
// Typed, NVS-backed settings with compiled-in defaults. Thread-safe.
#include <cstdint>
#include <string>
#include "core/result.hpp"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "nvs.h"

namespace settings {

enum class InputMode : uint8_t { Buttons = 0, Touch = 1, Both = 2 };
// How the device reaches the brain: Wi-Fi + WebSocket to `brain_uri`, or
// Bluetooth LE to a phone or the laptop bridge. Read once at boot.
enum class Transport : uint8_t { Ws = 0, Ble = 1 };

const char *input_mode_name(InputMode mode);
const char *transport_name(Transport t);
bool transport_from_name(const char *name, Transport &out);

class Settings {
public:
    core::Result<void> init();  // nvs_flash_init must have run

    InputMode input_mode();
    uint8_t brightness();
    uint8_t volume();
    uint8_t mic_gain_db();
    uint8_t dim_s();          // screen dims after this many seconds without input (0 = never)
    uint8_t off_s();          // screen turns off after this many seconds
    uint8_t sleep_min();      // deep sleep this many minutes after screen off, on battery (0 = never)
    std::string wifi_ssid();
    std::string wifi_psk();
    std::string brain_uri();
    std::string brain_auth();  // hello.auth shared secret, empty for none
    std::string device_name();
    Transport transport();

    esp_err_t set_input_mode(InputMode mode);
    esp_err_t set_transport(Transport t);
    esp_err_t set_brightness(uint8_t percent);
    esp_err_t set_volume(uint8_t percent);
    esp_err_t set_mic_gain_db(uint8_t db);
    esp_err_t set_dim_s(uint8_t s);
    esp_err_t set_off_s(uint8_t s);
    esp_err_t set_sleep_min(uint8_t min);
    esp_err_t set_wifi(const std::string &ssid, const std::string &psk);
    esp_err_t set_brain_uri(const std::string &uri);
    esp_err_t set_brain_auth(const std::string &token);

    esp_err_t commit();         // every setter commits already; this is for the shutdown paths
    void log_dump();            // never prints the Wi-Fi password or the auth token

private:
    uint8_t get_u8(const char *key, uint8_t fallback);
    std::string get_str(const char *key, const char *fallback);
    esp_err_t put_u8(const char *key, uint8_t value);
    esp_err_t put_str(const char *key, const std::string &value);

    nvs_handle_t nvs_ = 0;
    SemaphoreHandle_t lock_ = nullptr;
};

}  // namespace settings
