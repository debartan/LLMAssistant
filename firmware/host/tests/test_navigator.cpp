#include "doctest.h"
#include "screen_model/commands.hpp"
#include "screen_model/navigator.hpp"

using namespace screen_model;

namespace {

Screen list_screen(int n)
{
    Screen s;
    s.sid = 4;
    s.title = "Notes";
    ListMenu l;
    for (int i = 0; i < n; i++) {
        l.items.push_back({"id" + std::to_string(i), "Item " + std::to_string(i), ""});
    }
    s.body = l;
    return s;
}

Screen text_screen(PttMode ptt)
{
    Screen s;
    s.sid = 5;
    s.title = "Chat";
    TextPage t;
    t.footer = "Hold to talk";
    t.content_h = 400;
    t.view_h = 150;
    s.body = t;
    s.ptt = ptt;
    return s;
}

}  // namespace

TEST_CASE("list cursor wraps and keeps the selection visible")
{
    Layout L;
    Navigator nav;
    Screen s = list_screen(30);
    auto *l = s.list();
    const int rows = L.visible_rows();
    CHECK(rows == 7);

    auto r = nav.handle(s, L, InputKind::Up, 0, 0, 0);
    CHECK(r.changed);
    CHECK_FALSE(r.event);
    CHECK(l->selected == 29);
    CHECK(l->first_visible == 29 - rows + 1);

    r = nav.handle(s, L, InputKind::Down, 0, 0, 0);
    CHECK(l->selected == 0);
    CHECK(l->first_visible == 0);

    for (int i = 0; i < rows; i++) {
        nav.handle(s, L, InputKind::Down, 0, 0, 0);
    }
    CHECK(l->selected == rows);
    CHECK(l->first_visible == 1);
    CHECK(l->selected < l->first_visible + rows);
    CHECK(l->selected >= l->first_visible);
}

TEST_CASE("select on a list reports the row; back and long are forwarded")
{
    Layout L;
    Navigator nav;
    Screen s = list_screen(3);
    nav.handle(s, L, InputKind::Down, 0, 0, 0);
    auto r = nav.handle(s, L, InputKind::Select, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::Select);
    CHECK(r.event->idx == 1);
    CHECK(r.event->sid == 4);

    r = nav.handle(s, L, InputKind::Back, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::KeyPress);
    CHECK(r.event->key == Key::Back);

    r = nav.handle(s, L, InputKind::LongTouch, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->key == Key::Long);

    r = nav.handle(s, L, InputKind::Release, 0, 0, 0);
    CHECK_FALSE(r.event);
}

TEST_CASE("tap selects the row under the finger")
{
    Layout L;
    Navigator nav;
    Screen s = list_screen(5);
    const int y = L.row_y(2) + 5;
    auto r = nav.handle(s, L, InputKind::Tap, static_cast<int16_t>(L.x + 20), static_cast<int16_t>(y), 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::Select);
    CHECK(r.event->idx == 2);
    CHECK(s.list()->selected == 2);
    // Outside the rows: nothing.
    r = nav.handle(s, L, InputKind::Tap, static_cast<int16_t>(L.x + 20), static_cast<int16_t>(L.y + 2), 0);
    CHECK_FALSE(r.event);
}

TEST_CASE("text page scrolls locally unless the brain asked for the keys")
{
    Layout L;
    Navigator nav;
    Screen s = text_screen(PttMode::Off);
    auto r = nav.handle(s, L, InputKind::Down, 0, 0, 0);
    CHECK(r.changed);
    CHECK_FALSE(r.event);
    CHECK(s.text()->scroll_px == 138);
    CHECK_FALSE(s.text()->user_scrolled);  // still following: the tail stays the target
    r = nav.handle(s, L, InputKind::Up, 0, 0, 0);
    CHECK(s.text()->scroll_px == 0);
    CHECK(s.text()->user_scrolled);        // scrolling up suspends follow
    nav.handle(s, L, InputKind::Down, 0, 0, 0);
    nav.handle(s, L, InputKind::Down, 0, 0, 0);
    CHECK(s.text()->scroll_px == 250);     // clamped to the end
    CHECK_FALSE(s.text()->user_scrolled);  // back at the tail: follow resumes

    s.forward_up_down = true;
    r = nav.handle(s, L, InputKind::Down, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->key == Key::Down);
}

TEST_CASE("meter and recording forward every key")
{
    Layout L;
    Navigator nav;
    Screen s;
    s.sid = 6;
    s.body = Meter{};
    auto r = nav.handle(s, L, InputKind::Up, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->key == Key::Up);
    s.body = Recording{};
    r = nav.handle(s, L, InputKind::Select, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->key == Key::Select);
}

