#pragma once
// The device-local screens, built as ordinary screen-model screens so the
// renderer does not know they are local.
#include <string>
#include "screen_model/types.hpp"
#include "session/core.hpp"

namespace session {

screen_model::Screen boot_screen();
screen_model::Screen provisioning_screen();
std::string disconnected_body(const LinkStatus &link, const std::string &uri, const std::string &note);
screen_model::Screen disconnected_screen(const LinkStatus &link, const std::string &uri, const std::string &note);
// BLE pairing in progress: the passkey the central must type.
screen_model::Screen pairing_screen(const LinkStatus &link);

constexpr int kSettingsInput = 0;
constexpr int kSettingsBrightness = 1;
constexpr int kSettingsVolume = 2;
constexpr int kSettingsMicGain = 3;
constexpr int kSettingsBack = 4;
constexpr int kSettingsCount = 5;
std::string settings_value(const DeviceSettings &s, int idx);
screen_model::Screen settings_screen(const DeviceSettings &s);

}  // namespace session
