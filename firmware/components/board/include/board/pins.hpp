#pragma once
// Waveshare ESP32-S3-Touch-AMOLED-1.8 pin map and bus addresses.
// Verified on hardware; see docs/HARDWARE_NOTES.md.
#include <cstdint>
#include "driver/gpio.h"

namespace board::pins {

constexpr gpio_num_t I2C_SDA = GPIO_NUM_15;
constexpr gpio_num_t I2C_SCL = GPIO_NUM_14;

constexpr gpio_num_t LCD_CS = GPIO_NUM_12;
constexpr gpio_num_t LCD_PCLK = GPIO_NUM_11;
constexpr gpio_num_t LCD_D0 = GPIO_NUM_4;
constexpr gpio_num_t LCD_D1 = GPIO_NUM_5;
constexpr gpio_num_t LCD_D2 = GPIO_NUM_6;
constexpr gpio_num_t LCD_D3 = GPIO_NUM_7;

constexpr gpio_num_t TOUCH_INT = GPIO_NUM_21;
constexpr gpio_num_t BOOT_BUTTON = GPIO_NUM_0;   // low = pressed
constexpr gpio_num_t PA_ENABLE = GPIO_NUM_46;    // speaker amplifier

constexpr gpio_num_t I2S_MCLK = GPIO_NUM_16;
constexpr gpio_num_t I2S_SCLK = GPIO_NUM_9;
constexpr gpio_num_t I2S_LRCLK = GPIO_NUM_45;
constexpr gpio_num_t I2S_DOUT = GPIO_NUM_8;
constexpr gpio_num_t I2S_DIN = GPIO_NUM_10;

}  // namespace board::pins

namespace board::i2c {

constexpr uint8_t ES8311 = 0x18;
constexpr uint8_t TCA9554 = 0x20;
constexpr uint8_t AXP2101 = 0x34;
constexpr uint8_t FT3168 = 0x38;
constexpr uint8_t PCF85063 = 0x51;
constexpr uint8_t QMI8658 = 0x6b;
constexpr uint32_t SPEED_HZ = 400000;

}  // namespace board::i2c

namespace board::exp {

// TCA9554 registers and the pins the factory wiring uses.
constexpr uint8_t REG_INPUT = 0x00;
constexpr uint8_t REG_OUTPUT = 0x01;
constexpr uint8_t REG_POLARITY = 0x02;
constexpr uint8_t REG_CONFIG = 0x03;      // 1 = input
constexpr uint8_t FACTORY_CONFIG = 0x78;  // EXIO0,1,2,7 outputs
constexpr uint8_t PIN_TOUCH_RESET = 2;
constexpr uint8_t PIN_PWR_BUTTON = 4;     // high = pressed
constexpr uint8_t PIN_SD_CS = 7;

}  // namespace board::exp

namespace board::panel {

constexpr int WIDTH = 368;
constexpr int HEIGHT = 448;

}  // namespace board::panel
