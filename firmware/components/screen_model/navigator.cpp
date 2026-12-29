#include "screen_model/navigator.hpp"

namespace screen_model {

namespace {

UiEvent key_event(const Screen &s, Key k)
{
    UiEvent ev;
    ev.kind = UiEvent::KeyPress;
    ev.sid = s.sid;
    ev.key = k;
    return ev;
}

UiEvent select_event(const Screen &s, int idx)
{
    UiEvent ev;
    ev.kind = UiEvent::Select;
    ev.sid = s.sid;
    ev.idx = static_cast<int16_t>(idx);
    return ev;
}

UiEvent ptt_event(const Screen &s, bool start)
{
    UiEvent ev;
    ev.kind = start ? UiEvent::PttStart : UiEvent::PttStop;
    ev.sid = s.sid;
    return ev;
}

UiEvent popup_event(const Screen &s, UiEvent::Choice choice)
{
    UiEvent ev;
    ev.kind = UiEvent::PopupChoice;
    ev.sid = s.sid;
    ev.pid = s.popup ? s.popup->pid : 0;
    ev.choice = choice;
    return ev;
}

}  // namespace

const char *key_name(Key k)
{
    switch (k) {
    case Key::Up: return "up";
    case Key::Down: return "down";
    case Key::Select: return "select";
    case Key::Back: return "back";
    case Key::Long: return "long";
    }
    return "?";
}

const char *event_name(const UiEvent &ev)
{
    switch (ev.kind) {
    case UiEvent::Select: return "select";
    case UiEvent::KeyPress: return key_name(ev.key);
    case UiEvent::Tap: return "tap";
    case UiEvent::PopupChoice: return "popup";
    case UiEvent::PttStart: return "ptt_start";
    case UiEvent::PttStop: return "ptt_stop";
    case UiEvent::OpenSettings: return "open_settings";
    }
    return "?";
}

int Navigator::list_row_at(const Screen &s, const Layout &L, int16_t x, int16_t y)
{
    const auto *l = s.list();
    if (!l || l->items.empty()) {
        return -1;
    }
    if (x < L.x || x >= L.text_right() || y < L.list_top() || y >= L.list_bottom()) {
        return -1;
    }
    const int row = (y - L.list_top()) / Layout::kRowH;
    const int idx = l->first_visible + row;
    if (idx < 0 || idx >= static_cast<int>(l->items.size())) {
        return -1;
    }
    return idx;
}

int Navigator::popup_button_at(const Screen &s, const Layout &L, int16_t x, int16_t y)
{
    if (!s.popup || s.popup->kind != Popup::Confirm) {
        return -1;
    }
    // The renderer puts the two buttons on the last 20 px of the box, each
    // taking half of its width. The box is centred; its height depends on
    // the wrapped text, so accept anything in the lower half of the content
    // area and split by x.
    const int mid = L.x + L.w / 2;
    if (y < L.y + L.h / 2) {
        return -1;
    }
    return x < mid ? 0 : 1;
}

NavResult Navigator::move(Screen &s, const Layout &L, int delta) const
{
    NavResult r;
    auto *l = s.list();
    if (!l || l->items.empty()) {
        return r;
    }
    const int n = static_cast<int>(l->items.size());
    int sel = l->selected + delta;
    if (sel < 0) {
        sel = n - 1;  // wrap
    } else if (sel >= n) {
        sel = 0;
    }
    if (sel == l->selected) {
        return r;
    }
    l->selected = static_cast<int16_t>(sel);
    keep_selection_visible(s, L);
    r.changed = true;
    return r;
}

bool Navigator::keep_selection_visible(Screen &s, const Layout &L)
{
    auto *l = s.list();
    if (!l || l->items.empty()) {
        return false;
    }
    const int n = static_cast<int>(l->items.size());
    const int rows = L.visible_rows();
    int fv = l->first_visible;
    if (l->selected < fv) {
        fv = l->selected;
    } else if (l->selected >= fv + rows) {
        fv = l->selected - rows + 1;
    }
    const int max_fv = n > rows ? n - rows : 0;   // no empty rows after the last item
    if (fv > max_fv) {
        fv = max_fv;
    }
    if (fv < 0) {
        fv = 0;
    }
    if (fv == l->first_visible) {
        return false;
    }
    l->first_visible = static_cast<int16_t>(fv);
    return true;
}

NavResult Navigator::handle_popup(Screen &s, const Layout &L, InputKind k, int16_t x, int16_t y) const
{
    NavResult r;
    Popup &p = *s.popup;
    switch (k) {
    case InputKind::Up:
    case InputKind::Down:
    case InputKind::SwipeUp:
    case InputKind::SwipeDown:
    case InputKind::SwipeLeft:
    case InputKind::SwipeRight:
        if (p.kind == Popup::Confirm) {
            p.focus = p.focus ? 0 : 1;
            r.changed = true;
        }
        return r;
    case InputKind::Select:
        if (p.kind == Popup::Toast) {
            r.event = popup_event(s, UiEvent::Ok);
        } else if (p.kind == Popup::Message) {
            r.event = popup_event(s, UiEvent::Ok);
        } else {
            r.event = popup_event(s, p.focus == 0 ? UiEvent::Ok : UiEvent::Cancel);
        }
        return r;
    case InputKind::Back:
        r.event = popup_event(s, p.kind == Popup::Toast ? UiEvent::Ok : UiEvent::BackOut);
        return r;
    case InputKind::Tap: {
        const int b = popup_button_at(s, L, x, y);
        if (p.kind == Popup::Confirm && b >= 0) {
            p.focus = static_cast<uint8_t>(b);
            r.event = popup_event(s, b == 0 ? UiEvent::Ok : UiEvent::Cancel);
        } else if (p.kind != Popup::Confirm) {
            r.event = popup_event(s, UiEvent::Ok);
        }
        return r;
    }
    case InputKind::LongTouch:
    case InputKind::Release:
    case InputKind::OpenSettings:
        return r;  // swallowed while a popup is up
    }
    return r;
}

NavResult Navigator::handle(Screen &s, const Layout &L, InputKind k, int16_t x, int16_t y, uint32_t now_ms) const
{
    (void)now_ms;
    NavResult r;

    if (k == InputKind::OpenSettings) {
        UiEvent ev;
        ev.kind = UiEvent::OpenSettings;
        ev.sid = s.sid;
        r.event = ev;
        return r;
    }

    // Push-to-talk comes before everything else: the hold must stop even if
    // a popup appeared or the screen changed meanwhile (apply(Show) keeps
    // ptt_hold, so the stop goes out with the new sid; the brain matches it
    // by stream). In toggle mode the trailing release is swallowed.
    if (k == InputKind::Release && s.ptt_hold) {
        s.ptt_hold = false;
        s.ptt_active = false;
        r.changed = true;
        r.event = ptt_event(s, false);
        return r;
    }
    if (s.ptt_active && k == InputKind::Release) {
        return r;
    }

    if (s.popup) {
        return handle_popup(s, L, k, x, y);
    }

    const bool ptt_capable = s.ptt != PttMode::Off;
    const auto kind = s.kind();
    const bool local_up_down = (kind == BodyKind::List || kind == BodyKind::Text) && !s.forward_up_down;

    switch (k) {
    case InputKind::Up:
    case InputKind::SwipeDown:
        if (!local_up_down) {
            r.event = key_event(s, Key::Up);
            return r;
        }
        if (kind == BodyKind::List) {
            return move(s, L, -1);
        }
        if (auto *t = s.text()) {
            const int step = t->view_h > 12 ? t->view_h - 12 : 12;
            t->scroll_px -= step;
            if (t->scroll_px < 0) {
                t->scroll_px = 0;
            }
            t->user_scrolled = true;
            r.changed = true;
        }
        return r;
    case InputKind::Down:
    case InputKind::SwipeUp:
        if (!local_up_down) {
            r.event = key_event(s, Key::Down);
            return r;
        }
        if (kind == BodyKind::List) {
            return move(s, L, +1);
        }
        if (auto *t = s.text()) {
            const int step = t->view_h > 12 ? t->view_h - 12 : 12;
            const int max = t->content_h > t->view_h ? t->content_h - t->view_h : 0;
            t->scroll_px += step;
            if (t->scroll_px >= max) {
                t->scroll_px = max;
                t->user_scrolled = false;  // back at the tail: follow again
            }
            r.changed = true;
        }
        return r;
    case InputKind::Select:
        if (ptt_capable) {
            if (s.ptt == PttMode::Hold) {
                s.ptt_active = true;
                s.ptt_hold = true;
                r.changed = true;
                r.event = ptt_event(s, true);
            } else {  // toggle
                s.ptt_active = !s.ptt_active;
                r.changed = true;
                r.event = ptt_event(s, s.ptt_active);
            }
            return r;
        }
        if (auto *l = s.list()) {
            if (!l->items.empty()) {
                r.event = select_event(s, l->selected);
            }
            return r;
        }
        r.event = key_event(s, Key::Select);
        return r;
    case InputKind::Release:
        return r;  // the end of a hold that was not a push-to-talk: nothing
    case InputKind::Back:
    case InputKind::SwipeRight:
        r.event = key_event(s, Key::Back);
        return r;
    case InputKind::SwipeLeft:
        return r;
    case InputKind::LongTouch:
        if (ptt_capable) {
            if (s.ptt == PttMode::Hold) {
                s.ptt_active = true;
                s.ptt_hold = true;
                r.changed = true;
                r.event = ptt_event(s, true);
            } else {
                s.ptt_active = !s.ptt_active;
                r.changed = true;
                r.event = ptt_event(s, s.ptt_active);
            }
            return r;
        }
        r.event = key_event(s, Key::Long);
        return r;
    case InputKind::Tap: {
        if (auto *l = s.list()) {
            const int row = list_row_at(s, L, x, y);
            if (row >= 0) {
                l->selected = static_cast<int16_t>(row);
                r.changed = true;
                r.event = select_event(s, row);
            }
            return r;
        }
        if (ptt_capable && s.ptt == PttMode::Toggle) {
            s.ptt_active = !s.ptt_active;
            r.changed = true;
            r.event = ptt_event(s, s.ptt_active);
            return r;
        }
        UiEvent ev;
        ev.kind = UiEvent::Tap;
        ev.sid = s.sid;
        ev.x = x;
        ev.y = y;
        r.event = ev;
        return r;
    }
    case InputKind::OpenSettings:
        break;
    }
    return r;
}

NavResult Navigator::tick(Screen &s, uint32_t now_ms) const
{
    NavResult r;
    if (s.popup && s.popup->timeout_ms > 0 && now_ms - s.popup->shown_at_ms >= s.popup->timeout_ms) {
        r.event = popup_event(s, UiEvent::Timeout);
    }
    return r;
}

}  // namespace screen_model
