// BLE fragmentation against the brain's committed vectors
// (brain/pocket_brain/protocol/vectors/ble_framing.json, produced by
// pocket_brain/transport/ble_framing.py), plus the error cases the brain's
// own tests cover, so both ends agree on what a damaged stream looks like.
#include <cstring>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>
#include "cJSON.h"
#include "doctest.h"
#include "protocol/ble_framing.hpp"
#include "protocol/limits.hpp"

using namespace protocol;

namespace {

std::vector<uint8_t> unhex(const std::string &s)
{
    std::vector<uint8_t> out;
    for (std::size_t i = 0; i + 1 < s.size(); i += 2) {
        out.push_back(static_cast<uint8_t>(std::stoul(s.substr(i, 2), nullptr, 16)));
    }
    return out;
}

std::string hex(const uint8_t *p, std::size_t n)
{
    static const char *digits = "0123456789abcdef";
    std::string out;
    for (std::size_t i = 0; i < n; i++) {
        out.push_back(digits[p[i] >> 4]);
        out.push_back(digits[p[i] & 15]);
    }
    return out;
}

struct Vector {
    std::string name;
    uint16_t mtu;
    BleChannel channel;
    uint8_t counter;
    std::vector<uint8_t> message;
    std::vector<std::vector<uint8_t>> fragments;
};

std::vector<Vector> load_vectors()
{
    std::ifstream in(BLE_VECTORS);
    REQUIRE_MESSAGE(in.good(), "cannot open " BLE_VECTORS);
    std::stringstream ss;
    ss << in.rdbuf();
    const std::string text = ss.str();
    cJSON *root = cJSON_Parse(text.c_str());
    REQUIRE(root != nullptr);
    const cJSON *limits = cJSON_GetObjectItemCaseSensitive(root, "limits");
    REQUIRE(limits != nullptr);
    CHECK(cJSON_GetObjectItemCaseSensitive(limits, "ctrl")->valueint == static_cast<int>(kBleReassemblyBytes));
    CHECK(cJSON_GetObjectItemCaseSensitive(limits, "audio")->valueint == static_cast<int>(kMaxAudioBytes));
    std::vector<Vector> out;
    const cJSON *arr = cJSON_GetObjectItemCaseSensitive(root, "vectors");
    const cJSON *v = nullptr;
    cJSON_ArrayForEach(v, arr)
    {
        Vector vec;
        vec.name = cJSON_GetObjectItemCaseSensitive(v, "name")->valuestring;
        vec.mtu = static_cast<uint16_t>(cJSON_GetObjectItemCaseSensitive(v, "mtu")->valueint);
        vec.channel = static_cast<BleChannel>(cJSON_GetObjectItemCaseSensitive(v, "channel")->valueint);
        vec.counter = static_cast<uint8_t>(cJSON_GetObjectItemCaseSensitive(v, "counter")->valueint);
        vec.message = unhex(cJSON_GetObjectItemCaseSensitive(v, "message_hex")->valuestring);
        const cJSON *f = nullptr;
        cJSON_ArrayForEach(f, cJSON_GetObjectItemCaseSensitive(v, "fragments_hex")) { vec.fragments.push_back(unhex(f->valuestring)); }
        out.push_back(std::move(vec));
    }
    cJSON_Delete(root);
    return out;
}

std::vector<std::vector<uint8_t>> fragment(BleChannel ch, const std::vector<uint8_t> &msg, uint16_t mtu, uint8_t counter)
{
    std::vector<std::vector<uint8_t>> out;
    BleFragmenter f(ch, msg.data(), msg.size(), mtu, counter);
    uint8_t buf[600];
    std::size_t n = 0;
    while (f.next(buf, n)) {
        out.emplace_back(buf, buf + n);
    }
    return out;
}

struct Rig {
    std::vector<uint8_t> buf = std::vector<uint8_t>(kBleReassemblyBytes);
    BleReassembler r{buf.data(), kBleReassemblyBytes, kMaxAudioBytes};
    BleReassembler::Event ev[BleReassembler::kMaxEvents];

    int feed(const std::vector<uint8_t> &frag) { return r.feed(frag.data(), frag.size(), ev); }
};

}  // namespace

