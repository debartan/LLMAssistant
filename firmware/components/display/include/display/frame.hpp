#pragma once
// The logical 1-bit frame every renderer draws into. 184x224 pixels, row
// major, most significant bit first. IDF-free so it builds on the host.
#include <cstdint>
#include <cstring>

namespace display {

constexpr int kLogicalW = 184;
constexpr int kLogicalH = 224;
constexpr int kRowBytes = (kLogicalW + 7) / 8;  // 23
constexpr int kScale = 2;                       // logical pixel -> panel pixels

struct Frame1bpp {
    uint8_t bits[kLogicalH][kRowBytes];

    void clear(bool white = false) { std::memset(bits, white ? 0xff : 0x00, sizeof(bits)); }

    bool get(int x, int y) const
    {
        if (x < 0 || y < 0 || x >= kLogicalW || y >= kLogicalH) {
            return false;
        }
        return (bits[y][x >> 3] >> (7 - (x & 7))) & 1u;
    }

    void set(int x, int y, bool on = true)
    {
        if (x < 0 || y < 0 || x >= kLogicalW || y >= kLogicalH) {
            return;
        }
        uint8_t &b = bits[y][x >> 3];
        const uint8_t mask = static_cast<uint8_t>(0x80u >> (x & 7));
        b = on ? static_cast<uint8_t>(b | mask) : static_cast<uint8_t>(b & ~mask);
    }

    void hline(int x0, int x1, int y, bool on = true);
    void vline(int x, int y0, int y1, bool on = true);
    void rect(int x, int y, int w, int h, bool on = true);          // outline
    void fill_rect(int x, int y, int w, int h, bool on = true);     // solid
    bool row_equals(const Frame1bpp &other, int y) const
    {
        return std::memcmp(bits[y], other.bits[y], kRowBytes) == 0;
    }
};

}  // namespace display
