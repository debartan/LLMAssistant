#pragma once
// The outgoing side every transport shares: two PSRAM rings that callers
// copy into without ever blocking on the radio. Control messages go in the
// first ring and are sent before anything in the second; microphone frames
// go in the second, and a message that must stay behind the queued frames
// (the PTT stop) rides there too. A stalled link therefore delays or drops
// audio, never a message. One task pops items and hands them to the radio.
#include <atomic>
#include <cstddef>
#include <cstdint>
#include "core/result.hpp"
#include "freertos/FreeRTOS.h"
#include "freertos/ringbuf.h"
#include "freertos/task.h"

namespace brainlink {

class TxQueue {
public:
    enum Kind : uint8_t { kText = 0, kBinary = 1 };

    struct Item {
        Kind kind = kText;
        const uint8_t *data = nullptr;   // the payload (after the kind byte)
        std::size_t len = 0;
        bool from_audio_ring = false;
        void *raw = nullptr;             // ring item, for release()
        std::size_t raw_len = 0;
    };

    static constexpr std::size_t kAudioRingBytes = 64 * 1024;  // about 2 s of pcm16 microphone audio
    static constexpr std::size_t kCtlRingBytes = 12 * 1024;    // a no-split ring holds items up to half its size

    core::Result<void> init();
    // The task that pop()s; push() wakes it.
    void set_consumer(TaskHandle_t task) { consumer_ = task; }

    // Any task. Copies `a` then `b` into one item; false when the ring is
    // full (a text item that finds the audio ring full falls back to the
    // control ring: the message matters more than its ordering).
    bool push(Kind kind, bool via_audio_ring, const uint8_t *a, std::size_t alen, const uint8_t *b, std::size_t blen);

    // Consumer task. Control first, then audio; false when both are empty.
    bool pop(Item &out);
    void release(const Item &it);
    // Blocks until push() wakes the consumer or `ms` pass.
    void wait(uint32_t ms);

    uint32_t drops() const { return drops_.load(); }
    uint32_t ring_high() const { return ring_high_.load(); }
    uint32_t audio_queued() const { return audio_queued_.load(); }

private:
    static constexpr std::size_t kItemOverhead = 8;  // ring item header, for the queued-bytes statistic

    RingbufHandle_t ctl_ring_ = nullptr;
    RingbufHandle_t audio_ring_ = nullptr;
    StaticRingbuffer_t ctl_ring_struct_{};
    StaticRingbuffer_t audio_ring_struct_{};
    uint8_t *ctl_ring_storage_ = nullptr;
    uint8_t *audio_ring_storage_ = nullptr;
    TaskHandle_t consumer_ = nullptr;
    std::atomic<uint32_t> audio_queued_{0};   // bytes in audio_ring_, kept by hand: the ring's own
                                              // free-size query is capped at half the buffer
    std::atomic<uint32_t> drops_{0};
    std::atomic<uint32_t> ring_high_{0};
};

}  // namespace brainlink
