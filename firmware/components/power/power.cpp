#include "power/power.hpp"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "board/pins.hpp"
#include "core/log.hpp"
#include "driver/gpio.h"
#include "esp_attr.h"
#include "esp_lcd_panel_ops.h"
#include "esp_sleep.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "sdkconfig.h"

namespace power {

namespace {

const char *TAG = "power";
constexpr uint32_t kTickActiveMs = 250;
constexpr uint32_t kTickOffMs = 1000;
constexpr uint32_t kPmuPollMs = 10000;
constexpr uint32_t kPmuPollChargingMs = 5000;
constexpr uint8_t kDimFloorPct = 5;
constexpr int8_t kLowPct = 15;
constexpr int8_t kCriticalPct = 5;
constexpr uint16_t kCriticalMv = 3450;   // cell voltage that must agree with the gauge before a power-off
constexpr uint16_t kVbatMinMv = 2500;    // outside this window the VBAT ADC is off or no cell (16372 mV)
constexpr uint16_t kVbatMaxMv = 4600;
constexpr uint32_t kCriticalGraceMs = 10000;
constexpr uint32_t kPanelSleepTimeoutMs = 500;
constexpr uint32_t kRtcMagic = 0x504f5731;  // "POW1"
const char *kNvsNamespace = "power";

uint32_t now_ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }

// Survives deep sleep (not a power loss): the session token for a resume.
RTC_DATA_ATTR uint32_t s_rtc_magic;
RTC_DATA_ATTR char s_rtc_token[PowerManager::kRtcTokenMax + 1];
RTC_DATA_ATTR uint32_t s_rtc_sleeps;

const char *reset_reason_name(uint8_t r)
{
    switch (static_cast<esp_reset_reason_t>(r)) {
    case ESP_RST_POWERON: return "power-on or reset pin";
    case ESP_RST_EXT: return "external";
    case ESP_RST_SW: return "software restart";
    case ESP_RST_PANIC: return "panic";
    case ESP_RST_INT_WDT: return "interrupt watchdog";
    case ESP_RST_TASK_WDT: return "task watchdog";
    case ESP_RST_WDT: return "watchdog";
    case ESP_RST_DEEPSLEEP: return "deep-sleep wake";
    case ESP_RST_BROWNOUT: return "brownout";
    case ESP_RST_SDIO: return "sdio";
    case ESP_RST_USB: return "usb";
    case ESP_RST_JTAG: return "jtag";
    case ESP_RST_EFUSE: return "efuse";
    case ESP_RST_PWR_GLITCH: return "power glitch";
    case ESP_RST_CPU_LOCKUP: return "cpu lockup";
    default: return "unknown";
    }
}

const char *wake_name(uint8_t c)
{
    switch (static_cast<esp_sleep_wakeup_cause_t>(c)) {
    case ESP_SLEEP_WAKEUP_UNDEFINED: return "none";
    case ESP_SLEEP_WAKEUP_EXT0: return "BOOT button";
    case ESP_SLEEP_WAKEUP_EXT1: return "touch";
    case ESP_SLEEP_WAKEUP_TIMER: return "timer";
    case ESP_SLEEP_WAKEUP_GPIO: return "gpio";
    default: return "other";
    }
}

}  // namespace

const char *state_name(State s)
{
    switch (s) {
    case State::Active: return "active";
    case State::Dim: return "dim";
    case State::ScreenOff: return "screen-off";
    case State::Sleeping: return "sleeping";
    }
    return "?";
}

// ------------------------------------------------------------ RTC memory

bool PowerManager::woke_from_deep_sleep()
{
    const esp_sleep_wakeup_cause_t c = esp_sleep_get_wakeup_cause();
    return c == ESP_SLEEP_WAKEUP_EXT0 || c == ESP_SLEEP_WAKEUP_EXT1 || c == ESP_SLEEP_WAKEUP_TIMER ||
           c == ESP_SLEEP_WAKEUP_GPIO;
}

const char *PowerManager::wake_cause_name()
{
    if (!woke_from_deep_sleep()) {
        return reset_reason_name(static_cast<uint8_t>(esp_reset_reason()));
    }
    return wake_name(static_cast<uint8_t>(esp_sleep_get_wakeup_cause()));
}

const char *PowerManager::rtc_token()
{
    if (!woke_from_deep_sleep() || s_rtc_magic != kRtcMagic) {
        return "";
    }
    s_rtc_token[sizeof(s_rtc_token) - 1] = '\0';
    return s_rtc_token;
}

void PowerManager::rtc_store_token(const char *token)
{
    std::strncpy(s_rtc_token, token ? token : "", sizeof(s_rtc_token) - 1);
    s_rtc_token[sizeof(s_rtc_token) - 1] = '\0';
    s_rtc_magic = kRtcMagic;
}

