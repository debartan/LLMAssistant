#include "screen_model/commands.hpp"

#include <algorithm>

namespace screen_model {

namespace {

template <class... Ts>
struct Overload : Ts... {
    using Ts::operator()...;
};
template <class... Ts>
Overload(Ts...) -> Overload<Ts...>;

void clip_items(std::vector<ListItem> &items)
{
    if (items.size() > kMaxListItems) {
        items.resize(kMaxListItems);
    }
    for (auto &it : items) {
        clip_utf8(it.label, kMaxLabelBytes);
        clip_utf8(it.value, 16);
    }
}

// Drop whole lines from the front until the body fits.
void trim_body(core::PsramString &body)
{
    if (body.size() <= kMaxTextBytes) {
        return;
    }
    std::size_t cut = body.size() - kMaxTextBytes;
    const std::size_t nl = body.find('\n', cut);
    if (nl != core::PsramString::npos && nl + 1 < body.size()) {
        cut = nl + 1;
    } else {
        while (cut < body.size() && (static_cast<unsigned char>(body[cut]) & 0xC0) == 0x80) {
            cut++;
        }
    }
    body.erase(0, cut);
}

void clamp_selection(ListMenu &l)
{
    const int n = static_cast<int>(l.items.size());
    if (n == 0) {
        l.selected = 0;
        l.first_visible = 0;
        return;
    }
    if (l.selected < 0) {
        l.selected = 0;
    }
    if (l.selected >= n) {
        l.selected = static_cast<int16_t>(n - 1);
    }
    if (l.first_visible > l.selected) {
        l.first_visible = l.selected;
    }
    if (l.first_visible < 0) {
        l.first_visible = 0;
    }
}

void push_line(Recording &r, std::string text)
{
    clip_utf8(text, kMaxLineBytes);
    r.lines.push_back(std::move(text));
    while (r.lines.size() > kMaxRecLines) {
        r.lines.erase(r.lines.begin());
    }
}

}  // namespace

Applied apply(Screen &s, const UiCommand &cmd, uint32_t now_ms)
{
    return std::visit(
        Overload{
            [&](const Show &c) -> Applied {
                // The status bar and the physical push-to-talk state survive
                // a page change: a hold that began on the old screen still
                // ends with its Release (the brain matches the stop by
                // stream, PROTOCOL.md section 4).
                const StatusBar status = s.status;
                const bool ptt_active = s.ptt_active;
                const bool ptt_hold = s.ptt_hold;
                std::optional<Popup> live = std::move(s.popup);
                s = c.screen;
                s.status = status;
                s.ptt_active = ptt_active;
                s.ptt_hold = ptt_hold;
                clip_utf8(s.title, kMaxTitleBytes);
                if (auto *l = s.list()) {
                    clip_items(l->items);
                    clamp_selection(*l);
                } else if (auto *t = s.text()) {
                    trim_body(t->body);
                    clip_utf8(t->footer, 40);
                    t->scroll_px = 0;
                    t->user_scrolled = false;
                } else if (auto *r = s.recording()) {
                    r->base_set_at_ms = now_ms;
                    r->timer_running = r->state == Recording::Active;
                    while (r->lines.size() > kMaxRecLines) {
                        r->lines.erase(r->lines.begin());
                    }
                }
                if (s.popup) {
                    if (live && live->pid == s.popup->pid) {
                        // The same dialog carried across by the session (section
                        // 3: the popup is an overlay, not part of the page): keep
                        // its focus and its clock, so a timed popup does not
                        // restart on every screen.show.
                        s.popup = std::move(live);
                    } else {
                        clip_utf8(s.popup->text, kMaxPopupTextBytes);
                        s.popup->shown_at_ms = now_ms;
                        s.popup->focus = 0;
                    }
                }
                return Applied::NewScreen;
            },
            [&](const TextAppend &c) -> Applied {
                auto *t = s.text();
                if (!t || c.sid != s.sid) {
                    return Applied::Ignored;
                }
                t->body.append(c.text.data(), c.text.size());
                trim_body(t->body);
                return Applied::Changed;
            },
            [&](const TextBody &c) -> Applied {
                auto *t = s.text();
                if (!t || c.sid != s.sid) {
                    return Applied::Ignored;
                }
                t->body.assign(c.body.data(), c.body.size());
                trim_body(t->body);
                t->user_scrolled = false;  // follow re-sticks on a body replace
                return Applied::Changed;
            },
            [&](const TextTitle &c) -> Applied {
                if (c.sid != s.sid) {
                    return Applied::Ignored;
                }
                s.title = c.title;
                clip_utf8(s.title, kMaxTitleBytes);
                return Applied::Changed;
            },
            [&](const TextFooter &c) -> Applied {
                auto *t = s.text();
                if (!t || c.sid != s.sid) {
                    return Applied::Ignored;
                }
                t->footer = c.footer;
                clip_utf8(t->footer, 40);
                return Applied::Changed;
            },
            [&](const ListItems &c) -> Applied {
                auto *l = s.list();
                if (!l || c.sid != s.sid) {
                    return Applied::Ignored;
                }
                l->items = c.items;
                clip_items(l->items);
                if (c.sel) {
                    l->selected = *c.sel;
                }
                clamp_selection(*l);
                return Applied::Changed;
            },
            [&](const ListItemSet &c) -> Applied {
                auto *l = s.list();
                if (!l || c.sid != s.sid || c.idx < 0 || c.idx >= static_cast<int>(l->items.size())) {
                    return Applied::Ignored;
                }
                if (c.label) {
                    l->items[c.idx].label = *c.label;
                    clip_utf8(l->items[c.idx].label, kMaxLabelBytes);
                }
                if (c.value) {
                    l->items[c.idx].value = *c.value;
                    clip_utf8(l->items[c.idx].value, 16);
                }
                return Applied::Changed;
            },
            [&](const ListSel &c) -> Applied {
                auto *l = s.list();
                if (!l || c.sid != s.sid) {
                    return Applied::Ignored;
                }
                l->selected = c.idx;
                clamp_selection(*l);
                return Applied::Changed;
            },
            [&](const MeterSet &c) -> Applied {
                auto *m = s.meter();
                if (!m || c.sid != s.sid) {
                    return Applied::Ignored;
                }
                if (c.value) {
                    m->value = *c.value > 100 ? 100 : *c.value;
                }
                if (c.label) {
                    m->label = *c.label;
                }
                if (c.text) {
                    m->text = *c.text;
                }
                return Applied::Changed;
            },
            [&](const RecLine &c) -> Applied {
                auto *r = s.recording();
                if (!r || c.sid != s.sid) {
                    return Applied::Ignored;
                }
                if (c.replace && !r->lines.empty()) {
                    r->lines.back() = c.text;
                    clip_utf8(r->lines.back(), kMaxLineBytes);
                } else {
                    push_line(*r, c.text);
                }
                return Applied::Changed;
            },
            [&](const RecLines &c) -> Applied {
                auto *r = s.recording();
                if (!r || c.sid != s.sid) {
                    return Applied::Ignored;
                }
                r->lines.clear();
                for (const auto &line : c.lines) {
                    push_line(*r, line);
                }
                return Applied::Changed;
            },
            [&](const RecState &c) -> Applied {
                auto *r = s.recording();
                if (!r || c.sid != s.sid) {
                    return Applied::Ignored;
                }
                // Freeze or resume the local timer without losing the elapsed value.
                if (r->timer_running) {
                    r->elapsed_base_ms += now_ms - r->base_set_at_ms;
                }
                r->base_set_at_ms = now_ms;
                r->state = c.state;
                r->timer_running = c.state == Recording::Active;
                if (c.hint) {
                    r->hint = *c.hint;
                }
                return Applied::Changed;
            },
            [&](const PopupShow &c) -> Applied {
                s.popup = c.popup;
                clip_utf8(s.popup->text, kMaxPopupTextBytes);
                s.popup->shown_at_ms = now_ms;
                s.popup->focus = 0;
                return Applied::Changed;
            },
            [&](const PopupHide &c) -> Applied {
                if (!s.popup || s.popup->pid != c.pid) {
                    return Applied::Ignored;
                }
                s.popup.reset();
                return Applied::Changed;
            },
            [&](const StatusSet &c) -> Applied {
                if (c.text) {
                    s.status.text = *c.text;
                    clip_utf8(s.status.text, 12);
                }
                if (c.busy) {
                    s.status.busy = *c.busy;
                }
                return Applied::Changed;
            },
            [&](const LocalLevel &c) -> Applied {
                s.level = c.level > 100 ? 100 : c.level;
                return s.recording() ? Applied::Changed : Applied::Ignored;
            },
            [&](const ClockSet &c) -> Applied {
                s.status.clock_valid = c.valid;
                s.status.hour = c.hour;
                s.status.minute = c.minute;
                return Applied::Changed;
            },
            [&](const LinkSet &c) -> Applied {
                s.status.link = c.state;
                s.status.link_kind = c.kind;
                return Applied::Changed;
            },
            [&](const BatterySet &c) -> Applied {
                s.status.battery_pct = c.pct;
                s.status.charging = c.charging;
                s.status.usb = c.usb;
                return Applied::Changed;
            },
            [&](const PttActive &c) -> Applied {
                s.ptt_active = c.active;
                return Applied::Changed;
            },
        },
        cmd);
}

const char *command_name(const UiCommand &cmd)
{
    static const char *const names[] = {"show",       "text.append", "text.body",  "text.title", "text.footer",
                                        "list.items", "list.item",   "list.sel",   "meter.set",  "rec.line",
                                        "rec.lines",  "rec.state",   "popup.show", "popup.hide", "status.set",
                                        "level",      "clock",       "link",       "battery",    "ptt"};
    return names[cmd.index()];
}

}  // namespace screen_model
