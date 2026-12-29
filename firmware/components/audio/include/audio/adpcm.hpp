#pragma once
// IMA ADPCM, 4 bits per sample, matching brain/pocket_brain/protocol/audio.py
// bit for bit: a block is a 4-byte header (int16 predictor, uint8 step
// index, one zero byte) carrying the encoder state at the start of the
// block, followed by packed nibbles, low nibble first. Blocks decode on
// their own; consecutive blocks from one encoder stay continuous.
// IDF-free: also built into the host tests.
#include <cstddef>
#include <cstdint>

namespace audio::adpcm {

constexpr std::size_t kBlockHeaderBytes = 4;

struct State {
    int16_t predictor = 0;
    uint8_t index = 0;
};

// Bytes a block for `samples` PCM samples occupies.
constexpr std::size_t encoded_size(std::size_t samples) { return kBlockHeaderBytes + (samples + 1) / 2; }

// Samples a block of `bytes` holds (nibbles times two; the caller knows when
// the last one is padding).
constexpr std::size_t decoded_samples(std::size_t bytes)
{
    return bytes >= kBlockHeaderBytes ? (bytes - kBlockHeaderBytes) * 2 : 0;
}

// Encodes one block, advancing `state`. Returns the bytes written, or 0 when
// `out_cap` is too small (state untouched in that case).
std::size_t encode_block(State &state, const int16_t *pcm, std::size_t samples, uint8_t *out, std::size_t out_cap);

// Decodes one block to PCM. Returns the samples written, or 0 on a short or
// invalid block or when `out_cap` is too small.
std::size_t decode_block(const uint8_t *block, std::size_t bytes, int16_t *out, std::size_t out_cap);

}  // namespace audio::adpcm
