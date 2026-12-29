#include "power/axp2101.hpp"

#include <cstdio>
#include "core/log.hpp"

namespace power {

namespace {

const char *TAG = "axp2101";

constexpr uint8_t REG_STATUS1 = 0x00;        // bit5 VBUS good, bit3 battery present
constexpr uint8_t REG_STATUS2 = 0x01;        // bits 7:5 current direction (001 charging, 010 discharging), bits 2:0 charger state
constexpr uint8_t REG_IC_TYPE = 0x03;
constexpr uint8_t REG_COMMON_CONFIG = 0x10;  // bit0 soft power off
constexpr uint8_t REG_VBUS_LIMIT = 0x16;     // bits 2:0 input current limit
constexpr uint8_t REG_CHG_GAUGE_WDT = 0x18;  // bit1 cell charger enable, bit3 gauge enable
constexpr uint8_t REG_ADC_ENABLE = 0x30;     // bit0 VBAT, bit1 TS, bit2 VBUS, bit3 VSYS, bit4 die temp
constexpr uint8_t REG_VBAT_H = 0x34;
constexpr uint8_t REG_VBUS_H = 0x38;
constexpr uint8_t REG_VSYS_H = 0x3A;
constexpr uint8_t REG_TDIE_H = 0x3C;
constexpr uint8_t REG_IPRECHG = 0x61;        // bits 3:0 * 25 mA
constexpr uint8_t REG_ICC = 0x62;            // bits 4:0: 0..8 = n*25 mA, 9..16 = 200 + (n-8)*100 mA
constexpr uint8_t REG_ITERM = 0x63;          // bits 3:0 * 25 mA, bit4 enable
constexpr uint8_t REG_CV = 0x64;             // bits 2:0: 1 4.0 V, 2 4.1 V, 3 4.2 V, 4 4.35 V, 5 4.4 V
constexpr uint8_t REG_BAT_PERCENT = 0xA4;
constexpr uint8_t CHIP_ID = 0x4A;

uint16_t vbus_limit_from_bits(uint8_t b)
{
    static const uint16_t table[] = {100, 500, 900, 1000, 1500, 2000, 2000, 2000};
    return table[b & 0x07];
}

uint8_t vbus_limit_to_bits(uint16_t ma)
{
    if (ma <= 100) return 0;
    if (ma <= 500) return 1;
    if (ma <= 900) return 2;
    if (ma <= 1000) return 3;
    if (ma <= 1500) return 4;
    return 5;
}

uint16_t icc_from_bits(uint8_t b)
{
    b &= 0x1f;
    return b <= 8 ? static_cast<uint16_t>(b * 25) : static_cast<uint16_t>(200 + (b - 8) * 100);
}

uint8_t icc_to_bits(uint16_t ma)
{
    if (ma <= 200) {
        return static_cast<uint8_t>(ma / 25);
    }
    uint16_t steps = static_cast<uint16_t>((ma - 200) / 100);
    if (steps > 8) {
        steps = 8;
    }
    return static_cast<uint8_t>(8 + steps);
}

uint16_t cv_from_bits(uint8_t b)
{
    static const uint16_t table[] = {0, 4000, 4100, 4200, 4350, 4400, 0, 0};
    return table[b & 0x07];
}

uint8_t cv_to_bits(uint16_t mv)
{
    if (mv <= 4000) return 1;
    if (mv <= 4100) return 2;
    if (mv <= 4200) return 3;
    if (mv <= 4350) return 4;
    return 5;
}

}  // namespace

const char *charger_state_name(uint8_t state)
{
    switch (state) {
    case 0: return "trickle";
    case 1: return "pre-charge";
    case 2: return "constant current";
    case 3: return "constant voltage";
    case 4: return "done";
    case 5: return "off";
    default: return "?";
    }
}

bool Axp2101::present()
{
    uint8_t id = 0;
    return read(REG_IC_TYPE, id) == ESP_OK && (id & 0xcf) == CHIP_ID;
}

esp_err_t Axp2101::read14(uint8_t reg_hi, uint16_t &value)
{
    uint8_t hi = 0, lo = 0;
    esp_err_t err = read(reg_hi, hi);
    if (err == ESP_OK) {
        err = read(static_cast<uint8_t>(reg_hi + 1), lo);
    }
    if (err == ESP_OK) {
        value = static_cast<uint16_t>(((hi & 0x3f) << 8) | lo);
    }
    return err;
}

core::Result<PmuStatus> Axp2101::read_status()
{
    PmuStatus s;
    CORE_CHECK(read(REG_STATUS1, s.status1));
    CORE_CHECK(read(REG_STATUS2, s.status2));
    s.vbus = s.status1 & 0x20;
    s.battery = s.status1 & 0x08;
    const uint8_t dir = static_cast<uint8_t>((s.status2 >> 5) & 0x07);
    s.charging = s.battery && dir == 0x01;
    s.discharging = s.battery && dir == 0x02;
    s.charger_state = static_cast<uint8_t>(s.status2 & 0x07);
    uint8_t pct = 0;
    CORE_CHECK(read(REG_BAT_PERCENT, pct));
    s.percent = pct > 100 ? 100 : pct;
    CORE_CHECK(read14(REG_VBAT_H, s.vbat_mv));
    CORE_CHECK(read14(REG_VBUS_H, s.vbus_mv));
    CORE_CHECK(read14(REG_VSYS_H, s.vsys_mv));
    uint16_t raw = 0;
    CORE_CHECK(read14(REG_TDIE_H, raw));
    s.die_c = static_cast<int16_t>(22 + (7274 - static_cast<int>(raw)) / 20);
    return s;
}

core::Result<ChargerConfig> Axp2101::read_charger()
{
    ChargerConfig c;
    uint8_t v = 0;
    CORE_CHECK(read(REG_VBUS_LIMIT, v));
    c.vbus_limit_ma = vbus_limit_from_bits(v);
    CORE_CHECK(read(REG_IPRECHG, v));
    c.pre_ma = static_cast<uint16_t>((v & 0x0f) * 25);
    CORE_CHECK(read(REG_ICC, v));
    c.cc_ma = icc_from_bits(v);
    CORE_CHECK(read(REG_ITERM, v));
    c.term_ma = static_cast<uint16_t>((v & 0x0f) * 25);
    CORE_CHECK(read(REG_CV, v));
    c.cv_mv = cv_from_bits(v);
    CORE_CHECK(read(REG_ADC_ENABLE, v));
    c.ts_adc = v & 0x02;
    CORE_CHECK(read(REG_CHG_GAUGE_WDT, v));
    c.charger_on = v & 0x02;
    return c;
}

core::Result<void> Axp2101::apply_charger(const ChargerConfig &cfg)
{
    if (cfg.cc_ma < kIccMinMa || cfg.cc_ma > kIccMaxMa) {
        LOG_W(TAG, "charger cc %u mA rejected (allowed %u-%u)", cfg.cc_ma, static_cast<unsigned>(kIccMinMa),
              static_cast<unsigned>(kIccMaxMa));
        return ESP_ERR_INVALID_ARG;
    }
    uint8_t v = 0;
    CORE_CHECK(read(REG_VBUS_LIMIT, v));
    CORE_CHECK(write(REG_VBUS_LIMIT, static_cast<uint8_t>((v & ~0x07) | vbus_limit_to_bits(cfg.vbus_limit_ma))));
    CORE_CHECK(read(REG_IPRECHG, v));
    CORE_CHECK(write(REG_IPRECHG, static_cast<uint8_t>((v & ~0x0f) | ((cfg.pre_ma / 25) & 0x0f))));
    CORE_CHECK(read(REG_ICC, v));
    CORE_CHECK(write(REG_ICC, static_cast<uint8_t>((v & ~0x1f) | icc_to_bits(cfg.cc_ma))));
    CORE_CHECK(read(REG_ITERM, v));
    CORE_CHECK(write(REG_ITERM, static_cast<uint8_t>((v & ~0x1f) | ((cfg.term_ma / 25) & 0x0f) | 0x10)));
    CORE_CHECK(read(REG_CV, v));
    CORE_CHECK(write(REG_CV, static_cast<uint8_t>((v & ~0x07) | cv_to_bits(cfg.cv_mv))));
    CORE_CHECK(read(REG_ADC_ENABLE, v));
    CORE_CHECK(write(REG_ADC_ENABLE, static_cast<uint8_t>(cfg.ts_adc ? (v | 0x02) : (v & ~0x02))));
    CORE_CHECK(read(REG_CHG_GAUGE_WDT, v));
    CORE_CHECK(write(REG_CHG_GAUGE_WDT, static_cast<uint8_t>(cfg.charger_on ? (v | 0x02) : (v & ~0x02))));
    LOG_W(TAG, "charger written: cc %u mA pre %u mA term %u mA cv %u mV vbus %u mA ts %d (registers after XPowersLib, "
               "unverified against the datasheet)",
          cfg.cc_ma, cfg.pre_ma, cfg.term_ma, cfg.cv_mv, cfg.vbus_limit_ma, cfg.ts_adc ? 1 : 0);
    return core::Result<void>::success();
}

core::Result<void> Axp2101::power_off()
{
    uint8_t v = 0;
    CORE_CHECK(read(REG_COMMON_CONFIG, v));
    CORE_CHECK(write(REG_COMMON_CONFIG, static_cast<uint8_t>(v | 0x01)));
    return core::Result<void>::success();
}

void Axp2101::log_registers()
{
    static const uint8_t regs[] = {0x00, 0x01, 0x03, 0x10, 0x15, 0x16, 0x18, 0x27, 0x30, 0x61, 0x62,
                                   0x63, 0x64, 0x80, 0x90, 0x91, 0xa4};
    char line[160];
    size_t n = 0;
    line[0] = '\0';
    for (uint8_t reg : regs) {
        uint8_t v = 0;
        if (read(reg, v) == ESP_OK && n < sizeof(line) - 8) {
            n += std::snprintf(line + n, sizeof(line) - n, " %02x=%02x", reg, v);
        }
    }
    LOG_I(TAG, "regs:%s", line);
}

}  // namespace power
