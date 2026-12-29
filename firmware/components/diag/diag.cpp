#include "diag/diag.hpp"

#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "core/log.hpp"
#include "esp_console.h"
#include "esp_heap_caps.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

namespace diag {

namespace {

const char *TAG = "diag";
Context *g_ctx = nullptr;

int cmd_i2cscan(int, char **)
{
    g_ctx->board->log_i2c_scan();
    return 0;
}

int cmd_pmu(int, char **)
{
    g_ctx->board->log_pmu();
    return 0;
}

int cmd_exp(int, char **)
{
    g_ctx->board->log_expander();
    return 0;
}

int cmd_touch(int, char **)
{
    if (!g_ctx->board->touch_ok()) {
        std::printf("touch: absent\n");
        return 0;
    }
    uint16_t x = 0, y = 0;
    const bool pressed = g_ctx->board->read_touch(x, y) == board::Board::TouchRead::Pressed;
    if (pressed) {
        std::printf("touch: present, pressed at panel (%u,%u) logical (%u,%u), %lu errors so far\n", x, y, x / 2,
                    y / 2, static_cast<unsigned long>(g_ctx->board->touch_errors()));
    } else {
        std::printf("touch: present, not pressed, %lu errors so far\n",
                    static_cast<unsigned long>(g_ctx->board->touch_errors()));
    }
    return 0;
}

int cmd_pattern(int argc, char **argv)
{
    if (!g_ctx->hooks.set_pattern) {
        std::printf("no patterns in this build\n");
        return 1;
    }
    if (argc < 2) {
        std::printf("pattern %d\n", g_ctx->hooks.get_pattern ? g_ctx->hooks.get_pattern() : -1);
        return 0;
    }
    g_ctx->hooks.set_pattern(std::atoi(argv[1]));
    return 0;
}

// The panel and its mask tables belong to the ui task (hooks.run_on_ui);
// these closures run there, between frames.
void bright_on_ui(void *c)
{
    const auto pct = static_cast<uint8_t>(reinterpret_cast<uintptr_t>(c));
    if (auto r = g_ctx->display->set_brightness(pct); !r.ok()) {
        LOG_W(TAG, "brightness %u: %s", pct, esp_err_to_name(r.error()));
    }
}

void mask_on_ui(void *c) { g_ctx->display->set_mask_enabled(reinterpret_cast<uintptr_t>(c) != 0); }

void safe_on_ui(void *c)
{
    auto *s = static_cast<display::SafeArea *>(c);
    g_ctx->display->set_safe_area(*s);
    delete s;
}

// Posts fn(ctx) to the ui task when the build has one, else runs it here.
// Prints "queued" so the operator knows the result shows up in the log.
bool on_ui(void (*fn)(void *), void *ctx, const char *what)
{
    if (!g_ctx->hooks.run_on_ui) {
        fn(ctx);
        return true;
    }
    if (!g_ctx->hooks.run_on_ui(fn, ctx)) {
        std::printf("%s: ui queue full\n", what);
        return false;
    }
    std::printf("%s: queued for the ui task\n", what);
    return true;
}

int cmd_bright(int argc, char **argv)
{
    if (argc < 2) {
        std::printf("usage: bright <0-100>\n");
        return 1;
    }
    const int pct = std::atoi(argv[1]);
    if (pct < 0 || pct > 100) {
        std::printf("usage: bright <0-100>\n");
        return 1;
    }
    return on_ui(&bright_on_ui, reinterpret_cast<void *>(static_cast<uintptr_t>(pct)), "brightness") ? 0 : 1;
}

int cmd_mask(int argc, char **argv)
{
    if (argc < 2) {
        std::printf("mask %s\n", g_ctx->display->mask_enabled() ? "on" : "off");
        return 0;
    }
    const bool on = std::strcmp(argv[1], "on") == 0;
    return on_ui(&mask_on_ui, reinterpret_cast<void *>(static_cast<uintptr_t>(on ? 1 : 0)), "mask") ? 0 : 1;
}

int cmd_safe(int argc, char **argv)
{
    if (argc < 6) {
        const auto &s = g_ctx->display->safe_area();
        std::printf("safe left=%u top=%u right=%u bottom=%u corner=%u (logical px)\n", s.left, s.top, s.right,
                    s.bottom, s.corner_r);
        std::printf("usage: safe <left> <top> <right> <bottom> <corner>\n");
        return 0;
    }
    // Validated here so a typo is visible instead of a blank screen (the mask
    // builder also clamps, so nothing can overrun a band buffer either way).
    int v[5];
    for (int i = 0; i < 5; i++) {
        v[i] = std::atoi(argv[i + 1]);
    }
    const bool ok = v[0] >= 0 && v[1] >= 0 && v[2] >= 0 && v[3] >= 0 && v[4] >= 0 &&
                    v[0] + v[2] < display::kLogicalW && v[1] + v[3] < display::kLogicalH &&
                    2 * v[4] <= std::min(display::kLogicalW - v[0] - v[2], display::kLogicalH - v[1] - v[3]);
    if (!ok) {
        std::printf("safe: out of range (left+right < %d, top+bottom < %d, corner <= half the remaining width and height)\n",
                    display::kLogicalW, display::kLogicalH);
        return 1;
    }
    auto *s = new display::SafeArea;
    s->left = static_cast<uint8_t>(v[0]);
    s->top = static_cast<uint8_t>(v[1]);
    s->right = static_cast<uint8_t>(v[2]);
    s->bottom = static_cast<uint8_t>(v[3]);
    s->corner_r = static_cast<uint8_t>(v[4]);
    if (!on_ui(&safe_on_ui, s, "safe area")) {
        delete s;
        return 1;
    }
    return 0;
}

int cmd_heap(int, char **)
{
    std::printf("internal: free %u, largest %u, min ever %u\n",
                static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_INTERNAL)),
                static_cast<unsigned>(heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL)),
                static_cast<unsigned>(heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL)));
    std::printf("psram:    free %u, largest %u\n",
                static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_SPIRAM)),
                static_cast<unsigned>(heap_caps_get_largest_free_block(MALLOC_CAP_SPIRAM)));
    const auto &st = g_ctx->display->stats();
    std::printf("display: %lu frames, %lu bands, last present %lu us, first frame %lu ms, %lu draw errors, "
                "%lu buffer timeouts\n",
                static_cast<unsigned long>(st.frames), static_cast<unsigned long>(st.bands),
                static_cast<unsigned long>(st.last_present_us), static_cast<unsigned long>(st.first_frame_ms),
                static_cast<unsigned long>(st.errors), static_cast<unsigned long>(st.timeouts));
    std::printf("uptime %lld ms\n", static_cast<long long>(esp_timer_get_time() / 1000));
    return 0;
}

