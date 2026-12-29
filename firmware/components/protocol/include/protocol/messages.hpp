#pragma once
// Brain-to-device messages of protocol v1 as plain structs, and the decoder
// that turns one JSON text into them. Screen messages decode straight into
// screen_model::UiCommand so the session only has to check the sid and post
// them. IDF-free (cJSON only).
#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <variant>
#include "protocol/audio_frame.hpp"
#include "screen_model/commands.hpp"

namespace protocol {

enum class InputMode : uint8_t { Buttons = 0, Touch = 1, Both = 2 };
const char *input_mode_name(InputMode mode);
bool input_mode_from_name(const char *name, InputMode &out);

struct Welcome {
    int proto = 0;
    std::string brain;
    std::string session;
    bool resumed = false;
    bool has_time = false;
    int64_t time = 0;             // seconds since the epoch
    int tz_offset_min = 0;
    AudioFmt mic = AudioFmt::Pcm16;
    AudioFmt spk = AudioFmt::Pcm16;
    uint32_t rate = 16000;
    uint32_t chunk_ms = 40;
    uint32_t preroll_ms = 200;
    uint32_t ahead_ms = 1500;
    uint32_t keepalive_s = 10;
};
struct Bye { std::string reason; };
struct Ping { bool has_ts = false; int64_t ts = 0; };
struct Pong { bool has_ts = false; int64_t ts = 0; };
struct TimeMsg { int64_t time = 0; int tz_offset_min = 0; };
struct ErrorMsg { std::string code; std::string msg; std::string ref; bool show = false; };
struct MicStart { uint8_t stream = 0; AudioFmt fmt = AudioFmt::Pcm16; };
struct MicStop { uint8_t stream = 0; };
struct AudioPlay { uint8_t stream = 0; AudioFmt fmt = AudioFmt::Pcm16; uint32_t rate = 16000; uint32_t preroll_ms = 200; };
struct AudioEnd { uint8_t stream = 0; };
struct AudioStop { bool has_stream = false; uint8_t stream = 0; };
struct SettingsSet {
    std::optional<uint8_t> brightness;
    std::optional<uint8_t> volume;
    std::optional<InputMode> input_mode;
    bool empty() const { return !brightness && !volume && !input_mode; }
};
// screen.show, list.*, text.*, meter.set, rec.*, popup.*, status.set
struct ScreenCommand { screen_model::UiCommand cmd; };
struct Unknown { std::string type; };

using Incoming = std::variant<Welcome, Bye, Ping, Pong, TimeMsg, ErrorMsg, MicStart, MicStop, AudioPlay, AudioEnd,
                              AudioStop, SettingsSet, ScreenCommand, Unknown>;

struct Decoded {
    enum Status : uint8_t { Ok, TooBig, BadJson, BadField };
    Status status = Ok;
    Incoming msg;
    std::string type;    // the `t` value when known (error ref)
    std::string detail;  // what was wrong (error msg)
};

// Decodes one complete text message. Never throws; unknown types come back
// as Unknown, unknown fields are ignored (section 11).
Decoded decode(std::string_view text);

// The sid or pid a screen command addresses, if it has one.
std::optional<uint16_t> command_sid(const screen_model::UiCommand &cmd);

}  // namespace protocol