// ------------------------------------------------------------- NVS record

void PowerManager::nvs_set_u8(const char *key, uint8_t v)
{
    if (nvs_) {
        ::nvs_set_u8(nvs_, key, v);
        nvs_commit(nvs_);
    }
}

void PowerManager::nvs_set_u32(const char *key, uint32_t v)
{
    if (nvs_) {
        ::nvs_set_u32(nvs_, key, v);
        nvs_commit(nvs_);
    }
}

void PowerManager::record_boot()
{
    if (nvs_open(kNvsNamespace, NVS_READWRITE, &nvs_) != ESP_OK) {
        nvs_ = 0;
        LOG_W(TAG, "nvs unavailable: no boot history");
        return;
    }
    // Shift the history and store this boot. Each record is one u32 word:
    // number << 8 | reset reason << 4 | wake cause (both fit in 4 bits? no:
    // reset reasons go above 15), so two words per record.
    static const char *kNum[3] = {"b0n", "b1n", "b2n"};
    static const char *kInfo[3] = {"b0i", "b1i", "b2i"};
    for (int i = 0; i < 3; i++) {
        uint32_t n = 0, info = 0;
        if (nvs_get_u32(nvs_, kNum[i], &n) == ESP_OK && nvs_get_u32(nvs_, kInfo[i], &info) == ESP_OK) {
            boots_[i].number = n;
            boots_[i].reset_reason = static_cast<uint8_t>(info & 0xff);
            boots_[i].wake_cause = static_cast<uint8_t>((info >> 8) & 0xff);
        }
    }
    nvs_get_u32(nvs_, "ds_wakes", &deep_sleep_wakes_);
    ::nvs_get_u8(nvs_, "lp_state", &lp_test_state_);
    uint16_t s = 0;
    if (nvs_get_u16(nvs_, "lp_s", &s) == ESP_OK) {
        lp_test_s_ = s;
    }
    ::nvs_get_u8(nvs_, "lp_link", &lp_test_link_);
    ::nvs_get_u8(nvs_, "lp_sleep", &lp_test_sleep_);

    boots_[2] = boots_[1];
    boots_[1] = boots_[0];
    boots_[0].number = boots_[1].number + 1;
    boots_[0].reset_reason = static_cast<uint8_t>(esp_reset_reason());
    boots_[0].wake_cause = static_cast<uint8_t>(esp_sleep_get_wakeup_cause());
    if (woke_from_deep_sleep()) {
        deep_sleep_wakes_++;
        nvs_set_u32("ds_wakes", deep_sleep_wakes_);
    }
    for (int i = 0; i < 3; i++) {
        if (boots_[i].number) {
            ::nvs_set_u32(nvs_, kNum[i], boots_[i].number);
            ::nvs_set_u32(nvs_, kInfo[i], static_cast<uint32_t>(boots_[i].reset_reason) |
                                              (static_cast<uint32_t>(boots_[i].wake_cause) << 8));
        }
    }
    nvs_commit(nvs_);
}

// ------------------------------------------------------------------ setup

core::Result<void> PowerManager::init_early(bool light_sleep)
{
    light_sleep_ = light_sleep;
    record_boot();
#if CONFIG_PM_ENABLE
    esp_pm_config_t pm = {};
    pm.max_freq_mhz = CONFIG_ESP_DEFAULT_CPU_FREQ_MHZ;
    pm.min_freq_mhz = 80;  // APB stays at 80 MHz, so the peripherals never notice
    pm.light_sleep_enable = light_sleep;
    CORE_CHECK(esp_pm_configure(&pm));
    CORE_CHECK(esp_pm_lock_create(ESP_PM_CPU_FREQ_MAX, 0, "screen_on", &cpu_lock_));
    CORE_CHECK(esp_pm_lock_create(ESP_PM_NO_LIGHT_SLEEP, 0, "screen_on", &sleep_lock_));
    CORE_CHECK(esp_pm_lock_acquire(cpu_lock_));
    CORE_CHECK(esp_pm_lock_acquire(sleep_lock_));
    full_speed_ = true;
    LOG_I(TAG, "pm: %d/%d MHz, light sleep %s; boot #%lu by %s (%lu deep-sleep wakes so far)", pm.max_freq_mhz,
          pm.min_freq_mhz, light_sleep ? "on" : "off", static_cast<unsigned long>(boots_[0].number), wake_cause_name(),
          static_cast<unsigned long>(deep_sleep_wakes_));
#else
    LOG_W(TAG, "pm: CONFIG_PM_ENABLE is off; no frequency scaling or light sleep");
#endif
    if (s_rtc_magic != kRtcMagic) {
        s_rtc_sleeps = 0;
        s_rtc_token[0] = '\0';
    }
    if (lp_test_state_ == 1) {
        LOG_W(TAG, "the last low-power test (%u s, light sleep %s) never finished: the device hung or was reset",
              lp_test_s_, lp_test_sleep_ ? "on" : "off");
    } else if (lp_test_state_ == 2) {
        LOG_I(TAG, "the last low-power test ran %u s with light sleep %s; the link was %s at the end", lp_test_s_,
              lp_test_sleep_ ? "on" : "off", lp_test_link_ ? "up" : "down");
    }
    return core::Result<void>::success();
}

