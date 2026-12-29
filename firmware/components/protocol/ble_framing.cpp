#include "protocol/ble_framing.hpp"

#include <cstdio>
#include <cstring>

namespace protocol {

namespace {

uint8_t header_byte(BlePos pos, BleChannel ch, uint8_t counter)
{
    return static_cast<uint8_t>((static_cast<uint8_t>(pos) << 6) | (static_cast<uint8_t>(ch) << 5) |
                                (counter % kBleCounterMod));
}

}  // namespace

std::size_t ble_fragment_payload(uint16_t mtu)
{
    const std::size_t overhead = kBleAttHeaderBytes + kBleFragHeaderBytes;
    if (mtu <= overhead + kBleLengthBytes) {
        return 0;
    }
    return mtu - overhead;
}

std::size_t ble_fragment_count(std::size_t size, uint16_t mtu)
{
    const std::size_t cap = ble_fragment_payload(mtu);
    if (cap == 0) {
        return 0;
    }
    const std::size_t first_cap = cap - kBleLengthBytes;
    if (size <= first_cap) {
        return 1;
    }
    const std::size_t rest = size - first_cap;
    return 1 + (rest + cap - 1) / cap;
}

bool ble_fits_single(std::size_t size, uint16_t mtu)
{
    const std::size_t cap = ble_fragment_payload(mtu);
    return cap != 0 && size <= cap - kBleLengthBytes;
}

// ------------------------------------------------------------ fragmenter

BleFragmenter::BleFragmenter(BleChannel channel, const uint8_t *msg, std::size_t len, uint16_t mtu, uint8_t counter)
    : channel_(channel), msg_(msg), len_(len), cap_(ble_fragment_payload(mtu)), counter_(counter % kBleCounterMod),
      valid_(cap_ != 0 && len <= 0xFFFF)
{
    total_ = valid_ ? ble_fragment_count(len, mtu) : 0;
    done_ = !valid_;
}

bool BleFragmenter::next(uint8_t *out, std::size_t &out_len)
{
    out_len = 0;
    if (done_) {
        return false;
    }
    const std::size_t first_cap = cap_ - kBleLengthBytes;
    if (index_ == 0) {
        const bool single = len_ <= first_cap;
        out[0] = header_byte(single ? BlePos::Single : BlePos::First, channel_, counter_);
        out[1] = 0;
        out[2] = static_cast<uint8_t>(len_ & 0xFF);
        out[3] = static_cast<uint8_t>((len_ >> 8) & 0xFF);
        const std::size_t take = single ? len_ : first_cap;
        if (take) {
            std::memcpy(out + 4, msg_, take);
        }
        out_len = 4 + take;
        pos_ = take;
        done_ = single;
    } else {
        const std::size_t remaining = len_ - pos_;
        const bool last = remaining <= cap_;
        const std::size_t take = last ? remaining : cap_;
        out[0] = header_byte(last ? BlePos::Last : BlePos::Middle, channel_, counter_);
        out[1] = 0;
        std::memcpy(out + 2, msg_ + pos_, take);
        out_len = 2 + take;
        pos_ += take;
        done_ = last;
    }
    index_++;
    counter_ = static_cast<uint8_t>((counter_ + 1) % kBleCounterMod);
    return true;
}

// ----------------------------------------------------------- reassembler

BleReassembler::BleReassembler(uint8_t *buf, std::size_t max_ctrl, std::size_t max_audio)
    : buf_(buf), max_ctrl_(max_ctrl), max_audio_(max_audio)
{
}

void BleReassembler::reset()
{
    expected_valid_ = false;
    have_buf_ = false;
    have_ = 0;
    skipping_ = false;
}

void BleReassembler::error(Event out[kMaxEvents], int &n, const char *code, const char *msg, BleChannel channel,
                           int position, std::size_t declared)
{
    stats_.errors++;
    have_buf_ = false;
    have_ = 0;
    if (position >= 0) {
        // A FIRST or MIDDLE has more fragments of this message behind it.
        skipping_ = position == static_cast<int>(BlePos::First) || position == static_cast<int>(BlePos::Middle);
    }
    if (n < kMaxEvents) {
        Event &e = out[n++];
        e = Event{};
        e.kind = Event::Error;
        e.channel = channel;
        e.code = code;
        e.declared = declared;
        std::snprintf(e.msg, sizeof(e.msg), "%s", msg);
    }
}

int BleReassembler::feed(const uint8_t *frag, std::size_t len, Event out[kMaxEvents])
{
    int n = 0;
    stats_.fragments++;
    if (len < kBleFragHeaderBytes) {
        char m[48];
        std::snprintf(m, sizeof(m), "%u-byte fragment", static_cast<unsigned>(len));
        error(out, n, "bad_frag", m, BleChannel::Ctrl, -1);
        expected_valid_ = false;
        return n;
    }
    const int position = frag[0] >> 6;
    const BleChannel channel = static_cast<BleChannel>((frag[0] >> 5) & 1);
    const uint8_t counter = frag[0] & (kBleCounterMod - 1);
    const bool gap = expected_valid_ && counter != expected_;
    expected_ = static_cast<uint8_t>((counter + 1) % kBleCounterMod);
    expected_valid_ = true;
    const bool is_start = position == static_cast<int>(BlePos::First) || position == static_cast<int>(BlePos::Single);
    if (gap) {
        stats_.gaps++;
        const bool had_partial = have_buf_;
        have_buf_ = false;
        have_ = 0;
        char m[48];
        std::snprintf(m, sizeof(m), "counter gap before %u", counter);
        if (!is_start) {
            if (had_partial || !skipping_) {
                error(out, n, "bad_frag", m, channel, position);
            }
            skipping_ = position == static_cast<int>(BlePos::Middle);
            return n;
        }
        if (had_partial) {
            error(out, n, "bad_frag", m, channel, position);
        }
    }
    if (is_start) {
        if (have_buf_) {
            error(out, n, "bad_frag", "new message while reassembling", channel_, -1);
        }
        skipping_ = false;  // a start always ends a skip
        if (len < kBleFragHeaderBytes + kBleLengthBytes) {
            error(out, n, "bad_frag", "first fragment without a length", channel, position);
            return n;
        }
        const std::size_t total = static_cast<std::size_t>(frag[2]) | (static_cast<std::size_t>(frag[3]) << 8);
        const uint8_t *payload = frag + 4;
        const std::size_t payload_len = len - 4;
        if (total > limit(channel)) {
            char m[48];
            std::snprintf(m, sizeof(m), "%u > %u", static_cast<unsigned>(total), static_cast<unsigned>(limit(channel)));
            error(out, n, "too_big", m, channel, position, total);
            return n;
        }
        if (position == static_cast<int>(BlePos::Single)) {
            if (payload_len != total) {
                char m[48];
                std::snprintf(m, sizeof(m), "single fragment carries %u of %u", static_cast<unsigned>(payload_len),
                              static_cast<unsigned>(total));
                error(out, n, "bad_frag", m, channel, -1);
                return n;
            }
            std::memcpy(buf_, payload, payload_len);
            stats_.messages++;
            if (n < kMaxEvents) {
                Event &e = out[n++];
                e = Event{};
                e.kind = Event::Message;
                e.channel = channel;
                e.data = buf_;
                e.len = payload_len;
            }
            return n;
        }
        if (payload_len >= total) {
            error(out, n, "bad_frag", "first fragment holds the whole message", channel, position);
            return n;
        }
        std::memcpy(buf_, payload, payload_len);
        have_buf_ = true;
        have_ = payload_len;
        total_ = total;
        channel_ = channel;
        return n;
    }
    // middle or last
    if (!have_buf_) {
        if (!skipping_) {
            error(out, n, "bad_frag", "fragment without a start", channel, -1);
        }
        skipping_ = position == static_cast<int>(BlePos::Middle);
        return n;
    }
    if (channel != channel_) {
        error(out, n, "bad_frag", "channel changed mid-message", channel, position);
        return n;
    }
    const uint8_t *payload = frag + 2;
    const std::size_t payload_len = len - 2;
    if (have_ + payload_len > total_) {
        error(out, n, "bad_frag", "more bytes than the declared length", channel, position);
        return n;
    }
    std::memcpy(buf_ + have_, payload, payload_len);
    have_ += payload_len;
    if (position == static_cast<int>(BlePos::Last)) {
        if (have_ != total_) {
            char m[48];
            std::snprintf(m, sizeof(m), "last fragment at %u of %u", static_cast<unsigned>(have_),
                          static_cast<unsigned>(total_));
            error(out, n, "bad_frag", m, channel, -1);
            return n;
        }
        have_buf_ = false;
        stats_.messages++;
        if (n < kMaxEvents) {
            Event &e = out[n++];
            e = Event{};
            e.kind = Event::Message;
            e.channel = channel;
            e.data = buf_;
            e.len = have_;
        }
        have_ = 0;
    }
    return n;
}

}  // namespace protocol
