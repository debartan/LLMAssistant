#include "audio/adpcm.hpp"

namespace audio::adpcm {

namespace {

const int8_t kIndexTable[16] = {-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8};

const int16_t kStepTable[89] = {
    7,     8,     9,     10,    11,    12,    13,    14,    16,    17,    19,    21,    23,    25,    28,
    31,    34,    37,    41,    45,    50,    55,    60,    66,    73,    80,    88,    97,    107,   118,
    130,   143,   157,   173,   190,   209,   230,   253,   279,   307,   337,   371,   408,   449,   494,
    544,   598,   658,   724,   796,   876,   963,   1060,  1166,  1282,  1411,  1552,  1707,  1878,  2066,
    2272,  2499,  2749,  3024,  3327,  3660,  4026,  4428,  4871,  5358,  5894,  6484,  7132,  7845,  8630,
    9493,  10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767};

inline int clamp16(int v) { return v < -32768 ? -32768 : v > 32767 ? 32767 : v; }

inline uint8_t encode_sample(int sample, State &st)
{
    const int step = kStepTable[st.index];
    int diff = sample - st.predictor;
    uint8_t code = 0;
    if (diff < 0) {
        code = 8;
        diff = -diff;
    }
    int delta = 0;
    if (diff >= step) {
        code |= 4;
        diff -= step;
        delta += step;
    }
    const int half = step >> 1;
    if (diff >= half) {
        code |= 2;
        diff -= half;
        delta += half;
    }
    const int quarter = step >> 2;
    if (diff >= quarter) {
        code |= 1;
        delta += quarter;
    }
    delta += step >> 3;
    st.predictor = static_cast<int16_t>(clamp16((code & 8) ? st.predictor - delta : st.predictor + delta));
    int index = st.index + kIndexTable[code];
    st.index = static_cast<uint8_t>(index < 0 ? 0 : index > 88 ? 88 : index);
    return code;
}

inline int16_t decode_sample(uint8_t code, State &st)
{
    const int step = kStepTable[st.index];
    int delta = step >> 3;
    if (code & 4) delta += step;
    if (code & 2) delta += step >> 1;
    if (code & 1) delta += step >> 2;
    st.predictor = static_cast<int16_t>(clamp16((code & 8) ? st.predictor - delta : st.predictor + delta));
    int index = st.index + kIndexTable[code];
    st.index = static_cast<uint8_t>(index < 0 ? 0 : index > 88 ? 88 : index);
    return st.predictor;
}

}  // namespace

std::size_t encode_block(State &state, const int16_t *pcm, std::size_t samples, uint8_t *out, std::size_t out_cap)
{
    const std::size_t need = encoded_size(samples);
    if (out_cap < need) {
        return 0;
    }
    out[0] = static_cast<uint8_t>(state.predictor & 0xff);
    out[1] = static_cast<uint8_t>((state.predictor >> 8) & 0xff);
    out[2] = state.index;
    out[3] = 0;
    std::size_t o = kBlockHeaderBytes;
    for (std::size_t i = 0; i < samples; i += 2) {
        const uint8_t low = encode_sample(pcm[i], state);
        uint8_t high = 0;
        if (i + 1 < samples) {
            high = encode_sample(pcm[i + 1], state);
        }
        out[o++] = static_cast<uint8_t>(low | (high << 4));
    }
    return o;
}

std::size_t decode_block(const uint8_t *block, std::size_t bytes, int16_t *out, std::size_t out_cap)
{
    if (bytes < kBlockHeaderBytes || block[2] > 88) {
        return 0;
    }
    const std::size_t samples = decoded_samples(bytes);
    if (out_cap < samples) {
        return 0;
    }
    State st;
    st.predictor = static_cast<int16_t>(static_cast<uint16_t>(block[0] | (block[1] << 8)));
    st.index = block[2];
    std::size_t n = 0;
    for (std::size_t i = kBlockHeaderBytes; i < bytes; i++) {
        out[n++] = decode_sample(block[i] & 0x0f, st);
        out[n++] = decode_sample(block[i] >> 4, st);
    }
    return n;
}

}  // namespace audio::adpcm
