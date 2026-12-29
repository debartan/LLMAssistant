#pragma once
// Binary audio message framing (docs/PROTOCOL.md section 6): a 4-byte
// header (fmt, stream, seq little-endian) in front of the payload.
#include <cstddef>
#include <cstdint>

namespace protocol {

enum class AudioFmt : uint8_t { Pcm16 = 0x01, Adpcm = 0x02, Opus = 0x03 };

const char *audio_fmt_name(AudioFmt fmt);
bool audio_fmt_from_name(const char *name, AudioFmt &out);
bool audio_fmt_valid(uint8_t code);

struct AudioHeader {
    AudioFmt fmt = AudioFmt::Pcm16;
    uint8_t stream = 0;
    uint16_t seq = 0;
};

void pack_audio_header(uint8_t out[4], const AudioHeader &h);

// Splits a received message into header and payload. False when the
// message is shorter than a header, longer than kMaxAudioBytes, or names an
// unknown format.
bool unpack_audio(const uint8_t *data, std::size_t len, AudioHeader &h, const uint8_t *&payload,
                  std::size_t &payload_len);

}  // namespace protocol
