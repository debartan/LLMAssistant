#pragma once
// Fragmentation and reassembly of protocol messages over BLE GATT
// (docs/PROTOCOL.md section 10), mirroring the brain's reference
// implementation in brain/pocket_brain/transport/ble_framing.py.
//
// Every ATT payload starts with a 2-byte header: byte 0 is
// position(2 bits) | channel(1 bit) | counter(5 bits), byte 1 is reserved
// and zero. A first or single fragment carries the total message length as
// a uint16 little-endian before the payload. The counter advances by one
// per fragment on a channel, modulo 32, so a lost fragment shows as a gap.
// IDF-free: the host tests check it against the brain's committed vectors.
#include <cstddef>
#include <cstdint>

namespace protocol {

constexpr std::size_t kBleAttHeaderBytes = 3;     // opcode + handle of a notify or write-without-response
constexpr std::size_t kBleFragHeaderBytes = 2;    // position|channel|counter, reserved
constexpr std::size_t kBleLengthBytes = 2;        // total length in a first or single fragment
constexpr uint16_t kBleMinMtu = 23;
constexpr uint16_t kBleDefaultMtu = 517;
constexpr uint8_t kBleCounterMod = 32;

enum class BleChannel : uint8_t { Ctrl = 0, Audio = 1 };
enum class BlePos : uint8_t { Middle = 0, First = 1, Last = 2, Single = 3 };

// Payload bytes available in a middle or last fragment at this MTU (0 when
// the MTU cannot even hold a first fragment with one byte of payload).
std::size_t ble_fragment_payload(uint16_t mtu);
// How many fragments a message of `size` bytes takes at this MTU.
std::size_t ble_fragment_count(std::size_t size, uint16_t mtu);
// True when the whole message fits one fragment.
bool ble_fits_single(std::size_t size, uint16_t mtu);

// Splits one message into ATT payloads, one call per fragment, with no
// allocation. `counter` is the value the first fragment carries; after the
// last fragment `next_counter()` is what the following message should use.
class BleFragmenter {
public:
    BleFragmenter(BleChannel channel, const uint8_t *msg, std::size_t len, uint16_t mtu, uint8_t counter);

    // Writes the next fragment to `out` (at least mtu - 3 bytes); false when
    // every fragment has been produced or the message cannot be framed.
    bool next(uint8_t *out, std::size_t &out_len);
    bool done() const { return done_; }
    bool valid() const { return valid_; }
    uint8_t next_counter() const { return counter_; }
    std::size_t total_fragments() const { return total_; }

private:
    BleChannel channel_;
    const uint8_t *msg_;
    std::size_t len_;
    std::size_t cap_;          // payload per middle/last fragment
    std::size_t pos_ = 0;      // bytes of the message already framed
    std::size_t index_ = 0;    // fragments produced
    std::size_t total_ = 0;
    uint8_t counter_;
    bool valid_;
    bool done_ = false;
};

// Rebuilds messages from fragments arriving in order on one GATT
// characteristic. A counter gap discards the partial message and reports
// bad_frag; a declared length above the channel's limit reports too_big. A
// rejected message is reported once: the rest of its fragments are dropped
// silently until its last one or the next start. Buffers come from the
// caller (PSRAM on the device): `buf` must hold the larger of the two limits.
class BleReassembler {
public:
    struct Event {
        enum Kind : uint8_t { Message, Error };
        Kind kind = Message;
        BleChannel channel = BleChannel::Ctrl;
        const uint8_t *data = nullptr;    // Message: points into the reassembly buffer until the next feed()
        std::size_t len = 0;
        const char *code = "";            // Error: "bad_frag" or "too_big"
        char msg[48] = {};                // Error: detail for the error message
        std::size_t declared = 0;         // too_big: the declared length
    };
    struct Stats {
        uint32_t messages = 0;
        uint32_t fragments = 0;
        uint32_t errors = 0;
        uint32_t gaps = 0;
    };
    static constexpr int kMaxEvents = 2;  // a start that interrupts a partial message reports both

    BleReassembler(uint8_t *buf, std::size_t max_ctrl, std::size_t max_audio);

    void reset();
    // Returns the number of events written to `out` (0, 1 or 2).
    int feed(const uint8_t *frag, std::size_t len, Event out[kMaxEvents]);
    const Stats &stats() const { return stats_; }
    bool partial() const { return have_buf_; }

private:
    void error(Event out[kMaxEvents], int &n, const char *code, const char *msg, BleChannel channel,
               int position /* -1 none */, std::size_t declared = 0);
    std::size_t limit(BleChannel ch) const { return ch == BleChannel::Ctrl ? max_ctrl_ : max_audio_; }

    uint8_t *buf_;
    std::size_t max_ctrl_;
    std::size_t max_audio_;
    bool have_buf_ = false;        // a partial message is being assembled
    std::size_t have_ = 0;         // bytes of it so far
    std::size_t total_ = 0;        // its declared length
    BleChannel channel_ = BleChannel::Ctrl;
    bool expected_valid_ = false;
    uint8_t expected_ = 0;         // next counter
    bool skipping_ = false;        // the rest of a rejected message is still arriving
    Stats stats_;
};

}  // namespace protocol
