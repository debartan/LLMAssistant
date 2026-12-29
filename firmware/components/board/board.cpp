// Panel init command table, pin map and the panel/touch creation sequence are
// derived from Waveshare's board support package (esp32_s3_touch_amoled_1_8.c,
// SPDX-License-Identifier: Apache-2.0, Copyright 2024-2025 Espressif Systems
// and Waveshare). The package itself is not used because it depends on LVGL.
#include "board/board.hpp"

#include <cstdio>
#include <cstring>
#include "board/pins.hpp"
#include "core/log.hpp"
#include "driver/gpio.h"
#include "driver/spi_master.h"
#include "esp_lcd_co5300.h"
#include "esp_lcd_io_i2c.h"
#include "esp_lcd_io_spi.h"
#include "esp_lcd_panel_dev.h"
#include "esp_lcd_panel_vendor.h"
#include "esp_lcd_touch_ft5x06.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

namespace board {

namespace {

const char *TAG = "board";

// AXP2101 registers (verified ones only; see docs/HARDWARE_NOTES.md).
constexpr uint8_t AXP_STATUS1 = 0x00;
constexpr uint8_t AXP_STATUS2 = 0x01;
constexpr uint8_t AXP_IC_TYPE = 0x03;
constexpr uint8_t AXP_ADC_ENABLE = 0x30;
constexpr uint8_t AXP_DCDC_ENABLE = 0x80;
constexpr uint8_t AXP_LDO_ENABLE0 = 0x90;
constexpr uint8_t AXP_LDO_ENABLE1 = 0x91;
constexpr uint8_t AXP_BAT_PERCENT = 0xA4;
constexpr uint8_t AXP_CHIP_ID = 0x4A;

// FT3168 (FT5x06 register map).
constexpr uint8_t FT_REG_POINTS = 0x02;
constexpr uint8_t FT_REG_TOUCH1_XH = 0x03;
constexpr uint8_t FT_REG_CTRL = 0x86;              // 0 = stay in active mode
constexpr uint32_t FT_SCL_WAIT_US = 20000;         // tolerate clock stretching
constexpr uint32_t FT_FAILS_BEFORE_RESET = 10;
constexpr uint16_t FT_PANEL_W = 368;               // panel pixels; anything beyond is not a finger
constexpr uint16_t FT_PANEL_H = 448;

// Rail configuration left by the factory firmware; restored on a cold boot.
struct RailReg {
    uint8_t reg;
    uint8_t value;
    const char *name;
};
constexpr RailReg kFactoryRails[] = {
    {0x92, 0x1c, "ALDO1 3.3V"}, {0x93, 0x1c, "ALDO2 3.3V"}, {0x94, 0x19, "ALDO3 3.0V"},
    {0x95, 0x0d, "ALDO4 1.8V"}, {0x96, 0x07, "BLDO1 1.2V"}, {0x97, 0x17, "BLDO2 2.8V"},
    {0x98, 0x0e, "CPUSLDO"},    {0x90, 0xff, "LDO enable 0"}, {0x91, 0x01, "LDO enable 1"},
};

// Panel initialisation sequence from the vendor package (SH8601/CO5300).
const uint8_t kP_FE[] = {0x00};
const uint8_t kP_C4[] = {0x80};
const uint8_t kP_3A[] = {0x55};
const uint8_t kP_35[] = {0x00};
const uint8_t kP_53[] = {0x20};
const uint8_t kP_51[] = {0xFF};
const uint8_t kP_63[] = {0xFF};
const uint8_t kP_2A[] = {0x00, 0x00, 0x01, 0x6F};
const uint8_t kP_2B[] = {0x00, 0x00, 0x01, 0xBF};
const co5300_lcd_init_cmd_t kPanelInit[] = {
    {0xFE, kP_FE, 1, 0},
    {0xC4, kP_C4, 1, 0},
    {0x3A, kP_3A, 1, 0},
    {0x35, kP_35, 1, 0},
    {0x53, kP_53, 1, 0},
    {0x51, kP_51, 1, 0},
    {0x63, kP_63, 1, 0},
    {0x2A, kP_2A, 4, 0},
    {0x2B, kP_2B, 4, 0},
    {0x11, nullptr, 0, 100},
    {0x29, nullptr, 0, 0},
};

esp_err_t dev_read(i2c_master_dev_handle_t dev, uint8_t reg, uint8_t &value)
{
    if (!dev) {
        return ESP_ERR_INVALID_STATE;
    }
    return i2c_master_transmit_receive(dev, &reg, 1, &value, 1, 50);
}

esp_err_t dev_write(i2c_master_dev_handle_t dev, uint8_t reg, uint8_t value)
{
    if (!dev) {
        return ESP_ERR_INVALID_STATE;
    }
    uint8_t buf[2] = {reg, value};
    return i2c_master_transmit(dev, buf, sizeof(buf), 50);
}

}  // namespace

core::Result<void> Board::init()
{
    CORE_TRY(init_i2c());
    log_i2c_scan();
    CORE_TRY(init_expander());
    CORE_TRY(init_pmu());
    CORE_TRY(reset_touch());
    CORE_TRY(init_panel());
    CORE_TRY(init_touch());
    CORE_TRY(init_gpio());
    boot_ms_ = static_cast<uint32_t>(esp_timer_get_time() / 1000);
    LOG_I(TAG, "board ready at %lu ms (touch %s)", static_cast<unsigned long>(boot_ms_),
          touch_ ? "ok" : "absent");
    return core::Result<void>::success();
}

core::Result<void> Board::init_i2c()
{
    i2c_master_bus_config_t cfg = {};
    cfg.i2c_port = I2C_NUM_0;
    cfg.sda_io_num = pins::I2C_SDA;
    cfg.scl_io_num = pins::I2C_SCL;
    cfg.clk_source = I2C_CLK_SRC_DEFAULT;
    cfg.glitch_ignore_cnt = 7;
    cfg.flags.enable_internal_pullup = true;  // the board has external ones too
    CORE_CHECK(i2c_new_master_bus(&cfg, &i2c_));

    i2c_device_config_t dev = {};
    dev.dev_addr_length = I2C_ADDR_BIT_LEN_7;
    dev.scl_speed_hz = i2c::SPEED_HZ;
    dev.device_address = i2c::TCA9554;
    CORE_CHECK(i2c_master_bus_add_device(i2c_, &dev, &exp_));
    dev.device_address = i2c::AXP2101;
    CORE_CHECK(i2c_master_bus_add_device(i2c_, &dev, &pmu_));
    touch_mux_ = xSemaphoreCreateMutex();  // before init_touch, which goes through set_touch_speed
    if (!touch_mux_) {
        return ESP_ERR_NO_MEM;
    }
    return core::Result<void>::success();
}

void Board::log_i2c_scan()
{
    char found[128];
    size_t n = 0;
    found[0] = '\0';
    for (int a = 0x08; a <= 0x77 && n < sizeof(found) - 6; a++) {
        if (i2c_master_probe(i2c_, static_cast<uint16_t>(a), 20) == ESP_OK) {
            n += std::snprintf(found + n, sizeof(found) - n, " 0x%02x", a);
        }
    }
    LOG_I(TAG, "i2c devices:%s", n ? found : " none");
}

core::Result<void> Board::init_expander()
{
    uint8_t in = 0, out = 0, cfg = 0;
    if (exp_read(exp::REG_INPUT, in) != ESP_OK || exp_read(exp::REG_OUTPUT, out) != ESP_OK ||
        exp_read(exp::REG_CONFIG, cfg) != ESP_OK) {
        LOG_W(TAG, "TCA9554 not answering; touch reset and PWR button unavailable");
        i2c_master_bus_rm_device(exp_);
        exp_ = nullptr;
        return core::Result<void>::success();
    }
    LOG_I(TAG, "TCA9554 input=%02x output=%02x config=%02x", in, out, cfg);
    if (cfg != exp::FACTORY_CONFIG) {
        LOG_W(TAG, "TCA9554 config %02x differs from factory %02x; restoring", cfg, exp::FACTORY_CONFIG);
        exp_write(exp::REG_OUTPUT, static_cast<uint8_t>(out | ~exp::FACTORY_CONFIG));
        exp_write(exp::REG_CONFIG, exp::FACTORY_CONFIG);
    }
    return core::Result<void>::success();
}

core::Result<void> Board::init_pmu()
{
    uint8_t id = 0;
    if (pmu_read(AXP_IC_TYPE, id) != ESP_OK || id != AXP_CHIP_ID) {
        LOG_W(TAG, "AXP2101 not found (id 0x%02x); battery readings disabled", id);
        i2c_master_bus_rm_device(pmu_);
        pmu_ = nullptr;
        return core::Result<void>::success();
    }
    // Cold-boot safety: the display and touch rails must be on.
    for (const RailReg &r : kFactoryRails) {
        uint8_t v = 0;
        if (pmu_read(r.reg, v) == ESP_OK && v != r.value) {
            LOG_W(TAG, "AXP2101 %s reg %02x is %02x, restoring %02x", r.name, r.reg, v, r.value);
            pmu_write(r.reg, r.value);
        }
    }
    uint8_t adc = 0;
    if (pmu_read(AXP_ADC_ENABLE, adc) == ESP_OK) {
        pmu_write(AXP_ADC_ENABLE, static_cast<uint8_t>(adc | 0x1d));  // VBAT, VBUS, VSYS, die temp
    }
    log_pmu();
    return core::Result<void>::success();
}

void Board::log_pmu()
{
    if (!pmu_) {
        LOG_I(TAG, "AXP2101: absent");
        return;
    }
    static const uint8_t regs[] = {0x00, 0x01, 0x03, 0x30, 0x80, 0x90, 0x91, 0x92, 0x93,
                                   0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9a, 0xa4};
    char line[200];
    size_t n = 0;
    line[0] = '\0';
    for (uint8_t reg : regs) {
        uint8_t v = 0;
        if (pmu_read(reg, v) == ESP_OK && n < sizeof(line) - 8) {
            n += std::snprintf(line + n, sizeof(line) - n, " %02x=%02x", reg, v);
        }
    }
    LOG_I(TAG, "AXP2101 regs:%s", line);
}

void Board::log_expander()
{
    if (!exp_) {
        LOG_I(TAG, "TCA9554: absent");
        return;
    }
    uint8_t in = 0, out = 0, pol = 0, cfg = 0;
    exp_read(exp::REG_INPUT, in);
    exp_read(exp::REG_OUTPUT, out);
    exp_read(exp::REG_POLARITY, pol);
    exp_read(exp::REG_CONFIG, cfg);
    LOG_I(TAG, "TCA9554 input=%02x output=%02x polarity=%02x config=%02x", in, out, pol, cfg);
}

bool Board::touch_answers()
{
    return i2c_master_probe(i2c_, i2c::FT3168, 20) == ESP_OK;
}

core::Result<void> Board::reset_touch()
{
    // After a chip reset that interrupted a touch read the FT3168 stays
    // silent until its reset line (expander EXIO2) is pulsed.
    if (!exp_) {
        return core::Result<void>::success();
    }
    for (int attempt = 0; attempt < 3; attempt++) {
        uint8_t out = 0;
        if (exp_read(exp::REG_OUTPUT, out) != ESP_OK) {
            break;
        }
        const uint8_t bit = static_cast<uint8_t>(1u << exp::PIN_TOUCH_RESET);
        exp_write(exp::REG_OUTPUT, static_cast<uint8_t>(out & ~bit));
        vTaskDelay(pdMS_TO_TICKS(20));
        exp_write(exp::REG_OUTPUT, static_cast<uint8_t>(out | bit));
        vTaskDelay(pdMS_TO_TICKS(50));
        if (touch_answers()) {
            LOG_I(TAG, "touch controller answers after reset pulse %d", attempt + 1);
            return core::Result<void>::success();
        }
        vTaskDelay(pdMS_TO_TICKS(50));
    }
    LOG_W(TAG, "touch controller silent after reset pulses");
    return core::Result<void>::success();
}

core::Result<void> Board::init_panel()
{
    spi_bus_config_t bus = {};
    bus.sclk_io_num = pins::LCD_PCLK;
    bus.data0_io_num = pins::LCD_D0;
    bus.data1_io_num = pins::LCD_D1;
    bus.data2_io_num = pins::LCD_D2;
    bus.data3_io_num = pins::LCD_D3;
    bus.max_transfer_sz = 32 * 1024;
    CORE_CHECK(spi_bus_initialize(SPI2_HOST, &bus, SPI_DMA_CH_AUTO));

    esp_lcd_panel_io_spi_config_t io = {};
    io.cs_gpio_num = pins::LCD_CS;
    io.dc_gpio_num = -1;
    io.spi_mode = 0;
    io.pclk_hz = 40 * 1000 * 1000;
    io.trans_queue_depth = 10;
    io.lcd_cmd_bits = 32;
    io.lcd_param_bits = 8;
    io.flags.quad_mode = 1;
    CORE_CHECK(esp_lcd_new_panel_io_spi(SPI2_HOST, &io, &panel_io_));

    co5300_vendor_config_t vendor = {};
    vendor.init_cmds = kPanelInit;
    vendor.init_cmds_size = sizeof(kPanelInit) / sizeof(kPanelInit[0]);
    vendor.flags.use_qspi_interface = 1;

    esp_lcd_panel_dev_config_t panel = {};
    panel.reset_gpio_num = -1;
    panel.rgb_ele_order = LCD_RGB_ELEMENT_ORDER_RGB;
    panel.bits_per_pixel = 16;
    panel.vendor_config = &vendor;
    CORE_CHECK(esp_lcd_new_panel_co5300(panel_io_, &panel, &panel_));
    CORE_CHECK(esp_lcd_panel_reset(panel_));
    CORE_CHECK(esp_lcd_panel_init(panel_));
    CORE_CHECK(esp_lcd_panel_set_gap(panel_, 0, 0));
    CORE_CHECK(esp_lcd_panel_disp_on_off(panel_, true));
    LOG_I(TAG, "panel ready");
    return core::Result<void>::success();
}

core::Result<void> Board::init_touch()
{
    if (!touch_answers()) {
        LOG_W(TAG, "touch controller not found; continuing without touch");
        return core::Result<void>::success();
    }
    esp_lcd_panel_io_i2c_config_t io = {};
    io.dev_addr = i2c::FT3168;
    io.control_phase_bytes = 1;
    io.dc_bit_offset = 0;
    io.lcd_cmd_bits = 8;
    io.lcd_param_bits = 0;
    io.flags.disable_control_phase = 1;
    io.scl_speed_hz = i2c::SPEED_HZ;
    esp_lcd_panel_io_handle_t tp_io = nullptr;
    esp_err_t err = esp_lcd_new_panel_io_i2c_v2(i2c_, &io, &tp_io);
    if (err != ESP_OK) {
        LOG_W(TAG, "touch io failed: %s", esp_err_to_name(err));
        return core::Result<void>::success();
    }
    esp_lcd_touch_config_t cfg = {};
    cfg.x_max = panel::WIDTH;
    cfg.y_max = panel::HEIGHT;
    cfg.rst_gpio_num = GPIO_NUM_NC;
    cfg.int_gpio_num = pins::TOUCH_INT;
    cfg.levels.reset = 0;
    cfg.levels.interrupt = 0;
    err = esp_lcd_touch_new_i2c_ft5x06(tp_io, &cfg, &touch_);
    if (err != ESP_OK) {
        LOG_W(TAG, "touch init failed: %s", esp_err_to_name(err));
        touch_ = nullptr;
        return core::Result<void>::success();
    }
    // Our own handle for the reads: the driver's device uses the 2 ms SCL
    // timeout, which aborts reads once the controller enters monitor mode
    // and leaves it stuck. Also keep it in active mode (power work later).
    err = set_touch_speed(i2c::SPEED_HZ);
    if (err != ESP_OK) {
        LOG_W(TAG, "touch device handle failed: %s", esp_err_to_name(err));
    } else if (dev_write(touch_dev_, FT_REG_CTRL, 0) != ESP_OK) {
        LOG_W(TAG, "touch: could not disable monitor mode");
    }
    LOG_I(TAG, "touch FT3168 ready");
    return core::Result<void>::success();
}

namespace {
// Scoped take of a FreeRTOS mutex; read_touch has several early returns.
struct MutexLock {
    explicit MutexLock(SemaphoreHandle_t m) : m_(m) { xSemaphoreTake(m_, portMAX_DELAY); }
    ~MutexLock() { xSemaphoreGive(m_); }
    MutexLock(const MutexLock &) = delete;
    MutexLock &operator=(const MutexLock &) = delete;
    SemaphoreHandle_t m_;
};
}  // namespace

esp_err_t Board::set_touch_speed(uint32_t hz)
{
    if (hz == 0 || hz > 1000000) {
        return ESP_ERR_INVALID_ARG;  // the driver refuses 0 too, but only after the old device was gone
    }
    // Add first, swap under the mutex, remove last: the input task's
    // read_touch (two transactions plus a possible reset) never sees a freed
    // or null handle, and a failed add leaves the old device in service.
    i2c_device_config_t dev = {};
    dev.dev_addr_length = I2C_ADDR_BIT_LEN_7;
    dev.device_address = i2c::FT3168;
    dev.scl_speed_hz = hz;
    dev.scl_wait_us = FT_SCL_WAIT_US;
    i2c_master_dev_handle_t fresh = nullptr;
    const esp_err_t err = i2c_master_bus_add_device(i2c_, &dev, &fresh);
    if (err != ESP_OK) {
        return err;
    }
    i2c_master_dev_handle_t old = nullptr;
    {
        MutexLock lock(touch_mux_);
        old = touch_dev_;
        touch_dev_ = fresh;
        touch_speed_hz_ = hz;
    }
    if (old) {
        i2c_master_bus_rm_device(old);  // nobody can hold it any more
    }
    return ESP_OK;
}

Board::TouchRead Board::read_touch(uint16_t &x, uint16_t &y)
{
    MutexLock lock(touch_mux_);
    if (!touch_dev_) {
        return TouchRead::None;
    }
    uint8_t reg = FT_REG_POINTS;
    uint8_t points = 0;
    esp_err_t err = i2c_master_transmit_receive(touch_dev_, &reg, 1, &points, 1, 50);
    uint8_t data[4] = {0, 0, 0, 0};
    const uint8_t n = points & 0x0f;
    if (err == ESP_OK && n >= 1 && n <= 5) {
        reg = FT_REG_TOUCH1_XH;
        err = i2c_master_transmit_receive(touch_dev_, &reg, 1, data, sizeof(data), 50);
    }
    if (err != ESP_OK) {
        touch_errors_++;
        if (touch_fail_streak_ == 2) {
            LOG_W(TAG, "touch: repeated read errors (%s) at %lld ms, %lu errors so far", esp_err_to_name(err),
                  static_cast<long long>(esp_timer_get_time() / 1000), static_cast<unsigned long>(touch_errors_));
        }
        if (++touch_fail_streak_ == FT_FAILS_BEFORE_RESET) {
            LOG_W(TAG, "touch: %lu consecutive read errors, resetting it",
                  static_cast<unsigned long>(touch_fail_streak_));
            touch_resets_++;
            (void)reset_touch();
            dev_write(touch_dev_, FT_REG_CTRL, 0);
            touch_fail_streak_ = 0;
        }
        return TouchRead::Error;
    }
    touch_fail_streak_ = 0;
    if (n < 1 || n > 5) {
        touch_was_pressed_ = false;
        return TouchRead::None;
    }
    x = static_cast<uint16_t>(((data[0] & 0x0f) << 8) | data[1]);
    y = static_cast<uint16_t>(((data[2] & 0x0f) << 8) | data[3]);
    if (!touch_was_pressed_) {
        // Bring-up log, one line per press with the raw registers, so a phantom
        // touch (seen once in 20 boots) can be told apart from a real one.
        LOG_I(TAG, "touch down: points=%02x xh=%02x xl=%02x yh=%02x yl=%02x", points, data[0], data[1], data[2],
              data[3]);
    }
    touch_was_pressed_ = true;
    if (x >= FT_PANEL_W || y >= FT_PANEL_H) {
        return TouchRead::None;
    }
    return TouchRead::Pressed;
}

core::Result<void> Board::init_gpio()
{
    gpio_config_t btn = {};
    btn.pin_bit_mask = 1ULL << pins::BOOT_BUTTON;
    btn.mode = GPIO_MODE_INPUT;
    btn.pull_up_en = GPIO_PULLUP_ENABLE;
    CORE_CHECK(gpio_config(&btn));

    gpio_config_t pa = {};
    pa.pin_bit_mask = 1ULL << pins::PA_ENABLE;
    pa.mode = GPIO_MODE_OUTPUT;
    CORE_CHECK(gpio_config(&pa));
    CORE_CHECK(gpio_set_level(pins::PA_ENABLE, 0));
    return core::Result<void>::success();
}

esp_err_t Board::exp_read(uint8_t reg, uint8_t &value) { return dev_read(exp_, reg, value); }
esp_err_t Board::exp_write(uint8_t reg, uint8_t value) { return dev_write(exp_, reg, value); }
esp_err_t Board::pmu_read(uint8_t reg, uint8_t &value) { return dev_read(pmu_, reg, value); }
esp_err_t Board::pmu_write(uint8_t reg, uint8_t value) { return dev_write(pmu_, reg, value); }

bool Board::boot_pressed() const { return gpio_get_level(pins::BOOT_BUTTON) == 0; }

bool Board::pwr_pressed()
{
    uint8_t in = 0;
    return exp_read(exp::REG_INPUT, in) == ESP_OK && (in & (1u << exp::PIN_PWR_BUTTON));
}

core::Result<void> Board::set_brightness(uint8_t percent)
{
    if (!panel_) {
        return ESP_ERR_INVALID_STATE;
    }
    if (percent > 100) {
        percent = 100;
    }
    CORE_CHECK(esp_lcd_panel_co5300_set_brightness(panel_, percent));
    return core::Result<void>::success();
}

}  // namespace board
