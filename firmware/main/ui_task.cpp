#include "ui_task.hpp"

#include <atomic>
#include <cstdio>
#include <cstring>
#include "core/log.hpp"
#include "core/psram.hpp"
#include "esp_timer.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "patterns.hpp"
#include "ui_mono/mono_renderer.hpp"

namespace ui {

namespace {

const char *TAG = "ui";
constexpr uint32_t kTickMs = ui_mono::MonoRenderer::kTickMs;
constexpr uint32_t kIdleWaitMs = 1000;

Config g_cfg;
core::EventQueue<screen_model::UiCommand *> *g_cmds = nullptr;
struct Deferred {
    void (*fn)(void *);
    void *ctx;
};
core::EventQueue<Deferred> *g_deferred = nullptr;
// The set the loop blocks on. Built in start(), before anyone can post:
// xQueueAddToSet refuses a queue that already holds an item.
QueueSetHandle_t g_set = nullptr;
int g_set_len = 0;
std::atomic<int> g_pattern{-1};
// Display request from the power manager: bit 0 pending, bit 1 on, bit 2
// sleep the panel (SLPIN after DISPOFF, acknowledged on g_display_done),
// bits 8..15 brightness; the request time travels separately.
std::atomic<uint32_t> g_display_req{0};
std::atomic<uint32_t> g_display_req_ms{0};
SemaphoreHandle_t g_display_done = nullptr;
bool g_display_on = true;        // ui task only
Stats g_stats;
portMUX_TYPE g_stats_mux = portMUX_INITIALIZER_UNLOCKED;

uint32_t now_ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }

// The navigator mirrors input::Kind one to one.
static_assert(static_cast<int>(screen_model::InputKind::Up) == static_cast<int>(input::Kind::Up));
static_assert(static_cast<int>(screen_model::InputKind::Tap) == static_cast<int>(input::Kind::Tap));
static_assert(static_cast<int>(screen_model::InputKind::SwipeRight) == static_cast<int>(input::Kind::SwipeRight));

struct State {
    screen_model::Screen screen;
    screen_model::Navigator nav;
    screen_model::Layout layout;
    ui_mono::MonoRenderer renderer{layout};
    display::Frame1bpp *frame = nullptr;
    int shown_pattern = -2;     // what the frame holds (-1 UI, >= 0 pattern)
    uint32_t pattern_tick = 0;
    uint32_t last_tick = 0;
};

void stats_add(const Stats &d)
{
    portENTER_CRITICAL(&g_stats_mux);
    g_stats.frames += d.frames;
    g_stats.ticks += d.ticks;
    g_stats.wakeups += d.wakeups;
    g_stats.render_us_sum += d.render_us_sum;
    if (d.render_us_max > g_stats.render_us_max) g_stats.render_us_max = d.render_us_max;
    g_stats.present_us_sum += d.present_us_sum;
    if (d.present_us_max > g_stats.present_us_max) g_stats.present_us_max = d.present_us_max;
    g_stats.bands += d.bands;
    g_stats.idle_ms += d.idle_ms;
    g_stats.events += d.events;
    g_stats.commands += d.commands;
    g_stats.skipped += d.skipped;
    portEXIT_CRITICAL(&g_stats_mux);
}

void present(State &st, Stats &d)
{
    if (!g_display_on) {
        d.skipped++;  // the panel is off; the frame is sent in full when it comes back
        return;
    }
    const auto before = g_cfg.display->stats().bands;
    const int64_t t0 = esp_timer_get_time();
    g_cfg.display->present(*st.frame);
    const uint32_t us = static_cast<uint32_t>(esp_timer_get_time() - t0);
    d.frames++;
    d.present_us_sum += us;
    if (us > d.present_us_max) d.present_us_max = us;
    d.bands += g_cfg.display->stats().bands - before;
}

void render_ui(State &st, Stats &d)
{
    const int64_t t0 = esp_timer_get_time();
    st.renderer.render(st.screen, *st.frame);
    const uint32_t us = static_cast<uint32_t>(esp_timer_get_time() - t0);
    d.render_us_sum += us;
    if (us > d.render_us_max) d.render_us_max = us;
    if (us > 6000) {
        LOG_W(TAG, "slow render %lu us: kind %d sid %u popup %d", static_cast<unsigned long>(us),
              static_cast<int>(st.screen.kind()), st.screen.sid, st.screen.popup ? 1 : 0);
    }
    present(st, d);
}

void enter_pattern(State &st, int p)
{
    st.shown_pattern = p;
    // The corner pattern must reach the glass edge: mask off while it shows.
    g_cfg.display->set_mask_enabled(p != patterns::Corners);
    switch (p) {
    case patterns::Corners: patterns::draw_corners(*st.frame); break;
    case patterns::Checker: patterns::draw_checker(*st.frame); break;
    case patterns::TouchDots: patterns::draw_touch_base(*st.frame); break;
    default: st.frame->clear(); break;
    }
    LOG_I(TAG, "pattern %d", p);
}

void enter_ui(State &st)
{
    st.shown_pattern = -1;
    g_cfg.display->set_mask_enabled(true);
    g_cfg.display->force_full();
    st.renderer.local_changed(st.screen);  // forces a frame
    st.renderer.render(st.screen, *st.frame);
    LOG_I(TAG, "ui mode");
}

void handle_command(State &st, screen_model::UiCommand *cmd, uint32_t now, Stats &d)
{
    const auto applied = screen_model::apply(st.screen, *cmd, now);
    if (applied == screen_model::Applied::Ignored) {
        LOG_D(TAG, "ignored %s", screen_model::command_name(*cmd));
    } else {
        // A brain-set selection (screen.show sel, list.sel, list.items) may
        // sit off screen: apply() has no layout, so the scroll is fixed here.
        screen_model::Navigator::keep_selection_visible(st.screen, st.layout);
        st.renderer.model_changed(st.screen, *cmd);
    }
    d.commands++;
    delete cmd;
}

void handle_input(State &st, const input::Event &ev, Stats &d)
{
    d.events++;
    if (st.shown_pattern >= 0) {
        LOG_I(TAG, "input %s x=%d y=%d", input::kind_name(ev.kind), ev.x, ev.y);
        if (st.shown_pattern == patterns::TouchDots &&
            (ev.kind == input::Kind::Tap || ev.kind == input::Kind::LongTouch || ev.kind == input::Kind::SwipeUp ||
             ev.kind == input::Kind::SwipeDown || ev.kind == input::Kind::SwipeLeft ||
             ev.kind == input::Kind::SwipeRight)) {
            patterns::draw_dot(*st.frame, ev.x, ev.y);
        }
        if (ev.kind == input::Kind::Back) {
            // PWR hold cycles the patterns and then returns to the UI.
            const int next = st.shown_pattern + 1;
            g_pattern.store(next < patterns::Count ? next : -1);
        }
        return;
    }
    const auto r = st.nav.handle(st.screen, st.layout, static_cast<screen_model::InputKind>(ev.kind), ev.x, ev.y,
                                 ev.t_ms);
    if (r.changed) {
        st.renderer.local_changed(st.screen);
    }
    if (r.event) {
        LOG_I(TAG, "event %s sid=%u idx=%d", screen_model::event_name(*r.event), r.event->sid, r.event->idx);
        if (g_cfg.on_event) {
            g_cfg.on_event(*r.event);
        }
    }
}

// Power manager requests, applied between frames on the ui task.
void apply_display_request(State &st, Stats &d)
{
    const uint32_t req = g_display_req.exchange(0);
    if (!(req & 1)) {
        return;
    }
    const bool on = req & 2;
    const bool sleep = req & 4;
    const uint8_t brightness = static_cast<uint8_t>((req >> 8) & 0xff);
    const uint32_t req_ms = g_display_req_ms.load();
    if (!on) {
        if (g_display_on) {
            g_display_on = false;
            if (auto r = g_cfg.display->set_power(false); !r.ok()) {
                LOG_W(TAG, "display off: %s", esp_err_to_name(r.error()));
            }
            LOG_I(TAG, "display off");
        }
        if (sleep) {
            // SLPIN on this task, like every other panel command (the SPI
            // device is not safe for two tasks); the power manager waits.
            if (auto r = g_cfg.display->set_sleep(true); !r.ok()) {
                LOG_W(TAG, "panel sleep: %s", esp_err_to_name(r.error()));
            }
            LOG_I(TAG, "panel asleep");
            if (g_display_done) {
                xSemaphoreGive(g_display_done);
            }
        }
        return;
    }
    if (auto r = g_cfg.display->set_brightness(brightness); !r.ok()) {
        LOG_W(TAG, "brightness %u: %s", brightness, esp_err_to_name(r.error()));
    }
    if (!g_display_on) {
        g_display_on = true;
        g_cfg.display->force_full();
        if (st.shown_pattern < 0) {
            st.renderer.render(st.screen, *st.frame);
        }
        present(st, d);
        if (auto r = g_cfg.display->set_power(true); !r.ok()) {
            LOG_W(TAG, "display on: %s", esp_err_to_name(r.error()));
        }
        const uint32_t latency = req_ms ? now_ms() - req_ms : 0;
        LOG_I(TAG, "display on, brightness %u%s%lu ms after the wake request", brightness, req_ms ? ", " : "; ",
              static_cast<unsigned long>(latency));
        if (req_ms && g_cfg.on_wake_latency) {
            g_cfg.on_wake_latency(latency);
        }
    }
}

void wake_loop(void *) {}

void task(void *)
{
    auto *st = new State;
    st->frame = static_cast<display::Frame1bpp *>(core::psram_malloc(sizeof(display::Frame1bpp)));
    st->frame->clear();

    st->last_tick = now_ms();
    for (;;) {
        Stats d;
        d.wakeups = 1;
        const int want = g_pattern.load();
        if (want != st->shown_pattern) {
            if (want >= 0) {
                enter_pattern(*st, want);
            } else {
                enter_ui(*st);
            }
            present(*st, d);
        }

        const bool pattern_mode = st->shown_pattern >= 0;
        const bool idle = pattern_mode ? st->shown_pattern != patterns::Motion : st->renderer.idle(st->screen);
        uint32_t wait_ms = kIdleWaitMs;
        if (!idle) {
            const uint32_t now = now_ms();
            const uint32_t next = st->last_tick + kTickMs;
            wait_ms = next > now ? next - now : 0;
        } else if (!pattern_mode && st->screen.popup && st->screen.popup->timeout_ms > 0) {
            // An idle screen with a toast still has a deadline: wake for it.
            const uint32_t now = now_ms();
            const uint32_t due = st->screen.popup->shown_at_ms + st->screen.popup->timeout_ms;
            const uint32_t left = static_cast<int32_t>(due - now) > 0 ? due - now : 0;
            if (left + 1 < wait_ms) {
                wait_ms = left + 1;
            }
        }
        const uint32_t t_block = now_ms();
        QueueSetMemberHandle_t ready = xQueueSelectFromSet(g_set, pdMS_TO_TICKS(wait_ms));
        if (idle) {
            d.idle_ms = now_ms() - t_block;
            // Resync the renderer's clock so the first animated step is one step.
            if (!pattern_mode) {
                st->renderer.tick(st->screen, now_ms());
                st->last_tick = now_ms();
            }
        }

        // FreeRTOS queue-set contract: receive from a member only after the
        // set named it, exactly once per result (popping members directly
        // leaves stale entries in the set: spurious wakeups, and a full set
        // asserts). Drain with a zero wait; follow-up posts from handlers add
        // their own entries. The bound keeps a self-feeding handler from
        // starving the tick and render below.
        for (int n = 0; ready != nullptr && n < 2 * g_set_len; n++) {
            if (ready == g_cmds->handle()) {
                screen_model::UiCommand *cmd = nullptr;
                if (g_cmds->pop(cmd, 0)) {
                    handle_command(*st, cmd, now_ms(), d);
                }
            } else if (ready == g_cfg.input->handle()) {
                input::Event ev;
                if (g_cfg.input->pop(ev, 0)) {
                    handle_input(*st, ev, d);
                }
            } else if (ready == g_deferred->handle()) {
                Deferred df;
                if (g_deferred->pop(df, 0)) {
                    df.fn(df.ctx);
                }
            }
            ready = xQueueSelectFromSet(g_set, 0);
        }
        apply_display_request(*st, d);

        const uint32_t now = now_ms();
        if (!pattern_mode) {
            // Toast timeouts are local and time-driven: check on every pass,
            // hide the popup, then tell the app.
            auto t = st->nav.tick(st->screen, now);
            if (t.event) {
                screen_model::UiCommand hide{screen_model::PopupHide{t.event->pid}};
                if (screen_model::apply(st->screen, hide, now) != screen_model::Applied::Ignored) {
                    st->renderer.model_changed(st->screen, hide);
                }
                if (g_cfg.on_event) {
                    g_cfg.on_event(*t.event);
                }
            }
        }
        if (now - st->last_tick >= kTickMs) {
            st->last_tick = now;
            d.ticks++;
            if (pattern_mode) {
                if (st->shown_pattern == patterns::Motion) {
                    patterns::draw_motion(*st->frame, st->pattern_tick++);
                    present(*st, d);
                } else if (d.events) {
                    present(*st, d);  // touch dots
                }
            } else {
                if (st->renderer.tick(st->screen, now)) {
                    render_ui(*st, d);
                }
            }
            if (g_cfg.on_tick) {
                g_cfg.on_tick(now);
            }
        }
        stats_add(d);
    }
}

}  // namespace

