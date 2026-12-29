#include "ui_mono/canvas.hpp"

namespace ui_mono {

uint32_t utf8_next(std::string_view s, std::size_t &i)
{
    const auto b0 = static_cast<unsigned char>(s[i++]);
    if (b0 < 0x80) {
        return b0;
    }
    int extra = 0;
    uint32_t code = 0;
    if ((b0 & 0xE0) == 0xC0) {
        extra = 1;
        code = b0 & 0x1F;
    } else if ((b0 & 0xF0) == 0xE0) {
        extra = 2;
        code = b0 & 0x0F;
    } else if ((b0 & 0xF8) == 0xF0) {
        extra = 3;
        code = b0 & 0x07;
    } else {
        return 0xFFFD;
    }
    for (int k = 0; k < extra; k++) {
        if (i >= s.size() || (static_cast<unsigned char>(s[i]) & 0xC0) != 0x80) {
            return 0xFFFD;
        }
        code = (code << 6) | (static_cast<unsigned char>(s[i++]) & 0x3F);
    }
    return code;
}

int Canvas::isqrt(int v)
{
    if (v <= 0) {
        return 0;
    }
    int r = 0;
    while ((r + 1) * (r + 1) <= v) {
        r++;
    }
    return r;
}

void Canvas::set_clip(int x, int y, int w, int h)
{
    // Intersect with the frame.
    int x1 = x + w, y1 = y + h;
    if (x < 0) x = 0;
    if (y < 0) y = 0;
    if (x1 > display::kLogicalW) x1 = display::kLogicalW;
    if (y1 > display::kLogicalH) y1 = display::kLogicalH;
    clip_ = {x, y, x1 > x ? x1 - x : 0, y1 > y ? y1 - y : 0};
}

void Canvas::reset_clip() { clip_ = {0, 0, display::kLogicalW, display::kLogicalH}; }

void Canvas::put(int x, int y, Pen pen)
{
    switch (pen) {
    case Pen::Set: f_.set(x, y, true); break;
    case Pen::Clear: f_.set(x, y, false); break;
    case Pen::Xor: f_.set(x, y, !f_.get(x, y)); break;
    }
}

void Canvas::pixel(int x, int y, Pen pen)
{
    if (inside(x, y)) {
        put(x, y, pen);
    }
}

void Canvas::hline(int x0, int x1, int y, Pen pen)
{
    if (x0 > x1) {
        const int t = x0;
        x0 = x1;
        x1 = t;
    }
    if (y < clip_.y || y >= clip_.y + clip_.h) {
        return;
    }
    if (x0 < clip_.x) x0 = clip_.x;
    if (x1 >= clip_.x + clip_.w) x1 = clip_.x + clip_.w - 1;
    for (int x = x0; x <= x1; x++) {
        put(x, y, pen);
    }
}

void Canvas::vline(int x, int y0, int y1, Pen pen)
{
    if (y0 > y1) {
        const int t = y0;
        y0 = y1;
        y1 = t;
    }
    if (x < clip_.x || x >= clip_.x + clip_.w) {
        return;
    }
    if (y0 < clip_.y) y0 = clip_.y;
    if (y1 >= clip_.y + clip_.h) y1 = clip_.y + clip_.h - 1;
    for (int y = y0; y <= y1; y++) {
        put(x, y, pen);
    }
}

void Canvas::rect(int x, int y, int w, int h, Pen pen)
{
    if (w <= 0 || h <= 0) {
        return;
    }
    hline(x, x + w - 1, y, pen);
    if (h > 1) {
        hline(x, x + w - 1, y + h - 1, pen);
    }
    if (h > 2) {
        vline(x, y + 1, y + h - 2, pen);
        if (w > 1) {
            vline(x + w - 1, y + 1, y + h - 2, pen);
        }
    }
}

void Canvas::fill_rect(int x, int y, int w, int h, Pen pen)
{
    for (int yy = y; yy < y + h; yy++) {
        hline(x, x + w - 1, yy, pen);
    }
}

// Horizontal inset of a rounded corner at `dy` rows from the corner edge
// (0 = the outermost row). Integer walk, no floats.
int Canvas::corner_inset(int r, int dy) const
{
    if (r <= 0 || dy >= r) {
        return 0;
    }
    const int yy = r - dy;  // distance from the circle centre row, 1..r
    const int xx = isqrt(r * r - (yy - 1) * (yy - 1));
    return r - xx;
}

void Canvas::fill_rrect(int x, int y, int w, int h, int r, Pen pen)
{
    if (w <= 0 || h <= 0) {
        return;
    }
    if (r > w / 2) r = w / 2;
    if (r > h / 2) r = h / 2;
    for (int row = 0; row < h; row++) {
        const int dy = row < r ? row : (row >= h - r ? h - 1 - row : r);
        const int inset = corner_inset(r, dy);
        hline(x + inset, x + w - 1 - inset, y + row, pen);
    }
}

void Canvas::rrect(int x, int y, int w, int h, int r, Pen pen)
{
    if (w <= 0 || h <= 0) {
        return;
    }
    if (r > w / 2) r = w / 2;
    if (r > h / 2) r = h / 2;
    if (r <= 0) {
        rect(x, y, w, h, pen);
        return;
    }
    int prev = corner_inset(r, 0);
    for (int row = 0; row < h; row++) {
        const int dy = row < r ? row : (row >= h - r ? h - 1 - row : r);
        const int inset = corner_inset(r, dy);
        if (row == 0 || row == h - 1) {
            hline(x + inset, x + w - 1 - inset, y + row, pen);
        } else {
            pixel(x + inset, y + row, pen);
            pixel(x + w - 1 - inset, y + row, pen);
            // Fill the steps between rows so the arc is connected.
            const int lo = inset < prev ? inset : prev;
            const int hi = inset < prev ? prev : inset;
            for (int k = lo + 1; k < hi; k++) {
                pixel(x + k, y + row, pen);
                pixel(x + w - 1 - k, y + row, pen);
            }
        }
        prev = inset;
    }
}

namespace {
// Row masks for `level` quarters lit (MSB-first bytes). Even rows, odd rows.
uint8_t dither_mask(int level, int y)
{
    const bool even = (y & 1) == 0;
    switch (level) {
    case 0: return 0x00;
    case 1: return even ? 0xAA : 0x00;
    case 2: return even ? 0xAA : 0x55;
    case 3: return even ? 0xFF : 0xAA;
    default: return 0xFF;
    }
}
}  // namespace

namespace {
// Bits of byte `b` (pixels b*8 .. b*8+7) that lie inside [x0, x1).
uint8_t byte_select(int b, int x0, int x1)
{
    const int bx0 = b * 8;
    uint8_t sel = 0xFF;
    if (bx0 < x0) {
        sel = static_cast<uint8_t>(sel & (0xFF >> (x0 - bx0)));
    }
    if (bx0 + 8 > x1) {
        sel = static_cast<uint8_t>(sel & (0xFF << (bx0 + 8 - x1)));
    }
    return sel;
}
}  // namespace

void Canvas::dither(int x, int y, int w, int h, int level)
{
    const int x0 = x > clip_.x ? x : clip_.x;
    const int x1 = (x + w < clip_.x + clip_.w) ? x + w : clip_.x + clip_.w;
    const int y0 = y > clip_.y ? y : clip_.y;
    const int y1 = (y + h < clip_.y + clip_.h) ? y + h : clip_.y + clip_.h;
    if (x0 >= x1 || y0 >= y1) {
        return;
    }
    for (int yy = y0; yy < y1; yy++) {
        const uint8_t m = dither_mask(level, yy);
        uint8_t *row = f_.bits[yy];
        for (int b = x0 >> 3; b <= (x1 - 1) >> 3; b++) {
            const uint8_t sel = byte_select(b, x0, x1);
            row[b] = static_cast<uint8_t>(row[b] & (~sel | m));
        }
    }
}

void Canvas::dither_fill(int x, int y, int w, int h, int level)
{
    const int x0 = x > clip_.x ? x : clip_.x;
    const int x1 = (x + w < clip_.x + clip_.w) ? x + w : clip_.x + clip_.w;
    const int y0 = y > clip_.y ? y : clip_.y;
    const int y1 = (y + h < clip_.y + clip_.h) ? y + h : clip_.y + clip_.h;
    if (x0 >= x1 || y0 >= y1) {
        return;
    }
    for (int yy = y0; yy < y1; yy++) {
        const uint8_t m = dither_mask(level, yy);
        uint8_t *row = f_.bits[yy];
        for (int b = x0 >> 3; b <= (x1 - 1) >> 3; b++) {
            const uint8_t sel = byte_select(b, x0, x1);
            row[b] = static_cast<uint8_t>((row[b] & ~sel) | (m & sel));
        }
    }
}

void Canvas::glyph(int x, int y, const Font &font, uint32_t code, Pen pen, int scale)
{
    const uint8_t *rows = font.glyph(code);
    if (!rows) {
        rows = font.glyph('?');
        if (!rows) {
            return;
        }
    }
    for (int r = 0; r < font.height; r++) {
        const uint8_t bits = rows[r];
        if (!bits) {
            continue;
        }
        for (int c = 0; c < font.width; c++) {
            if ((bits >> (7 - c)) & 1) {
                if (scale == 1) {
                    pixel(x + c, y + r, pen);
                } else {
                    fill_rect(x + c * scale, y + r * scale, scale, scale, pen);
                }
            }
        }
    }
}

int Canvas::text(int x, int y, const Font &font, std::string_view utf8, Pen pen, int max_w)
{
    int dx = 0;
    std::size_t i = 0;
    while (i < utf8.size()) {
        const uint32_t code = utf8_next(utf8, i);
        if (max_w >= 0 && dx + font.width > max_w) {
            break;
        }
        glyph(x + dx, y, font, code, pen);
        dx += font.width;
    }
    return dx;
}

int Canvas::text_scaled(int x, int y, const Font &font, std::string_view utf8, int scale, Pen pen)
{
    int dx = 0;
    std::size_t i = 0;
    while (i < utf8.size()) {
        const uint32_t code = utf8_next(utf8, i);
        glyph(x + dx, y, font, code, pen, scale);
        dx += font.width * scale;
    }
    return dx;
}

int Canvas::text_width(const Font &font, std::string_view utf8)
{
    int n = 0;
    std::size_t i = 0;
    while (i < utf8.size()) {
        utf8_next(utf8, i);
        n++;
    }
    return n * font.width;
}

std::size_t Canvas::fit_bytes(const Font &font, std::string_view utf8, int max_w)
{
    std::size_t i = 0;
    int dx = 0;
    while (i < utf8.size()) {
        std::size_t next = i;
        utf8_next(utf8, next);
        if (dx + font.width > max_w) {
            break;
        }
        dx += font.width;
        i = next;
    }
    return i;
}

}  // namespace ui_mono