TEST_CASE("ble framing: the committed vectors match fragment and reassemble")
{
    const auto vectors = load_vectors();
    REQUIRE(vectors.size() == 28);
    for (const auto &v : vectors) {
        INFO(v.name << " mtu " << v.mtu);
        const auto frags = fragment(v.channel, v.message, v.mtu, v.counter);
        REQUIRE(frags.size() == v.fragments.size());
        CHECK(ble_fragment_count(v.message.size(), v.mtu) == v.fragments.size());
        for (std::size_t i = 0; i < frags.size(); i++) {
            CHECK(hex(frags[i].data(), frags[i].size()) == hex(v.fragments[i].data(), v.fragments[i].size()));
        }
        Rig rig;
        for (std::size_t i = 0; i < v.fragments.size(); i++) {
            const int n = rig.feed(v.fragments[i]);
            if (i + 1 < v.fragments.size()) {
                CHECK(n == 0);
            } else {
                REQUIRE(n == 1);
                CHECK(rig.ev[0].kind == BleReassembler::Event::Message);
                CHECK(rig.ev[0].channel == v.channel);
                CHECK(hex(rig.ev[0].data, rig.ev[0].len) == hex(v.message.data(), v.message.size()));
            }
        }
        CHECK(rig.r.stats().messages == 1);
        CHECK(rig.r.stats().errors == 0);
    }
}

TEST_CASE("ble framing: header layout, counter wrap and payload sizes")
{
    CHECK(ble_fragment_payload(23) == 18);
    CHECK(ble_fragment_payload(517) == 512);
    CHECK(ble_fragment_payload(7) == 0);
    CHECK(ble_fits_single(16, 23));
    CHECK_FALSE(ble_fits_single(17, 23));
    CHECK(ble_fits_single(168, 247));   // a 20 ms adpcm frame fits one fragment well below MTU 517
    CHECK(ble_fragment_count(0, 23) == 1);
    CHECK(ble_fragment_count(16, 23) == 1);
    CHECK(ble_fragment_count(17, 23) == 2);
    CHECK(ble_fragment_count(2048, 517) == 5);

    std::vector<uint8_t> msg(300, 0xAB);
    const auto frags = fragment(BleChannel::Audio, msg, 100, 30);
    REQUIRE(frags.size() == 4);
    CHECK((frags[0][0] >> 6) == static_cast<int>(BlePos::First));
    CHECK(((frags[0][0] >> 5) & 1) == 1);
    CHECK((frags[0][0] & 31) == 30);
    CHECK((frags[1][0] & 31) == 31);
    CHECK((frags[2][0] & 31) == 0);    // wraps modulo 32
    CHECK((frags[3][0] >> 6) == static_cast<int>(BlePos::Last));
    CHECK(frags[0][2] == 300 % 256);
    CHECK(frags[0][3] == 300 / 256);
    BleFragmenter f(BleChannel::Ctrl, msg.data(), msg.size(), 100, 30);
    uint8_t buf[100];
    std::size_t n = 0;
    while (f.next(buf, n)) {
    }
    CHECK(f.next_counter() == 2);
    CHECK(f.total_fragments() == 4);

    BleFragmenter tiny(BleChannel::Ctrl, msg.data(), msg.size(), 7, 0);
    CHECK_FALSE(tiny.valid());
    CHECK_FALSE(tiny.next(buf, n));
}

TEST_CASE("ble framing: a counter gap discards the partial message and reports bad_frag once")
{
    std::vector<uint8_t> msg(300, 0);
    const auto frags = fragment(BleChannel::Ctrl, msg, 100, 0);
    REQUIRE(frags.size() >= 3);
    Rig rig;
    CHECK(rig.feed(frags[0]) == 0);
    REQUIRE(rig.feed(frags[2]) == 1);  // frags[1] lost
    CHECK(rig.ev[0].kind == BleReassembler::Event::Error);
    CHECK(std::string(rig.ev[0].code) == "bad_frag");
    CHECK(rig.r.stats().gaps == 1);
    // A fresh message afterwards still works, whatever its counter.
    const auto again = fragment(BleChannel::Ctrl, std::vector<uint8_t>{'o', 'k'}, 100, 17);
    REQUIRE(rig.feed(again[0]) == 1);
    CHECK(rig.ev[0].kind == BleReassembler::Event::Message);
    CHECK(std::string(reinterpret_cast<const char *>(rig.ev[0].data), rig.ev[0].len) == "ok");
}

