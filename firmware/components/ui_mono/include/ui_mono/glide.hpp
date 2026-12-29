#pragma once
// The MonoUI integer ease-out: every tick the value moves a fixed fraction
// of the remaining distance, with the division remainder carried so it
// converges exactly and never oscillates. No floats.
#include <cstdint>

namespace ui_mono {

struct Glide {
    int32_t cur = 0;
    int32_t tgt = 0;
    int32_t err = 0;

    void snap(int32_t v)
    {
        cur = tgt = v;
        err = 0;
    }
    void target(int32_t t) { tgt = t; }
    bool done() const { return cur == tgt; }

    // One animation tick. `steps` = duration / tick (at least 1). Returns
    // true once the target is reached.
    bool step(int32_t steps)
    {
        if (steps < 1) {
            steps = 1;
        }
        if (cur == tgt) {
            err = 0;
            return true;
        }
        err += tgt - cur;
        cur += err / steps;
        err %= steps;
        return cur == tgt;
    }
};

}  // namespace ui_mono