int cmd_wifi(int argc, char **argv)
{
    if (argc >= 2 && std::strcmp(argv[1], "set") != 0) {
        if (g_ctx->hooks.wifi_console) {
            return g_ctx->hooks.wifi_console(argc, argv);
        }
        std::printf("no link in this build\n");
        return 1;
    }
    if (argc >= 3 && std::strcmp(argv[1], "set") == 0) {
        const char *psk = argc >= 4 ? argv[3] : "";
        const esp_err_t err = g_ctx->settings->set_wifi(argv[2], psk);
        std::printf("wifi: %s\n", err == ESP_OK ? "saved" : esp_err_to_name(err));
        return err == ESP_OK ? 0 : 1;
    }
    std::printf("wifi ssid=\"%s\" (password %s)\nusage: wifi set <ssid> <password>\n",
                g_ctx->settings->wifi_ssid().c_str(), g_ctx->settings->wifi_psk().empty() ? "unset" : "set");
    return 0;
}

int cmd_brain(int argc, char **argv)
{
    if (argc >= 3 && std::strcmp(argv[1], "set") == 0) {
        const esp_err_t err = g_ctx->settings->set_brain_uri(argv[2]);
        std::printf("brain: %s\n", err == ESP_OK ? "saved" : esp_err_to_name(err));
        return err == ESP_OK ? 0 : 1;
    }
    if (argc >= 3 && std::strcmp(argv[1], "auth") == 0) {
        // The shared secret the brain's AUTH_TOKEN expects in hello.auth.
        const bool clear = std::strcmp(argv[2], "clear") == 0;
        const esp_err_t err = g_ctx->settings->set_brain_auth(clear ? "" : argv[2]);
        std::printf("brain auth: %s (takes effect at the next connection after a reboot)\n",
                    err == ESP_OK ? (clear ? "cleared" : "saved") : esp_err_to_name(err));
        return err == ESP_OK ? 0 : 1;
    }
    std::printf("brain uri=\"%s\" auth %s\nusage: brain set ws://host:8765 | brain auth <token>|clear\n",
                g_ctx->settings->brain_uri().c_str(), g_ctx->settings->brain_auth().empty() ? "unset" : "set");
    return 0;
}