TEST_CASE("push to talk: hold and toggle")
{
    Layout L;
    Navigator nav;
    Screen s = text_screen(PttMode::Hold);
    auto r = nav.handle(s, L, InputKind::Select, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PttStart);
    CHECK(s.ptt_active);
    r = nav.handle(s, L, InputKind::Release, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PttStop);
    CHECK_FALSE(s.ptt_active);

    Screen t = text_screen(PttMode::Toggle);
    r = nav.handle(t, L, InputKind::Select, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PttStart);
    r = nav.handle(t, L, InputKind::Release, 0, 0, 0);
    CHECK_FALSE(r.event);
    r = nav.handle(t, L, InputKind::Select, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PttStop);
    // Touch: a long touch starts, a tap toggles in toggle mode.
    r = nav.handle(t, L, InputKind::Tap, 50, 100, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PttStart);
}

TEST_CASE("a popup swallows keys and reports the choice")
{
    Layout L;
    Navigator nav;
    Screen s = list_screen(3);
    Popup p;
    p.pid = 7;
    p.kind = Popup::Confirm;
    p.text = "Stop and save?";
    p.ok = "Save";
    p.cancel = "Keep going";
    apply(s, UiCommand{PopupShow{p}}, 1000);
    REQUIRE(s.popup);

    auto r = nav.handle(s, L, InputKind::Down, 0, 0, 0);
    CHECK(r.changed);
    CHECK_FALSE(r.event);
    CHECK(s.popup->focus == 1);
    CHECK(s.list()->selected == 0);  // the list did not move

    r = nav.handle(s, L, InputKind::Select, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PopupChoice);
    CHECK(r.event->pid == 7);
    CHECK(r.event->choice == UiEvent::Cancel);

    r = nav.handle(s, L, InputKind::Back, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->choice == UiEvent::BackOut);

    // Toast times out.
    Popup t;
    t.pid = 8;
    t.kind = Popup::Toast;
    t.text = "Saved";
    t.timeout_ms = 1500;
    apply(s, UiCommand{PopupShow{t}}, 2000);
    CHECK_FALSE(nav.tick(s, 3000).event);
    auto tr = nav.tick(s, 3600);
    REQUIRE(tr.event);
    CHECK(tr.event->kind == UiEvent::PopupChoice);
    CHECK(tr.event->choice == UiEvent::Timeout);
    CHECK(apply(s, UiCommand{PopupHide{8}}, 3600) == Applied::Changed);
    CHECK_FALSE(s.popup);
}

TEST_CASE("commands for another sid are ignored and limits hold")
{
    Screen s = list_screen(2);
    CHECK(apply(s, UiCommand{ListSel{99, 1}}, 0) == Applied::Ignored);
    CHECK(apply(s, UiCommand{ListSel{4, 1}}, 0) == Applied::Changed);
    CHECK(s.list()->selected == 1);

    Screen t = text_screen(PttMode::Off);
    std::string big(20000, 'x');
    big[100] = '\n';
    big[19000] = '\n';
    CHECK(apply(t, UiCommand{TextAppend{5, big}}, 0) == Applied::Changed);
    CHECK(t.text()->body.size() <= kMaxTextBytes);
    CHECK(t.text()->body[0] == 'x');

    ListItems li;
    li.sid = 4;
    for (int i = 0; i < 100; i++) {
        li.items.push_back({"i", std::string(100, 'a'), "v"});
    }
    CHECK(apply(s, UiCommand{li}, 0) == Applied::Changed);
    CHECK(s.list()->items.size() == kMaxListItems);
    CHECK(s.list()->items[0].label.size() == kMaxLabelBytes);

    Screen r;
    r.sid = 9;
    r.body = Recording{};
    for (int i = 0; i < 10; i++) {
        apply(r, UiCommand{RecLine{9, "line " + std::to_string(i), false}}, 0);
    }
    CHECK(r.recording()->lines.size() == kMaxRecLines);
    CHECK(r.recording()->lines.back() == "line 9");
    apply(r, UiCommand{RecLine{9, "edited", true}}, 0);
    CHECK(r.recording()->lines.back() == "edited");
}