void start(const Config &cfg)
{
    g_cfg = cfg;
    g_cmds = new core::EventQueue<screen_model::UiCommand *>(64);
    g_deferred = new core::EventQueue<Deferred>(16);
    g_display_done = xSemaphoreCreateBinary();
    // The set is assembled here, before start() returns and anyone can post,
    // not on the new task: xQueueAddToSet refuses a non-empty queue, and a
    // command posted before the add would then never wake the loop (commands
    // would only drain on input or the idle timeout). main starts the input
    // task after this, so its queue is empty here too.
    g_set_len = static_cast<int>(g_cfg.input->capacity() + g_cmds->capacity() + g_deferred->capacity());
    g_set = xQueueCreateSet(static_cast<UBaseType_t>(g_set_len));
    if (!g_set || xQueueAddToSet(g_cfg.input->handle(), g_set) != pdPASS ||
        xQueueAddToSet(g_cmds->handle(), g_set) != pdPASS || xQueueAddToSet(g_deferred->handle(), g_set) != pdPASS) {
        LOG_E(TAG, "ui queue set: add failed; commands will only be drained on input or timeout");
    }
    xTaskCreatePinnedToCore(task, "ui", 8192, nullptr, 5, nullptr, 1);
}

bool run_on_ui(void (*fn)(void *ctx), void *ctx)
{
    Deferred d{fn, ctx};
    return g_deferred->push(d, pdMS_TO_TICKS(50));
}

