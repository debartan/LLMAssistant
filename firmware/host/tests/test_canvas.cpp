#include "doctest.h"
#include "ui_mono/canvas.hpp"
#include "ui_mono/mono_renderer.hpp"

using namespace ui_mono;

TEST_CASE("rounded rectangle fill is symmetric and inside its box")
{
    display::Frame1bpp f;
    f.clear();
    Canvas c(f);
    c.fill_rrect(10, 10, 40, 20, 6);
    // Corners stay dark, edge middles are lit.
    CHECK_FALSE(f.get(10, 10));
    CHECK_FALSE(f.get(49, 10));
    CHECK_FALSE(f.get(10, 29));
    CHECK_FALSE(f.get(49, 29));
    CHECK(f.get(30, 10));
    CHECK(f.get(30, 29));
    CHECK(f.get(10, 20));
    CHECK(f.get(49, 20));
    // Nothing outside the box.
    CHECK_FALSE(f.get(9, 20));
    CHECK_FALSE(f.get(50, 20));
    CHECK_FALSE(f.get(30, 9));
    CHECK_FALSE(f.get(30, 30));
    // Left/right symmetry row by row.
    for (int y = 10; y < 30; y++) {
        for (int dx = 0; dx < 20; dx++) {
            CHECK(f.get(10 + dx, y) == f.get(49 - dx, y));
        }
    }
}

TEST_CASE("xor pen inverts and the clip is honoured")
{
    display::Frame1bpp f;
    f.clear();
    Canvas c(f);
    c.fill_rect(0, 0, 20, 20);
    c.set_clip(5, 5, 10, 10);
    c.fill_rect(0, 0, 40, 40, Pen::Xor);
    CHECK(f.get(0, 0));        // outside the clip: untouched
    CHECK_FALSE(f.get(7, 7));  // inside: inverted
    CHECK(f.get(16, 16));      // outside the clip again
    c.reset_clip();
    c.fill_rect(0, 0, 40, 40, Pen::Clear);
    CHECK_FALSE(f.get(0, 0));
}

TEST_CASE("text width and clipping by max width")
{
    display::Frame1bpp f;
    f.clear();
    Canvas c(f);
    CHECK(Canvas::text_width(fonts::kSpleen8x16, "Hello") == 40);
    CHECK(Canvas::text_width(fonts::kSpleen6x12, "caf\xC3\xA9") == 24);  // 4 code points
    const int drawn = c.text(0, 0, fonts::kSpleen8x16, "Hello world", Pen::Set, 40);
    CHECK(drawn == 40);
    // Nothing drawn beyond 40 px.
    bool lit = false;
    for (int y = 0; y < 16; y++) {
        for (int x = 40; x < 100; x++) {
            lit |= f.get(x, y);
        }
    }
    CHECK_FALSE(lit);
    // A glyph was actually drawn.
    bool any = false;
    for (int y = 0; y < 16; y++) {
        for (int x = 0; x < 8; x++) {
            any |= f.get(x, y);
        }
    }
    CHECK(any);
}

TEST_CASE("dither keeps the expected fraction")
{
    display::Frame1bpp f;
    f.clear();
    Canvas c(f);
    c.fill_rect(0, 0, 64, 64);
    c.dither(0, 0, 64, 64, 2);
    int lit = 0;
    for (int y = 0; y < 64; y++) {
        for (int x = 0; x < 64; x++) {
            lit += f.get(x, y);
        }
    }
    CHECK(lit == 64 * 64 / 2);
    c.fill_rect(0, 0, 64, 64);
    c.dither(0, 0, 64, 64, 1);
    lit = 0;
    for (int y = 0; y < 64; y++) {
        for (int x = 0; x < 64; x++) {
            lit += f.get(x, y);
        }
    }
    CHECK(lit == 64 * 64 / 4);
}

TEST_CASE("wrap_text breaks at spaces and newlines")
{
    std::vector<Line> lines;
    wrap_text(fonts::kSpleen6x12, "hello wide world", 60, lines);  // 10 chars per line
    REQUIRE(lines.size() == 2);
    CHECK(std::string_view("hello wide world").substr(lines[0].offset, lines[0].length) == "hello wide");
    CHECK(std::string_view("hello wide world").substr(lines[1].offset, lines[1].length) == "world");

    wrap_text(fonts::kSpleen6x12, "a\nb\n\nc", 60, lines);
    REQUIRE(lines.size() == 4);
    CHECK(lines[2].length == 0);

    wrap_text(fonts::kSpleen6x12, "abcdefghijklmnop", 60, lines);  // hard break
    REQUIRE(lines.size() == 2);
    CHECK(lines[0].length == 10);
    CHECK(lines[1].length == 6);

    wrap_text(fonts::kSpleen6x12, "", 60, lines);
    REQUIRE(lines.size() == 1);
}