core::Result<void> PowerManager::start(const Config &cfg)
{
    cfg_ = cfg;
    if (cfg_.settings) {
        timers_.dim_s = cfg_.settings->dim_s();
        timers_.off_s = cfg_.settings->off_s();
        timers_.sleep_min = cfg_.settings->sleep_min();
    }
    if (cfg_.board) {
        pmu_ = new Axp2101(*cfg_.board);
        pmu_ok_ = pmu_->present();
        if (!pmu_ok_) {
            LOG_W(TAG, "AXP2101 absent: no battery readings, no power off, no low-power mode");
        }
    }
    // Light sleep wakes on the two RTC-capable inputs so a press is not
    // left waiting for the next poll.
    gpio_wakeup_enable(board::pins::BOOT_BUTTON, GPIO_INTR_LOW_LEVEL);
    if (cfg_.board && cfg_.board->touch_ok()) {
        gpio_wakeup_enable(board::pins::TOUCH_INT, GPIO_INTR_LOW_LEVEL);
    }
    esp_sleep_enable_gpio_wakeup();

    last_activity_ms_ = state_since_ms_ = now_ms();
    poll_pmu(last_activity_ms_, true);
    if (xTaskCreatePinnedToCore(&PowerManager::task_entry, "power", 4096, this, 3, &task_, 0) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    LOG_I(TAG, "timers: dim %u s, off %u s, deep sleep %u min on battery; low power %s", timers_.dim_s,
          timers_.off_s, timers_.sleep_min, low_power_allowed() ? "allowed (battery)" : "blocked (USB)");
    return core::Result<void>::success();
}

// ----------------------------------------------------------------- inputs

void PowerManager::note_input()
{
    wake_req_ms_.store(now_ms());
    wake_req_.store(true);
    if (task_) {
        xTaskNotifyGive(task_);
    }
}

void PowerManager::note_attention() { note_input(); }

void PowerManager::request(State s)
{
    request_.store(static_cast<uint8_t>(1 + static_cast<uint8_t>(s)));
    if (task_) {
        xTaskNotifyGive(task_);
    }
}

void PowerManager::set_usb_ignore(bool on, uint32_t bench_wake_s)
{
    usb_ignore_ = on;
    bench_wake_s_ = bench_wake_s;
    LOG_W(TAG, "usb-ignore %s%s", on ? "on: the policy treats USB as absent (the console dies when the screen goes off)" : "off",
          on && bench_wake_s ? "; bench: deep sleep wakes by timer" : "");
    if (task_) {
        xTaskNotifyGive(task_);
    }
}

void PowerManager::set_light_sleep(bool on)
{
    light_sleep_ = on;
#if CONFIG_PM_ENABLE
    esp_pm_config_t pm = {};
    pm.max_freq_mhz = CONFIG_ESP_DEFAULT_CPU_FREQ_MHZ;
    pm.min_freq_mhz = 80;
    pm.light_sleep_enable = on;
    const esp_err_t err = esp_pm_configure(&pm);
    LOG_I(TAG, "light sleep %s: %s", on ? "on" : "off", esp_err_to_name(err));
#endif
}

void PowerManager::set_timers(const Timers &t)
{
    timers_ = t;
    if (cfg_.settings) {
        cfg_.settings->set_dim_s(t.dim_s);
        cfg_.settings->set_off_s(t.off_s);
        cfg_.settings->set_sleep_min(t.sleep_min);
    }
    LOG_I(TAG, "timers: dim %u s, off %u s, deep sleep %u min on battery", t.dim_s, t.off_s, t.sleep_min);
}

bool PowerManager::low_power_allowed() const
{
    if (usb_ignore_) {
        return true;
    }
    portENTER_CRITICAL(&mux_);
    const bool usb = battery_.usb;
    portEXIT_CRITICAL(&mux_);
    return pmu_ok_ && !usb;
}

Battery PowerManager::battery() const
{
    portENTER_CRITICAL(&mux_);
    const Battery b = battery_;
    portEXIT_CRITICAL(&mux_);
    return b;
}

PmuStatus PowerManager::pmu_status() const
{
    portENTER_CRITICAL(&mux_);
    const PmuStatus s = pmu_status_;
    portEXIT_CRITICAL(&mux_);
    return s;
}

// ------------------------------------------------------------------- task

void PowerManager::task_entry(void *arg) { static_cast<PowerManager *>(arg)->loop(); }

bool PowerManager::audio_busy() const
{
    if (!cfg_.audio || !cfg_.audio->ready()) {
        return false;
    }
    if (cfg_.audio->capturing() || cfg_.audio->loopback()) {
        return true;
    }
    const audio::PlaybackStats p = cfg_.audio->playback_stats();
    return p.active || p.playing;
}

void PowerManager::hold_full_speed(bool on)
{
    if (on == full_speed_) {
        return;
    }
    full_speed_ = on;
#if CONFIG_PM_ENABLE
    if (on) {
        esp_pm_lock_acquire(cpu_lock_);
        esp_pm_lock_acquire(sleep_lock_);
    } else {
        stats_.low_power_entries++;
        esp_pm_lock_release(cpu_lock_);
        esp_pm_lock_release(sleep_lock_);
    }
#endif
    LOG_I(TAG, "%s", on ? "full speed" : "low power: 80 MHz, light sleep allowed");
}

void PowerManager::enter(State s, uint32_t now)
{
    const State from = state_.load();
    if (s == from) {
        return;
    }
    const uint8_t bright = cfg_.settings ? cfg_.settings->brightness() : 80;
    if (from == State::ScreenOff) {
        // Leaving the dark, whatever comes next: full speed, input flows
        // again, the codec comes back, the battery is re-read.
        hold_full_speed(true);
        if (cfg_.hooks.input_gate) {
            cfg_.hooks.input_gate(false, cfg_.hooks.ctx);
        }
        if (cfg_.hooks.slow_tick) {
            cfg_.hooks.slow_tick(false, cfg_.hooks.ctx);
        }
        // Whatever parked the codec (this task, or a stream start that lost
        // the race and the console), a wake brings it back: the flag alone
        // could go stale.
        if (cfg_.audio && (audio_suspended_by_us_ || cfg_.audio->suspended())) {
            cfg_.audio->resume();
        }
        audio_suspended_by_us_ = false;
        stats_.wakes++;
        poll_pmu(now, true);
    }
    switch (s) {
    case State::Active:
        if (cfg_.hooks.screen) {
            cfg_.hooks.screen(true, bright, wake_req_ms_.load(), cfg_.hooks.ctx);
        }
        break;
    case State::Dim:
        stats_.dims++;
        if (cfg_.hooks.screen) {
            const uint8_t dim = static_cast<uint8_t>(bright / 5 < kDimFloorPct ? kDimFloorPct : bright / 5);
            cfg_.hooks.screen(true, dim, 0, cfg_.hooks.ctx);
        }
        break;
    case State::ScreenOff:
        stats_.offs++;
        if (cfg_.hooks.screen) {
            cfg_.hooks.screen(false, 0, 0, cfg_.hooks.ctx);
        }
        if (cfg_.hooks.input_gate) {
            cfg_.hooks.input_gate(true, cfg_.hooks.ctx);
        }
        if (cfg_.hooks.slow_tick) {
            cfg_.hooks.slow_tick(true, cfg_.hooks.ctx);
        }
        // suspend() decides under the audio component's own lock: it backs
        // off (false) when a stream or capture started since audio_busy()
        // looked, and a stream that starts during it reopens the codec itself.
        if (cfg_.audio && !audio_busy() && cfg_.audio->suspend()) {
            audio_suspended_by_us_ = true;
        }
        if (low_power_allowed()) {
            hold_full_speed(false);
        }
        break;
    case State::Sleeping:
        break;
    }
    state_.store(s);
    state_since_ms_ = now;
    LOG_I(TAG, "%s -> %s after %lu ms", state_name(from), state_name(s), static_cast<unsigned long>(now - last_activity_ms_));
}

void PowerManager::poll_pmu(uint32_t now, bool force)
{
    if (!pmu_ok_) {
        return;
    }
    const uint32_t period = pmu_status_.charging ? kPmuPollChargingMs : kPmuPollMs;
    if (!force && now - pmu_polled_ms_ < period) {
        return;
    }
    pmu_polled_ms_ = now;
    auto r = pmu_->read_status();
    if (!r.ok()) {
        stats_.pmu_errors++;
        return;
    }
    const PmuStatus &s = r.value();
    Battery b;
    b.usb = s.vbus;
    b.charging = s.charging;
    b.pct = s.battery ? static_cast<int8_t>(s.percent) : -1;
    portENTER_CRITICAL(&mux_);
    pmu_status_ = s;
    const bool changed = !battery_valid_ || b.pct != battery_.pct || b.charging != battery_.charging ||
                         b.usb != battery_.usb;
    battery_ = b;
    battery_valid_ = true;
    portEXIT_CRITICAL(&mux_);
    if (changed && cfg_.hooks.battery) {
        cfg_.hooks.battery(b, cfg_.hooks.ctx);
    }
}

void PowerManager::loop()
{
    for (;;) {
        const State st = state_.load();
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(st == State::ScreenOff ? kTickOffMs : kTickActiveMs));
        const uint32_t now = now_ms();

        if (wake_req_.exchange(false)) {
            last_activity_ms_ = wake_req_ms_.load();
            if (state_.load() != State::Active) {
                enter(State::Active, now);
            }
        }
        if (const uint8_t req = request_.exchange(0); req != 0) {
            const State want = static_cast<State>(req - 1);
            if (want == State::Active) {
                last_activity_ms_ = now;
            } else if (want == State::Dim) {
                last_activity_ms_ = now - static_cast<uint32_t>(timers_.dim_s) * 1000;
            } else if (want == State::ScreenOff) {
                last_activity_ms_ = now - static_cast<uint32_t>(timers_.off_s) * 1000;
            }
            enter(want, now);
        }

        poll_pmu(now, false);

        if (audio_busy()) {
            last_activity_ms_ = now;
            if (state_.load() != State::Active) {
                enter(State::Active, now);  // a brain playback while dark: show the screen
            }
        }

        const uint32_t idle = now - last_activity_ms_;
        const uint32_t dim_ms = static_cast<uint32_t>(timers_.dim_s) * 1000;
        const uint32_t off_ms = static_cast<uint32_t>(timers_.off_s) * 1000;
        switch (state_.load()) {
        case State::Active:
            if (timers_.dim_s && idle >= dim_ms) {
                enter(State::Dim, now);
            }
            break;
        case State::Dim:
            if (idle >= off_ms) {
                enter(State::ScreenOff, now);
            }
            break;
        case State::ScreenOff:
            // USB plugged or unplugged while dark: follow it.
            hold_full_speed(!low_power_allowed());
            // Not during a low-power bench test: it has no timer wake armed,
            // and a deep sleep there would leave its NVS record at "never
            // finished".
            if (timers_.sleep_min && low_power_allowed() && !lp_test_running_.load() &&
                idle >= off_ms + static_cast<uint32_t>(timers_.sleep_min) * 60000) {
                deep_sleep(usb_ignore_ ? bench_wake_s_ : 0);
            }
            break;
        case State::Sleeping:
            break;
        }

        // Low battery: a banner once below 15 % from the gauge alone; power
        // off 10 s after 5 % only when the cell voltage agrees. The gauge has
        // never been trained on this cell (docs/HARDWARE_NOTES.md), so one
        // register must not switch the device off by itself; the PMU's own
        // VOFF still protects the cell if both readings are wrong.
        const Battery b = battery();
        const PmuStatus ps = pmu_status();
        const bool vbat_known = ps.vbat_mv >= kVbatMinMv && ps.vbat_mv <= kVbatMaxMv;
        const bool critical = b.pct >= 0 && b.pct <= kCriticalPct && (!vbat_known || ps.vbat_mv <= kCriticalMv);
        if (b.pct >= 0 && !b.usb) {
            if (b.pct <= kLowPct && !low_warned_) {
                low_warned_ = true;
                if (cfg_.hooks.low_battery) {
                    cfg_.hooks.low_battery(b.pct, false, cfg_.hooks.ctx);
                }
            }
            if (critical) {
                if (critical_since_ms_ == 0) {
                    critical_since_ms_ = now;
                    note_input();
                    if (cfg_.hooks.low_battery) {
                        cfg_.hooks.low_battery(b.pct, true, cfg_.hooks.ctx);
                    }
                } else if (now - critical_since_ms_ >= kCriticalGraceMs) {
                    LOG_W(TAG, "battery %d%% at %u mV: powering off", b.pct, ps.vbat_mv);
                    power_off();
                }
            } else {
                critical_since_ms_ = 0;
            }
        } else {
            low_warned_ = false;
            critical_since_ms_ = 0;
        }
    }
}

