#pragma once
// Helpers shared by the host tests: frame dumps as PBM, golden comparison,
// the rounded safe-area check that mirrors the display mask.
#include <cstdio>
#include <cstdlib>
#include <string>
#include <vector>
#include "display/frame.hpp"
#include "screen_model/layout.hpp"
#include "ui_mono/canvas.hpp"

inline std::vector<uint8_t> frame_bytes(const display::Frame1bpp &f)
{
    std::vector<uint8_t> out;
    out.reserve(display::kLogicalH * display::kRowBytes);
    for (int y = 0; y < display::kLogicalH; y++) {
        for (int b = 0; b < display::kRowBytes; b++) {
            out.push_back(f.bits[y][b]);
        }
    }
    return out;
}

inline bool write_pbm(const std::string &path, const display::Frame1bpp &f)
{
    FILE *fp = std::fopen(path.c_str(), "wb");
    if (!fp) {
        return false;
    }
    std::fprintf(fp, "P4\n%d %d\n", display::kLogicalW, display::kLogicalH);
    const auto bytes = frame_bytes(f);
    std::fwrite(bytes.data(), 1, bytes.size(), fp);
    std::fclose(fp);
    return true;
}

inline bool read_pbm(const std::string &path, std::vector<uint8_t> &out)
{
    FILE *fp = std::fopen(path.c_str(), "rb");
    if (!fp) {
        return false;
    }
    char magic[3] = {0};
    int w = 0, h = 0;
    if (std::fscanf(fp, "%2s %d %d", magic, &w, &h) != 3 || std::string(magic) != "P4" || w != display::kLogicalW ||
        h != display::kLogicalH) {
        std::fclose(fp);
        return false;
    }
    std::fgetc(fp);  // the single whitespace after the header
    out.resize(static_cast<std::size_t>(display::kLogicalH) * display::kRowBytes);
    const std::size_t n = std::fread(out.data(), 1, out.size(), fp);
    std::fclose(fp);
    return n == out.size();
}

// Compares with the golden file; writes it when missing or when
// POCKET_UPDATE_GOLDENS is set. Returns the number of differing pixels.
inline int check_golden(const std::string &name, const display::Frame1bpp &f)
{
    const std::string path = std::string(GOLDEN_DIR) + "/" + name + ".pbm";
    std::vector<uint8_t> expected;
    const bool update = std::getenv("POCKET_UPDATE_GOLDENS") != nullptr;
    if (update || !read_pbm(path, expected)) {
        write_pbm(path, f);
        std::printf("golden written: %s\n", path.c_str());
        return 0;
    }
    const auto actual = frame_bytes(f);
    int diff = 0;
    for (std::size_t i = 0; i < actual.size(); i++) {
        uint8_t x = actual[i] ^ expected[i];
        while (x) {
            diff += x & 1;
            x >>= 1;
        }
    }
    if (diff) {
        write_pbm(path + ".actual.pbm", f);
    }
    return diff;
}

// True when (x, y) lies inside the rounded safe rectangle, using the same
// integer arithmetic as the display mask.
inline bool inside_safe(const screen_model::Layout &L, int x, int y)
{
    const int left = L.x, top = L.y, right = L.x + L.w, bottom = L.y + L.h;
    if (x < left || x >= right || y < top || y >= bottom) {
        return false;
    }
    const int r = L.corner_r;
    int cx = -1, cy = -1;
    if (x < left + r && y < top + r) { cx = left + r; cy = top + r; }
    else if (x >= right - r && y < top + r) { cx = right - r - 1; cy = top + r; }
    else if (x < left + r && y >= bottom - r) { cx = left + r; cy = bottom - r - 1; }
    else if (x >= right - r && y >= bottom - r) { cx = right - r - 1; cy = bottom - r - 1; }
    if (cx < 0) {
        return true;
    }
    const int dx = x - cx, dy = y - cy;
    return dx * dx + dy * dy <= r * r;
}

inline int lit_outside_safe(const screen_model::Layout &L, const display::Frame1bpp &f)
{
    int n = 0;
    for (int y = 0; y < display::kLogicalH; y++) {
        for (int x = 0; x < display::kLogicalW; x++) {
            if (f.get(x, y) && !inside_safe(L, x, y)) {
                n++;
            }
        }
    }
    return n;
}
