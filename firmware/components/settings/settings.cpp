#include "settings/settings.hpp"

#include <cstring>
#include <vector>
#include "core/log.hpp"
#include "sdkconfig.h"

namespace settings {

namespace {
const char *TAG = "settings";
const char *kNamespace = "pocket";
constexpr uint8_t kDefaultDimS = 20;
constexpr uint8_t kDefaultOffS = 60;
constexpr uint8_t kDefaultSleepMin = 10;

struct Guard {
    explicit Guard(SemaphoreHandle_t m) : m_(m) { xSemaphoreTake(m_, portMAX_DELAY); }
    ~Guard() { xSemaphoreGive(m_); }
    SemaphoreHandle_t m_;
};
}  // namespace

const char *input_mode_name(InputMode mode)
{
    switch (mode) {
    case InputMode::Buttons:
        return "buttons";
    case InputMode::Touch:
        return "touch";
    case InputMode::Both:
        return "both";
    }
    return "?";
}

const char *transport_name(Transport t) { return t == Transport::Ble ? "ble" : "ws"; }

bool transport_from_name(const char *name, Transport &out)
{
    if (std::strcmp(name, "ws") == 0 || std::strcmp(name, "wifi") == 0) {
        out = Transport::Ws;
        return true;
    }
    if (std::strcmp(name, "ble") == 0 || std::strcmp(name, "bluetooth") == 0) {
        out = Transport::Ble;
        return true;
    }
    return false;
}

core::Result<void> Settings::init()
{
    lock_ = xSemaphoreCreateMutex();
    if (!lock_) {
        return ESP_ERR_NO_MEM;
    }
    CORE_CHECK(nvs_open(kNamespace, NVS_READWRITE, &nvs_));
    return core::Result<void>::success();
}

uint8_t Settings::get_u8(const char *key, uint8_t fallback)
{
    Guard g(lock_);
    uint8_t v = fallback;
    if (nvs_get_u8(nvs_, key, &v) != ESP_OK) {
        return fallback;
    }
    return v;
}

std::string Settings::get_str(const char *key, const char *fallback)
{
    Guard g(lock_);
    size_t len = 0;
    if (nvs_get_str(nvs_, key, nullptr, &len) != ESP_OK || len == 0) {
        return fallback;
    }
    std::vector<char> buf(len);
    if (nvs_get_str(nvs_, key, buf.data(), &len) != ESP_OK) {
        return fallback;
    }
    return std::string(buf.data());
}

esp_err_t Settings::put_u8(const char *key, uint8_t value)
{
    Guard g(lock_);
    esp_err_t err = nvs_set_u8(nvs_, key, value);
    return err == ESP_OK ? nvs_commit(nvs_) : err;
}

esp_err_t Settings::put_str(const char *key, const std::string &value)
{
    Guard g(lock_);
    esp_err_t err = nvs_set_str(nvs_, key, value.c_str());
    return err == ESP_OK ? nvs_commit(nvs_) : err;
}

esp_err_t Settings::commit()
{
    Guard g(lock_);
    return nvs_commit(nvs_);
}

InputMode Settings::input_mode()
{
    const uint8_t v = get_u8("input_mode", static_cast<uint8_t>(InputMode::Both));
    return v <= 2 ? static_cast<InputMode>(v) : InputMode::Both;
}
uint8_t Settings::brightness() { return get_u8("brightness", CONFIG_POCKET_BRIGHTNESS); }
uint8_t Settings::volume() { return get_u8("volume", CONFIG_POCKET_VOLUME); }
uint8_t Settings::mic_gain_db() { return get_u8("mic_gain", CONFIG_POCKET_MIC_GAIN_DB); }
uint8_t Settings::dim_s() { return get_u8("dim_s", kDefaultDimS); }
uint8_t Settings::off_s() { return get_u8("off_s", kDefaultOffS); }
uint8_t Settings::sleep_min() { return get_u8("sleep_min", kDefaultSleepMin); }
std::string Settings::wifi_ssid() { return get_str("wifi_ssid", ""); }
std::string Settings::wifi_psk() { return get_str("wifi_psk", ""); }
std::string Settings::brain_uri() { return get_str("brain_uri", ""); }
std::string Settings::brain_auth() { return get_str("brain_auth", ""); }
std::string Settings::device_name() { return get_str("name", CONFIG_POCKET_DEVICE_NAME); }
Transport Settings::transport()
{
    const uint8_t v = get_u8("transport", static_cast<uint8_t>(Transport::Ws));
    return v == 1 ? Transport::Ble : Transport::Ws;
}

esp_err_t Settings::set_input_mode(InputMode mode) { return put_u8("input_mode", static_cast<uint8_t>(mode)); }
esp_err_t Settings::set_transport(Transport t) { return put_u8("transport", static_cast<uint8_t>(t)); }
esp_err_t Settings::set_brightness(uint8_t percent) { return put_u8("brightness", percent > 100 ? 100 : percent); }
esp_err_t Settings::set_volume(uint8_t percent) { return put_u8("volume", percent > 100 ? 100 : percent); }
esp_err_t Settings::set_mic_gain_db(uint8_t db) { return put_u8("mic_gain", db > 42 ? 42 : db); }
esp_err_t Settings::set_dim_s(uint8_t s) { return put_u8("dim_s", s); }
esp_err_t Settings::set_off_s(uint8_t s) { return put_u8("off_s", s); }
esp_err_t Settings::set_sleep_min(uint8_t min) { return put_u8("sleep_min", min); }
esp_err_t Settings::set_wifi(const std::string &ssid, const std::string &psk)
{
    esp_err_t err = put_str("wifi_ssid", ssid);
    return err == ESP_OK ? put_str("wifi_psk", psk) : err;
}
esp_err_t Settings::set_brain_uri(const std::string &uri) { return put_str("brain_uri", uri); }
esp_err_t Settings::set_brain_auth(const std::string &token) { return put_str("brain_auth", token); }

void Settings::log_dump()
{
    LOG_I(TAG, "input_mode=%s brightness=%u volume=%u mic_gain=%u dB; dim %u s, off %u s, sleep %u min",
          input_mode_name(input_mode()), brightness(), volume(), mic_gain_db(), dim_s(), off_s(), sleep_min());
    const std::string ssid = wifi_ssid();
    LOG_I(TAG, "transport=%s wifi_ssid=\"%s\" (password %s) brain_uri=\"%s\" (auth %s) name=\"%s\"",
          transport_name(transport()), ssid.c_str(), wifi_psk().empty() ? "unset" : "set", brain_uri().c_str(),
          brain_auth().empty() ? "unset" : "set", device_name().c_str());
}

}  // namespace settings