// ------------------------------------------------------------- shutdowns

void PowerManager::prepare_sleep(bool deep)
{
    state_.store(State::Sleeping);
    if (cfg_.hooks.before_sleep) {
        cfg_.hooks.before_sleep(deep, cfg_.hooks.ctx);
    }
    if (cfg_.hooks.input_gate) {
        cfg_.hooks.input_gate(true, cfg_.hooks.ctx);
    }
    // The panel belongs to the ui task: DISPOFF and then SLPIN run there and
    // are acknowledged, so the commands never interleave with a frame in
    // flight. A bounded wait: a wedged ui task must not stop a critical-
    // battery power off, and a missed SLPIN only costs panel current.
    if (cfg_.hooks.panel_sleep) {
        if (!cfg_.hooks.panel_sleep(kPanelSleepTimeoutMs, cfg_.hooks.ctx)) {
            LOG_W(TAG, "ui task did not acknowledge the panel sleep; continuing");
        }
    } else {
        if (cfg_.hooks.screen) {
            cfg_.hooks.screen(false, 0, 0, cfg_.hooks.ctx);
        }
        vTaskDelay(pdMS_TO_TICKS(150));  // no ui task in this build: give a presenter time to stop
        if (cfg_.board && cfg_.board->panel()) {
            const esp_err_t err = esp_lcd_panel_disp_sleep(cfg_.board->panel(), true);
            if (err != ESP_OK) {
                LOG_W(TAG, "panel sleep: %s", esp_err_to_name(err));
            }
        }
    }
    if (cfg_.audio) {
        (void)cfg_.audio->suspend(true);  // amplifier off and codec parked even if a stream was mid-flight
    }
}

