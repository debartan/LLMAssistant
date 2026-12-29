#include "ui_mono/mono_renderer.hpp"

#include <cstdio>
#include "screen_model/navigator.hpp"

namespace ui_mono {

using screen_model::BodyKind;
using screen_model::Layout;
using screen_model::ListMenu;
using screen_model::Meter;
using screen_model::Popup;
using screen_model::Recording;
using screen_model::Screen;
using screen_model::TextPage;
using screen_model::UiCommand;

namespace {

const Font &kFontSmall = fonts::kSpleen5x8;
const Font &kFontBody = fonts::kSpleen6x12;
const Font &kFontLarge = fonts::kSpleen8x16;

constexpr int kLinePitch = 13;        // body font 12 + 1
constexpr int kIndSteps = 150 / MonoRenderer::kTickMs;
constexpr int kRowSteps = 100 / MonoRenderer::kTickMs;
constexpr int kPopupSteps = 100 / MonoRenderer::kTickMs;
constexpr int kTextSteps = 150 / MonoRenderer::kTickMs;
constexpr int kUnfoldSteps = 150 / MonoRenderer::kTickMs;
constexpr uint32_t kLabelSlideDelayMs = 400;
constexpr uint32_t kLabelSlidePauseMs = 1000;
constexpr uint32_t kSpinnerMs = 120;
constexpr uint32_t kLevelMs = 50;
constexpr int kLevelBars = 40;

template <class... Ts>
struct Overload : Ts... {
    using Ts::operator()...;
};
template <class... Ts>
Overload(Ts...) -> Overload<Ts...>;

int clamp(int v, int lo, int hi) { return v < lo ? lo : (v > hi ? hi : v); }

}  // namespace

void wrap_text(const Font &font, std::string_view text, int max_w, std::vector<Line> &out)
{
    out.clear();
    if (max_w < font.width) {
        max_w = font.width;
    }
    const std::size_t max_chars = static_cast<std::size_t>(max_w / font.width);
    std::size_t pos = 0;
    while (pos <= text.size()) {
        // One paragraph: up to the next newline.
        std::size_t end = text.find('\n', pos);
        const bool last = end == std::string_view::npos;
        if (last) {
            end = text.size();
        }
        std::string_view para = text.substr(pos, end - pos);
        std::size_t p = 0;
        if (para.empty()) {
            out.push_back({static_cast<uint32_t>(pos), 0});
        }
        while (p < para.size()) {
            // Count code points that fit.
            std::size_t i = p;
            std::size_t chars = 0;
            std::size_t last_space = std::string_view::npos;
            while (i < para.size() && chars < max_chars) {
                if (para[i] == ' ') {
                    last_space = i;
                }
                utf8_next(para, i);
                chars++;
            }
            std::size_t line_end = i;
            std::size_t next = i;
            if (i < para.size()) {
                if (para[i] == ' ') {
                    line_end = i;
                    next = i + 1;
                } else if (last_space != std::string_view::npos && last_space > p) {
                    line_end = last_space;
                    next = last_space + 1;
                }
            }
            out.push_back({static_cast<uint32_t>(pos + p), static_cast<uint32_t>(line_end - p)});
            p = next;
            if (p >= para.size()) {
                break;
            }
        }
        if (last) {
            break;
        }
        pos = end + 1;
    }
    if (out.empty()) {
        out.push_back({0, 0});
    }
}

MonoRenderer::MonoRenderer(const Layout &layout) : L_(layout) {}

// ------------------------------------------------------------ geometry

int MonoRenderer::list_row_y(const ListMenu &l, int index) const
{
    if (unfolding_) {
        const int sel_y = L_.list_top() + (l.selected - l.first_visible) * Layout::kRowH;
        return sel_y + (index - l.selected) * spacing_.cur;
    }
    return L_.list_top() + index * Layout::kRowH - scroll_.cur;
}

int MonoRenderer::label_max_w(const screen_model::ListItem &item) const
{
    const int x = L_.x + Layout::kTextX + Layout::kIndPad;
    int right = L_.text_right() - Layout::kIndPad - 2;
    if (!item.value.empty()) {
        right -= Canvas::text_width(kFontBody, item.value) + 8;
    }
    return right - x;
}

MonoRenderer::IndicatorRect MonoRenderer::indicator_target(const Screen &s) const
{
    const auto *l = s.list();
    IndicatorRect r{L_.x + Layout::kTextX, L_.list_top() + 2, 40, Layout::kRowH - 4};
    if (!l || l->items.empty()) {
        return r;
    }
    const auto &item = l->items[l->selected];
    int tw = Canvas::text_width(kFontLarge, item.label);
    const int max_w = label_max_w(item);
    if (tw > max_w) {
        tw = max_w;
    }
    r.x = L_.x + Layout::kTextX;
    r.y = list_row_y(*l, l->selected) + 2;
    r.w = tw + 2 * Layout::kIndPad;
    r.h = Layout::kRowH - 4;
    return r;
}

void MonoRenderer::popup_target(const Screen &s, int &x, int &y, int &w, int &h, std::vector<Line> &lines) const
{
    const Popup &p = *s.popup;
    w = L_.popup_w();
    wrap_text(kFontBody, p.text, w - 16, lines);
    const bool toast = p.kind == Popup::Toast;
    const bool buttons = !toast && (p.kind == Popup::Confirm || !p.ok.empty());
    // Only the lines that fit are kept, so the box height, a toast's y and
    // the drawn text agree: a toast stays a strip above the bottom inset, a
    // dialog keeps its button row clear inside the tallest box the content
    // area allows. (The device accepts more text than the protocol's 160
    // characters, and newlines stack lines whatever the length.)
    const int max_h = L_.h - 2 * Layout::kStatusH;
    const std::size_t max_lines =
        toast ? 4 : static_cast<std::size_t>((max_h - 10 - (buttons ? 26 : 6)) / kLinePitch);
    if (lines.size() > max_lines) {
        lines.resize(max_lines);
    }
    const int text_h = static_cast<int>(lines.size()) * kLinePitch;
    if (toast) {
        h = text_h + 10;
        if (h < 22) h = 22;
        x = L_.x + Layout::kPopupMargin;
        y = L_.y + L_.h - h - 10;
        return;
    }
    h = 10 + text_h + (buttons ? 26 : 6);
    if (h < 40) h = 40;
    if (h > max_h) h = max_h;
    x = L_.x + Layout::kPopupMargin;
    y = L_.content_top() + (L_.h - Layout::kStatusH - h) / 2;
}

// ------------------------------------------------------------ state

void MonoRenderer::start_page(const Screen &s)
{
    sid_ = s.sid;
    kind_ = s.kind();
    fade_step_ = 1;
    text_gen_++;
    popup_visible_ = false;
    popup_pid_ = 0;
    label_shift_ = 0;
    label_sliding_ = false;
    text_scroll_.snap(0);
    if (const auto *l = s.list()) {
        scroll_.snap(l->first_visible * Layout::kRowH);
        spacing_.snap(0);
        spacing_.target(Layout::kRowH);
        unfolding_ = !l->items.empty();
        shown_sel_ = l->selected;
        sel_changed_ms_ = now_ms_;
        const auto r = indicator_target(s);
        ind_x_.snap(r.x);
        ind_y_.snap(r.y);
        ind_w_.snap(r.w);
        ind_h_.snap(r.h);
        thumb_.snap(L_.list_top());
    } else {
        unfolding_ = false;
    }
    if (const auto *rec = s.recording()) {
        (void)rec;
        for (auto &v : level_hist_) v = 0;
        level_head_ = 0;
    }
    if (s.popup) {
        model_changed(s, UiCommand{screen_model::PopupShow{*s.popup}});
    }
    frame_pending_ = true;
}

void MonoRenderer::retarget(const Screen &s, bool snap)
{
    if (const auto *l = s.list()) {
        scroll_.target(l->first_visible * Layout::kRowH);
        const auto r = indicator_target(s);
        ind_x_.target(r.x);
        ind_y_.target(r.y);
        ind_w_.target(r.w);
        ind_h_.target(r.h);
        if (l->selected != shown_sel_) {
            shown_sel_ = l->selected;
            sel_changed_ms_ = now_ms_;
            label_shift_ = 0;
            label_sliding_ = false;
        }
        const int n = static_cast<int>(l->items.size());
        const int visible = L_.visible_rows();
        if (n > visible) {
            const int track = L_.list_bottom() - L_.list_top();
            int thumb_h = track * visible / n;
            if (thumb_h < 6) thumb_h = 6;
            thumb_.target(L_.list_top() + (track - thumb_h) * l->first_visible / (n - visible));
        }
        if (snap) {
            scroll_.snap(scroll_.tgt);
            ind_x_.snap(ind_x_.tgt);
            ind_y_.snap(ind_y_.tgt);
            ind_w_.snap(ind_w_.tgt);
            ind_h_.snap(ind_h_.tgt);
            thumb_.snap(thumb_.tgt);
        }
    }
    if (const auto *t = s.text()) {
        // The target scroll is decided in draw_text once the text is wrapped;
        // here only the user's explicit position is pushed.
        if (t->user_scrolled) {
            text_scroll_.target(t->scroll_px);
        }
        if (snap) {
            text_scroll_.snap(text_scroll_.tgt);
        }
    }
    frame_pending_ = true;
}

void MonoRenderer::model_changed(const Screen &s, const UiCommand &why)
{
    std::visit(
        Overload{
            [&](const screen_model::Show &) { start_page(s); },
            [&](const screen_model::PopupShow &c) {
                if (!s.popup) {
                    return;
                }
                int x, y, w, h;
                popup_target(s, x, y, w, h, popup_lines_);
                if (c.popup.kind == Popup::Toast) {
                    toast_y_.snap(L_.y + L_.h);
                    toast_y_.target(y);
                    pop_x_.snap(x);
                    pop_w_.snap(w);
                    pop_h_.snap(h);
                } else if (s.list() && !s.list()->items.empty() && !popup_visible_) {
                    // Grow out of the selection box.
                    pop_x_.snap(ind_x_.cur);
                    pop_y_.snap(ind_y_.cur);
                    pop_w_.snap(ind_w_.cur);
                    pop_h_.snap(ind_h_.cur);
                } else if (!popup_visible_) {
                    pop_x_.snap(L_.x + L_.w / 2);
                    pop_y_.snap(L_.y + L_.h / 2);
                    pop_w_.snap(0);
                    pop_h_.snap(0);
                }
                pop_x_.target(x);
                pop_y_.target(y);
                pop_w_.target(w);
                pop_h_.target(h);
                popup_visible_ = true;
                popup_pid_ = c.popup.pid;
                frame_pending_ = true;
            },
            [&](const screen_model::PopupHide &) {
                popup_visible_ = s.popup.has_value();
                frame_pending_ = true;
            },
            [&](const screen_model::LocalLevel &) {
                // Sampled on the tick; nothing to retarget.
            },
            [&](const screen_model::TextAppend &) {
                text_gen_++;
                retarget(s, false);
            },
            [&](const screen_model::TextBody &) {
                text_gen_++;
                retarget(s, false);
            },
            [&](const auto &) { retarget(s, false); },
        },
        why);
    if (!s.popup) {
        popup_visible_ = false;
    }
    frame_pending_ = true;
}

void MonoRenderer::local_changed(const Screen &s) { retarget(s, false); }

void MonoRenderer::settle(const Screen &s)
{
    unfolding_ = false;
    spacing_.snap(Layout::kRowH);
    fade_step_ = 0;
    retarget(s, true);
    pop_x_.snap(pop_x_.tgt);
    pop_y_.snap(pop_y_.tgt);
    pop_w_.snap(pop_w_.tgt);
    pop_h_.snap(pop_h_.tgt);
    toast_y_.snap(toast_y_.tgt);
    frame_pending_ = true;
}

bool MonoRenderer::idle(const Screen &s) const
{
    if (frame_pending_ || fade_step_ > 0 || unfolding_ || label_sliding_) {
        return false;
    }
    if (!ind_x_.done() || !ind_y_.done() || !ind_w_.done() || !ind_h_.done() || !scroll_.done() || !thumb_.done()) {
        return false;
    }
    if (!text_scroll_.done() || !pop_x_.done() || !pop_y_.done() || !pop_w_.done() || !pop_h_.done() ||
        !toast_y_.done()) {
        return false;
    }
    if (s.status.busy || s.status.link == screen_model::LinkState::Connecting) {
        return false;
    }
    if (s.popup && s.popup->timeout_ms > 0) {
        return false;
    }
    if (const auto *r = s.recording()) {
        if (r->state == Recording::Active || r->state == Recording::Processing) {
            return false;
        }
    }
    if (const auto *l = s.list()) {
        // A long selected label starts sliding after a delay.
        if (!l->items.empty()) {
            const auto &item = l->items[l->selected];
            if (Canvas::text_width(kFontLarge, item.label) > label_max_w(item)) {
                return false;
            }
        }
    }
    if (const auto *t = s.text()) {
        if (t->follow && !t->user_scrolled && !text_scroll_.done()) {
            return false;
        }
    }
    return true;
}

bool MonoRenderer::tick(const Screen &s, uint32_t now_ms)
{
    now_ms_ = now_ms;
    uint32_t elapsed = now_ms - last_tick_ms_;
    last_tick_ms_ = now_ms;
    int steps = static_cast<int>(elapsed / kTickMs);
    if (steps < 1) steps = 1;
    if (steps > 10) steps = 10;

    bool changed = frame_pending_;
    frame_pending_ = false;

    for (int k = 0; k < steps; k++) {
        if (fade_step_ > 0 && fade_step_ < 4) {
            fade_step_++;
            changed = true;
            if (fade_step_ == 4) {
                fade_step_ = 0;
            }
        }
        if (unfolding_) {
            spacing_.step(kUnfoldSteps);
            changed = true;
            if (spacing_.done()) {
                unfolding_ = false;
                retarget(s, true);
                frame_pending_ = false;
            }
        }
        changed |= !ind_x_.step(kIndSteps);
        changed |= !ind_y_.step(kIndSteps);
        changed |= !ind_w_.step(kIndSteps);
        changed |= !ind_h_.step(kIndSteps);
        changed |= !scroll_.step(kRowSteps);
        changed |= !thumb_.step(kRowSteps);
        changed |= !text_scroll_.step(kTextSteps);
        changed |= !pop_x_.step(kPopupSteps);
        changed |= !pop_y_.step(kPopupSteps);
        changed |= !pop_w_.step(kPopupSteps);
        changed |= !pop_h_.step(kPopupSteps);
        changed |= !toast_y_.step(kPopupSteps);
    }
    // Long label sliding on the selected row.
    if (const auto *l = s.list(); l && !l->items.empty() && !unfolding_) {
        const auto &item = l->items[l->selected];
        const int tw = Canvas::text_width(kFontLarge, item.label);
        const int max_w = label_max_w(item);
        if (tw > max_w) {
            if (!label_sliding_) {
                if (now_ms - sel_changed_ms_ >= kLabelSlideDelayMs && now_ms >= label_pause_ms_) {
                    label_sliding_ = true;
                }
            } else {
                label_shift_ += 1;
                changed = true;
                if (label_shift_ >= tw - max_w) {
                    label_sliding_ = false;
                    label_pause_ms_ = now_ms + kLabelSlidePauseMs;
                    sel_changed_ms_ = now_ms + kLabelSlidePauseMs;  // restart from the head after the pause
                    label_shift_ = 0;
                    frame_pending_ = true;  // one more frame with the head shown after the pause
                }
            }
        }
    }

    // Spinner while busy or connecting.
    if (s.status.busy || s.status.link == screen_model::LinkState::Connecting) {
        if (now_ms - spinner_ms_ >= kSpinnerMs) {
            spinner_ms_ = now_ms;
            spinner_ = static_cast<uint8_t>((spinner_ + 1) & 3);
            changed = true;
        }
    }

    // Recording: level history and the timer.
    if (const auto *r = s.recording()) {
        if (r->state == Recording::Active && now_ms - level_ms_ >= kLevelMs) {
            level_ms_ = now_ms;
            level_hist_[level_head_] = s.level;
            level_head_ = static_cast<uint8_t>((level_head_ + 1) % kLevelBars);
            changed = true;
        }
        if (r->timer_running && now_ms - timer_ms_ >= 200) {
            timer_ms_ = now_ms;
            changed = true;
        }
    }
    return changed;
}

std::optional<Hit> MonoRenderer::hit_test(const Screen &s, int16_t x, int16_t y) const
{
    const int row = screen_model::Navigator::list_row_at(s, L_, x, y);
    if (row < 0) {
        return std::nullopt;
    }
    Hit h;
    h.item = static_cast<int16_t>(row);
    return h;
}

// ------------------------------------------------------------ drawing

void MonoRenderer::draw_spinner(Canvas &c, int x, int y)
{
    // A 5x5 bar rotating through four phases.
    switch (spinner_) {
    case 0: c.hline(x, x + 4, y + 2); break;
    case 1:
        for (int i = 0; i < 5; i++) c.pixel(x + i, y + 4 - i);
        break;
    case 2: c.vline(x + 2, y, y + 4); break;
    default:
        for (int i = 0; i < 5; i++) c.pixel(x + i, y + i);
        break;
    }
}

// The Bluetooth rune in 5x8 px: a stem with two chevrons.
void MonoRenderer::draw_ble_rune(Canvas &c, int x, int y)
{
    static const uint8_t rows[8] = {0b00100, 0b00110, 0b10101, 0b01110, 0b01110, 0b10101, 0b00110, 0b00100};
    for (int r = 0; r < 8; r++) {
        for (int b = 0; b < 5; b++) {
            if (rows[r] & (1 << (4 - b))) {
                c.pixel(x + b, y + r);
            }
        }
    }
}

int MonoRenderer::draw_link(Canvas &c, int x_right, int y, screen_model::LinkState state, screen_model::LinkKind kind)
{
    // 7 px wide glyph, bottom aligned on an 8 px line.
    const int x = x_right - 7;
    const bool ble = kind == screen_model::LinkKind::Ble;
    switch (state) {
    case screen_model::LinkState::Connected:
        if (ble) {
            draw_ble_rune(c, x + 1, y);
            break;
        }
        c.fill_rect(x, y + 5, 2, 3);
        c.fill_rect(x + 3, y + 3, 2, 5);
        c.fill_rect(x + 6, y + 1, 1, 7);
        break;
    case screen_model::LinkState::Connecting:
        if (ble) {
            if (spinner_ & 1) {
                draw_ble_rune(c, x + 1, y);   // blinks while advertising or pairing
            }
            break;
        }
        if (spinner_ & 1) {
            c.fill_rect(x, y + 5, 2, 3);
        }
        c.rect(x + 3, y + 3, 2, 5);
        c.rect(x + 6, y + 1, 1, 7);
        break;
    case screen_model::LinkState::Error:
        c.text(x + 1, y, kFontSmall, "!");
        break;
    case screen_model::LinkState::Off:
        for (int i = 0; i < 5; i++) {
            c.pixel(x + 1 + i, y + 2 + i);
            c.pixel(x + 5 - i, y + 2 + i);
        }
        break;
    }
    return 7;
}

void MonoRenderer::draw_battery(Canvas &c, int x_right, int y, const screen_model::StatusBar &st)
{
    if (st.battery_pct < 0) {
        if (st.usb) {
            c.text(x_right - 15, y, kFontSmall, "USB");
        }
        return;
    }
    const int x = x_right - 13;
    c.rect(x, y + 1, 11, 7);
    c.fill_rect(x + 11, y + 3, 2, 3);
    const int fill = (st.battery_pct * 7 + 50) / 100;
    if (fill > 0) {
        c.fill_rect(x + 2, y + 3, fill, 3);
    }
    if (st.charging) {
        // A small bolt over the cell.
        c.pixel(x + 6, y + 2, Pen::Xor);
        c.pixel(x + 5, y + 3, Pen::Xor);
        c.pixel(x + 4, y + 4, Pen::Xor);
        c.pixel(x + 6, y + 4, Pen::Xor);
        c.pixel(x + 5, y + 5, Pen::Xor);
        c.pixel(x + 4, y + 6, Pen::Xor);
    }
}

void MonoRenderer::draw_status(Canvas &c, const Screen &s)
{
    const auto &st = s.status;
    const int y = L_.y + 4;
    int x = L_.x + Layout::kStatusInset;
    std::string_view text = st.text;
    if (text.empty() && s.kind() == BodyKind::List) {
        text = s.title;  // a list shows its title where the app name would go
    }
    x += c.text(x, y, kFontSmall, text, Pen::Set, 70);
    if (st.busy) {
        draw_spinner(c, x + 4, y + 1);
    }

    int right = L_.x + L_.w - Layout::kStatusInset;
    draw_battery(c, right, y, st);
    right -= (st.battery_pct >= 0 || st.usb) ? 18 : 0;

    char clock[8];
    if (st.clock_valid) {
        std::snprintf(clock, sizeof(clock), "%02u:%02u", st.hour, st.minute);
    } else {
        std::snprintf(clock, sizeof(clock), "--:--");
    }
    const int cw = Canvas::text_width(kFontSmall, clock);
    c.text(right - cw, y, kFontSmall, clock);
    right -= cw + 6;
    draw_link(c, right, y, st.link, st.link_kind);

    // A faint rule under the bar.
    c.dither_fill(L_.x + 6, L_.y + Layout::kStatusH - 1, L_.w - 12, 1, 2);
}

void MonoRenderer::draw_header(Canvas &c, const Screen &s)
{
    const int y = L_.content_top() + 2;
    c.text(L_.x + 4, y, kFontLarge, s.title, Pen::Set, L_.w - 8);
    c.dither_fill(L_.x + 4, L_.body_top() - 2, L_.w - 8, 1, 2);
}

void MonoRenderer::draw_scrollbar(Canvas &c, int track_y0, int track_y1, int thumb_y, int thumb_h)
{
    const int x = L_.scroll_x();
    c.hline(x, x + Layout::kScrollW - 1, track_y0);
    c.hline(x, x + Layout::kScrollW - 1, track_y1 - 1);
    c.vline(x + 1, track_y0, track_y1 - 1);
    c.fill_rect(x, thumb_y, Layout::kScrollW, thumb_h);
}

void MonoRenderer::draw_list(Canvas &c, const Screen &s, const ListMenu &l)
{
    (void)s;
    const int top = L_.list_top();
    const int bottom = L_.list_bottom();
    c.set_clip(L_.x, top, L_.w, bottom - top);
    const int n = static_cast<int>(l.items.size());
    if (n == 0) {
        c.text(L_.x + Layout::kTextX + Layout::kIndPad, top + 4, kFontLarge, "(empty)");
        c.set_clip(L_.x, L_.y, L_.w, L_.h);
        return;
    }
    const int label_x = L_.x + Layout::kTextX + Layout::kIndPad;
    for (int i = 0; i < n; i++) {
        const int y = list_row_y(l, i);
        if (y + Layout::kRowH <= top || y >= bottom) {
            continue;
        }
        const auto &item = l.items[i];
        const int max_w = label_max_w(item);
        const int tw = Canvas::text_width(kFontLarge, item.label);
        if (i == l.selected && tw > max_w && label_shift_ > 0) {
            // Slide the long label under a clip the width of the indicator.
            c.set_clip(label_x, top, max_w, bottom - top);
            c.text(label_x - label_shift_, y + 4, kFontLarge, item.label);
            c.set_clip(L_.x, top, L_.w, bottom - top);
        } else {
            c.text(label_x, y + 4, kFontLarge, item.label, Pen::Set, max_w);
        }
        if (!item.value.empty()) {
            const int vw = Canvas::text_width(kFontBody, item.value);
            c.text(L_.text_right() - 2 - vw, y + 6, kFontBody, item.value);
        }
    }
    // The selection box inverts what it covers.
    c.fill_rrect(ind_x_.cur, ind_y_.cur, ind_w_.cur, ind_h_.cur, 2, Pen::Xor);

    const int visible = L_.visible_rows();
    if (n > visible && !unfolding_) {
        const int track = bottom - top;
        int thumb_h = track * visible / n;
        if (thumb_h < 6) thumb_h = 6;
        draw_scrollbar(c, top, bottom, thumb_.cur, thumb_h);
    }
    c.set_clip(L_.x, L_.y, L_.w, L_.h);
}

void MonoRenderer::draw_text(Canvas &c, const Screen &s, const TextPage &t)
{
    draw_header(c, s);
    const bool footer = !t.footer.empty();
    const int top = L_.body_top();
    const int bottom = footer ? L_.y + L_.h - 16 : L_.body_bottom();
    const int view_h = bottom - top;
    const int x = L_.x + 4;
    int w = L_.text_right() - x;

    if (wrapped_gen_ != text_gen_ || wrapped_w_ != w) {
        wrap_text(kFontBody, std::string_view(t.body.data(), t.body.size()), w, lines_);
        wrapped_gen_ = text_gen_;
        wrapped_w_ = w;
    }
    const int content_h = static_cast<int>(lines_.size()) * kLinePitch;
    auto &tm = const_cast<TextPage &>(t);  // cache for the navigator
    tm.content_h = content_h;
    tm.view_h = view_h;

    const int max_scroll = content_h > view_h ? content_h - view_h : 0;
    int target = t.scroll_px;
    if (t.follow && !t.user_scrolled) {
        target = max_scroll;
    }
    target = clamp(target, 0, max_scroll);
    tm.scroll_px = target;
    text_scroll_.target(target);
    const int scroll = clamp(text_scroll_.cur, 0, max_scroll);

    c.set_clip(x, top, w, view_h);
    for (std::size_t i = 0; i < lines_.size(); i++) {
        const int ly = top + static_cast<int>(i) * kLinePitch - scroll;
        if (ly + kLinePitch <= top || ly >= bottom) {
            continue;
        }
        c.text(x, ly, kFontBody, std::string_view(t.body.data() + lines_[i].offset, lines_[i].length));
    }
    c.set_clip(L_.x, L_.y, L_.w, L_.h);

    if (content_h > view_h) {
        const int track = view_h;
        int thumb_h = track * view_h / content_h;
        if (thumb_h < 6) thumb_h = 6;
        const int thumb_y = top + (track - thumb_h) * scroll / max_scroll;
        draw_scrollbar(c, top, bottom, thumb_y, thumb_h);
    }
    if (footer) {
        const int fw = Canvas::text_width(kFontSmall, t.footer);
        c.text(L_.x + (L_.w - fw) / 2, L_.y + L_.h - 12, kFontSmall, t.footer);
    }
    if (s.ptt_active) {
        // Listening marker: a filled dot by the footer.
        c.fill_rrect(L_.x + 8, L_.y + L_.h - 13, 7, 7, 3);
    }
}

void MonoRenderer::draw_meter(Canvas &c, const Screen &s, const Meter &m)
{
    draw_header(c, s);
    const int top = L_.body_top();
    const int lw = Canvas::text_width(kFontLarge, m.label);
    c.text(L_.x + (L_.w - lw) / 2, top + 10, kFontLarge, m.label);
    if (m.mode == Meter::Progress) {
        const int bx = L_.x + 16;
        const int bw = L_.w - 32;
        const int by = top + 36;
        c.rect(bx, by, bw, 14);
        const int fill = (bw - 4) * m.value / 100;
        c.fill_rect(bx + 2, by + 2, fill, 10);
        char pct[8];
        std::snprintf(pct, sizeof(pct), "%u%%", m.value);
        const int pw = Canvas::text_width(kFontSmall, pct);
        c.text(bx + bw - pw, by + 17, kFontSmall, pct);
    } else {
        const int bars = 10;
        const int bw = 10, gap = 4;
        const int total = bars * bw + (bars - 1) * gap;
        const int bx = L_.x + (L_.w - total) / 2;
        const int base = top + 70;
        for (int i = 0; i < bars; i++) {
            const int h = 8 + i * 4;
            const bool lit = m.value >= (i + 1) * (100 / bars);
            if (lit) {
                c.fill_rect(bx + i * (bw + gap), base - h, bw, h);
            } else {
                c.rect(bx + i * (bw + gap), base - h, bw, h);
            }
        }
    }
    const int tw = Canvas::text_width(kFontLarge, m.text);
    c.text(L_.x + (L_.w - tw) / 2, top + 80, kFontLarge, m.text);
}

void MonoRenderer::draw_recording(Canvas &c, const Screen &s, const Recording &r)
{
    draw_header(c, s);
    const int top = L_.body_top();

    // Elapsed time, large.
    uint32_t elapsed = r.elapsed_base_ms;
    if (r.timer_running) {
        elapsed += now_ms_ - r.base_set_at_ms;
    }
    char buf[16];
    const uint32_t secs = elapsed / 1000;
    std::snprintf(buf, sizeof(buf), "%02lu:%02lu", static_cast<unsigned long>(secs / 60),
                  static_cast<unsigned long>(secs % 60));
    const int tw = Canvas::text_width(kFontLarge, buf) * 2;
    c.text_scaled(L_.x + (L_.w - tw) / 2, top + 6, kFontLarge, buf, 2);

    // State tag at the right of the header line.
    const char *tag = r.state == Recording::Active ? "REC" : r.state == Recording::Paused ? "PAUSED" :
                      r.state == Recording::Processing ? "" : "DONE";
    if (*tag) {
        const int w = Canvas::text_width(kFontSmall, tag);
        c.text(L_.x + L_.w - 4 - w, L_.content_top() + 6, kFontSmall, tag);
        if (r.state == Recording::Active && ((now_ms_ / 500) & 1)) {
            c.fill_rrect(L_.x + L_.w - 4 - w - 9, L_.content_top() + 7, 6, 6, 3);
        }
    } else {
        draw_spinner(c, L_.x + L_.w - 10, L_.content_top() + 7);
    }

    // Level history: the last 2 s, newest at the right.
    const int lh = 24;
    const int lw = kLevelBars * 3;
    const int lx = L_.x + (L_.w - lw) / 2;
    const int ly = top + 44;
    c.hline(lx, lx + lw - 1, ly + lh);
    for (int i = 0; i < kLevelBars; i++) {
        const uint8_t v = level_hist_[(level_head_ + i) % kLevelBars];
        const int h = v * lh / 100;
        if (h > 0) {
            c.fill_rect(lx + i * 3, ly + lh - h, 2, h);
        }
    }

    // Transcript: each line wrapped, the tail bottom aligned above the hint.
    const int lines_bottom = L_.y + L_.h - 16;
    const int lines_top = ly + lh + 6;
    int y = lines_bottom - kLinePitch;
    c.set_clip(L_.x, lines_top, L_.w, lines_bottom - lines_top);
    for (int i = static_cast<int>(r.lines.size()) - 1; i >= 0 && y + kLinePitch > lines_top; i--) {
        wrap_text(kFontBody, r.lines[i], L_.w - 8, lines_);
        wrapped_gen_ = ~0u;
        for (int j = static_cast<int>(lines_.size()) - 1; j >= 0 && y + kLinePitch > lines_top; j--) {
            c.text(L_.x + 4, y, kFontBody, std::string_view(r.lines[i].data() + lines_[j].offset, lines_[j].length));
            y -= kLinePitch;
        }
    }
    c.set_clip(L_.x, L_.y, L_.w, L_.h);

    if (!r.hint.empty()) {
        const int hw = Canvas::text_width(kFontSmall, r.hint);
        c.text(L_.x + (L_.w - hw) / 2, L_.y + L_.h - 12, kFontSmall, r.hint);
    }
}

void MonoRenderer::draw_popup(Canvas &c, const Screen &s)
{
    const Popup &p = *s.popup;
    const bool toast = p.kind == Popup::Toast;
    if (!toast) {
        c.dither(L_.x, L_.y, L_.w, L_.h, 2);
    }
    const int x = pop_x_.cur;
    const int y = toast ? toast_y_.cur : pop_y_.cur;
    const int w = pop_w_.cur;
    const int h = pop_h_.cur;
    if (w <= 0 || h <= 0) {
        return;
    }
    c.fill_rrect(x, y, w, h, 4, Pen::Clear);
    c.rrect(x, y, w, h, 4, Pen::Set);
    const bool settled = pop_w_.done() && pop_h_.done() && (toast ? toast_y_.done() : pop_y_.done());
    if (!settled) {
        return;  // text appears once the box has grown
    }
    c.set_clip(x + 2, y + 2, w - 4, h - 4);
    int ty = y + 5;
    for (const auto &ln : popup_lines_) {
        const std::string_view line(p.text.data() + ln.offset, ln.length);
        const int lw = Canvas::text_width(kFontBody, line);
        c.text(x + (w - lw) / 2, ty, kFontBody, line);
        ty += kLinePitch;
    }
    if (!toast) {
        if (p.kind == Popup::Confirm) {
            const std::string_view ok = p.ok.empty() ? std::string_view("OK") : std::string_view(p.ok);
            const std::string_view cancel = p.cancel.empty() ? std::string_view("Cancel") : std::string_view(p.cancel);
            const int by = y + h - 18;
            const int half = w / 2;
            const int okw = Canvas::text_width(kFontBody, ok);
            const int cw = Canvas::text_width(kFontBody, cancel);
            const int okx = x + (half - okw) / 2;
            const int cx = x + half + (half - cw) / 2;
            c.text(okx, by, kFontBody, ok);
            c.text(cx, by, kFontBody, cancel);
            if (p.focus == 0) {
                c.fill_rrect(okx - 4, by - 2, okw + 8, 16, 2, Pen::Xor);
            } else {
                c.fill_rrect(cx - 4, by - 2, cw + 8, 16, 2, Pen::Xor);
            }
        } else if (!p.ok.empty()) {
            const int by = y + h - 18;
            const int okw = Canvas::text_width(kFontBody, p.ok);
            const int okx = x + (w - okw) / 2;
            c.text(okx, by, kFontBody, p.ok);
            c.fill_rrect(okx - 4, by - 2, okw + 8, 16, 2, Pen::Xor);
        }
    }
    c.set_clip(L_.x, L_.y, L_.w, L_.h);
}

void MonoRenderer::render(const Screen &s, display::Frame1bpp &out)
{
    if (s.sid != sid_ || s.kind() != kind_) {
        start_page(s);
    }
    out.clear();
    Canvas c(out);
    c.set_clip(L_.x, L_.y, L_.w, L_.h);
    draw_status(c, s);
    std::visit(Overload{
                   [&](const ListMenu &l) { draw_list(c, s, l); },
                   [&](const TextPage &t) { draw_text(c, s, t); },
                   [&](const Meter &m) { draw_meter(c, s, m); },
                   [&](const Recording &r) { draw_recording(c, s, r); },
               },
               s.body);
    if (s.popup && popup_visible_) {
        draw_popup(c, s);
    }
    if (fade_step_ > 0 && fade_step_ < 4) {
        c.dither(L_.x, L_.y, L_.w, L_.h, fade_step_);
    }
    c.reset_clip();
    frame_pending_ = false;
}

}  // namespace ui_mono
