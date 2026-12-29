#pragma once
// Board bring-up in the order that is known to work on this unit: I2C, the
// IO expander, the PMU, the touch controller reset, the AMOLED panel, the
// touch controller, the buttons. Audio is brought up separately.
#include <cstdint>
#include "core/result.hpp"
#include "driver/i2c_master.h"
#include "esp_lcd_panel_io.h"
#include "esp_lcd_panel_ops.h"
#include "esp_lcd_touch.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

namespace board {

class Board {
public:
    core::Result<void> init();

    i2c_master_bus_handle_t i2c() const { return i2c_; }
    esp_lcd_panel_handle_t panel() const { return panel_; }
    esp_lcd_panel_io_handle_t panel_io() const { return panel_io_; }
    esp_lcd_touch_handle_t touch() const { return touch_; }
    // True only while the controller answered at boot and our read handle
    // exists, so nothing advertises touch that cannot be read.
    bool touch_ok() const { return touch_ != nullptr && touch_dev_ != nullptr; }
    uint32_t boot_ms() const { return boot_ms_; }

    esp_err_t exp_read(uint8_t reg, uint8_t &value);
    esp_err_t exp_write(uint8_t reg, uint8_t value);
    esp_err_t pmu_read(uint8_t reg, uint8_t &value);
    esp_err_t pmu_write(uint8_t reg, uint8_t value);

    bool boot_pressed() const;   // GPIO0 low
    bool pwr_pressed();          // expander EXIO4 high

    // One touch read through our own I2C device (long SCL timeout, so a
    // controller that stretches the clock is not left mid-transaction).
    // Error means the sample was lost (the caller keeps its state);
    // x/y are panel pixels. Any task: a mutex serialises the read (and its
    // reset path) with set_touch_speed, which swaps the device handle.
    enum class TouchRead { Error, None, Pressed };
    TouchRead read_touch(uint16_t &x, uint16_t &y);
    uint32_t touch_errors() const { return touch_errors_; }
    uint32_t touch_resets() const { return touch_resets_; }
    // Bring-up knob (console): recreate the touch device at another SCL speed
    // (1 Hz..1 MHz). The new device is added first and the old one removed
    // last, so a rejected value leaves the working handle in service.
    esp_err_t set_touch_speed(uint32_t hz);
    uint32_t touch_speed() const { return touch_speed_hz_; }

    core::Result<void> set_brightness(uint8_t percent);

    // Diagnostics (INFO logs): used at boot and by the console.
    void log_i2c_scan();
    void log_expander();
    void log_pmu();

private:
    core::Result<void> init_i2c();
    core::Result<void> init_expander();
    core::Result<void> init_pmu();
    core::Result<void> reset_touch();
    core::Result<void> init_panel();
    core::Result<void> init_touch();
    core::Result<void> init_gpio();
    bool touch_answers();

    i2c_master_bus_handle_t i2c_ = nullptr;
    i2c_master_dev_handle_t exp_ = nullptr;
    i2c_master_dev_handle_t pmu_ = nullptr;
    esp_lcd_panel_io_handle_t panel_io_ = nullptr;
    esp_lcd_panel_handle_t panel_ = nullptr;
    esp_lcd_touch_handle_t touch_ = nullptr;
    i2c_master_dev_handle_t touch_dev_ = nullptr;
    SemaphoreHandle_t touch_mux_ = nullptr;   // read_touch and set_touch_speed
    uint32_t boot_ms_ = 0;
    uint32_t touch_errors_ = 0;
    uint32_t touch_resets_ = 0;
    uint32_t touch_fail_streak_ = 0;
    uint32_t touch_speed_hz_ = 0;
    bool touch_was_pressed_ = false;
};

}  // namespace board