void PowerManager::deep_sleep(uint32_t wake_after_s)
{
    LOG_I(TAG, "deep sleep: preparing (%s)", wake_after_s ? "timer wake armed" : "wake on BOOT or touch");
    state_.store(State::Sleeping);
    hold_full_speed(true);  // no light-sleep nap (each one re-arms the RTC timer) during the preparation
    prepare_sleep(true);
    s_rtc_sleeps++;
    s_rtc_magic = kRtcMagic;

    // The touch INT idles high and pulses low on a touch; if it is low now the
    // controller is mid-report or wedged and would wake us at once.
    const bool touch_wake = cfg_.board && cfg_.board->touch_ok() && gpio_get_level(board::pins::TOUCH_INT) == 1;
    LOG_I(TAG, "deep sleep now: wake on BOOT%s%s; uptime %lu ms", touch_wake ? ", touch" : "",
          wake_after_s ? ", timer" : "", static_cast<unsigned long>(now_ms()));
    std::fflush(stdout);
    vTaskDelay(pdMS_TO_TICKS(50));

    // Arm only now, after the last blocking call. esp_pm armed the RTC timer
    // wakeup with 0 at boot (esp_pm_configure with light sleep on) and every
    // automatic nap re-arms it with that nap's length; it is only cleared
    // when light sleep is turned off. A deep sleep inherits whatever is armed
    // and would wake within a second with cause TIMER, so clear it first and
    // do not block between here and esp_deep_sleep_start().
    (void)esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_TIMER);  // INVALID_STATE when never armed: harmless
    esp_sleep_enable_ext0_wakeup(board::pins::BOOT_BUTTON, 0);
    if (touch_wake) {
        esp_sleep_enable_ext1_wakeup_io(1ULL << board::pins::TOUCH_INT, ESP_EXT1_WAKEUP_ANY_LOW);
    }
    if (wake_after_s) {
        esp_sleep_enable_timer_wakeup(static_cast<uint64_t>(wake_after_s) * 1000000ULL);
    }
    esp_deep_sleep_start();
}

