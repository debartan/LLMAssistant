#pragma once
// Geometry shared by the navigator (hit tests, visible rows) and the
// renderer (drawing), so taps land where the pixels are. Logical pixels.
#include <cstdint>

namespace screen_model {

// The content rectangle: the safe area inside the rounded glass.
struct Layout {
    int16_t x = 8;
    int16_t y = 10;
    int16_t w = 168;
    int16_t h = 204;
    int16_t corner_r = 22;   // the glass corner radius, for keeping things off the arcs

    static constexpr int kStatusH = 16;      // status bar height
    static constexpr int kStatusInset = 14;  // keeps the bar's ends off the corner arcs
    static constexpr int kRowH = 24;         // list row height (8x16 font + 8)
    static constexpr int kListPad = 2;       // gap between the status bar and the first row
    static constexpr int kTextX = 6;         // list text x inside the content rect
    static constexpr int kIndPad = 3;        // indicator padding around the text
    static constexpr int kScrollW = 3;       // scrollbar width
    static constexpr int kScrollGap = 2;     // gap between content and scrollbar
    static constexpr int kBottomInset = 18;  // rows and bars stop this far above the bottom (corner arcs)
    static constexpr int kHeaderH = 20;      // title line of text/meter/recording pages
    static constexpr int kPopupMargin = 12;  // popup box inset from the content edges

    int list_top() const { return y + kStatusH + kListPad; }
    int list_bottom() const { return y + h - kBottomInset; }   // exclusive
    int visible_rows() const
    {
        const int rows = (list_bottom() - list_top()) / kRowH;
        return rows < 1 ? 1 : rows;
    }
    int row_y(int row_from_top) const { return list_top() + row_from_top * kRowH; }
    int scroll_x() const { return x + w - kScrollW - 2; }   // 2 px in from the edge, off the corner arcs
    int text_right() const { return scroll_x() - kScrollGap; }  // exclusive
    int content_top() const { return y + kStatusH; }
    int body_top() const { return content_top() + kHeaderH; }   // below the header line
    int body_bottom() const { return y + h - kBottomInset; }    // exclusive
    int popup_w() const { return w - 2 * kPopupMargin; }
};

}  // namespace screen_model
