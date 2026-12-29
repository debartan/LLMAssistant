#pragma once
// Power policy for a device that is mostly waiting: the screen dims after
// `dim_s` without input, goes dark after `off_s`, and on battery the chip
// then drops to 80 MHz with automatic light sleep (Wi-Fi in modem sleep).
// After `sleep_min` more minutes on battery the device deep-sleeps and wakes
// on BOOT or a touch (full reboot, session token kept in RTC memory). Audio
// in either direction and brain-driven screen changes count as activity.
// The battery is polled from the AXP2101 and handed on for the status bar.
//
// On USB power the chip stays at full speed with light sleep blocked even
// when the screen is off: the USB Serial/JTAG console cannot survive light
// sleep (the host keeps a dead port until the board is replugged), and a
// charged device has nothing to save. `power usb-ignore on` lifts that for
// bench tests of the battery policy.
//
// Runs its own task. Everything that belongs to another task (display
// commands, the input gate, the session) goes through the hooks, which are
// called on the power task.
#include <atomic>
#include <cstddef>
#include <cstdint>
#include "audio/audio.hpp"
#include "board/board.hpp"
#include "core/result.hpp"
#include "esp_pm.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs.h"
#include "power/axp2101.hpp"
#include "settings/settings.hpp"

namespace power {

enum class State : uint8_t { Active, Dim, ScreenOff, Sleeping };
const char *state_name(State s);

// What the rest of the device needs to know about the battery.
struct Battery {
    int8_t pct = -1;        // -1 none
    bool charging = false;
    bool usb = true;
};

struct Timers {
    uint8_t dim_s = 20;      // 0 disables dimming and the screen-off step
    uint8_t off_s = 60;
    uint8_t sleep_min = 10;  // 0 never deep-sleeps
};

struct Hooks {
    // Display power and brightness; the ui task owns the panel.
    void (*screen)(bool on, uint8_t brightness, uint32_t request_ms, void *ctx) = nullptr;
    // While the screen is off, the input task swallows the waking press.
    void (*input_gate)(bool screen_off, void *ctx) = nullptr;
    void (*battery)(const Battery &b, void *ctx) = nullptr;
    void (*slow_tick)(bool slow, void *ctx) = nullptr;                    // session tick cadence
    void (*before_sleep)(bool deep, void *ctx) = nullptr;                 // link down, token to RTC memory
    // ui task: DISPOFF then SLPIN, acknowledged; false on timeout. The panel
    // IO is not safe for two tasks, so the power task never drives it itself.
    bool (*panel_sleep)(uint32_t timeout_ms, void *ctx) = nullptr;
    void (*low_battery)(int8_t pct, bool critical, void *ctx) = nullptr;  // banner, then power off
    bool (*link_connected)(void *ctx) = nullptr;                          // for the low-power test record
    void *ctx = nullptr;
};

struct Config {
    board::Board *board = nullptr;
    audio::Audio *audio = nullptr;          // null when the codec failed
    settings::Settings *settings = nullptr;
    Hooks hooks;
};

struct Stats {
    uint32_t dims = 0;
    uint32_t offs = 0;
    uint32_t wakes = 0;
    uint32_t pmu_errors = 0;
    uint32_t low_power_entries = 0;     // times the locks were released
    uint32_t last_wake_latency_ms = 0;  // request to display-on, as reported by the ui task
};

// One boot as remembered in NVS (the last three are kept, so a bench reset
// does not erase the evidence of the boot before it).
struct BootRecord {
    uint32_t number = 0;      // 0 = none
    uint8_t reset_reason = 0; // esp_reset_reason_t
    uint8_t wake_cause = 0;   // esp_sleep_wakeup_cause_t
};

class PowerManager {
public:
    // Longest session token kept in RTC memory across a deep sleep; main
    // checks it against the session's own bound.
    static constexpr std::size_t kRtcTokenMax = 64;

    // Dynamic frequency scaling and light sleep. Call before any other task
    // runs; takes the locks that keep the chip at full speed while Active.
    core::Result<void> init_early(bool light_sleep);
    core::Result<void> start(const Config &cfg);

