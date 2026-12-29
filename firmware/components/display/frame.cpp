#include "display/frame.hpp"

namespace display {

void Frame1bpp::hline(int x0, int x1, int y, bool on)
{
    if (x0 > x1) {
        const int t = x0;
        x0 = x1;
        x1 = t;
    }
    for (int x = x0; x <= x1; x++) {
        set(x, y, on);
    }
}

void Frame1bpp::vline(int x, int y0, int y1, bool on)
{
    if (y0 > y1) {
        const int t = y0;
        y0 = y1;
        y1 = t;
    }
    for (int y = y0; y <= y1; y++) {
        set(x, y, on);
    }
}

void Frame1bpp::rect(int x, int y, int w, int h, bool on)
{
    if (w <= 0 || h <= 0) {
        return;
    }
    hline(x, x + w - 1, y, on);
    hline(x, x + w - 1, y + h - 1, on);
    vline(x, y, y + h - 1, on);
    vline(x + w - 1, y, y + h - 1, on);
}

void Frame1bpp::fill_rect(int x, int y, int w, int h, bool on)
{
    for (int yy = y; yy < y + h; yy++) {
        hline(x, x + w - 1, yy, on);
    }
}

}  // namespace display
