#include "session/local_screens.hpp"

#include <cstdio>

namespace session {

using namespace screen_model;

namespace {

Screen text_screen(uint16_t sid, const char *title, const std::string &body, const char *footer)
{
    Screen s;
    s.sid = sid;
    s.title = title;
    s.local = true;
    TextPage t;
    t.body.assign(body.data(), body.size());
    t.footer = footer;
    t.follow = false;
    s.body = std::move(t);
    return s;
}

}  // namespace

Screen boot_screen() { return text_screen(kSidBoot, "Pocket", "starting...", ""); }

Screen provisioning_screen()
{
    return text_screen(kSidProvision, "Setup",
                       "No Wi-Fi or brain address set.\n\nOver the USB console:\n  wifi set <ssid> <pass>\n  brain set "
                       "ws://host:8765\nthen reboot.",
                       "both buttons: settings");
}

namespace {

std::string ble_body(const LinkStatus &link, const std::string &note)
{
    std::string b = "Bluetooth: ";
    char buf[40];
    switch (link.ble) {
    case BleState::Off:
        if (link.backoff_ms) {
            std::snprintf(buf, sizeof(buf), "paused\n  retry in %lu s", static_cast<unsigned long>((link.backoff_ms + 999) / 1000));
            b += buf;
        } else {
            b += "starting...";
        }
        break;
    case BleState::Stopped: b += "stopped\n  (console: link connect)"; break;
    case BleState::Advertising:
        b += "advertising\n  as \"";
        b += link.name;
        b += "\"\n  pair from the phone or laptop";
        if (link.bonds) {
            std::snprintf(buf, sizeof(buf), "\n  %u bonded", link.bonds);
            b += buf;
        }
        break;
    case BleState::Connected:
        b += link.peer;
        b += link.encrypted ? "\n  secure link" : "\n  connected, not secure yet";
        break;
    case BleState::Pairing:
        std::snprintf(buf, sizeof(buf), "pairing\n  code %03lu %03lu", static_cast<unsigned long>(link.passkey / 1000),
                      static_cast<unsigned long>(link.passkey % 1000));
        b += buf;
        break;
    case BleState::Up:
        b += link.peer;
        std::snprintf(buf, sizeof(buf), "\n  secure, mtu %u", link.mtu);
        b += buf;
        break;
    }
    b += "\nBrain: ";
    switch (link.ble) {
    case BleState::Up: b += "connected"; break;
    case BleState::Connected:
    case BleState::Pairing: b += "waiting for the brain"; break;
    default: b += "not connected"; break;
    }
    if (!note.empty()) {
        b += "\n";
        b += note;
    }
    return b;
}

}  // namespace

std::string disconnected_body(const LinkStatus &link, const std::string &uri, const std::string &note)
{
    if (link.transport == Transport::Ble) {
        return ble_body(link, note);
    }
    std::string b = "Wi-Fi: ";
    switch (link.wifi) {
    case WifiState::Off: b += "off"; break;
    case WifiState::Joining: b += "joining "; b += link.ssid; break;
    case WifiState::Up: b += link.ip; break;
    case WifiState::Failed:
        b += link.ssid;
        b += "\n  ";
        b += link.wifi_detail[0] ? link.wifi_detail : "failed";
        break;
    }
    b += "\nBrain: ";
    b += uri.empty() ? "not set" : uri;
    b += "\n  ";
    switch (link.ws) {
    case WsState::Off: b += link.wifi == WifiState::Up ? "idle" : "waiting for Wi-Fi"; break;
    case WsState::Connecting: b += "connecting..."; break;
    case WsState::Up: b += "connected"; break;
    case WsState::Backoff: {
        char buf[32];
        std::snprintf(buf, sizeof(buf), "retry in %lu s", static_cast<unsigned long>((link.backoff_ms + 999) / 1000));
        b += buf;
        break;
    }
    case WsState::Held: b += "paused"; break;
    }
    if (!note.empty()) {
        b += "\n";
        b += note;
    }
    return b;
}

Screen disconnected_screen(const LinkStatus &link, const std::string &uri, const std::string &note)
{
    return text_screen(kSidDisconnected, "Pocket", disconnected_body(link, uri, note), "both buttons: settings");
}

Screen pairing_screen(const LinkStatus &link)
{
    char body[120];
    std::snprintf(body, sizeof(body), "Enter this code on the\nphone or laptop:\n\n     %03lu %03lu\n\n%s",
                  static_cast<unsigned long>(link.passkey / 1000), static_cast<unsigned long>(link.passkey % 1000),
                  link.peer[0] ? link.peer : "");
    return text_screen(kSidPairing, "Pairing", body, "");
}

std::string settings_value(const DeviceSettings &s, int idx)
{
    char buf[16];
    switch (idx) {
    case kSettingsInput: return protocol::input_mode_name(s.input_mode);
    case kSettingsBrightness: std::snprintf(buf, sizeof(buf), "%u", s.brightness); return buf;
    case kSettingsVolume: std::snprintf(buf, sizeof(buf), "%u", s.volume); return buf;
    case kSettingsMicGain: std::snprintf(buf, sizeof(buf), "%u dB", s.mic_gain_db); return buf;
    default: return "";
    }
}

Screen settings_screen(const DeviceSettings &s)
{
    Screen scr;
    scr.sid = kSidSettings;
    scr.title = "Settings";
    scr.local = true;
    ListMenu l;
    l.items.push_back({"input", "Input", settings_value(s, kSettingsInput)});
    l.items.push_back({"bright", "Brightness", settings_value(s, kSettingsBrightness)});
    l.items.push_back({"volume", "Volume", settings_value(s, kSettingsVolume)});
    l.items.push_back({"gain", "Mic gain", settings_value(s, kSettingsMicGain)});
    l.items.push_back({"back", "Back", ""});
    scr.body = std::move(l);
    return scr;
}

}  // namespace session