TEST_CASE("ble framing: a middle without a start and a second first are errors")
{
    std::vector<uint8_t> msg(300, 0);
    const auto frags = fragment(BleChannel::Ctrl, msg, 100, 0);
    Rig a;
    REQUIRE(a.feed(frags[1]) == 1);
    CHECK(a.ev[0].kind == BleReassembler::Event::Error);
    CHECK(std::string(a.ev[0].code) == "bad_frag");

    Rig b;
    b.feed(frags[0]);
    const auto x = fragment(BleChannel::Ctrl, std::vector<uint8_t>{'x'}, 100, 1);
    const int n = b.feed(x[0]);
    REQUIRE(n == 2);
    CHECK(b.ev[0].kind == BleReassembler::Event::Error);
    CHECK(std::string(b.ev[0].code) == "bad_frag");
    CHECK(b.ev[1].kind == BleReassembler::Event::Message);
    CHECK(b.ev[1].len == 1);
    CHECK(b.ev[1].data[0] == 'x');
}

TEST_CASE("ble framing: a declared length over the buffer is too_big, reported once per message")
{
    Rig rig;
    std::vector<uint8_t> huge(kBleReassemblyBytes + 1, 0);
    const auto frags = fragment(BleChannel::Ctrl, huge, 517, 0);
    REQUIRE(rig.feed(frags[0]) == 1);
    CHECK(rig.ev[0].kind == BleReassembler::Event::Error);
    CHECK(std::string(rig.ev[0].code) == "too_big");
    CHECK(rig.ev[0].declared == kBleReassemblyBytes + 1);
    CHECK(std::string(rig.ev[0].msg) == "2049 > 2048");
    for (std::size_t i = 1; i < frags.size(); i++) {
        CHECK(rig.feed(frags[i]) == 0);  // the rest of the rejected message is dropped silently
    }
    CHECK(rig.r.stats().errors == 1);
    const std::string ping = R"({"t":"ping"})";
    const auto p = fragment(BleChannel::Ctrl, std::vector<uint8_t>(ping.begin(), ping.end()), 517,
                            static_cast<uint8_t>(frags.size()));
    REQUIRE(rig.feed(p[0]) == 1);
    CHECK(rig.ev[0].kind == BleReassembler::Event::Message);

    Rig audio;
    std::vector<uint8_t> too_long(kMaxAudioBytes + 1, 0);
    const auto a = fragment(BleChannel::Audio, too_long, 517, 0);
    REQUIRE(audio.feed(a[0]) == 1);
    CHECK(std::string(audio.ev[0].code) == "too_big");
    CHECK(audio.ev[0].channel == BleChannel::Audio);
}

TEST_CASE("ble framing: short and mismatched fragments are errors")
{
    Rig rig;
    REQUIRE(rig.feed(std::vector<uint8_t>{0xc0}) == 1);
    CHECK(std::string(rig.ev[0].code) == "bad_frag");  // one byte
    REQUIRE(rig.feed(std::vector<uint8_t>{static_cast<uint8_t>(1 << 6), 0}) == 1);
    CHECK(std::string(rig.ev[0].code) == "bad_frag");  // first without a length
    const std::vector<uint8_t> bad{static_cast<uint8_t>((3 << 6) | 3), 0, 5, 0, 'a', 'b', 'c'};
    REQUIRE(rig.feed(bad) == 1);
    CHECK(std::string(rig.ev[0].code) == "bad_frag");  // length mismatch
    // A channel change in the middle of a message.
    std::vector<uint8_t> msg(300, 0);
    auto frags = fragment(BleChannel::Ctrl, msg, 100, 0);
    Rig r2;
    r2.feed(frags[0]);
    frags[1][0] |= 1 << 5;
    REQUIRE(r2.feed(frags[1]) == 1);
    CHECK(std::string(r2.ev[0].msg) == "channel changed mid-message");
}

TEST_CASE("ble framing: reassembly keeps control and audio limits apart and resets cleanly")
{
    Rig rig;
    std::vector<uint8_t> audio(kMaxAudioBytes, 7);  // the largest audio message is accepted on the audio channel
    const auto frags = fragment(BleChannel::Audio, audio, 247, 3);
    int got = 0;
    for (const auto &f : frags) {
        got += rig.feed(f);
    }
    REQUIRE(got == 1);
    CHECK(rig.ev[0].len == kMaxAudioBytes);
    // Half a message, then a reset (new connection): the next start is clean.
    rig.feed(frags[0]);
    CHECK(rig.r.partial());
    rig.r.reset();
    CHECK_FALSE(rig.r.partial());
    const auto p = fragment(BleChannel::Ctrl, std::vector<uint8_t>{'a'}, 247, 9);
    REQUIRE(rig.feed(p[0]) == 1);
    CHECK(rig.ev[0].kind == BleReassembler::Event::Message);
}