void PowerManager::power_off()
{
    LOG_W(TAG, "power off: preparing");
    prepare_sleep(false);
    if (cfg_.settings) {
        cfg_.settings->commit();
    }
    if (!pmu_ok_) {
        LOG_E(TAG, "power off: no PMU; deep sleeping instead");
        deep_sleep(0);
        return;
    }
    LOG_W(TAG, "power off now (press PWR to start again)");
    std::fflush(stdout);
    vTaskDelay(pdMS_TO_TICKS(50));
    auto r = pmu_->power_off();
    vTaskDelay(pdMS_TO_TICKS(2000));
    LOG_E(TAG, "power off did not take effect (%s); deep sleeping instead", r.ok() ? "written" : esp_err_to_name(r.error()));
    deep_sleep(0);
}

void PowerManager::low_power_test(uint32_t seconds, bool light_sleep)
{
    if (seconds == 0 || seconds > 600) {
        seconds = 30;
    }
    LOG_W(TAG, "low-power test: %lu s at 80 MHz with light sleep %s, then a restart; the USB console will go quiet",
          static_cast<unsigned long>(seconds), light_sleep ? "on" : "off");
    nvs_set_u8("lp_state", 1);
    if (nvs_) {
        nvs_set_u16(nvs_, "lp_s", static_cast<uint16_t>(seconds));
        nvs_commit(nvs_);
    }
    nvs_set_u8("lp_sleep", light_sleep ? 1 : 0);
    nvs_set_u8("lp_link", 0);
    std::fflush(stdout);
    vTaskDelay(pdMS_TO_TICKS(100));
    set_light_sleep(light_sleep);
    // The ScreenOff policy must not deep-sleep mid-test: no timer wake is
    // armed and lp_state would stay at "never finished".
    lp_test_running_.store(true);
    usb_ignore_ = true;
    request(State::ScreenOff);
    vTaskDelay(pdMS_TO_TICKS(500));
    // Release here too in case the power task could not (console task, so
    // the lock calls run on this task; locks are not owner-bound).
    hold_full_speed(false);
    vTaskDelay(pdMS_TO_TICKS(seconds * 1000));
    const bool link = cfg_.hooks.link_connected ? cfg_.hooks.link_connected(cfg_.hooks.ctx) : false;
    usb_ignore_ = false;  // the ScreenOff tick would otherwise re-release the locks before the restart
    hold_full_speed(true);
    nvs_set_u8("lp_link", link ? 1 : 0);
    nvs_set_u8("lp_state", 2);
    LOG_W(TAG, "low-power test done: link %s; restarting", link ? "up" : "down");
    std::fflush(stdout);
    vTaskDelay(pdMS_TO_TICKS(200));
    esp_restart();
}

