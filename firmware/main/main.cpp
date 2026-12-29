// Milestone 5: boot, display, input and the ui task; the protocol session and
// the link to the brain over Wi-Fi + WebSocket or Bluetooth LE (the
// `transport` setting picks one at boot); the power manager (screen dim and
// off, light sleep, deep sleep, battery). The milestone 0.5 demo screens stay
// reachable from the console (`ui demo`).
#include <atomic>
#include <cstdio>
#include <cstring>
#include <string>
#include "audio/audio.hpp"
#include "board/board.hpp"
#include "core/event_queue.hpp"
#include "core/log.hpp"
#include "core/psram.hpp"
#include "demo.hpp"
#include "diag/diag.hpp"
#include "display/display.hpp"
#include "esp_app_desc.h"
#if CONFIG_BT_ENABLED
#include "esp_bt.h"
#endif
#include "esp_heap_caps.h"
#include "esp_mac.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "input/input.hpp"
#include "link/ble_link.hpp"
#include "link/link.hpp"
#include "nvs_flash.h"
#include "patterns.hpp"
#include "power/power.hpp"
#include "session/session.hpp"
#include "settings/settings.hpp"
#include "ui_task.hpp"

namespace {

const char *TAG = "main";

board::Board g_board;
display::Display g_display;
settings::Settings g_settings;
input::Input g_input;
core::EventQueue<input::Event> *g_events = nullptr;
diag::Context g_diag;
audio::Audio g_audio;
brainlink::WsLink g_ws;
brainlink::BleLink g_ble;
brainlink::Link *g_link = nullptr;   // the started transport, null until then
session::Session g_session;
power::PowerManager g_power;
std::atomic<bool> g_demo_active{false};

uint32_t now_ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }

void set_pattern(int p)
{
    if (p < -1 || p >= patterns::Count) {
        std::printf("pattern must be 0..%d (-1 returns to the ui)\n", patterns::Count - 1);
        return;
    }
    ui::set_pattern(p);
}

int get_pattern() { return ui::pattern(); }
void set_poll_pwr(bool on) { g_input.set_poll_pwr(on); }
void set_poll_touch(bool on) { g_input.set_poll_touch(on); }

// Input events from the ui task go to the session, or to the demo while a
// demo screen is up.
void on_ui_event(const screen_model::UiEvent &ev)
{
    if (g_demo_active.load()) {
        demo::on_event(ev);
    } else {
        g_session.on_ui_event(ev);
    }
}

void on_ui_tick(uint32_t now)
{
    if (g_demo_active.load()) {
        demo::on_tick(now);
    }
}

void on_wake_latency(uint32_t ms) { g_power.report_wake_latency(ms); }

bool ui_demo(int n)
{
    ui::set_pattern(-1);
    if (n < 0) {
        g_demo_active.store(false);
        g_session.refresh();
        return true;
    }
    if (!demo::show(n)) {
        return false;
    }
    g_demo_active.store(true);
    return true;
}

void ui_stress(int seconds) { demo::stress(seconds); }

// Capture task -> ui meter (100 ms cadence comes from the audio task).
void on_level(uint8_t level, void *)
{
    demo::note_real_level();
    ui::post(screen_model::UiCommand{screen_model::LocalLevel{level}});
}

void ui_stats()
{
    const ui::Stats s = ui::stats();
    std::printf("ui: pattern %d, demo %d; %lu frames, %lu ticks, %lu wakeups, %lu events, %lu commands, %lu dropped, "
                "%lu skipped (display off)\n",
                ui::pattern(), g_demo_active.load() ? demo::current() : -1, static_cast<unsigned long>(s.frames),
                static_cast<unsigned long>(s.ticks), static_cast<unsigned long>(s.wakeups),
                static_cast<unsigned long>(s.events), static_cast<unsigned long>(s.commands),
                static_cast<unsigned long>(s.dropped), static_cast<unsigned long>(s.skipped));
    if (s.frames) {
        std::printf("render avg %lu us max %lu us; present avg %lu us max %lu us; %lu bands/frame; idle %lu ms\n",
                    static_cast<unsigned long>(s.render_us_sum / s.frames),
                    static_cast<unsigned long>(s.render_us_max),
                    static_cast<unsigned long>(s.present_us_sum / s.frames),
                    static_cast<unsigned long>(s.present_us_max), static_cast<unsigned long>(s.bands / s.frames),
                    static_cast<unsigned long>(s.idle_ms));
    }
}

