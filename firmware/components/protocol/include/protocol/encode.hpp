#pragma once
// Device-to-brain messages of protocol v1 (docs/PROTOCOL.md sections 2, 4,
// 7, 8) as compact JSON strings. IDF-free.
#include <cstdint>
#include <string>
#include <vector>
#include "protocol/audio_frame.hpp"
#include "protocol/messages.hpp"

namespace protocol {

struct HelloInfo {
    std::string dev;      // stable id, MAC-derived
    std::string fw;
    std::string model;
    uint16_t screen_w = 184;
    uint16_t screen_h = 224;
    uint8_t cols = 30;
    uint8_t rows = 16;
    std::vector<AudioFmt> mic_fmts{AudioFmt::Pcm16, AudioFmt::Adpcm};
    std::vector<AudioFmt> spk_fmts{AudioFmt::Pcm16, AudioFmt::Adpcm};
    uint32_t rate = 16000;
    uint32_t play_buf_ms = 2000;
    uint32_t max_msg = 2048;
    uint32_t text_cap = 16384;
    uint32_t rec_lines = 6;
    uint32_t list_max = 64;
    bool touch = true;
    uint8_t brightness = 80;
    uint8_t volume = 70;
    InputMode input_mode = InputMode::Both;
    int8_t battery_pct = -1;
    bool charging = false;
    bool usb = true;
    std::string session;  // previous token, empty for none
    std::string auth;     // optional shared secret
};

std::string encode_hello(const HelloInfo &h);
std::string encode_ping(bool has_ts, int64_t ts);
std::string encode_pong(bool has_ts, int64_t ts);
std::string encode_error(const char *code, const std::string &msg, const char *ref);  // ref may be null
std::string encode_ev_select(uint16_t sid, int16_t idx, const std::string &id);
std::string encode_ev_key(uint16_t sid, const char *key);
std::string encode_ev_tap(uint16_t sid, int16_t x, int16_t y);
std::string encode_ev_ptt(uint16_t sid, bool start, uint8_t stream);
std::string encode_ev_popup(uint16_t pid, const char *result);
std::string encode_ev_audio(uint8_t stream, const char *state, uint32_t played_ms, uint32_t buffered_ms);
std::string encode_ev_settings(const SettingsSet &changed);
std::string encode_ev_battery(int8_t pct, bool charging, bool usb);
std::string encode_ev_local(const char *screen);  // null = left the local screen

}  // namespace protocol