// ---------------------------------------------------------------- console

void PowerManager::print_status()
{
    const Battery b = battery();
    const PmuStatus s = pmu_status();
    const uint32_t now = now_ms();
    std::printf("power: %s for %lu ms, idle %lu ms; timers dim %u s off %u s sleep %u min; usb-ignore %d; light sleep %s; "
                "full speed %d; low power %s\n",
                state_name(state_.load()), static_cast<unsigned long>(now - state_since_ms_),
                static_cast<unsigned long>(now - last_activity_ms_), timers_.dim_s, timers_.off_s, timers_.sleep_min,
                usb_ignore_ ? 1 : 0, light_sleep_ ? "on" : "off", full_speed_ ? 1 : 0,
                low_power_allowed() ? "allowed" : "blocked (USB)");
    if (!pmu_ok_) {
        std::printf("battery: PMU absent\n");
    } else {
        std::printf("battery: %s%d%%, usb %d (%u mV), charging %d (%s), vbat %u mV, vsys %u mV, die %d C, status %02x %02x\n",
                    b.pct < 0 ? "none, " : "", b.pct, b.usb ? 1 : 0, s.vbus_mv, b.charging ? 1 : 0,
                    charger_state_name(s.charger_state), s.vbat_mv, s.vsys_mv, s.die_c, s.status1, s.status2);
    }
    std::printf("stats: %lu dims, %lu offs, %lu wakes (last wake %lu ms to display on), %lu low-power entries, %lu pmu "
                "errors, audio %s\n",
                static_cast<unsigned long>(stats_.dims), static_cast<unsigned long>(stats_.offs),
                static_cast<unsigned long>(stats_.wakes), static_cast<unsigned long>(stats_.last_wake_latency_ms),
                static_cast<unsigned long>(stats_.low_power_entries), static_cast<unsigned long>(stats_.pmu_errors),
                audio_busy() ? "busy" : "idle");
    std::printf("boots: ");
    for (int i = 0; i < 3; i++) {
        if (!boots_[i].number) {
            continue;
        }
        const bool ds = static_cast<esp_reset_reason_t>(boots_[i].reset_reason) == ESP_RST_DEEPSLEEP;
        std::printf("%s#%lu %s%s%s", i ? "; " : "", static_cast<unsigned long>(boots_[i].number),
                    reset_reason_name(boots_[i].reset_reason), ds ? " by " : "", ds ? wake_name(boots_[i].wake_cause) : "");
    }
    std::printf(" (newest first); %lu deep-sleep wakes in all, %lu this power cycle\n",
                static_cast<unsigned long>(deep_sleep_wakes_), static_cast<unsigned long>(s_rtc_sleeps));
    if (lp_test_state_ == 1) {
        std::printf("low-power test: the last one (%u s, light sleep %s) never finished\n", lp_test_s_,
                    lp_test_sleep_ ? "on" : "off");
    } else if (lp_test_state_ == 2) {
        std::printf("low-power test: last ran %u s with light sleep %s, link %s at the end\n", lp_test_s_,
                    lp_test_sleep_ ? "on" : "off", lp_test_link_ ? "up" : "down");
    }
}

void PowerManager::dump()
{
    print_status();
#if CONFIG_PM_ENABLE
    esp_pm_dump_locks(stdout);
#else
    std::printf("pm: disabled in this build\n");
#endif
    if (pmu_ok_) {
        pmu_->log_registers();
        auto c = pmu_->read_charger();
        if (c.ok()) {
            const ChargerConfig &cc = c.value();
            std::printf("charger: %s, cc %u mA, pre %u mA, term %u mA, cv %u mV, vbus limit %u mA, ts adc %d\n",
                        cc.charger_on ? "on" : "off", cc.cc_ma, cc.pre_ma, cc.term_ma, cc.cv_mv, cc.vbus_limit_ma,
                        cc.ts_adc ? 1 : 0);
        }
    }
}