int cmd_transport(int argc, char **argv)
{
    if (argc >= 2) {
        settings::Transport t;
        if (!settings::transport_from_name(argv[1], t)) {
            std::printf("usage: transport ws|ble\n");
            return 1;
        }
        const esp_err_t err = g_ctx->settings->set_transport(t);
        std::printf("transport: %s %s; reboot to apply\n", settings::transport_name(t),
                    err == ESP_OK ? "saved" : esp_err_to_name(err));
        return err == ESP_OK ? 0 : 1;
    }
    std::printf("transport %s\n  ws:  Wi-Fi + WebSocket to the `brain set` address\n"
                "  ble: Bluetooth LE to a phone or the laptop bridge (pair with the passkey on the screen)\n"
                "usage: transport ws|ble (saved; takes effect after a reboot)\n",
                settings::transport_name(g_ctx->settings->transport()));
    return 0;
}

int cmd_input(int argc, char **argv)
{
    if (argc >= 2) {
        settings::InputMode mode = settings::InputMode::Both;
        if (std::strcmp(argv[1], "buttons") == 0) {
            mode = settings::InputMode::Buttons;
        } else if (std::strcmp(argv[1], "touch") == 0) {
            mode = settings::InputMode::Touch;
        } else if (std::strcmp(argv[1], "both") != 0) {
            std::printf("usage: input buttons|touch|both\n");
            return 1;
        }
        g_ctx->settings->set_input_mode(mode);
        std::printf("input mode saved: %s (takes effect at boot)\n", settings::input_mode_name(mode));
        return 0;
    }
    std::printf("input mode %s\n", settings::input_mode_name(g_ctx->settings->input_mode()));
    return 0;
}

int cmd_poll(int argc, char **argv)
{
    if (argc < 3 || (std::strcmp(argv[1], "pwr") != 0 && std::strcmp(argv[1], "touch") != 0)) {
        std::printf("usage: poll pwr|touch on|off\n");
        return 1;
    }
    const bool on = std::strcmp(argv[2], "on") == 0;
    if (std::strcmp(argv[1], "pwr") == 0 && g_ctx->hooks.set_poll_pwr) {
        g_ctx->hooks.set_poll_pwr(on);
    } else if (g_ctx->hooks.set_poll_touch) {
        g_ctx->hooks.set_poll_touch(on);
    }
    std::printf("poll %s %s\n", argv[1], on ? "on" : "off");
    return 0;
}

int cmd_touchspeed(int argc, char **argv)
{
    if (argc < 2) {
        std::printf("touch i2c speed %lu Hz, %lu errors, %lu resets\n",
                    static_cast<unsigned long>(g_ctx->board->touch_speed()),
                    static_cast<unsigned long>(g_ctx->board->touch_errors()),
                    static_cast<unsigned long>(g_ctx->board->touch_resets()));
        return 0;
    }
    // Validated before anything touches the working device handle: 0 (a
    // typo) used to remove it and then fail to add a replacement.
    char *end = nullptr;
    const unsigned long hz = std::strtoul(argv[1], &end, 10);
    if (end == argv[1] || *end != '\0' || hz < 10000 || hz > 1000000) {
        std::printf("touchspeed: expected an integer 10000..1000000 Hz\n");
        return 1;
    }
    const esp_err_t err = g_ctx->board->set_touch_speed(static_cast<uint32_t>(hz));
    std::printf("touch speed: %s\n", err == ESP_OK ? "ok" : esp_err_to_name(err));
    return err == ESP_OK ? 0 : 1;
}

