#pragma once
// What the ui task needs from a look. Swap the whole MonoUI style for
// another by implementing this interface; the screen model, navigator and
// display stay the same.
#include <cstdint>
#include <optional>
#include "display/frame.hpp"
#include "screen_model/commands.hpp"
#include "screen_model/layout.hpp"
#include "screen_model/types.hpp"

namespace ui_mono {

struct Hit {
    int16_t item = -1;   // list row index
};

class UiRenderer {
public:
    virtual ~UiRenderer() = default;

    // The model changed because of `why` (a Show starts a page transition,
    // a ListSel retargets the indicator, ...). Call before render.
    virtual void model_changed(const screen_model::Screen &s, const screen_model::UiCommand &why) = 0;
    // The navigator changed local state (cursor, scroll, popup focus).
    virtual void local_changed(const screen_model::Screen &s) = 0;
    // Advance animations and timers to `now_ms`. Returns true when a new
    // frame should be rendered.
    virtual bool tick(const screen_model::Screen &s, uint32_t now_ms) = 0;
    // Draw the whole screen. The display diffs bands, so no dirty tracking.
    virtual void render(const screen_model::Screen &s, display::Frame1bpp &out) = 0;
    virtual std::optional<Hit> hit_test(const screen_model::Screen &s, int16_t x, int16_t y) const = 0;
    // True when nothing animates and nothing is timed: the ui task may sleep.
    virtual bool idle(const screen_model::Screen &s) const = 0;
};

}  // namespace ui_mono
