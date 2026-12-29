#pragma once
// Wi-Fi station management for the link: join, rejoin with a short delay,
// log the disconnect reason by name, scan on request. Internal to the
// component.
#include <string>
#include "esp_err.h"

namespace brainlink::wifi {

struct Callbacks {
    void (*on_joining)(void *arg) = nullptr;                               // a connect attempt started
    void (*on_up)(void *arg, const char *ip) = nullptr;                    // got an address
    void (*on_down)(void *arg, int reason, const char *detail) = nullptr;  // disconnected or failed
    void *arg = nullptr;
};

esp_err_t init(const std::string &ssid, const std::string &psk, const std::string &hostname, const Callbacks &cb);
void set_power_save(bool low_latency);
void stop();                     // disconnect and stop the station; no reconnects afterwards
void scan_log();                 // blocking; not from the event task
const char *reason_name(int reason);
int rssi();                      // 0 when not connected

}  // namespace brainlink::wifi
