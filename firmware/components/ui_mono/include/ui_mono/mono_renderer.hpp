#pragma once
// The MonoUI look: black background, white one-bit graphics, pixel fonts,
// a selection box that glides and inverts what it covers, thin scrollbars,
// popups that grow out of the selection box, dithered fades.
#include <cstdint>
#include <string_view>
#include <vector>
#include "ui_mono/canvas.hpp"
#include "ui_mono/glide.hpp"
#include "ui_mono/renderer.hpp"

namespace ui_mono {

// A wrapped line: byte offset and length into the source text.
struct Line {
    uint32_t offset;
    uint32_t length;
};

// Word-wraps UTF-8 text for a monospace font. Newlines start new lines.
void wrap_text(const Font &font, std::string_view text, int max_w, std::vector<Line> &out);

class MonoRenderer : public UiRenderer {
public:
    static constexpr int kTickMs = 20;

    explicit MonoRenderer(const screen_model::Layout &layout);
    void set_layout(const screen_model::Layout &layout) { L_ = layout; }
    const screen_model::Layout &layout() const { return L_; }

    void model_changed(const screen_model::Screen &s, const screen_model::UiCommand &why) override;
    void local_changed(const screen_model::Screen &s) override;
    bool tick(const screen_model::Screen &s, uint32_t now_ms) override;
    void render(const screen_model::Screen &s, display::Frame1bpp &out) override;
    std::optional<Hit> hit_test(const screen_model::Screen &s, int16_t x, int16_t y) const override;
    bool idle(const screen_model::Screen &s) const override;

    // Jump every animation to its target (used by tests and demos).
    void settle(const screen_model::Screen &s);

private:
    struct IndicatorRect {
        int x, y, w, h;
    };

    void start_page(const screen_model::Screen &s);
    void retarget(const screen_model::Screen &s, bool snap);
    IndicatorRect indicator_target(const screen_model::Screen &s) const;
    int list_row_y(const screen_model::ListMenu &l, int index) const;
    int label_max_w(const screen_model::ListItem &item) const;
    void popup_target(const screen_model::Screen &s, int &x, int &y, int &w, int &h, std::vector<Line> &lines) const;

    void draw_status(Canvas &c, const screen_model::Screen &s);
    void draw_header(Canvas &c, const screen_model::Screen &s);
    void draw_list(Canvas &c, const screen_model::Screen &s, const screen_model::ListMenu &l);
    void draw_text(Canvas &c, const screen_model::Screen &s, const screen_model::TextPage &t);
    void draw_meter(Canvas &c, const screen_model::Screen &s, const screen_model::Meter &m);
    void draw_recording(Canvas &c, const screen_model::Screen &s, const screen_model::Recording &r);
    void draw_popup(Canvas &c, const screen_model::Screen &s);
    void draw_scrollbar(Canvas &c, int track_y0, int track_y1, int thumb_y, int thumb_h);
    void draw_battery(Canvas &c, int x_right, int y, const screen_model::StatusBar &st);
    int draw_link(Canvas &c, int x_right, int y, screen_model::LinkState state, screen_model::LinkKind kind);
    void draw_ble_rune(Canvas &c, int x, int y);
    void draw_spinner(Canvas &c, int x, int y);

    screen_model::Layout L_;
    uint32_t now_ms_ = 0;
    uint32_t last_tick_ms_ = 0;
    bool frame_pending_ = true;

    // page transition
    uint16_t sid_ = 0xFFFF;
    screen_model::BodyKind kind_ = screen_model::BodyKind::List;
    int fade_step_ = 0;       // 0 none, 1..3 dither in, 4 settled

    // list
    Glide ind_x_, ind_y_, ind_w_, ind_h_;
    Glide scroll_;            // first row offset in px
    Glide spacing_;           // unfold-in: row pitch 0 -> kRowH
    Glide thumb_;             // scrollbar thumb y
    bool unfolding_ = false;
    int16_t shown_sel_ = -1;
    uint32_t sel_changed_ms_ = 0;
    int label_shift_ = 0;     // horizontal scroll of a long selected label
    bool label_sliding_ = false;
    uint32_t label_pause_ms_ = 0;

    // text
    Glide text_scroll_;
    std::vector<Line> lines_;
    uint32_t text_gen_ = 0;        // bumped when the body changes
    uint32_t wrapped_gen_ = ~0u;   // generation lines_ was wrapped for
    int wrapped_w_ = -1;

    // popup
    bool popup_visible_ = false;
    uint16_t popup_pid_ = 0;
    Glide pop_x_, pop_y_, pop_w_, pop_h_;
    Glide toast_y_;
    std::vector<Line> popup_lines_;

    // status / recording
    uint8_t spinner_ = 0;
    uint32_t spinner_ms_ = 0;
    uint8_t level_hist_[40] = {};
    uint8_t level_head_ = 0;
    uint32_t level_ms_ = 0;
    uint32_t timer_ms_ = 0;
};

}  // namespace ui_mono
