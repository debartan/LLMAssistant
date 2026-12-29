#include "patterns.hpp"

namespace patterns {

using display::Frame1bpp;
using display::kLogicalH;
using display::kLogicalW;

namespace {

// 3x5 digits, one row per byte, 3 low bits used.
const uint8_t kDigits[10][5] = {
    {0b111, 0b101, 0b101, 0b101, 0b111},  // 0
    {0b010, 0b110, 0b010, 0b010, 0b111},  // 1
    {0b111, 0b001, 0b111, 0b100, 0b111},  // 2
    {0b111, 0b001, 0b111, 0b001, 0b111},  // 3
    {0b101, 0b101, 0b111, 0b001, 0b001},  // 4
    {0b111, 0b100, 0b111, 0b001, 0b111},  // 5
    {0b111, 0b100, 0b111, 0b101, 0b111},  // 6
    {0b111, 0b001, 0b001, 0b001, 0b001},  // 7
    {0b111, 0b101, 0b111, 0b101, 0b111},  // 8
    {0b111, 0b101, 0b111, 0b001, 0b111},  // 9
};

void draw_digit(Frame1bpp &f, int x, int y, int d)
{
    for (int r = 0; r < 5; r++) {
        for (int c = 0; c < 3; c++) {
            if ((kDigits[d][r] >> (2 - c)) & 1) {
                f.set(x + c, y + r, true);
            }
        }
    }
}

}  // namespace

int draw_number(Frame1bpp &f, int x, int y, int value)
{
    if (value < 0) {
        value = 0;
    }
    int digits[4];
    int n = 0;
    do {
        digits[n++] = value % 10;
        value /= 10;
    } while (value > 0 && n < 4);
    int w = 0;
    for (int i = n - 1; i >= 0; i--) {
        draw_digit(f, x + w, y, digits[i]);
        w += 4;
    }
    return w - 1;
}

void draw_boot(Frame1bpp &f, int step)
{
    f.clear();
    f.rect(20, 100, kLogicalW - 40, 24, true);
    const int inner = (kLogicalW - 44) * (step > 4 ? 4 : step) / 4;
    f.fill_rect(22, 102, inner, 20, true);
}

void draw_corners(Frame1bpp &f)
{
    f.clear();
    for (int inset = 0; inset <= 28; inset += 4) {
        f.rect(inset, inset, kLogicalW - 2 * inset, kLogicalH - 2 * inset, true);
        // Label alternates between the top and the bottom edge so the 5 px
        // tall digits of neighbouring frames do not overlap.
        const bool top = ((inset / 4) % 2) == 0;
        const int x = kLogicalW / 2 - 6;
        const int y = top ? inset + 2 : kLogicalH - inset - 7;
        f.fill_rect(x - 1, y - 1, 13, 7, false);
        draw_number(f, x, y, inset);
        // The same inset number on the left edge, rotated by placing it
        // vertically centred, so the horizontal insets can be read too.
        const int ly = kLogicalH / 2 - 3 + (top ? -8 : 8);
        f.fill_rect(inset + 1, ly - 1, 13, 7, false);
        draw_number(f, inset + 2, ly, inset);
    }
    // Centre cross so the middle is identifiable.
    f.hline(kLogicalW / 2 - 6, kLogicalW / 2 + 6, kLogicalH / 2, true);
    f.vline(kLogicalW / 2, kLogicalH / 2 - 6, kLogicalH / 2 + 6, true);
}

void draw_checker(Frame1bpp &f)
{
    f.clear();
    for (int y = 0; y < kLogicalH; y++) {
        for (int x = 0; x < kLogicalW; x++) {
            if (((x / 8) + (y / 8)) & 1) {
                f.set(x, y, true);
            }
        }
    }
    f.rect(0, 0, kLogicalW, kLogicalH, true);
    f.rect(1, 1, kLogicalW - 2, kLogicalH - 2, false);
}

void draw_motion(Frame1bpp &f, uint32_t tick)
{
    f.clear();
    const int bx = static_cast<int>((tick * 2) % static_cast<uint32_t>(kLogicalW - 8));
    f.fill_rect(bx, 0, 8, kLogicalH, true);
    const int by = static_cast<int>((tick * 3) % static_cast<uint32_t>(kLogicalH - 4));
    f.fill_rect(0, by, kLogicalW, 4, true);
    f.rect(0, 0, kLogicalW, kLogicalH, true);
    draw_number(f, 4, 4, static_cast<int>(tick % 10000));
}

void draw_touch_base(Frame1bpp &f)
{
    f.clear();
    f.rect(0, 0, kLogicalW, kLogicalH, true);
    f.hline(0, kLogicalW - 1, kLogicalH / 2, true);
    f.vline(kLogicalW / 2, 0, kLogicalH - 1, true);
}

void draw_dot(Frame1bpp &f, int x, int y)
{
    f.fill_rect(x - 2, y - 2, 5, 5, true);
}

}  // namespace patterns