// Console `key ...`: synthetic input events, the same path the buttons use.
// Like a real press, an injected key wakes the screen first.
void inject_key(const char *name, int x, int y)
{
    g_power.note_input();
    auto push = [](input::Kind k, int16_t px = 0, int16_t py = 0) {
        input::Event ev = {};
        ev.kind = k;
        ev.x = px;
        ev.y = py;
        ev.t_ms = now_ms();
        if (!g_events->push(ev, pdMS_TO_TICKS(20))) {
            std::printf("input queue full\n");
        }
    };
    if (std::strcmp(name, "up") == 0) {
        push(input::Kind::Up);
    } else if (std::strcmp(name, "down") == 0) {
        push(input::Kind::Down);
    } else if (std::strcmp(name, "select") == 0) {
        push(input::Kind::Select);
        push(input::Kind::Release);
    } else if (std::strcmp(name, "hold") == 0) {       // push-to-talk begins; `key release` ends it
        push(input::Kind::Select);
    } else if (std::strcmp(name, "release") == 0) {
        push(input::Kind::Release);
    } else if (std::strcmp(name, "back") == 0) {
        push(input::Kind::Back);
    } else if (std::strcmp(name, "long") == 0) {
        push(input::Kind::LongTouch, static_cast<int16_t>(x), static_cast<int16_t>(y));
        push(input::Kind::Release);
    } else if (std::strcmp(name, "settings") == 0) {
        push(input::Kind::OpenSettings);
    } else if (std::strcmp(name, "tap") == 0) {
        push(input::Kind::Tap, static_cast<int16_t>(x), static_cast<int16_t>(y));
    } else {
        std::printf("key up|down|select|hold|release|back|long|settings|tap <x> <y>\n");
    }
}

void print_link_status()
{
    if (!g_link) {
        std::printf("link: not started (transport %s: set wifi and brain, then reboot)\n",
                    settings::transport_name(g_settings.transport()));
        return;
    }
    const brainlink::Status st = g_link->status();
    if (st.transport == brainlink::Transport::Ble) {
        std::printf("ble: %s as \"%s\"; peer %s%s, mtu %u, rssi %d, %u bonded; hold %lu ms; session %s\n",
                    brainlink::ble_state_name(st.ble), st.name, st.peer[0] ? st.peer : "-",
                    st.encrypted ? " (encrypted)" : "", st.mtu, st.rssi, st.bonds, static_cast<unsigned long>(st.backoff_ms),
                    g_session.connected() ? "connected" : "not connected");
        if (st.ble == brainlink::BleState::Pairing) {
            std::printf("pairing: passkey %06lu\n", static_cast<unsigned long>(st.passkey));
        }
        return;
    }
    std::printf("wifi: %s ssid \"%s\" ip %s rssi %d %s\n", brainlink::wifi_state_name(st.wifi), st.ssid,
                st.ip[0] ? st.ip : "-", st.rssi, st.wifi_detail);
    std::printf("ws: %s to %s, backoff %lu ms, session %s\n", brainlink::ws_state_name(st.ws), g_settings.brain_uri().c_str(),
                static_cast<unsigned long>(st.backoff_ms), g_session.connected() ? "connected" : "not connected");
}

