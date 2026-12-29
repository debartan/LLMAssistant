#pragma once
// AXP2101 power management IC, through the board's I2C device handle.
// Register layout after XPowersLib (the public driver the vendor demos use);
// the status, ADC and percent registers are confirmed on this board, the
// charger registers are written only on an explicit console request and are
// flagged as unverified against the datasheet in docs/HARDWARE_NOTES.md.
#include <cstdint>
#include "board/board.hpp"
#include "core/result.hpp"

namespace power {

struct PmuStatus {
    bool vbus = false;           // VBUS good: USB power present
    bool battery = false;        // a battery is connected
    bool charging = false;       // current flows into the battery
    bool discharging = false;
    uint8_t charger_state = 0;   // 0 tri, 1 pre, 2 constant current, 3 constant voltage, 4 done, 5 off
    uint8_t percent = 0;         // fuel gauge state of charge (with a battery)
    uint16_t vbat_mv = 0;
    uint16_t vbus_mv = 0;
    uint16_t vsys_mv = 0;
    int16_t die_c = 0;
    uint8_t status1 = 0;         // raw 0x00
    uint8_t status2 = 0;         // raw 0x01
};

const char *charger_state_name(uint8_t state);

// Window for the constant-current setting with the planned 400-500 mAh cell
// (1C at most). 0 mA stays unreachable: the AXP2101 keeps charger registers
// across chip resets, so it would leave the cell uncharged until re-applied.
constexpr uint16_t kIccMinMa = 100;
constexpr uint16_t kIccMaxMa = 500;

struct ChargerConfig {
    uint16_t cc_ma = 200;        // constant current (plan: 400-500 mAh cell), kIccMinMa..kIccMaxMa
    uint16_t pre_ma = 50;        // pre-charge current
    uint16_t term_ma = 25;       // termination current
    uint16_t cv_mv = 4200;       // charge voltage
    uint16_t vbus_limit_ma = 500;
    bool ts_adc = false;         // TS (thermistor) measurement; false = no NTC fitted
    bool charger_on = true;
};

class Axp2101 {
public:
    explicit Axp2101(board::Board &board) : board_(board) {}

    bool present();                                  // chip id answers
    core::Result<PmuStatus> read_status();
    core::Result<ChargerConfig> read_charger();
    core::Result<void> apply_charger(const ChargerConfig &cfg);
    core::Result<void> power_off();                  // all rails off until the power key is pressed
    void log_registers();                            // the registers above, raw

    esp_err_t read(uint8_t reg, uint8_t &value) { return board_.pmu_read(reg, value); }
    esp_err_t write(uint8_t reg, uint8_t value) { return board_.pmu_write(reg, value); }

private:
    esp_err_t read14(uint8_t reg_hi, uint16_t &value);
    board::Board &board_;
};

}  // namespace power
