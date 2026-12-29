#pragma once
// One-bit drawing on the logical frame: clip rectangle, three pens (set,
// clear, xor), lines, rounded rectangles with the integer corner walk,
// dither fills and monospace text. IDF-free.
#include <cstdint>
#include <string_view>
#include "display/frame.hpp"
#include "ui_mono/font.hpp"

namespace ui_mono {

enum class Pen : uint8_t { Set, Clear, Xor };

struct Rect {
    int x = 0, y = 0, w = 0, h = 0;
    bool contains(int px, int py) const { return px >= x && py >= y && px < x + w && py < y + h; }
};

class Canvas {
public:
    explicit Canvas(display::Frame1bpp &frame) : f_(frame) { reset_clip(); }

    void set_clip(int x, int y, int w, int h);
    void set_clip(const Rect &r) { set_clip(r.x, r.y, r.w, r.h); }
    void reset_clip();
    const Rect &clip() const { return clip_; }

    void pixel(int x, int y, Pen pen = Pen::Set);
    void hline(int x0, int x1, int y, Pen pen = Pen::Set);
    void vline(int x, int y0, int y1, Pen pen = Pen::Set);
    void rect(int x, int y, int w, int h, Pen pen = Pen::Set);
    void fill_rect(int x, int y, int w, int h, Pen pen = Pen::Set);
    void rrect(int x, int y, int w, int h, int r, Pen pen = Pen::Set);
    void fill_rrect(int x, int y, int w, int h, int r, Pen pen = Pen::Set);

    // Keeps `level` quarters of the pixels in the rectangle (0..4) and
    // clears the rest: the MonoUI "blur" behind popups and the page fade.
    void dither(int x, int y, int w, int h, int level);
    // Fills with a dither pattern of `level` quarters lit.
    void dither_fill(int x, int y, int w, int h, int level);

    // Text. Returns the width drawn in pixels. `max_w` < 0 means no limit;
    // otherwise the string is cut (no ellipsis) at the first glyph that would
    // cross x + max_w.
    int text(int x, int y, const Font &font, std::string_view utf8, Pen pen = Pen::Set, int max_w = -1);
    // Same, every glyph pixel scaled by `scale`.
    int text_scaled(int x, int y, const Font &font, std::string_view utf8, int scale, Pen pen = Pen::Set);
    void glyph(int x, int y, const Font &font, uint32_t code, Pen pen = Pen::Set, int scale = 1);

    static int text_width(const Font &font, std::string_view utf8);
    // Number of code points that fit in `max_w` pixels.
    static std::size_t fit_bytes(const Font &font, std::string_view utf8, int max_w);

    // Integer square root, used by the corner walk.
    static int isqrt(int v);

private:
    bool inside(int x, int y) const { return clip_.contains(x, y); }
    void put(int x, int y, Pen pen);
    int corner_inset(int r, int dy) const;

    display::Frame1bpp &f_;
    Rect clip_;
};

// UTF-8 decoding for text drawing: returns the code point and advances `i`.
uint32_t utf8_next(std::string_view s, std::size_t &i);

}  // namespace ui_mono