bool post(screen_model::UiCommand cmd)
{
    auto *p = new screen_model::UiCommand(std::move(cmd));
    if (!g_cmds->push(p, pdMS_TO_TICKS(50))) {
        delete p;
        portENTER_CRITICAL(&g_stats_mux);
        g_stats.dropped++;
        portEXIT_CRITICAL(&g_stats_mux);
        LOG_W(TAG, "command queue full");
        return false;
    }
    return true;
}

void set_display(bool on, uint8_t brightness, uint32_t request_ms)
{
    g_display_req_ms.store(request_ms);
    g_display_req.store(1u | (on ? 2u : 0u) | (static_cast<uint32_t>(brightness) << 8));
    (void)run_on_ui(&wake_loop, nullptr);  // the request is read between frames; this wakes the loop
}

bool sleep_display(uint32_t timeout_ms)
{
    if (!g_display_done) {
        return false;
    }
    (void)xSemaphoreTake(g_display_done, 0);  // drop a stale acknowledgement
    g_display_req_ms.store(0);
    g_display_req.store(1u | 4u);             // off, then SLPIN
    (void)run_on_ui(&wake_loop, nullptr);     // if the queue is full the request is still read on the next pass
    return xSemaphoreTake(g_display_done, pdMS_TO_TICKS(timeout_ms)) == pdTRUE;
}

