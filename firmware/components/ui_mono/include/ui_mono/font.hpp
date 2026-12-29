#pragma once
// Monospace 1-bpp fonts: one byte per row per glyph, most significant bit
// first, cells of width x height. Printable ASCII is contiguous; a few
// symbols (bullet, arrows, ellipsis) are looked up by code point.
#include <cstdint>

namespace ui_mono {

struct Font {
    uint8_t width;
    uint8_t height;
    const uint8_t *ascii;          // 95 glyphs, codes 32..126, height bytes each
    const uint16_t *extra_codes;   // may be nullptr
    const uint8_t *extra_bitmap;   // extra_count glyphs, height bytes each
    uint8_t extra_count;

    // Returns the glyph rows for a code point, or nullptr when the font
    // does not have it.
    const uint8_t *glyph(uint32_t code) const
    {
        if (code >= 32 && code <= 126) {
            return ascii + (code - 32) * height;
        }
        for (uint8_t i = 0; i < extra_count; i++) {
            if (extra_codes[i] == code) {
                return extra_bitmap + i * height;
            }
        }
        return nullptr;
    }
};

namespace fonts {
extern const Font kSpleen5x8;
extern const Font kSpleen6x12;
extern const Font kSpleen8x16;
}  // namespace fonts

}  // namespace ui_mono
