#include "demo.hpp"

#include <atomic>
#include <cstdio>
#include <string>
#include "core/log.hpp"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "ui_task.hpp"

namespace demo {

using namespace screen_model;

namespace {

enum Sid : uint16_t { Launcher = 1, Chat, Notes, Pomodoro, Record, Confirm, Toast, LongLabels, SettingsPage, About };
enum Pid : uint16_t { ConfirmPopup = 1, SavedToast = 2, KeptToast = 3, HelloToast = 4 };

core::EventQueue<input::Event> *g_input = nullptr;
std::atomic<int> g_current{0};
std::atomic<uint32_t> g_real_level_ms{0};

// Demo state, touched on the ui task only (and by stress before it starts a page).
uint8_t g_pomodoro = 62;
uint32_t g_level_ms = 0;
uint32_t g_line_ms = 0;
int g_line_idx = 1;
uint32_t g_rng = 12345;
int g_setting_input = 2;
int g_setting_bright = 2;
int g_setting_volume = 3;
bool g_rec_paused = false;

const char *const kTranscript[] = {
    "we should ship the firmware by friday if the battery numbers hold up",
    "alice will write the release notes",
    "bob to check the battery life numbers on the second board",
    "the rounded corners still need a by-eye check",
    "move the standup to ten",
    "next week: pomodoro app and the android spike",
};
constexpr int kTranscriptCount = 6;

uint32_t rng()
{
    g_rng = g_rng * 1103515245u + 12345u;
    return (g_rng >> 16) & 0x7fff;
}

uint32_t now_ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }

std::string two(int v)
{
    char b[8];
    std::snprintf(b, sizeof(b), "%02d", v);
    return b;
}

std::string pomodoro_text()
{
    const int secs = 25 * 60 * g_pomodoro / 100;
    return two(secs / 60) + ":" + two(secs % 60);
}

Screen base(uint16_t sid, const char *title)
{
    Screen s;
    s.sid = sid;
    s.title = title;
    return s;
}

Screen launcher()
{
    Screen s = base(Launcher, "Pocket");
    ListMenu l;
    l.items = {{"chat", "Chat", ""},        {"notes", "Notes", "29"},     {"pomo", "Pomodoro", ""},
               {"rec", "Recording", ""},    {"confirm", "Confirm", ""},   {"toast", "Toast", ""},
               {"long", "Long labels", ""}, {"settings", "Settings", ""}, {"about", "About", "0.5"}};
    s.body = l;
    return s;
}

Screen chat(bool with_toast)
{
    Screen s = base(with_toast ? Toast : Chat, "Chat");
    TextPage t;
    t.body = "> what is the tallest mountain in europe?\n\nMount Elbrus in Russia is the tallest mountain in Europe "
             "at 5,642 metres. It sits in the Caucasus range near the border with Georgia.\n\nIts summit is a "
             "dormant volcano with two peaks.";
    t.footer = "Hold to talk";
    s.body = t;
    s.ptt = PttMode::Hold;
    if (with_toast) {
        Popup p;
        p.pid = HelloToast;
        p.kind = Popup::Toast;
        p.text = "Saved";
        p.timeout_ms = 2000;
        s.popup = p;
    }
    return s;
}

Screen notes(bool with_popup)
{
    Screen s = base(with_popup ? Confirm : Notes, "Notes");
    ListMenu l;
    l.items.push_back({"new", "+ New recording", ""});
    for (int i = 0; i < 29; i++) {
        l.items.push_back({"n" + std::to_string(i), "Standup " + std::to_string(i), "12-" + two(1 + i % 28)});
    }
    l.items[3].label = "A very long meeting title that scrolls";
    s.body = l;
    if (with_popup) {
        Popup p;
        p.pid = ConfirmPopup;
        p.kind = Popup::Confirm;
        p.text = "Stop and save the recording?";
        p.ok = "Save";
        p.cancel = "Keep going";
        s.popup = p;
    }
    return s;
}

Screen pomodoro()
{
    Screen s = base(Pomodoro, "Pomodoro");
    Meter m;
    m.label = "Focus";
    m.value = g_pomodoro;
    m.text = pomodoro_text();
    s.body = m;
    return s;
}

Screen recording()
{
    Screen s = base(Record, "Recording");
    Recording r;
    r.state = Recording::Active;
    r.hint = "hold: pause   PWR hold: back";
    r.lines = {kTranscript[0], kTranscript[1]};
    s.body = r;
    return s;
}

Screen long_labels()
{
    Screen s = base(LongLabels, "Long labels");
    ListMenu l;
    l.items = {{"a", "Short", ""},
               {"b", "A label that is clearly too long for the row", ""},
               {"c", "Another long one with a value", "v1"},
               {"d", "Medium length label", ""},
               {"e", "Quarterly planning retrospective notes", "12-03"}};
    s.body = l;
    return s;
}

const char *input_name(int v) { return v == 0 ? "buttons" : v == 1 ? "touch" : "both"; }
const char *bright_name(int v) { return v == 0 ? "20" : v == 1 ? "50" : v == 2 ? "80" : "100"; }
const char *volume_name(int v) { return v == 0 ? "off" : v == 1 ? "25" : v == 2 ? "50" : v == 3 ? "70" : "100"; }

Screen settings()
{
    Screen s = base(SettingsPage, "Settings");
    ListMenu l;
    l.items = {{"input", "Input", input_name(g_setting_input)},
               {"bright", "Brightness", bright_name(g_setting_bright)},
               {"volume", "Volume", volume_name(g_setting_volume)},
               {"brain", "Brain", "ws"},
               {"about", "About", "0.5"}};
    s.body = l;
    return s;
}

Screen about()
{
    Screen s = base(About, "About");
    TextPage t;
    t.body = "Pocket 0.5\n\nMonoUI renderer on a 184x224 one-bit frame, scaled 2x onto the AMOLED.\n\nFonts: spleen "
             "5x8, 6x12, 8x16 (BSD).\n\nThis page is local to the device; the brain will own the screens from "
             "milestone 2.\n\nScroll with the buttons or a swipe.";
    t.footer = "PWR hold: back";
    t.follow = false;
    s.body = t;
    return s;
}

Screen make(int n)
{
    switch (n) {
    case 1: return chat(false);
    case 2: return notes(false);
    case 3: return pomodoro();
    case 4: return recording();
    case 5: return notes(true);
    case 6: return chat(true);
    case 7: return long_labels();
    case 8: return settings();
    case 9: return about();
    default: return launcher();
    }
}

const char *status_text(int n)
{
    switch (n) {
    case 1: case 6: return "Chat";
    case 2: case 4: case 5: return "Notes";
    case 3: return "Pomodoro";
    case 7: return "Demo";
    case 8: case 9: return "Settings";
    default: return "Pocket";
    }
}

void push_key(input::Kind k)
{
    const input::Event ev{k, 0, 0, now_ms()};
    g_input->push(ev, pdMS_TO_TICKS(20));
}

void toast(uint16_t pid, std::string text, uint32_t timeout_ms)
{
    Popup p;
    p.pid = pid;
    p.kind = Popup::Toast;
    p.text = std::move(text);
    p.timeout_ms = timeout_ms;
    ui::post(UiCommand{PopupShow{p}});
}

}  // namespace