void set_pattern(int p) { g_pattern.store(p); }
int pattern() { return g_pattern.load(); }

Stats stats()
{
    portENTER_CRITICAL(&g_stats_mux);
    const Stats s = g_stats;
    portEXIT_CRITICAL(&g_stats_mux);
    return s;
}

void reset_stats()
{
    portENTER_CRITICAL(&g_stats_mux);
    g_stats = Stats{};
    portEXIT_CRITICAL(&g_stats_mux);
}

void cpu_snapshot(CpuSnapshot &out) { out.count = uxTaskGetSystemState(out.tasks, 24, &out.total); }

void cpu_report(const CpuSnapshot &a, const CpuSnapshot &b)
{
    const uint32_t total = b.total - a.total;
    if (total == 0) {
        std::printf("cpu: no run-time stats (CONFIG_FREERTOS_GENERATE_RUN_TIME_STATS?)\n");
        return;
    }
    std::printf("cpu over %lu ms (two cores, 100%% each):\n", static_cast<unsigned long>(total / 1000));
    for (UBaseType_t i = 0; i < b.count; i++) {
        uint32_t before = 0;
        for (UBaseType_t j = 0; j < a.count; j++) {
            if (a.tasks[j].xHandle == b.tasks[i].xHandle) {
                before = a.tasks[j].ulRunTimeCounter;
                break;
            }
        }
        const uint32_t run = b.tasks[i].ulRunTimeCounter - before;
        const uint32_t permille = static_cast<uint32_t>((static_cast<uint64_t>(run) * 1000) / total);
        if (permille >= 5) {
            std::printf("  %-12s %3lu.%lu%%  core %d\n", b.tasks[i].pcTaskName,
                        static_cast<unsigned long>(permille / 10), static_cast<unsigned long>(permille % 10),
                        static_cast<int>(xTaskGetCoreID(b.tasks[i].xHandle) == tskNO_AFFINITY ? -1 : xTaskGetCoreID(b.tasks[i].xHandle)));
        }
    }
}

}  // namespace ui
