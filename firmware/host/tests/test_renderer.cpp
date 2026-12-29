#include "doctest.h"
#include "screen_model/commands.hpp"
#include "screen_model/navigator.hpp"
#include "support.hpp"
#include "ui_mono/mono_renderer.hpp"

using namespace screen_model;
using ui_mono::MonoRenderer;

namespace {

Layout layout() { return Layout{}; }

StatusBar status()
{
    StatusBar st;
    st.text = "Notes";
    st.link = LinkState::Connected;
    st.battery_pct = 72;
    st.clock_valid = true;
    st.hour = 9;
    st.minute = 41;
    return st;
}

Screen list_screen()
{
    Screen s;
    s.sid = 4;
    s.title = "Notes";
    ListMenu l;
    l.items.push_back({"new", "+ New recording", ""});
    for (int i = 0; i < 29; i++) {
        l.items.push_back({"n" + std::to_string(i), "Standup " + std::to_string(i), "12-" + std::to_string(10 + i)});
    }
    l.items[3].label = "A very long meeting title that scrolls";
    s.body = l;
    s.status = status();
    return s;
}

Screen text_screen()
{
    Screen s;
    s.sid = 5;
    s.title = "Chat";
    TextPage t;
    t.body = "> what is the tallest mountain in europe?\n\nMount Elbrus in Russia is the tallest mountain in Europe at "
             "5,642 metres. It sits in the Caucasus range near the border with Georgia.\n\nIts summit is a dormant "
             "volcano with two peaks.";
    t.footer = "Hold to talk";
    s.body = t;
    s.ptt = PttMode::Hold;
    s.status = status();
    s.status.text = "Chat";
    return s;
}

Screen meter_screen()
{
    Screen s;
    s.sid = 6;
    s.title = "Pomodoro";
    Meter m;
    m.label = "Focus";
    m.value = 62;
    m.text = "15:12";
    s.body = m;
    s.status = status();
    s.status.text = "Pomodoro";
    return s;
}

Screen recording_screen()
{
    Screen s;
    s.sid = 9;
    s.title = "Recording";
    Recording r;
    r.state = Recording::Active;
    r.hint = "press to stop";
    r.lines = {"we should ship the firmware by friday", "alice will write the release notes",
               "bob to check the battery life numbers"};
    r.elapsed_base_ms = 83 * 1000;
    r.timer_running = false;
    s.body = r;
    s.status = status();
    s.status.text = "Notes";
    s.status.busy = true;
    return s;
}

void render_settled(MonoRenderer &r, Screen &s, display::Frame1bpp &f, uint32_t now = 10000)
{
    r.model_changed(s, UiCommand{Show{s}});
    r.settle(s);
    r.tick(s, now);
    r.render(s, f);
}

}  // namespace

TEST_CASE("golden: list")
{
    MonoRenderer r(layout());
    Screen s = list_screen();
    display::Frame1bpp f;
    render_settled(r, s, f);
    CHECK(check_golden("list", f) == 0);
    CHECK(lit_outside_safe(layout(), f) == 0);
}

TEST_CASE("golden: list with the Bluetooth link glyph")
{
    MonoRenderer r(layout());
    Screen s = list_screen();
    s.status.link_kind = LinkKind::Ble;
    display::Frame1bpp f;
    render_settled(r, s, f);
    CHECK(check_golden("list_ble", f) == 0);
    CHECK(lit_outside_safe(layout(), f) == 0);
    // The rune differs from the Wi-Fi glyph and the rest of the frame is the same.
    Screen w = list_screen();
    display::Frame1bpp g;
    MonoRenderer r2(layout());
    render_settled(r2, w, g);
    int diff = 0;
    for (int y = 0; y < display::kLogicalH; y++) {
        for (int x = 0; x < display::kLogicalW; x++) {
            if (f.get(x, y) != g.get(x, y)) {
                diff++;
                CHECK(y >= layout().y);
                CHECK(y < layout().y + Layout::kStatusH);  // only inside the status bar
            }
        }
    }
    CHECK(diff > 0);
    CHECK(diff < 40);
}

TEST_CASE("golden: list scrolled with the cursor near the end")
{
    MonoRenderer r(layout());
    Screen s = list_screen();
    Navigator nav;
    for (int i = 0; i < 25; i++) {
        nav.handle(s, layout(), InputKind::Down, 0, 0, 0);
    }
    display::Frame1bpp f;
    render_settled(r, s, f);
    CHECK(check_golden("list_scrolled", f) == 0);
    CHECK(lit_outside_safe(layout(), f) == 0);
}

TEST_CASE("golden: text page following the tail")
{
    MonoRenderer r(layout());
    Screen s = text_screen();
    display::Frame1bpp f;
    render_settled(r, s, f);
    CHECK(check_golden("text", f) == 0);
    CHECK(lit_outside_safe(layout(), f) == 0);
    CHECK(s.text()->content_h > 0);
}

TEST_CASE("golden: meter")
{
    MonoRenderer r(layout());
    Screen s = meter_screen();
    display::Frame1bpp f;
    render_settled(r, s, f);
    CHECK(check_golden("meter", f) == 0);
    CHECK(lit_outside_safe(layout(), f) == 0);
}

TEST_CASE("golden: recording")
{
    MonoRenderer r(layout());
    Screen s = recording_screen();
    display::Frame1bpp f;
    render_settled(r, s, f);
    CHECK(check_golden("recording", f) == 0);
    CHECK(lit_outside_safe(layout(), f) == 0);
}