void init(core::EventQueue<input::Event> *input)
{
    g_input = input;
    // The status bar overlay survives page changes; set it once.
    ui::post(UiCommand{LinkSet{LinkState::Connected}});
    ui::post(UiCommand{BatterySet{72, false, true}});
    ui::post(UiCommand{ClockSet{true, 9, 41}});
}

bool show(int n)
{
    if (n < 0 || n >= kCount) {
        return false;
    }
    g_current.store(n);
    ui::post(UiCommand{StatusSet{std::string(status_text(n)), false}});
    ui::post(UiCommand{Show{make(n)}});
    return true;
}

int current() { return g_current.load(); }

void note_real_level() { g_real_level_ms.store(now_ms()); }

void on_event(const UiEvent &ev)
{
    switch (ev.kind) {
    case UiEvent::OpenSettings:
        show(8);
        return;
    case UiEvent::KeyPress:
        if (ev.key == Key::Back) {
            if (ev.sid != Launcher) {
                show(0);
            }
            return;
        }
        if (ev.sid == Pomodoro && (ev.key == Key::Up || ev.key == Key::Down)) {
            g_pomodoro = static_cast<uint8_t>(ev.key == Key::Up ? (g_pomodoro >= 90 ? 100 : g_pomodoro + 10)
                                                                 : (g_pomodoro <= 10 ? 0 : g_pomodoro - 10));
            MeterSet m;
            m.sid = Pomodoro;
            m.value = g_pomodoro;
            m.text = pomodoro_text();
            ui::post(UiCommand{m});
        } else if (ev.sid == Record && ev.key == Key::Select) {
            g_rec_paused = !g_rec_paused;
            RecState rs;
            rs.sid = Record;
            rs.state = g_rec_paused ? Recording::Paused : Recording::Active;
            rs.hint = g_rec_paused ? "paused: hold to resume" : "hold: pause   PWR hold: back";
            ui::post(UiCommand{rs});
        }
        return;
    case UiEvent::Select:
        if (ev.sid == Launcher) {
            show(ev.idx + 1);
        } else if (ev.sid == Notes) {
            if (ev.idx == 0) {
                g_rec_paused = false;
                show(4);
            } else {
                toast(HelloToast, "Opened item " + std::to_string(ev.idx), 1200);
            }
        } else if (ev.sid == SettingsPage) {
            ListItemSet set;
            set.sid = SettingsPage;
            set.idx = ev.idx;
            if (ev.idx == 0) {
                g_setting_input = (g_setting_input + 1) % 3;
                set.value = input_name(g_setting_input);
            } else if (ev.idx == 1) {
                g_setting_bright = (g_setting_bright + 1) % 4;
                set.value = bright_name(g_setting_bright);
            } else if (ev.idx == 2) {
                g_setting_volume = (g_setting_volume + 1) % 5;
                set.value = volume_name(g_setting_volume);
            } else if (ev.idx == 4) {
                show(9);
                return;
            } else {
                return;
            }
            ui::post(UiCommand{set});
        } else if (ev.sid == LongLabels) {
            toast(HelloToast, "Row " + std::to_string(ev.idx), 1000);
        }
        return;
    case UiEvent::PopupChoice:
        ui::post(UiCommand{PopupHide{ev.pid}});
        if (ev.pid == ConfirmPopup && ev.choice != UiEvent::Timeout) {
            if (ev.choice == UiEvent::Ok) {
                toast(SavedToast, "Saved", 1500);
            } else {
                toast(KeptToast, "Kept going", 1500);
            }
        }
        return;
    case UiEvent::PttStart:
        ui::post(UiCommand{StatusSet{std::nullopt, true}});
        ui::post(UiCommand{TextAppend{ev.sid, "\n\n> "}});
        return;
    case UiEvent::PttStop:
        ui::post(UiCommand{StatusSet{std::nullopt, false}});
        ui::post(UiCommand{TextAppend{ev.sid, "(you spoke)\n\nThis is a canned reply so the page has something "
                                              "new to scroll to. The real one streams from the brain."}});
        return;
    case UiEvent::Tap:
    default:
        return;
    }
}