int link_console(int argc, char **argv)
{
    const char *sub = argc > 1 ? argv[1] : "stats";
    if (std::strcmp(sub, "stats") == 0) {
        print_link_status();
        if (g_link) {
            const brainlink::Stats s = g_link->stats();
            std::printf("tx: %lu msgs, %lu audio, %lu bytes, %lu ring drops, %lu send fails, %lu retries, %lu offline; "
                        "ring high %lu B\n",
                        static_cast<unsigned long>(s.tx_msgs), static_cast<unsigned long>(s.tx_audio),
                        static_cast<unsigned long>(s.tx_bytes), static_cast<unsigned long>(s.tx_drops),
                        static_cast<unsigned long>(s.tx_fail), static_cast<unsigned long>(s.tx_retries),
                        static_cast<unsigned long>(s.tx_offline), static_cast<unsigned long>(s.ring_high));
            std::printf("rx: %lu msgs, %lu audio, %lu bytes in %lu chunks, %lu drops\n",
                        static_cast<unsigned long>(s.rx_msgs), static_cast<unsigned long>(s.rx_audio),
                        static_cast<unsigned long>(s.rx_bytes), static_cast<unsigned long>(s.rx_chunks),
                        static_cast<unsigned long>(s.rx_drops));
            if (g_link->transport() == brainlink::Transport::Ble) {
                std::printf("ble: %lu link ups, %lu downs, %lu pairing errors; %lu centrals, %lu passkeys; %lu fragments sent, "
                            "%lu buffer waits\n",
                            static_cast<unsigned long>(s.connects), static_cast<unsigned long>(s.disconnects),
                            static_cast<unsigned long>(s.errors), static_cast<unsigned long>(s.ble_conns),
                            static_cast<unsigned long>(s.ble_pairings), static_cast<unsigned long>(s.tx_frags),
                            static_cast<unsigned long>(s.tx_waits));
            } else {
                std::printf("ws: %lu connects, %lu disconnects, %lu errors, backoff step %lu; wifi: %lu joins, %lu drops\n",
                            static_cast<unsigned long>(s.connects), static_cast<unsigned long>(s.disconnects),
                            static_cast<unsigned long>(s.errors), static_cast<unsigned long>(s.backoff_idx),
                            static_cast<unsigned long>(s.wifi_joins), static_cast<unsigned long>(s.wifi_drops));
            }
        }
        return 0;
    }
    if (!g_link) {
        std::printf("link: not started\n");
        return 1;
    }
    if (std::strcmp(sub, "connect") == 0) {
        g_link->connect();
    } else if (std::strcmp(sub, "disconnect") == 0) {
        g_link->disconnect();
    } else if (std::strcmp(sub, "reconnect") == 0) {
        g_link->reconnect();
    } else {
        std::printf("link [stats|connect|disconnect|reconnect]\n");
        return 1;
    }
    return 0;
}

int wifi_console(int argc, char **argv)
{
    const char *sub = argc > 1 ? argv[1] : "status";
    if (std::strcmp(sub, "scan") == 0) {
        if (!g_link || g_link->transport() != brainlink::Transport::Ws) {
            std::printf("wifi: not started (transport %s)\n", settings::transport_name(g_settings.transport()));
            return 1;
        }
        g_link->scan_log();
        return 0;
    }
    if (std::strcmp(sub, "status") == 0) {
        print_link_status();
        return 0;
    }
    std::printf("wifi set <ssid> <password> | wifi scan | wifi status\n");
    return 1;
}

int session_console(int argc, char **argv)
{
    const char *sub = argc > 1 ? argv[1] : "dump";
    if (std::strcmp(sub, "dump") == 0) {
        g_session.dump();
        vTaskDelay(pdMS_TO_TICKS(100));  // the session task prints
    } else if (std::strcmp(sub, "settings") == 0) {
        g_session.open_settings();
    } else if (std::strcmp(sub, "refresh") == 0) {
        g_demo_active.store(false);
        g_session.refresh();
    } else {
        std::printf("session [dump|settings|refresh]\n");
        return 1;
    }
    return 0;
}

int power_console(int argc, char **argv) { return g_power.console(argc, argv); }

int ble_console(int argc, char **argv)
{
    if (!g_ble.started()) {
        std::printf("ble: not started (transport %s; `transport ble` and reboot)\n",
                    settings::transport_name(g_settings.transport()));
        return 1;
    }
    const char *sub = argc > 1 ? argv[1] : "status";
    if (std::strcmp(sub, "status") == 0) {
        print_link_status();
        return 0;
    }
    if (std::strcmp(sub, "bonds") == 0) {
        char addrs[8][18];
        const int n = g_ble.bonded_peers(addrs, 8);
        std::printf("%d bonded peer(s)\n", n);
        for (int i = 0; i < n; i++) {
            std::printf("  %s\n", addrs[i]);
        }
        return 0;
    }
    if (std::strcmp(sub, "forget") == 0 && argc > 2) {
        const bool ok = g_ble.forget(argv[2]);
        std::printf("forget %s: %s\n", argv[2], ok ? "done" : "no such bond");
        return ok ? 0 : 1;
    }
    if (std::strcmp(sub, "adv") == 0 && argc > 2) {
        const bool on = std::strcmp(argv[2], "on") == 0;
        g_ble.advertise(on);
        std::printf("advertising %s\n", on ? "on" : "off");
        return 0;
    }
    std::printf("ble [status|bonds|forget <addr>|all|adv on|off]\n");
    return 1;
}

