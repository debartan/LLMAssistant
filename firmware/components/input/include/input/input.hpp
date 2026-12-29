#pragma once
// Buttons and touch, turned into a small event vocabulary. Runs its own task.
//
// Default mapping (a table, tunable later through settings):
//   BOOT short press        -> Down       PWR short press -> Up
//   BOOT held 600 ms        -> Select (hold begins; Release follows when let go)
//   PWR held 600 ms         -> Back       both held       -> OpenSettings
//   tap                     -> Tap (x,y)  touch held      -> LongTouch (x,y), then Release
//   swipe (20 logical px)   -> SwipeUp/Down/Left/Right
//
// Every press and touch-down is reported to the activity callback (the power
// manager restarts its dim/off timers). While the screen is off (power
// manager) the task polls five times slower and the first press or touch
// only wakes the device: it is swallowed and nothing reaches the ui.
//
// Buttons are always polled when touch cannot be (controller absent or
// polling off), whatever the input mode says, so the device is never deaf.
#include <atomic>
#include <cstdint>
#include "board/board.hpp"
#include "core/event_queue.hpp"
#include "core/result.hpp"
#include "settings/settings.hpp"

namespace input {

enum class Kind : uint8_t {
    Up,
    Down,
    Select,
    Release,
    Back,
    OpenSettings,
    Tap,
    LongTouch,
    SwipeUp,
    SwipeDown,
    SwipeLeft,
    SwipeRight,
};

struct Event {
    Kind kind;
    int16_t x;        // logical pixels, touch events only
    int16_t y;
    uint32_t t_ms;
};

const char *kind_name(Kind k);

class Input {
public:
    using ActivityCallback = void (*)(void *ctx);

    core::Result<void> start(board::Board &board, core::EventQueue<Event> &out, settings::InputMode mode);
    void set_mode(settings::InputMode mode) { mode_ = mode; }
    settings::InputMode mode() const { return mode_; }
    bool touching() const { return touch_down_; }
    // Power manager: gate and activity.
    void set_screen_off(bool off) { screen_off_.store(off); }
    bool screen_off() const { return screen_off_.load(); }
    // Runs on the input task for every accepted press or touch-down.
    void set_activity_callback(ActivityCallback cb, void *ctx)
    {
        activity_cb_ = cb;
        activity_ctx_ = ctx;
    }
    // Bring-up knobs (console)
    void set_poll_pwr(bool on) { poll_pwr_ = on; }
    void set_poll_touch(bool on) { poll_touch_ = on; }

private:
    static void task_entry(void *arg);
    void loop();
    void poll_buttons(uint32_t now, bool read_expander);
    void poll_touch(uint32_t now);
    void emit(Kind kind, int16_t x = 0, int16_t y = 0);
    void activity();

    struct Button {
        bool down = false;
        uint32_t t_down = 0;
        bool hold_fired = false;
        bool suppressed = false;
    };

    board::Board *board_ = nullptr;
    core::EventQueue<Event> *out_ = nullptr;
    settings::InputMode mode_ = settings::InputMode::Both;
    Button boot_, pwr_;
    bool combo_fired_ = false;
    bool poll_pwr_ = true;
    bool poll_touch_ = true;
    bool pwr_level_ = false;
    bool touch_down_ = false;
    bool touch_moved_ = false;
    bool touch_long_fired_ = false;
    bool touch_suppressed_ = false;   // this touch only woke the screen
    uint8_t touch_seen_ = 0;   // consecutive samples with a finger before a press counts
    int16_t tx0_ = 0, ty0_ = 0, tx_ = 0, ty_ = 0;
    uint32_t t_touch_ = 0;
    std::atomic<bool> screen_off_{false};
    ActivityCallback activity_cb_ = nullptr;
    void *activity_ctx_ = nullptr;
};

}  // namespace input