void on_tick(uint32_t now)
{
    if (g_current.load() != 4 || g_rec_paused) {
        return;
    }
    if (now - g_level_ms >= 100 && now - g_real_level_ms.load() > 500) {
        g_level_ms = now;
        ui::post(UiCommand{LocalLevel{static_cast<uint8_t>(20 + rng() % 70)}});
    }
    if (now - g_line_ms >= 3000) {
        g_line_ms = now;
        g_line_idx = (g_line_idx + 1) % kTranscriptCount;
        ui::post(UiCommand{RecLine{Record, kTranscript[g_line_idx], false}});
    }
}

void stress(int seconds)
{
    if (seconds < 1) seconds = 1;
    if (seconds > 600) seconds = 600;
    std::printf("ui stress for %d s\n", seconds);
    ui::set_pattern(-1);
    ui::reset_stats();
    ui::CpuSnapshot before, after;
    ui::cpu_snapshot(before);
    const uint32_t t_end = now_ms() + static_cast<uint32_t>(seconds) * 1000;
    int cycles = 0;
    while (now_ms() < t_end) {
        show(2);
        vTaskDelay(pdMS_TO_TICKS(200));
        for (int i = 0; i < 8; i++) {
            push_key(input::Kind::Down);
            vTaskDelay(pdMS_TO_TICKS(60));
        }
        show(1);
        vTaskDelay(pdMS_TO_TICKS(150));
        for (int i = 0; i < 10; i++) {
            ui::post(UiCommand{TextAppend{Chat, " streamed words arrive in chunks like this one,"}});
            vTaskDelay(pdMS_TO_TICKS(50));
        }
        show(5);
        vTaskDelay(pdMS_TO_TICKS(300));
        push_key(input::Kind::Down);
        vTaskDelay(pdMS_TO_TICKS(100));
        push_key(input::Kind::Select);
        push_key(input::Kind::Release);
        vTaskDelay(pdMS_TO_TICKS(400));
        g_rec_paused = false;
        show(4);
        vTaskDelay(pdMS_TO_TICKS(800));
        show(3);
        for (int i = 0; i < 4; i++) {
            push_key(input::Kind::Up);
            vTaskDelay(pdMS_TO_TICKS(60));
        }
        show(7);
        vTaskDelay(pdMS_TO_TICKS(300));
        push_key(input::Kind::Down);
        vTaskDelay(pdMS_TO_TICKS(1200));  // the long label slides
        cycles++;
    }
    vTaskDelay(pdMS_TO_TICKS(300));
    ui::cpu_snapshot(after);
    const ui::Stats s = ui::stats();
    std::printf("stress: %d cycles, %lu frames, %lu ticks, %lu wakeups, %lu events, %lu commands, %lu dropped\n",
                cycles, static_cast<unsigned long>(s.frames), static_cast<unsigned long>(s.ticks),
                static_cast<unsigned long>(s.wakeups), static_cast<unsigned long>(s.events),
                static_cast<unsigned long>(s.commands), static_cast<unsigned long>(s.dropped));
    if (s.frames) {
        std::printf("render avg %lu us max %lu us; present avg %lu us max %lu us; %lu bands/frame of 28\n",
                    static_cast<unsigned long>(s.render_us_sum / s.frames),
                    static_cast<unsigned long>(s.render_us_max),
                    static_cast<unsigned long>(s.present_us_sum / s.frames),
                    static_cast<unsigned long>(s.present_us_max), static_cast<unsigned long>(s.bands / s.frames));
        std::printf("fps %lu, idle %lu ms of %d s\n",
                    static_cast<unsigned long>(s.frames / static_cast<uint32_t>(seconds)),
                    static_cast<unsigned long>(s.idle_ms), seconds);
    }
    ui::cpu_report(before, after);
    show(0);
}

}  // namespace demo
