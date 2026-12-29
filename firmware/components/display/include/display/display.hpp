#pragma once
// Pushes the logical 1-bit frame to the AMOLED: 2x expansion into RGB565
// bands of 16 panel rows, two DMA buffers in flight, bands only rewritten
// when their rows changed, and a mask that blacks out everything outside
// the rounded safe area so nothing lands under the glass curve.
#include <cstdint>
#include "board/board.hpp"
#include "core/result.hpp"
#include "display/frame.hpp"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

namespace display {

constexpr int kBandRows = 8;                         // logical rows per band
constexpr int kBands = kLogicalH / kBandRows;        // 28
constexpr int kPanelW = kLogicalW * kScale;          // 368
constexpr int kPanelH = kLogicalH * kScale;          // 448
constexpr int kBandPanelRows = kBandRows * kScale;   // 16
constexpr int kBandBytes = kBandPanelRows * kPanelW * 2;

struct SafeArea {
    uint8_t left = 8;      // logical pixels
    uint8_t top = 10;
    uint8_t right = 8;
    uint8_t bottom = 10;
    uint8_t corner_r = 22;
};

class Display {
public:
    struct Stats {
        uint32_t frames = 0;
        uint32_t bands = 0;
        uint32_t last_present_us = 0;
        uint32_t first_frame_ms = 0;
        uint32_t errors = 0;    // draw_bitmap returned an error; buffer given back, next frame sent whole
        uint32_t timeouts = 0;  // no band buffer came back in time; count resynced, next frame sent whole
    };

    core::Result<void> init(board::Board &board, const SafeArea &safe);

    // Everything below that talks to the panel or the mask tables is for the
    // ui task only: the esp_lcd SPI device is not safe for two tasks (the
    // loser blocks for good in the bus lock, or a failed band leaks a DMA
    // buffer). Other tasks post through ui::run_on_ui / ui::sleep_display.

    // Rewrites the bands whose rows differ from the last frame.
    void present(const Frame1bpp &frame);
    void force_full() { force_full_ = true; }

    void set_mask_enabled(bool on);
    bool mask_enabled() const { return mask_enabled_; }
    void set_safe_area(const SafeArea &safe);
    const SafeArea &safe_area() const { return safe_; }

    core::Result<void> set_brightness(uint8_t percent);
    core::Result<void> set_power(bool on);     // DISPON / DISPOFF: pixels off, instant return
    core::Result<void> set_sleep(bool sleep);  // SLPIN / SLPOUT: panel logic down too (slow to wake)
    bool powered() const { return powered_; }

    const Stats &stats() const { return stats_; }

private:
    static bool on_color_done(esp_lcd_panel_io_handle_t io, esp_lcd_panel_io_event_data_t *data, void *ctx);
    void build_mask();
    void expand_band(const Frame1bpp &frame, int band, uint16_t *out);

    board::Board *board_ = nullptr;
    SafeArea safe_;
    bool mask_enabled_ = true;
    bool force_full_ = true;
    bool powered_ = true;
    Frame1bpp *prev_ = nullptr;
    uint16_t *bands_[2] = {nullptr, nullptr};
    int next_band_buf_ = 0;
    SemaphoreHandle_t free_bufs_ = nullptr;
    uint16_t mask_x0_[kPanelH];
    uint16_t mask_x1_[kPanelH];
    uint16_t lut_[16][8];
    Stats stats_;
};

}  // namespace display