int PowerManager::console(int argc, char **argv)
{
    const char *sub = argc > 1 ? argv[1] : "status";
    if (std::strcmp(sub, "status") == 0) {
        print_status();
        return 0;
    }
    if (std::strcmp(sub, "dump") == 0) {
        dump();
        return 0;
    }
    if (std::strcmp(sub, "wake") == 0) {
        note_input();
        return 0;
    }
    if (std::strcmp(sub, "dim") == 0) {
        request(State::Dim);
        return 0;
    }
    if (std::strcmp(sub, "off") == 0) {
        request(State::ScreenOff);
        return 0;
    }
    if (std::strcmp(sub, "sleep") == 0) {
        if (argc >= 3 && std::strcmp(argv[2], "now") == 0) {
            const uint32_t s = argc >= 4 ? static_cast<uint32_t>(std::atoi(argv[3])) : 0;
            std::printf("deep sleep%s; the USB console drops until the wake reboot\n", s ? " with timer wake" : "");
            deep_sleep(s);
            return 0;
        }
        std::printf("usage: power sleep now [wake_after_s]\n");
        return 1;
    }
    if (std::strcmp(sub, "poweroff") == 0) {
        std::printf("powering off; press PWR to start again\n");
        power_off();
        return 0;
    }
    if (std::strcmp(sub, "usb-ignore") == 0 && argc >= 3) {
        const bool on = std::strcmp(argv[2], "on") == 0;
        set_usb_ignore(on, argc >= 4 ? static_cast<uint32_t>(std::atoi(argv[3])) : 30);
        return 0;
    }
    if (std::strcmp(sub, "lightsleep") == 0 && argc >= 3) {
        set_light_sleep(std::strcmp(argv[2], "on") == 0);
        return 0;
    }
    if (std::strcmp(sub, "lowpower") == 0 && argc >= 3 && std::strcmp(argv[2], "test") == 0) {
        const uint32_t s = argc >= 4 ? static_cast<uint32_t>(std::atoi(argv[3])) : 30;
        const bool sleep = argc < 5 || std::strcmp(argv[4], "nosleep") != 0;
        low_power_test(s, sleep);
        return 0;
    }
    if (std::strcmp(sub, "timers") == 0) {
        if (argc >= 5) {
            Timers t;
            t.dim_s = static_cast<uint8_t>(std::atoi(argv[2]));
            t.off_s = static_cast<uint8_t>(std::atoi(argv[3]));
            t.sleep_min = static_cast<uint8_t>(std::atoi(argv[4]));
            if (t.off_s < t.dim_s) {
                t.off_s = t.dim_s;
            }
            set_timers(t);
            return 0;
        }
        std::printf("timers: dim %u s, off %u s, sleep %u min\nusage: power timers <dim_s> <off_s> <sleep_min>\n",
                    timers_.dim_s, timers_.off_s, timers_.sleep_min);
        return 0;
    }
    if (std::strcmp(sub, "charger") == 0) {
        if (!pmu_ok_) {
            std::printf("charger: PMU absent\n");
            return 1;
        }
        if (argc >= 3 && std::strcmp(argv[2], "apply") == 0) {
            ChargerConfig cc;
            if (argc >= 4) {
                // Parsed before the cast: negatives and text must not wrap into 0 mA or 1 A.
                const int ma = std::atoi(argv[3]);
                if (ma < kIccMinMa || ma > kIccMaxMa) {
                    std::printf("usage: power charger apply [cc_ma], %u-%u mA\n", static_cast<unsigned>(kIccMinMa),
                                static_cast<unsigned>(kIccMaxMa));
                    return 1;
                }
                cc.cc_ma = static_cast<uint16_t>(ma);
            }
            auto r = pmu_->apply_charger(cc);
            std::printf("charger apply: %s\n", r.ok() ? "ok" : esp_err_to_name(r.error()));
        }
        auto c = pmu_->read_charger();
        if (!c.ok()) {
            std::printf("charger: read failed (%s)\n", esp_err_to_name(c.error()));
            return 1;
        }
        const ChargerConfig &cc = c.value();
        std::printf("charger: %s, cc %u mA, pre %u mA, term %u mA, cv %u mV, vbus limit %u mA, ts adc %d\n",
                    cc.charger_on ? "on" : "off", cc.cc_ma, cc.pre_ma, cc.term_ma, cc.cv_mv, cc.vbus_limit_ma,
                    cc.ts_adc ? 1 : 0);
        return 0;
    }
    std::printf("power [status|dump|wake|dim|off|sleep now [s]|poweroff|usb-ignore on|off [wake_s]|lightsleep on|off|"
                "lowpower test [s] [nosleep]|timers <dim_s> <off_s> <sleep_min>|charger [apply [cc_ma]]]\n");
    return 1;
}

}  // namespace power