    // Any task.
    void note_input();         // a press or touch: wake, restart the timers
    void note_attention();     // the brain showed a screen or popup
    void request(State s);     // console: Active (wake), Dim, ScreenOff
    void report_wake_latency(uint32_t ms) { stats_.last_wake_latency_ms = ms; }

    // Ordered shutdowns. Both run to completion on the calling task.
    void deep_sleep(uint32_t wake_after_s);   // 0: wake on BOOT or touch only
    void power_off();
    // Bench test of the battery-only low-power mode while on USB: releases
    // the locks for `seconds` (light sleep as asked), records the outcome in
    // NVS and restarts, because the USB console does not survive it.
    void low_power_test(uint32_t seconds, bool light_sleep);

    void set_usb_ignore(bool on, uint32_t bench_wake_s);  // treat USB as absent (bench test of the sleep policy)
    void set_light_sleep(bool on);
    void set_timers(const Timers &t);                     // saved to settings

    State state() const { return state_.load(); }
    Timers timers() const { return timers_; }
    Battery battery() const;
    PmuStatus pmu_status() const;
    Stats stats() const { return stats_; }
    Axp2101 *pmu() { return pmu_; }
    uint32_t wake_request_ms() const { return wake_req_ms_.load(); }
    bool low_power_allowed() const;    // battery, or usb-ignore

    void print_status();
    void dump();
    int console(int argc, char **argv);

    // Deep-sleep bookkeeping kept in RTC memory across the sleep reboot.
    static bool woke_from_deep_sleep();
    static const char *wake_cause_name();
    static const char *rtc_token();                // empty unless woke_from_deep_sleep()
    static void rtc_store_token(const char *token);

private:
    static void task_entry(void *arg);
    void loop();
    void enter(State s, uint32_t now);
    void poll_pmu(uint32_t now, bool force);
    bool audio_busy() const;
    void hold_full_speed(bool on);
    void prepare_sleep(bool deep);
    void record_boot();
    void nvs_set_u8(const char *key, uint8_t v);
    void nvs_set_u32(const char *key, uint32_t v);

    Config cfg_;
    Axp2101 *pmu_ = nullptr;
    TaskHandle_t task_ = nullptr;
    std::atomic<State> state_{State::Active};
    std::atomic<bool> wake_req_{false};
    std::atomic<uint32_t> wake_req_ms_{0};
    std::atomic<uint8_t> request_{0};        // console request, 1 + State
    Timers timers_;
    bool usb_ignore_ = false;
    std::atomic<bool> lp_test_running_{false};   // low_power_test in progress: the policy must not deep-sleep
    uint32_t bench_wake_s_ = 0;
    bool light_sleep_ = true;
    bool full_speed_ = true;
    bool audio_suspended_by_us_ = false;
    uint32_t last_activity_ms_ = 0;
    uint32_t state_since_ms_ = 0;
    uint32_t pmu_polled_ms_ = 0;
    PmuStatus pmu_status_;
    bool pmu_ok_ = false;
    Battery battery_;
    bool battery_valid_ = false;
    bool low_warned_ = false;
    uint32_t critical_since_ms_ = 0;
    Stats stats_;
    esp_pm_lock_handle_t cpu_lock_ = nullptr;
    esp_pm_lock_handle_t sleep_lock_ = nullptr;
    nvs_handle_t nvs_ = 0;
    BootRecord boots_[3];                    // [0] this boot, [1] the one before, [2] before that
    uint32_t deep_sleep_wakes_ = 0;          // NVS count
    uint8_t lp_test_state_ = 0;              // NVS: 0 none, 1 started, 2 finished
    uint16_t lp_test_s_ = 0;
    uint8_t lp_test_link_ = 0;
    uint8_t lp_test_sleep_ = 0;
    mutable portMUX_TYPE mux_ = portMUX_INITIALIZER_UNLOCKED;
};

}  // namespace power
