#include "display/display.hpp"

#include <algorithm>
#include <cmath>
#include <cstring>
#include "core/log.hpp"
#include "core/psram.hpp"
#include "esp_lcd_panel_io.h"
#include "esp_timer.h"

namespace display {

namespace {
const char *TAG = "display";
constexpr TickType_t kBandWaitTicks = pdMS_TO_TICKS(100);  // one band is ~0.6 ms of QSPI at 40 MHz

int isqrt(int v)
{
    int r = 0;
    while ((r + 1) * (r + 1) <= v) {
        r++;
    }
    return r;
}
}  // namespace

bool Display::on_color_done(esp_lcd_panel_io_handle_t, esp_lcd_panel_io_event_data_t *, void *ctx)
{
    auto *self = static_cast<Display *>(ctx);
    BaseType_t woken = pdFALSE;
    xSemaphoreGiveFromISR(self->free_bufs_, &woken);
    return woken == pdTRUE;
}

core::Result<void> Display::init(board::Board &board, const SafeArea &safe)
{
    board_ = &board;
    safe_ = safe;
    if (!board.panel() || !board.panel_io()) {
        return ESP_ERR_INVALID_STATE;
    }
    prev_ = static_cast<Frame1bpp *>(core::psram_malloc(sizeof(Frame1bpp)));
    bands_[0] = static_cast<uint16_t *>(core::dma_malloc(kBandBytes));
    bands_[1] = static_cast<uint16_t *>(core::dma_malloc(kBandBytes));
    if (!prev_ || !bands_[0] || !bands_[1]) {
        return ESP_ERR_NO_MEM;
    }
    prev_->clear();
    free_bufs_ = xSemaphoreCreateCounting(2, 2);
    if (!free_bufs_) {
        return ESP_ERR_NO_MEM;
    }

    // Nibble lookup: 4 logical pixels -> 8 panel pixels (white = 0xffff).
    for (int n = 0; n < 16; n++) {
        for (int i = 0; i < 4; i++) {
            const bool on = (n >> (3 - i)) & 1;
            lut_[n][2 * i] = on ? 0xffff : 0x0000;
            lut_[n][2 * i + 1] = on ? 0xffff : 0x0000;
        }
    }
    build_mask();

    esp_lcd_panel_io_callbacks_t cbs = {};
    cbs.on_color_trans_done = &Display::on_color_done;
    CORE_CHECK(esp_lcd_panel_io_register_event_callbacks(board.panel_io(), &cbs, this));
    force_full_ = true;
    LOG_I(TAG, "ready: %dx%d logical, %d bands of %d bytes", kLogicalW, kLogicalH, kBands, kBandBytes);
    return core::Result<void>::success();
}

void Display::build_mask()
{
    const int left = safe_.left * kScale;
    const int top = safe_.top * kScale;
    const int right = kPanelW - safe_.right * kScale;
    const int bottom = kPanelH - safe_.bottom * kScale;
    const int r = safe_.corner_r * kScale;
    for (int y = 0; y < kPanelH; y++) {
        int x0 = 0, x1 = 0;  // fully masked by default
        if (y >= top && y < bottom) {
            int dx = 0;
            if (y < top + r) {
                const int dy = (top + r) - y;
                dx = r - isqrt(r * r - dy * dy);
            } else if (y >= bottom - r) {
                const int dy = y - (bottom - r - 1);
                dx = r - isqrt(r * r - dy * dy);
            }
            x0 = left + dx;
            x1 = right - dx;
        }
        // Bounded to the panel whatever SafeArea was supplied: expand_band
        // memsets x0 and (kPanelW - x1) pixels of a one-row DMA buffer.
        x0 = std::clamp(x0, 0, kPanelW);
        x1 = std::clamp(x1, x0, kPanelW);
        mask_x0_[y] = static_cast<uint16_t>(x0);
        mask_x1_[y] = static_cast<uint16_t>(x1);
    }
}

void Display::set_mask_enabled(bool on)
{
    if (mask_enabled_ != on) {
        mask_enabled_ = on;
        force_full_ = true;
    }
}

void Display::set_safe_area(const SafeArea &safe)
{
    safe_ = safe;
    build_mask();
    force_full_ = true;
}

void Display::expand_band(const Frame1bpp &frame, int band, uint16_t *out)
{
    for (int r = 0; r < kBandRows; r++) {
        const int ly = band * kBandRows + r;
        const uint8_t *row = frame.bits[ly];
        uint16_t *line = out + static_cast<size_t>(r) * kScale * kPanelW;
        uint16_t *dst = line;
        for (int b = 0; b < kRowBytes; b++) {
            const uint8_t v = row[b];
            std::memcpy(dst, lut_[v >> 4], sizeof(lut_[0]));
            std::memcpy(dst + 8, lut_[v & 0x0f], sizeof(lut_[0]));
            dst += 16;
        }
        if (mask_enabled_) {
            const int py = ly * kScale;
            const int x0 = mask_x0_[py];
            const int x1 = mask_x1_[py];
            if (x0 > 0) {
                std::memset(line, 0, static_cast<size_t>(x0) * 2);
            }
            if (x1 < kPanelW) {
                std::memset(line + x1, 0, static_cast<size_t>(kPanelW - x1) * 2);
            }
        }
        std::memcpy(line + kPanelW, line, static_cast<size_t>(kPanelW) * 2);  // second panel row
    }
}

void Display::present(const Frame1bpp &frame)
{
    const int64_t t0 = esp_timer_get_time();
    int written = 0;
    bool failed = false;
    for (int band = 0; band < kBands; band++) {
        bool dirty = force_full_;
        if (!dirty) {
            for (int r = 0; r < kBandRows; r++) {
                if (!frame.row_equals(*prev_, band * kBandRows + r)) {
                    dirty = true;
                    break;
                }
            }
        }
        if (!dirty) {
            continue;
        }
        if (xSemaphoreTake(free_bufs_, kBandWaitTicks) != pdTRUE) {
            // Nothing legitimately holds both buffers this long: a completion
            // was lost. Resync the count (a give at the maximum is a no-op)
            // and drop the rest of the frame instead of freezing the ui task.
            xSemaphoreGive(free_bufs_);
            stats_.timeouts++;
            if (stats_.timeouts == 1 || (stats_.timeouts % 64) == 0) {
                LOG_W(TAG, "band %d: no free buffer in %lu ms (%lu timeouts)", band,
                      static_cast<unsigned long>(pdTICKS_TO_MS(kBandWaitTicks)),
                      static_cast<unsigned long>(stats_.timeouts));
            }
            failed = true;
            break;
        }
        uint16_t *buf = bands_[next_band_buf_];
        expand_band(frame, band, buf);
        const int py = band * kBandPanelRows;
        const esp_err_t err = esp_lcd_panel_draw_bitmap(board_->panel(), 0, py, kPanelW, py + kBandPanelRows, buf);
        if (err != ESP_OK) {
            // Every error path in the panel and SPI IO drivers returns before
            // the RAMWR chunk is queued, so on_color_done will not fire for
            // this buffer: give it back and keep it as the next one to use.
            xSemaphoreGive(free_bufs_);
            stats_.errors++;
            if (stats_.errors == 1 || (stats_.errors % 64) == 0) {
                LOG_W(TAG, "band %d draw failed: %s (%lu errors)", band, esp_err_to_name(err),
                      static_cast<unsigned long>(stats_.errors));
            }
            failed = true;
            break;
        }
        next_band_buf_ ^= 1;  // only once the transfer is really queued
        written++;
    }
    if (written && !failed) {
        std::memcpy(prev_->bits, frame.bits, sizeof(frame.bits));
    }
    force_full_ = failed;  // a dropped band means the next frame goes out whole
    stats_.frames++;
    stats_.bands += static_cast<uint32_t>(written);
    stats_.last_present_us = static_cast<uint32_t>(esp_timer_get_time() - t0);
    if (stats_.first_frame_ms == 0) {
        stats_.first_frame_ms = static_cast<uint32_t>(esp_timer_get_time() / 1000);
        LOG_I(TAG, "first frame at %lu ms (%d bands, %lu us)", static_cast<unsigned long>(stats_.first_frame_ms),
              written, static_cast<unsigned long>(stats_.last_present_us));
    }
}

core::Result<void> Display::set_brightness(uint8_t percent)
{
    return board_->set_brightness(percent);
}

core::Result<void> Display::set_power(bool on)
{
    CORE_CHECK(esp_lcd_panel_disp_on_off(board_->panel(), on));
    powered_ = on;
    return core::Result<void>::success();
}

core::Result<void> Display::set_sleep(bool sleep)
{
    CORE_CHECK(esp_lcd_panel_disp_sleep(board_->panel(), sleep));
    return core::Result<void>::success();
}

}  // namespace display