// ---- power manager hooks (power task) -------------------------------------

void power_screen(bool on, uint8_t brightness, uint32_t request_ms, void *) { ui::set_display(on, brightness, request_ms); }

void power_input_gate(bool screen_off, void *) { g_input.set_screen_off(screen_off); }

void power_battery(const power::Battery &b, void *)
{
    session::Battery sb;
    sb.pct = b.pct;
    sb.charging = b.charging;
    sb.usb = b.usb;
    g_session.set_battery(sb);
    if (g_link == &g_ble) {
        g_ble.set_battery(b.pct);  // Battery Service for the central
    }
}

void power_slow_tick(bool slow, void *) { g_session.set_tick_ms(slow ? 500 : 50); }

bool power_panel_sleep(uint32_t timeout_ms, void *) { return ui::sleep_display(timeout_ms); }

static_assert(power::PowerManager::kRtcTokenMax >= session::kSessionTokenMax,
              "the RTC copy must hold any token the session keeps");

void power_before_sleep(bool deep, void *)
{
    if (deep) {
        char token[session::kSessionTokenMax + 1];
        g_session.copy_token(token, sizeof(token));
        power::PowerManager::rtc_store_token(token);
        LOG_I(TAG, "session token %s kept for the resume", token[0] ? token : "(none)");
    }
    if (g_link) {
        g_link->stop_for_sleep();
    }
}

void power_low_battery(int8_t pct, bool critical, void *)
{
    screen_model::Popup p;
    p.pid = 0;  // local toast: never reported to the brain
    p.kind = screen_model::Popup::Toast;
    p.text = critical ? "Battery empty: powering off" : std::string("Battery ") + std::to_string(pct) + "%";
    p.timeout_ms = critical ? 9000 : 3000;
    p.shown_at_ms = now_ms();
    ui::post(screen_model::UiCommand{screen_model::PopupShow{std::move(p)}});
}

bool power_link_connected(void *) { return g_session.connected(); }

void input_activity(void *) { g_power.note_input(); }
void session_attention(void *) { g_power.note_attention(); }

std::string device_id()
{
    uint8_t mac[6] = {};
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    char buf[24];
    std::snprintf(buf, sizeof(buf), "esp32s3-%02x%02x%02x", mac[3], mac[4], mac[5]);
    return buf;
}

}  // namespace

extern "C" void app_main(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    }
    auto s = g_settings.init();
    if (!s.ok()) {
        LOG_E(TAG, "settings: %s", esp_err_to_name(s.error()));
    }
    const bool ble = g_settings.transport() == settings::Transport::Ble;
#if CONFIG_BT_ENABLED
    if (!ble) {
        // Wi-Fi mode never starts the controller: give its memory to the heap.
        const esp_err_t rel = esp_bt_mem_release(ESP_BT_MODE_BLE);
        LOG_I(TAG, "transport ws: bluetooth memory released (%s)", esp_err_to_name(rel));
    }
