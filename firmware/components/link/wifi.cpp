#include "wifi.hpp"

#include <cstdio>
#include <cstring>
#include "core/log.hpp"
#include "core/psram.hpp"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"

namespace brainlink::wifi {

namespace {

const char *TAG = "wifi";
constexpr uint32_t kRetryDelayMs = 2000;

Callbacks g_cb;
esp_netif_t *g_netif = nullptr;
esp_timer_handle_t g_retry = nullptr;
bool g_scan_pending = false;    // a diagnostic scan runs before the next connect
bool g_scanned_once = false;
bool g_stopped = false;         // stop() was called: no more retries
int g_last_reason = 0;
char g_ssid[33] = {};

void log_scan_results()
{
    uint16_t n = 0;
    esp_wifi_scan_get_ap_num(&n);
    if (n == 0) {
        LOG_W(TAG, "scan: no networks seen on 2.4 GHz");
        return;
    }
    uint16_t take = n > 20 ? 20 : n;
    auto *recs = static_cast<wifi_ap_record_t *>(core::psram_malloc(sizeof(wifi_ap_record_t) * take));
    if (!recs) {
        esp_wifi_clear_ap_list();
        return;
    }
    if (esp_wifi_scan_get_ap_records(&take, recs) == ESP_OK) {
        LOG_I(TAG, "scan: %u networks (showing %u)", n, take);
        for (uint16_t i = 0; i < take; i++) {
            const char *ssid = reinterpret_cast<const char *>(recs[i].ssid);
            LOG_I(TAG, "  %-32s ch %2d  %4d dBm  auth %d%s", ssid[0] ? ssid : "<hidden>", recs[i].primary, recs[i].rssi,
                  static_cast<int>(recs[i].authmode), std::strcmp(ssid, g_ssid) == 0 ? "  <- ours" : "");
        }
    }
    core::psram_free(recs);
}

void retry_cb(void *)
{
    if (g_cb.on_joining) {
        g_cb.on_joining(g_cb.arg);
    }
    const esp_err_t err = esp_wifi_connect();
    if (err != ESP_OK) {
        LOG_W(TAG, "connect: %s", esp_err_to_name(err));
    }
}

void schedule_retry()
{
    if (g_retry && !g_stopped) {
        esp_timer_stop(g_retry);
        esp_timer_start_once(g_retry, static_cast<uint64_t>(kRetryDelayMs) * 1000);
    }
}

void on_wifi_event(void *, esp_event_base_t, int32_t id, void *data)
{
    switch (id) {
    case WIFI_EVENT_STA_START:
        LOG_I(TAG, "joining \"%s\"", g_ssid);
        if (g_cb.on_joining) {
            g_cb.on_joining(g_cb.arg);
        }
        esp_wifi_connect();
        break;
    case WIFI_EVENT_STA_CONNECTED: {
        const auto *ev = static_cast<wifi_event_sta_connected_t *>(data);
        LOG_I(TAG, "associated with \"%.*s\" on channel %d", ev->ssid_len, reinterpret_cast<const char *>(ev->ssid),
              ev->channel);
        break;
    }
    case WIFI_EVENT_STA_DISCONNECTED: {
        const auto *ev = static_cast<wifi_event_sta_disconnected_t *>(data);
        g_last_reason = ev->reason;
        char detail[24];
        std::snprintf(detail, sizeof(detail), "%s (%d)", reason_name(ev->reason), ev->reason);
        LOG_W(TAG, "disconnected: %s, rssi %d", detail, ev->rssi);
        if (g_cb.on_down) {
            g_cb.on_down(g_cb.arg, ev->reason, detail);
        }
        // The first "no AP found" gets a scan so the log shows what the
        // radio does see (the SSID may be 5 GHz only).
        if (!g_scanned_once && (ev->reason == WIFI_REASON_NO_AP_FOUND ||
                                ev->reason == WIFI_REASON_NO_AP_FOUND_W_COMPATIBLE_SECURITY ||
                                ev->reason == WIFI_REASON_NO_AP_FOUND_IN_AUTHMODE_THRESHOLD ||
                                ev->reason == WIFI_REASON_NO_AP_FOUND_IN_RSSI_THRESHOLD)) {
            g_scanned_once = true;
            g_scan_pending = true;
            if (esp_wifi_scan_start(nullptr, false) == ESP_OK) {
                break;
            }
            g_scan_pending = false;
        }
        schedule_retry();
        break;
    }
    case WIFI_EVENT_SCAN_DONE:
        if (g_scan_pending) {
            g_scan_pending = false;
            log_scan_results();
            schedule_retry();
        }
        break;
    default:
        break;
    }
}

void on_ip_event(void *, esp_event_base_t, int32_t id, void *data)
{
    if (id == IP_EVENT_STA_GOT_IP) {
        const auto *ev = static_cast<ip_event_got_ip_t *>(data);
        char ip[16];
        std::snprintf(ip, sizeof(ip), IPSTR, IP2STR(&ev->ip_info.ip));
        LOG_I(TAG, "up: ip %s gw " IPSTR, ip, IP2STR(&ev->ip_info.gw));
        if (g_cb.on_up) {
            g_cb.on_up(g_cb.arg, ip);
        }
    } else if (id == IP_EVENT_STA_LOST_IP) {
        LOG_W(TAG, "lost ip");
        if (g_cb.on_down) {
            g_cb.on_down(g_cb.arg, 0, "lost ip");
        }
    }
}

}  // namespace

const char *reason_name(int reason)
{
    switch (reason) {
    case WIFI_REASON_UNSPECIFIED: return "unspecified";
    case WIFI_REASON_AUTH_EXPIRE: return "auth expired";
    case WIFI_REASON_AUTH_LEAVE: return "auth leave";
    case WIFI_REASON_ASSOC_EXPIRE: return "assoc expired";
    case WIFI_REASON_ASSOC_TOOMANY: return "assoc too many";
    case WIFI_REASON_NOT_AUTHED: return "not authed";
    case WIFI_REASON_NOT_ASSOCED: return "not assoced";
    case WIFI_REASON_ASSOC_LEAVE: return "assoc leave";
    case WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT: return "handshake timeout";
    case WIFI_REASON_BEACON_TIMEOUT: return "beacon timeout";
    case WIFI_REASON_NO_AP_FOUND: return "no AP found";
    case WIFI_REASON_AUTH_FAIL: return "auth failed";
    case WIFI_REASON_ASSOC_FAIL: return "assoc failed";
    case WIFI_REASON_HANDSHAKE_TIMEOUT: return "handshake timeout";
    case WIFI_REASON_CONNECTION_FAIL: return "connection failed";
    case WIFI_REASON_AP_TSF_RESET: return "AP tsf reset";
    case WIFI_REASON_ROAMING: return "roaming";
    case WIFI_REASON_NO_AP_FOUND_W_COMPATIBLE_SECURITY: return "no AP w/ security";
    case WIFI_REASON_NO_AP_FOUND_IN_AUTHMODE_THRESHOLD: return "no AP in authmode";
    case WIFI_REASON_NO_AP_FOUND_IN_RSSI_THRESHOLD: return "no AP in rssi";
    default: return "reason";
    }
}

esp_err_t init(const std::string &ssid, const std::string &psk, const std::string &hostname, const Callbacks &cb)
{
    g_cb = cb;
    std::strncpy(g_ssid, ssid.c_str(), sizeof(g_ssid) - 1);

    esp_err_t err = esp_netif_init();
    if (err != ESP_OK) {
        return err;
    }
    err = esp_event_loop_create_default();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        return err;
    }
    g_netif = esp_netif_create_default_wifi_sta();
    if (!g_netif) {
        return ESP_FAIL;
    }
    if (!hostname.empty()) {
        esp_netif_set_hostname(g_netif, hostname.c_str());
    }

