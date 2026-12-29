#include <initializer_list>
#include "doctest.h"
#include "ui_mono/glide.hpp"

using ui_mono::Glide;

TEST_CASE("glide converges exactly without overshoot")
{
    for (int target : {1, 7, 24, 100, -50, 1000}) {
        Glide g;
        g.snap(0);
        g.target(target);
        int ticks = 0;
        int32_t prev = 0;
        while (!g.done() && ticks < 200) {
            g.step(7);
            ticks++;
            // Monotonic towards the target.
            if (target > 0) {
                CHECK(g.cur >= prev);
                CHECK(g.cur <= target);
            } else {
                CHECK(g.cur <= prev);
                CHECK(g.cur >= target);
            }
            prev = g.cur;
        }
        CHECK(g.done());
        CHECK(g.cur == target);
        CHECK(ticks < 60);
        // Once done it stays done.
        CHECK(g.step(7));
        CHECK(g.cur == target);
    }
}

TEST_CASE("glide moves quickly at first and slows down")
{
    Glide g;
    g.snap(0);
    g.target(140);
    g.step(7);
    const int32_t first = g.cur;
    for (int i = 0; i < 5; i++) {
        g.step(7);
    }
    const int32_t later = g.cur;
    g.step(7);
    CHECK(first >= 10);
    CHECK(g.cur - later < first);
}