#endif
    // Frequency scaling and light sleep policy before any peripheral task runs.
    if (auto p = g_power.init_early(true); !p.ok()) {
        LOG_W(TAG, "power management: %s", esp_err_to_name(p.error()));
    }

    auto b = g_board.init();
    if (!b.ok()) {
        LOG_E(TAG, "board init failed: %s; halting", esp_err_to_name(b.error()));
        return;
    }

    display::SafeArea safe;  // initial guess; measured with pattern 0
    auto d = g_display.init(g_board, safe);
    if (!d.ok()) {
        LOG_E(TAG, "display init failed: %s", esp_err_to_name(d.error()));
        return;
    }
    if (auto br = g_display.set_brightness(g_settings.brightness()); !br.ok()) {
        LOG_W(TAG, "brightness: %s", esp_err_to_name(br.error()));
    }

    // First frame as early as possible: a plain boot bar.
    {
        auto *frame = static_cast<display::Frame1bpp *>(core::psram_malloc(sizeof(display::Frame1bpp)));
        patterns::draw_boot(*frame, 2);
        g_display.set_mask_enabled(false);
        g_display.present(*frame);
        heap_caps_free(frame);
    }

    // The ui task first, so the input queue joins its queue set while still
    // empty (ui::start builds the set); the input task comes after.
    g_events = new core::EventQueue<input::Event>(32);
    ui::Config ui_cfg;
    ui_cfg.display = &g_display;
    ui_cfg.input = g_events;
    ui_cfg.on_event = &on_ui_event;
    ui_cfg.on_tick = &on_ui_tick;
    ui_cfg.on_wake_latency = &on_wake_latency;
    ui::start(ui_cfg);

    settings::InputMode input_mode = g_settings.input_mode();
    if (input_mode == settings::InputMode::Touch && !g_board.touch_ok()) {
        // In memory only: the stored preference stays, the session reports
        // the same effective mode in hello.
        LOG_W(TAG, "input mode touch stored but no touch controller: running as both");
        input_mode = settings::InputMode::Both;
    }
    g_input.set_activity_callback(&input_activity, nullptr);
    auto i = g_input.start(g_board, *g_events, input_mode);
    if (!i.ok()) {
        LOG_E(TAG, "input start failed");
    }
    demo::init(g_events);

    // The session shows the boot screen now and the brain's screens later.
    const std::string ssid = g_settings.wifi_ssid();
    const std::string uri = g_settings.brain_uri();
    const bool provisioned = ble || (!ssid.empty() && !uri.empty());
    session::Session::Config sc;
    sc.board = &g_board;
    sc.display = &g_display;
    sc.settings = &g_settings;
    sc.input = &g_input;
    sc.link = !provisioned ? nullptr : ble ? static_cast<brainlink::Link *>(&g_ble) : &g_ws;
    sc.run_on_ui = &ui::run_on_ui;
    sc.ui_post = &ui::post;
    sc.attention = &session_attention;
    sc.info.dev = device_id();
    sc.info.fw = esp_app_get_description()->version;
    sc.info.model = "ws-amoled-1.8";
    sc.info.brain_uri = ble ? "" : uri;
    sc.info.transport = ble ? session::Transport::Ble : session::Transport::Ws;
    sc.info.resume_token = power::PowerManager::rtc_token();  // after a deep sleep: resume the session
    sc.info.auth = g_settings.brain_auth();
    sc.info.touch = g_board.touch_ok();
    sc.info.provisioned = provisioned;
    if (auto r = g_session.start(sc); !r.ok()) {
        LOG_E(TAG, "session start failed: %s", esp_err_to_name(r.error()));
    }
    if (!sc.info.resume_token.empty()) {
        LOG_I(TAG, "woke by %s with session token %s", power::PowerManager::wake_cause_name(),
              sc.info.resume_token.c_str());
    }

    // Codec after the first frame: the screen is usable while it comes up.
    {
        const size_t before = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
        auto a = g_audio.init(g_board, g_settings.volume(), g_settings.mic_gain_db());
        const size_t after = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
        if (!a.ok()) {
            LOG_E(TAG, "audio unavailable: %s", esp_err_to_name(a.error()));
        } else {
            g_audio.set_level_callback(&on_level, nullptr);
            g_audio.set_capture_sink(&g_session);
            g_session.set_audio(&g_audio);
            LOG_I(TAG, "audio ready at %lld ms; internal heap %u -> %u (%u used)",
                  static_cast<long long>(esp_timer_get_time() / 1000), static_cast<unsigned>(before),
                  static_cast<unsigned>(after), static_cast<unsigned>(before - after));
        }
    }

    // The link last: the radio takes the most RAM and the longest.
    if (ble) {
        const size_t before = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
        brainlink::BleLink::Config bc;
        bc.name = g_settings.device_name();
        bc.dev = sc.info.dev;
        bc.fw = sc.info.fw;
        bc.model = sc.info.model;
        bc.sink = &g_session;
        if (auto r = g_ble.start(bc); !r.ok()) {
            LOG_E(TAG, "ble link start failed: %s", esp_err_to_name(r.error()));
        } else {
            g_link = &g_ble;
            LOG_I(TAG, "ble link started at %lld ms; internal heap %u -> %u (%u used)",
                  static_cast<long long>(esp_timer_get_time() / 1000), static_cast<unsigned>(before),
                  static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_INTERNAL)),
                  static_cast<unsigned>(before - heap_caps_get_free_size(MALLOC_CAP_INTERNAL)));
        }
    } else if (provisioned) {
        const size_t before = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
        brainlink::WsLink::Config lc;
        lc.ssid = ssid;
        lc.psk = g_settings.wifi_psk();
        lc.uri = uri;
        lc.hostname = g_settings.device_name();
        lc.sink = &g_session;
        if (auto r = g_ws.start(lc); !r.ok()) {
            LOG_E(TAG, "link start failed: %s", esp_err_to_name(r.error()));
        } else {
            g_link = &g_ws;
            LOG_I(TAG, "link started at %lld ms; internal heap %u -> %u (%u used)",
                  static_cast<long long>(esp_timer_get_time() / 1000), static_cast<unsigned>(before),
                  static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_INTERNAL)),
                  static_cast<unsigned>(before - heap_caps_get_free_size(MALLOC_CAP_INTERNAL)));
        }
    } else {
        LOG_W(TAG, "not provisioned: `wifi set <ssid> <password>` and `brain set ws://host:8765` (or `transport ble`), then reboot");
    }

    // The power manager once everything it drives exists.
    {
        power::Config pc;
        pc.board = &g_board;
        pc.audio = g_audio.ready() ? &g_audio : nullptr;
        pc.settings = &g_settings;
        pc.hooks.screen = &power_screen;
        pc.hooks.input_gate = &power_input_gate;
        pc.hooks.battery = &power_battery;
        pc.hooks.slow_tick = &power_slow_tick;
        pc.hooks.before_sleep = &power_before_sleep;
        pc.hooks.panel_sleep = &power_panel_sleep;
        pc.hooks.low_battery = &power_low_battery;
        pc.hooks.link_connected = &power_link_connected;
        if (auto r = g_power.start(pc); !r.ok()) {
            LOG_E(TAG, "power manager start failed: %s", esp_err_to_name(r.error()));
        }
    }

    g_diag.board = &g_board;
    g_diag.display = &g_display;
    g_diag.settings = &g_settings;
    g_diag.audio = g_audio.ready() ? &g_audio : nullptr;
    g_diag.hooks.set_pattern = &set_pattern;
    g_diag.hooks.get_pattern = &get_pattern;
    g_diag.hooks.run_on_ui = &ui::run_on_ui;
    g_diag.hooks.set_poll_pwr = &set_poll_pwr;
    g_diag.hooks.set_poll_touch = &set_poll_touch;
    g_diag.hooks.ui_demo = &ui_demo;
    g_diag.hooks.ui_stress = &ui_stress;
    g_diag.hooks.ui_stats = &ui_stats;
    g_diag.hooks.inject_key = &inject_key;
    g_diag.hooks.link_console = &link_console;
    g_diag.hooks.wifi_console = &wifi_console;
    g_diag.hooks.session_console = &session_console;
    g_diag.hooks.power_console = &power_console;
    g_diag.hooks.ble_console = &ble_console;
    auto c = diag::start(g_diag);
    if (!c.ok()) {
        LOG_W(TAG, "console failed: %s", esp_err_to_name(c.error()));
    }

    g_settings.log_dump();
    LOG_I(TAG, "ready at %lld ms; transport %s, input mode %s; dev %s fw %s; internal heap %u free",
          static_cast<long long>(esp_timer_get_time() / 1000), settings::transport_name(g_settings.transport()),
          settings::input_mode_name(g_settings.input_mode()), sc.info.dev.c_str(), sc.info.fw.c_str(),
          static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_INTERNAL)));
}
