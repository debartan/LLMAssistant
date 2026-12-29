// IMA ADPCM against vectors produced by the Python reference encoder
// (brain/pocket_brain/protocol/audio.py), see tests/vectors/adpcm_vectors.txt.
#include <cmath>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>
#include "audio/adpcm.hpp"
#include "doctest.h"

namespace {

std::vector<uint8_t> unhex(const std::string &s)
{
    std::vector<uint8_t> out;
    for (std::size_t i = 0; i + 1 < s.size(); i += 2) {
        out.push_back(static_cast<uint8_t>(std::stoul(s.substr(i, 2), nullptr, 16)));
    }
    return out;
}

std::vector<int16_t> to_pcm(const std::vector<uint8_t> &b)
{
    std::vector<int16_t> out(b.size() / 2);
    for (std::size_t i = 0; i < out.size(); i++) {
        out[i] = static_cast<int16_t>(static_cast<uint16_t>(b[2 * i] | (b[2 * i + 1] << 8)));
    }
    return out;
}

struct Vector {
    std::string name;
    std::vector<int16_t> pcm;
    std::vector<uint8_t> encoded;
    std::vector<int16_t> decoded;
};

std::vector<Vector> load_vectors()
{
    std::vector<Vector> v;
    std::ifstream in(std::string(VECTOR_DIR) + "/adpcm_vectors.txt");
    std::string line;
    while (std::getline(in, line)) {
        if (line.empty() || line[0] == '#') {
            continue;
        }
        std::istringstream ss(line);
        Vector vec;
        std::string pcm_hex, enc_hex, dec_hex;
        ss >> vec.name >> pcm_hex >> enc_hex >> dec_hex;
        vec.pcm = to_pcm(unhex(pcm_hex));
        vec.encoded = unhex(enc_hex);
        vec.decoded = to_pcm(unhex(dec_hex));
        v.push_back(vec);
    }
    return v;
}

}  // namespace

TEST_CASE("adpcm encoder matches the Python reference, state carried across blocks")
{
    const auto vectors = load_vectors();
    REQUIRE(vectors.size() == 5);
    audio::adpcm::State st;
    for (const auto &vec : vectors) {
        std::vector<uint8_t> out(audio::adpcm::encoded_size(vec.pcm.size()));
        const std::size_t n = audio::adpcm::encode_block(st, vec.pcm.data(), vec.pcm.size(), out.data(), out.size());
        INFO(vec.name);
        CHECK(n == vec.encoded.size());
        CHECK(std::memcmp(out.data(), vec.encoded.data(), vec.encoded.size()) == 0);
    }
}

TEST_CASE("adpcm decoder matches the Python reference")
{
    for (const auto &vec : load_vectors()) {
        std::vector<int16_t> out(audio::adpcm::decoded_samples(vec.encoded.size()));
        const std::size_t n = audio::adpcm::decode_block(vec.encoded.data(), vec.encoded.size(), out.data(), out.size());
        INFO(vec.name);
        CHECK(n == vec.decoded.size());
        CHECK(std::memcmp(out.data(), vec.decoded.data(), vec.decoded.size() * 2) == 0);
    }
}

TEST_CASE("adpcm round trip of a sine keeps 20 dB signal to noise over a stream of blocks")
{
    // Ten consecutive 20 ms blocks with the encoder state carried over, as a
    // capture stream does; the first block pays the step-size attack.
    audio::adpcm::State st;
    double sig = 0, noise = 0;
    double first_snr = 0;
    for (int block = 0; block < 10; block++) {
        std::vector<int16_t> pcm(320);
        for (std::size_t i = 0; i < pcm.size(); i++) {
            const double t = static_cast<double>(block * 320 + i) / 16000.0;
            pcm[i] = static_cast<int16_t>(8000.0 * std::sin(2.0 * M_PI * 440.0 * t));
        }
        uint8_t enc[audio::adpcm::encoded_size(320)];
        REQUIRE(audio::adpcm::encode_block(st, pcm.data(), pcm.size(), enc, sizeof(enc)) == sizeof(enc));
        int16_t dec[320];
        REQUIRE(audio::adpcm::decode_block(enc, sizeof(enc), dec, 320) == 320);
        double s = 0, n = 0;
        for (std::size_t i = 0; i < 320; i++) {
            const double d = pcm[i] - dec[i];
            s += static_cast<double>(pcm[i]) * pcm[i];
            n += d * d;
        }
        if (block == 0) {
            first_snr = 10.0 * std::log10(s / (n + 1e-9));
        }
        sig += s;
        noise += n;
    }
    const double snr = 10.0 * std::log10(sig / (noise + 1e-9));
    CHECK(first_snr > 15.0);
    CHECK(snr > 20.0);
}

TEST_CASE("adpcm rejects short blocks and small buffers")
{
    int16_t out[8];
    uint8_t bad[3] = {0, 0, 0};
    CHECK(audio::adpcm::decode_block(bad, 3, out, 8) == 0);
    uint8_t badidx[5] = {0, 0, 89, 0, 0};
    CHECK(audio::adpcm::decode_block(badidx, 5, out, 8) == 0);
    uint8_t ok[5] = {0, 0, 0, 0, 0x12};
    CHECK(audio::adpcm::decode_block(ok, 5, out, 1) == 0);
    CHECK(audio::adpcm::decode_block(ok, 5, out, 2) == 2);
    audio::adpcm::State st;
    int16_t pcm[4] = {1, 2, 3, 4};
    uint8_t enc[4];
    CHECK(audio::adpcm::encode_block(st, pcm, 4, enc, 4) == 0);
    CHECK(st.index == 0);
}