    wifi_init_config_t init_cfg = WIFI_INIT_CONFIG_DEFAULT();
    err = esp_wifi_init(&init_cfg);
    if (err != ESP_OK) {
        return err;
    }
    esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &on_wifi_event, nullptr, nullptr);
    esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &on_ip_event, nullptr, nullptr);
    esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_LOST_IP, &on_ip_event, nullptr, nullptr);

    esp_timer_create_args_t targs = {};
    targs.callback = &retry_cb;
    targs.name = "wifi_retry";
    esp_timer_create(&targs, &g_retry);

    wifi_config_t wc = {};
    std::strncpy(reinterpret_cast<char *>(wc.sta.ssid), ssid.c_str(), sizeof(wc.sta.ssid) - 1);
    std::strncpy(reinterpret_cast<char *>(wc.sta.password), psk.c_str(), sizeof(wc.sta.password) - 1);
    wc.sta.threshold.authmode = psk.empty() ? WIFI_AUTH_OPEN : WIFI_AUTH_WPA2_PSK;
    wc.sta.pmf_cfg.capable = true;
    wc.sta.pmf_cfg.required = false;
    wc.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;    // find the 2.4 GHz radio of a dual-band SSID
    wc.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    wc.sta.failure_retry_cnt = 2;

    err = esp_wifi_set_storage(WIFI_STORAGE_RAM);
    if (err != ESP_OK) {
        return err;
    }
    err = esp_wifi_set_mode(WIFI_MODE_STA);
    if (err != ESP_OK) {
        return err;
    }
    err = esp_wifi_set_config(WIFI_IF_STA, &wc);
    if (err != ESP_OK) {
        return err;
    }
    err = esp_wifi_start();
    if (err != ESP_OK) {
        return err;
    }
    esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
    return ESP_OK;
}

void set_power_save(bool low_latency) { esp_wifi_set_ps(low_latency ? WIFI_PS_NONE : WIFI_PS_MIN_MODEM); }

void stop()
{
    g_stopped = true;
    if (g_retry) {
        esp_timer_stop(g_retry);
    }
    esp_wifi_disconnect();
    const esp_err_t err = esp_wifi_stop();
    LOG_I(TAG, "stopped: %s", esp_err_to_name(err));
}

void scan_log()
{
    const esp_err_t err = esp_wifi_scan_start(nullptr, true);
    if (err != ESP_OK) {
        LOG_W(TAG, "scan: %s (connected stations scan while associated; try again)", esp_err_to_name(err));
        return;
    }
    log_scan_results();
}

int rssi()
{
    wifi_ap_record_t rec;
    if (esp_wifi_sta_get_ap_info(&rec) != ESP_OK) {
        return 0;
    }
    return rec.rssi;
}

}  // namespace brainlink::wifi