int cmd_ui(int argc, char **argv)
{
    if (argc >= 3 && std::strcmp(argv[1], "demo") == 0 && g_ctx->hooks.ui_demo) {
        const int n = std::atoi(argv[2]);
        if (!g_ctx->hooks.ui_demo(n)) {
            std::printf("no demo %d\n", n);
            return 1;
        }
        return 0;
    }
    if (argc >= 2 && std::strcmp(argv[1], "stress") == 0 && g_ctx->hooks.ui_stress) {
        g_ctx->hooks.ui_stress(argc >= 3 ? std::atoi(argv[2]) : 20);
        return 0;
    }
    if (argc >= 2 && std::strcmp(argv[1], "stats") == 0 && g_ctx->hooks.ui_stats) {
        g_ctx->hooks.ui_stats();
        return 0;
    }
    std::printf("usage: ui demo <n> | ui stress [seconds] | ui stats\n");
    if (g_ctx->hooks.ui_stats) {
        g_ctx->hooks.ui_stats();
    }
    return 0;
}


bool audio_ready()
{
    if (!g_ctx->audio || !g_ctx->audio->ready()) {
        std::printf("audio: not initialised\n");
        return false;
    }
    return true;
}

// Parses a whole decimal argument within [lo, hi]; prints why not otherwise.
bool arg_in_range(const char *cmd, const char *what, const char *s, long lo, long hi, long &out)
{
    char *end = nullptr;
    const long v = std::strtol(s, &end, 10);
    if (*s == '\0' || *end != '\0' || v < lo || v > hi) {
        std::printf("%s: %s must be %ld..%ld\n", cmd, what, lo, hi);
        return false;
    }
    out = v;
    return true;
}

constexpr long kToneMaxMs = 10000;  // play_tone blocks the console for the whole duration

int cmd_tone(int argc, char **argv)
{
    if (argc < 2) {
        std::printf("usage: tone <hz> [ms] [amplitude%%]\n");
        return 1;
    }
    if (!audio_ready()) {
        return 1;
    }
    long hz = 0, ms = 500, amp = 25;
    if (!arg_in_range("tone", "hz", argv[1], 20, 8000, hz)) {  // Nyquist at 16 kHz
        return 1;
    }
    if (argc >= 3 && !arg_in_range("tone", "ms", argv[2], 1, kToneMaxMs, ms)) {
        return 1;
    }
    if (argc >= 4 && !arg_in_range("tone", "amplitude", argv[3], 0, 100, amp)) {
        return 1;
    }
    const int64_t t0 = esp_timer_get_time();
    g_ctx->audio->play_tone(static_cast<uint32_t>(hz), static_cast<uint32_t>(ms), static_cast<uint8_t>(amp));
    const auto st = g_ctx->audio->playback_stats();
    std::printf("tone %lu Hz for %lu ms: took %lld ms, played %lu ms, pushed %lu ms, underruns %lu, dropped %lu B\n",
                static_cast<unsigned long>(hz), static_cast<unsigned long>(ms),
                static_cast<long long>((esp_timer_get_time() - t0) / 1000), static_cast<unsigned long>(st.played_ms),
                static_cast<unsigned long>(st.pushed_ms), static_cast<unsigned long>(st.underruns),
                static_cast<unsigned long>(st.dropped_bytes));
    return 0;
}

int cmd_loopback(int argc, char **argv)
{
    if (!audio_ready()) {
        return 1;
    }
    if (argc < 2) {
        std::printf("loopback %s\nusage: loopback on|adpcm|off\n", g_ctx->audio->loopback() ? "on" : "off");
        return 0;
    }
    if (std::strcmp(argv[1], "off") == 0) {
        g_ctx->audio->set_loopback(false, false);
    } else {
        g_ctx->audio->set_loopback(true, std::strcmp(argv[1], "adpcm") == 0);
    }
    std::printf("loopback %s\n", argv[1]);
    return 0;
}

int cmd_level(int argc, char **argv)
{
    if (!audio_ready()) {
        return 1;
    }
    if (argc >= 2) {
        g_ctx->audio->set_level_always(std::strcmp(argv[1], "on") == 0);
    }
    std::printf("level %u\n", g_ctx->audio->level());
    return 0;
}

int cmd_vol(int argc, char **argv)
{
    if (argc < 2) {
        std::printf("volume %u\nusage: vol <0-100>\n", g_ctx->settings->volume());
        return 0;
    }
    const uint8_t pct = static_cast<uint8_t>(std::atoi(argv[1]));
    g_ctx->settings->set_volume(pct);
    if (g_ctx->audio && g_ctx->audio->ready()) {
        g_ctx->audio->set_volume(pct);
    }
    std::printf("volume %u\n", pct);
    return 0;
}

