#include "protocol/audio_frame.hpp"

#include <cstring>
#include "protocol/limits.hpp"

namespace protocol {

const char *audio_fmt_name(AudioFmt fmt)
{
    switch (fmt) {
    case AudioFmt::Pcm16: return "pcm16";
    case AudioFmt::Adpcm: return "adpcm";
    case AudioFmt::Opus: return "opus";
    }
    return "?";
}

bool audio_fmt_from_name(const char *name, AudioFmt &out)
{
    if (!name) {
        return false;
    }
    if (std::strcmp(name, "pcm16") == 0) {
        out = AudioFmt::Pcm16;
    } else if (std::strcmp(name, "adpcm") == 0) {
        out = AudioFmt::Adpcm;
    } else if (std::strcmp(name, "opus") == 0) {
        out = AudioFmt::Opus;
    } else {
        return false;
    }
    return true;
}

bool audio_fmt_valid(uint8_t code) { return code >= 1 && code <= 3; }

void pack_audio_header(uint8_t out[4], const AudioHeader &h)
{
    out[0] = static_cast<uint8_t>(h.fmt);
    out[1] = h.stream;
    out[2] = static_cast<uint8_t>(h.seq & 0xFF);
    out[3] = static_cast<uint8_t>(h.seq >> 8);
}

bool unpack_audio(const uint8_t *data, std::size_t len, AudioHeader &h, const uint8_t *&payload,
                  std::size_t &payload_len)
{
    if (!data || len < kAudioHeaderBytes || len > kMaxAudioBytes || !audio_fmt_valid(data[0])) {
        return false;
    }
    h.fmt = static_cast<AudioFmt>(data[0]);
    h.stream = data[1];
    h.seq = static_cast<uint16_t>(data[2] | (static_cast<uint16_t>(data[3]) << 8));
    payload = data + kAudioHeaderBytes;
    payload_len = len - kAudioHeaderBytes;
    return true;
}

}  // namespace protocol