TEST_CASE("brain-set selection is scrolled into view and no empty rows trail the end")
{
    Layout L;
    const int rows = L.visible_rows();
    // screen.show with sel beyond the visible rows
    Screen shown = list_screen(30);
    shown.list()->selected = 12;
    Screen s;
    apply(s, UiCommand{Show{shown}}, 0);
    CHECK(Navigator::keep_selection_visible(s, L));
    CHECK(s.list()->first_visible == 12 - rows + 1);
    CHECK(s.list()->selected == 12);
    // list.sel to the last row
    apply(s, UiCommand{ListSel{4, 29}}, 0);
    Navigator::keep_selection_visible(s, L);
    CHECK(s.list()->first_visible == 30 - rows);
    // list.items shrinking to 25 with the scroll at the end and no sel: the
    // selection clamps to the last item and the scroll closes the gap.
    ListItems li;
    li.sid = 4;
    for (int i = 0; i < 25; i++) {
        li.items.push_back({"i", "x", ""});
    }
    apply(s, UiCommand{li}, 0);
    Navigator::keep_selection_visible(s, L);
    CHECK(s.list()->selected == 24);
    CHECK(s.list()->first_visible == 25 - rows);
    // a selection already on screen moves nothing
    apply(s, UiCommand{ListSel{4, 20}}, 0);
    CHECK_FALSE(Navigator::keep_selection_visible(s, L));
    // fewer items than rows: back to the top
    ListItems few;
    few.sid = 4;
    for (int i = 0; i < 5; i++) {
        few.items.push_back({"i", "x", ""});
    }
    apply(s, UiCommand{few}, 0);
    Navigator::keep_selection_visible(s, L);
    CHECK(s.list()->first_visible == 0);
    CHECK(s.list()->selected == 4);
}

TEST_CASE("a hold survives a screen change: the release still stops push-to-talk")
{
    Layout L;
    Navigator nav;
    Screen s = text_screen(PttMode::Hold);
    auto r = nav.handle(s, L, InputKind::Select, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PttStart);
    // The brain changes the screen mid-hold (PROTOCOL.md section 4 allows it).
    Screen next = text_screen(PttMode::Off);
    next.sid = 9;
    apply(s, UiCommand{Show{next}}, 0);
    CHECK(s.ptt_active);
    CHECK(s.ptt_hold);
    r = nav.handle(s, L, InputKind::Release, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PttStop);
    CHECK(r.event->sid == 9);  // the brain matches the stop by stream, not by sid
    CHECK_FALSE(s.ptt_active);
    CHECK_FALSE(s.ptt_hold);

    // A toggle screen replacing the hold screen: same.
    Screen h = text_screen(PttMode::Hold);
    nav.handle(h, L, InputKind::LongTouch, 50, 100, 0);
    apply(h, UiCommand{Show{text_screen(PttMode::Toggle)}}, 0);
    r = nav.handle(h, L, InputKind::Release, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PttStop);

    // A new hold screen and a new press after the change: exactly one stop.
    Screen g = text_screen(PttMode::Hold);
    nav.handle(g, L, InputKind::Select, 0, 0, 0);
    apply(g, UiCommand{Show{text_screen(PttMode::Hold)}}, 0);
    r = nav.handle(g, L, InputKind::Select, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PttStart);  // the session ignores it: a capture is running
    r = nav.handle(g, L, InputKind::Release, 0, 0, 0);
    REQUIRE(r.event);
    CHECK(r.event->kind == UiEvent::PttStop);
    r = nav.handle(g, L, InputKind::Release, 0, 0, 0);
    CHECK_FALSE(r.event);

    // Toggle mode: the trailing release of the toggling press is still swallowed.
    Screen t = text_screen(PttMode::Toggle);
    nav.handle(t, L, InputKind::Select, 0, 0, 0);
    r = nav.handle(t, L, InputKind::Release, 0, 0, 0);
    CHECK_FALSE(r.event);
    CHECK(t.ptt_active);
}

TEST_CASE("a popup carried across a screen.show keeps its focus and clock; a page without one clears it")
{
    Layout L;
    Navigator nav;
    Screen s = list_screen(3);
    Popup p;
    p.pid = 7;
    p.kind = Popup::Confirm;
    p.text = "Stop and save?";
    p.timeout_ms = 5000;
    apply(s, UiCommand{PopupShow{p}}, 1000);
    nav.handle(s, L, InputKind::Down, 0, 0, 0);  // focus on cancel
    CHECK(s.popup->focus == 1);
    Screen carried = list_screen(5);
    carried.sid = 8;
    carried.popup = p;  // the session copies the overlay into the new page
    CHECK(apply(s, UiCommand{Show{carried}}, 3000) == Applied::NewScreen);
    REQUIRE(s.popup);
    CHECK(s.sid == 8);
    CHECK(s.popup->pid == 7);
    CHECK(s.popup->focus == 1);
    CHECK(s.popup->shown_at_ms == 1000);  // the timeout clock did not restart
    // A different popup in the page is stamped afresh.
    Popup q = p;
    q.pid = 9;
    carried.popup = q;
    apply(s, UiCommand{Show{carried}}, 4000);
    CHECK(s.popup->pid == 9);
    CHECK(s.popup->focus == 0);
    CHECK(s.popup->shown_at_ms == 4000);
    // A page without a popup (link loss, the local screens) wipes the overlay.
    apply(s, UiCommand{Show{list_screen(2)}}, 5000);
    CHECK_FALSE(s.popup);
}
