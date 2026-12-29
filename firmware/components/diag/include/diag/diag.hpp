#pragma once
// Console over USB-Serial-JTAG for bring-up and field debugging.
#include <cstdint>
#include "audio/audio.hpp"
#include "board/board.hpp"
#include "core/result.hpp"
#include "display/display.hpp"
#include "settings/settings.hpp"

namespace diag {

struct Hooks {
    void (*set_pattern)(int pattern) = nullptr;   // nullptr when no patterns are available
    int (*get_pattern)() = nullptr;
    // Panel commands (bright, mask, safe) run on the ui task: the esp_lcd SPI
    // device is not safe for two tasks, and the loser of that race blocks
    // for good inside the bus lock. Without it they run on the console task.
    bool (*run_on_ui)(void (*fn)(void *ctx), void *ctx) = nullptr;
    void (*set_poll_pwr)(bool on) = nullptr;
    void (*set_poll_touch)(bool on) = nullptr;
    bool (*ui_demo)(int n) = nullptr;          // show local demo screen n
    void (*ui_stress)(int seconds) = nullptr;  // scripted workload + report
    void (*ui_stats)() = nullptr;
    void (*inject_key)(const char *name, int x, int y) = nullptr;  // key up|down|select|back|long|settings|tap x y
    int (*link_console)(int argc, char **argv) = nullptr;         // link [stats|connect|disconnect|reconnect]
    int (*wifi_console)(int argc, char **argv) = nullptr;         // wifi scan|status
    int (*session_console)(int argc, char **argv) = nullptr;      // session [dump|settings|refresh]
    int (*power_console)(int argc, char **argv) = nullptr;        // power [status|dump|dim|off|wake|sleep now|...]
    int (*ble_console)(int argc, char **argv) = nullptr;          // ble [status|bonds|forget <addr>|all|adv on|off]
};

struct Context {
    board::Board *board = nullptr;
    display::Display *display = nullptr;
    settings::Settings *settings = nullptr;
    audio::Audio *audio = nullptr;      // nullptr until the codec is up
    Hooks hooks;
};

// Registers the commands and starts the REPL task. `ctx` must outlive it.
core::Result<void> start(Context &ctx);

}  // namespace diag
