#pragma once
// Bring-up test patterns drawn straight into the logical frame.
#include <cstdint>
#include "display/frame.hpp"

namespace patterns {

enum Id : int {
    Corners = 0,   // nested frames every 4 px, labelled: read the safe insets off the glass
    Checker = 1,   // checkerboard with a border
    Motion = 2,    // moving bars at 50 fps, exercises band diffing
    TouchDots = 3, // dots where the screen was touched
    Count = 4,
};

// Draws a tiny 3x5 decimal number at (x, y). Returns the width drawn.
int draw_number(display::Frame1bpp &f, int x, int y, int value);

void draw_boot(display::Frame1bpp &f, int step);
void draw_corners(display::Frame1bpp &f);
void draw_checker(display::Frame1bpp &f);
void draw_motion(display::Frame1bpp &f, uint32_t tick);
void draw_touch_base(display::Frame1bpp &f);
void draw_dot(display::Frame1bpp &f, int x, int y);

}  // namespace patterns