int cmd_gain(int argc, char **argv)
{
    if (argc < 2) {
        std::printf("mic gain %u dB\nusage: gain <0-42>\n", g_ctx->settings->mic_gain_db());
        return 0;
    }
    const uint8_t db = static_cast<uint8_t>(std::atoi(argv[1]));
    g_ctx->settings->set_mic_gain_db(db);
    if (g_ctx->audio && g_ctx->audio->ready()) {
        g_ctx->audio->set_mic_gain_db(db);
    }
    std::printf("mic gain %u dB\n", db);
    return 0;
}

int cmd_audio(int argc, char **argv)
{
    if (!audio_ready()) {
        return 1;
    }
    if (argc >= 2 && std::strcmp(argv[1], "suspend") == 0) {
        g_ctx->audio->suspend();
        return 0;
    }
    if (argc >= 2 && std::strcmp(argv[1], "resume") == 0) {
        g_ctx->audio->resume();
        return 0;
    }
    const auto c = g_ctx->audio->capture_stats();
    const auto p = g_ctx->audio->playback_stats();
    std::printf("capture: %lu frames, %lu forwarded, %lu preroll, %lu read errors, level %u, capturing %d, loopback %d, suspended %d\n",
                static_cast<unsigned long>(c.frames), static_cast<unsigned long>(c.forwarded),
                static_cast<unsigned long>(c.preroll), static_cast<unsigned long>(c.read_errors),
                g_ctx->audio->level(), g_ctx->audio->capturing() ? 1 : 0, g_ctx->audio->loopback() ? 1 : 0,
                g_ctx->audio->suspended() ? 1 : 0);
    std::printf("playback: active %d playing %d pa %d, ring %lu ms, dma %lu ms, played %lu ms, pushed %lu ms, underruns %lu, "
                "write errors %lu, dropped %lu B, streams %lu\n",
                p.active ? 1 : 0, p.playing ? 1 : 0, p.pa_on ? 1 : 0, static_cast<unsigned long>(p.buffered_ms),
                static_cast<unsigned long>(p.dma_ms), static_cast<unsigned long>(p.played_ms),
                static_cast<unsigned long>(p.pushed_ms), static_cast<unsigned long>(p.underruns),
                static_cast<unsigned long>(p.write_errors), static_cast<unsigned long>(p.dropped_bytes),
                static_cast<unsigned long>(p.streams));
    std::printf("volume %u, mic gain %u dB\n", g_ctx->audio->volume(), g_ctx->audio->mic_gain_db());
    return 0;
}

int cmd_settings(int, char **)
{
    g_ctx->settings->log_dump();
    return 0;
}

int cmd_reboot(int, char **)
{
    std::printf("rebooting\n");
    vTaskDelay(pdMS_TO_TICKS(100));
    esp_restart();
    return 0;
}

void add(const char *name, const char *help, esp_console_cmd_func_t fn)
{
    esp_console_cmd_t cmd = {};
    cmd.command = name;
    cmd.help = help;
    cmd.func = fn;
    ESP_ERROR_CHECK(esp_console_cmd_register(&cmd));
}

}  // namespace

int cmd_key(int argc, char **argv)
{
    if (!g_ctx->hooks.inject_key) {
        std::printf("no key injection in this build\n");
        return 1;
    }
    if (argc < 2) {
        std::printf("key up|down|select|back|long|settings|tap <x> <y>\n");
        return 1;
    }
    const int x = argc > 2 ? std::atoi(argv[2]) : 0;
    const int y = argc > 3 ? std::atoi(argv[3]) : 0;
    g_ctx->hooks.inject_key(argv[1], x, y);
    return 0;
}

int cmd_link(int argc, char **argv)
{
    if (!g_ctx->hooks.link_console) {
        std::printf("no link in this build\n");
        return 1;
    }
    return g_ctx->hooks.link_console(argc, argv);
}

int cmd_session(int argc, char **argv)
{
    if (!g_ctx->hooks.session_console) {
        std::printf("no session in this build\n");
        return 1;
    }
    return g_ctx->hooks.session_console(argc, argv);
}