TEST_CASE("golden: confirm popup over a list")
{
    MonoRenderer r(layout());
    Screen s = list_screen();
    display::Frame1bpp f;
    render_settled(r, s, f);
    Popup p;
    p.pid = 7;
    p.kind = Popup::Confirm;
    p.text = "Stop and save the recording?";
    p.ok = "Save";
    p.cancel = "Keep going";
    apply(s, UiCommand{PopupShow{p}}, 10000);
    r.model_changed(s, UiCommand{PopupShow{p}});
    r.settle(s);
    r.tick(s, 10020);
    r.render(s, f);
    CHECK(check_golden("popup_confirm", f) == 0);
    CHECK(lit_outside_safe(layout(), f) == 0);
}

TEST_CASE("golden: toast over a text page")
{
    MonoRenderer r(layout());
    Screen s = text_screen();
    display::Frame1bpp f;
    render_settled(r, s, f);
    Popup p;
    p.pid = 8;
    p.kind = Popup::Toast;
    p.text = "Saved";
    p.timeout_ms = 1500;
    apply(s, UiCommand{PopupShow{p}}, 10000);
    r.model_changed(s, UiCommand{PopupShow{p}});
    r.settle(s);
    r.tick(s, 10020);
    r.render(s, f);
    CHECK(check_golden("toast", f) == 0);
    CHECK(lit_outside_safe(layout(), f) == 0);
}

TEST_CASE("animations converge and the renderer goes idle")
{
    MonoRenderer r(layout());
    Screen s = list_screen();
    s.list()->items.resize(5);  // no long labels, no scrollbar: can go idle
    s.list()->items[3].label = "Item";
    s.status.busy = false;
    display::Frame1bpp f;
    r.model_changed(s, UiCommand{Show{s}});
    uint32_t now = 1000;
    int frames = 0;
    for (int i = 0; i < 60 && !r.idle(s); i++) {
        now += 20;
        if (r.tick(s, now)) {
            r.render(s, f);
            frames++;
        }
    }
    CHECK(r.idle(s));
    CHECK(frames > 3);
    // Move the cursor: a new animation, then idle again.
    Navigator nav;
    nav.handle(s, layout(), InputKind::Down, 0, 0, 0);
    r.local_changed(s);
    CHECK_FALSE(r.idle(s));
    for (int i = 0; i < 60 && !r.idle(s); i++) {
        now += 20;
        if (r.tick(s, now)) {
            r.render(s, f);
        }
    }
    CHECK(r.idle(s));
    CHECK(lit_outside_safe(layout(), f) == 0);
}

TEST_CASE("every screen stays inside the safe area through an animation")
{
    MonoRenderer r(layout());
    Screen s = list_screen();
    display::Frame1bpp f;
    r.model_changed(s, UiCommand{Show{s}});
    uint32_t now = 1000;
    Navigator nav;
    for (int i = 0; i < 40; i++) {
        now += 20;
        if (i % 10 == 5) {
            nav.handle(s, layout(), InputKind::Down, 0, 0, 0);
            r.local_changed(s);
        }
        r.tick(s, now);
        r.render(s, f);
        CHECK(lit_outside_safe(layout(), f) == 0);
    }
}

TEST_CASE("long popup text stays inside its box: a toast clears the header, a confirm keeps its button row")
{
    const Layout L = layout();
    constexpr int kLinePitch = 13;  // body font 12 + 1, as in the renderer
    std::string text;
    for (int i = 0; i < 20; i++) {
        text += "line " + std::to_string(i) + " of a very long popup text\n";
    }
    // Toast over an empty text page: only the toast may light the rows
    // between the header and the strip above the bottom inset.
    {
        MonoRenderer r(L);
        Screen s = text_screen();
        s.text()->body.clear();
        display::Frame1bpp f;
        render_settled(r, s, f);
        Popup p;
        p.pid = 8;
        p.kind = Popup::Toast;
        p.text = text;
        apply(s, UiCommand{PopupShow{p}}, 10000);
        r.model_changed(s, UiCommand{PopupShow{p}});
        r.settle(s);
        r.tick(s, 10020);
        r.render(s, f);
        const int toast_top = L.y + L.h - (4 * kLinePitch + 10) - 10;  // four lines at most
        int lit = 0;
        for (int y = L.body_top() + 2; y < toast_top - 1; y++) {
            for (int x = L.x; x < L.x + L.w; x++) {
                lit += f.get(x, y) ? 1 : 0;
            }
        }
        CHECK(lit == 0);
        CHECK(lit_outside_safe(L, f) == 0);
    }
    // Confirm over a list: the rows between the last text line and the
    // button labels are empty inside the box.
    {
        MonoRenderer r(L);
        Screen s = list_screen();
        display::Frame1bpp f;
        render_settled(r, s, f);
        Popup p;
        p.pid = 7;
        p.kind = Popup::Confirm;
        p.text = text;
        p.ok = "Save";
        p.cancel = "Keep";
        apply(s, UiCommand{PopupShow{p}}, 10000);
        r.model_changed(s, UiCommand{PopupShow{p}});
        r.settle(s);
        r.tick(s, 10020);
        r.render(s, f);
        const int max_h = L.h - 2 * Layout::kStatusH;
        const int lines = (max_h - 10 - 26) / kLinePitch;
        const int h = 10 + lines * kLinePitch + 26;
        const int y = L.content_top() + (L.h - Layout::kStatusH - h) / 2;
        const int x = L.x + Layout::kPopupMargin;
        const int w = L.popup_w();
        const int text_end = y + 5 + lines * kLinePitch;
        const int buttons_top = y + h - 18 - 2;
        REQUIRE(buttons_top > text_end + 2);
        int lit = 0;
        for (int yy = text_end + 1; yy < buttons_top; yy++) {
            for (int xx = x + 3; xx < x + w - 3; xx++) {
                lit += f.get(xx, yy) ? 1 : 0;
            }
        }
        CHECK(lit == 0);
        CHECK(lit_outside_safe(L, f) == 0);
    }
}
