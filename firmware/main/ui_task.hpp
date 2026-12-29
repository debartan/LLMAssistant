#pragma once
// The ui task: owns the screen model, the navigator, the renderer and the
// frame. Everything else talks to it through post() (commands) and the
// input queue (events); nothing else touches the frame or the model. The
// bring-up test patterns live here too so `pattern 0` keeps working.
#include <cstdint>
#include "core/event_queue.hpp"
#include "display/display.hpp"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "input/input.hpp"
#include "screen_model/commands.hpp"
#include "screen_model/navigator.hpp"

namespace ui {

struct Stats {
    uint32_t frames = 0;         // frames rendered and presented
    uint32_t ticks = 0;          // renderer ticks
    uint32_t wakeups = 0;        // loop iterations
    uint32_t render_us_sum = 0;
    uint32_t render_us_max = 0;
    uint32_t present_us_sum = 0;
    uint32_t present_us_max = 0;
    uint32_t bands = 0;          // display bands written
    uint32_t idle_ms = 0;        // time blocked with nothing to animate
    uint32_t events = 0;         // input events handled
    uint32_t commands = 0;       // commands applied
    uint32_t dropped = 0;        // commands that found the queue full
    uint32_t skipped = 0;        // frames not presented because the display was off
};

using EventHandler = void (*)(const screen_model::UiEvent &ev);   // runs on the ui task
using TickHandler = void (*)(uint32_t now_ms);                    // runs on the ui task each tick
using WakeLatencyHandler = void (*)(uint32_t ms);                 // display on, this long after the wake request

struct Config {
    display::Display *display = nullptr;
    core::EventQueue<input::Event> *input = nullptr;
    EventHandler on_event = nullptr;
    TickHandler on_tick = nullptr;
    WakeLatencyHandler on_wake_latency = nullptr;
};

void start(const Config &cfg);

// Queues a command for the ui task; any task. False when the queue is full.
bool post(screen_model::UiCommand cmd);

// Runs fn(ctx) on the ui task between frames (display commands that must
// not race the frame transfers); any task. False when the queue is full.
bool run_on_ui(void (*fn)(void *ctx), void *ctx);

// Display power from the power manager; any task. Off stops presenting (the
// model keeps updating), on sends the whole frame and then turns the panel
// on, so nothing stale flashes. `brightness` applies either way when on;
// `request_ms` is the wake request time for the latency report (0: none).
void set_display(bool on, uint8_t brightness, uint32_t request_ms);

// Panel sleep before a deep sleep or power off; any task. The ui task turns
// the panel off (DISPOFF) and then sends SLPIN itself, so the command never
// races a frame transfer; true when it acknowledged within `timeout_ms`.
bool sleep_display(uint32_t timeout_ms);

// Test patterns: p >= 0 shows pattern p instead of the UI, -1 returns to it.
void set_pattern(int p);
int pattern();

Stats stats();
void reset_stats();

// Per-task CPU share between two snapshots (FreeRTOS run-time stats).
struct CpuSnapshot {
    TaskStatus_t tasks[24];
    UBaseType_t count = 0;
    uint32_t total = 0;
};
void cpu_snapshot(CpuSnapshot &out);
void cpu_report(const CpuSnapshot &before, const CpuSnapshot &after);

}  // namespace ui