int cmd_power(int argc, char **argv)
{
    if (!g_ctx->hooks.power_console) {
        std::printf("no power manager in this build\n");
        return 1;
    }
    return g_ctx->hooks.power_console(argc, argv);
}

int cmd_ble(int argc, char **argv)
{
    if (!g_ctx->hooks.ble_console) {
        std::printf("no Bluetooth link in this build\n");
        return 1;
    }
    return g_ctx->hooks.ble_console(argc, argv);
}

core::Result<void> start(Context &ctx)
{
    g_ctx = &ctx;
    esp_console_repl_t *repl = nullptr;
    esp_console_repl_config_t repl_cfg = {};
    repl_cfg.max_history_len = 16;
    repl_cfg.history_save_path = nullptr;
    repl_cfg.task_stack_size = 6144;
    repl_cfg.task_priority = 2;
    repl_cfg.task_core_id = tskNO_AFFINITY;
    repl_cfg.prompt = "pocket>";
    repl_cfg.max_cmdline_length = 256;
    repl_cfg.max_cmdline_args = 8;
    esp_console_dev_usb_serial_jtag_config_t hw = {};
    CORE_CHECK(esp_console_new_repl_usb_serial_jtag(&hw, &repl_cfg, &repl));
    esp_console_register_help_command();

    add("i2cscan", "List the I2C addresses that answer", cmd_i2cscan);
    add("pmu", "Dump AXP2101 registers", cmd_pmu);
    add("exp", "Dump TCA9554 registers", cmd_exp);
    add("touch", "Read the touch controller once", cmd_touch);
    add("pattern", "Show test pattern <n> (0 corners, 1 checker, 2 motion, 3 touch dots, -1 back to the ui)", cmd_pattern);
    add("bright", "Set brightness <0-100>", cmd_bright);
    add("mask", "Rounded-corner mask on|off", cmd_mask);
    add("safe", "Set the safe area: safe <left> <top> <right> <bottom> <corner>", cmd_safe);
    add("heap", "Heap and display statistics", cmd_heap);
    add("wifi", "wifi set <ssid> <password> | wifi scan | wifi status", cmd_wifi);
    add("brain", "brain set <ws uri> | brain auth <token>|clear", cmd_brain);
    add("transport", "transport [ws|ble]: how the device reaches the brain (saved; reboot to apply)", cmd_transport);
    add("input", "input buttons|touch|both", cmd_input);
    add("poll", "poll pwr|touch on|off (bring-up knob)", cmd_poll);
    add("touchspeed", "touchspeed [hz]: show or change the touch I2C speed", cmd_touchspeed);
    add("settings", "Dump the settings", cmd_settings);
    add("ui", "ui demo <n> | ui stress [seconds] | ui stats", cmd_ui);
    add("tone", "tone <hz> [ms] [amplitude%]: sine through the speaker", cmd_tone);
    add("loopback", "loopback on|adpcm|off: microphone straight to the speaker", cmd_loopback);
    add("level", "level [on|off]: microphone level (on = keep feeding the ui meter)", cmd_level);
    add("vol", "vol <0-100>: speaker volume (saved)", cmd_vol);
    add("gain", "gain <0-42>: microphone gain in dB (saved)", cmd_gain);
    add("audio", "audio [stats|suspend|resume]", cmd_audio);
    add("reboot", "Restart", cmd_reboot);
    add("key", "key up|down|select|back|long|settings|tap <x> <y>: inject an input event", cmd_key);
    add("link", "link [stats|connect|disconnect|reconnect]: the brain link", cmd_link);
    add("ble", "ble [status|bonds|forget <addr>|all|adv on|off]: the Bluetooth link", cmd_ble);
    add("session", "session [dump|settings|refresh]: the protocol session", cmd_session);
    add("power", "power [status|dump|wake|dim|off|sleep now [s]|poweroff|usb-ignore on|off|lightsleep on|off|"
                 "timers <dim_s> <off_s> <sleep_min>|charger [apply [cc_ma]]]", cmd_power);

    CORE_CHECK(esp_console_start_repl(repl));
    LOG_I(TAG, "console ready; type help");
    return core::Result<void>::success();
}

}  // namespace diag
