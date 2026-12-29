#include "input/input.hpp"

#include "core/log.hpp"
#include "display/frame.hpp"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

namespace input {

namespace {
const char *TAG = "input";
constexpr uint32_t kPollMs = 20;
constexpr uint32_t kPollScreenOffMs = 100;
constexpr uint32_t kShortMinMs = 30;
constexpr uint32_t kHoldMs = 600;
constexpr uint32_t kComboMs = 150;
constexpr int kSwipePx = 20;  // logical pixels
constexpr uint8_t kTouchDebounceSamples = 2;  // a one-sample phantom is ignored
}  // namespace

const char *kind_name(Kind k)
{
    switch (k) {
    case Kind::Up: return "up";
    case Kind::Down: return "down";
    case Kind::Select: return "select";
    case Kind::Release: return "release";
    case Kind::Back: return "back";
    case Kind::OpenSettings: return "settings";
    case Kind::Tap: return "tap";
    case Kind::LongTouch: return "long_touch";
    case Kind::SwipeUp: return "swipe_up";
    case Kind::SwipeDown: return "swipe_down";
    case Kind::SwipeLeft: return "swipe_left";
    case Kind::SwipeRight: return "swipe_right";
    }
    return "?";
}

core::Result<void> Input::start(board::Board &board, core::EventQueue<Event> &out, settings::InputMode mode)
{
    board_ = &board;
    out_ = &out;
    mode_ = mode;
    const BaseType_t ok = xTaskCreatePinnedToCore(&Input::task_entry, "input", 4096, this, 6, nullptr, 1);
    return ok == pdPASS ? core::Result<void>::success() : core::Result<void>(ESP_ERR_NO_MEM);
}

void Input::task_entry(void *arg)
{
    static_cast<Input *>(arg)->loop();
}

void Input::emit(Kind kind, int16_t x, int16_t y)
{
    Event ev = {};
    ev.kind = kind;
    ev.x = x;
    ev.y = y;
    ev.t_ms = static_cast<uint32_t>(esp_timer_get_time() / 1000);
    if (!out_->push(ev, 0)) {
        LOG_W(TAG, "event queue full, dropped %s", kind_name(kind));
    }
}

void Input::activity()
{
    if (activity_cb_) {
        activity_cb_(activity_ctx_);
    }
}

void Input::loop()
{
    TickType_t last = xTaskGetTickCount();
    uint32_t tick = 0;
    for (;;) {
        const bool slow = screen_off_.load();
        vTaskDelayUntil(&last, pdMS_TO_TICKS(slow ? kPollScreenOffMs : kPollMs));
        const uint32_t now = static_cast<uint32_t>(esp_timer_get_time() / 1000);
        // Never leave both pollers off: a touch-only mode on a unit whose
        // controller is absent (or whose polling is off) falls back to the
        // buttons, whatever NVS or the brain said.
        const bool touch_live = poll_touch_ && board_->touch_ok();
        if (touch_live && mode_ != settings::InputMode::Buttons) {
            poll_touch(now);
        }
        if (mode_ != settings::InputMode::Touch || !touch_live) {
            poll_buttons(now, slow || (tick % 3) == 0);
        }
        tick++;
    }
}

void Input::poll_buttons(uint32_t now, bool read_expander)
{
    const bool boot_now = board_->boot_pressed();
    if (read_expander && poll_pwr_) {
        pwr_level_ = board_->pwr_pressed();
    }
    const bool pwr_now = pwr_level_;
    const bool screen_off = screen_off_.load();

    auto update = [&](Button &b, bool down_now, Kind hold_kind, Kind short_kind, bool release_event) {
        if (down_now && !b.down) {
            b.down = true;
            b.t_down = now;
            b.hold_fired = false;
            // While the screen is off the press only wakes the device and is
            // swallowed; the hold, combo and release that follow need no call
            // of their own.
            b.suppressed = screen_off;
            activity();  // every press restarts the power manager's timers
        } else if (down_now && b.down) {
            if (!b.hold_fired && !b.suppressed && now - b.t_down >= kHoldMs) {
                b.hold_fired = true;
                emit(hold_kind);
            }
        } else if (!down_now && b.down) {
            b.down = false;
            if (b.hold_fired) {
                if (release_event) {
                    emit(Kind::Release);
                }
            } else if (!b.suppressed && now - b.t_down >= kShortMinMs) {
                emit(short_kind);
            }
        }
    };

    // Both buttons held together open the local settings screen.
    if (boot_now && pwr_now && boot_.down && pwr_.down && !boot_.suppressed && !pwr_.suppressed) {
        const uint32_t oldest = boot_.t_down < pwr_.t_down ? boot_.t_down : pwr_.t_down;
        if (!combo_fired_ && now - oldest >= kComboMs) {
            combo_fired_ = true;
            boot_.suppressed = pwr_.suppressed = true;
            emit(Kind::OpenSettings);
        }
    }
    if (!boot_now && !pwr_now) {
        combo_fired_ = false;
    }

    update(boot_, boot_now, Kind::Select, Kind::Down, true);
    update(pwr_, pwr_now, Kind::Back, Kind::Up, false);
}

void Input::poll_touch(uint32_t now)
{
    uint16_t px = 0, py = 0;
    const auto r = board_->read_touch(px, py);
    if (r == board::Board::TouchRead::Error) {
        return;  // one lost sample (the controller NACKs now and then): keep the state
    }
    const bool pressed = r == board::Board::TouchRead::Pressed;
    const int16_t x = static_cast<int16_t>(px / display::kScale);
    const int16_t y = static_cast<int16_t>(py / display::kScale);

    if (!pressed) {
        touch_seen_ = 0;
    }
    if (pressed && !touch_down_) {
        if (++touch_seen_ < kTouchDebounceSamples) {
            return;
        }
        touch_down_ = true;
        touch_moved_ = false;
        touch_long_fired_ = false;
        touch_suppressed_ = screen_off_.load();
        tx0_ = tx_ = x;
        ty0_ = ty_ = y;
        t_touch_ = now;
        activity();  // a touch while the screen is on is activity too; while dark it only wakes
        return;
    }
    if (pressed) {
        if (touch_suppressed_) {
            return;
        }
        tx_ = x;
        ty_ = y;
        const int dx = tx_ - tx0_;
        const int dy = ty_ - ty0_;
        if (dx >= kSwipePx || dx <= -kSwipePx || dy >= kSwipePx || dy <= -kSwipePx) {
            touch_moved_ = true;
        }
        if (!touch_moved_ && !touch_long_fired_ && now - t_touch_ >= kHoldMs) {
            touch_long_fired_ = true;
            emit(Kind::LongTouch, tx0_, ty0_);
        }
        return;
    }
    if (!touch_down_) {
        return;
    }
    touch_down_ = false;
    if (touch_suppressed_) {
        touch_suppressed_ = false;
        return;
    }
    if (touch_long_fired_) {
        emit(Kind::Release, tx_, ty_);
        return;
    }
    const int dx = tx_ - tx0_;
    const int dy = ty_ - ty0_;
    const int adx = dx < 0 ? -dx : dx;
    const int ady = dy < 0 ? -dy : dy;
    if (touch_moved_) {
        if (adx >= ady) {
            emit(dx > 0 ? Kind::SwipeRight : Kind::SwipeLeft, tx0_, ty0_);
        } else {
            emit(dy > 0 ? Kind::SwipeDown : Kind::SwipeUp, tx0_, ty0_);
        }
    } else {
        emit(Kind::Tap, tx0_, ty0_);
    }
}

}  // namespace input
